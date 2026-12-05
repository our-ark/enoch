"""Message delivery and notification-sending methods of EnochApplication.

EnochApplication inherits these methods from MessagingMixin. They send through
self.notifications, the NotificationDeliveryService in enoch.app.notifications.
enoch.app.core imports this module, so this module must not import
enoch.app.core.
"""

from __future__ import annotations

import hashlib
import json

from enoch.app.activity import record_system_event as _record_system_event
from enoch.app.notifications import NotificationResult
from enoch.providers.contracts import (
    ChatProviderError,
    ConversationId,
    MessageId,
    OutboundAttachment,
    normalize_message_id,
)
from enoch.providers.authorization import CapabilityAuthorizationError
from enoch.app.models import WorkStatusMessage
from enoch.app.execution_context import (
    CURRENT_EVENT_KEY as _CURRENT_EVENT_KEY,
    CURRENT_TASK_ID as _CURRENT_TASK_ID,
    CURRENT_WORK_STATUS as _CURRENT_WORK_STATUS,
)


class MessagingMixin:
    """Message delivery and notification-sending methods of EnochApplication."""

    def _deliver_message(
        self,
        chat_id: ConversationId,
        message: str,
        *,
        notification_key: str = "",
        thread_id: MessageId | None = None,
        attachments: tuple[OutboundAttachment, ...] = (),
        silent: bool = False,
    ) -> NotificationResult:
        key = notification_key or self._notification_key(
            "send",
            chat_id,
            message,
            thread_id=thread_id,
            attachments=attachments,
        )
        try:
            if silent:
                return self.notifications.send(
                    chat_id,
                    message,
                    idempotency_key=key,
                    thread_id=thread_id,
                    attachments=attachments,
                    silent=True,
                )
            return self.notifications.send(
                chat_id,
                message,
                idempotency_key=key,
                thread_id=thread_id,
                attachments=attachments,
            )
        except (OSError, ValueError, ChatProviderError, CapabilityAuthorizationError) as error:
            return NotificationResult(
                delivered=False,
                error=str(error),
            )

    def _safe_send_message(
        self,
        chat_id: ConversationId,
        message: str,
        *,
        notification_key: str = "",
        thread_id: MessageId | None = None,
        attachments: tuple[OutboundAttachment, ...] = (),
    ) -> str:
        result = self._deliver_message(
            chat_id,
            message,
            notification_key=notification_key,
            thread_id=thread_id,
            attachments=attachments,
        )
        return "" if result.delivered else result.error

    def _safe_send_message_id(
        self,
        chat_id: ConversationId,
        message: str,
        *,
        notification_key: str = "",
        thread_id: MessageId | None = None,
        attachments: tuple[OutboundAttachment, ...] = (),
    ) -> MessageId | None:
        result = self._deliver_message(
            chat_id,
            message,
            notification_key=notification_key,
            thread_id=thread_id,
            attachments=attachments,
        )
        return result.message_id if result.delivered else None

    def _safe_edit_message(
        self,
        chat_id: ConversationId,
        message_id: MessageId,
        message: str,
        *,
        notification_key: str = "",
    ) -> NotificationResult:
        key = notification_key or self._notification_key(
            "edit",
            chat_id,
            message,
            message_id=message_id,
        )
        try:
            return self.notifications.edit(
                chat_id,
                message_id,
                message,
                idempotency_key=key,
            )
        except (OSError, ChatProviderError, CapabilityAuthorizationError) as error:
            return NotificationResult(delivered=False, error=str(error))

    def _notification_key(
        self,
        operation: str,
        chat_id: ConversationId,
        message: str,
        *,
        message_id: MessageId | None = None,
        thread_id: MessageId | None = None,
        attachments: tuple[OutboundAttachment, ...] = (),
    ) -> str:
        event_key = _CURRENT_EVENT_KEY.get()
        task_id = _CURRENT_TASK_ID.get()
        if event_key:
            scope = f"inbox:{event_key}"
        elif task_id is not None:
            scope = f"task:{task_id}"
        else:
            scope = f"daemon:{self.daemon_epoch.generation}"
        payload = json.dumps(
            {
                "operation": operation,
                "chat_id": chat_id,
                "message_id": message_id,
                "thread_id": thread_id,
                "message": message,
                "attachments": [value.id for value in attachments],
            },
            sort_keys=True,
            default=str,
        )
        digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:20]
        return f"{scope}:{operation}:{digest}"

    def _update_work_status(
        self,
        latest_update: str,
        *,
        status: str | None = None,
        review_url: str = "",
    ) -> bool:
        with self._notification_order_lock:
            task_status = _CURRENT_WORK_STATUS.get()
            if task_status is None:
                return False
            if task_status.status in {"completed", "failed", "cancelled", "regressed"}:
                return True
            if status:
                task_status.status = status
            task_status.latest_update = latest_update
            if review_url and review_url not in task_status.reviews:
                task_status.reviews.append(review_url)
            if normalize_message_id(task_status.message_id) is None:
                return True
            if task_status.task_id is not None and self._compact_task_messages():
                # The task's start line is never edited while the board is active.
                return True
            self._safe_edit_message(
                task_status.chat_id,
                task_status.message_id,
                self._format_work_status(task_status),
                notification_key=_task_status_notification_key(task_status),
            )
            return True

    def _safe_send_read_ack(self, chat_id: ConversationId, message_id: object) -> None:
        if not isinstance(message_id, (int, str)):
            return
        try:
            self.effect_fence.run_authorized(
                "chat.ack",
                ("chat.ack",),
                self.client.send_read_ack,
                chat_id,
                message_id,
            )
        except (OSError, ChatProviderError, CapabilityAuthorizationError) as error:
            _record_system_event(
                "chat_read_ack_failed",
                self.root,
                status="failed",
                details={
                    "provider": self.channel_name,
                    "chat_id": chat_id,
                    "message_id": message_id,
                    "error": str(error),
                },
            )


def _task_status_notification_key(status: WorkStatusMessage) -> str:
    rendered = json.dumps(
        {
            "status": status.status,
            "latest_update": status.latest_update,
            "reviews": status.reviews,
        },
        sort_keys=True,
    )
    digest = hashlib.sha256(rendered.encode("utf-8")).hexdigest()[:20]
    return f"task:{status.task_id}:status-edit:{digest}"
