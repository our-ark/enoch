"""Task dependencies: a queued task that waits for one earlier task.

A task may record one earlier task it depends on (``TaskJob.depends_on``, set
with ``/task --after=<id>``). This module decides from the queue state alone
what that dependency means for the task:

- ``ready``: the earlier task completed and every review it published has
  landed, or it completed without publishing a review. The task runs
  normally.
- ``waiting``: the earlier task has not finished yet, or one of its reviews is
  still on its way (CI running, a pending merge, or a merge nobody asked for
  yet). The task stays queued; later tasks without a dependency may start
  before it. ``/task resume <id>`` runs it without waiting
  (``DependencyIndex.holds``).
- ``blocked``: the earlier task failed, timed out, was stopped, cancelled or
  reverted, completed with work it never published, or one of its reviews was
  closed without merging, hit a merge conflict, or had its pending merge
  stopped or cancelled. The queue moves the task to Paused with a short reason
  (``DEPENDENCY_PAUSE_TRIGGER``). It needs the human, who resumes it (run
  anyway) or cancels it.

A retry stands in for the task it retries: the dependency follows the newest
retry that was not cancelled. So after ``/task retry`` of a failed step, the
steps after it go back to waiting and continue once the retry lands.

How each review ended is recorded on the task that published it
(``TaskJob.review_outcomes``) by Enoch's existing review tracking: the
pending-merge watcher, CI watches, and Enoch's own landings. A review can also
end where none of them sees it (merged by hand on the forge, or while the
daemon was down or ran older code). ``awaited_reviews`` lists the reviews a
waiting task needs that have no outcome yet, so the application can look those
up (enoch.app.task_dependencies). Nothing here talks to a forge.

Tasks without a dependency are never affected.

This module must not import ``enoch.tasks.queue`` at module level: the queue
imports it.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
import re
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

if TYPE_CHECKING:  # pragma: no cover - typing only
    from enoch.tasks.queue import TaskJob, TaskQueueStatus


# Pause trigger of a task whose dependency is blocked. Such a task needs the
# human: automatic resumes (runtime access, restarts, ``resume all``) skip it,
# and it never holds the rest of the queue.
DEPENDENCY_PAUSE_TRIGGER = "dependency-blocked"
# Event trigger when a blocked dependency clears (for example the earlier task
# was retried, or its review landed after all) and the task is queued again.
DEPENDENCY_CLEARED_TRIGGER = "dependency-cleared"

# Dependency states.
NONE = "none"
READY = "ready"
WAITING = "waiting"
BLOCKED = "blocked"

# Review outcomes recorded on the task that published the review. Anything
# other than ``landed`` means the review did not land; the pending-merge
# watcher's stop reasons ("timeout", "foreign-head", ...) are recorded as is.
REVIEW_LANDED = "landed"
REVIEW_CLOSED = "closed"
REVIEW_CONFLICTS = "conflicts"
REVIEW_MERGE_CANCELLED = "merge-cancelled"

# Short wording of a review outcome for the board, /queue and /task show.
_OUTCOME_LABELS = {
    REVIEW_CLOSED: "closed without merging",
    REVIEW_CONFLICTS: "merge conflict",
    REVIEW_MERGE_CANCELLED: "merge cancelled",
    "timeout": "merge timed out",
    "foreign-head": "new commits pushed",
    "draft": "marked draft",
    "ci-failed": "CI red",
    "fix-attempts-exhausted": "CI red, fixes used up",
    "main-failure": "CI fails on base too",
    "update-failed": "branch update failed",
    "cannot-update": "out of date, can't update",
    "tracking-timeout": "no longer tracked",
}
# Statuses of an earlier task that completed its work.
_COMPLETED_STATUSES = frozenset({"completed", "regressed", "forward-fixed"})
_WAITING_LABELS = {
    "pending": "queued",
    "running": "running",
    "paused": "paused",
    "awaiting_completion": "awaiting completion",
}
_REVIEW_NUMBER = re.compile(r"/(?:pull|pulls|merge_requests)/(\d+)/?$")


@dataclass(frozen=True)
class DependencyState:
    """What a task's dependency means right now.

    ``reason`` is short, for example ``#94 failed`` or ``#94 PR #91 merge
    conflict``. ``target_id`` is the task actually waited on: the earlier task
    itself, or the newest retry standing in for it.
    """

    state: str
    reason: str = ""
    target_id: int | None = None

    @property
    def allows_start(self) -> bool:
        return self.state in {NONE, READY}


@dataclass(frozen=True)
class DependencySettlement:
    """Tasks one settle step moved: newly paused, and queued again."""

    paused: tuple["TaskJob", ...] = ()
    requeued: tuple["TaskJob", ...] = ()


@dataclass(frozen=True)
class AwaitedReview:
    """A review a queued task waits for, with no recorded outcome yet.

    ``task_id`` is the waiting task; ``target_id`` published ``url`` (the
    earlier task, or the retry standing in for it) and has completed.
    ``label`` names both for a short reason, for example ``#93 PR #133``.
    """

    task_id: int
    target_id: int
    url: str
    label: str
    # When the publishing task completed (ISO time), or "".
    completed_at: str = ""


class DependencyIndex:
    """Evaluates dependencies against one snapshot of every task in the queue."""

    def __init__(self, jobs: Iterable["TaskJob | None"]) -> None:
        self._by_id: dict[int, TaskJob] = {}
        self._retries: dict[int, list[TaskJob]] = defaultdict(list)
        for job in jobs:
            if job is None:
                continue
            self._by_id[job.id] = job
            if job.parent_task_id is not None:
                self._retries[job.parent_task_id].append(job)

    def find(self, task_id: int) -> "TaskJob | None":
        return self._by_id.get(task_id)

    def target(self, task_id: int) -> "TaskJob | None":
        """``task_id``, or the newest non-cancelled retry standing in for it."""

        current = self._by_id.get(task_id)
        seen: set[int] = set()
        while current is not None and current.id not in seen:
            seen.add(current.id)
            retries = [job for job in self._retries.get(current.id, ()) if job.status != "cancelled"]
            if not retries:
                break
            current = max(retries, key=lambda job: job.id)
        return current

    def state(self, job: "TaskJob") -> DependencyState:
        if job.depends_on is None or job.dependency_overridden:
            return DependencyState(NONE)
        target = self.target(job.depends_on)
        if target is None:
            return DependencyState(BLOCKED, f"#{job.depends_on} is missing", job.depends_on)
        return _target_state(target, label=_task_label(job.depends_on, target))

    def holds(self, job: "TaskJob") -> bool:
        """Whether ``job`` is queued but may not start yet because of its dependency.

        ``/task resume <id>`` releases such a task: it then runs without waiting.
        """

        return (
            job.status == "pending"
            and job.depends_on is not None
            and not job.dependency_overridden
            and not self.state(job).allows_start
        )

    def awaited_reviews(self, jobs: Iterable["TaskJob"]) -> tuple[AwaitedReview, ...]:
        """Reviews the queued ``jobs`` wait for whose outcome nobody recorded.

        Only for a task that is waiting (not blocked) on an earlier task that
        has completed: every review that task published either landed or has
        no outcome yet, and the ones without an outcome are returned, in queue
        order. Tasks without a dependency, or already resumed past it, are
        skipped.
        """

        awaited: list[AwaitedReview] = []
        for job in jobs:
            if job.status != "pending" or job.depends_on is None or job.dependency_overridden:
                continue
            state = self.state(job)
            if state.state != WAITING or state.target_id is None:
                continue
            target = self.find(state.target_id)
            if target is None or target.status not in _COMPLETED_STATUSES:
                continue
            outcomes = {review_key(url): outcome for url, outcome in target.review_outcomes.items()}
            label = _task_label(job.depends_on, target)
            for url in published_reviews(target):
                if outcomes.get(review_key(url)):
                    continue
                awaited.append(
                    AwaitedReview(
                        task_id=job.id,
                        target_id=target.id,
                        url=url,
                        label=f"{label} {_review_label(url)}",
                        completed_at=target.completed_at,
                    )
                )
        return tuple(awaited)

    def describe(self, job: "TaskJob") -> str:
        """One line for ``/task show`` and ``/queue``; empty without a dependency.

        For example ``#94 (waiting: #94 PR #91 not landed yet)``.
        """

        if job.depends_on is None:
            return ""
        if job.dependency_overridden:
            return f"#{job.depends_on} (resumed to run without waiting)"
        if job.dependency_blocked:
            return f"#{job.depends_on} (paused: {job.dependency_reason or 'dependency blocked'})"
        if job.status != "pending":
            return f"#{job.depends_on}"
        state = self.state(job)
        return f"#{job.depends_on} ({state.state}: {state.reason})" if state.reason else f"#{job.depends_on}"


def dependency_index(status: "TaskQueueStatus") -> DependencyIndex:
    """A dependency index over every task in a queue snapshot."""

    return DependencyIndex(
        (status.running, *status.pending, *status.paused, *status.awaiting, *status.history)
    )


def dependency_state(job: "TaskJob", jobs: Iterable["TaskJob | None"]) -> DependencyState:
    """Evaluate ``job``'s dependency against ``jobs`` (every task in the queue)."""

    return DependencyIndex(jobs).state(job)


