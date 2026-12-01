"""Human attention cost in ``/usage``: touches per landed PR and time waiting on the human.

Every scenario is synthetic. The computation is pure (``compute_attention``),
so most tests feed it task events, queue jobs, landing records and attention
ledger records built here; the rest check what the daemon records (never
message text), the board observer, the system-log landings, and ``/usage``.
"""

from __future__ import annotations

from datetime import datetime, timedelta
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import MagicMock, patch

from enoch import attention
from enoch.app.core import EnochApplication
from enoch.app.pending_merges import (
    BOARD_CI,
    BOARD_CONFLICTS,
    BOARD_READY,
    BoardReview,
    PendingMergeController,
    WatchedReview,
    save_ci_watches,
)
from enoch.attention import (
    EVENT_MESSAGE,
    EVENT_PR_WAIT,
    AttentionReport,
    Landing,
    attention_directory,
    compute_attention,
    format_attention_report,
    format_duration,
    load_attention_records,
    load_attention_report,
    load_landings,
    load_open_waits,
    observe_review_waits,
    period_start,
    pr_reference,
    record_human_message,
    record_merge_decision,
)
from enoch.commands import help_message
from enoch.identity import load_identity
from enoch.logs import log_system_event
from enoch.paths import private_state_path
from enoch.providers.contracts import ChatEvent, ForgeProviderError
from enoch.providers.forge import FunctionForgeProvider
from enoch.tasks.dependencies import DEPENDENCY_PAUSE_TRIGGER
from enoch.tasks.events import TaskEvent
from enoch.tasks.queue import TaskJob, begin_next_task, complete_task, enqueue_task
from enoch.tasks.recovery import RECOVERY_HOLD_TRIGGER
from tests.test_enoch_application import _Chat, _Runtime


URL = "https://github.com/our-ark/enoch/pull/91"
URL_2 = "https://github.com/our-ark/enoch/pull/92"
URL_3 = "https://github.com/our-ark/enoch/pull/93"
SECRET = "PRIVATE-CHAT-TEXT-5c1e"


def _at(hour: int, minute: int = 0, *, day: int = 30) -> datetime:
    return datetime(2026, 11, day, hour, minute).astimezone()


NOW = _at(18)
TODAY = period_start(NOW, 1)
WEEK = period_start(NOW, 7)


def _event(
    task_id: int,
    event: str,
    at: datetime,
    *,
    actor: str = "system",
    trigger: str = "",
    parent: int | None = None,
) -> TaskEvent:
    return TaskEvent(
        id=f"event-{task_id}-{event}-{at.isoformat()}",
        task_id=task_id,
        occurred_at=at.isoformat(),
        event=event,
        source="task",
        initiated_by="human",
        event_actor=actor,
        trigger=trigger,
        request="synthetic request",
        parent_task_id=parent,
    )


def _created(task_id: int, at: datetime, *, trigger: str = "/task", actor: str = "human", parent=None):
    return _event(task_id, "created", at, actor=actor, trigger=trigger, parent=parent)


def _message(start: datetime, end: datetime | None = None, *, kind: str = "chat") -> dict:
    return {
        "type": EVENT_MESSAGE,
        "ts": start.isoformat(),
        "end": (end or start + timedelta(minutes=1)).isoformat(),
        "kind": kind,
    }


def _merge(at: datetime, pr: str = "#91", *, cancel: bool = False) -> dict:
    return {"type": "merge-cancel" if cancel else "merge", "ts": at.isoformat(), "pr": pr}


def _pr_wait(since: datetime, until: datetime, kind: str, pr: str = "#91") -> dict:
    return {"type": EVENT_PR_WAIT, "since": since.isoformat(), "ts": until.isoformat(), "kind": kind, "pr": pr}


def _job(task_id: int, **changes) -> TaskJob:
    values = {
        "id": task_id,
        "chat_id": "room-1",
        "text": "synthetic request",
        "created_at": _at(8).isoformat(),
    }
    values.update(changes)
    return TaskJob(**values)


def _report(*, start: datetime = TODAY, **inputs) -> AttentionReport:
    return compute_attention(start=start, now=NOW, **inputs)


