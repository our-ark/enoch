"""Task-reply signal methods of EnochApplication.

EnochApplication inherits these methods from TaskSignalsMixin. They capture
task-regression and CI fix signals from a task reply, queue automatic CI fix
tasks, start CI watches on reviews a completed task published, and apply
task-regression signals to the task workflow. enoch.app.core imports this
module, so this module must not import enoch.app.core.
"""

from __future__ import annotations

from enoch.app.activity import record_system_event as _record_system_event
from enoch.app.ci_repair import extract_ci_fix_results, record_ci_fix_result
from enoch.app.execution_context import (
    CURRENT_REGRESSION_SIGNALS as _CURRENT_REGRESSION_SIGNALS,
    CURRENT_TASK_ID as _CURRENT_TASK_ID,
)
from enoch.app.reviews import CI_REPAIR_TRIGGER
from enoch.prompt_append import TaskRegressionSignal, extract_task_regression_signals
from enoch.providers.contracts import ConversationId
from enoch.state import StateCorruptionError
from enoch.tasks.queue import TaskJob


class TaskSignalsMixin:
    """Task-reply signal methods of EnochApplication."""

    def _capture_task_regression_signals(self, reply: str) -> str:
        # Every task reply passes through here, so CI fix results are captured
        # (and hidden from the visible reply) at the same point.
        reply = self._capture_ci_fix_signals(reply)
        result = extract_task_regression_signals(reply)
        if result.signals:
            _CURRENT_REGRESSION_SIGNALS.set(
                (*_CURRENT_REGRESSION_SIGNALS.get(), *result.signals)
            )
        return result.visible_reply

    def _capture_ci_fix_signals(self, reply: str) -> str:
        """Record a CI fix task's reported result for the pending-merge watcher.

        The watcher accepts a pushed head only when it is exactly the head this
        task reported, so the result is stored against the running task id.
        """

        extraction = extract_ci_fix_results(reply)
        task_id = _CURRENT_TASK_ID.get()
        if extraction.results and task_id is not None:
            try:
                record_ci_fix_result(task_id, extraction.results[-1], self.root)
            except (OSError, StateCorruptionError) as error:
                _record_system_event(
                    "ci_fix_result_record_failed",
                    self.root,
                    status="failed",
                    details={"task_id": task_id, "error": str(error)},
                )
        return extraction.visible_reply if extraction.results else reply

    def _queue_ci_fix_task(
        self,
        chat_id: ConversationId,
        request: str,
        idempotency_key: str,
    ) -> int:
        """Queue one automatic CI fix task at the front of the task queue."""

        job = self.workflow.enqueue(
            chat_id,
            request,
            mode="front",
            source="task",
            initiated_by="agent",
            event_actor="system",
            trigger=CI_REPAIR_TRIGGER,
            idempotency_key=idempotency_key,
            **self._profile_task_options(),
        )
        self._maybe_start_task_worker()
        return job.id

    def _task_status_for(self, task_id: int) -> str | None:
        job = self.workflow.find(task_id)
        return job.status if job is not None else None

    def _watch_published_reviews(self, job: TaskJob) -> None:
        """Watch CI on reviews a completed task published (never merged without a request).

        Only reviews attributed to the task count: a review URL its result
        merely mentions is never on ``job.review_urls``.
        """

        for url in self._published_reviews(job):
            try:
                self.pending_merges.watch_review(job.chat_id, url, job.id)
            except Exception as error:  # noqa: BLE001 - watching must not fail the task
                _record_system_event(
                    "ci_watch_start_failed",
                    self.root,
                    status="failed",
                    details={"task_id": job.id, "url": url, "error": str(error)},
                )

    def _apply_task_regression_signals(
        self,
        signals: tuple[TaskRegressionSignal, ...],
        *,
        current_task_id: int | None = None,
        allow_resolution: bool = True,
    ) -> None:
        for signal in signals:
            if signal.task_id == current_task_id:
                continue
            task = self.workflow.find(signal.task_id)
            if task is None:
                continue
            if task.status == "completed":
                task = self.workflow.regress(
                    signal.task_id,
                    result=signal.reason,
                    event_actor="agent",
                    trigger="agent-regression-signal",
                )
                if task is None:
                    continue
            elif task.status != "regressed":
                continue
            if not allow_resolution or not signal.resolution:
                continue
            related_task_id = signal.fix_task_id
            if signal.resolution == "forward-fixed" and related_task_id is None:
                related_task_id = current_task_id
            self.workflow.resolve_regression(
                signal.task_id,
                signal.resolution,
                result=signal.reason,
                event_actor="agent",
                trigger="agent-regression-signal",
                related_task_id=related_task_id,
            )
