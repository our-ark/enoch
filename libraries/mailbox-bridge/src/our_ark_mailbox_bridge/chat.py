"""Provider-neutral chat transport, retaining the Muse JSON wire format."""
from __future__ import annotations
from contextvars import ContextVar
import math
import time
from typing import Any
import uuid

from our_ark_provider_kit.contracts import ChatEvent, ChatProviderError, ConversationId, MessageId
from .transport import Mailbox, MailboxError, _safe_id, atomic_write_json, read_json


class MailboxChatClient:
    """Single explicitly configured conversation per instance; no UI delivery.

    Acks and threading are local to the client and execution context. The
    host adapter owns chat authorization, cursor persistence and actual delivery.
    """
    provider_kind = "chat"

    def __init__(self, mailbox: Mailbox, *, name: str, conversation_id: ConversationId,
                 idle_seconds: float = 2):
        if not name.strip() or not str(conversation_id).strip():
            raise ValueError("Provider and conversation names are required.")
        if not math.isfinite(idle_seconds) or idle_seconds < 0:
            raise ValueError("Idle interval must be finite and nonnegative.")
        self.mailbox = mailbox
        self.name = name
        self.conversation_id = conversation_id
        self.idle_seconds = idle_seconds
        self._pending_reply_to: ContextVar[str | None] = ContextVar("mailbox_reply_to", default=None)

    @property
    def allowed_conversation_id(self) -> ConversationId | None:
        return self.conversation_id

    def _assert_conversation(self, conversation_id: ConversationId) -> None:
        if str(conversation_id) != str(self.conversation_id):
            raise ChatProviderError("Conversation is not bound to this mailbox.")

    def receive(self, cursor: int | str | None = None) -> list[ChatEvent]:
        try:
            inbox = self.mailbox.directory("chat_inbox")
            self.mailbox.directory("chat_outbox")
            children = sorted((p for p in inbox.glob("*.json") if p.stem.isdigit()),
                              key=lambda p: int(p.stem))
        except OSError as exc:
            raise ChatProviderError(f"Cannot scan chat inbox: {exc}") from exc
        try:
            after = int(cursor) if cursor is not None else 0
        except (TypeError, ValueError):
            after = 0
        events = []
        for path in children:
            seq = int(path.stem)
            if seq <= after:
                continue
            payload = read_json(path)
            if payload is None or payload.get("seq") != seq:
                continue
            text = payload.get("text")
            if not isinstance(text, str) or not text.strip():
                continue
            events.append(ChatEvent(cursor=seq, conversation_id=self.conversation_id,
                                    message_id=f"chat-{seq}", text=text, replied_text="",
                                    raw={"seq": seq, "source": f"{self.name}-chat"}, attachments=()))
        if not events:
            time.sleep(self.idle_seconds)
        return events

    def send_message(self, conversation_id: ConversationId, text: str) -> MessageId | None:
        self._assert_conversation(conversation_id)
        message_id = uuid.uuid4().hex
        payload: dict[str, Any] = {"message_id": message_id, "conversation_id": str(conversation_id),
                                   "text": text, "created_at": time.time()}
        reply_to = self._pending_reply_to.get()
        if reply_to:
            payload["in_reply_to"] = reply_to
        atomic_write_json(self.mailbox.directory("chat_outbox") / f"{message_id}.json", payload)
        return message_id

    def edit_message(self, conversation_id: ConversationId, message_id: MessageId, text: str) -> None:
        self._assert_conversation(conversation_id)
        edit_id = uuid.uuid4().hex
        atomic_write_json(self.mailbox.directory("chat_outbox") / f"{edit_id}.json",
                          {"message_id": edit_id, "edit_of": str(message_id),
                           "conversation_id": str(conversation_id), "text": text,
                           "created_at": time.time()})

    def send_read_ack(self, conversation_id: ConversationId, message_id: MessageId) -> None:
        self._assert_conversation(conversation_id)
        try:
            message_id = _safe_id(str(message_id))
        except MailboxError as exc:
            raise ChatProviderError(str(exc)) from exc
        self._pending_reply_to.set(message_id)
        try:
            atomic_write_json(self.mailbox.directory("chat_inbox") / f".ack-{message_id}.json",
                              {"ack": message_id, "conversation_id": str(conversation_id),
                               "created_at": time.time()})
        except OSError:
            pass

    def clear_reply_context(self) -> None:
        """Host adapter may clear threading before an unrelated proactive send."""
        self._pending_reply_to.set(None)
