"""Task command methods of EnochApplication: /task, paused-task resume and /stop.

EnochApplication inherits these methods from TaskCommandsMixin. The --after
dependency handling lives in enoch.app.task_dependencies. enoch.app.core
imports this module, so this module must not import enoch.app.core.
"""

from __future__ import annotations

from datetime import datetime
import json
from pathlib import Path
import time
from uuid import uuid4

from enoch.quota import quota_provider_label
from enoch.usage_ledger import CATEGORY_OTHER
from enoch.app.epoch import StaleDaemonEpoch
from enoch.logs import system_log_dirs
from enoch.providers.contracts import (
    ConversationId,
    ReviewIdentity,
    ReviewProvider,
    ReviewProviderError,
    RuntimeExecutionControl,
)
from enoch.providers.runtime import invoke_runtime_respond
from enoch.tasks.queue import (
    TaskDependencyError,
    TaskJob,
    TaskRetryError,
    task_has_unfinished_review,
)
from enoch.tasks.dependencies import dependency_index
from enoch.app.models import WorkStatusMessage
from enoch.app.execution_context import (
    CURRENT_CONVERSATION_ACTION as _CURRENT_CONVERSATION_ACTION,
    CURRENT_THREAD_ID as _CURRENT_THREAD_ID,
    event_idempotency_key as _event_idempotency_key,
)
from enoch.app.parsing import (
    parse_chat_command as _parse_chat_command,
    task_cancel_id as _task_cancel_id,
    task_resume_target as _task_resume_target,
    task_retry_id as _task_retry_id,
    task_show_id as _task_show_id,
)
from enoch.app.presentation import (
    format_compact_task_queued as _format_compact_task_queued,
    format_task_details as _format_task_details,
)
from enoch.app.merge_policy import (
    RequestOptionError,
    merge_policy_label,
    split_request_options,
)
from enoch.app.reviews import _review_label
from enoch.app.updates import _summarize_for_log


