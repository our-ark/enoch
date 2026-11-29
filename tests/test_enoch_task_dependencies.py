"""Task dependencies: ``/task --after=<id>`` waits for one earlier task.

A dependent task runs once the earlier task completed and its PR landed, or
completed without a PR. While that PR is still on its way it stays queued.
When the earlier task failed, timed out, was stopped or cancelled, or its PR
was closed, conflicted or had its pending merge cancelled, the dependent
moves to Paused with a short reason, the human hears once, and the board lists
it as needing them; ``/task resume`` runs it anyway and ``/task cancel`` drops
it. Tasks without a dependency behave as before.

How a PR ended comes from the existing review tracking (pending merges, CI
watches and Enoch's own landings); these tests drive those hooks directly and
never poll a forge.
"""

from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import MagicMock, patch

from enoch.app.auto_update import LandedReview
from enoch.app.conversation import (
    ConversationAction,
    ConversationJournal,
    REPLY_AFTER_WORK,
    ActionResult,
    run_conversation,
)
from enoch.app.core import EnochApplication, TaskContextSnapshot
from enoch.app.merge_policy import RequestOptionError, split_request_options
from enoch.app.pending_merges import (
    BOARD_CONFLICTS,
    BOARD_READY,
    LANDED,
    PendingMerge,
    WatchedReview,
    _done,
    _Outcome,
    _stop_watch,
    save_ci_watches,
    save_pending_merges,
)
from enoch.app.presentation import format_task_details
from enoch.app.reporting import _format_tasks_report
from enoch.app.task_board import render_task_board
from enoch.commands import help_message, runtime_command_index
from enoch.identity import load_identity
from enoch.prompt_append import conversation_session_instructions
from enoch.providers.contracts import ChatEvent
from enoch.providers.forge import FunctionForgeProvider
from enoch.tasks.dependencies import (
    BLOCKED,
    READY,
    WAITING,
    DependencyIndex,
    dependency_index,
    dependency_state,
)
from enoch.tasks.queue import (
    TaskDependencyError,
    _job_to_dict,
    _parse_job,
    begin_next_task,
    cancel_running_task,
    cancel_task,
    complete_task,
    enqueue_task,
    enqueue_task_front,
    fail_task,
    record_task_review_outcome,
    resume_paused_tasks,
    retry_failed_task,
    settle_task_dependencies,
    task_queue_path,
    task_queue_status,
)
from tests.test_enoch_application import _Chat, _Runtime


URL = "https://github.com/our-ark/enoch/pull/91"
OTHER_URL = "https://github.com/our-ark/enoch/pull/92"


def _jobs(root: Path):
    status = task_queue_status(root)
    return (status.running, *status.pending, *status.paused, *status.awaiting, *status.history)


def _find(root: Path, task_id: int):
    return next(job for job in _jobs(root) if job is not None and job.id == task_id)


class RequestOptionTests(unittest.TestCase):
    def test_after_is_parsed_and_stripped(self) -> None:
        self.assertEqual(split_request_options("--after=94 step two").after, 94)
        options = split_request_options("--merge=never --after=#94 step two")
        self.assertEqual((options.request, options.merge, options.after), ("step two", "never", 94))
        self.assertIsNone(split_request_options("plain --after=94 text").after)

    def test_bad_after_values_are_rejected(self) -> None:
        for argument in ("--after=x do it", "--after= do it", "--after=0 do it", "--after=1 --after=2 do it"):
            with self.subTest(argument=argument), self.assertRaises(RequestOptionError):
                split_request_options(argument)
        with self.assertRaises(RequestOptionError) as raised:
            split_request_options("--before=3 do it")
        self.assertIn("--after=<task id>", str(raised.exception))