def awaited_reviews(status: "TaskQueueStatus") -> tuple[AwaitedReview, ...]:
    """Reviews queued tasks wait for that have no recorded outcome (see ``AwaitedReview``)."""

    if not any(job.depends_on is not None for job in status.pending):
        return ()
    return dependency_index(status).awaited_reviews(status.pending)


def stalled_reason(review: AwaitedReview) -> str:
    """Short reason for a task waiting on an open PR that nothing is merging.

    For example ``#93 PR #133 open, nothing merging it``.
    """

    return f"{review.label} open, nothing merging it"


def review_outcome_label(outcome: str) -> str:
    """Short wording of a review outcome, e.g. ``merge conflict``."""

    if outcome == REVIEW_LANDED:
        return "landed"
    if not outcome:
        return "not landed yet"
    return _OUTCOME_LABELS.get(outcome, f"merge stopped ({outcome})")


def published_reviews(job: "TaskJob") -> tuple[str, ...]:
    """Reviews ``job`` published, not ones its own request names.

    The same rule the merge policy uses: a review the request names belongs to
    someone else (for example the PR a CI fix task repairs).
    """

    request = f"{job.text}\n{job.context}"
    return tuple(url for url in job.review_urls if url not in request)


def review_key(url: str) -> str:
    """Comparable form of a review URL: no scheme case, query, fragment or trailing slash."""

    text = url.strip()
    if not text:
        return ""
    parts = urlsplit(text)
    if not parts.netloc:
        return text.rstrip("/").casefold()
    return f"{parts.netloc}{parts.path}".rstrip("/").casefold()


