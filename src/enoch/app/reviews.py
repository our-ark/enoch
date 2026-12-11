"""Review commands, merge policy, a task's reviews and library re-pin.

EnochApplication inherits these methods from ReviewsMixin. enoch.app.core
imports this module, so this module must not import enoch.app.core.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime
import re
from urllib.parse import urlsplit

from enoch.attention import record_merge_decision
from enoch.channel import provider_label
from enoch.app.activity import record_system_event as _record_system_event
from enoch.app.epoch import StaleDaemonEpoch
from enoch.vcs_tools import run_git
from enoch.providers.contracts import (
    ConversationId,
    ForgeProviderError,
    RepositoryRevision,
    ReviewCloseRequest,
    ReviewIdentity,
    ReviewLandRequest,
    ReviewLandResult,
    ReviewProviderError,
    ReviewRecord,
    ReviewSubmission,
)
from enoch.providers.authorization import CapabilityAuthorizationError
from enoch.providers.registry import load_provider
from enoch.tasks.queue import TaskJob, review_urls_in_text, task_has_unfinished_review
from enoch.app.auto_update import LandedReview
from enoch.library_pins import resolve_commit
from enoch.app.library_repin import (
    REPIN,
    clear_library_repin_pending,
    failed_message as library_repin_failed_message,
    is_repin_review_title,
    load_library_repin_state,
    mark_library_repin_pending,
    opened_message as library_repin_opened_message,
    plan_library_repin,
    remote_branch_exists,
    repin_workspace,
)
from enoch.commands import pr_auto_merge_status, pr_usage
from enoch.tasks.config import pr_auto_merge_enabled, save_pr_auto_merge
from enoch.app.presentation import (
    format_open_reviews as _format_open_reviews,
    format_review as _format_review,
    format_review_land_result as _format_review_land_result,
)
from enoch.state import StateCorruptionError
from enoch.app.merge_policy import wants_auto_merge
from enoch.app.pending_merges import LANDED, OPEN_REVIEW_LIST_LIMIT, PendingMerge, parse_review_url


# Trigger of the automatic CI fix tasks the pending-merge watcher queues.
CI_REPAIR_TRIGGER = "ci-repair"
# The human authorization a merge Enoch performs runs under; kept on a pending
# merge and recorded on the evolution promotion of a candidate's task. Every
# one is a human decision: an explicit merge request (/pr merge or its
# natural-language form), or a PR auto-merge policy the human set, per task
# (--merge=auto, ``pr-auto-merge:auto``) or for all tasks (/pr auto-merge on,
# ``pr-auto-merge:setting``).
MERGE_REQUEST_TRIGGER = "/pr merge"
AUTO_MERGE_TRIGGER_PREFIX = "pr-auto-merge"
# Trigger of a watcher landing whose pending merge predates stored triggers.
PENDING_MERGE_TRIGGER = "pending-merge"
# "PR #N" references in a completed task's result that are inspected to find
# the task's own PR before falling back to one listing of open reviews.
MAX_REVIEW_REFERENCE_CHECKS = 3


class ReviewsMixin:
    """Review, merge and library re-pin methods of EnochApplication."""

    def _pr(self, chat_id: int, argument: str) -> str:
        self.effect_fence.require_current()
        parts = argument.split()
        if not parts or (len(parts) == 1 and parts[0].lower() == "list"):
            pending = self.pending_merges.list_lines()
            try:
                self.authorization.require("forge.list", ("forge.inspect",))
                reviews = self.review.list_open_reviews(self.root)
            except (ReviewProviderError, ForgeProviderError, CapabilityAuthorizationError) as error:
                listing = f"{self.display_name} could not list open reviews: {error}"
            else:
                listing = _format_open_reviews(reviews)
            return "\n\n".join([listing, *(["\n".join(pending)] if pending else [])])
        if len(parts) == 2 and parts[0].lower() == "show":
            try:
                self.authorization.require("forge.inspect", ("forge.inspect",))
                review = self.review.inspect_review(
                    _review_identity(parts[1]),
                    self.root,
                )
            except (ReviewProviderError, ForgeProviderError, CapabilityAuthorizationError) as error:
                return f"{self.display_name} could not inspect that review: {error}"
            return _format_review(review)
        if parts[0].lower() in {"auto-merge", "automerge", "auto_merge"}:
            return self._pr_auto_merge(chat_id, parts[1:])
        if len(parts) != 2 or parts[0].lower() not in {"merge", "cancel"}:
            return pr_usage(self.command_prefix)
        allowed_chat_id = _allowed_conversation_id(self.client)
        if allowed_chat_id is None or allowed_chat_id != chat_id:
            action = "land" if parts[0].lower() == "merge" else "cancel a merge for"
            return (
                f"{self.display_name} will only {action} a review from her locked "
                f"{provider_label(self.channel_name)} conversation."
            )
        # Human attention (enoch.attention): a merge decision on this PR.
        record_merge_decision(self.root, parts[1], cancel=parts[0].lower() == "cancel")
        if parts[0].lower() == "cancel":
            try:
                return self.pending_merges.cancel(parts[1])
            except (OSError, StateCorruptionError) as error:
                return f"{self.display_name} could not cancel that pending merge: {error}"
        try:
            self.authorization.require("forge.inspect", ("forge.inspect",))
            current = self.review.inspect_review(_review_identity(parts[1]), self.root)
            if current.state == "landed":
                self.pending_merges.discard(current)
                self._after_requested_merge()
                self._record_review_outcome(current.identity.url, LANDED)
                return _format_review_land_result(ReviewLandResult(
                    review=current.identity, status="landed", revision=current.landed_revision,
                    landed_at=current.landed_at,
                    message="Already merged. The local checkout and running version may still need updating.",
                ))
            # A review that is not ready yet is recorded and landed later by the
            # pending-merge watcher; this request is its only authorization.
            # A review an Enoch task published holds the queue until it lands.
            plan = self.pending_merges.plan(
                chat_id,
                current,
                task_id=self._task_for_review(current.identity.url or parts[1]),
                trigger=MERGE_REQUEST_TRIGGER,
            )
            if plan.action != "land":
                return plan.message
            result = self.effect_fence.run_authorized(
                "forge.land",
                ("forge.land",),
                self.review.land_review,
                ReviewLandRequest(
                    _review_identity(parts[1]),
                    expected_revision=plan.expected_revision,
                ),
                root=self.root,
            )
        except (ReviewProviderError, ForgeProviderError, CapabilityAuthorizationError) as error:
            return f"{self.display_name} could not land that review: {error}"
        except (OSError, StateCorruptionError) as error:
            return f"{self.display_name} could not record that merge request: {error}"
        self._after_requested_merge(
            _landed_review(current, result, trigger=MERGE_REQUEST_TRIGGER)
        )
        return _format_review_land_result(result)

    def _pr_auto_merge(self, chat_id: ConversationId, values: list[str]) -> str:
        command = f"{self.command_prefix}pr auto-merge"
        if not values:
            return (
                f"PR auto-merge: {pr_auto_merge_status(self.root)}. "
                f"Change it with {command} on|off."
            )
        if len(values) != 1 or values[0].lower() not in {"on", "off"}:
            return f"Use {command} on|off, or {command} to show the setting."
        allowed_chat_id = _allowed_conversation_id(self.client)
        if allowed_chat_id is None or allowed_chat_id != chat_id:
            return (
                f"{self.display_name} will only change merge authorization from her locked "
                f"{provider_label(self.channel_name)} conversation."
            )
        try:
            enabled = save_pr_auto_merge(values[0].lower() == "on", self.root)
        except (OSError, StateCorruptionError) as error:
            return f"{self.display_name} could not save PR auto-merge: {error}"
        _record_system_event(
            "pr_auto_merge_changed",
            self.root,
            details={"enabled": enabled},
        )
        if enabled:
            return (
                "PR auto-merge is on. When a task finishes with exactly one PR on this "
                "repository, I merge it when it is ready, like /pr merge, and the next "
                "queued task waits for it to land. Start a request with --merge=never to "
                "skip one task."
            )
        return (
            "PR auto-merge is off. Task PRs are merged only when you ask, or when a "
            "request starts with --merge=auto."
        )

    def _after_requested_merge(self, landed: LandedReview | None = None) -> None:
        """Hook point after a requested merge lands, including auto-merges.

        Runs for /pr merge, the pending-merge watcher, and merges registered by
        the PR auto-merge policy, which all count as requested merges.
        ``landed`` is the review Enoch itself just landed; it is None when the
        review was already merged by someone else.
        """

        self._reconcile_lineage_adoptions()
        if landed is not None:
            # The board must not keep asking for a merge that just happened.
            self.pending_merges.forget_review(landed.url)
            # A task waiting for the task that published it may start now.
            # The outcome is also what makes the task's change authoritative
            # completion evidence for evolve curation.
            self._record_review_outcome(landed.url, LANDED)
            # A candidate's task: record the human-authorized promotion.
            self._record_evolve_promotion(landed)
            self._mark_update_pending(landed)
            self._mark_library_repin_pending(landed)

    def _after_pending_merge_landed(self, entry: PendingMerge, result: object) -> None:
        """``_after_requested_merge`` for a review the pending-merge watcher landed."""

        self._after_requested_merge(
            LandedReview(
                label=entry.label,
                url=entry.url,
                repository=entry.repository,
                base_branch=entry.base_branch,
                revision=_land_result_revision(result),
                landed_at=_land_result_time(result),
                trigger=entry.trigger or PENDING_MERGE_TRIGGER,
            )
        )

    # Library re-pin after a requested merge ---------------------------------

    def _mark_library_repin_pending(self, landed: LandedReview) -> None:
        """Check the library pins once ``landed`` is on the authoritative branch.

        Never raises: the merge already happened. Whether a re-pin is needed is
        decided later from the branch itself, so a pin-only merge is harmless.
        """

        try:
            if not self._lands_on_authoritative_branch(landed):
                return
            mark_library_repin_pending(
                landed.label,
                datetime.now().astimezone().isoformat(timespec="seconds"),
                self.root,
            )
        except StaleDaemonEpoch:
            raise
        except Exception as error:  # noqa: BLE001 - the merge already happened
            _record_system_event(
                "library_repin_mark_failed",
                self.root,
                status="failed",
                details={"review": landed.url or landed.label, "error": str(error)},
            )

    def _maybe_run_library_repin(self) -> None:
        """Open the one library re-pin PR a landed merge needs. Never raises."""

        try:
            pending = load_library_repin_state(self.root).pending
        except Exception:  # noqa: BLE001 - unreadable state never blocks work
            return
        if not pending or self._stopping:
            return
        try:
            self._run_library_repin(pending)
        except StaleDaemonEpoch:
            # The daemon that owns the epoch now picks the flag up.
            raise
        except Exception as error:  # noqa: BLE001 - polling must continue
            _record_system_event(
                "library_repin_failed",
                self.root,
                status="failed",
                details={"after": list(pending), "error": str(error)},
            )
        try:
            clear_library_repin_pending(pending, self.root)
        except Exception:  # noqa: BLE001 - the next merge marks it again
            pass

    def _run_library_repin(self, pending: tuple[str, ...]) -> None:
        remote = self._authoritative_remote_name()
        base_branch = self._authoritative_branch_name()
        plan = plan_library_repin(
            self.root,
            remote=remote,
            base_branch=base_branch,
            repository=self._authoritative_repository(),
        )
        _record_system_event(
            "library_repin_checked",
            self.root,
            details={
                "after": list(pending),
                "action": plan.action,
                "revision": plan.revision,
                "libraries": list(plan.libraries),
                "reason": plan.reason,
            },
        )
        if plan.action != REPIN:
            return
        if remote_branch_exists(self.root, remote, plan.branch):
            _record_system_event(
                "library_repin_skipped",
                self.root,
                details={"revision": plan.revision, "reason": "branch-exists", "branch": plan.branch},
            )
            return
        try:
            with repin_workspace(self.root, plan) as workspace:
                commit = resolve_commit(workspace, "HEAD")
                review = self.effect_fence.run_authorized(
                    "forge.publish-review",
                    ("forge.review",),
                    self.review.publish_review,
                    ReviewSubmission(
                        title=plan.title,
                        body=plan.review_body(),
                        revision=RepositoryRevision(id=commit),
                        base_revision=RepositoryRevision(id=plan.revision),
                        metadata={"base_name": base_branch},
                    ),
                    root=workspace,
                )
        except StaleDaemonEpoch:
            raise
        except Exception as error:  # noqa: BLE001 - reported to the human below
            _record_system_event(
                "library_repin_failed",
                self.root,
                status="failed",
                details={"revision": plan.revision, "error": str(error)},
            )
            self._send_auto_update_alert(library_repin_failed_message(self.display_name, error))
            return
        url = review.identity.url
        if review.state != "open" or not url:
            error = f"the forge did not open a review (state {review.state})"
            _record_system_event(
                "library_repin_failed",
                self.root,
                status="failed",
                details={"revision": plan.revision, "error": error},
            )
            self._send_auto_update_alert(library_repin_failed_message(self.display_name, error))
            return
        _record_system_event(
            "library_repin_opened",
            self.root,
            details={"revision": plan.revision, "review": url, "libraries": list(plan.libraries)},
        )
        self._close_superseded_repins(url)
        message = library_repin_opened_message(self.display_name, plan, _review_label(url))
        if pr_auto_merge_enabled(self.root):
            message = f"{message}\n{self._auto_merge_url(_allowed_conversation_id(self.client), url)}"
        else:
            _repository, number = parse_review_url(url)
            message = (
                f"{message} Merge it with {self.command_prefix}pr merge {number or url}."
            )
            self._track_review_for_board(url)
        self._send_auto_update_alert(message)

    def _track_review_for_board(self, url: str) -> None:
        """Keep a review nothing will merge on the board's Needs you line. Never raises."""

        try:
            self.pending_merges.track_review(_allowed_conversation_id(self.client), url)
        except StaleDaemonEpoch:
            raise
        except Exception as error:  # noqa: BLE001 - the board is best effort
            _record_system_event(
                "ci_watch_track_failed",
                self.root,
                status="failed",
                details={"url": url, "error": str(error)},
            )

    def _close_superseded_repins(self, url: str) -> None:
        """Close older open re-pin reviews; the new one pins a newer main commit."""

        try:
            self.authorization.require("forge.list", ("forge.inspect",))
            reviews = self.review.list_open_reviews(self.root)
        except Exception as error:  # noqa: BLE001 - superseding is best effort
            _record_system_event(
                "library_repin_supersede_failed",
                self.root,
                status="failed",
                details={"review": url, "error": str(error)},
            )
            return
        for record in reviews:
            if record.identity.url == url or not is_repin_review_title(record.title):
                continue
            try:
                self.effect_fence.run_authorized(
                    "forge.close-review",
                    ("forge.close",),
                    self.review.close_review,
                    ReviewCloseRequest(
                        review=record.identity,
                        note=f"Superseded by {url}, which re-pins to a newer main commit.",
                    ),
                    root=self.root,
                )
                self.pending_merges.discard(record)
            except StaleDaemonEpoch:
                raise
            except Exception as error:  # noqa: BLE001 - superseding is best effort
                _record_system_event(
                    "library_repin_supersede_failed",
                    self.root,
                    status="failed",
                    details={"review": record.identity.url or record.identity.id, "error": str(error)},
                )

    # Land before next ------------------------------------------------------

    def _land_hold(self) -> PendingMerge | None:
        """The pending merge of a task's review that holds the task queue."""

        return self.pending_merges.holding()

    def _land_hold_label(self) -> str:
        """``#N`` of the review holding the queue, for the board; never raises."""

        try:
            hold = self._land_hold()
        except Exception:  # noqa: BLE001 - the board must still render
            return ""
        if hold is None:
            return ""
        return f"#{hold.number}" if hold.number else hold.label

    def _apply_merge_policy_safely(self, job: TaskJob) -> str:
        try:
            return self._apply_merge_policy(job)
        except StaleDaemonEpoch:
            raise
        except Exception as error:  # noqa: BLE001 - must not fail a finished task
            _record_system_event(
                "pr_auto_merge_failed",
                self.root,
                status="failed",
                details={"task_id": job.id, "error": str(error)},
            )
            return f"Not merging automatically: {error}"

    def _published_reviews(self, job: TaskJob) -> tuple[str, ...]:
        """Reviews ``job`` published, not ones its request only mentioned."""

        return tuple(url for url in job.review_urls if not _named_in_request(job, url))

    def _reviews_published_by(
        self,
        job: TaskJob,
        result: str,
        *,
        completed: bool = False,
    ) -> tuple[str, ...]:
        """Reviews that task ``job`` published in a finished run with ``result``.

        Reviews from the task's publish stage are already on the job. A review
        the task's runtime opened itself counts only when its head is the tip
        of the task's own workspace branch on the authoritative remote:

        - a review URL in ``result`` with that head; or
        - for a run that ``completed`` with no review either way, the review
          ``_completed_task_review`` finds on that branch, so a final message
          without a link ("opened PR #125") does not lose the task its PR.

        Any other review URL in the result is only a reference: it is never
        stored as the task's review, so it never starts the merge policy, CI
        watching, CI fix tasks or the land-before-next hold. The branch tip is
        read once. Never raises; a lookup error is recorded once and a review
        that cannot be verified stays a reference.
        """

        current = job
        mentioned: tuple[str, ...] = ()
        owned: tuple[str, ...] = ()
        try:
            current = self.workflow.find(job.id) or job
            mentioned = tuple(
                url for url in review_urls_in_text(result) if url not in current.review_urls
            )
            look_up = completed and self._completed_task_needs_review_lookup(current)
            if mentioned or look_up:
                tip = self._task_branch_tip(current)
                if mentioned:
                    owned = self._reviews_on_task_branch(current, mentioned, tip=tip)
                if look_up and not owned:
                    owned = self._completed_task_review(
                        current, result, tip=tip, checked=mentioned
                    )
        except StaleDaemonEpoch:
            raise
        except Exception as error:  # noqa: BLE001 - unverified reviews stay references
            _record_system_event(
                "task_review_attribution_failed",
                self.root,
                status="failed",
                details={"task_id": job.id, "error": str(error)},
            )
        references = [url for url in mentioned if url not in owned]
        if references:
            _record_system_event(
                "task_review_references",
                self.root,
                details={
                    "task_id": job.id,
                    "workspace_id": current.workspace_id,
                    "references": references,
                },
            )
        return owned

    def _reviews_on_task_branch(
        self,
        job: TaskJob,
        urls: tuple[str, ...],
        *,
        tip: str | None = None,
    ) -> tuple[str, ...]:
        """The ``urls`` whose review head is the tip of ``job``'s pushed branch.

        ``tip`` is that branch tip when the caller already read it.
        """

        tip = self._task_branch_tip(job) if tip is None else tip
        if not tip:
            return ()
        self.authorization.require("forge.inspect", ("forge.inspect",))
        owned = []
        for url in urls:
            try:
                record = self.review.inspect_review(_review_identity(url), self.root)
            except (ReviewProviderError, ForgeProviderError, ValueError):
                continue
            if _is_task_branch_review(record, tip):
                owned.append(url)
        return tuple(owned)

    def _open_review_on_task_branch(self, job: TaskJob, *, tip: str | None = None) -> str:
        """URL of the open review opened from ``job``'s own branch, or "".

        The same ownership rule as ``_reviews_on_task_branch``: the review's
        head is the tip of the task's workspace branch on the authoritative
        remote. A review the task's request itself names is not the task's
        own. Costs one ``ls-remote`` (none when the caller passes ``tip``)
        and, only when the branch was pushed, one forge listing. Shared by
        tasks that ended unfinished and tasks that completed without linking
        their PR. Raises on forge or authorization errors.
        """

        tip = self._task_branch_tip(job) if tip is None else tip
        if not tip:
            return ""
        self.authorization.require("forge.list", ("forge.inspect",))
        for record in self.review.list_open_reviews(self.root, limit=OPEN_REVIEW_LIST_LIMIT):
            url = record.identity.url
            if url and _is_task_branch_review(record, tip) and not _named_in_request(job, url):
                return url
        return ""

    def _completed_task_needs_review_lookup(self, job: TaskJob) -> bool:
        """Whether a completed ``job`` should look for a PR on its own branch.

        Only when nothing gave it a review: neither its publish stage nor an
        earlier attempt (a retry that carries its parent's PR keeps exactly
        that PR, as before). Enoch's own CI fix tasks are skipped: they push
        to the PR they repair, which another task owns.
        """

        return (
            bool(job.workspace_id)
            and not job.review_urls
            and not job.review_url
            and job.trigger != CI_REPAIR_TRIGGER
        )

    def _completed_task_review(
        self,
        job: TaskJob,
        result: str,
        *,
        tip: str,
        checked: tuple[str, ...] = (),
    ) -> tuple[str, ...]:
        """The PR a completed task opened from its own branch but did not link.

        ``tip`` is the pushed tip of the task's workspace branch; without one
        the branch was never pushed and there is nothing to look up (no forge
        call). Otherwise a "PR #N" or "#N" in ``result`` counts once PR N on
        the authoritative repository has ``tip`` as its head; failing that,
        one forge listing finds the open review whose head is ``tip``.
        ``checked`` are review URLs already verified (and rejected), so their
        numbers are not inspected again. Unverified references never count.
        Raises on forge or authorization errors.
        """

        if not tip:
            return ()
        source = "result-reference"
        url = self._referenced_review_on_task_branch(job, result, tip=tip, checked=checked)
        if not url:
            source = "task-branch"
            url = self._open_review_on_task_branch(job, tip=tip)
        if not url:
            return ()
        _record_system_event(
            "task_review_found_on_branch",
            self.root,
            details={
                "task_id": job.id,
                "workspace_id": job.workspace_id,
                "review": url,
                "source": source,
            },
        )
        return (url,)

    def _referenced_review_on_task_branch(
        self,
        job: TaskJob,
        result: str,
        *,
        tip: str,
        checked: tuple[str, ...] = (),
    ) -> str:
        """URL of a review ``result`` names by number whose head is ``tip``, or "".

        At most ``MAX_REVIEW_REFERENCE_CHECKS`` numbers are inspected, explicit
        "PR #N" first. A reference that cannot be inspected, is on another
        repository, or whose head is another branch does not count.
        """

        skip = {parse_review_url(url)[1] for url in checked}
        numbers = [
            number for number in _review_numbers_in_text(result) if number not in skip
        ][:MAX_REVIEW_REFERENCE_CHECKS]
        if not numbers:
            return ""
        self.authorization.require("forge.inspect", ("forge.inspect",))
        for number in numbers:
            try:
                record = self.review.inspect_review(_review_identity(str(number)), self.root)
            except (ReviewProviderError, ForgeProviderError, ValueError):
                continue
            url = record.identity.url
            if (
                url
                and _is_task_branch_review(record, tip)
                and self._is_authoritative_review(url)
                and parse_review_url(url)[1] == number
                and not _named_in_request(job, url)
            ):
                return url
        return ""

    def _task_branch_tip(self, job: TaskJob) -> str:
        """Tip of ``job``'s own workspace branch on the authoritative remote, or ""."""

        if not job.workspace_id:
            return ""
        return self._remote_branch_revision(job.workspace_id)

    def _ended_task_review(self, job: TaskJob) -> tuple[TaskJob, str]:
        """Record, watch and report the PR a timed-out, failed or stopped task opened.

        ``job`` has ended as failed or cancelled; paused tasks have not ended
        and are never passed here. A review already attributed to the task is
        used as is; otherwise one cheap lookup finds an open review opened
        from the task's own branch and records it on the task. Its CI is
        watched (re-runs and fix tasks as for any watched review), but it is
        never merged automatically: the task did not finish, so the review
        may be incomplete. ``/pr auto-merge`` and ``--merge=auto`` therefore
        do not apply, and it never holds the queue; the returned note tells
        the human it needs their decision.

        Returns the (updated) job and that note, or the job unchanged and ""
        when there is no such review. Never raises: a lookup error leaves the
        plain failure message.
        """

        if job.status not in {"failed", "cancelled"}:
            return job, ""
        try:
            reviews = self._published_reviews(job)
            if not reviews:
                url = self._open_review_on_task_branch(job)
                if not url:
                    return job, ""
                job = self._record_ended_task_reviews(job, (url,))
                reviews = (url,)
            self._watch_published_reviews(job)
            watching = self.pending_merges.supported()
        except StaleDaemonEpoch:
            raise
        except Exception as error:  # noqa: BLE001 - the plain failure message stays
            _record_system_event(
                "task_review_lookup_failed",
                self.root,
                status="failed",
                details={"task_id": job.id, "error": str(error)},
            )
            return job, ""
        _record_system_event(
            "task_ended_with_review",
            self.root,
            details={
                "task_id": job.id,
                "status": job.status,
                "failure_code": job.failure_code,
                "workspace_id": job.workspace_id,
                "reviews": list(reviews),
            },
        )
        return job, _ended_task_review_note(
            job,
            reviews,
            watching=watching,
            command_prefix=self.command_prefix,
        )

    def _record_ended_task_reviews(self, job: TaskJob, reviews: tuple[str, ...]) -> TaskJob:
        """Store ``reviews`` on the ended ``job`` when the engine supports it.

        ``record_ended_task_reviews`` is the optional ``EndedTaskReviewWorkflow``
        method; engines without it still work.
        """

        record = getattr(self.workflow, "record_ended_task_reviews", None)
        recorded = record(job.id, reviews) if callable(record) else None
        if recorded is not None:
            return recorded
        # Still reported and watched; only the stored record lacks it.
        merged = tuple(dict.fromkeys((*job.review_urls, *reviews)))
        return replace(job, review_urls=merged)

    def _continues_unfinished_review(self, job: TaskJob) -> bool:
        """True when ``job`` retries a task that left an unfinished review.

        Such a retry continues work on that review; it is not complete just
        because the review exists.
        """

        if job.parent_task_id is None:
            return False
        parent = self.workflow.find(job.parent_task_id)
        return parent is not None and task_has_unfinished_review(parent)

    def _open_unfinished_reviews(self, jobs: tuple[TaskJob, ...]) -> tuple[str, ...]:
        """Reviews that ``jobs`` left unfinished and that may still be open.

        Their task's worktree and branch are kept while they are open. A
        review whose state cannot be read counts as open.
        """

        reviews = tuple(
            dict.fromkeys(
                url
                for job in jobs
                if task_has_unfinished_review(job)
                for url in job.review_urls
            )
        )
        still_open = []
        for url in reviews:
            try:
                self.authorization.require("forge.inspect", ("forge.inspect",))
                record = self.review.inspect_review(_review_identity(url), self.root)
            except StaleDaemonEpoch:
                raise
            except Exception:  # noqa: BLE001 - unknown means keep the worktree
                still_open.append(url)
                continue
            if record.state not in {"landed", "closed"} and record.landed_revision is None:
                still_open.append(url)
        return tuple(still_open)

    def _remote_branch_revision(self, branch: str) -> str:
        """Tip of ``branch`` on the authoritative remote, or empty when unknown."""

        reference = f"refs/heads/{branch.strip()}"
        result = run_git(
            ["ls-remote", self._authoritative_remote_name(), reference],
            self.root,
        )
        if result.returncode != 0:
            return ""
        for line in result.stdout.splitlines():
            revision, _, name = line.partition("\t")
            if name.strip() == reference:
                return revision.strip()
        return ""

    def _authoritative_remote_name(self) -> str:
        """Name of the authoritative Git remote; ``origin`` unless configured."""

        try:
            provider = load_provider("vcs", self.root)
        except Exception:  # noqa: BLE001 - the default remote is the safe guess
            return "origin"
        return str(getattr(provider, "remote", "") or "origin")

    def _authoritative_repository(self) -> str:
        """``owner/name`` of the authoritative remote, or empty when unknown."""

        try:
            remote = self._authoritative_remote_name()
            result = run_git(["remote", "get-url", remote], self.root)
        except Exception:  # noqa: BLE001 - unknown means never auto-merge
            return ""
        if result.returncode != 0:
            return ""
        return _repository_from_remote_url(result.stdout)

    def _is_authoritative_review(self, url: str) -> bool:
        repository, number = parse_review_url(url)
        expected = self._authoritative_repository()
        return bool(repository and number and expected) and (
            repository.casefold() == expected.casefold()
        )

    def _task_for_review(self, reference: str) -> int:
        """The completed task that published this review on this repository, or 0."""

        repository, number = parse_review_url(reference)
        if not repository or not number:
            return 0
        try:
            history = self.workflow.inspect().history
        except Exception:  # noqa: BLE001 - linking is best effort
            return 0
        for job in sorted(history, key=lambda item: item.id, reverse=True):
            if job.status != "completed" or job.trigger == CI_REPAIR_TRIGGER:
                continue
            for url in self._published_reviews(job):
                found_repository, found_number = parse_review_url(url)
                if (
                    found_number == number
                    and found_repository.casefold() == repository.casefold()
                ):
                    return job.id if self._is_authoritative_review(url) else 0
        return 0

    def _apply_merge_policy(self, job: TaskJob) -> str:
        """Register a finished task's single review for merging; returns a note.

        Applies when /pr auto-merge is on or the task says --merge=auto, unless
        it says --merge=never. Only exactly one review on the authoritative
        repository is merged; with zero or several, nothing is merged and the
        note says so. Enoch's own automatic tasks (CI fixes) are never merged.
        """

        if job.trigger == CI_REPAIR_TRIGGER or job.initiated_by != "human":
            return ""
        enabled = pr_auto_merge_enabled(self.root)
        if not wants_auto_merge(job.merge_policy, enabled=enabled):
            return ""
        published = self._published_reviews(job)
        on_repository = [url for url in published if self._is_authoritative_review(url)]
        if len(on_repository) != 1:
            if on_repository:
                labels = ", ".join(_review_label(url) for url in on_repository)
                note = (
                    f"Not merging automatically: task #{job.id} published "
                    f"{len(on_repository)} PRs ({labels}). Merge the one you want with "
                    f"{self.command_prefix}pr merge <number>."
                )
            else:
                note = (
                    f"Not merging automatically: task #{job.id} published no PR on this "
                    "repository."
                )
            _record_system_event(
                "pr_auto_merge_skipped",
                self.root,
                details={"task_id": job.id, "reviews": list(on_repository)},
            )
            return note
        return self._auto_merge_review(job, on_repository[0])

    def _auto_merge_review(self, job: TaskJob, url: str) -> str:
        """Run /pr merge for ``url`` on behalf of the policy, pinned to its current head."""

        return self._auto_merge_url(
            job.chat_id,
            url,
            task_id=job.id,
            policy=job.merge_policy or "setting",
        )

    def _auto_merge_url(
        self,
        chat_id: ConversationId | None,
        url: str,
        *,
        task_id: int = 0,
        policy: str = "setting",
    ) -> str:
        """Merge ``url`` for the auto-merge policy, or register it until it is ready.

        ``task_id`` is the Enoch task that published the review, or 0 for a
        review Enoch opened itself (the library re-pin); only a task's pending
        merge holds the task queue.
        """

        label = _review_label(url)
        allowed_chat_id = _allowed_conversation_id(self.client)
        if allowed_chat_id is None or chat_id is None or allowed_chat_id != chat_id:
            return (
                f"Not merging {label} automatically: merges are only requested from "
                f"{self.display_name}'s locked conversation."
            )
        try:
            self.authorization.require("forge.inspect", ("forge.inspect",))
            current = self.review.inspect_review(_review_identity(url), self.root)
            if current.state == "landed":
                self.pending_merges.discard(current)
                self._after_requested_merge()
                self._record_review_outcome(current.identity.url, LANDED)
                return f"{label} is already merged."
            trigger = f"{AUTO_MERGE_TRIGGER_PREFIX}:{policy}"
            plan = self.pending_merges.plan(chat_id, current, task_id=task_id, trigger=trigger)
            _record_system_event(
                "pr_auto_merge_requested",
                self.root,
                details={
                    "task_id": task_id,
                    "review": url,
                    "head": current.versions[-1].revision.id if current.versions else "",
                    "policy": policy,
                    "action": plan.action,
                },
            )
            if plan.action != "land":
                hold = self._land_hold()
                waits = (
                    " The next queued task waits for it to land."
                    if task_id and hold is not None and hold.task_id == task_id
                    else ""
                )
                return f"Auto-merge: {plan.message}{waits}"
            head = plan.expected_revision or (
                current.versions[-1].revision.id if current.versions else ""
            )
            result = self.effect_fence.run_authorized(
                "forge.land",
                ("forge.land",),
                self.review.land_review,
                ReviewLandRequest(_review_identity(url), expected_revision=head),
                root=self.root,
            )
        except (ReviewProviderError, ForgeProviderError, CapabilityAuthorizationError) as error:
            return f"{self.display_name} could not merge {label} automatically: {error}"
        except (OSError, StateCorruptionError) as error:
            return f"{self.display_name} could not record the merge of {label}: {error}"
        self._after_requested_merge(_landed_review(current, result, trigger=trigger))
        return f"Auto-merge: {_format_review_land_result(result)}"


