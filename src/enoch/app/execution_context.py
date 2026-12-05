from __future__ import annotations

from contextvars import ContextVar

from enoch.app.models import WorkStatusMessage
from enoch.prompt_append import TaskRegressionSignal
from enoch.providers.contracts import MessageId


CURRENT_WORK_STATUS: ContextVar[WorkStatusMessage | None] = ContextVar(
    "enoch_work_status",
    default=None,
)
CURRENT_TASK_ID: ContextVar[int | None] = ContextVar("enoch_task_id", default=None)
CURRENT_TASK_WORKER_ID: ContextVar[str] = ContextVar(
    "enoch_task_worker_id",
    default="",
)
# Usage-ledger category for the running task's worker calls: "task" or "ci-fix".
CURRENT_USAGE_CATEGORY: ContextVar[str] = ContextVar(
    "enoch_usage_category",
    default="",
)
CURRENT_REGRESSION_SIGNALS: ContextVar[tuple[TaskRegressionSignal, ...]] = ContextVar(
    "enoch_regression_signals",
    default=(),
)
CURRENT_EVENT_KEY: ContextVar[str] = ContextVar("enoch_event_key", default="")
CURRENT_THREAD_ID: ContextVar[MessageId | None] = ContextVar(
    "enoch_thread_id", default=None
)
# True while a conversation action runs a command: its result is the receipt
# the agent reads, so queued work must name its task id there.
CURRENT_CONVERSATION_ACTION: ContextVar[bool] = ContextVar(
    "enoch_conversation_action", default=False
)
CURRENT_OUTPUT_REJECTIONS: ContextVar[int] = ContextVar(
    "enoch_output_rejections", default=0
)


def event_idempotency_key(purpose: str) -> str:
    event_key = CURRENT_EVENT_KEY.get().strip()
    normalized_purpose = " ".join(purpose.split())
    if not event_key or not normalized_purpose:
        return ""
    return f"chat:{event_key}:{normalized_purpose}"
