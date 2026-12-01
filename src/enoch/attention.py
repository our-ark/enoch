"""Human attention cost: how often the human steps in, and how long work waits.

Enoch should let one human run several specialist agents, so the scarce
resource is the human's attention, not the agents' capability. ``/usage`` ends
with a short section that measures it for today or the last 7 days:

- touches per landed PR: distinct human interventions attributable to a task
  PR before it landed, divided by the task PRs that landed in the period;
- waiting on you: time when Enoch had work it could not move forward until the
  human acted, with overlapping waits counted once;
- idle before your next task, reported separately: gaps between the task queue
  running empty and the next task the human created.

The README (``/usage``) defines every counted event and lists the blind spots.

Most facts come from what Enoch already records locally: task events, the task
queue, and the merge records in the system log. This module adds a small
private ledger, ``.enoch/attention/<local-date>.jsonl``, only for facts that
nothing else records:

- ``message``: a human chat message arrived (``ts``) and was handled (``end``);
  ``kind`` is ``chat`` (natural language) or ``command`` (a slash command);
- ``merge`` / ``merge-cancel``: the human ran ``/pr merge`` or ``/pr cancel``
  (directly or through a natural-language request) for PR ``pr``;
- ``pr-wait``: a PR was on the task board's ``Needs you`` line from ``since``
  until ``ts``. ``kind`` is ``merge`` (a merge decision) or ``pr`` (anything
  else only the human can clear). Waits still open live in ``open_waits.json``.

A record holds an event type, times and a PR id, never message text. Raw days
are kept for ``RAW_RETENTION_DAYS``. Every public function swallows its own
errors: attention accounting must never break a turn or the daemon loop.
"""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, time as clock_time, timedelta, timezone
import json
import os
from pathlib import Path
import re
import threading
from typing import Any
from urllib.parse import urlsplit

from enoch.app.pending_merges import (
    BOARD_BLOCKED,
    BOARD_CONFLICTS,
    BOARD_DRAFT,
    BOARD_FAILED,
    BoardReview,
    parse_review_url,
)
from enoch.app.task_board import needs_you_reason
from enoch.logs import system_log_dirs
from enoch.paths import private_state_path
from enoch.state import atomic_write
from enoch.tasks.dependencies import DEPENDENCY_PAUSE_TRIGGER, REVIEW_LANDED, review_key
from enoch.tasks.events import TaskEvent, load_task_events
from enoch.tasks.recovery import RECOVERY_HOLD_TRIGGER


ATTENTION_DIRECTORY = "attention"
OPEN_WAITS_FILE = "open_waits.json"
SCHEMA_VERSION = 1
# Long enough to see the message that created a task which lands weeks later.
RAW_RETENTION_DAYS = 35
MAX_DAY_FILE_BYTES = 4 * 1024 * 1024
TASK_EVENT_LIMIT = 50_000
PR_REFERENCE_LIMIT = 200

# Ledger event types.
EVENT_MESSAGE = "message"
EVENT_MERGE = "merge"
EVENT_MERGE_CANCEL = "merge-cancel"
EVENT_PR_WAIT = "pr-wait"
MESSAGE_CHAT = "chat"
MESSAGE_COMMAND = "command"

# Kinds of waiting on the human. Overlapping waits count once, under the
# first kind in this order, so the parts add up to the total.
WAIT_PAUSED = "paused"
WAIT_MERGE = "merge"
WAIT_PR = "pr"
WAIT_LABELS = (
    (WAIT_PAUSED, "paused tasks"),
    (WAIT_MERGE, "merge decisions"),
    (WAIT_PR, "other PRs"),
)

# Touch types. A touch that did several things counts once, under the first
# type in this order.
TOUCH_CREATE = "create"
TOUCH_APPROVE = "approve"
TOUCH_RETRY = "retry"
TOUCH_RESUME = "resume"
TOUCH_CANCEL = "cancel"
TOUCH_MERGE = "merge"
TOUCH_NUDGE = "nudge"
TOUCH_TYPES = (
    TOUCH_CREATE,
    TOUCH_APPROVE,
    TOUCH_RETRY,
    TOUCH_RESUME,
    TOUCH_CANCEL,
    TOUCH_MERGE,
    TOUCH_NUDGE,
)

# Pauses only the human can end; the board lists them as needing the human.
HUMAN_PAUSE_TRIGGERS = frozenset({DEPENDENCY_PAUSE_TRIGGER, RECOVERY_HOLD_TRIGGER})
RETRY_TRIGGER = "/task retry"
# Created by approving work Enoch proposed: an evolve candidate or a backlog item.
APPROVAL_TRIGGER_PREFIXES = ("/evolve", "/backlog")
# Task events that do not change whether a task is open.
_NON_LIFECYCLE_EVENTS = frozenset({"regressed", "reverted", "forward-fixed"})
_CLOSED_EVENTS = frozenset({"completed", "failed", "cancelled"})
# Clock slack when matching an action to the chat message that caused it.
MESSAGE_SLACK = timedelta(seconds=2)

_LOCK = threading.RLock()
_PRUNED_DAYS: dict[str, str] = {}
_PR_REFERENCE = re.compile(r"^(?:(?P<repository>[\w.-]+/[\w.-]+))?#?(?P<number>\d+)$")


@dataclass(frozen=True)
class Landing:
    """One record that a review landed, from the system log."""

    review: str
    at: datetime
    task_ids: tuple[int, ...] = ()
    # False for an auto-merge "land" request: it records the attempt, not the result.
    confirmed: bool = True


@dataclass(frozen=True)
class AttentionReport:
    start: datetime
    end: datetime
    landed_prs: int = 0
    touches: int = 0
    touch_types: dict[str, int] = field(default_factory=dict)
    # Seconds waiting on the human by WAIT_* kind; overlaps counted once.
    waiting: dict[str, float] = field(default_factory=dict)
    idle_gaps: int = 0
    idle_seconds: float = 0.0

    @property
    def waiting_seconds(self) -> float:
        return sum(self.waiting.values())

    @property
    def touches_per_pr(self) -> float | None:
        return self.touches / self.landed_prs if self.landed_prs else None


def attention_directory(root: Path | None = None) -> Path:
    return private_state_path(ATTENTION_DIRECTORY, root)


# Recording ------------------------------------------------------------------


def record_human_message(
    root: Path | None,
    *,
    received_at: datetime,
    command: bool,
    now: datetime | None = None,
) -> bool:
    """Record that a human chat message arrived and was handled. Never raises.

    Only the two times and whether it was a slash command are kept.
    """

    try:
        start = _local(received_at)
        end = max(_local(now), start)
        return _append(
            root,
            {
                "ts": _iso(start),
                "end": _iso(end),
                "type": EVENT_MESSAGE,
                "kind": MESSAGE_COMMAND if command else MESSAGE_CHAT,
            },
            start,
        )
    except Exception:
        return False


def record_merge_decision(
    root: Path | None,
    reference: str,
    *,
    cancel: bool = False,
    now: datetime | None = None,
) -> bool:
    """Record a human ``/pr merge`` (or ``/pr cancel``) for one PR. Never raises."""

    try:
        pr = pr_reference(reference)
        if not pr:
            return False
        moment = _local(now)
        return _append(
            root,
            {
                "ts": _iso(moment),
                "type": EVENT_MERGE_CANCEL if cancel else EVENT_MERGE,
                "pr": pr,
            },
            moment,
        )
    except Exception:
        return False


def pr_reference(value: str) -> str:
    """A PR id as stored: a review URL without query or fragment, or ``[owner/name]#N``."""

    text = str(value or "").strip()
    if "://" in text:
        parts = urlsplit(text)
        if not parts.netloc:
            return ""
        return f"{parts.scheme}://{parts.netloc}{parts.path}".rstrip("/")[:PR_REFERENCE_LIMIT]
    match = _PR_REFERENCE.match(text)
    if match is None:
        return ""
    repository = match.group("repository") or ""
    return f"{repository}#{int(match.group('number'))}"


def review_wait_kind(review: BoardReview) -> str:
    """``merge``, ``pr``, or "" when the board does not list ``review`` as needing the human."""

    if needs_you_reason(review) is None:
        return ""
    if review.status in {BOARD_DRAFT, BOARD_CONFLICTS, BOARD_FAILED, BOARD_BLOCKED}:
        return WAIT_PR
    if review.merge_stopped in {"update-failed", "cannot-update"}:
        return WAIT_PR
    # Ready, out of date (merging updates it first), or a merge that timed out
    # or saw new commits: the board asks the human to say merge.
    return WAIT_MERGE