def _allowed_conversation_id(client: object) -> ConversationId | None:
    if hasattr(client, "allowed_conversation_id"):
        return getattr(client, "allowed_conversation_id")
    config = getattr(client, "config", None)
    return getattr(config, "allowed_chat_id", None)


def _review_label(url: str) -> str:
    _repository, number = parse_review_url(url)
    return f"PR #{number}" if number else url


def _is_task_branch_review(record: ReviewRecord, tip: str) -> bool:
    """True when ``record``'s head is ``tip``, the pushed tip of a task's own branch.

    This is what makes a review the task's own: the task opened or pushed it
    from its workspace branch. A review URL its result only mentions is not.
    """

    head = record.versions[-1].revision.id if record.versions else ""
    return bool(tip) and head == tip


def _named_in_request(job: TaskJob, url: str) -> bool:
    """Whether ``job``'s own request names review ``url``; then it is not the task's."""

    return url in f"{job.text}\n{job.context}"


# "#N" in a task result; "PR#N" too. Not in a URL fragment or "&#N;".
_REVIEW_NUMBER_REFERENCE = re.compile(r"(?:(?<=\bPR)|(?<![\w/&#]))#(\d+)\b", re.IGNORECASE)
# Words before "#N" that make it a review reference ("PR #125", "pull request #125").
_REVIEW_REFERENCE_WORDS = frozenset({"pr", "prs", "request", "requests", "mr"})
# Words before "#N" that name something else ("task #83", "backlog #25").
_NON_REVIEW_REFERENCE_WORDS = frozenset(
    {"task", "tasks", "backlog", "item", "items", "issue", "issues", "step"}
)


