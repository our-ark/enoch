"""Task board methods of EnochApplication: /board, refresh, re-post and retire.

EnochApplication inherits these methods from TaskBoardMixin. The pure
rendering and state code lives in enoch.app.task_board. enoch.app.core
imports this module, so this module must not import enoch.app.core.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
import re
from uuid import uuid4

from enoch.usage_ledger import board_usage_line, load_usage_report
from enoch.backlog import BacklogItem, backlog_status
from enoch.channel import provider_label
from enoch.app.activity import record_system_event as _record_system_event
from enoch.app.epoch import StaleDaemonEpoch
from enoch.app.notifications import NotificationRecord
from enoch.providers.contracts import (
    ChatProviderError,
    ConversationId,
    MessageDeleteProvider,
    MessageId,
    MessagePinProvider,
    MessageUnpinProvider,
    normalize_message_id,
)
from enoch.providers.authorization import CapabilityAuthorizationError
from enoch.commands import help_message as _help_message
from enoch.tasks.config import (
    board_repost_settings,
    format_board_repost,
    format_task_timeout,
    parse_board_repost_interval,
    parse_board_repost_threshold,
    reset_board_repost_settings,
    save_board_repost_settings,
)
from enoch.app.execution_context import CURRENT_EVENT_KEY as _CURRENT_EVENT_KEY
from enoch.app.presentation import clip_activity_text as _clip_activity_text
from enoch.state import StateCorruptionError
from enoch.app.reviews import _allowed_conversation_id
from enoch.app.task_board import (
    EDIT_GONE,
    EDIT_TRANSIENT,
    EDIT_UNCHANGED,
    TASK_BOARD_EDIT_FAILURE_LIMIT,
    TASK_BOARD_MAX_RETRY_AFTER,
    TASK_BOARD_RECOVERY_INTERVAL,
    BoardEditFailure,
    RenderedTaskBoard,
    TaskBoardState,
    classify_board_edit_error,
    count_task_board_message,
    load_task_board_state,
    render_quota_line,
    render_task_board,
    save_task_board_state,
    update_task_board_state,
)


class TaskBoardMixin:
    """Task board methods of EnochApplication."""

    def _render_task_board(self) -> RenderedTaskBoard:
        return render_task_board(
            self.workflow.inspect(),
            updated_at=datetime.now().astimezone(),
            title=f"{self.display_name} task board",
            queue_command=f"{self.command_prefix}queue",
            merging=self.pending_merges.board_items(),
            # Cached watcher state only: the board refresh never calls the forge.
            open_reviews=self.pending_merges.board_reviews(),
            backlog=self._task_board_backlog(),
            quota_line=self._task_board_quota_line(),
            held_by=self._land_hold_label(),
            usage_line=self._task_board_usage_line(),
            stalled=self._stalled_dependents(),
        )

    def _task_board_usage_line(self) -> str:
        # Today's local token usage from the private ledger, rounded to 1M
        # input steps and whole percentages so the change-only digest does not
        # edit the board on every chat message. Any problem hides the line.
        try:
            return board_usage_line(load_usage_report(self.root, days=1))
        except Exception:
            return ""

    def _task_board_quota_line(self) -> str:
        # Read the snapshot the quota warning poller already cached for the
        # active runtime; the board never calls the provider itself. Any
        # problem only hides the quota line.
        try:
            provider = self.runtime.name
            return render_quota_line(provider, self.quota_warnings.latest_snapshot(provider))
        except Exception:
            return ""

    def _task_board_backlog(self) -> tuple[BacklogItem, ...]:
        # An unreadable backlog only hides the board's backlog line; the task
        # sections must keep updating. /backlog still reports the error.
        try:
            return backlog_status(self.root).pending
        except (OSError, StateCorruptionError):
            return ()

    def _task_board_command(self, argument: str) -> str:
        choice = argument.strip().lower()
        command = f"{self.command_prefix}board"
        if choice in {"off", "stop", "disable"}:
            try:
                state = load_task_board_state(self.root)
            except (OSError, StateCorruptionError):
                state = TaskBoardState()
            if not state.enabled:
                return f"The task board is already off. Use {command} to post one."
            # Recorded as the human's choice: unlike a stale board, a stopped
            # one is never replaced automatically.
            save_task_board_state(
                replace(state, enabled=False, stopped_by_human=True), self.root,
            )
            return (
                "Task board updates stopped. The last board stays in the chat as it is. "
                f"Use {command} to post a fresh one."
            )
        if choice.split(maxsplit=1)[:1] == ["repost"]:
            return self._task_board_repost_command(choice.split()[1:])
        if choice:
            return _help_message("board", command_prefix=self.command_prefix)

        # The board lives in the locked conversation; this is the only place
        # that chooses where it goes.
        chat_id = _allowed_conversation_id(self.client)
        if chat_id is None:
            return (
                f"{self.display_name} needs {provider_label(self.channel_name)} to be "
                "locked to one conversation before posting a task board."
            )
        try:
            previous = load_task_board_state(self.root)
        except (OSError, StateCorruptionError):
            previous = TaskBoardState()
        rendered = self._render_task_board()
        event_key = _CURRENT_EVENT_KEY.get()
        # Keyed to the inbound event so a retried /board never posts twice.
        key = (
            f"inbox:{event_key}:task-board"
            if event_key
            else f"daemon:{self.daemon_epoch.generation}:task-board:{uuid4().hex}"
        )
        delivery = self._deliver_message(chat_id, rendered.text, notification_key=key)
        if not delivery.delivered:
            return f"{self.display_name} could not post the task board: {delivery.error}"
        message_id = normalize_message_id(delivery.message_id)
        if message_id is None:
            save_task_board_state(replace(previous, enabled=False), self.root)
            return (
                "Task board posted, but this chat provider did not return a message id, "
                "so it cannot be kept up to date."
            )
        # A fresh board starts with nothing below it.
        save_task_board_state(
            TaskBoardState(
                enabled=True,
                chat_id=chat_id,
                message_id=message_id,
                last_digest=rendered.digest,
                messages_since_board=0,
                last_reposted_at=_utc_now().isoformat(),
            ),
            self.root,
        )
        self._task_board_error = ""
        self._task_board_retry_at = None
        pin_note = self._pin_task_board(chat_id, message_id)
        lines = [
            f"Task board posted{pin_note}. {self.display_name} edits it as tasks change; "
            "edits do not send notifications. While it is active, each task posts only a "
            "start line and a final result.",
        ]
        if (
            previous.chat_id is not None
            and previous.message_id is not None
            and (previous.chat_id, previous.message_id) != (chat_id, message_id)
        ):
            unpinned, deleted = self._retire_task_board_message(
                previous.chat_id, previous.message_id,
            )
            if deleted:
                lines.append("The previous board was removed.")
            elif unpinned:
                lines.append(
                    "The previous board was unpinned; the chat did not allow deleting it."
                )
            else:
                lines.append("The previous board is no longer updated.")
        repost = board_repost_settings(self.root)
        if repost.enabled:
            lines.append(
                "It is posted again near the bottom of the chat when more than "
                f"{repost.threshold} messages appear below it (checked every "
                f"{format_task_timeout(repost.interval_seconds)}; {command} repost off "
                "turns this off)."
            )
        lines.append(f"Use {command} off to stop updates.")
        return "\n".join(lines)

    def _task_board_repost_command(self, words: list[str]) -> str:
        command = f"{self.command_prefix}board repost"
        usage = (
            f"Use {command} <interval> <count> (for example {command} 1h 10), "
            f"{command} off, {command} on, or {command} default."
        )
        try:
            if not words:
                current = board_repost_settings(self.root)
                return "\n".join(
                    [f"Task board re-post: {format_board_repost(current)}.", usage]
                )
            if len(words) == 1 and words[0] in {"off", "stop", "disable"}:
                save_board_repost_settings(enabled=False, root=self.root)
                return (
                    "Task board re-posting is off. The board stays where it is and is "
                    f"still edited in place. Use {command} on to turn it back on."
                )
            if len(words) == 1 and words[0] in {"on", "enable"}:
                settings = save_board_repost_settings(enabled=True, root=self.root)
            elif len(words) == 1 and words[0] in {"default", "reset"}:
                settings = reset_board_repost_settings(self.root)
            elif len(words) == 2:
                try:
                    interval = parse_board_repost_interval(words[0])
                    threshold = parse_board_repost_threshold(words[1])
                except ValueError as error:
                    return f"{error}\n{usage}"
                settings = save_board_repost_settings(
                    enabled=True,
                    interval_seconds=interval,
                    threshold=threshold,
                    root=self.root,
                )
            else:
                return usage
        except (OSError, ValueError) as error:
            return f"{self.display_name} could not save the task board re-post setting: {error}"
        # Apply a new interval from now on rather than after the old one.
        self._task_board_repost_checked_at = None
        return (
            f"Task board re-post: {format_board_repost(settings)}. "
            f"{self.display_name} checks every {format_task_timeout(settings.interval_seconds)} "
            f"and, when more than {settings.threshold} messages appeared after the board, "
            "posts a fresh one silently and removes the old one where the chat allows it."
        )

    def _pin_task_board(self, chat_id: ConversationId, message_id: MessageId) -> str:
        """Pin the board when the provider supports it; return a reply fragment."""

        if not isinstance(self.client, MessagePinProvider):
            return " (this chat provider cannot pin messages, so it is not pinned)"
        try:
            self.effect_fence.run_authorized(
                "chat.pin",
                ("chat.pin",),
                self.client.pin_message,
                chat_id,
                message_id,
            )
        except (OSError, ChatProviderError, CapabilityAuthorizationError) as error:
            _record_system_event(
                "task_board_pin_failed",
                self.root,
                status="failed",
                details={
                    "provider": self.channel_name,
                    "chat_id": chat_id,
                    "message_id": message_id,
                    "error": str(error),
                },
            )
            return f" but could not be pinned ({_clip_activity_text(str(error), limit=160)})"
        return " and pinned"

    def _refresh_task_board(self, now: datetime | None = None) -> None:
        """Edit the board when its content changed; never raise into run_once."""

        try:
            self._refresh_task_board_once(now or _utc_now())
        except StaleDaemonEpoch:
            raise
        except Exception as error:
            message = f"{type(error).__name__}: {error}"
            if message != self._task_board_error:
                # Log each distinct failure once instead of every poll cycle.
                self._task_board_error = message
                _record_system_event(
                    "task_board_refresh_failed",
                    self.root,
                    status="failed",
                    details={"error": message},
                )

    def _refresh_task_board_once(self, now: datetime) -> None:
        state = load_task_board_state(self.root)
        if not state.active:
            # Off, never posted, or stopped by the human: nothing to heal.
            return
        assert state.chat_id is not None and state.message_id is not None
        if self._task_board_retry_at is not None and now < self._task_board_retry_at:
            # The chat asked Enoch to slow down; edit on a later cycle.
            return
        self._task_board_retry_at = None
        if state.stale_since:
            self._recover_stale_task_board(state, now)
            return
        rendered = self._render_task_board()
        if rendered.digest == state.last_digest:
            return
        result = self._safe_edit_message(
            state.chat_id,
            state.message_id,
            rendered.text,
            # Unique per attempt: the footer time and a repeated body must
            # never collide with an earlier journal entry for this message.
            notification_key=(
                f"{TASK_BOARD_EDIT_KEY_PREFIX}{state.message_id}:"
                f"{rendered.digest[:16]}:{uuid4().hex}"
            ),
        )
        failure = None if result.delivered else classify_board_edit_error(result.error)
        if failure is None or failure.kind == EDIT_UNCHANGED:
            # "Not modified" means the message already shows this board, for
            # example after an edit whose reply was lost.
            # Locked updates keyed to this message: the message counter may
            # have moved on while the edit was in flight.
            update_task_board_state(
                self.root,
                expected_message_id=state.message_id,
                last_digest=rendered.digest,
                edit_failures=0,
            )
            self._task_board_error = ""
            return
        self._task_board_edit_failed(state, failure, result.error, now)

    def _task_board_edit_failed(
        self,
        state: TaskBoardState,
        failure: BoardEditFailure,
        error: str,
        now: datetime,
    ) -> None:
        """Keep and retry a board after a failed edit, or replace a gone one."""

        if failure.kind == EDIT_TRANSIENT:
            # Network trouble, a timeout, a 5xx or a rate limit: the board is
            # fine. last_digest is unchanged, so a later cycle edits again.
            if failure.retry_after:
                wait = min(timedelta(seconds=failure.retry_after), TASK_BOARD_MAX_RETRY_AFTER)
                self._task_board_retry_at = now + wait
            self._log_task_board_edit_failure(state, failure, error, state.edit_failures)
            return
        failures = state.edit_failures + 1
        stale = failure.kind == EDIT_GONE or failures >= TASK_BOARD_EDIT_FAILURE_LIMIT
        changes: dict[str, object] = {"edit_failures": failures}
        if stale:
            changes["stale_since"] = now.isoformat()
        updated = update_task_board_state(
            self.root,
            expected_message_id=state.message_id,
            require_active=True,
            **changes,
        )
        if updated is None:
            # A new board was posted, or the human stopped it, meanwhile.
            return
        if not stale:
            self._log_task_board_edit_failure(state, failure, error, failures)
            return
        # Marked once per board, so this is logged once.
        self._task_board_error = ""
        _record_system_event(
            "task_board_stale",
            self.root,
            status="failed",
            details={
                "provider": self.channel_name,
                "chat_id": state.chat_id,
                "message_id": state.message_id,
                "error": error,
                "reason": failure.kind,
                "edit_failures": failures,
            },
        )
        self._recover_stale_task_board(updated, now)

    def _log_task_board_edit_failure(
        self,
        state: TaskBoardState,
        failure: BoardEditFailure,
        error: str,
        failures: int,
    ) -> None:
        # Once per distinct error rather than every cycle; numbers such as a
        # "retry after" countdown do not make an error distinct.
        key = f"edit:{failure.kind}:{_TASK_BOARD_ERROR_NUMBERS.sub('#', error)}"
        if key == self._task_board_error:
            return
        self._task_board_error = key
        _record_system_event(
            "task_board_edit_failed",
            self.root,
            status="failed",
            details={
                "provider": self.channel_name,
                "chat_id": state.chat_id,
                "message_id": state.message_id,
                "error": error,
                "kind": failure.kind,
                "retry_after": failure.retry_after,
                "edit_failures": failures,
            },
        )

    def _recover_stale_task_board(self, state: TaskBoardState, now: datetime) -> None:
        """Replace a board that can no longer be edited, at most once per interval."""

        last_attempt = _parse_utc(state.last_recovery_at)
        if (
            last_attempt is not None
            and timedelta(0) <= now - last_attempt < TASK_BOARD_RECOVERY_INTERVAL
        ):
            return
        # Stamp the attempt first, so a failing send is not retried every cycle.
        marked = update_task_board_state(
            self.root,
            expected_message_id=state.message_id,
            require_active=True,
            last_recovery_at=now.isoformat(),
        )
        if marked is None:
            return
        try:
            self._repost_task_board(marked, now, reason="stale")
        except ChatProviderError as error:
            # The stale board stays tracked; the next attempt waits an interval.
            message = f"recovery:{_TASK_BOARD_ERROR_NUMBERS.sub('#', str(error))}"
            if message != self._task_board_error:
                self._task_board_error = message
                _record_system_event(
                    "task_board_recovery_failed",
                    self.root,
                    status="failed",
                    details={
                        "provider": self.channel_name,
                        "chat_id": state.chat_id,
                        "message_id": state.message_id,
                        "error": str(error),
                    },
                )
            return
        self._task_board_error = ""

    def _count_task_board_message(self, conversation_id: ConversationId | None) -> None:
        """Count one chat message below the board; never raise into the caller."""

        try:
            count_task_board_message(conversation_id, self.root)
        except Exception:
            # Bookkeeping only: at worst the board is re-posted a little late.
            pass

    def _count_delivered_task_board_message(self, record: NotificationRecord) -> None:
        # The board's own posts start a new count rather than adding to it.
        if _is_task_board_notification(record.idempotency_key):
            return
        self._count_task_board_message(record.conversation_id)

    def _maybe_repost_task_board(self, now: datetime | None = None) -> None:
        """Re-post a board that drifted up the chat; never raise into run_once."""

        try:
            self._maybe_repost_task_board_once(now or _utc_now())
        except StaleDaemonEpoch:
            raise
        except Exception as error:
            message = f"{type(error).__name__}: {error}"
            if message != self._task_board_repost_error:
                # Log each distinct failure once instead of every check.
                self._task_board_repost_error = message
                _record_system_event(
                    "task_board_repost_failed",
                    self.root,
                    status="failed",
                    details={"error": message},
                )

    def _maybe_repost_task_board_once(self, now: datetime) -> None:
        settings = board_repost_settings(self.root)
        if not settings.enabled:
            return
        interval = timedelta(seconds=settings.interval_seconds)
        last_check = self._task_board_repost_checked_at
        if last_check is not None and now - last_check < interval:
            return
        state = load_task_board_state(self.root)
        if last_check is None:
            # After a restart, keep the cadence of the last board post.
            posted = _parse_utc(state.last_reposted_at)
            if posted is not None and timedelta(0) <= now - posted < interval:
                return
        self._task_board_repost_checked_at = now
        if not state.active or state.messages_since_board <= settings.threshold:
            return
        self._repost_task_board(state, now)
        self._task_board_repost_error = ""

    def _repost_task_board(
        self,
        state: TaskBoardState,
        now: datetime,
        *,
        reason: str = "drift",
    ) -> None:
        """Post the board again below newer messages and retire the old one.

        ``reason`` is "drift" for the throttled re-post and "stale" when the
        old board can no longer be edited.
        """

        assert state.chat_id is not None and state.message_id is not None
        old_message_id = state.message_id
        rendered = self._render_task_board()
        delivery = self._deliver_message(
            state.chat_id,
            rendered.text,
            notification_key=f"{TASK_BOARD_REPOST_KEY_PREFIX}{old_message_id}:{uuid4().hex}",
            silent=True,
        )
        if not delivery.delivered:
            # Keep the old board; the next check tries again.
            raise ChatProviderError(f"could not post a fresh task board: {delivery.error}")
        message_id = normalize_message_id(delivery.message_id)
        if message_id is None:
            raise ChatProviderError(
                "the chat provider did not return an id for the fresh task board"
            )
        # Switch first, so a crash below never leaves the state pointing at a
        # message that is about to be deleted. Never revive a stopped board.
        switched = update_task_board_state(
            self.root,
            expected_message_id=old_message_id,
            require_active=True,
            message_id=message_id,
            chat_id=state.chat_id,
            enabled=True,
            last_digest=rendered.digest,
            messages_since_board=0,
            last_reposted_at=now.isoformat(),
            stale_since="",
            edit_failures=0,
        )
        if switched is None:
            # /board posted or stopped the board meanwhile; this one is unused.
            deleted = self._delete_task_board_message(state.chat_id, message_id)
            _record_system_event(
                "task_board_repost_superseded",
                self.root,
                details={
                    "chat_id": state.chat_id,
                    "message_id": message_id,
                    "unused_board_deleted": deleted,
                },
            )
            return
        self._task_board_error = ""
        self._pin_task_board(state.chat_id, message_id)
        unpinned, deleted = self._retire_task_board_message(state.chat_id, old_message_id)
        _record_system_event(
            "task_board_reposted",
            self.root,
            details={
                "provider": self.channel_name,
                "chat_id": state.chat_id,
                "old_message_id": old_message_id,
                "message_id": message_id,
                "reason": reason,
                "messages_since_board": state.messages_since_board,
                "old_board_unpinned": unpinned,
                "old_board_deleted": deleted,
            },
        )

    def _retire_task_board_message(
        self, chat_id: ConversationId, message_id: MessageId,
    ) -> tuple[bool, bool]:
        """Unpin, then delete, a board a fresh one replaced; never raise.

        Unpinning first takes the old board out of the pinned bar even when
        the chat refuses to delete it (Telegram, for messages older than 48
        hours). Returns whether it was unpinned and whether it was deleted.
        """

        unpinned = self._unpin_task_board_message(chat_id, message_id)
        deleted = self._delete_task_board_message(chat_id, message_id)
        return unpinned, deleted

    def _unpin_task_board_message(
        self, chat_id: ConversationId, message_id: MessageId,
    ) -> bool:
        """Unpin a retired board where the provider can; never raise."""

        if not isinstance(self.client, MessageUnpinProvider):
            # Older providers: deleting the board is the only clean-up.
            return False
        try:
            # Undoing Enoch's own pin needs the same grant as pinning.
            self.effect_fence.run_authorized(
                "chat.unpin",
                ("chat.pin",),
                self.client.unpin_message,
                chat_id,
                message_id,
            )
        except StaleDaemonEpoch:
            raise
        except Exception as error:
            # Each retired board is tried once, so this is logged once.
            _record_system_event(
                "task_board_unpin_failed",
                self.root,
                status="failed",
                details={
                    "provider": self.channel_name,
                    "chat_id": chat_id,
                    "message_id": message_id,
                    "error": str(error),
                },
            )
            return False
        return True

    def _delete_task_board_message(
        self, chat_id: ConversationId, message_id: MessageId,
    ) -> bool:
        """Delete a retired board where the provider can; never raise."""

        if not isinstance(self.client, MessageDeleteProvider):
            return False
        try:
            self.effect_fence.run_authorized(
                "chat.delete",
                ("chat.delete",),
                self.client.delete_message,
                chat_id,
                message_id,
            )
        except StaleDaemonEpoch:
            raise
        except Exception as error:
            # For example, the message is too old to delete. Each retired
            # board is tried once, so this is logged once; it stays in place.
            _record_system_event(
                "task_board_delete_failed",
                self.root,
                status="failed",
                details={
                    "provider": self.channel_name,
                    "chat_id": chat_id,
                    "message_id": message_id,
                    "error": str(error),
                },
            )
            return False
        return True


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_utc(value: str) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


# Journal keys of board edits and automatic board posts; neither is replayed
# after a restart (see EnochApplication.__init__).
TASK_BOARD_EDIT_KEY_PREFIX = "task-board:"
TASK_BOARD_REPOST_KEY_PREFIX = "task-board-repost:"
# Digits in board errors (message ids, "retry after" countdowns) that do not
# make an error distinct for log-once purposes.
_TASK_BOARD_ERROR_NUMBERS = re.compile(r"\d+")


def _is_task_board_notification(key: str) -> bool:
    """True for the keys /board and the re-post use to send a board message."""

    return key.startswith("task-board") or ":task-board" in key