class QueueDependencyTests(unittest.TestCase):
    """The queue rules, without the application."""

    def setUp(self) -> None:
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def _run(self, request: str, *, outcome: str = "completed", published: tuple[str, ...] = (), **options):
        """Queue and run one task to ``outcome`` (completed, failed, timeout or stopped)."""

        job = enqueue_task("room-1", request, self.root, **options)
        started = begin_next_task(self.root)
        self.assertEqual(started.id, job.id)
        if outcome == "completed":
            return complete_task(job.id, self.root, "done", review_urls=published)
        if outcome == "failed":
            return fail_task(job.id, self.root, "broke", failure_code="runtime_error")
        if outcome == "timeout":
            return fail_task(job.id, self.root, "too slow", failure_code="task_timeout")
        if outcome == "stopped":
            return cancel_running_task(self.root, expected_task_id=job.id)
        raise AssertionError(outcome)

    def _assert_paused(self, task_id: int, reason: str) -> None:
        settlement = settle_task_dependencies(self.root)
        self.assertEqual([job.id for job in settlement.paused], [task_id])
        self.assertEqual(settlement.paused[0].dependency_reason, reason)
        status = task_queue_status(self.root)
        (paused,) = status.paused
        self.assertEqual((paused.id, paused.status, paused.dependency_reason), (task_id, "paused", reason))
        self.assertTrue(paused.dependency_blocked)
        # It waits for the human without holding the rest of the queue.
        self.assertEqual(status.paused_count, 0)
        self.assertEqual(status.pending, ())
        self.assertIsNone(begin_next_task(self.root))
        # Settling again changes nothing (the human hears once).
        self.assertEqual(settle_task_dependencies(self.root).paused, ())

    # Persistence ---------------------------------------------------------

    def test_dependency_is_persisted_and_optional(self) -> None:
        first = enqueue_task("room-1", "step one", self.root)
        second = enqueue_task("room-1", "step two", self.root, depends_on=first.id)

        self.assertEqual(second.depends_on, first.id)
        stored = json.loads(task_queue_path(self.root).read_text())
        self.assertEqual([item.get("depends_on") for item in stored["pending"]], [None, first.id])
        self.assertNotIn("depends_on", stored["pending"][0])
        self.assertNotIn("review_outcomes", stored["pending"][0])
        # A job written before the fields existed still loads.
        legacy = _job_to_dict(first)
        self.assertEqual(_parse_job(legacy).depends_on, None)
        self.assertEqual(_parse_job(_job_to_dict(second)).depends_on, first.id)

    def test_missing_later_or_blocked_dependencies_are_refused(self) -> None:
        failed = self._run("step one", outcome="failed")
        for missing in (failed.id + 1, 99):
            with self.subTest(depends_on=missing), self.assertRaises(TaskDependencyError):
                enqueue_task("room-1", "step two", self.root, depends_on=missing)
        with self.assertRaises(TaskDependencyError) as raised:
            enqueue_task("room-1", "step two", self.root, depends_on=failed.id)
        self.assertIn(f"#{failed.id} failed", str(raised.exception))
        self.assertEqual(task_queue_status(self.root).pending, ())

    # Ready ---------------------------------------------------------------

    def test_landed_pr_releases_the_dependent(self) -> None:
        first = self._run("step one", published=(URL,))
        second = enqueue_task("room-1", "step two", self.root, depends_on=first.id)

        self.assertEqual(dependency_state(second, _jobs(self.root)).state, WAITING)
        self.assertIsNone(begin_next_task(self.root))
        self.assertEqual(settle_task_dependencies(self.root).paused, ())

        record_task_review_outcome(URL, LANDED, self.root)

        state = dependency_state(second, _jobs(self.root))
        self.assertEqual((state.state, state.reason), (READY, f"#{first.id} PR landed"))
        self.assertEqual(begin_next_task(self.root).id, second.id)

    def test_completed_without_a_pr_releases_the_dependent(self) -> None:
        first = self._run("answer a question")
        second = enqueue_task("room-1", "step two", self.root, depends_on=first.id)

        self.assertEqual(dependency_state(second, _jobs(self.root)).reason, f"#{first.id} completed without a PR")
        self.assertEqual(settle_task_dependencies(self.root).paused, ())
        self.assertEqual(begin_next_task(self.root).id, second.id)

    def test_a_queued_series_runs_in_order(self) -> None:
        one = enqueue_task("room-1", "step one", self.root)
        two = enqueue_task("room-1", "step two", self.root, depends_on=one.id)
        three = enqueue_task("room-1", "step three", self.root, depends_on=two.id)

        order = []
        for _ in range(3):
            settle_task_dependencies(self.root)
            job = begin_next_task(self.root)
            order.append(job.id)
            complete_task(job.id, self.root, "done")
        self.assertEqual(order, [one.id, two.id, three.id])

    # Waiting -------------------------------------------------------------

    def test_dependent_waits_while_the_pr_is_on_its_way(self) -> None:
        first = self._run("step one", published=(URL,))
        waiting = enqueue_task("room-1", "step two", self.root, depends_on=first.id)
        independent = enqueue_task("room-1", "unrelated", self.root)

        state = dependency_state(waiting, _jobs(self.root))
        self.assertEqual((state.state, state.reason), (WAITING, f"#{first.id} PR #91 not landed yet"))
        self.assertEqual(settle_task_dependencies(self.root).paused, ())
        # A later task without a dependency may start before it.
        self.assertEqual(begin_next_task(self.root).id, independent.id)
        self.assertEqual([job.id for job in task_queue_status(self.root).pending], [waiting.id])

    def test_dependent_waits_while_the_earlier_task_is_queued_or_running(self) -> None:
        first = enqueue_task("room-1", "step one", self.root)
        second = enqueue_task("room-1", "step two", self.root, depends_on=first.id)

        self.assertEqual(dependency_state(second, _jobs(self.root)).reason, f"#{first.id} queued")
        self.assertEqual(begin_next_task(self.root).id, first.id)
        self.assertEqual(dependency_state(second, _jobs(self.root)).reason, f"#{first.id} running")
        self.assertIsNone(begin_next_task(self.root))

    # Blocked -------------------------------------------------------------

    def test_failed_earlier_task_pauses_the_dependent(self) -> None:
        first = enqueue_task("room-1", "step one", self.root)
        second = enqueue_task("room-1", "step two", self.root, depends_on=first.id)
        begin_next_task(self.root)
        fail_task(first.id, self.root, "broke", failure_code="runtime_error")

        self._assert_paused(second.id, f"#{first.id} failed")
        # Not run and not deleted: still there, with its request.
        self.assertEqual(_find(self.root, second.id).text, "step two")

    def test_timed_out_earlier_task_pauses_the_dependent(self) -> None:
        first = enqueue_task("room-1", "step one", self.root)
        second = enqueue_task("room-1", "step two", self.root, depends_on=first.id)
        begin_next_task(self.root)
        fail_task(first.id, self.root, "too slow", failure_code="task_timeout")

        self._assert_paused(second.id, f"#{first.id} timed out")

    def test_stopped_or_cancelled_earlier_task_pauses_the_dependent(self) -> None:
        first = enqueue_task("room-1", "step one", self.root)
        second = enqueue_task("room-1", "step two", self.root, depends_on=first.id)
        begin_next_task(self.root)
        cancel_running_task(self.root, expected_task_id=first.id)
        self._assert_paused(second.id, f"#{first.id} was stopped")

        cancel_task(second.id, self.root)
        third = enqueue_task("room-1", "step three", self.root)
        fourth = enqueue_task("room-1", "step four", self.root, depends_on=third.id)
        cancel_task(third.id, self.root)
        self._assert_paused(fourth.id, f"#{third.id} was cancelled")

    def test_pr_that_did_not_land_pauses_the_dependent(self) -> None:
        for outcome, reason in (
            ("closed", "PR #91 closed without merging"),
            ("conflicts", "PR #91 merge conflict"),
            ("merge-cancelled", "PR #91 merge cancelled"),
            ("timeout", "PR #91 merge timed out"),
        ):
            with self.subTest(outcome=outcome):
                with TemporaryDirectory() as temp:
                    self.root = Path(temp)
                    first = self._run("step one", published=(URL,))
                    second = enqueue_task("room-1", "step two", self.root, depends_on=first.id)

                    record_task_review_outcome(URL, outcome, self.root)

                    self._assert_paused(second.id, f"#{first.id} {reason}")

    def test_unpublished_work_pauses_the_dependent(self) -> None:
        first = enqueue_task("room-1", "step one", self.root)
        second = enqueue_task("room-1", "step two", self.root, depends_on=first.id)
        begin_next_task(self.root)
        complete_task(first.id, self.root, "done")
        from enoch.tasks.queue import _load_queue, _queue_transaction, _replace_job, _write_queue

        # Its revision was pushed but no review was ever published.
        with _queue_transaction(self.root):
            data = _load_queue(self.root)
            data["history"] = [
                _job_to_dict(_replace_job(_parse_job(item), revision_id="abc123", publish_stage="pushed"))
                for item in data["history"]
            ]
            _write_queue(data, self.root)

        self._assert_paused(second.id, f"#{first.id} work not published")

    def test_a_blocked_step_keeps_later_steps_waiting_until_the_human_decides(self) -> None:
        one = enqueue_task("room-1", "step one", self.root)
        two = enqueue_task("room-1", "step two", self.root, depends_on=one.id)
        three = enqueue_task("room-1", "step three", self.root, depends_on=two.id)
        begin_next_task(self.root)
        fail_task(one.id, self.root, "broke")

        settle_task_dependencies(self.root)
        self.assertEqual(dependency_state(_find(self.root, three.id), _jobs(self.root)).reason, f"#{two.id} paused")
        self.assertEqual([job.id for job in task_queue_status(self.root).pending], [three.id])

        cancel_task(two.id, self.root)
        settlement = settle_task_dependencies(self.root)
        self.assertEqual([(job.id, job.dependency_reason) for job in settlement.paused], [
            (three.id, f"#{two.id} was cancelled"),
        ])

    # The human's decision ---------------------------------------------------

    def _paused_after_failure(self):
        """Step two waits for step one, which then fails; step two is paused."""

        first = enqueue_task("room-1", "step one", self.root)
        second = enqueue_task("room-1", "step two", self.root, depends_on=first.id)
        begin_next_task(self.root)
        fail_task(first.id, self.root, "broke")
        settle_task_dependencies(self.root)
        return first, second

    def test_resume_by_id_runs_it_anyway_and_resume_all_skips_it(self) -> None:
        first, second = self._paused_after_failure()

        self.assertEqual(resume_paused_tasks(self.root), ())
        self.assertEqual(
            resume_paused_tasks(self.root, event_actor="system", trigger="runtime-access-restored"), ()
        )

        (resumed,) = resume_paused_tasks(self.root, task_id=second.id)
        self.assertTrue(resumed.dependency_overridden)
        self.assertEqual((resumed.status, resumed.dependency_reason), ("pending", ""))
        self.assertEqual(settle_task_dependencies(self.root).paused, ())
        self.assertEqual(begin_next_task(self.root).id, second.id)
        described = DependencyIndex(_jobs(self.root)).describe(_find(self.root, second.id))
        self.assertEqual(described, f"#{first.id} (resumed to run without waiting)")

    def test_cancel_drops_the_paused_dependent(self) -> None:
        _first, second = self._paused_after_failure()

        cancelled = cancel_task(second.id, self.root)

        self.assertEqual(cancelled.status, "cancelled")
        status = task_queue_status(self.root)
        self.assertEqual((status.pending, status.paused), ((), ()))
        self.assertEqual(settle_task_dependencies(self.root).requeued, ())

    def test_retry_of_the_failed_step_requeues_the_dependent_to_wait_for_it(self) -> None:
        first = enqueue_task("room-1", "step one", self.root)
        second = enqueue_task("room-1", "step two", self.root, depends_on=first.id)
        begin_next_task(self.root)
        fail_task(first.id, self.root, "broke")
        settle_task_dependencies(self.root)

        retry = retry_failed_task(first.id, self.root)
        settlement = settle_task_dependencies(self.root)

        self.assertEqual([job.id for job in settlement.requeued], [second.id])
        state = dependency_state(_find(self.root, second.id), _jobs(self.root))
        self.assertEqual((state.state, state.target_id), (WAITING, retry.id))
        self.assertEqual(begin_next_task(self.root).id, retry.id)
        complete_task(retry.id, self.root, "done")
        self.assertEqual(begin_next_task(self.root).id, second.id)

    def test_pr_landing_after_a_stopped_merge_requeues_the_dependent(self) -> None:
        first = self._run("step one", published=(URL,))
        second = enqueue_task("room-1", "step two", self.root, depends_on=first.id)
        record_task_review_outcome(URL, "timeout", self.root)
        settle_task_dependencies(self.root)

        # Asked to merge again: back to waiting, then it lands.
        record_task_review_outcome(URL, "", self.root)
        self.assertEqual([job.id for job in settle_task_dependencies(self.root).requeued], [second.id])
        self.assertIsNone(begin_next_task(self.root))
        record_task_review_outcome(URL, LANDED, self.root)
        self.assertEqual(begin_next_task(self.root).id, second.id)

    # Outcome bookkeeping --------------------------------------------------

    def test_outcomes_go_to_the_publishing_task_only_and_landed_is_final(self) -> None:
        first = self._run("step one", published=(URL,))
        fix = enqueue_task_front(
            "room-1", f"Fix CI on {URL}", self.root, trigger="ci-repair", initiated_by="agent"
        )
        begin_next_task(self.root)
        complete_task(fix.id, self.root, "fixed", review_urls=(URL,))

        updated = record_task_review_outcome(URL + "/", LANDED, self.root)

        self.assertEqual([job.id for job in updated], [first.id])
        self.assertEqual(_find(self.root, first.id).review_outcomes, {URL: LANDED})
        self.assertEqual(_find(self.root, fix.id).review_outcomes, {})
        self.assertEqual(record_task_review_outcome(URL, "closed", self.root), ())
        self.assertEqual(record_task_review_outcome(OTHER_URL, "closed", self.root), ())

    # No dependency ---------------------------------------------------------

    def test_tasks_without_a_dependency_are_unchanged(self) -> None:
        first = enqueue_task("room-1", "step one", self.root)
        second = enqueue_task("room-1", "step two", self.root)
        begin_next_task(self.root)
        fail_task(first.id, self.root, "broke")
        before = task_queue_path(self.root).read_text()

        settlement = settle_task_dependencies(self.root)

        self.assertEqual((settlement.paused, settlement.requeued), ((), ()))
        self.assertEqual(task_queue_path(self.root).read_text(), before)
        self.assertEqual(dependency_state(second, _jobs(self.root)).state, "none")
        # The next task still starts after a failure, as before.
        self.assertEqual(begin_next_task(self.root).id, second.id)
        self.assertNotIn("depends_on", json.loads(task_queue_path(self.root).read_text())["running"])