class TouchTests(unittest.TestCase):
    """Each counted touch type, attributed to the PR that landed."""

    def test_create_is_the_message_that_created_the_task(self) -> None:
        report = _report(
            task_events=[_created(1, _at(9, 0) + timedelta(seconds=30))],
            records=[_message(_at(9, 0))],
            landings=[Landing(URL, _at(10), (1,))],
        )

        self.assertEqual((report.landed_prs, report.touches), (1, 1))
        self.assertEqual(report.touch_types, {"create": 1})
        self.assertEqual(report.touches_per_pr, 1.0)

    def test_one_message_that_queues_a_series_is_one_touch(self) -> None:
        events = [
            _created(1, _at(9, 0) + timedelta(seconds=10)),
            _created(2, _at(9, 0) + timedelta(seconds=40), trigger="/task --after"),
            _created(3, _at(9, 1) + timedelta(seconds=20), trigger="/task --after"),
        ]
        report = _report(
            task_events=events,
            records=[_message(_at(9, 0), _at(9, 2))],
            landings=[Landing(URL, _at(10), (1,)), Landing(URL_2, _at(11), (2,)), Landing(URL_3, _at(12), (3,))],
        )

        self.assertEqual((report.landed_prs, report.touches), (3, 1))
        self.assertAlmostEqual(report.touches_per_pr, 1 / 3)

    def test_creations_without_a_message_record_group_by_chat_event(self) -> None:
        jobs = [
            _job(1, idempotency_key="chat:event-a:task:1"),
            _job(2, idempotency_key="chat:event-a:task:2"),
            _job(3),
        ]
        report = _report(
            task_events=[
                _created(1, _at(9, 0)),
                _created(2, _at(9, 0) + timedelta(seconds=5)),
                _created(3, _at(9, 30)),
            ],
            jobs=jobs,
            landings=[Landing(URL, _at(10), (1,)), Landing(URL_2, _at(11), (2,)), Landing(URL_3, _at(12), (3,))],
        )

        self.assertEqual((report.landed_prs, report.touches), (3, 2))
        self.assertEqual(report.touch_types, {"create": 2})

    def test_approve_counts_evolve_and_backlog_approvals(self) -> None:
        for trigger in ("/evolve approve", "/backlog promote"):
            with self.subTest(trigger=trigger):
                report = _report(
                    task_events=[_created(1, _at(9, 0), trigger=trigger)],
                    landings=[Landing(URL, _at(10), (1,))],
                )
                self.assertEqual(report.touch_types, {"approve": 1})

    def test_retry_counts_and_reaches_back_to_the_retried_task(self) -> None:
        events = [
            _created(1, _at(8, 0)),
            _event(1, "started", _at(8, 1)),
            _event(1, "failed", _at(8, 30), actor="agent"),
            _created(2, _at(9, 0), trigger="/task retry", parent=1),
        ]
        report = _report(
            task_events=events,
            records=[_message(_at(8, 0)), _message(_at(9, 0), kind="command")],
            landings=[Landing(URL, _at(10), (2,))],
        )

        self.assertEqual(report.touches, 2)
        self.assertEqual(report.touch_types, {"create": 1, "retry": 1})

    def test_resume_of_a_dependent_paused_after_a_failed_step(self) -> None:
        events = [
            _created(1, _at(8, 0), actor="system", trigger="backlog-idle"),
            _event(1, "paused", _at(9, 0), trigger=DEPENDENCY_PAUSE_TRIGGER),
            _event(1, "resumed", _at(10, 0), actor="human", trigger="/task resume"),
        ]
        report = _report(
            task_events=events,
            records=[_message(_at(10, 0), kind="command")],
            landings=[Landing(URL, _at(11), (1,))],
        )

        self.assertEqual(report.touch_types, {"resume": 1})
        self.assertEqual(report.waiting, {"paused": 3600.0})

    def test_cancel_of_an_earlier_attempt_counts_for_the_retry_that_landed(self) -> None:
        events = [
            _created(1, _at(8, 0), actor="system", trigger="backlog-idle"),
            _event(1, "cancelled", _at(8, 30), actor="human", trigger="/task cancel"),
            _created(2, _at(9, 0), trigger="/task retry", parent=1),
        ]
        report = _report(task_events=events, landings=[Landing(URL, _at(10), (2,))])

        self.assertEqual(report.touch_types, {"cancel": 1, "retry": 1})

    def test_merge_matches_the_pr_and_only_before_it_landed(self) -> None:
        records = [
            _merge(_at(9, 0), "#91"),
            _merge(_at(9, 30), "#92"),
            _merge(_at(9, 40), URL, cancel=True),
            _merge(_at(11, 0), "our-ark/enoch#91"),
        ]
        report = _report(
            task_events=[_created(1, _at(8, 0), actor="system", trigger="backlog-idle")],
            records=records,
            landings=[Landing(URL, _at(10), (1,))],
        )

        self.assertEqual(report.touch_types, {"merge": 2})

    def test_merge_and_create_in_one_message_is_one_touch(self) -> None:
        report = _report(
            task_events=[_created(1, _at(9, 0) + timedelta(seconds=5))],
            records=[_message(_at(9, 0)), _merge(_at(9, 0) + timedelta(seconds=20))],
            landings=[Landing(URL, _at(10), (1,))],
        )

        self.assertEqual((report.touches, report.touch_types), (1, {"create": 1}))

    def test_nudge_is_chat_while_the_task_was_open(self) -> None:
        records = [
            _message(_at(8, 0)),  # before the task existed
            _message(_at(9, 0)),  # created the task
            _message(_at(10, 0)),  # "still working?" while it ran: a nudge
            _message(_at(10, 30), kind="command"),  # /queue: read-only, not a touch
            _message(_at(13, 0)),  # after it landed
        ]
        report = _report(
            task_events=[_created(1, _at(9, 0) + timedelta(seconds=30))],
            records=records,
            landings=[Landing(URL, _at(12), (1,))],
        )

        self.assertEqual(report.touches, 2)
        self.assertEqual(report.touch_types, {"create": 1, "nudge": 1})

    def test_a_nudge_while_two_tasks_are_open_counts_once(self) -> None:
        report = _report(
            task_events=[_created(1, _at(9, 0) + timedelta(seconds=10)), _created(2, _at(9, 0) + timedelta(seconds=20))],
            records=[_message(_at(9, 0)), _message(_at(10, 0))],
            landings=[Landing(URL, _at(11), (1,)), Landing(URL_2, _at(12), (2,))],
        )

        self.assertEqual((report.landed_prs, report.touches), (2, 2))
        self.assertEqual(report.touch_types, {"create": 1, "nudge": 1})

    def test_a_status_nudge_that_restarts_a_stalled_series(self) -> None:
        """PR0 and PR1 landed; the next step started only when the human asked."""

        events = [
            _created(1, _at(9, 0) + timedelta(seconds=10)),
            _event(1, "completed", _at(9, 30), actor="agent"),
            _created(2, _at(10, 0) + timedelta(seconds=10)),
            _event(2, "completed", _at(10, 30), actor="agent"),
            # "Still working?" at 14:00: the reply queued step three.
            _created(3, _at(14, 0) + timedelta(seconds=10)),
            _event(3, "completed", _at(14, 30), actor="agent"),
        ]
        landings = [Landing(URL, _at(9, 40), (1,)), Landing(URL_2, _at(10, 40), (2,)), Landing(URL_3, _at(14, 40), (3,))]
        report = _report(
            task_events=events,
            records=[_message(_at(9, 0)), _message(_at(10, 0)), _message(_at(14, 0))],
            landings=landings,
        )

        self.assertEqual((report.landed_prs, report.touches), (3, 3))
        self.assertEqual(report.touches_per_pr, 1.0)
        # Idle from step one finishing to "continue", and from step two to the nudge.
        self.assertEqual((report.idle_gaps, report.idle_seconds), (2, (30 + 210) * 60 + 20))

    def test_agent_and_system_work_costs_no_touch(self) -> None:
        events = [
            _created(1, _at(9, 0), actor="system", trigger="backlog-idle"),
            _created(2, _at(9, 30), actor="system", trigger="ci-repair"),
            _event(2, "cancelled", _at(9, 45), actor="system", trigger="task-runner-cancelled"),
        ]
        report = _report(task_events=events, landings=[Landing(URL, _at(10), (1,))])

        self.assertEqual((report.landed_prs, report.touches), (1, 0))
        self.assertEqual(report.touches_per_pr, 0.0)

    def test_no_landed_prs(self) -> None:
        report = _report(
            task_events=[_created(1, _at(9, 0))],
            records=[_message(_at(9, 0)), _message(_at(10, 0))],
        )

        self.assertEqual((report.landed_prs, report.touches), (0, 0))
        self.assertIsNone(report.touches_per_pr)
        self.assertIn("- No task PRs landed", format_attention_report(report, label="today"))

    def test_task_still_open_has_no_landed_pr_yet(self) -> None:
        events = [_created(1, _at(9, 0)), _event(1, "started", _at(9, 1))]
        report = _report(task_events=events, records=[_message(_at(9, 0)), _message(_at(12, 0))])

        self.assertEqual((report.landed_prs, report.touches), (0, 0))
        self.assertEqual((report.idle_gaps, report.waiting), (0, {}))

    def test_landing_period_and_pr_without_a_task(self) -> None:
        landings = [
            Landing(URL, _at(10, day=28), (1,)),
            Landing(URL_2, _at(10), ()),  # not an Enoch task's PR
        ]
        events = [_created(1, _at(9, day=28))]

        self.assertEqual(_report(task_events=events, landings=landings).landed_prs, 0)
        self.assertEqual(_report(start=WEEK, task_events=events, landings=landings).landed_prs, 1)

    def test_queue_links_a_review_to_its_task_and_first_landing_wins(self) -> None:
        jobs = [_job(1, status="completed", review_urls=(URL,))]
        landings = [Landing(URL, _at(11)), Landing(URL + "/", _at(10))]
        report = _report(task_events=[_created(1, _at(9))], jobs=jobs, landings=landings)

        self.assertEqual(report.landed_prs, 1)

    def test_unconfirmed_auto_merge_landing_needs_a_consistent_outcome(self) -> None:
        landing = Landing(URL, _at(10), (1,), confirmed=False)
        closed = [_job(1, status="completed", review_urls=(URL,), review_outcomes={URL: "closed"})]
        unknown = [_job(1, status="completed", review_urls=(URL,))]

        self.assertEqual(_report(task_events=[], jobs=closed, landings=[landing]).landed_prs, 0)
        self.assertEqual(_report(task_events=[], jobs=unknown, landings=[landing]).landed_prs, 1)