def _review_numbers_in_text(text: str) -> tuple[int, ...]:
    """Review numbers ``text`` names as "PR #N" or a bare "#N", without repeats.

    Explicit "PR #N" and "pull request #N" come first, then bare "#N". A "#N"
    after "task", "backlog" or "issue" names something else and is skipped.
    These are only candidates: the caller must verify each one before it
    counts as a task's review.
    """

    explicit: list[int] = []
    bare: list[int] = []
    for match in _REVIEW_NUMBER_REFERENCE.finditer(text):
        before = text[max(0, match.start() - 32) : match.start()].split()
        word = before[-1].strip("([{\"'`*_:,").casefold() if before else ""
        number = int(match.group(1))
        if word in _REVIEW_REFERENCE_WORDS:
            explicit.append(number)
        elif word not in _NON_REVIEW_REFERENCE_WORDS:
            bare.append(number)
    return tuple(dict.fromkeys((*explicit, *bare)))


def _ended_task_review_note(
    job: TaskJob,
    reviews: tuple[str, ...],
    *,
    watching: bool,
    command_prefix: str = "/",
) -> str:
    """Tell the human a timed-out, failed or stopped task left open reviews.

    They are never merged automatically, so the note asks for a decision.
    """

    if job.status == "cancelled":
        ended = "Stopped"
    elif job.failure_code == "task_timeout":
        ended = "Timed out"
    else:
        ended = "Failed"
    opened = ", ".join(
        url if _review_label(url) == url else f"{_review_label(url)} ({url})"
        for url in reviews
    )
    watched = "; CI is being watched." if watching else "."
    retry = f"{command_prefix}task retry {job.id}"
    if len(reviews) == 1:
        _repository, number = parse_review_url(reviews[0])
        target = f"#{number}" if number else reviews[0]
        return (
            f"{ended} after opening {opened}{watched} The task did not finish, so the "
            "PR may be incomplete and is not merged automatically: it needs your "
            f"decision. Say 'merge {target}' to land it, or use {retry} to continue on it."
        )
    return (
        f"{ended} after opening {opened}{watched} The task did not finish, so these "
        "PRs may be incomplete and are not merged automatically: they need your "
        f"decision. Say 'merge #<number>' to land one, or use {retry} to continue on them."
    )