class TaskCommandsMixin:
    """Task command methods of EnochApplication."""

    def _task(self, chat_id: int, text: str) -> str:
        command, argument = _parse_chat_command(text)
        if command != "/task" or not argument:
            return f"Use {self.command_prefix}task <request> to queue background work."
        subcommand = argument.split(maxsplit=1)[0].lower()
        if subcommand == "show" and len(argument.split()) <= 2:
            return self._show_task(_task_show_id(argument))
        cancel_id = _task_cancel_id(argument)
        retry_id = _task_retry_id(argument)
        resume_target = _task_resume_target(argument)
        if subcommand == "cancel" and cancel_id is None:
            return f"Use {self.command_prefix}task cancel <id> to cancel a queued task."
        if subcommand == "retry" and retry_id is None:
            return f"Use {self.command_prefix}task retry <id> to retry a failed or cancelled task as a new linked task."
        if subcommand == "resume" and resume_target is None:
            return f"Use {self.command_prefix}task resume <id|all> to continue paused tasks."
        merge_policy = ""
        depends_on = None
        if cancel_id is None and retry_id is None and resume_target is None:
            try:
                options = split_request_options(argument)
            except RequestOptionError as error:
                return f"{error} Nothing was queued."
            argument, merge_policy, depends_on = options.request, options.merge, options.after
            if not argument:
                return (
                    f"Use {self.command_prefix}task [--merge=auto|never] [--after=<id>] <request> "
                    "to queue background work."
                )
            if depends_on is not None and not self._supports_task_dependencies():
                return "This workflow engine cannot make a task wait for another. Nothing was queued."
        if cancel_id is not None:
            cancelled = self.workflow.cancel(cancel_id)
            if cancelled is None:
                return f"{self.display_name} could not cancel task #{cancel_id}. It may be running, completed, or missing."
            message_id = self._work_status_messages.pop(cancelled.id, cancelled.status_message_id)
            if message_id is not None and not self._compact_task_messages():
                cancelled_status = WorkStatusMessage(
                    chat_id=cancelled.chat_id,
                    message_id=message_id,
                    request=cancelled.text,
                    started_at=time.monotonic(),
                    task_id=cancelled.id,
                    status="cancelled",
                    latest_update="Cancelled before running.",
                    context=cancelled.context,
                )
                self._safe_edit_message(
                    cancelled.chat_id,
                    message_id,
                    self._format_work_status(cancelled_status),
                )
            return f"Cancelled task #{cancelled.id}."
        if retry_id is not None:
            return self._retry_task(retry_id)
        if resume_target is not None:
            return self._resume_tasks(
                str(resume_target),
                trigger="/task resume",
            )
        snapshot = self._resolve_task_context_snapshot(chat_id, argument)
        if snapshot.codex_unavailable_reason:
            return self._queue_paused_request(
                chat_id,
                argument,
                source="task",
                trigger="/task",
                reason=snapshot.codex_unavailable_reason,
                merge_policy=merge_policy,
                depends_on=depends_on,
            )
        if snapshot.error:
            return f"{self.display_name} could not prepare conversation context for that task yet: {snapshot.error}"
        if snapshot.clarification:
            return f"{self.display_name} needs one clarification before queueing that task: {snapshot.clarification}"
        try:
            job = self.workflow.enqueue(
                chat_id,
                argument,
                thread_id=_CURRENT_THREAD_ID.get(),
                context=snapshot.context,
                context_source=snapshot.source,
                idempotency_key=_event_idempotency_key("task"),
                **_merge_option(merge_policy),
                **_dependency_option(depends_on),
                **self._profile_task_options(),
            )
        except TaskDependencyError as error:
            return f"{error} Nothing was queued."
        except (OSError, ValueError):
            return f"{self.display_name} could not queue that task."
        # The receipt always names the new task, so the next step of a series
        # can be queued with --after=<id>.
        receipt = _format_compact_task_queued(job.id, after=job.depends_on)
        if self._compact_task_messages():
            # The board shows the queue; the start line is sent when it runs.
            return receipt
        status = self.workflow.inspect()
        position = status.pending_count
        waits = (
            f" Starts after #{job.depends_on} completed and its PR landed."
            if job.depends_on is not None
            else ""
        )
        message = self._format_work_status(
            WorkStatusMessage(
                chat_id=chat_id,
                message_id=0,
                request=job.text,
                started_at=time.monotonic(),
                task_id=job.id,
                status="queued",
                latest_update=f"Queued at position {position}.{waits}",
                context=job.context,
                merge=merge_policy_label(job.merge_policy),
            )
        )
        message_id = self._safe_send_message_id(
            chat_id,
            message,
            notification_key=f"task:{job.id}:status",
            thread_id=job.thread_id,
        )
        if message_id is not None:
            self._work_status_messages[job.id] = message_id
            self.workflow.record_status_message(job.id, message_id)
            # The status message is the human's receipt; the agent still
            # needs the task id in its action result.
            return receipt if _CURRENT_CONVERSATION_ACTION.get() else ""
        return f"Queued task #{job.id}. {self.display_name} will work on it in the background when idle."

    def _show_task(self, task_id: int | None) -> str:
        """Read-only task details, including the brief given to the worker."""

        if task_id is None:
            return f"Use {self.command_prefix}task show <id> to show a task's request and context snapshot."
        job = self.workflow.find(task_id)
        if job is None:
            return f"{self.display_name} has no task #{task_id}."
        dependency = ""
        if job.depends_on is not None:
            dependency = dependency_index(self.workflow.inspect()).describe(job)
        return _format_task_details(
            job, task_label=self.profile.presentation.task_label, dependency=dependency
        )

    def _retry_task(self, task_id: int) -> str:
        original = self.workflow.find(task_id)
        try:
            reconciled_result, reconciled_reviews = (
                _reconciled_retry_result(original, self.root, review=self.review)
                if original is not None
                else ("", ())
            )
            job = self.workflow.retry_failed(
                task_id,
                reconciled_result=reconciled_result,
                # Only when there are some, so engines without the option work.
                **(
                    {"reconciled_review_urls": reconciled_reviews}
                    if reconciled_reviews
                    else {}
                ),
            )
        except (OSError, ReviewProviderError, TaskRetryError) as error:
            return f"{self.display_name} could not retry task #{task_id}: {error}"
        # A task that ended unfinished after opening its PR: the retry continues
        # on that PR and branch instead of opening a duplicate.
        continues = _continue_review_line(original) if original is not None else ""
        if self._compact_task_messages():
            queued = _format_compact_task_queued(job.id, retry_of=task_id)
            return f"{queued} {continues}" if continues else queued
        receipt = _format_compact_task_queued(job.id, retry_of=task_id)
        position = self.workflow.inspect().pending_count
        retry_kind = (
            "held task"
            if original is not None and original.needs_attention
            else "unpublished task"
            if original is not None and original.status == "completed"
            else "cancelled task"
            if original is not None and original.status == "cancelled"
            else "failed task"
        )
        if continues:
            latest_update = (
                f"Retry of {retry_kind} #{task_id} queued at position {position}. {continues}"
            )
        elif job.review_urls:
            latest_update = (
                f"Retry of {retry_kind} #{task_id} reconciled "
                f"{len(job.review_urls)} existing review(s)."
            )
        else:
            latest_update = f"Retry of {retry_kind} #{task_id} queued at position {position}."
        message = self._format_work_status(
            WorkStatusMessage(
                chat_id=job.chat_id,
                message_id=0,
                request=job.text,
                started_at=time.monotonic(),
                task_id=job.id,
                status="queued",
                latest_update=latest_update,
                context=job.context,
            )
        )
        message_id = self._safe_send_message_id(
            job.chat_id,
            message,
            notification_key=f"task:{job.id}:status",
            thread_id=job.thread_id,
        )
        if message_id is not None:
            self._work_status_messages[job.id] = message_id
            self.workflow.record_status_message(job.id, message_id)
            return receipt if _CURRENT_CONVERSATION_ACTION.get() else ""
        queued = f"Queued retry task #{job.id} for {retry_kind} #{task_id}."
        return f"{queued} {continues}" if continues else queued

    def _queue_paused_request(
        self,
        chat_id: int,
        request: str,
        *,
        source: str,
        trigger: str,
        reason: str,
        merge_policy: str = "",
        depends_on: int | None = None,
    ) -> str:
        try:
            job = self.workflow.enqueue(
                chat_id,
                request,
                mode="front" if source == "chat-task" else "queued",
                thread_id=_CURRENT_THREAD_ID.get(),
                source=source,
                initiated_by="human",
                event_actor="human",
                trigger=trigger,
                idempotency_key=_event_idempotency_key(f"paused:{trigger}"),
                **_merge_option(merge_policy),
                **_dependency_option(depends_on),
                **self._profile_task_options(),
            )
            paused = self.workflow.pause(
                job.id,
                result=_codex_pause_warning(job.id, reason, command_prefix=self.command_prefix),
                event_actor="system",
                trigger="runtime-unavailable",
            )
        except TaskDependencyError as error:
            return f"{error} Nothing was queued."
        except (OSError, ValueError):
            return f"{self.display_name} could not preserve that task while agent runtime access is unavailable."
        if paused is None:
            return f"{self.display_name} could not pause that task safely."
        self._record_runtime_access_pause(reason)
        return self._publish_paused_task(paused, reason)

    def _publish_paused_task(self, job: TaskJob, reason: str) -> str:
        warning = _codex_pause_warning(job.id, reason, command_prefix=self.command_prefix)
        message_id = self._safe_send_message_id(
            job.chat_id,
            self._format_work_status(
                WorkStatusMessage(
                    chat_id=job.chat_id,
                    message_id=0,
                    request=job.text,
                    started_at=time.monotonic(),
                    task_id=job.id,
                    status="paused",
                    latest_update=(
                        f"{reason} It resumes automatically when agent runtime access returns. "
                        f"Use {self.command_prefix}task resume {job.id} to resume it sooner."
                    ),
                    context=job.context,
                )
            ),
            notification_key=f"task:{job.id}:status",
            thread_id=job.thread_id,
        )
        if message_id is not None:
            self._work_status_messages[job.id] = message_id
            self.workflow.record_status_message(job.id, message_id)
            return warning if _CURRENT_CONVERSATION_ACTION.get() else ""
        return warning

    def _resume_tasks(self, argument: str, *, trigger: str = "/task resume") -> str:
        cleaned = argument.strip().lower()
        task_id = None
        if cleaned != "all":
            try:
                task_id = int(cleaned.lstrip("#"))
            except ValueError:
                return f"Use {self.command_prefix}task resume <id|all> to continue paused tasks."
        # A task paused or still waiting for its dependency runs without it.
        overriding = self._dependency_resume_override(task_id) if task_id is not None else None
        resumed = self.workflow.resume(
            task_id=task_id,
            trigger=trigger,
        )
        if not resumed:
            if task_id is not None:
                job = self.workflow.find(task_id)
                if job is not None and job.status in {"failed", "cancelled"}:
                    return (
                        f"Task #{task_id} is {job.status}, not paused. "
                        f"Use {self.command_prefix}task retry {task_id} to create a new "
                        "linked task while preserving its failure history."
                    )
                if job is not None and job.needs_attention:
                    return (f"Task #{task_id} needs operator attention. Use "
                            f"{self.command_prefix}task retry {task_id} or "
                            f"{self.command_prefix}task cancel {task_id}.")
                return f"Task #{task_id} is not paused."
            paused = self.workflow.inspect().paused
            if any(job.needs_attention for job in paused):
                return self._recovery_hold_message(paused)
            return "No tasks are paused for agent runtime access."
        if overriding is not None:
            self._continue_resumed_tasks(
                resumed, latest_update=f"Resumed to run without waiting for #{overriding}."
            )
            return f"Resumed task #{task_id}. It runs without waiting for #{overriding}."
        self._continue_resumed_tasks(resumed)
        task_ids = ", ".join(f"#{job.id}" for job in resumed)
        noun = "task" if len(resumed) == 1 else "tasks"
        return f"Resumed {len(resumed)} {noun}: {task_ids}."

    def _recovery_hold_message(self, jobs: tuple[TaskJob, ...]) -> str:
        ids = ", ".join(f"#{job.id}" for job in jobs if job.needs_attention)
        return (f"Tasks {ids} need operator attention after interrupted work. "
                f"Use {self.command_prefix}task retry <id> or {self.command_prefix}task cancel <id>; "
                "runtime access recovery will not resume them.")

    def _continue_resumed_tasks(
        self,
        resumed: tuple[TaskJob, ...],
        *,
        latest_update: str = "Resumed after agent runtime access was restored.",
    ) -> None:
        compact = self._compact_task_messages()
        for job in resumed:
            message_id = self._work_status_messages.get(job.id) or job.status_message_id
            if message_id is not None:
                self._work_status_messages[job.id] = message_id
            if message_id is not None and not compact:
                self._safe_edit_message(
                    job.chat_id,
                    message_id,
                    self._format_work_status(
                        WorkStatusMessage(
                            chat_id=job.chat_id,
                            message_id=message_id,
                            request=job.text,
                            started_at=time.monotonic(),
                            task_id=job.id,
                            status="queued",
                            latest_update=latest_update,
                            context=job.context,
                        )
                    ),
                )
        self._maybe_start_task_worker()

    # Automatic resume after runtime access returns ---------------------------

    def _record_runtime_access_pause(
        self,
        reason: str,
        resets_at: datetime | None = None,
    ) -> None:
        try:
            self.runtime_access.record_pause(reason, resets_at=resets_at)
        except StaleDaemonEpoch:
            raise
        except Exception as error:
            # The pause itself is durable; the monitor re-derives its schedule.
            print(f"Enoch could not schedule automatic resume: {type(error).__name__}")

    def _auto_resume_paused_tasks(self) -> tuple[TaskJob, ...]:
        resumed = self.workflow.resume(
            event_actor="system",
            trigger="runtime-access-restored",
        )
        if resumed:
            self._continue_resumed_tasks(resumed)
        return resumed

    def _notify_runtime_access_resumed(self, resumed) -> None:
        by_chat: dict[ConversationId, list[TaskJob]] = {}
        for job in resumed:
            by_chat.setdefault(job.chat_id, []).append(job)
        label = quota_provider_label(getattr(self.runtime, "name", "") or "agent runtime")
        for chat_id, jobs in by_chat.items():
            ids = ", ".join(f"#{job.id}" for job in jobs)
            noun = "task" if len(jobs) == 1 else "tasks"
            self._safe_send_message(
                chat_id,
                f"▶️ {label} limit reset; resumed {noun} {ids}.",
                notification_key=(
                    "runtime-access-resumed:"
                    + ",".join(str(job.id) for job in jobs)
                    + f":{int(time.time())}"
                ),
                thread_id=jobs[0].thread_id,
            )

    def _runtime_quota_snapshot(self) -> object:
        reader = getattr(self.runtime, "quota", None)
        if not callable(reader):
            return None
        return reader(self.root)

    def _probe_runtime_access(self) -> None:
        """Smallest possible runtime turn; raises while access is still blocked."""

        result = self.effect_fence.run_runtime_authorized(
            "runtime.respond",
            ("runtime.respond",),
            lambda fenced_execution: invoke_runtime_respond(
                self.runtime,
                self.identity,
                "Runtime access check. Reply with OK only.",
                cwd=self.root,
                execution=fenced_execution,
            ),
            RuntimeExecutionControl(
                request_id=f"runtime-access-probe:{uuid4().hex}",
                timeout_seconds=120,
            ),
        )
        self._record_runtime_usage(result, CATEGORY_OTHER)

    def _stop_running_job(self) -> str:
        running = self.workflow.inspect().running
        if running is None:
            return "No running task to stop."
        cancellation_event = self._task_cancellations.get(running.id)
        if cancellation_event is not None:
            cancellation_event.set()
        result = "Stopped by /stop."
        cancelled = self.workflow.cancel(
            running.id,
            result=result,
            trigger="/stop",
        )
        if cancelled is None:
            return "No running task to stop."
        message_id = self._work_status_messages.pop(cancelled.id, cancelled.status_message_id)
        if message_id is not None and not self._compact_task_messages():
            stopped_status = WorkStatusMessage(
                chat_id=cancelled.chat_id,
                message_id=message_id,
                request=cancelled.text,
                started_at=time.monotonic(),
                task_id=cancelled.id,
                status="cancelled",
                latest_update=result,
                context=cancelled.context,
            )
            self._safe_edit_message(
                cancelled.chat_id,
                message_id,
                self._format_work_status(stopped_status),
            )
        return f"Stopped task #{cancelled.id}."