class WaitingTests(unittest.TestCase):
    def test_dependency_pause_waits_until_the_next_task_event(self) -> None:
        events = [
            _event(1, "paused", _at(10), trigger=DEPENDENCY_PAUSE_TRIGGER),
            _event(1, "resumed", _at(12), trigger="dependency-cleared"),
        ]

        self.assertEqual(_report(task_events=events).waiting, {"paused": 7200.0})

    def test_recovery_hold_waits_until_cancelled(self) -> None:
        events = [
            _event(1, "paused", _at(10), trigger=RECOVERY_HOLD_TRIGGER),
            _event(1, "regressed", _at(10, 30), actor="agent"),  # not a lifecycle change
            _event(1, "cancelled", _at(11), actor="human", trigger="/task cancel"),
        ]

        self.assertEqual(_report(task_events=events).waiting, {"paused": 3600.0})

    def test_quota_and_restart_pauses_are_not_waiting_on_the_human(self) -> None:
        events = [
            _event(1, "paused", _at(10), trigger="runtime-unavailable"),
            _event(1, "resumed", _at(11), trigger="runtime-access-restored"),
            _event(2, "paused", _at(12), trigger="daemon-restart"),
        ]

        self.assertEqual(_report(task_events=events).waiting, {})

    def test_a_pause_that_is_still_open_counts_until_now_only_while_the_queue_shows_it(self) -> None:
        events = [_event(1, "paused", _at(16), trigger=DEPENDENCY_PAUSE_TRIGGER)]

        self.assertEqual(_report(task_events=events, paused_for_human={1}).waiting, {"paused": 7200.0})
        self.assertEqual(_report(task_events=events, paused_for_human=None).waiting, {"paused": 7200.0})
        self.assertEqual(_report(task_events=events, paused_for_human=set()).waiting, {})

    def test_pr_waits_from_the_ledger_and_open_waits(self) -> None:
        report = _report(
            task_events=[],
            records=[_pr_wait(_at(10), _at(11), "merge"), _pr_wait(_at(12), _at(12, 30), "pr", "#92")],
            open_waits={"#93": {"since": _at(17).isoformat(), "kind": "merge"}},
        )

        self.assertEqual(report.waiting, {"merge": 7200.0, "pr": 1800.0})

    def test_overlapping_waits_count_once(self) -> None:
        events = [
            _event(1, "paused", _at(10), trigger=DEPENDENCY_PAUSE_TRIGGER),
            _event(1, "resumed", _at(12), actor="human"),
            _event(2, "paused", _at(11), trigger=DEPENDENCY_PAUSE_TRIGGER),
            _event(2, "cancelled", _at(13), actor="human"),
        ]
        records = [
            _pr_wait(_at(12, 30), _at(14), "merge"),
            _pr_wait(_at(13, 30), _at(15), "merge", "#92"),
            _pr_wait(_at(9), _at(9, 30), "pr"),
            _pr_wait(_at(14, 30), _at(15, 30), "pr", "#93"),
        ]
        report = _report(task_events=events, records=records)

        # Paused 10:00-13:00; merge 13:00-15:00 beyond that; other PRs 9:00-9:30 and 15:00-15:30.
        self.assertEqual(report.waiting, {"paused": 3 * 3600.0, "merge": 2 * 3600.0, "pr": 3600.0})
        self.assertEqual(report.waiting_seconds, 6 * 3600.0)
        self.assertEqual(
            format_attention_report(report, label="today").splitlines()[2],
            "- Waiting on you: 6h (paused tasks 3h, merge decisions 2h, other PRs 1h)",
        )

    def test_waits_are_clipped_to_the_period(self) -> None:
        events = [
            _event(1, "paused", _at(20, day=29), trigger=DEPENDENCY_PAUSE_TRIGGER),
            _event(1, "resumed", _at(2), actor="human"),
        ]

        self.assertEqual(_report(task_events=events).waiting_seconds, 2 * 3600.0)
        self.assertEqual(_report(start=WEEK, task_events=events).waiting_seconds, 6 * 3600.0)