def _review_provider():
    from our_ark_provider_kit import as_review_provider

    return as_review_provider(
        FunctionForgeProvider(
            close_fn=MagicMock(),
            create_fn=MagicMock(),
            inspect_fn=MagicMock(),
            inspect_merge_fn=MagicMock(),
            list_fn=MagicMock(return_value=()),
            merge_fn=MagicMock(),
        )
    )


class AppDependencyTests(unittest.TestCase):
    """The commands, notices, board and review-tracking hooks."""

    def setUp(self) -> None:
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.chat = _Chat()
        self.app = EnochApplication(
            load_identity(), self.root, self.chat, runtime=_Runtime(), review=_review_provider()
        )
        self.app._resolve_task_context_snapshot = MagicMock(
            return_value=TaskContextSnapshot(context="", source="chat-snapshot")
        )
        self.app._compact_task_messages = lambda: True
        self.app._run_task_worker = MagicMock()

    def _completed(self, request: str, published: tuple[str, ...] = ()):
        job = enqueue_task("room-1", request, self.root)
        begin_next_task(self.root)
        return complete_task(job.id, self.root, "done", review_urls=published)

    def _failed(self, request: str):
        job = enqueue_task("room-1", request, self.root)
        begin_next_task(self.root)
        return fail_task(job.id, self.root, "broke")

    def _sent(self) -> list[str]:
        return [text for _chat, text in self.chat.sent]

    # Commands --------------------------------------------------------------

    def test_task_after_queues_a_dependent_and_the_receipt_names_it(self) -> None:
        first = enqueue_task("room-1", "step one", self.root)

        receipt = self.app._task("room-1", f"/task --after={first.id} --merge=never step two")

        (_first, second) = task_queue_status(self.root).pending
        self.assertEqual((second.text, second.depends_on, second.merge_policy), ("step two", first.id, "never"))
        self.assertEqual(receipt, f"Queued #{second.id} (after #{first.id}).")

    def test_receipt_names_the_task_for_the_agent_even_with_a_status_message(self) -> None:
        self.app._compact_task_messages = lambda: False
        event = ChatEvent(cursor="1", conversation_id="room-1", message_id="1", text="hi")

        typed = self.app._task("room-1", "/task step one")
        result = self.app._execute_conversation_action(event, ConversationAction("task", "--after=1 step two"), 0)

        self.assertEqual(typed, "")  # the status message is the human's receipt
        self.assertEqual(result.text, "Queued #2 (after #1).")
        self.assertTrue(result.stop and result.then_reply)
        self.assertIn("Starts after #1 completed and its PR landed.", self._sent()[-1])

        # A series may start with do; its receipt names the task too.
        cancel_task(1, self.root)
        cancel_task(2, self.root)
        with patch.object(self.app, "_start_direct_work_worker"):
            started = self.app._execute_conversation_action(event, ConversationAction("do", "step one"), 1)
        self.assertEqual(started.text, "Started #3.")
        self.assertTrue(
            self.app._execute_conversation_action(
                event, ConversationAction("task", "--after=3 step two"), 2
            ).text.startswith("Queued #4 (after #3).")
        )

    def test_bad_dependencies_queue_nothing(self) -> None:
        self.assertEqual(
            self.app._task("room-1", "/task --after=9 step two"), "Task #9 does not exist. Nothing was queued."
        )
        failed = self._failed("step one")
        reply = self.app._task("room-1", f"/task --after={failed.id} step two")
        self.assertIn(f"#{failed.id} failed", reply)
        self.assertIn("Nothing was queued.", reply)
        reply = self.app._do("room-1", f"/do --after={failed.id} step two")
        self.assertIn("--after only works with /task", reply)
        self.assertEqual(task_queue_status(self.root).pending, ())

    def test_help_index_and_instructions_document_after(self) -> None:
        self.assertIn("--after=<id> <request>", help_message("task"))
        self.assertIn("resume <this id> runs it anyway", help_message("task"))
        self.assertIn("[--after=<id>]", runtime_command_index())
        instructions = conversation_session_instructions()
        self.assertIn("--after=<task id from the previous step's receipt>", instructions)
        self.assertNotIn("No other -- options exist.", instructions)
        self.assertIn("--after=<task id from the receipt>", REPLY_AFTER_WORK)

    # Settle, notify once, board ---------------------------------------------

    def _dependent_of_failed_step(self):
        anchor = enqueue_task("room-1", "step one", self.root)
        dependent = enqueue_task("room-1", "step two", self.root, depends_on=anchor.id)
        begin_next_task(self.root)
        fail_task(anchor.id, self.root, "broke")
        return anchor, dependent

    def test_failed_step_pauses_the_dependent_notifies_once_and_shows_on_the_board(self) -> None:
        anchor, dependent = self._dependent_of_failed_step()

        self.app._maybe_start_task_worker()
        self.app._maybe_start_task_worker()

        notices = [text for text in self._sent() if "paused" in text]
        self.assertEqual(notices, [
            f"⏸ #{dependent.id} paused: #{anchor.id} failed. It needs you: /task resume {dependent.id} "
            f"runs it anyway, /task cancel {dependent.id} drops it."
        ])
        board = self.app._render_task_board().text
        self.assertIn(f"Needs you (resume or cancel):\n- #{dependent.id} step two (#{anchor.id} failed)", board)
        self.assertIn("Paused:\n- none", board)
        self.app._run_task_worker.assert_not_called()
        self.assertIn(
            f"paused after a failed or unlanded step (resume or cancel): #{dependent.id} (#{anchor.id} failed)",
            self.app._status(),
        )

    def test_resume_command_runs_it_anyway(self) -> None:
        anchor, dependent = self._dependent_of_failed_step()
        self.app._settle_task_dependencies()

        self.assertEqual(self.app._resume_tasks("all"), "No tasks are paused for agent runtime access.")
        reply = self.app._resume_tasks(str(dependent.id))

        self.assertEqual(reply, f"Resumed task #{dependent.id}. It runs without waiting for #{anchor.id}.")
        self.app._settle_task_dependencies()
        self.assertEqual(begin_next_task(self.root).id, dependent.id)

    def test_waiting_dependent_is_queued_not_needing_the_human(self) -> None:
        first = self._completed("step one", published=(URL,))
        dependent = enqueue_task("room-1", "step two", self.root, depends_on=first.id)

        self.app._maybe_start_task_worker()

        board = self.app._render_task_board().text
        self.assertIn(f"- #{dependent.id} step two (after #{first.id})", board)
        self.assertNotIn("Needs you (resume or cancel)", board)
        # Nothing can start, so no worker is started just to find that out.
        self.app._run_task_worker.assert_not_called()
        self.assertFalse([text for text in self._sent() if "paused" in text])

    def test_show_and_queue_describe_the_dependency(self) -> None:
        first = self._completed("step one", published=(URL,))
        dependent = enqueue_task("room-1", "step two", self.root, depends_on=first.id)

        shown = self.app._show_task(dependent.id)
        self.assertIn(f"After: #{first.id} (waiting: #{first.id} PR #91 not landed yet)", shown)
        queue = _format_tasks_report(self.root, task_status=task_queue_status(self.root))
        self.assertIn(f"(after #{first.id} (waiting: #{first.id} PR #91 not landed yet))", queue)

        record_task_review_outcome(URL, "closed", self.root)
        self.app._settle_task_dependencies()
        paused = _find(self.root, dependent.id)
        details = format_task_details(paused, dependency=dependency_index(task_queue_status(self.root)).describe(paused))
        self.assertIn("Status: paused (needs you: resume or cancel)", details)
        self.assertIn(f"After: #{first.id} (paused: #{first.id} PR #91 closed without merging)", details)
        queue = _format_tasks_report(self.root, task_status=task_queue_status(self.root))
        self.assertIn("[paused, needs you; resume or cancel] step two", queue)

    # Existing review tracking feeds the outcomes ------------------------------

    def _pending_merge(self, task_id: int) -> PendingMerge:
        entry = PendingMerge(
            number=91,
            url=URL,
            repository="our-ark/enoch",
            review_id=URL,
            authorized_head_sha="head-91",
            allowed_head_shas=("head-91",),
            requested_at="2026-11-29T10:00:00+00:00",
            chat_id="room-1",
            base_branch="main",
            task_id=task_id,
        )
        save_pending_merges((entry,), self.root)
        return entry

    def _dependent_reason(self, task_id: int) -> str:
        self.app._settle_task_dependencies()
        return _find(self.root, task_id).dependency_reason

    def test_cancelled_pending_merge_pauses_the_dependent(self) -> None:
        first = self._completed("step one", published=(URL,))
        dependent = enqueue_task("room-1", "step two", self.root, depends_on=first.id)
        self._pending_merge(first.id)

        self.assertIn("Cancelled the pending merge", self.app.pending_merges.cancel("91"))

        self.assertEqual(self._dependent_reason(dependent.id), f"#{first.id} PR #91 merge cancelled")

    def test_stopped_pending_merge_pauses_the_dependent(self) -> None:
        for reason, label in (("conflicts", "merge conflict"), ("closed", "closed without merging")):
            with self.subTest(reason=reason), TemporaryDirectory() as temp:
                self.root = Path(temp)
                self.setUp_app()
                first = self._completed("step one", published=(URL,))
                dependent = enqueue_task("room-1", "step two", self.root, depends_on=first.id)
                entry = self._pending_merge(first.id)
                controller = self.app.pending_merges

                with patch.object(controller, "_process", return_value=_done(entry, "stopped", reason)):
                    controller._process_safely(entry)

                self.assertEqual(self._dependent_reason(dependent.id), f"#{first.id} PR #91 {label}")

    def setUp_app(self) -> None:
        self.chat = _Chat()
        self.app = EnochApplication(
            load_identity(), self.root, self.chat, runtime=_Runtime(), review=_review_provider()
        )
        self.app._compact_task_messages = lambda: True
        self.app._run_task_worker = MagicMock()

    def test_landed_pending_merge_releases_the_dependent(self) -> None:
        first = self._completed("step one", published=(URL,))
        dependent = enqueue_task("room-1", "step two", self.root, depends_on=first.id)
        entry = self._pending_merge(first.id)
        controller = self.app.pending_merges
        landed = _Outcome(None, "✅ Merged #91.", "merged", [], reason=LANDED)

        with patch.object(controller, "_process", return_value=landed):
            controller._process_safely(entry)

        self.assertEqual(_find(self.root, first.id).review_outcomes, {URL: LANDED})
        self.app._settle_task_dependencies()
        self.assertEqual(begin_next_task(self.root).id, dependent.id)

    def test_direct_landing_releases_the_dependent(self) -> None:
        first = self._completed("step one", published=(URL,))
        dependent = enqueue_task("room-1", "step two", self.root, depends_on=first.id)

        with patch.object(self.app, "_reconcile_lineage_adoptions"), patch.object(
            self.app, "_mark_update_pending"
        ), patch.object(self.app, "_mark_library_repin_pending"):
            self.app._after_requested_merge(LandedReview("#91", URL, "our-ark/enoch", "main"))

        self.assertEqual(begin_next_task(self.root).id, dependent.id)

    def test_watched_review_closed_or_conflicting_pauses_the_dependent(self) -> None:
        for case in ("closed", "conflicts"):
            with self.subTest(case=case), TemporaryDirectory() as temp:
                self.root = Path(temp)
                self.setUp_app()
                first = self._completed("step one", published=(URL,))
                dependent = enqueue_task("room-1", "step two", self.root, depends_on=first.id)
                watch = WatchedReview(
                    number=91, url=URL, repository="our-ark/enoch", review_id=URL, chat_id="room-1",
                    task_id=first.id, started_at="2026-11-29T10:00:00+00:00", settled=True,
                    board_status=BOARD_READY, authoritative=True,
                )
                save_ci_watches((watch,), self.root)
                controller = self.app.pending_merges
                outcome = (
                    _stop_watch(watch, "closed")
                    if case == "closed"
                    else _Outcome(replace(watch, board_status=BOARD_CONFLICTS))
                )

                with patch.object(controller, "_process_watch", return_value=outcome):
                    controller._process_watch_safely(watch)

                expected = "closed without merging" if case == "closed" else "merge conflict"
                self.assertEqual(self._dependent_reason(dependent.id), f"#{first.id} PR #91 {expected}")


