"""Opt-in task board: one chat message that is edited as task status changes.

This module is provider-agnostic. It renders the board text from the same task
queue snapshot that backs ``/queue``, plus a ``Needs you`` line with the
watched reviews that cannot progress without the human, a one-line summary of
the pending backlog and a one-line account quota summary, and persists which
chat message is the board. Sending, editing, and pinning stay in the
application shell so they go through the durable notification journal and the
daemon effect fence.

The state also counts the chat messages that appeared after the board message
(inbound and outbound, never edits) so the shell can post a fresh board once
the old one has drifted up the conversation.

A board stopped by the human (``/board off``) is never revived on its own.
A board whose message can no longer be edited is instead marked stale and
replaced by a fresh one; :func:`classify_board_edit_error` decides which edit
failures are harmless, which are worth retrying, and which mean the message
is gone.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
from pathlib import Path
import re

from enoch.app.pending_merges import (
    BOARD_BEHIND,
    BOARD_BLOCKED,
    BOARD_CONFLICTS,
    BOARD_DRAFT,
    BOARD_FAILED,
    BOARD_READY,
    BoardReview,
)
from enoch.backlog import BacklogItem, promotion_order
from enoch.paths import private_state_path
from enoch.quota import _label, _number, _timestamp, quota_provider_label
from enoch.providers.contracts import (
    ConversationId,
    MessageId,
    normalize_conversation_id,
    normalize_message_id,
)
from enoch.state import atomic_write, file_transaction, load_json_object
from enoch.tasks.queue import TaskJob, TaskQueueStatus


SCHEMA_VERSION = 1
TASK_BOARD_STATE_FILE = "task_board.json"
# Conservative across chat providers; Telegram's hard limit is 4096 characters.
TASK_BOARD_MAX_CHARS = 3000
REQUEST_LIMIT = 80
# The backlog preview is a single line: a few items with short labels.
BACKLOG_PREVIEW_ITEMS = 2
BACKLOG_LABEL_LIMIT = 36
BACKLOG_SHORT_LABEL_LIMIT = 18
# The "Needs you" line is a single line: a few reviews, then "+N more".
NEEDS_YOU_MAX_ITEMS = 5
NEEDS_YOU_PREVIEW_ITEMS = 4
NEEDS_YOU_SHORT_ITEMS = 2
# Why a pending merge stopped, when that (not the review's current status) is
# what the human needs to know, and whether asking to merge again is the fix.
_MERGE_STOP_REASONS = {
    "timeout": ("merge timed out", "merge timed out", True),
    "foreign-head": ("new commits pushed", "new commits", True),
    "update-failed": ("branch update failed", "update failed", False),
    "cannot-update": ("out of date, can't update", "out of date", False),
}
# The quota line shows a few windows, rounded so it changes (and the board is
# edited) only when a 10% bucket or a reset time changes. Below the exact
# threshold the real percent is shown, since that is when it matters.
QUOTA_BUCKET_PERCENT = 10
QUOTA_EXACT_BELOW_PERCENT = 20
QUOTA_PRIMARY_WINDOWS = 2
QUOTA_WINDOW_LABEL_LIMIT = 16
# HH:MM alone is ambiguous for a reset more than a day away.
QUOTA_RESET_HORIZON = timedelta(hours=24)
_SENTENCE_BREAK = re.compile(r"(?<=[.!?])\s+|(?<=[。！？])")

# Edit failures that are neither transient nor a sign the message is gone
# make the board stale after this many consecutive attempts.
TASK_BOARD_EDIT_FAILURE_LIMIT = 3
# A stale board is replaced at most once per interval, so a board that keeps
# disappearing never floods the chat with fresh copies.
TASK_BOARD_RECOVERY_INTERVAL = timedelta(minutes=10)
# Upper bound for a provider's "retry after" request.
TASK_BOARD_MAX_RETRY_AFTER = timedelta(hours=1)

# Outcomes of classify_board_edit_error.
EDIT_UNCHANGED = "unchanged"  # The message already shows this text: success.
EDIT_TRANSIENT = "transient"  # Network, timeout, 5xx or rate limit: retry later.
EDIT_GONE = "gone"  # Deleted or no longer editable: post a fresh board.
EDIT_FAILED = "failed"  # Anything else: retry, then a fresh board past the limit.

_EDIT_UNCHANGED_MARKERS = ("message is not modified",)
_EDIT_GONE_MARKERS = (
    "message to edit not found",
    "message can't be edited",
    "message cant be edited",
    "message_id_invalid",
)
_EDIT_TRANSIENT_MARKERS = (
    "too many requests",
    "network error",
    "timed out",
    "timeout",
    "temporarily unavailable",
    "connection reset",
    "connection refused",
    "connection aborted",
    "remote end closed",
    "internal server error",
    "bad gateway",
    "service unavailable",
)
# "(429)" and "(5xx)" as the Telegram provider reports Bot API error codes.
_EDIT_TRANSIENT_STATUS = re.compile(r"\((?:429|5\d\d)\)")
_RETRY_AFTER = re.compile(r"retry after (\d+)")


@dataclass(frozen=True)
class TaskBoardState:
    # True while the board should be kept up to date.
    enabled: bool = False
    chat_id: ConversationId | None = None
    message_id: MessageId | None = None
    last_digest: str = ""
    # Chat messages that appeared after the board message (not edits).
    messages_since_board: int = 0
    # ISO time the current board message was posted, by /board or a re-post.
    last_reposted_at: str = ""
    # Set by /board off and cleared by /board: a stopped board is never
    # revived automatically, unlike a stale one.
    stopped_by_human: bool = False
    # ISO time the board message was found gone or uneditable; a fresh board
    # replaces it. Empty while the board is healthy.
    stale_since: str = ""
    # Consecutive failed edits that were neither transient nor "gone".
    edit_failures: int = 0
    # ISO time of the last automatic attempt to replace a stale board.
    last_recovery_at: str = ""

    @property
    def active(self) -> bool:
        """True when the board should be kept up to date (stale or not)."""

        return (
            self.enabled
            and not self.stopped_by_human
            and self.chat_id is not None
            and self.message_id is not None
        )


@dataclass(frozen=True)
class BoardEditFailure:
    kind: str
    # Seconds the provider asked to wait before the next attempt, if any.
    retry_after: int | None = None


def classify_board_edit_error(error: str) -> BoardEditFailure:
    """Classify the error text of a failed board edit.

    The notification journal keeps only the error text, so this matches the
    wording chat APIs use (Telegram's included): "message is not modified"
    is success; network errors, timeouts, 5xx and 429 (with any
    "retry after N") are transient; "message to edit not found" and
    "message can't be edited" mean the message is gone. Anything else,
    including a bare "call failed" from an older provider, is a plain failure.
    """

    text = " ".join(str(error).split()).lower()
    if any(marker in text for marker in _EDIT_UNCHANGED_MARKERS):
        return BoardEditFailure(EDIT_UNCHANGED)
    if any(marker in text for marker in _EDIT_GONE_MARKERS):
        return BoardEditFailure(EDIT_GONE)
    retry = _RETRY_AFTER.search(text)
    if retry is not None:
        return BoardEditFailure(EDIT_TRANSIENT, retry_after=int(retry.group(1)))
    if _EDIT_TRANSIENT_STATUS.search(text) or any(
        marker in text for marker in _EDIT_TRANSIENT_MARKERS
    ):
        return BoardEditFailure(EDIT_TRANSIENT)
    return BoardEditFailure(EDIT_FAILED)


@dataclass(frozen=True)
class RenderedTaskBoard:
    text: str
    digest: str


def task_board_path(root: Path | None = None) -> Path:
    return private_state_path(TASK_BOARD_STATE_FILE, root)


def load_task_board_state(root: Path | None = None) -> TaskBoardState:
    data = load_json_object(task_board_path(root))
    return _parse_state(data)


def save_task_board_state(state: TaskBoardState, root: Path | None = None) -> None:
    path = task_board_path(root)
    with file_transaction(path):
        _write_state(path, state)


def update_task_board_state(
    root: Path | None = None,
    *,
    expected_message_id: MessageId | None = None,
    require_active: bool = False,
    **changes: object,
) -> TaskBoardState | None:
    """Apply ``changes`` to the stored state under the state file lock.

    When ``expected_message_id`` is given, the update applies only while that message
    is still the board, so a slow edit never overwrites a newer board, and a
    concurrent message count is never lost. With ``require_active``, it also
    applies only while the board is still active, so automatic bookkeeping
    never revives a board the human stopped meanwhile. Returns the saved
    state, or None when the board moved on or was stopped.
    """

    path = task_board_path(root)
    with file_transaction(path):
        state = _parse_state(load_json_object(path))
        if expected_message_id is not None and state.message_id != expected_message_id:
            return None
        if require_active and not state.active:
            return None
        updated = replace(state, **changes)
        _write_state(path, updated)
        return updated


def count_task_board_message(
    conversation_id: ConversationId | None,
    root: Path | None = None,
) -> bool:
    """Count one chat message that appeared after an active board.

    Only messages in the board's own conversation count. Returns whether the
    counter changed.
    """

    path = task_board_path(root)
    if not path.exists():
        return False
    with file_transaction(path):
        state = _parse_state(load_json_object(path))
        if not state.active or normalize_conversation_id(conversation_id) != state.chat_id:
            return False
        _write_state(path, replace(state, messages_since_board=state.messages_since_board + 1))
        return True


def _parse_state(data: Mapping) -> TaskBoardState:
    # Every field has a default, so state files written before a field
    # existed still load.
    return TaskBoardState(
        enabled=data.get("enabled") is True,
        chat_id=normalize_conversation_id(data.get("chat_id")),
        message_id=normalize_message_id(data.get("message_id")),
        last_digest=str(data.get("last_digest") or ""),
        messages_since_board=_count(data.get("messages_since_board")),
        last_reposted_at=str(data.get("last_reposted_at") or ""),
        stopped_by_human=data.get("stopped_by_human") is True,
        stale_since=str(data.get("stale_since") or ""),
        edit_failures=_count(data.get("edit_failures")),
        last_recovery_at=str(data.get("last_recovery_at") or ""),
    )


def _write_state(path: Path, state: TaskBoardState) -> None:
    payload = {
        "schema_version": SCHEMA_VERSION,
        "enabled": state.enabled,
        "chat_id": state.chat_id,
        "message_id": state.message_id,
        "last_digest": state.last_digest,
        "messages_since_board": state.messages_since_board,
        "last_reposted_at": state.last_reposted_at,
        "stopped_by_human": state.stopped_by_human,
        "stale_since": state.stale_since,
        "edit_failures": state.edit_failures,
        "last_recovery_at": state.last_recovery_at,
    }
    atomic_write(path, json.dumps(payload, indent=2, sort_keys=True) + "\n")


def _count(value: object) -> int:
    if isinstance(value, bool):
        return 0
    try:
        return max(0, int(value))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0


def render_task_board(
    status: TaskQueueStatus,
    *,
    updated_at: datetime,
    title: str = "Task board",
    queue_command: str = "/queue",
    max_chars: int = TASK_BOARD_MAX_CHARS,
    merging: tuple[str, ...] = (),
    open_reviews: Iterable[BoardReview] = (),
    backlog: Iterable[BacklogItem] = (),
    quota_line: str = "",
    held_by: str = "",
    usage_line: str = "",
    stalled: Mapping[int, str] | None = None,
) -> RenderedTaskBoard:
    """Render the board text and a digest of everything except the footer.

    The digest ignores the ``Updated HH:MM`` footer so the caller edits the
    message only when task content changes, not every minute. ``merging``
    lists reviews waiting to be merged automatically; its section appears only
    when it is non-empty. ``open_reviews`` holds the other open reviews Enoch
    watches, with their cached state; one ``Needs you:`` line lists those that
    cannot progress without the human, each with a short reason (see
    :func:`needs_you_reason`), and is left out when there are none. Reviews
    still progressing on their own are not shown. ``backlog`` holds the
    pending backlog items; when there are any, one ``Up next:`` line previews
    them in promotion order.
    A task paused because the task it depends on failed or its PR did not
    land (``TaskJob.dependency_blocked``) needs the human: it is listed under
    ``Needs you (resume or cancel)`` with its short reason, not under Paused.
    A queued task waiting for an earlier task says ``(after #N)``. ``stalled``
    maps queued tasks that wait on an open PR nothing is moving toward a
    merge to a short reason; they are listed under ``Needs you (resume or
    cancel)`` too, not under Queued.
    ``quota_line`` (see :func:`render_quota_line`) is shown last, just above
    the footer, when it is non-empty. ``usage_line`` (today's token usage,
    already rounded by the caller so the digest stays stable) sits just
    above the quota line. ``held_by`` names the review (``#91``)
    whose pending merge holds queued tasks; the Queued heading then says so.
    """

    footer = f"Updated {_local_clock(updated_at)}"
    body = _render_body(
        status,
        title=title,
        queue_command=queue_command,
        max_chars=max_chars - len(footer) - 2,
        merging=merging,
        needs_you=_needs_you_items(open_reviews),
        backlog=promotion_order(backlog),
        quota_line=quota_line,
        held_by=held_by,
        usage_line=usage_line,
        stalled=dict(stalled or {}),
    )
    digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
    return RenderedTaskBoard(text=f"{body}\n\n{footer}", digest=digest)


def _render_body(
    status: TaskQueueStatus,
    *,
    title: str,
    queue_command: str,
    max_chars: int,
    merging: tuple[str, ...] = (),
    needs_you: tuple[_NeedsYou, ...] = (),
    backlog: tuple[BacklogItem, ...] = (),
    quota_line: str = "",
    held_by: str = "",
    usage_line: str = "",
    stalled: Mapping[int, str] | None = None,
) -> str:
    stalled = stalled or {}
    pending = [job for job in status.pending if job.id not in stalled]
    queued = (
        f"Queued (waiting for {held_by} to land)"
        if held_by and pending
        else "Queued"
    )
    sections = [
        _Section(
            "Running",
            [_running_item(status.running)] if status.running is not None else [],
        ),
        _Section(queued, [_task_item(job) for job in pending]),
        _Section(
            "Paused",
            [
                _task_item(job)
                for job in status.paused
                if not job.needs_attention and not job.dependency_blocked
            ],
        ),
    ]
    held = [job for job in status.paused if job.needs_attention]
    blocked = [_task_item(job) for job in status.paused if job.dependency_blocked]
    blocked += [
        _task_item(job, reason=stalled[job.id]) for job in status.pending if job.id in stalled
    ]
    if status.awaiting:
        sections.append(_Section("Awaiting completion", [_task_item(job) for job in status.awaiting]))
    if held:
        sections.append(_Section("Needs attention (retry or cancel)", [_task_item(job) for job in held]))
    if blocked:
        sections.append(_Section("Needs you (resume or cancel)", blocked))
    if merging:
        sections.append(
            _Section("Merging", [f"- {_short(item, REQUEST_LIMIT)}" for item in merging])
        )
    backlog_forms = _backlog_line_forms(backlog) or [""]
    review_forms = _needs_you_line_forms(needs_you) or [""]
    # The one-line summaries give way before any task item: first the backlog
    # preview shrinks to a bare count, then the usage line and then the quota
    # line are dropped, then the "Needs you" line shrinks to short reasons,
    # fewer reviews and a count, and finally disappears.
    candidates = [(review_forms[0], line, usage_line, quota_line) for line in backlog_forms]
    if usage_line:
        candidates.append((review_forms[0], backlog_forms[-1], "", quota_line))
    if quota_line:
        candidates.append((review_forms[0], backlog_forms[-1], "", ""))
    candidates += [(line, backlog_forms[-1], "", "") for line in review_forms[1:]]
    if review_forms[0]:
        candidates.append(("", backlog_forms[-1], "", ""))
    for review_line, backlog_line, usage_line, quota_line in candidates:
        text = _join(
            title, sections, queue_command, review_line, backlog_line, quota_line,
            usage_line=usage_line,
        )
        if len(text) <= max_chars:
            break
    # Drop items from the longest section until the board fits, noting how
    # many were hidden so the reader knows to use /queue for the full list.
    while len(text) > max_chars:
        candidate = max(sections, key=lambda section: len(section.shown))
        if len(candidate.shown) <= 1:
            break
        candidate.shown.pop()
        candidate.hidden += 1
        text = _join(
            title, sections, queue_command, review_line, backlog_line, quota_line,
            usage_line=usage_line,
        )
    if len(text) > max_chars:
        text = text[: max(0, max_chars - 1)].rstrip() + "…"
    return text


@dataclass
class _Section:
    heading: str
    shown: list[str]
    hidden: int = 0


def _join(
    title: str,
    sections: list[_Section],
    queue_command: str,
    review_line: str = "",
    backlog_line: str = "",
    quota_line: str = "",
    *,
    usage_line: str = "",
) -> str:
    lines = [title]
    for section in sections:
        lines.extend(["", f"{section.heading}:"])
        if not section.shown:
            lines.append("- none")
            continue
        lines.extend(section.shown)
        if section.hidden:
            lines.append(f"- … {section.hidden} more (see {queue_command})")
    # The "Needs you", backlog, usage and quota lines share one trailing block
    # above the footer.
    trailing = [
        line for line in (review_line, backlog_line, usage_line, quota_line) if line
    ]
    if trailing:
        lines.extend(["", *trailing])
    return "\n".join(lines)


@dataclass(frozen=True)
class _NeedsYou:
    label: str
    reason: str
    short: str


def needs_you_reason(review: BoardReview) -> tuple[str, str] | None:
    """Return ``(reason, short reason)`` when ``review`` needs the human.

    Returns None while the review progresses on its own: CI running, or its
    CI watch still re-running jobs or waiting for a fix task. A draft or a
    merge conflict never clears on its own, so it counts even then. Once the
    CI watch has settled, nothing merges the review without a request, so:

    - red CI says whether it also fails on the base branch or whether the
      automatic fix attempts are used up;
    - a review blocked for a non-CI reason (branch protection, such as
      unresolved review threads) says so;
    - a pending merge that stopped (timed out, new commits pushed, or the
      branch could not be updated) says why;
    - a ready or out-of-date review on Enoch's own repository asks for
      ``merge #N``, which updates it first when needed. A ready review on
      another repository is the human's call; it is never auto-merged.
    """

    own = not review.repository
    ask = f", say merge #{review.number}" if own else ""
    status = review.status
    if status == BOARD_DRAFT:
        return "draft", "draft"
    if status == BOARD_CONFLICTS:
        return "merge conflict", "conflict"
    if not review.settled:
        return None
    if status == BOARD_FAILED:
        if "main-failure" in (review.stop_reason, review.merge_stopped):
            return "CI fails on base too", "CI red on base"
        if (
            review.fix_attempts
            or review.stop_reason == "exhausted"
            or review.merge_stopped == "fix-attempts-exhausted"
        ):
            return "CI red, fixes used up", "CI red"
        return "CI red", "CI red"
    if status == BOARD_BLOCKED:
        return "blocked, not by CI (review threads?)", "blocked"
    stopped = _MERGE_STOP_REASONS.get(review.merge_stopped)
    if stopped is not None:
        reason, short, merge_again = stopped
        return reason + (ask if merge_again else ""), short
    if status == BOARD_READY:
        return ("ready" + ask if own else "ready, your call"), "ready"
    if status == BOARD_BEHIND:
        return "out of date" + ask, "out of date"
    return None


def _needs_you_items(reviews: Iterable[BoardReview]) -> tuple[_NeedsYou, ...]:
    """The reviews that need the human, one per review, in a stable order.

    Enoch's own repository comes first, then other repositories, each by
    number, so a review keeps its place while its reason changes.
    """

    unique = {
        (review.repository.casefold(), review.number): review
        for review in reviews
        if review.number
    }
    items = []
    for key in sorted(unique):
        review = unique[key]
        reason = needs_you_reason(review)
        if reason is not None:
            items.append(_NeedsYou(_review_label(review), *reason))
    return tuple(items)


def _review_label(review: BoardReview) -> str:
    if not review.repository:
        return f"#{review.number}"
    name = review.repository.rstrip("/").rsplit("/", 1)[-1]
    return f"{name}#{review.number}"


def _needs_you_line_forms(items: tuple[_NeedsYou, ...]) -> list[str]:
    """Return the ``Needs you:`` line from fullest to shortest, or none if empty."""

    if not items:
        return []
    shown = len(items) if len(items) <= NEEDS_YOU_MAX_ITEMS else NEEDS_YOU_PREVIEW_ITEMS
    forms = [
        _needs_you_line(items, shown, short=False),
        _needs_you_line(items, shown, short=True),
    ]
    if shown > NEEDS_YOU_SHORT_ITEMS:
        forms.append(_needs_you_line(items, NEEDS_YOU_SHORT_ITEMS, short=True))
    forms.append(f"Needs you: {len(items)} PR{'' if len(items) == 1 else 's'}")
    return list(dict.fromkeys(forms))


def _needs_you_line(items: tuple[_NeedsYou, ...], shown: int, *, short: bool) -> str:
    parts = [f"{item.label} {item.short if short else item.reason}" for item in items[:shown]]
    hidden = len(items) - shown
    if hidden:
        parts.append(f"+{hidden} more")
    return "Needs you: " + " · ".join(parts)


def render_quota_line(
    provider: str,
    snapshot: Mapping | None,
    *,
    now: datetime | None = None,
) -> str:
    """Return one compact quota line for the board, or "" to omit it.

    Example: ``Quota (Claude): 5h 90% · 7d 60% left · 5h resets 20:30``.
    Remaining percentages are rounded to the nearest 10% (exact below 20%),
    so the line changes only when a bucket or a reset time changes. Errors,
    missing data, and unexpected shapes all yield "" rather than raising.
    """

    try:
        return _quota_line(provider, snapshot, now or datetime.now(timezone.utc))
    except Exception:
        return ""


@dataclass(frozen=True)
class _QuotaWindow:
    label: str
    remaining: int
    resets_at: datetime | None


def _quota_line(provider: str, snapshot: Mapping | None, now: datetime) -> str:
    if not isinstance(snapshot, Mapping) or snapshot.get("error"):
        return ""
    raw_windows = snapshot.get("windows")
    if not isinstance(raw_windows, (list, tuple)):
        return ""
    windows: list[_QuotaWindow] = []
    labels: list[str] = []
    for window in raw_windows:
        if not isinstance(window, Mapping):
            continue
        used = _number(window.get("used_percent"))
        if used is None or used < 0:
            continue  # Unknown usage is never shown as a number.
        resets_at = _timestamp(window.get("resets_at"))
        if resets_at is not None and resets_at <= now:
            continue  # The provider has not reported the new window yet.
        label = _label(window.get("label"), limit=QUOTA_WINDOW_LABEL_LIMIT)
        if not label:
            continue
        labels.append(label)
        windows.append(
            _QuotaWindow(label, _display_remaining(100 - used), resets_at)
        )
    if not windows:
        return ""
    prefix = _common_label_prefix(labels)
    windows = [
        _QuotaWindow(window.label[len(prefix):], window.remaining, window.resets_at)
        for window in windows
    ]
    # Keep the line short: the provider's primary windows, plus any other
    # window (for example a per-model one) that is nearly exhausted.
    shown = [
        window
        for index, window in enumerate(windows)
        if index < QUOTA_PRIMARY_WINDOWS or window.remaining < QUOTA_EXACT_BELOW_PERCENT
    ]
    parts = " · ".join(f"{window.label} {window.remaining}%" for window in shown)
    line = f"Quota ({_label(quota_provider_label(provider), limit=24)}): {parts} left"
    soonest = [
        window
        for window in shown
        if window.resets_at is not None and window.resets_at - now <= QUOTA_RESET_HORIZON
    ]
    if soonest:
        # The window closest to running out; ties go to the earlier reset.
        urgent = min(soonest, key=lambda window: (window.remaining, window.resets_at))
        line += f" · {urgent.label} resets {_local_clock(urgent.resets_at)}"
    return line


def _display_remaining(remaining: float) -> int:
    remaining = max(0.0, min(100.0, remaining))
    if remaining < QUOTA_EXACT_BELOW_PERCENT:
        # Round down so the board never overstates what is left.
        return math.floor(remaining)
    return int(math.floor(remaining / QUOTA_BUCKET_PERCENT + 0.5) * QUOTA_BUCKET_PERCENT)


def _common_label_prefix(labels: list[str]) -> str:
    """Return a shared ``name / `` prefix (e.g. Codex's bucket) to drop."""

    if len(labels) < 2:
        return ""
    first, _, _ = labels[0].partition(" / ")
    prefix = f"{first} / "
    if all(label.startswith(prefix) and len(label) > len(prefix) for label in labels):
        return prefix
    return ""


def _backlog_line_forms(items: tuple[BacklogItem, ...]) -> list[str]:
    """Return the ``Up next:`` line from fullest to shortest, or none if empty."""

    if not items:
        return []
    return [
        _backlog_line(items, label_limit=BACKLOG_LABEL_LIMIT),
        _backlog_line(items, label_limit=BACKLOG_SHORT_LABEL_LIMIT),
        _backlog_line(items, label_limit=0),
    ]


def _backlog_line(items: tuple[BacklogItem, ...], *, label_limit: int) -> str:
    head = f"Up next: {len(items)} in backlog"
    if label_limit <= 0:
        return head
    shown = items[:BACKLOG_PREVIEW_ITEMS]
    parts = [
        f"#{item.id} [{item.priority}] {_short(_first_sentence(item.text), label_limit)}"
        for item in shown
    ]
    hidden = len(items) - len(shown)
    if hidden:
        parts.append(f"+{hidden} more")
    return f"{head} ({', '.join(parts)})"


def _first_sentence(text: str) -> str:
    cleaned = " ".join(text.split())
    sentence = _SENTENCE_BREAK.split(cleaned, maxsplit=1)[0].rstrip(".。")
    return sentence or cleaned


def _running_item(job: TaskJob) -> str:
    item = _task_item(job)
    started = _parse_timestamp(job.started_at)
    if started is None:
        return item
    return f"{item} (started {_local_clock(started)})"


def _task_item(job: TaskJob, *, reason: str = "") -> str:
    item = f"- #{job.id} {_short(job.text, REQUEST_LIMIT)}"
    if job.parent_task_id is not None:
        item += f" (retry of #{job.parent_task_id})"
    if reason:
        item += f" ({reason})"
    elif job.dependency_blocked:
        item += f" ({job.dependency_reason or f'#{job.depends_on} did not land'})"
    elif job.depends_on is not None and job.status == "pending" and not job.dependency_overridden:
        item += f" (after #{job.depends_on})"
    return item


def _short(text: str, limit: int) -> str:
    cleaned = " ".join(text.split())
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: limit - 1].rstrip() + "…"


def _parse_timestamp(value: str) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _local_clock(moment: datetime) -> str:
    if moment.tzinfo is not None:
        moment = moment.astimezone()
    return moment.strftime("%H:%M")