class IdleGapTests(unittest.TestCase):
    def test_gap_from_the_last_task_finishing_to_the_next_human_task(self) -> None:
        events = [
            _created(1, _at(9)),
            _event(1, "completed", _at(10), actor="agent"),
            _created(2, _at(12)),
        ]
        report = _report(task_events=events)

        self.assertEqual((report.idle_gaps, report.idle_seconds), (1, 7200.0))
        self.assertEqual(report.waiting, {})

    def test_work_enoch_starts_itself_ends_the_idle_stretch_without_a_gap(self) -> None:
        events = [
            _created(1, _at(9)),
            _event(1, "completed", _at(10), actor="agent"),
            _created(2, _at(11), actor="system", trigger="backlog-idle"),
            _event(2, "completed", _at(11, 30), actor="agent"),
            _created(3, _at(12)),
        ]

        self.assertEqual(_report(task_events=events).idle_seconds, 1800.0)

    def test_no_gap_while_another_task_is_open(self) -> None:
        events = [
            _created(1, _at(9)),
            _created(2, _at(9, 5)),
            _event(1, "completed", _at(10), actor="agent"),
            _created(3, _at(11)),
        ]

        self.assertEqual(_report(task_events=events).idle_gaps, 0)

    def test_a_finished_task_without_its_terminal_event_uses_the_queue(self) -> None:
        jobs = [_job(1, status="completed", completed_at=_at(10).isoformat())]
        events = [_created(1, _at(9)), _created(2, _at(12))]

        self.assertEqual(_report(task_events=events, jobs=jobs).idle_seconds, 7200.0)

    def test_gap_is_clipped_to_the_period(self) -> None:
        events = [
            _created(1, _at(9, day=29)),
            _event(1, "completed", _at(22, day=29), actor="agent"),
            _created(2, _at(3)),
        ]

        self.assertEqual(_report(task_events=events).idle_seconds, 3 * 3600.0)
        self.assertEqual(_report(start=WEEK, task_events=events).idle_seconds, 5 * 3600.0)


