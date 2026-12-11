"""Back-off for threshold evidence scans that keep failing.

A failed threshold scan used to be retried on every daemon loop. Now each
source waits 5 min, 30 min, 2 h, then 6 h after its last failure, a completed
scan resets that, forced scans ignore it, no threshold scan runs while runtime
access is known to be unavailable, and the third failure in a row sends one
notice.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from enoch.app.core import EnochApplication
from enoch.evolution.evidence import (
    evidence_scan_failures,
    load_evidence_scans,
    save_evidence_batch_size,
    threshold_scan_backoff,
)
from enoch.identity import load_identity
from enoch.logs import log_conversation_turn
from tests.test_enoch_application import _Chat, _Runtime


MALFORMED = "not json"
MALFORMED_ERROR = "evidence scanner returned malformed JSON"


class ThresholdScanBackoffTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        save_evidence_batch_size("feedback", 1, self.root)
        self._log_turn("Please make the evolve report shorter.")
        self.responses: list[str] = []
        self.prompts: list[str] = []
        self.now: datetime | None = None
        clock = patch("enoch.app.evolve._utc_now", side_effect=self._now)
        clock.start()
        self.addCleanup(clock.stop)

    def _now(self) -> datetime:
        return self.now or datetime.now(timezone.utc)

    def _log_turn(self, message: str) -> None:
        log_conversation_turn(chat_id="room-1", message=message, reply="Noted.", root=self.root)

    def _app(self, chat: _Chat | None = None) -> EnochApplication:
        app = EnochApplication(load_identity(), self.root, chat or _Chat(), runtime=_Runtime())
        app._respond_isolated_evidence_turn = self._respond
        return app

    def _respond(self, _chat_id, prompt: str, *, phase: str) -> str:
        self.prompts.append(phase)
        return self.responses.pop(0) if self.responses else MALFORMED

    def _last_failure(self) -> datetime:
        return datetime.fromisoformat(evidence_scan_failures(self.root)["feedback"].last_failed_at)

    def _threshold_scan_at(self, app: EnochApplication, moment: datetime) -> tuple[str, ...]:
        self.now = moment
        return tuple(result.status for result in app._run_due_evidence_scans() if result.source == "feedback")

    def test_backoff_steps_are_capped_at_six_hours(self) -> None:
        self.assertEqual(
            [threshold_scan_backoff(count) for count in range(0, 7)],
            [
                timedelta(0),
                timedelta(minutes=5),
                timedelta(minutes=30),
                timedelta(hours=2),
                timedelta(hours=6),
                timedelta(hours=6),
                timedelta(hours=6),
            ],
        )

    def test_failed_threshold_scan_waits_for_each_backoff_step(self) -> None:
        app = self._app()

        self.assertEqual(self._threshold_scan_at(app, datetime.now(timezone.utc)), ("failed",))
        for count, delay in enumerate(
            (timedelta(minutes=5), timedelta(minutes=30), timedelta(hours=2), timedelta(hours=6)),
            start=1,
        ):
            with self.subTest(failures=count):
                failed_at = self._last_failure()
                calls = len(self.prompts)
                # Still backing off: the loop does not call the scanner.
                self.assertEqual(
                    self._threshold_scan_at(app, failed_at + delay - timedelta(seconds=1)),
                    (),
                )
                self.assertEqual(len(self.prompts), calls)
                # Due again: one retry of the same pending batch.
                self.assertEqual(self._threshold_scan_at(app, failed_at + delay), ("failed",))
                self.assertEqual(len(self.prompts), calls + 1)
                self.assertEqual(evidence_scan_failures(self.root)["feedback"].count, count + 1)
        # Capped: a sixth failure still waits 6 hours, not longer.
        failed_at = self._last_failure()
        self.assertEqual(self._threshold_scan_at(app, failed_at + timedelta(hours=6)), ("failed",))
        self.assertEqual(
            [scan.status for scan in load_evidence_scans(self.root, source="feedback")],
            ["failed"] * 6,
        )

    def test_completed_scan_resets_the_backoff(self) -> None:
        app = self._app()
        self._threshold_scan_at(app, datetime.now(timezone.utc))
        self._threshold_scan_at(app, self._last_failure() + timedelta(minutes=5))
        self.assertEqual(evidence_scan_failures(self.root)["feedback"].count, 2)

        self.responses.append("[]")
        self.assertEqual(
            self._threshold_scan_at(app, self._last_failure() + timedelta(minutes=30)),
            ("completed",),
        )
        self.assertEqual(evidence_scan_failures(self.root)["feedback"].count, 0)
        self.assertIsNone(evidence_scan_failures(self.root)["feedback"].retry_at)

        # The next failure starts over at the first step.
        self._log_turn("Another request.")
        self.assertEqual(self._threshold_scan_at(app, datetime.now(timezone.utc)), ("failed",))
        streak = evidence_scan_failures(self.root)["feedback"]
        self.assertEqual(streak.count, 1)
        self.assertEqual(streak.retry_at, self._last_failure() + timedelta(minutes=5))

    def test_forced_scan_ignores_the_backoff(self) -> None:
        app = self._app()
        self._threshold_scan_at(app, datetime.now(timezone.utc))
        self.assertEqual(
            self._threshold_scan_at(app, self._last_failure() + timedelta(minutes=1)),
            (),
        )
        calls = len(self.prompts)

        self.responses.append("[]")
        reply = app._evolve("room-1", "scan feedback")

        self.assertEqual(len(self.prompts), calls + 1)
        self.assertEqual(self.prompts[-1], "feedback-scan")
        self.assertEqual(
            load_evidence_scans(self.root, source="feedback")[-1].reason,
            "/evolve scan",
        )
        self.assertEqual(evidence_scan_failures(self.root)["feedback"].count, 0)
        self.assertIn("feedback", reply)

    def test_threshold_scans_wait_while_runtime_access_is_unavailable(self) -> None:
        app = self._app()
        app.runtime_access.record_pause("You've hit your usage limit.")

        self.assertEqual(app._run_due_evidence_scans(), ())
        self.assertEqual(self.prompts, [])
        self.assertEqual(load_evidence_scans(self.root), ())

        # A forced scan still runs.
        self.responses.append("[]")
        app._evolve("room-1", "scan feedback")
        self.assertEqual(self.prompts, ["feedback-scan"])

    def test_third_failure_in_a_row_notifies_once(self) -> None:
        chat = _Chat()
        app = self._app(chat)

        self._threshold_scan_at(app, datetime.now(timezone.utc))
        self._threshold_scan_at(app, self._last_failure() + timedelta(minutes=5))
        self.assertEqual(chat.sent, [])
        self._threshold_scan_at(app, self._last_failure() + timedelta(minutes=30))

        self.assertEqual(len(chat.sent), 1)
        destination, notice = chat.sent[0]
        self.assertEqual(destination, "room-1")
        self.assertIn("feedback evidence scan failed 3 times in a row", notice)
        self.assertIn(f"Last error: {MALFORMED_ERROR}", notice)
        self.assertIn("next try in about 2 h", notice)
        self.assertIn("/evolve scan feedback", notice)

        # Later retries of the same streak stay quiet, also after a restart.
        self._threshold_scan_at(app, self._last_failure() + timedelta(hours=2))
        restarted = self._app(chat)
        self._threshold_scan_at(restarted, self._last_failure() + timedelta(hours=6))
        self.assertEqual(evidence_scan_failures(self.root)["feedback"].count, 5)
        self.assertEqual(len(chat.sent), 1)


if __name__ == "__main__":
    unittest.main()