def _repository_from_remote_url(url: str) -> str:
    """``owner/name`` from an https, ssh or scp-style git remote URL."""

    text = url.strip()
    if "://" in text:
        path = urlsplit(text).path
    elif ":" in text:
        path = text.split(":", 1)[1]
    else:
        return ""
    path = path.strip("/")
    if path.endswith(".git"):
        path = path[: -len(".git")]
    return path if "/" in path else ""


def _landed_review(
    record: ReviewRecord,
    result: object = None,
    *,
    trigger: str = "",
) -> LandedReview:
    """What auto-update and evolution need to know about a review Enoch just landed.

    ``record`` is the review as inspected before landing; ``result`` is the
    forge's land result, which carries the landed revision.
    """

    metadata = record.identity.metadata
    number = metadata.get("number")
    url = record.identity.url
    _repository, parsed_number = parse_review_url(url)
    label = f"#{number or parsed_number}" if (number or parsed_number) else (url or record.identity.id)
    return LandedReview(
        label=label,
        url=url,
        repository=str(metadata.get("repository") or "").strip(),
        base_branch=str(metadata.get("base_branch") or "").strip(),
        revision=_land_result_revision(result),
        landed_at=_land_result_time(result),
        trigger=trigger,
    )


def _land_result_revision(result: object) -> str:
    """The landed revision of a forge land result, or "" unless it reported landed."""

    if not isinstance(result, ReviewLandResult) or result.status != LANDED:
        return ""
    return result.revision.id if result.revision is not None else ""


def _land_result_time(result: object) -> str:
    if not isinstance(result, ReviewLandResult) or result.status != LANDED:
        return ""
    return result.landed_at


def _review_identity(reference: str) -> ReviewIdentity:
    value = reference.strip()
    return ReviewIdentity(
        id=value,
        url=value if "://" in value else "",
    )