class FormattingTests(unittest.TestCase):
    def test_durations(self) -> None:
        cases = {0: "0m", 30: "<1m", 45 * 60: "45m", 2 * 3600: "2h", 200 * 60: "3h20m", 28 * 3600: "1d4h"}
        for seconds, text in cases.items():
            with self.subTest(seconds=seconds):
                self.assertEqual(format_duration(seconds), text)

    def test_section_text(self) -> None:
        report = AttentionReport(
            start=WEEK,
            end=NOW,
            landed_prs=7,
            touches=10,
            touch_types={"create": 5, "merge": 3, "nudge": 2},
            waiting={"paused": 7200.0, "merge": 80 * 60.0},
            idle_gaps=2,
            idle_seconds=310 * 60.0,
        )

        self.assertEqual(
            format_attention_report(report, label="last 7 days"),
            "\n".join([
                "Human attention, last 7 days:",
                "- 7 PRs landed · 1.4 touches/PR (10 touches: 5 create, 3 merge, 2 nudge)",
                "- Waiting on you: 3h20m (paused tasks 2h, merge decisions 1h20m)",
                "- Idle before your next task: 5h10m (2 gaps)",
            ]),
        )

    def test_empty_section(self) -> None:
        self.assertEqual(
            format_attention_report(AttentionReport(start=TODAY, end=NOW), label="today"),
            "\n".join([
                "Human attention, today:",
                "- No task PRs landed",
                "- Waiting on you: none",
                "- Idle before your next task: none",
            ]),
        )

    def test_one_pr_without_touches(self) -> None:
        report = AttentionReport(start=TODAY, end=NOW, landed_prs=1)

        self.assertIn("- 1 PR landed · 0.0 touches/PR", format_attention_report(report, label="today"))


class LedgerTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def _lines(self) -> list[dict]:
        return list(load_attention_records(self.root))

    def test_message_record_holds_times_and_kind_only(self) -> None:
        self.assertTrue(record_human_message(self.root, received_at=_at(9), command=False, now=_at(9, 1)))
        self.assertTrue(record_human_message(self.root, received_at=_at(9, 2), command=True, now=_at(9, 2)))

        self.assertEqual(
            self._lines(),
            [
                {"type": "message", "ts": _at(9).isoformat(), "end": _at(9, 1).isoformat(), "kind": "chat"},
                {"type": "message", "ts": _at(9, 2).isoformat(), "end": _at(9, 2).isoformat(), "kind": "command"},
            ],
        )
        self.assertEqual(attention_directory(self.root), private_state_path("attention", self.root))

    def test_merge_decision_records_the_pr_id(self) -> None:
        record_merge_decision(self.root, "91", now=_at(9))
        record_merge_decision(self.root, URL + "?tab=checks", cancel=True, now=_at(9, 5))

        self.assertFalse(record_merge_decision(self.root, "the last one", now=_at(9, 6)))
        self.assertEqual(
            self._lines(),
            [
                {"type": "merge", "ts": _at(9).isoformat(), "pr": "#91"},
                {"type": "merge-cancel", "ts": _at(9, 5).isoformat(), "pr": URL},
            ],
        )

    def test_pr_references(self) -> None:
        self.assertEqual(pr_reference("#91"), "#91")
        self.assertEqual(pr_reference("our-ark/enoch#91"), "our-ark/enoch#91")
        self.assertEqual(pr_reference(URL + "#discussion"), URL)
        self.assertEqual(pr_reference("merge it"), "")

    def test_failures_never_raise(self) -> None:
        blocked = self.root / "file"
        blocked.write_text("not a directory", encoding="utf-8")
        with patch.object(attention, "attention_directory", return_value=blocked / "attention"):
            self.assertFalse(record_human_message(self.root, received_at=_at(9), command=False))
            self.assertFalse(record_merge_decision(self.root, "91"))
            self.assertFalse(observe_review_waits(self.root, [BoardReview(91, BOARD_READY)]))

    def test_old_days_are_pruned_and_malformed_lines_skipped(self) -> None:
        directory = attention_directory(self.root)
        directory.mkdir(parents=True)
        old = directory / f"{(_at(9) - timedelta(days=40)).date().isoformat()}.jsonl"
        old.write_text(json.dumps(_message(_at(9))) + "\n", encoding="utf-8")
        recent = directory / f"{(_at(9) - timedelta(days=3)).date().isoformat()}.jsonl"
        recent.write_text("not json\n[1]\n" + json.dumps(_message(_at(9, day=27))) + "\n", encoding="utf-8")

        record_human_message(self.root, received_at=_at(9), command=False, now=_at(9))

        self.assertFalse(old.exists())
        self.assertEqual([record["ts"] for record in self._lines()], [_at(9, day=27).isoformat(), _at(9).isoformat()])


class ObserverTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def test_waits_open_change_kind_and_close(self) -> None:
        ready = BoardReview(91, BOARD_READY)
        observe_review_waits(self.root, [ready, BoardReview(92, BOARD_CI, settled=False)], now=_at(10))
        observe_review_waits(self.root, [ready], now=_at(10, 1))

        self.assertEqual(load_open_waits(self.root), {"#91": {"since": _at(10).isoformat(), "kind": "merge"}})
        self.assertEqual(load_attention_records(self.root), ())

        observe_review_waits(self.root, [BoardReview(91, BOARD_CONFLICTS)], now=_at(11))
        observe_review_waits(self.root, [], now=_at(11, 30))

        self.assertEqual(load_open_waits(self.root), {})
        self.assertEqual(
            list(load_attention_records(self.root)),
            [
                {"type": "pr-wait", "since": _at(10).isoformat(), "ts": _at(11).isoformat(), "kind": "merge", "pr": "#91"},
                {"type": "pr-wait", "since": _at(11).isoformat(), "ts": _at(11, 30).isoformat(), "kind": "pr", "pr": "#91"},
            ],
        )
        report = load_attention_report(self.root, now=NOW)
        self.assertEqual(report.waiting, {"merge": 3600.0, "pr": 1800.0})

    def test_kinds_follow_the_board(self) -> None:
        cases = [
            (BoardReview(1, BOARD_READY), "merge"),
            (BoardReview(1, "behind"), "merge"),
            (BoardReview(1, BOARD_READY, repository="our-ark/genesis"), "merge"),
            (BoardReview(1, BOARD_CI, merge_stopped="timeout"), "merge"),
            (BoardReview(1, BOARD_CI, merge_stopped="update-failed"), "pr"),
            (BoardReview(1, "failed"), "pr"),
            (BoardReview(1, "draft", settled=False), "pr"),
            (BoardReview(1, BOARD_CI, settled=False), ""),
            (BoardReview(1, "failed", settled=False), ""),
        ]
        for review, kind in cases:
            with self.subTest(review=review):
                self.assertEqual(attention.review_wait_kind(review), kind)

    def test_reviews_on_other_repositories_keep_their_name(self) -> None:
        observe_review_waits(self.root, [BoardReview(5, BOARD_READY, repository="our-ark/genesis")], now=_at(10))

        self.assertEqual(list(load_open_waits(self.root)), ["our-ark/genesis#5"])

    def test_pending_merge_watcher_observes_each_check(self) -> None:
        save_ci_watches(
            (
                WatchedReview(
                    number=91,
                    url=URL,
                    repository="our-ark/enoch",
                    review_id=URL,
                    chat_id="room-1",
                    task_id=1,
                    started_at="2026-11-30T09:00:00Z",
                    settled=True,
                    board_status=BOARD_READY,
                    authoritative=True,
                ),
            ),
            self.root,
        )
        controller = PendingMergeController(
            self.root,
            review=lambda: None,
            authorize=lambda action, requirements: None,
            run_authorized=MagicMock(),
            notify=MagicMock(),
            record_event=MagicMock(),
            now=lambda: _at(10),
        )
        with patch.object(controller, "_classify_watches"), patch.object(controller, "_process_watch_safely"):
            controller.tick()

        self.assertEqual(load_open_waits(self.root), {"#91": {"since": _at(10).isoformat(), "kind": "merge"}})


class LandingSourceTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def _log(self, event: str, *, status: str = "ok", **details) -> None:
        log_system_event(event, root=self.root, status=status, details=details)

    def test_landing_records_from_the_system_log(self) -> None:
        self._log("task_review_outcome_recorded", review=URL, outcome="landed", task_ids=[1])
        self._log("task_review_outcome_recorded", review=URL_2, outcome="closed", task_ids=[2])
        self._log("pending_merge_landed", url=URL_2, number=92)
        self._log("pending_merge_already_merged", url=URL_3, number=93)
        self._log("ci_watch_stopped", url=URL, reason="landed", task_id=1)
        self._log("ci_watch_stopped", url=URL_3, reason="green", task_id=3)
        self._log("pr_auto_merge_requested", review=URL_3, action="land", task_id=3)
        self._log("pr_auto_merge_requested", review=URL_3, action="reply", task_id=3)
        self._log("pending_merge_check_failed", status="failed", url=URL)
        now = datetime.now().astimezone()

        landings = load_landings(self.root, since=now - timedelta(hours=1), until=now)

        self.assertEqual(
            sorted((landing.review, landing.task_ids, landing.confirmed) for landing in landings),
            [
                (URL, (1,), True),
                (URL, (1,), True),
                (URL_2, (), True),
                (URL_3, (), True),
                (URL_3, (3,), False),
            ],
        )