def _merge_option(merge_policy: str) -> dict[str, str]:
    """``merge_policy`` keyword for workflow.enqueue, only when it is set."""

    return {"merge_policy": merge_policy} if merge_policy else {}


def _dependency_option(depends_on: int | None) -> dict[str, int]:
    """``depends_on`` keyword for workflow.enqueue, only when it is set."""

    return {"depends_on": depends_on} if depends_on is not None else {}


def _continue_review_line(job: TaskJob) -> str:
    """How a retry of ``job`` continues on the PR it left unfinished, or ""."""

    if not task_has_unfinished_review(job):
        return ""
    reviews = ", ".join(
        url if _review_label(url) == url else f"{_review_label(url)} ({url})"
        for url in job.review_urls
    )
    branch = f" on branch {job.workspace_id}" if job.workspace_id else ""
    return f"It continues on {reviews}{branch} instead of opening a new PR."


def _reconciled_retry_result(
    job: TaskJob,
    root: Path,
    *,
    review: ReviewProvider,
) -> tuple[str, tuple[str, ...]]:
    """Result text and confirmed reviews to carry into a retry of ``job``.

    The reviews are ones the task published: its attributed reviews, or an
    open review whose head is the task's own revision. Review URLs that the
    prior result text merely mentions are not returned.
    """

    logged_result = _latest_direct_action_result_for_task(job, root)
    prior_result = logged_result or job.result
    identities = []
    if job.review_id and not (job.review_id.startswith("legacy-review:") and not job.review_url):
        identities.append(
            ReviewIdentity(
                id=job.review_id,
                url=job.review_url,
            )
        )
    for url in job.review_urls:
        if not any(candidate.url == url for candidate in identities):
            identities.append(ReviewIdentity(id=url, url=url))
    for identity in identities:
        record = review.inspect_review(identity, root)
        if record.state in {"open", "published", "landed"}:
            url = record.identity.url or identity.url
            return (
                prior_result or (
                    f"Reconciled existing review {record.identity.id}: "
                    f"{url or record.identity.id}"
                ),
                (url,) if url else (),
            )
    if job.revision_id:
        matching = [
            record
            for record in review.list_open_reviews(root)
            if record.versions[-1].revision.id == job.revision_id
        ]
        if matching:
            record = matching[0]
            return (
                (
                    f"Reconciled existing review {record.identity.id} for task "
                    f"revision {job.revision_id}: "
                    f"{record.identity.url or record.identity.id}"
                ),
                (record.identity.url,) if record.identity.url else (),
            )
    return "", ()


def _latest_direct_action_result_for_task(job: TaskJob, root: Path) -> str:
    expected_request = _summarize_for_log(job.text)
    latest_result = ""
    try:
        paths = [
            path
            for directory in system_log_dirs(root)
            for path in sorted(directory.glob("*.jsonl"))
        ]
    except OSError:
        return ""
    for path in paths:
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        for line in lines:
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(record, dict):
                continue
            if str(record.get("time") or "") < job.started_at:
                continue
            if record.get("event") != "direct_action" or record.get("status") not in (None, "ok"):
                continue
            details = record.get("details")
            if not isinstance(details, dict):
                continue
            if details.get("request") != expected_request:
                continue
            result = str(details.get("result") or "").strip()
            if result:
                latest_result = result
    return latest_result


def _codex_pause_warning(task_id: int, reason: str, *, command_prefix: str = "/") -> str:
    return "\n".join(
        [
            f"Task #{task_id} was paused because agent runtime access is unavailable.",
            reason.strip() or "Agent runtime access is unavailable.",
            "It resumes automatically when agent runtime access returns; "
            f"to resume it sooner, use {command_prefix}task resume {task_id}.",
        ]
    )