def action(command: str, argument: str = "") -> str:
    return "[ENOCH_ACTION]\n" + json.dumps({"command": command, "argument": argument}) + "\n[/ENOCH_ACTION]"


def _persist(fn, *args, **kwargs):
    return fn(*args, **kwargs)


class SeriesInOneMessageTests(unittest.TestCase):
    """The agent queues an approved ordered series in one message."""

    def test_chained_steps_run_in_the_reply_turn_and_other_actions_do_not(self) -> None:
        def chains(action: ConversationAction) -> bool:
            return action.command == "task" and action.argument.startswith("--after=")

        receipts = iter(["Queued #94.", "Queued #95 (after #94).", "Queued #96 (after #95)."])
        execute = MagicMock(
            side_effect=lambda action, index: ActionResult(next(receipts), stop=True, then_reply=True)
        )
        with TemporaryDirectory() as temp:
            result = run_conversation(
                journal=ConversationJournal(Path(temp), "series"),
                respond=MagicMock(side_effect=[
                    action("task", "step one"),
                    action("task", "--after=94 step two"),
                    action("task", "--after=95 step three"),
                    action("do", "something else"),
                ]),
                execute=execute,
                persist=_persist,
                chains_work=chains,
            )

        self.assertEqual(
            [call.args[0].argument for call in execute.call_args_list],
            ["step one", "--after=94 step two", "--after=95 step three"],
        )
        self.assertEqual(result, "Queued #94.\n\nQueued #95 (after #94).\n\nQueued #96 (after #95).")

    def test_agent_queues_an_approved_series_in_one_message(self) -> None:
        from tests.test_enoch_application import _event

        with TemporaryDirectory() as temp:
            root = Path(temp)
            runtime = _Runtime()
            runtime.respond = MagicMock(side_effect=[
                action("task", "step one"),
                action("task", "--after=1 step two"),
                action("task", "--after=2 step three"),
                "Queued the three steps; each starts after the previous PR lands.",
            ])
            chat = _Chat()
            app = EnochApplication(load_identity(), root, chat, runtime=runtime, review=_review_provider())
            app._resolve_task_context_snapshot = MagicMock(
                return_value=TaskContextSnapshot(context="", source="chat-snapshot")
            )
            # Board inactive: the human's receipt is each task's status message.
            app._compact_task_messages = lambda: False
            with patch.object(app, "_maybe_start_task_worker"):
                app.handle_event(_event("Approved: do steps one, two and three in order.", "series"))

            pending = task_queue_status(root).pending
            prompts = [call.args[1] for call in runtime.respond.call_args_list]

        self.assertEqual(
            [(job.id, job.text, job.depends_on) for job in pending],
            [(1, "step one", None), (2, "step two", 1), (3, "step three", 2)],
        )
        # Each reply turn saw the receipt naming the task just queued.
        self.assertIn("Queued #1.", prompts[1])
        self.assertIn("Queued #2 (after #1).", prompts[2])
        self.assertIn("Queued #3 (after #2).", prompts[3])
        self.assertIn("Queued the three steps", chat.sent[-1][1])

    def test_application_allows_only_task_after_in_the_reply_turn(self) -> None:
        from enoch.app.task_dependencies import chains_queued_work

        self.assertTrue(chains_queued_work(ConversationAction("task", "--after=94 step two")))
        self.assertTrue(chains_queued_work(ConversationAction("task", "--merge=never --after=94 x")))
        self.assertFalse(chains_queued_work(ConversationAction("task", "step two")))
        self.assertFalse(chains_queued_work(ConversationAction("task", "--after=x step two")))
        self.assertFalse(chains_queued_work(ConversationAction("do", "--after=94 step two")))
        self.assertFalse(chains_queued_work(ConversationAction("pr", "merge 91")))