def _review_provider(inspect_error: Exception | None = None):
    from our_ark_provider_kit import as_review_provider

    return as_review_provider(
        FunctionForgeProvider(
            close_fn=MagicMock(),
            create_fn=MagicMock(),
            inspect_fn=MagicMock(),
            inspect_merge_fn=MagicMock(side_effect=inspect_error or ForgeProviderError("offline")),
            list_fn=MagicMock(return_value=()),
            merge_fn=MagicMock(),
        )
    )


class ApplicationTests(unittest.TestCase):
    def setUp(self) -> None:
        for target in (
            "enoch.app.core._sync_session_activity",
            "enoch.app.core.log_conversation_turn",
            "enoch.app.core.ensure_long_term_memory",
        ):
            patcher = patch(target)
            patcher.start()
            self.addCleanup(patcher.stop)
        worker = patch.object(EnochApplication, "_maybe_start_task_worker")
        worker.start()
        self.addCleanup(worker.stop)
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.chat = _Chat()
        self.app = EnochApplication(
            load_identity(), self.root, self.chat, runtime=_Runtime(), review=_review_provider()
        )
        self._update = 0

    def send(self, text: str) -> str:
        self._update += 1
        self.app.handle_event(
            ChatEvent(cursor=self._update, conversation_id="room-1", message_id=100 + self._update, text=text)
        )
        return self.chat.sent[-1][1]

    def _day_files_text(self) -> str:
        return "".join(path.read_text(encoding="utf-8") for path in attention_directory(self.root).glob("*.jsonl"))

    def test_each_human_message_is_recorded_without_its_text(self) -> None:
        self.send(f"Are you still working on {SECRET}?")
        self.send(f"/queue {SECRET}")

        records = load_attention_records(self.root)
        self.assertEqual([(record["type"], record["kind"]) for record in records], [("message", "chat"), ("message", "command")])
        self.assertEqual(set(records[0]), {"type", "ts", "end", "kind"})
        self.assertNotIn(SECRET, self._day_files_text())

    def test_pr_merge_and_cancel_record_a_merge_decision(self) -> None:
        self.app._pr("room-1", "merge 91")
        self.app._pr("room-1", "cancel #91")
        self.app._pr("other-room", "merge 92")
        self.app._pr("room-1", "list")

        self.assertEqual(
            [(record["type"], record["pr"]) for record in load_attention_records(self.root)],
            [("merge", "#91"), ("merge-cancel", "#91")],
        )

    def test_usage_shows_the_human_attention_section(self) -> None:
        job = enqueue_task(
            "room-1", "Make attention visible", self.root, event_actor="system", trigger="backlog-idle"
        )
        begin_next_task(self.root)
        complete_task(job.id, self.root, "done", review_urls=(URL,))
        self.app._pr("room-1", "merge 91")
        log_system_event("pending_merge_landed", root=self.root, details={"url": URL, "number": 91})

        today = self.send("/usage")
        week = self.send("/usage 7d")

        self.assertIn("\n\nHuman attention, today:\n- 1 PR landed · 1.0 touches/PR (1 touch: 1 merge)", today)
        self.assertIn("Human attention, last 7 days:", week)
        self.assertIn("- Waiting on you: none", week)

    def test_usage_section_survives_a_broken_queue(self) -> None:
        with patch.object(self.app.workflow, "inspect", side_effect=RuntimeError("queue gone")):
            reply = self.send("/usage")

        self.assertIn("Human attention, today:", reply)

    def test_usage_help_mentions_the_section(self) -> None:
        self.assertIn("Human attention", help_message("usage"))


if __name__ == "__main__":
    unittest.main()
