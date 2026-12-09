"""Task dependencies in the application: settle the queue, notify, record outcomes.

EnochApplication inherits these methods from TaskDependenciesMixin. The rules
live in enoch.tasks.dependencies; this module wires them to the daemon:

- review outcomes reach the queue from the existing review tracking (the
  pending-merge watcher, CI watches and Enoch's own landings) through
  ``_record_review_outcome``;
- a review can also land or close where none of those sees it: merged by hand
  on the forge, while the daemon was down or restarting, or by a daemon still
  running code from before the dependency existed. ``_fill_in_review_outcomes``
  looks up only the reviews a waiting task needs that have no outcome, through
  the review provider under ``forge.inspect``, at most once per review every
  ``AWAITED_REVIEW_CHECK_INTERVAL_SECONDS`` and right after the daemon starts
  (the throttle lives in memory). There is no general polling loop;
- ``_settle_task_dependencies`` runs before the queue starts work. It fills in
  those outcomes, pauses a queued task whose earlier task failed or whose PR
  did not land, notifies the human once, and requeues a paused one whose
  dependency cleared;
- ``_stalled_dependents`` names the queued tasks that wait on an open PR
  nothing in Enoch is moving toward a merge, so the board lists them as
  needing the human;
- ``_dependency_resume_override`` tells ``/task resume <id>`` which earlier
  task a paused or still waiting task stops waiting for;
- ``chains_queued_work`` lets the conversation agent queue an approved ordered
  series in one message (``task --after=<id>`` in the reply turn).

enoch.app.core imports this module, so this module must not import
enoch.app.core.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from datetime import datetime, timedelta, timezone
import hashlib
import threading
import time

from enoch.app.activity import record_system_event as _record_system_event
from enoch.app.conversation import ConversationAction
from enoch.app.epoch import StaleDaemonEpoch
from enoch.app.merge_policy import RequestOptionError, split_request_options
from enoch.app.pending_merges import BOARD_CI, parse_review_url
from enoch.commands import retired_command_target
from enoch.providers.contracts import ReviewIdentity
from enoch.tasks.dependencies import (
    REVIEW_CLOSED,
    REVIEW_LANDED,
    AwaitedReview,
    awaited_reviews,
    dependency_index,
    review_key,
    stalled_reason,
)
from enoch.tasks.queue import TaskJob, TaskQueueStatus
from enoch.workflows.contracts import (
    WORKFLOW_FEATURE_TASK_DEPENDENCIES,
    TaskDependencyWorkflow,
    workflow_features,
)


# A review a waiting task needs is looked up at most this often.
AWAITED_REVIEW_CHECK_INTERVAL_SECONDS = 180.0
# Right after a task completes, the merge policy and CI watch for its PR are
# still being set up; until then its open PR is not called stalled.
STALLED_REVIEW_GRACE = timedelta(minutes=2)
# Review states that end a review, as the review provider reports them.
_LANDED_STATE = "landed"
_CLOSED_STATE = "closed"
_OPEN_STATE = "open"


class AwaitedReviewChecks:
    """Per-review throttle and the last state seen for awaited reviews.

    In memory only: a new daemon starts empty, so it looks every awaited
    review up once right away. Thread-safe; the main loop and the task worker
    both settle dependencies.
    """

    def __init__(
        self,
        *,
        interval_seconds: float = AWAITED_REVIEW_CHECK_INTERVAL_SECONDS,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self.interval_seconds = interval_seconds
        self._monotonic = monotonic
        self._lock = threading.Lock()
        self._checked: dict[str, float] = {}
        self._open: set[str] = set()

    def keep_only(self, keys: Iterable[str]) -> None:
        """Forget reviews no task waits for any more."""

        wanted = set(keys)
        with self._lock:
            for key in [key for key in self._checked if key not in wanted]:
                del self._checked[key]
            self._open &= wanted

    def claim(self, key: str) -> bool:
        """True (and the check is counted) when ``key`` is due for a look-up."""

        now = self._monotonic()
        with self._lock:
            last = self._checked.get(key)
            if last is not None and now - last < self.interval_seconds:
                return False
            self._checked[key] = now
            return True

    def observe(self, key: str, *, is_open: bool) -> None:
        with self._lock:
            if is_open:
                self._open.add(key)
            else:
                self._open.discard(key)

    def is_open(self, key: str) -> bool:
        with self._lock:
            return key in self._open


class TaskDependenciesMixin:
    """Task dependency methods of EnochApplication."""

    def _supports_task_dependencies(self) -> bool:
        return WORKFLOW_FEATURE_TASK_DEPENDENCIES in workflow_features(self.workflow) and isinstance(
            self.workflow, TaskDependencyWorkflow
        )

    def _awaited_review_checks(self) -> AwaitedReviewChecks:
        checks = self.__dict__.get("_awaited_review_checks_state")
        if checks is None:
            checks = self.__dict__.setdefault("_awaited_review_checks_state", AwaitedReviewChecks())
        return checks

    def _record_review_outcome(self, url: str, outcome: str) -> None:
        """Record how a review ended on the tasks that published it. Never raises.

        ``outcome`` is ``landed``, ``closed``, ``conflicts``,
        ``merge-cancelled`` or why its pending merge stopped; empty when it was
        asked to merge again.
        """

        url = (url or "").strip()
        if not url or not self._supports_task_dependencies():
            return
        try:
            updated = self.workflow.record_review_outcome(url, outcome)
        except StaleDaemonEpoch:
            raise
        except Exception as error:  # noqa: BLE001 - review tracking must continue
            _record_system_event(
                "task_review_outcome_failed",
                self.root,
                status="failed",
                details={"review": url, "outcome": outcome, "error": str(error)},
            )
            return
        if updated:
            _record_system_event(
                "task_review_outcome_recorded",
                self.root,
                details={
                    "review": url,
                    "outcome": outcome or "pending",
                    "task_ids": [job.id for job in updated],
                },
            )

    def _settle_task_dependencies(self) -> None:
        """Pause queued tasks whose earlier task did not land; requeue cleared ones.

        Missing review outcomes are filled in first. Each newly paused task is
        announced once. Never raises: the queue must keep running.
        """

        if not self._supports_task_dependencies():
            return
        self._fill_in_review_outcomes()
        try:
            settlement = self.workflow.settle_dependencies()
        except StaleDaemonEpoch:
            raise
        except Exception as error:  # noqa: BLE001 - the queue must keep running
            _record_system_event(
                "task_dependencies_failed", self.root, status="failed", details={"error": str(error)}
            )
            return
        if not settlement.paused and not settlement.requeued:
            return
        _record_system_event(
            "task_dependencies_settled",
            self.root,
            details={
                "paused": {str(job.id): job.dependency_reason for job in settlement.paused},
                "requeued": [job.id for job in settlement.requeued],
            },
        )
        for job in settlement.paused:
            self._notify_dependency_paused(job)

    def _fill_in_review_outcomes(self) -> None:
        """Record how awaited reviews ended when nothing in Enoch saw it. Never raises.

        Looks up only reviews a waiting task needs whose publishing task
        completed and that have no outcome, each at most once per interval. A
        landed or closed review is recorded through ``_record_review_outcome``;
        an open one is remembered for ``_stalled_dependents``. A lookup error
        becomes a system event and the queue keeps running.
        """

        try:
            awaited = awaited_reviews(self.workflow.inspect())
            checks = self._awaited_review_checks()
            checks.keep_only(review_key(review.url) for review in awaited)
            due: dict[str, list[AwaitedReview]] = {}
            for review in awaited:
                due.setdefault(review_key(review.url), []).append(review)
            for key, reviews in due.items():
                if checks.claim(key):
                    self._check_awaited_review(key, reviews, checks)
        except StaleDaemonEpoch:
            raise
        except Exception as error:  # noqa: BLE001 - the queue must keep running
            _record_system_event(
                "task_dependency_review_check_failed",
                self.root,
                status="failed",
                details={"error": str(error)},
            )

    def _check_awaited_review(
        self,
        key: str,
        reviews: list[AwaitedReview],
        checks: AwaitedReviewChecks,
    ) -> None:
        url = reviews[0].url
        details = {
            "review": url,
            "task_id": reviews[0].target_id,
            "waiting": [review.task_id for review in reviews],
        }
        try:
            self.authorization.require("forge.inspect", ("forge.inspect",))
            record = self.review.inspect_review(ReviewIdentity(id=url, url=url), self.root)
        except StaleDaemonEpoch:
            raise
        except Exception as error:  # noqa: BLE001 - retried after the interval
            _record_system_event(
                "task_dependency_review_check_failed",
                self.root,
                status="failed",
                details={**details, "error": str(error)},
            )
            return
        # Landed is final, so only the forge's own "landed" state counts (as
        # for /pr merge of an already merged review). An unknown state records
        # nothing and is not called open either.
        state = str(getattr(record, "state", "") or "")
        if state == _LANDED_STATE:
            outcome = REVIEW_LANDED
        elif state == _CLOSED_STATE:
            outcome = REVIEW_CLOSED
        else:
            checks.observe(key, is_open=state == _OPEN_STATE)
            return
        checks.observe(key, is_open=False)
        _record_system_event(
            "task_dependency_review_filled_in",
            self.root,
            details={**details, "outcome": outcome},
        )
        self._record_review_outcome(url, outcome)

    def _stalled_dependents(self, now: datetime | None = None) -> dict[int, str]:
        """Queued tasks waiting on an open PR nothing in Enoch moves toward a merge.

        Maps each task id to a short reason for the board, for example
        ``#93 PR #133 open, nothing merging it``. A PR is moving while it has
        a pending merge (PR auto-merge registers one when it applies) or a CI
        watch still running CI or a fix, or while its board status is CI
        running; such tasks stay off the board. A PR counts as open only once
        ``_fill_in_review_outcomes`` saw it open, and not within
        ``STALLED_REVIEW_GRACE`` of its task completing, while its merge and
        CI watch are still being set up. Reads cached state only, never the
        forge. Never raises.
        """

        if not self._supports_task_dependencies():
            return {}
        try:
            awaited = awaited_reviews(self.workflow.inspect())
            if not awaited:
                return {}
            checks = self._awaited_review_checks()
            moving = self._reviews_moving_toward_merge()
            moment = now or datetime.now(timezone.utc)
            stalled: dict[int, str] = {}
            for review in awaited:
                if review.task_id in stalled:
                    continue
                if not checks.is_open(review_key(review.url)):
                    continue
                if _review_refs(review.url) & moving:
                    continue
                completed = _parse_time(review.completed_at)
                if completed is not None and moment - completed < STALLED_REVIEW_GRACE:
                    continue
                stalled[review.task_id] = stalled_reason(review)
            return stalled
        except StaleDaemonEpoch:
            raise
        except Exception:  # noqa: BLE001 - the board must still render
            return {}

    def _reviews_moving_toward_merge(self) -> set[str]:
        """References of reviews Enoch is merging or whose CI it is still running."""

        moving: set[str] = set()
        for entry in self.pending_merges.entries():
            moving |= _review_refs(entry.url, entry.repository, entry.number)
        for watch in self.pending_merges.watches():
            if not watch.settled or watch.board_status in {"", BOARD_CI}:
                moving |= _review_refs(watch.url, watch.repository, watch.number)
        return moving

    def _dependency_resume_override(self, task_id: int) -> int | None:
        """The earlier task ``/task resume <task_id>`` stops waiting for, or None.

        For a task paused because its dependency is blocked, and for a queued
        task its dependency still holds (waiting for a PR to land, say).
        """

        job = self.workflow.find(task_id)
        if job is None or job.depends_on is None:
            return None
        if job.dependency_blocked:
            return job.depends_on
        if job.status != "pending" or not self._supports_task_dependencies():
            return None
        if dependency_index(self.workflow.inspect()).holds(job):
            return job.depends_on
        return None

    def _notify_dependency_paused(self, job: TaskJob) -> None:
        reason = job.dependency_reason or "its dependency did not land"
        digest = hashlib.sha256(reason.encode("utf-8")).hexdigest()[:12]
        error = self._safe_send_message(
            job.chat_id,
            dependency_paused_message(job, command_prefix=self.command_prefix),
            notification_key=f"task:{job.id}:dependency-paused:{digest}",
            thread_id=job.thread_id,
        )
        if error:
            _record_system_event(
                "task_dependency_notice_failed",
                self.root,
                status="failed",
                details={"task_id": job.id, "error": error},
            )

    def _dependencies_admit_work(self, status: TaskQueueStatus) -> bool:
        """Whether some queued task may start as far as dependencies go.

        False only when every queued task waits for an earlier one, so the
        worker is not started just to find nothing to do.
        """

        if not status.pending:
            return False
        if all(job.depends_on is None for job in status.pending):
            return True
        index = dependency_index(status)
        return any(index.state(job).allows_start for job in status.pending)


def chains_queued_work(action: ConversationAction) -> bool:
    """Whether ``action`` queues the next step of a series (``task --after=<id>``).

    After accepted work the agent's reply turn takes no other action; this one
    may run there, so an approved ordered series is queued in one go. A retired
    ``do`` action runs as ``task``, so ``do --after=<id>`` chains too.
    """

    if (retired_command_target(action.command) or action.command) != "task":
        return False
    try:
        return split_request_options(action.argument).after is not None
    except RequestOptionError:
        return False


def dependency_paused_message(job: TaskJob, *, command_prefix: str = "/") -> str:
    """The one notice for a task paused because its earlier task did not land."""

    reason = job.dependency_reason or "its dependency did not land"
    return (
        f"⏸ #{job.id} paused: {reason}. It needs you: "
        f"{command_prefix}task resume {job.id} runs it anyway, "
        f"{command_prefix}task cancel {job.id} drops it."
    )


def _review_refs(url: str, repository: str = "", number: int = 0) -> set[str]:
    """Comparable references to one review: its URL key and ``owner/name#N``."""

    refs: set[str] = set()
    key = review_key(url or "")
    if key:
        refs.add(key)
    parsed_repository, parsed_number = parse_review_url(url or "")
    repository = (repository or parsed_repository).strip().casefold()
    number = number or parsed_number
    if repository and number:
        refs.add(f"{repository}#{number}")
    return refs


def _parse_time(value: str) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed
