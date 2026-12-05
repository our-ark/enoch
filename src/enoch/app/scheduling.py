"""Scheduling methods of EnochApplication: backlog, cron and the task worker.

EnochApplication inherits these methods from SchedulingMixin. The backlog and
cron state lives in enoch.backlog and enoch.cron, and the --after dependency
handling in enoch.app.task_dependencies. enoch.app.core imports this module,
so this module must not import enoch.app.core.
"""

from __future__ import annotations

import threading
import time

from enoch.backlog import (
    BacklogItem,
    add_backlog_item,
    backlog_item,
    next_backlog_item,
    promote_backlog_item,
    remove_backlog_item,
    reprioritize_backlog_item,
)
from enoch.cron import (
    CronJob,
    add_cron_job,
    cancel_cron_job,
    claim_due_cron_jobs,
    cron_scheduler_wait_seconds,
    cron_task_admission,
    find_cron_job,
    pause_cron_job,
    resume_cron_job,
    request_cron_job_run,
    parse_cron_interval,
    record_cron_task,
)
from enoch.embedding import (
    PendingTaskExecutionResult,
    PendingTaskStopReason,
)
from enoch.app.epoch import (
    StaleDaemonEpoch,
    require_current_daemon_epoch,
)
from enoch.workflows import WorkflowEngineError
from enoch.providers.contracts import (
    ConversationId,
    normalize_conversation_id,
)
from enoch.providers.authorization import CapabilityAuthorizationError
from enoch.providers.registry import ProviderError
from enoch.extensions import AgentExtensionError
from enoch.extensions.schedules import (
    ExtensionScheduleStatus,
    claim_due_extension_schedules,
    extension_schedule_wait_seconds,
    record_extension_schedule_failure,
    record_extension_schedule_task,
)
from enoch.tasks.queue import TaskJob
from enoch.app.models import WorkStatusMessage
from enoch.app.execution_context import event_idempotency_key as _event_idempotency_key
from enoch.app.parsing import (
    backlog_item_id as _backlog_item_id,
    backlog_priority_and_request as _backlog_priority_and_request,
    backlog_priority_update as _backlog_priority_update,
    cron_job_id as _cron_job_id,
    cron_daily_request as _cron_daily_request,
    parse_chat_command as _parse_chat_command,
)
from enoch.app.presentation import (
    backlog_usage as _backlog_usage,
    cron_usage as _cron_usage,
)
from enoch.app.reviews import CI_REPAIR_TRIGGER, _allowed_conversation_id
from enoch.app.reporting import (
    _format_backlog_report,
    _format_cron_report,
    _format_cron_cadence,
    _format_cron_next_run,
    _format_cron_details,
)


CI_FIX_TRIGGERS = frozenset({CI_REPAIR_TRIGGER})


class SchedulingMixin:
    """Backlog, cron and task worker scheduling methods of EnochApplication."""

    def _start_cron_scheduler(self) -> None:
        with self._cron_scheduler_lock:
            if self._stopping:
                return
            if (
                self._cron_scheduler_thread is not None
                and self._cron_scheduler_thread.is_alive()
            ):
                return
            self._cron_scheduler_stop.clear()
            self._cron_scheduler_wake.clear()
            self._cron_scheduler_thread = threading.Thread(
                target=self._run_cron_scheduler,
                name="enoch-cron-scheduler",
                daemon=True,
            )
            self._cron_scheduler_thread.start()

    def _stop_cron_scheduler(self, timeout_seconds: float = 7.0) -> None:
        self._cron_scheduler_stop.set()
        self._cron_scheduler_wake.set()
        with self._cron_scheduler_lock:
            worker = self._cron_scheduler_thread
        if (
            worker is not None
            and worker is not threading.current_thread()
            and worker.is_alive()
        ):
            worker.join(timeout=max(0.0, timeout_seconds))
        with self._cron_scheduler_lock:
            if (
                self._cron_scheduler_thread is worker
                and (worker is None or not worker.is_alive())
            ):
                self._cron_scheduler_thread = None

    def _run_cron_scheduler(self) -> None:
        while not self._stopping and not self._cron_scheduler_stop.is_set():
            self._cron_scheduler_wake.clear()
            try:
                require_current_daemon_epoch(self.daemon_epoch, self.root)
                self._enqueue_due_cron_jobs()
                self._enqueue_due_extension_schedules()
                self._maybe_start_task_worker()
                wait_seconds = min(
                    cron_scheduler_wait_seconds(self.root),
                    extension_schedule_wait_seconds(self.root),
                )
            except StaleDaemonEpoch:
                return
            except Exception as error:
                print(f"Enoch cron scheduler error: {error}")
                wait_seconds = 1.0
            self._cron_scheduler_wake.wait(timeout=wait_seconds)

    def _backlog(self, chat_id: int, text: str) -> str:
        command, argument = _parse_chat_command(text)
        if command != "/backlog":
            return _backlog_usage()
        if not argument:
            return _format_backlog_report(self.root)

        first, _separator, rest = argument.partition(" ")
        subcommand = first.lower()
        if subcommand == "cancel":
            return "Use /backlog remove <id> to remove a pending backlog item."
        if subcommand == "remove":
            item_id = _backlog_item_id(rest)
            if item_id is None:
                return "Use /backlog remove <id> to remove a pending backlog item."
            removed = remove_backlog_item(item_id, self.root)
            if removed is None:
                return f"{self.display_name} could not remove backlog #{item_id}. It may already be promoted, removed, or missing."
            return f"Removed backlog #{removed.id}."
        if subcommand == "priority":
            item_id, priority = _backlog_priority_update(rest)
            if item_id is None or priority is None:
                return "Use /backlog priority <id> p0|p1|p2 to reprioritize a pending backlog item."
            try:
                updated = reprioritize_backlog_item(item_id, priority, self.root)
            except ValueError as error:
                return str(error)
            if updated is None:
                return f"{self.display_name} could not reprioritize backlog #{item_id}. It may already be promoted, removed, or missing."
            return f"Backlog #{updated.id} priority is now {updated.priority}."
        if subcommand == "promote":
            item_id = _backlog_item_id(rest)
            if item_id is None:
                return "Use /backlog promote <id> to move a pending backlog item into the active task queue."
            try:
                job = self._promote_backlog_item_to_queue(item_id)
            except (OSError, ValueError, RuntimeError) as error:
                return f"{self.display_name} could not promote backlog #{item_id}: {error}"
            if job is None:
                return f"{self.display_name} could not promote backlog #{item_id}. It may already be promoted, removed, or missing."
            return f"Promoted backlog #{item_id} to task #{job.id}."

        try:
            priority, request = _backlog_priority_and_request(argument)
        except ValueError as error:
            return str(error)
        if not request:
            return _backlog_usage()
        snapshot = self._resolve_task_context_snapshot(chat_id, request)
        if snapshot.error:
            return f"{self.display_name} could not prepare conversation context for that backlog item yet: {snapshot.error}"
        if snapshot.clarification:
            return f"{self.display_name} needs one clarification before adding that to the backlog: {snapshot.clarification}"
        try:
            item = add_backlog_item(
                chat_id,
                request,
                self.root,
                priority=priority,
                context=snapshot.context,
                context_source=snapshot.source,
                idempotency_key=_event_idempotency_key("backlog-add"),
            )
        except (OSError, ValueError):
            return f"{self.display_name} could not add that backlog item."
        return f"Backlog #{item.id} [{item.priority}] saved. {self.display_name} will promote it when the task queue is idle."

    def _cron(self, chat_id: ConversationId, text: str) -> str:
        command, argument = _parse_chat_command(text)
        if command != "/cron":
            return _cron_usage(command_prefix=self.command_prefix)
        chat_id = normalize_conversation_id(chat_id)
        if chat_id is None:
            return "Cron requires a bound chat; no destination will be guessed."
        if not argument:
            return _format_cron_report(self.root, chat_id=chat_id)

        first, _separator, rest = argument.partition(" ")
        subcommand = first.lower()
        if subcommand == "cancel":
            job_id = _cron_job_id(rest)
            if job_id is None:
                return f"Use {self.command_prefix}cron cancel <id> to cancel a scheduled job."
            cancelled = cancel_cron_job(job_id, self.root, chat_id=chat_id)
            if cancelled is None:
                return f"{self.display_name} could not cancel cron #{job_id}. It may already be cancelled or missing."
            self._cron_scheduler_wake.set()
            return f"Cancelled cron #{cancelled.id}."
        if subcommand in {"pause", "resume", "run-now", "show"}:
            job_id = _cron_job_id(rest) if len(rest.split()) == 1 else None
            if job_id is None:
                return f"Use {self.command_prefix}cron {subcommand} <id>."
            operations = {
                "pause": pause_cron_job, "resume": resume_cron_job,
                "run-now": request_cron_job_run, "show": find_cron_job,
            }
            options = {"chat_id": chat_id}
            if subcommand == "run-now":
                options["idempotency_key"] = _event_idempotency_key("cron-run-now")
            try:
                job = operations[subcommand](job_id, self.root, **options)
            except ValueError as error:
                return str(error)
            if job is None:
                return f"Cron #{job_id} is missing from this chat or unavailable for {subcommand}."
            if subcommand == "show":
                return _format_cron_details(job)
            self._cron_scheduler_wake.set()
            label = {"pause": "Paused", "resume": "Resumed", "run-now": "Requested run-now for"}[subcommand]
            return f"{label} cron #{job.id}.\nNext run: {_format_cron_next_run(job)}"
        if subcommand not in {"every", "daily"}:
            return _cron_usage(command_prefix=self.command_prefix)

        daily_time, timezone_name, interval_seconds = "", "UTC", 0
        try:
            if subcommand == "daily":
                daily_time, timezone_name, request = _cron_daily_request(rest, command_prefix=self.command_prefix)
            else:
                interval_text, _space, request = rest.partition(" ")
                if not interval_text or not request.strip():
                    return f"Use {self.command_prefix}cron every <interval> <request> to schedule recurring work."
                interval_seconds = parse_cron_interval(interval_text)
        except ValueError as error:
            return str(error)
        snapshot = self._resolve_task_context_snapshot(chat_id, request)
        if snapshot.codex_unavailable_reason:
            return (
                f"{self.display_name} could not prepare conversation context for that scheduled "
                f"job, so no cron job was created: {snapshot.codex_unavailable_reason}"
            )
        if snapshot.error:
            return f"{self.display_name} could not prepare conversation context for that scheduled job yet: {snapshot.error}"
        if snapshot.clarification:
            return f"{self.display_name} needs one clarification before scheduling that job: {snapshot.clarification}"
        try:
            job = add_cron_job(
                chat_id,
                request,
                interval_seconds,
                self.root,
                context=snapshot.context,
                context_source=snapshot.source,
                idempotency_key=_event_idempotency_key("cron-add"),
                cadence="daily" if subcommand == "daily" else "interval",
                daily_time=daily_time,
                timezone=timezone_name,
            )
        except (OSError, ValueError):
            return f"{self.display_name} could not schedule that cron job."
        self._cron_scheduler_wake.set()
        return "\n".join(
            [
                f"Cron #{job.id} scheduled {_format_cron_cadence(job)}.",
                f"Next run: {_format_cron_next_run(job)}",
            ]
        )

    def _maybe_start_task_worker(self) -> None:
        if not self._stopping:
            # A queued task whose earlier task failed or did not land pauses
            # (the human hears once); one whose dependency cleared is requeued.
            self._settle_task_dependencies()
        with self._task_worker_lock:
            if self._stopping:
                return
            # A pending restart holds new work; it starts once the queue is idle.
            if self.restarts.restart_if_idle():
                return
            # So does an automatic update after a merge; run_once runs it.
            if self._auto_update_holds_work():
                return
            if self._task_worker is not None and self._task_worker.is_alive():
                return
            status = self.workflow.inspect()
            if status.running is not None or status.paused_count:
                return
            # Land before next: while a task's review is still merging, only
            # its CI fix tasks may start, and nothing is promoted from backlog.
            # The same holds while an update waits for another merge to land.
            if self._land_hold() is not None or self._auto_update_admits_only_ci_fixes():
                if not any(_is_ci_fix_task(job) for job in status.pending):
                    return
            elif status.pending_count == 0 and self._promote_next_backlog_if_idle() is None:
                return
            elif status.pending_count and not self._dependencies_admit_work(status):
                # Every queued task waits for an earlier task's PR to land.
                return
            self._task_worker = threading.Thread(
                target=self._run_task_worker,
                name="enoch-task-worker",
                daemon=True,
            )
            self._task_worker.start()

    def _run_task_worker(self) -> None:
        try:
            self._drain_pending_tasks(
                max_tasks=None, promote_backlog=True, reconcile_schedules=True,
            )
        except StaleDaemonEpoch:
            return

    def _drain_pending_tasks(
        self, *, max_tasks: int | None, promote_backlog: bool,
        reconcile_schedules: bool,
    ) -> PendingTaskExecutionResult:
        task_ids: list[int] = []
        reason: PendingTaskStopReason
        while True:
            self.effect_fence.require_current()
            if self._stopping:
                reason = "stopping"
                break
            if self.restarts.restart_if_idle():
                reason = "restart"
                break
            if self._auto_update_holds_work():
                reason = "update"
                break
            status = self.workflow.inspect()
            if status.paused_count:
                reason = "paused"
                break
            if status.running is not None:
                reason = "busy"
                break
            if max_tasks is not None and len(task_ids) >= max_tasks:
                reason = "limit"
                break
            self._settle_task_dependencies()
            if self._land_hold() is not None:
                job = self.workflow.start_next(triggers=CI_FIX_TRIGGERS)
                if job is None:
                    reason = "review"
                    break
            elif self._auto_update_admits_only_ci_fixes():
                job = self.workflow.start_next(triggers=CI_FIX_TRIGGERS)
                if job is None:
                    reason = "update"
                    break
            else:
                job = self.workflow.start_next()
            if job is None and promote_backlog:
                if self._promote_next_backlog_if_idle() is not None:
                    job = self.workflow.start_next()
            if job is None:
                reason = "completion" if self.workflow.inspect().awaiting else "idle"
                break
            self._run_task_job(job)
            self._announce_completed_gates()
            self.effect_fence.require_current()
            task_ids.append(job.id)
            if reconcile_schedules:
                self._cron_scheduler_wake.set()
                try:
                    self._enqueue_due_cron_jobs()
                    self._enqueue_due_extension_schedules()
                except StaleDaemonEpoch:
                    raise
                except Exception as error:
                    print(f"Enoch scheduler error after task completion: {error}")
        return PendingTaskExecutionResult(tuple(task_ids), reason)

    def _promote_next_backlog_if_idle(self) -> TaskJob | None:
        status = self.workflow.inspect()
        if status.running is not None or status.pending_count > 0 or status.paused_count > 0 or status.awaiting:
            return None
        item = next_backlog_item(self.root)
        if item is None:
            return None
        return self._enqueue_backlog_item(item, event_actor="system", trigger="backlog-idle")

    def _promote_backlog_item_to_queue(self, item_id: int) -> TaskJob | None:
        item = backlog_item(item_id, self.root)
        if item is None:
            return None
        return self._enqueue_backlog_item(item, event_actor="human", trigger="/backlog promote")

    def _enqueue_backlog_item(self, item: BacklogItem, *, event_actor: str, trigger: str) -> TaskJob:
        job = self.workflow.enqueue(
            item.chat_id,
            item.text,
            context=item.context,
            context_source=item.context_source,
            source="backlog",
            initiated_by="human",
            event_actor=event_actor,
            trigger=trigger,
            idempotency_key=f"backlog:{item.id}",
            **self._profile_task_options(),
        )
        promoted = promote_backlog_item(item.id, self.root, promoted_task_id=job.id)
        if promoted is None:
            return job
        message = self._format_work_status(
            WorkStatusMessage(
                chat_id=item.chat_id,
                message_id=0,
                request=job.text,
                started_at=time.monotonic(),
                task_id=job.id,
                status="queued",
                latest_update=f"Promoted from backlog #{item.id} ({item.priority}).",
                context=job.context,
            )
        )
        message_id = self._safe_send_message_id(
            item.chat_id,
            message,
            notification_key=f"task:{job.id}:status",
            thread_id=job.thread_id,
        )
        if message_id is not None:
            self._work_status_messages[job.id] = message_id
            self.workflow.record_status_message(job.id, message_id)
        return job

    def _enqueue_due_cron_jobs(self) -> tuple[TaskJob, ...]:
        claimed = tuple(
            sorted(
                claim_due_cron_jobs(self.root),
                key=lambda cron: (cron.next_run_at, cron.id),
            )
        )
        enqueued: dict[int, TaskJob] = {}
        for snapshot in reversed(claimed):
            with cron_task_admission(snapshot.id, snapshot.claim_id, self.root) as cron:
                if cron is None or self._cron_task_is_outstanding(cron):
                    continue
                try:
                    job = self.workflow.enqueue(
                        cron.chat_id,
                        cron.text,
                        mode="front",
                        context=cron.context,
                        context_source=f"cron:{cron.context_source}" if cron.context_source else "cron",
                        source="task",
                        initiated_by="human",
                        event_actor="system",
                        trigger=f"cron:{cron.id}",
                        idempotency_key=f"cron:{cron.id}:{cron.claim_id}",
                        **self._profile_task_options(),
                    )
                except (OSError, ValueError):
                    continue
            record_cron_task(
                cron.id,
                job.id,
                self.root,
                claim_id=cron.claim_id,
            )
            enqueued[cron.id] = job

        jobs: list[TaskJob] = []
        for cron in claimed:
            job = enqueued.get(cron.id)
            if job is None:
                continue
            jobs.append(job)
            message = self._format_work_status(
                WorkStatusMessage(
                    chat_id=cron.chat_id,
                    message_id=0,
                    request=job.text,
                    started_at=time.monotonic(),
                    task_id=job.id,
                    status="queued",
                    latest_update=f"Scheduled by cron #{cron.id}.",
                    context=job.context,
                )
            )
            message_id = self._safe_send_message_id(
                cron.chat_id,
                message,
                notification_key=f"task:{job.id}:status",
                thread_id=job.thread_id,
            )
            if message_id is not None:
                self._work_status_messages[job.id] = message_id
                self.workflow.record_status_message(job.id, message_id)
        return tuple(jobs)

    def _cron_task_is_outstanding(self, cron: CronJob) -> bool:
        if cron.last_task_id is None:
            return False
        task = self.workflow.find(cron.last_task_id)
        return task is not None and task.status in {"pending", "running", "paused", "awaiting_completion"}

    def _enqueue_due_extension_schedules(self) -> tuple[TaskJob, ...]:
        claimed = tuple(
            sorted(
                claim_due_extension_schedules(self.root),
                key=lambda schedule: (schedule.claim_scheduled_for, schedule.id),
            )
        )
        extensions = {extension.name: extension for extension in self.extensions}
        jobs: list[TaskJob] = []
        for schedule in claimed:
            if self._extension_schedule_task_is_outstanding(schedule):
                continue
            extension = extensions.get(schedule.extension_name)
            if extension is None:
                record_extension_schedule_failure(
                    schedule.id,
                    self.root,
                    claim_id=schedule.claim_id,
                    code="extension_unavailable",
                    error="The owning extension is not active.",
                )
                continue
            conversation_id = _allowed_conversation_id(self.client)
            if conversation_id is None:
                record_extension_schedule_failure(
                    schedule.id,
                    self.root,
                    claim_id=schedule.claim_id,
                    code="conversation_unavailable",
                    error="The active chat provider has no governed conversation.",
                )
                continue
            requirements = tuple(
                self._profile_task_options(
                    schedule.required_capabilities
                )["required_capabilities"]
            )
            try:
                self.authorization.require(
                    f"extension-schedule:{schedule.extension_name}:{schedule.name}",
                    requirements,
                    metadata={
                        "extension": schedule.extension_name,
                        "schedule": schedule.name,
                        "schedule_id": schedule.id,
                    },
                )
            except CapabilityAuthorizationError as error:
                record_extension_schedule_failure(
                    schedule.id,
                    self.root,
                    claim_id=schedule.claim_id,
                    code="authorization_denied",
                    error=str(error),
                )
                continue
            except (OSError, ProviderError, TypeError, ValueError) as error:
                record_extension_schedule_failure(
                    schedule.id,
                    self.root,
                    claim_id=schedule.claim_id,
                    code="authorization_failed",
                    error=str(error),
                )
                continue
            try:
                job = self._extension_workflow(extension).enqueue(
                    conversation_id,
                    schedule.request,
                    context=schedule.context,
                    initiated_by="agent",
                    event_actor="system",
                    trigger=f"extension-schedule:{schedule.name}",
                    required_capabilities=schedule.required_capabilities,
                    idempotency_key=(
                        f"schedule:{schedule.name}:{schedule.claim_id}"
                    ),
                    metadata=schedule.metadata,
                    artifact_refs=schedule.artifact_refs,
                    lane=schedule.lane,
                )
            except (AgentExtensionError, OSError, ValueError, WorkflowEngineError) as error:
                record_extension_schedule_failure(
                    schedule.id,
                    self.root,
                    claim_id=schedule.claim_id,
                    code="enqueue_failed",
                    error=str(error),
                )
                continue
            record_extension_schedule_task(
                schedule.id,
                job.id,
                self.root,
                claim_id=schedule.claim_id,
            )
            jobs.append(job)
        return tuple(jobs)

    def _extension_schedule_task_is_outstanding(
        self,
        schedule: ExtensionScheduleStatus,
    ) -> bool:
        if schedule.last_task_id is None:
            return False
        task = self.workflow.find(schedule.last_task_id)
        return task is not None and task.status in {"pending", "running", "paused", "awaiting_completion"}


def _is_ci_fix_task(job: TaskJob) -> bool:
    """An automatic CI fix task; these still run while a review is landing."""

    return job.trigger in CI_FIX_TRIGGERS