def _target_state(target: "TaskJob", *, label: str) -> DependencyState:
    status = target.status
    if status == "failed":
        ended = "timed out" if target.failure_code == "task_timeout" else "failed"
        return DependencyState(BLOCKED, f"{label} {ended}", target.id)
    if status == "cancelled":
        ended = "was stopped" if target.started_at else "was cancelled"
        return DependencyState(BLOCKED, f"{label} {ended}", target.id)
    if status == "reverted":
        return DependencyState(BLOCKED, f"{label} was reverted", target.id)
    if status not in _COMPLETED_STATUSES:
        waiting = _WAITING_LABELS.get(status, status or "not finished")
        return DependencyState(WAITING, f"{label} {waiting}", target.id)
    reviews = published_reviews(target)
    if not reviews:
        if _unpublished_work(target):
            return DependencyState(BLOCKED, f"{label} work not published", target.id)
        return DependencyState(READY, f"{label} completed without a PR", target.id)
    outcomes = {review_key(url): outcome for url, outcome in target.review_outcomes.items()}
    waiting_on = ""
    for url in reviews:
        outcome = outcomes.get(review_key(url), "")
        if outcome == REVIEW_LANDED:
            continue
        if outcome:
            return DependencyState(
                BLOCKED, f"{label} {_review_label(url)} {review_outcome_label(outcome)}", target.id
            )
        waiting_on = waiting_on or url
    if waiting_on:
        return DependencyState(WAITING, f"{label} {_review_label(waiting_on)} not landed yet", target.id)
    return DependencyState(READY, f"{label} PR landed", target.id)


def _unpublished_work(job: "TaskJob") -> bool:
    """A completed task whose revision was captured but never published as a review."""

    from enoch.tasks.queue import task_has_unpublished_revision

    return task_has_unpublished_revision(job)


def _task_label(depends_on: int, target: "TaskJob") -> str:
    if target.id == depends_on:
        return f"#{depends_on}"
    return f"#{target.id} (retry of #{depends_on})"


def _review_label(url: str) -> str:
    match = _REVIEW_NUMBER.search(url.strip())
    return f"PR #{match.group(1)}" if match else "its PR"