class BoardRenderTests(unittest.TestCase):
    def test_board_lists_dependency_paused_tasks_as_needing_the_human(self) -> None:
        with TemporaryDirectory() as temp:
            root = Path(temp)
            first = enqueue_task("room-1", "step one", root)
            second = enqueue_task("room-1", "step two", root, depends_on=first.id)
            begin_next_task(root)
            fail_task(first.id, root, "broke")
            settle_task_dependencies(root)
            from datetime import datetime, timezone

            text = render_task_board(
                task_queue_status(root), updated_at=datetime(2026, 11, 29, tzinfo=timezone.utc)
            ).text

        self.assertIn(f"Needs you (resume or cancel):\n- #{second.id} step two (#{first.id} failed)", text)
        self.assertIn("Paused:\n- none", text)


class EpochGuardTests(unittest.TestCase):
    """Outcomes may be recorded by a hook that runs inside a fenced effect."""

    def test_nested_guard_in_one_thread_does_not_block_and_still_checks_the_epoch(self) -> None:
        import threading

        from enoch.app.epoch import StaleDaemonEpoch, begin_daemon_epoch, daemon_epoch_guard

        with TemporaryDirectory() as temp:
            root = Path(temp)
            epoch = begin_daemon_epoch(root)
            stale = replace(epoch, token="stale")
            outcome: list[str] = []

            def nested() -> None:
                with daemon_epoch_guard(epoch, root):
                    with daemon_epoch_guard(epoch, root):
                        outcome.append("nested")
                    try:
                        with daemon_epoch_guard(stale, root):
                            outcome.append("stale ran")
                    except StaleDaemonEpoch:
                        outcome.append("stale refused")
                # Released: another thread can take the guard again.
                with daemon_epoch_guard(epoch, root):
                    outcome.append("again")

            worker = threading.Thread(target=nested, daemon=True)
            worker.start()
            worker.join(10)

        self.assertFalse(worker.is_alive())
        self.assertEqual(outcome, ["nested", "stale refused", "again"])

    def test_outcome_recorded_inside_a_fenced_effect(self) -> None:
        with TemporaryDirectory() as temp:
            root = Path(temp)
            app = EnochApplication(load_identity(), root, _Chat(), runtime=_Runtime(), review=_review_provider())
            job = enqueue_task("room-1", "step one", root)
            begin_next_task(root)
            complete_task(job.id, root, "done", review_urls=(URL,))

            app.effect_fence.run(app._record_review_outcome, URL, LANDED)

            self.assertEqual(_find(root, job.id).review_outcomes, {URL: LANDED})


class IndexTests(unittest.TestCase):
    def test_missing_dependency_is_blocked(self) -> None:
        with TemporaryDirectory() as temp:
            root = Path(temp)
            job = enqueue_task("room-1", "step", root)
            orphan = replace(job, id=5, depends_on=4)
            state = DependencyIndex([job, orphan]).state(orphan)
        self.assertEqual((state.state, state.reason), (BLOCKED, "#4 is missing"))


if __name__ == "__main__":
    unittest.main()