def observe_review_waits(
    root: Path | None,
    reviews: Iterable[BoardReview],
    *,
    now: datetime | None = None,
) -> bool:
    """Note when a PR joins or leaves the board's ``Needs you`` line. Never raises.

    Called by the pending-merge watcher once per check, from cached state only.
    An ended wait is appended as one ``pr-wait`` record; open waits are kept
    in ``open_waits.json`` until they end.
    """

    try:
        moment = _local(now)
        current: dict[str, str] = {}
        for review in reviews:
            kind = review_wait_kind(review)
            if kind and review.number:
                current[_board_label(review)] = kind
        with _LOCK:
            path = attention_directory(root) / OPEN_WAITS_FILE
            state = load_open_waits(root)
            updated: dict[str, dict[str, str]] = {}
            ended: list[tuple[str, dict[str, str]]] = []
            for label, info in state.items():
                if current.get(label) == info["kind"]:
                    updated[label] = info
                else:
                    ended.append((label, info))
            for label, kind in current.items():
                if label not in updated:
                    updated[label] = {"since": _iso(moment), "kind": kind}
            if updated == state:
                return True
            for label, info in ended:
                _append(
                    root,
                    {
                        "ts": _iso(moment),
                        "type": EVENT_PR_WAIT,
                        "since": info["since"],
                        "kind": info["kind"],
                        "pr": label,
                    },
                    moment,
                )
            path.parent.mkdir(parents=True, exist_ok=True)
            atomic_write(
                path,
                json.dumps(
                    {"schema_version": SCHEMA_VERSION, "waits": updated},
                    indent=2,
                    sort_keys=True,
                )
                + "\n",
            )
        return True
    except Exception:
        return False


# Loading --------------------------------------------------------------------


def load_attention_records(root: Path | None = None) -> tuple[dict[str, Any], ...]:
    """Every retained ledger record, oldest day first. Malformed lines are skipped."""

    directory = attention_directory(root)
    if not directory.is_dir():
        return ()
    paths = sorted(path for path in directory.glob("*.jsonl") if _parse_day(path.stem))
    return tuple(_iter_jsonl(paths))


