"""Task dependencies in the application: settle the queue, notify, record outcomes.

EnochApplication inherits these methods from TaskDependenciesMixin. The rules
live in enoch.tasks.dependencies; this module wires them to the daemon:

- review outcomes reach the queue from the existing review tracking (the
  pending-merge watcher, CI watches and Enoch's own landings) through
  ``_record_review_outcome``; nothing here polls a forge;
- ``_settle_task_dependencies`` runs before the queue starts work. It pauses a
  queued task whose earlier task failed or whose PR did not land, notifies the
  human once, and requeues a paused one whose dependency cleared;
- ``chains_queued_work`` lets the conversation agent queue an approved ordered
  series in one message (``task --after=<id>`` in the reply turn).

enoch.app.core imports this module, so this module must not import
enoch.app.core.
"""

from __future__ import annotations

import hashlib

from enoch.app.activity import record_system_event as _record_system_event
from enoch.app.conversation import ConversationAction
from enoch.app.epoch import StaleDaemonEpoch
from enoch.app.merge_policy import RequestOptionError, split_request_options
from enoch.tasks.dependencies import dependency_index
from enoch.tasks.queue import TaskJob, TaskQueueStatus
from enoch.workflows.contracts import (
    WORKFLOW_FEATURE_TASK_DEPENDENCIES,
    TaskDependencyWorkflow,
    workflow_features,
)


class TaskDependenciesMixin:
    """Task dependency methods of EnochApplication."""

    def _supports_task_dependencies(self) -> bool:
        return WORKFLOW_FEATURE_TASK_DEPENDENCIES in workflow_features(self.workflow) and isinstance(
            self.workflow, TaskDependencyWorkflow
        )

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

        Each newly paused task is announced once. Never raises: the queue must
        keep running.
        """

        if not self._supports_task_dependencies():
            return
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
    may run there, so an approved ordered series is queued in one go.
    """

    if action.command != "task":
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