def load_open_waits(root: Path | None = None) -> dict[str, dict[str, str]]:
    """PR waits still open: label -> ``{"since": iso, "kind": kind}``."""

    try:
        data = json.loads((attention_directory(root) / OPEN_WAITS_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    waits = data.get("waits") if isinstance(data, dict) else None
    result: dict[str, dict[str, str]] = {}
    for label, info in (waits or {}).items() if isinstance(waits, dict) else ():
        if not isinstance(info, dict):
            continue
        since = str(info.get("since") or "")
        kind = str(info.get("kind") or "")
        if _parse_time(since) is not None and kind in {WAIT_MERGE, WAIT_PR}:
            result[str(label)] = {"since": since, "kind": kind}
    return result


def load_landings(
    root: Path | None,
    *,
    since: datetime,
    until: datetime,
) -> tuple[Landing, ...]:
    """Review landings Enoch recorded in its system log around ``since``..``until``.

    Sources, all existing records: ``task_review_outcome_recorded`` (outcome
    landed), ``pending_merge_landed``, ``pending_merge_already_merged``,
    ``ci_watch_stopped`` (reason landed), and an auto-merge request that
    landed directly (``pr_auto_merge_requested`` with action land).
    """

    first = _utc_day(since) - timedelta(days=1)
    last = _utc_day(until) + timedelta(days=1)
    seen: set[Path] = set()
    landings: list[Landing] = []
    for directory in system_log_dirs(root):
        try:
            paths = sorted(directory.glob("*.jsonl"))
        except OSError:
            continue
        for path in paths:
            day = _parse_day(path.stem)
            resolved = path.resolve()
            if day is None or not first <= day <= last or resolved in seen:
                continue
            seen.add(resolved)
            for record in _iter_jsonl((path,)):
                landing = _landing_from_system_event(record)
                if landing is not None:
                    landings.append(landing)
    return tuple(landings)


def load_attention_report(
    root: Path | None,
    *,
    days: int = 1,
    now: datetime | None = None,
    task_status: object | None = None,
) -> AttentionReport:
    """The attention report for the last ``days`` local days, today included.

    ``task_status`` is the workflow's queue snapshot (``TaskQueueStatus``);
    without it, review URLs cannot be linked to tasks through the queue.
    """

    end = _local(now)
    start = period_start(end, days)
    jobs = _queue_jobs(task_status)
    paused_for_human = None
    if task_status is not None:
        paused_for_human = {
            job.id
            for job in getattr(task_status, "paused", ()) or ()
            if getattr(job, "pause_trigger", "") in HUMAN_PAUSE_TRIGGERS
        }
    return compute_attention(
        start=start,
        now=end,
        task_events=load_task_events(root, limit=TASK_EVENT_LIMIT),
        jobs=jobs,
        landings=load_landings(root, since=start, until=end),
        records=load_attention_records(root),
        open_waits=load_open_waits(root),
        paused_for_human=paused_for_human,
    )


def period_start(now: datetime, days: int) -> datetime:
    """Local midnight at the start of the last ``days`` days, today included."""

    first = _local(now).date() - timedelta(days=max(1, int(days)) - 1)
    return datetime.combine(first, clock_time()).astimezone()


# Computation ----------------------------------------------------------------


@dataclass(frozen=True)
class _LandedPr:
    key: str
    url: str
    at: datetime
    tasks: frozenset[int]
    # When its first task was created: chat from here until it landed may nudge it.
    opened: datetime


@dataclass
class _Action:
    at: datetime
    kind: str
    tasks: frozenset[int]
    pr: str
    group: tuple


def compute_attention(
    *,
    start: datetime,
    now: datetime,
    task_events: Iterable[TaskEvent],
    jobs: Iterable[object] = (),
    landings: Iterable[Landing] = (),
    records: Iterable[Mapping[str, Any]] = (),
    open_waits: Mapping[str, Mapping[str, str]] | None = None,
    paused_for_human: set[int] | None = None,
) -> AttentionReport:
    """Compute the report from already loaded data; pure, so tests use synthetic data.

    ``paused_for_human`` holds the tasks the queue shows paused for the human
    right now; a pause with no later event counts until ``now`` only for those
    (None: trust the events).
    """

    start = _local(start)
    now = _local(now)
    jobs = tuple(jobs)
    records = tuple(record for record in records if isinstance(record, Mapping))
    timeline = sorted(
        (
            (moment, index, event)
            for index, event in enumerate(task_events)
            if (moment := _parse_time(event.occurred_at)) is not None
        ),
        key=lambda item: (item[0], item[1]),
    )
    landed = _landed_prs(start, now, timeline, jobs, landings)
    touches = _touches(landed, timeline, jobs, records)
    waiting = _waiting(start, now, timeline, records, open_waits or {}, paused_for_human)
    gaps = _idle_gaps(start, now, timeline, jobs)
    counts: dict[str, int] = {}
    for kinds in touches.values():
        kind = next(name for name in TOUCH_TYPES if name in kinds)
        counts[kind] = counts.get(kind, 0) + 1
    return AttentionReport(
        start=start,
        end=now,
        landed_prs=len(landed),
        touches=len(touches),
        touch_types=counts,
        waiting=waiting,
        idle_gaps=len(gaps),
        idle_seconds=sum((end - begin).total_seconds() for begin, end in gaps),
    )


def _landed_prs(
    start: datetime,
    now: datetime,
    timeline: list[tuple[datetime, int, TaskEvent]],
    jobs: tuple[object, ...],
    landings: Iterable[Landing],
) -> list[_LandedPr]:
    """Task PRs whose first landing record falls in ``start``..``now``."""

    created: dict[int, datetime] = {}
    parents: dict[int, int] = {}
    for moment, _index, event in timeline:
        if event.event == "created":
            created.setdefault(event.task_id, moment)
            if event.trigger == RETRY_TRIGGER and event.parent_task_id:
                parents[event.task_id] = event.parent_task_id
    published: dict[str, set[int]] = {}
    outcomes: dict[str, set[str]] = {}
    for job in jobs:
        task_id = _positive_int(getattr(job, "id", None))
        if task_id is None:
            continue
        moment = _parse_time(str(getattr(job, "created_at", "") or ""))
        if moment is not None:
            created.setdefault(task_id, moment)
        parent = _positive_int(getattr(job, "parent_task_id", None))
        if parent is not None and str(getattr(job, "trigger", "")) == RETRY_TRIGGER:
            parents.setdefault(task_id, parent)
        review_outcomes = dict(getattr(job, "review_outcomes", {}) or {})
        for url in (
            *(getattr(job, "review_urls", ()) or ()),
            str(getattr(job, "review_url", "") or ""),
            *review_outcomes,
        ):
            key = review_key(str(url))
            if key:
                published.setdefault(key, set()).add(task_id)
        for url, outcome in review_outcomes.items():
            if outcome:
                outcomes.setdefault(review_key(str(url)), set()).add(str(outcome))
    first_landing: dict[str, tuple[datetime, str, set[int]]] = {}
    for landing in landings:
        key = review_key(landing.review)
        if not key:
            continue
        if not landing.confirmed and outcomes.get(key, set()) - {REVIEW_LANDED}:
            continue  # the direct land attempt did not land after all
        moment = _local(landing.at)
        ids = set(landing.task_ids)
        previous = first_landing.get(key)
        if previous is None:
            first_landing[key] = (moment, landing.review, ids)
        else:
            first_landing[key] = (min(previous[0], moment), previous[1], previous[2] | ids)
    result = []
    for key, (moment, url, ids) in sorted(first_landing.items()):
        if not start <= moment <= now:
            continue
        tasks = ids | published.get(key, set())
        if not tasks:
            continue  # not an Enoch task's PR
        chain = _with_retry_ancestors(tasks, parents)
        opened = min((created[task] for task in chain if task in created), default=moment)
        result.append(_LandedPr(key, url, moment, frozenset(chain), min(opened, moment)))
    return result


def _touches(
    landed: list[_LandedPr],
    timeline: list[tuple[datetime, int, TaskEvent]],
    jobs: tuple[object, ...],
    records: tuple[Mapping[str, Any], ...],
) -> dict[tuple, set[str]]:
    """Distinct touches attributable to ``landed`` PRs: group -> touch types."""

    if not landed:
        return {}
    messages = sorted(
        (start, max(end, start), str(record.get("kind") or ""))
        for record in records
        if record.get("type") == EVENT_MESSAGE
        and (start := _parse_time(record.get("ts"))) is not None
        and (end := _parse_time(record.get("end")) or start) is not None
    )
    starts = [message[0] for message in messages]
    chat_keys = {
        task_id: key
        for job in jobs
        if (task_id := _positive_int(getattr(job, "id", None))) is not None
        and (key := _chat_event_key(str(getattr(job, "idempotency_key", "") or "")))
    }
    actions: list[_Action] = []
    for moment, _index, event in timeline:
        if event.event_actor != "human":
            continue
        kind = _action_kind(event)
        if not kind:
            continue
        group: tuple = ("at", moment)
        if event.event == "created" and event.task_id in chat_keys:
            group = ("chat", chat_keys[event.task_id])
        actions.append(_Action(moment, kind, frozenset({event.task_id}), "", group))
    for record in records:
        if record.get("type") not in {EVENT_MERGE, EVENT_MERGE_CANCEL}:
            continue
        moment = _parse_time(record.get("ts"))
        pr = str(record.get("pr") or "")
        if moment is not None and pr:
            actions.append(_Action(moment, TOUCH_MERGE, frozenset(), pr, ("at", moment)))
    acted: set[int] = set()
    for action in actions:
        index = _message_index(messages, starts, action.at)
        if index is not None:
            action.group = ("message", index)
            acted.add(index)
    touches: dict[tuple, set[str]] = {}
    for pr in landed:
        for action in actions:
            if action.at > pr.at + MESSAGE_SLACK:
                continue
            if action.tasks & pr.tasks or _same_pr(action.pr, pr.url):
                touches.setdefault(action.group, set()).add(action.kind)
        for index, (start, _end, kind) in enumerate(messages):
            if kind == MESSAGE_CHAT and index not in acted and pr.opened <= start <= pr.at:
                touches.setdefault(("message", index), set()).add(TOUCH_NUDGE)
    return touches


def _action_kind(event: TaskEvent) -> str:
    if event.event == "created":
        if event.trigger == RETRY_TRIGGER:
            return TOUCH_RETRY
        if event.trigger.startswith(APPROVAL_TRIGGER_PREFIXES):
            return TOUCH_APPROVE
        return TOUCH_CREATE
    return {
        "resumed": TOUCH_RESUME,
        "retrying": TOUCH_RETRY,
        "cancelled": TOUCH_CANCEL,
    }.get(event.event, "")


def _message_index(
    messages: list[tuple[datetime, datetime, str]],
    starts: list[datetime],
    moment: datetime,
) -> int | None:
    """The chat message being handled at ``moment``, allowing a little clock slack."""

    index = bisect_right(starts, moment) - 1
    if index >= 0 and moment <= messages[index][1]:
        return index
    candidates = []
    if index >= 0 and moment - messages[index][1] <= MESSAGE_SLACK:
        candidates.append((moment - messages[index][1], index))
    if index + 1 < len(messages) and messages[index + 1][0] - moment <= MESSAGE_SLACK:
        candidates.append((messages[index + 1][0] - moment, index + 1))
    return min(candidates)[1] if candidates else None


def _same_pr(reference: str, url: str) -> bool:
    if not reference:
        return False
    if "://" in reference:
        return review_key(reference) == review_key(url)
    match = _PR_REFERENCE.match(reference)
    if match is None:
        return False
    repository, number = parse_review_url(url)
    if not number or number != int(match.group("number")):
        return False
    wanted = match.group("repository") or ""
    return not wanted or wanted.casefold() == repository.casefold()


def _waiting(
    start: datetime,
    now: datetime,
    timeline: list[tuple[datetime, int, TaskEvent]],
    records: tuple[Mapping[str, Any], ...],
    open_waits: Mapping[str, Mapping[str, str]],
    paused_for_human: set[int] | None,
) -> dict[str, float]:
    intervals: dict[str, list[tuple[datetime, datetime]]] = {kind: [] for kind, _ in WAIT_LABELS}
    paused_since: dict[int, datetime] = {}
    for moment, _index, event in timeline:
        if event.event in _NON_LIFECYCLE_EVENTS:
            continue
        if event.event == "paused" and event.trigger in HUMAN_PAUSE_TRIGGERS:
            paused_since.setdefault(event.task_id, moment)
            continue
        since = paused_since.pop(event.task_id, None)
        if since is not None:
            intervals[WAIT_PAUSED].append((since, moment))
    for task_id, since in paused_since.items():
        if paused_for_human is None or task_id in paused_for_human:
            intervals[WAIT_PAUSED].append((since, now))
    for record in records:
        if record.get("type") != EVENT_PR_WAIT:
            continue
        kind = str(record.get("kind") or "")
        begin = _parse_time(record.get("since"))
        end = _parse_time(record.get("ts"))
        if kind in intervals and begin is not None and end is not None:
            intervals[kind].append((begin, end))
    for info in open_waits.values():
        kind = str(info.get("kind") or "")
        begin = _parse_time(info.get("since"))
        if kind in intervals and begin is not None:
            intervals[kind].append((begin, now))
    counted: list[tuple[datetime, datetime]] = []
    result: dict[str, float] = {}
    for kind, _label in WAIT_LABELS:
        own = _subtract(_union(_clip(intervals[kind], start, now)), counted)
        seconds = _length(own)
        if seconds > 0:
            result[kind] = seconds
        counted = _union([*counted, *own])
    return result


def _idle_gaps(
    start: datetime,
    now: datetime,
    timeline: list[tuple[datetime, int, TaskEvent]],
    jobs: tuple[object, ...],
) -> list[tuple[datetime, datetime]]:
    """Stretches with no open task that ended when the human created a task."""

    lifecycle = [
        (moment, event.task_id, event.event, event.event_actor)
        for moment, _index, event in timeline
        if event.event not in _NON_LIFECYCLE_EVENTS
    ]
    closed = {task for _moment, task, name, _actor in lifecycle if name in _CLOSED_EVENTS}
    for job in jobs:
        # A finished task whose terminal event is missing must not stay open forever.
        task_id = _positive_int(getattr(job, "id", None))
        status = str(getattr(job, "status", "") or "")
        moment = _parse_time(str(getattr(job, "completed_at", "") or ""))
        if task_id is not None and status in _CLOSED_EVENTS and task_id not in closed and moment:
            lifecycle.append((moment, task_id, status, "system"))
    lifecycle.sort(key=lambda item: item[0])
    open_tasks: set[int] = set()
    idle_since: datetime | None = None
    gaps: list[tuple[datetime, datetime]] = []
    for moment, task_id, name, actor in lifecycle:
        if name == "created" and not open_tasks and idle_since is not None and actor == "human":
            if start <= moment <= now:
                gaps.append((max(idle_since, start), moment))
        was_open = bool(open_tasks)
        if name in _CLOSED_EVENTS:
            open_tasks.discard(task_id)
        else:
            open_tasks.add(task_id)
        if open_tasks:
            idle_since = None
        elif was_open:
            idle_since = moment
    return gaps


# Formatting -----------------------------------------------------------------


def format_duration(seconds: float) -> str:
    """Compact duration: 0m, <1m, 45m, 3h20m, 2h, 1d4h."""

    seconds = max(0.0, float(seconds))
    if seconds == 0:
        return "0m"
    minutes = int(seconds // 60)
    if minutes == 0:
        return "<1m"
    days, rest = divmod(minutes, 24 * 60)
    hours, minutes = divmod(rest, 60)
    if days:
        return f"{days}d{hours}h" if hours else f"{days}d"
    if hours:
        return f"{hours}h{minutes}m" if minutes else f"{hours}h"
    return f"{minutes}m"


def format_attention_report(report: AttentionReport, *, label: str) -> str:
    """The short ``/usage`` section, a few lines that fit a Telegram message."""

    lines = [f"Human attention, {label}:"]
    if report.landed_prs:
        plural = "" if report.landed_prs == 1 else "s"
        line = (
            f"- {report.landed_prs} PR{plural} landed · "
            f"{report.touches_per_pr:.1f} touches/PR"
        )
        if report.touches:
            parts = ", ".join(
                f"{report.touch_types[kind]} {kind}"
                for kind in TOUCH_TYPES
                if report.touch_types.get(kind)
            )
            line += f" ({report.touches} touch{'es' if report.touches != 1 else ''}: {parts})"
        lines.append(line)
    else:
        lines.append("- No task PRs landed")
    if report.waiting_seconds > 0:
        parts = ", ".join(
            f"{name} {format_duration(report.waiting[kind])}"
            for kind, name in WAIT_LABELS
            if report.waiting.get(kind)
        )
        lines.append(f"- Waiting on you: {format_duration(report.waiting_seconds)} ({parts})")
    else:
        lines.append("- Waiting on you: none")
    if report.idle_gaps:
        plural = "" if report.idle_gaps == 1 else "s"
        lines.append(
            f"- Idle before your next task: {format_duration(report.idle_seconds)} "
            f"({report.idle_gaps} gap{plural})"
        )
    else:
        lines.append("- Idle before your next task: none")
    return "\n".join(lines)


def attention_usage_section(
    root: Path | None,
    *,
    days: int,
    label: str,
    task_status: object | None = None,
    now: datetime | None = None,
) -> str:
    """The ``/usage`` section for the period. Never raises."""

    try:
        report = load_attention_report(root, days=days, now=now, task_status=task_status)
        return format_attention_report(report, label=label)
    except Exception as error:  # noqa: BLE001 - a report must never break the turn
        return f"Human attention, {label}: unavailable ({type(error).__name__})."


# Internals ------------------------------------------------------------------


def _append(root: Path | None, record: dict[str, Any], moment: datetime) -> bool:
    line = json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n"
    path = attention_directory(root) / f"{moment.date().isoformat()}.jsonl"
    with _LOCK:
        path.parent.mkdir(parents=True, exist_ok=True)
        first_of_day = not path.exists()
        if not first_of_day and path.stat().st_size >= MAX_DAY_FILE_BYTES:
            return False
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.write(descriptor, line.encode("utf-8"))
        finally:
            os.close(descriptor)
        if first_of_day:
            _prune(path.parent, moment.date())
    return True


def _prune(directory: Path, today: date) -> None:
    """Delete day files past the retention window, at most once a day per ledger."""

    key = str(directory)
    if _PRUNED_DAYS.get(key) == today.isoformat():
        return
    cutoff = today - timedelta(days=RAW_RETENTION_DAYS - 1)
    for path in directory.glob("*.jsonl"):
        day = _parse_day(path.stem)
        if day is not None and day < cutoff:
            path.unlink(missing_ok=True)
    _PRUNED_DAYS[key] = today.isoformat()


def _landing_from_system_event(record: Mapping[str, Any]) -> Landing | None:
    event = str(record.get("event") or "")
    details = record.get("details")
    if not isinstance(details, Mapping) or record.get("status", "ok") != "ok":
        return None
    moment = _parse_time(record.get("time"))
    if moment is None:
        return None
    if event == "task_review_outcome_recorded" and details.get("outcome") == REVIEW_LANDED:
        return Landing(str(details.get("review") or ""), moment, _ids(details.get("task_ids")))
    if event in {"pending_merge_landed", "pending_merge_already_merged"}:
        return Landing(str(details.get("url") or ""), moment, _ids(details.get("task_id")))
    if event == "ci_watch_stopped" and details.get("reason") == REVIEW_LANDED:
        return Landing(str(details.get("url") or ""), moment, _ids(details.get("task_id")))
    if event == "pr_auto_merge_requested" and details.get("action") == "land":
        return Landing(
            str(details.get("review") or ""),
            moment,
            _ids(details.get("task_id")),
            confirmed=False,
        )
    return None


def _queue_jobs(status: object | None) -> tuple[object, ...]:
    if status is None:
        return ()
    jobs: list[object] = []
    running = getattr(status, "running", None)
    if running is not None:
        jobs.append(running)
    for section in ("pending", "paused", "awaiting", "history"):
        jobs.extend(job for job in getattr(status, section, ()) or () if job is not None)
    return tuple(jobs)


def _with_retry_ancestors(tasks: Iterable[int], parents: Mapping[int, int]) -> set[int]:
    result: set[int] = set()
    for task in tasks:
        while task is not None and task not in result:
            result.add(task)
            task = parents.get(task)
    return result


def _chat_event_key(idempotency_key: str) -> str:
    """The chat event a task was created in (``chat:<event key>:<purpose>``), or ""."""

    prefix, _separator, rest = idempotency_key.partition(":")
    event_key, separator, _purpose = rest.partition(":")
    return event_key if prefix == "chat" and separator and event_key else ""


def _board_label(review: BoardReview) -> str:
    return f"{review.repository}#{review.number}" if review.repository else f"#{review.number}"


def _clip(
    intervals: Iterable[tuple[datetime, datetime]],
    start: datetime,
    end: datetime,
) -> list[tuple[datetime, datetime]]:
    clipped = []
    for begin, finish in intervals:
        begin, finish = max(_local(begin), start), min(_local(finish), end)
        if finish > begin:
            clipped.append((begin, finish))
    return clipped


def _union(intervals: Iterable[tuple[datetime, datetime]]) -> list[tuple[datetime, datetime]]:
    merged: list[tuple[datetime, datetime]] = []
    for begin, end in sorted(intervals):
        if merged and begin <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((begin, end))
    return merged


def _subtract(
    intervals: list[tuple[datetime, datetime]],
    taken: list[tuple[datetime, datetime]],
) -> list[tuple[datetime, datetime]]:
    """``intervals`` minus ``taken``; both sorted and disjoint."""

    result = []
    for begin, end in intervals:
        cursor = begin
        for taken_begin, taken_end in taken:
            if taken_end <= cursor or taken_begin >= end:
                continue
            if taken_begin > cursor:
                result.append((cursor, taken_begin))
            cursor = max(cursor, taken_end)
            if cursor >= end:
                break
        if cursor < end:
            result.append((cursor, end))
    return result


def _length(intervals: Iterable[tuple[datetime, datetime]]) -> float:
    return sum((end - begin).total_seconds() for begin, end in intervals)


def _local(value: datetime | None) -> datetime:
    # Naive datetimes are taken as local time.
    return (value or datetime.now()).astimezone()


def _iso(moment: datetime) -> str:
    return _local(moment).isoformat(timespec="seconds")


def _parse_time(value: object) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return _local(datetime.fromisoformat(text.replace("Z", "+00:00")))
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _parse_day(value: str) -> date | None:
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError):
        return None


def _utc_day(moment: datetime) -> date:
    return _local(moment).astimezone(timezone.utc).date()


def _positive_int(value: object) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        parsed = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return None
    return parsed if parsed > 0 else None


def _ids(value: object) -> tuple[int, ...]:
    values = value if isinstance(value, (list, tuple)) else (value,)
    return tuple(parsed for item in values if (parsed := _positive_int(item)) is not None)


def _iter_jsonl(paths: Iterable[Path]) -> Iterable[dict[str, Any]]:
    for path in paths:
        try:
            with path.open("r", encoding="utf-8", errors="replace") as handle:
                for line in handle:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        record = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(record, dict):
                        yield record
        except OSError:
            continue
