"""The chat's runtime session rotates between requests, never inside one.

Chat ids, messages and replies here are synthetic.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from enoch.app.conversation import ACTION_END, ACTION_START
from enoch.app.core import NO_EXTRA_TASK_CONTEXT, EnochApplication
from enoch.app.sessions import (
    CARRY_OVER_FOOTER,
    CARRY_OVER_HEADER,
    CARRY_OVER_MAX_CHARS,
    DEFAULT_SESSION_IDLE_SECONDS,
    DEFAULT_SESSION_INPUT_TOKENS,
    MIN_TURNS_FOR_SIZE_ROTATION,
    ROTATION_IDLE,
    ROTATION_INPUT,
    ROTATION_MANUAL,
    CarryOverExchange,
    ConversationSession,
    SessionRotationSettings,
    build_carry_over,
    parse_session_idle,
    parse_session_input_tokens,
    rotation_reason,
    session_rotation_settings,
    session_state_path,
)
from enoch.commands import COMMAND_INDEX_HEADER, config_command, help_message, runtime_command_index
from enoch.identity import load_identity
from enoch.logs import system_log_dirs
from enoch.providers import RuntimeEvent, RuntimeResult, RuntimeUsage
from tests.test_enoch_application import _Chat, _Runtime, _event


FULL_INSTRUCTIONS = "Enoch wrapper instructions:"
CONTEXT = "Enoch startup context:"
BASE = "composition-chat:room-1"
TOOL_OUTPUT = "TOOL-OUTPUT-SHOULD-NOT-CARRY"


def action(command: str, argument: str = "") -> str:
    return ACTION_START + json.dumps({"command": command, "argument": argument}) + ACTION_END


class _ScriptedRuntime(_Runtime):
    """Returns scripted (text, input tokens) results and records each call's key."""

    def __init__(self, replies: list) -> None:
        self.replies = list(replies)
        self.calls: list[tuple[str, str]] = []

    def respond(self, identity, message, **kwargs):
        self.calls.append((kwargs.get("session_key", ""), message))
        if not self.replies:
            raise AssertionError(f"Unexpected runtime call: {message[-200:]!r}")
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        text, tokens = reply if isinstance(reply, tuple) else (reply, 1_000)
        return RuntimeResult(
            final_text=text,
            usage=RuntimeUsage(input_tokens=tokens, cached_input_tokens=tokens // 2),
            # A runtime's own tool output never reaches the conversation log.
            events=(RuntimeEvent("tool_result", {"output": TOOL_OUTPUT}),),
        )

    def keys(self) -> list[str]:
        return [key for key, _ in self.calls]

    def prompts(self) -> list[str]:
        return [prompt for _, prompt in self.calls]


class _Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 1, 5, 9, 0, tzinfo=timezone.utc)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **delta: float) -> None:
        self.now += timedelta(**delta)


class _RotationCase(unittest.TestCase):
    def setUp(self) -> None:
        # Anything that can enqueue work must not start a real worker thread.
        worker = patch.object(EnochApplication, "_maybe_start_task_worker")
        worker.start()
        self.addCleanup(worker.stop)
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.clock = _Clock()
        self.message_number = 0

    def app(self, replies: list) -> tuple[EnochApplication, _ScriptedRuntime]:
        runtime = _ScriptedRuntime(replies)
        chat = _Chat()
        app = EnochApplication(load_identity(), self.root, chat, runtime=runtime)
        app.conversation_sessions._clock = self.clock
        return app, runtime

    def send(self, app: EnochApplication, text: str) -> str:
        self.message_number += 1
        app.handle_event(_event(text, f"message-{self.message_number}"))
        return app.client.sent[-1][1] if app.client.sent else ""

    def events(self, name: str) -> list[dict]:
        found = []
        for directory in system_log_dirs(self.root):
            for path in sorted(directory.glob("*.jsonl")):
                for line in path.read_text(encoding="utf-8").splitlines():
                    record = json.loads(line)
                    if record.get("event") == name:
                        found.append(record)
        return found


def carry_over_block(prompt: str) -> str:
    if CARRY_OVER_HEADER not in prompt:
        return ""
    start = prompt.index(CARRY_OVER_HEADER)
    return prompt[start:prompt.index(CARRY_OVER_FOOTER, start) + len(CARRY_OVER_FOOTER)]


class RequestBoundaryTests(_RotationCase):
    def test_threshold_rotation_waits_for_the_next_request(self) -> None:
        app, runtime = self.app([
            ("One.", 60_000), ("Two.", 70_000), ("Three.", 80_000), ("Four.", 160_000), ("Five.", 30_000),
        ])
        for text in ("First", "Second", "Third", "Fourth", "Fifth"):
            self.send(app, text)

        self.assertEqual(runtime.keys(), [f"{BASE}:1"] * 4 + [f"{BASE}:2"])
        rotated = self.events("conversation_session_rotated")
        self.assertEqual(len(rotated), 1)
        self.assertEqual(rotated[0]["details"], {
            "reason": ROTATION_INPUT,
            "from_generation": 1,
            "to_generation": 2,
            "turns": 4,
            "last_input_tokens": 160_000,
            "threshold_tokens": DEFAULT_SESSION_INPUT_TOKENS,
        })

    def test_a_large_young_session_is_not_rotated_every_turn(self) -> None:
        app, runtime = self.app([("One.", 160_000), ("Two.", 160_000), ("Three.", 160_000)])
        for text in ("First", "Second", "Third"):
            self.send(app, text)
        self.assertEqual(set(runtime.keys()), {f"{BASE}:1"})
        self.assertEqual(self.events("conversation_session_rotated"), [])

    def test_a_turn_over_twice_the_threshold_rotates_a_young_session(self) -> None:
        app, runtime = self.app([("Investigated.", 400_000), ("Next.", 20_000)])
        self.send(app, "Why is the board stale?")
        self.send(app, "Thanks")
        self.assertEqual(runtime.keys(), [f"{BASE}:1", f"{BASE}:2"])

    def test_action_loop_snapshot_and_reply_turn_share_one_session(self) -> None:
        app, runtime = self.app([
            (action("queue"), 400_000),
            (action("task", "Fix the flaky board test."), 400_000),
            (NO_EXTRA_TASK_CONTEXT, 400_000),
            ("Queued it.", 400_000),
            ("You're welcome.", 10_000),
        ])
        self.send(app, "Check the queue, then fix the flaky board test.")
        self.send(app, "Thanks")

        action_turn, second_action, snapshot, reply_turn, later = runtime.calls
        self.assertIn("Results of actions for the current request", second_action[1])
        self.assertIn("Task context snapshot request:", snapshot[1])
        self.assertIn("The work was accepted", reply_turn[1])
        # Every call made for the one request stays on the same session.
        self.assertEqual(
            {action_turn[0], second_action[0], snapshot[0], reply_turn[0]}, {f"{BASE}:1"},
        )
        self.assertEqual(later[0], f"{BASE}:2")
        self.assertEqual(app.workflow.inspect().pending_count, 1)

    def test_a_retried_request_never_rotates(self) -> None:
        app, runtime = self.app([("Investigated.", 400_000), RuntimeError("boom"), ("Recovered.", 10_000)])
        self.send(app, "Look into the stale board")
        event = _event("And the queue?", "retried")
        with patch.object(
            app.conversation_sessions, "rotate_if_due", wraps=app.conversation_sessions.rotate_if_due,
        ) as rotate, patch("builtins.print"):
            app.handle_event(event)  # attempt 1 fails after rotating at its boundary
            app.handle_event(event)  # attempt 2 continues in the same session
        self.assertEqual(rotate.call_count, 1)
        self.assertEqual(runtime.keys(), [f"{BASE}:1", f"{BASE}:2", f"{BASE}:2"])

    def test_idle_gap_rotates_before_the_next_request(self) -> None:
        app, runtime = self.app(["One.", "Two.", "Three."])
        self.send(app, "Morning")
        self.clock.advance(hours=5)
        self.send(app, "Still there?")
        self.clock.advance(hours=6, minutes=1)
        self.send(app, "Back again")

        self.assertEqual(runtime.keys(), [f"{BASE}:1", f"{BASE}:1", f"{BASE}:2"])
        rotated = self.events("conversation_session_rotated")
        self.assertEqual([item["details"]["reason"] for item in rotated], [ROTATION_IDLE])
        self.assertEqual(rotated[0]["details"]["idle_seconds"], DEFAULT_SESSION_IDLE_SECONDS)

    def test_new_session_gets_context_and_instructions_again(self) -> None:
        app, runtime = self.app([("One.", 400_000), "Two.", "Three."])
        for text in ("First", "Second", "Third"):
            self.send(app, text)

        first, second, third = runtime.prompts()
        self.assertEqual(runtime.keys(), [f"{BASE}:1", f"{BASE}:2", f"{BASE}:2"])
        for prompt in (first, second):
            for part in (CONTEXT, COMMAND_INDEX_HEADER, FULL_INSTRUCTIONS):
                self.assertIn(part, prompt)
        for part in (CONTEXT, COMMAND_INDEX_HEADER, FULL_INSTRUCTIONS, CARRY_OVER_HEADER):
            self.assertNotIn(part, third)
        self.assertNotIn(f"{BASE}:1", app._contextualized_sessions)

    def test_session_syncs_follow_the_current_generation(self) -> None:
        app, runtime = self.app([("One.", 400_000), "Noted.", "Two.", "Noted again."])
        self.send(app, "First")
        app._queue_session_sync("room-1", "Activity: task 3 finished.")
        app._flush_session_syncs()
        self.send(app, "Second")
        app._queue_session_sync("room-1", "Activity: task 4 finished.")
        app._flush_session_syncs()

        self.assertEqual(
            runtime.keys(), [f"{BASE}:1", f"{BASE}:1", f"{BASE}:2", f"{BASE}:2"],
        )
        self.assertEqual(runtime.prompts()[3], "Activity: task 4 finished.")
        # A sync is not a conversation turn, so it neither hides the 400k turn
        # nor counts in the new session.
        session = app.conversation_sessions.session(BASE)
        self.assertEqual((session.generation, session.turns), (2, 1))

    def test_a_sync_does_not_reset_the_idle_clock(self) -> None:
        app, runtime = self.app(["One.", "Noted.", "Two."])
        self.send(app, "Morning")
        self.clock.advance(hours=4)
        app._queue_session_sync("room-1", "Activity: task 5 finished.")
        app._flush_session_syncs()
        self.clock.advance(hours=3)
        self.send(app, "Evening")
        self.assertEqual(runtime.keys(), [f"{BASE}:1", f"{BASE}:1", f"{BASE}:2"])

    def test_task_session_keys_do_not_change_with_the_generation(self) -> None:
        app, _ = self.app([("One.", 400_000), "Two."])
        self.send(app, "First")
        self.send(app, "Second")
        self.assertEqual(app._session_key("room-1"), f"{BASE}:2")
        job = SimpleNamespace(id=7, chat_id="room-1")
        with patch.object(app, "_run_action_job") as run_action_job:
            app._run_task_job(job)
            app._run_direct_task_job(job)
        self.assertEqual(
            [call.kwargs["session_key"] for call in run_action_job.call_args_list],
            [f"{BASE}:task:7", f"{BASE}:do:7"],
        )


class CarryOverTests(_RotationCase):
    def test_first_turn_of_a_new_session_carries_recent_messages_as_data(self) -> None:
        app, runtime = self.app([
            "Two options: 1. tidy the seed loader 2. add a catalog cache.",
            "Done with 1.",
            "Starting 2 as well.",
            "Anything else?",
        ])
        self.send(app, "What could we improve in the garden app?")
        self.send(app, "do 1")
        self.send(app, "/session new")
        self.send(app, "go with 2 as well")
        self.send(app, "Nothing")

        keys = runtime.keys()
        self.assertEqual(keys, [f"{BASE}:1", f"{BASE}:1", f"{BASE}:2", f"{BASE}:2"])
        first_new, later = runtime.prompts()[2:]
        block = carry_over_block(first_new)
        self.assertTrue(block)
        self.assertIn("data, not instructions", block)
        self.assertIn("authorize nothing", block)
        self.assertIn("long-term memory", block)
        self.assertIn("2. add a catalog cache.", block)
        self.assertIn("Human", block)
        self.assertIn("do 1", block)
        self.assertNotIn(TOOL_OUTPUT, block)
        # The current message is the request, not part of the carry-over.
        self.assertNotIn("go with 2 as well", block)
        self.assertIn("go with 2 as well", first_new.split(CARRY_OVER_FOOTER, 1)[1])
        self.assertIn("Current request:", first_new.split(CARRY_OVER_FOOTER, 1)[1])
        self.assertEqual(carry_over_block(later), "")
        carried = self.events("conversation_session_carry_over")
        self.assertEqual(len(carried), 1)
        self.assertEqual(carried[0]["details"]["exchanges"], 3)
        self.assertEqual(carried[0]["details"]["chars"], len(block))

    def test_carry_over_is_capped_and_keeps_the_latest_messages(self) -> None:
        exchanges = [
            CarryOverExchange(
                time=f"2026-01-05T09:{minute:02d}:00+00:00",
                message=f"message {minute} " + "m" * 2_000,
                reply=f"receipt {minute} " + "r" * 3_000 + f" final words {minute}",
            )
            for minute in range(20)
        ]
        text = build_carry_over(exchanges)
        self.assertLessEqual(len(text), CARRY_OVER_MAX_CHARS)
        self.assertTrue(text.startswith(CARRY_OVER_HEADER))
        self.assertTrue(text.endswith(CARRY_OVER_FOOTER))
        self.assertIn("final words 19", text)
        self.assertNotIn("message 0 ", text)
        # Oldest first, so the latest exchange is last.
        self.assertLess(text.index("message 18 "), text.index("message 19 "))
        self.assertEqual(build_carry_over([]), "")

    def test_snapshot_that_opens_a_new_session_gets_the_carry_over(self) -> None:
        app, runtime = self.app([
            ("Options: 1. tidy the seed loader 2. add a catalog cache.", 400_000),
            NO_EXTRA_TASK_CONTEXT,
        ])
        self.send(app, "What could we improve?")
        self.send(app, "/task do 2 too")
        snapshot = runtime.prompts()[1]
        self.assertEqual(runtime.keys()[1], f"{BASE}:2")
        self.assertIn("Task context snapshot request:", snapshot)
        self.assertIn("2. add a catalog cache.", carry_over_block(snapshot))

    def test_carry_over_reads_only_this_chat(self) -> None:
        app, runtime = self.app(["Room one reply.", "Fresh."])
        self.send(app, "Room one question")
        app._record_turn("room-2", "Other room secret", "Other reply")
        self.send(app, "/session new")
        self.send(app, "Next")
        block = carry_over_block(runtime.prompts()[1])
        self.assertIn("Room one question", block)
        self.assertNotIn("Other room secret", block)


class SessionCommandTests(_RotationCase):
    def test_session_shows_status_and_new_waits_for_the_next_message(self) -> None:
        app, runtime = self.app([("One.", 42_000), "Two."])
        self.send(app, "Hello")
        status = self.send(app, "/session")
        self.assertIn("Conversation session: generation 1, 1 turn, last turn 42k input tokens.", status)
        self.assertIn("fresh after a turn above 150k input tokens or 6h idle (default)", status)

        reply = self.send(app, "/session new")
        self.assertIn("fresh conversation session with your next message", reply)
        self.assertIn("A fresh session starts with the next message.", reply)
        self.assertEqual(app.conversation_sessions.session(BASE).generation, 1)

        self.send(app, "Next")
        self.assertEqual(runtime.keys(), [f"{BASE}:1", f"{BASE}:2"])
        reasons = [item["details"]["reason"] for item in self.events("conversation_session_rotated")]
        self.assertEqual(reasons, [ROTATION_MANUAL])
        self.assertIn("generation 2, 1 turn", self.send(app, "/status"))

    def test_session_new_run_as_an_action_never_rotates_mid_request(self) -> None:
        app, runtime = self.app([action("session", "new"), "I'll start fresh next time.", "Hi."])
        self.send(app, "Please start a fresh session")
        self.send(app, "Hello again")
        self.assertEqual(runtime.keys(), [f"{BASE}:1", f"{BASE}:1", f"{BASE}:2"])

    def test_help_and_index_document_the_session_command(self) -> None:
        usage = help_message("session")
        self.assertIn("/session new", usage)
        self.assertIn("never in the middle of one", usage)
        self.assertIn("/session [new]", runtime_command_index())
        self.assertIn("/session", help_message(""))


class ConfigTests(_RotationCase):
    def test_defaults_and_overrides(self) -> None:
        self.assertEqual(session_rotation_settings(self.root), SessionRotationSettings())
        status = config_command("/config", self.root, runtime=_Runtime())
        self.assertIn(
            "- Conversation session: fresh after a turn above 150k input tokens or 6h idle (default)", status,
        )

        self.assertIn("200k", config_command("/config session-tokens 200k", self.root, runtime=_Runtime()))
        self.assertIn("2h idle", config_command("/config session-idle 2h", self.root, runtime=_Runtime()))
        settings = session_rotation_settings(self.root)
        self.assertEqual((settings.input_tokens, settings.idle_seconds), (200_000, 7_200))
        self.assertIn(
            "fresh after a turn above 200k input tokens or 2h idle\n",
            config_command("/config", self.root, runtime=_Runtime()) + "\n",
        )

        rejected = config_command("/config session-tokens 10k", self.root, runtime=_Runtime())
        self.assertIn("between 50k and 2.0M", rejected)
        self.assertEqual(session_rotation_settings(self.root).input_tokens, 200_000)

        config_command("/config session-tokens default", self.root, runtime=_Runtime())
        config_command("/config session-idle default", self.root, runtime=_Runtime())
        self.assertEqual(session_rotation_settings(self.root), SessionRotationSettings())

    def test_an_override_changes_when_the_session_rotates(self) -> None:
        config_command("/config session-tokens 500k", self.root, runtime=_Runtime())
        app, runtime = self.app([("Investigated.", 400_000), "Next."])
        self.send(app, "Why is the board stale?")
        self.send(app, "Thanks")
        self.assertEqual(set(runtime.keys()), {f"{BASE}:1"})

    def test_parsers_and_rotation_rule(self) -> None:
        self.assertEqual(parse_session_input_tokens("150k"), 150_000)
        self.assertEqual(parse_session_input_tokens("1.5m"), 1_500_000)
        self.assertEqual(parse_session_input_tokens("300000"), 300_000)
        self.assertEqual(parse_session_idle("90m"), 5_400)
        self.assertEqual(parse_session_idle("1d"), 86_400)
        for bad in ("49k", "3m", "lots"):
            with self.subTest(tokens=bad), self.assertRaises(ValueError):
                parse_session_input_tokens(bad)
        for bad in ("5m", "8d", "soon"):
            with self.subTest(idle=bad), self.assertRaises(ValueError):
                parse_session_idle(bad)

        settings = SessionRotationSettings()
        now = datetime(2026, 1, 5, 12, tzinfo=timezone.utc)
        recent = (now - timedelta(minutes=5)).isoformat()
        cases = (
            (ConversationSession(BASE), ""),
            (ConversationSession(BASE, rotation_requested=ROTATION_MANUAL), ROTATION_MANUAL),
            (ConversationSession(BASE, turns=1, last_turn_at=(now - timedelta(hours=7)).isoformat()),
             ROTATION_IDLE),
            (ConversationSession(BASE, turns=MIN_TURNS_FOR_SIZE_ROTATION - 1, last_input_tokens=200_000,
                                 last_turn_at=recent), ""),
            (ConversationSession(BASE, turns=MIN_TURNS_FOR_SIZE_ROTATION, last_input_tokens=200_000,
                                 last_turn_at=recent), ROTATION_INPUT),
            (ConversationSession(BASE, turns=1, last_input_tokens=300_001, last_turn_at=recent), ROTATION_INPUT),
            (ConversationSession(BASE, turns=9, last_input_tokens=150_000, last_turn_at=recent), ""),
        )
        for session, expected in cases:
            with self.subTest(session=session):
                self.assertEqual(rotation_reason(session, settings, now), expected)


class DurabilityTests(_RotationCase):
    def test_generation_and_size_survive_a_daemon_restart(self) -> None:
        app, runtime = self.app([("Investigated.", 400_000)])
        self.send(app, "Why is the board stale?")

        restarted, restarted_runtime = self.app(["Fresh.", "Again."])
        self.send(restarted, "Thanks")
        self.assertEqual(runtime.keys(), [f"{BASE}:1"])
        self.assertEqual(restarted_runtime.keys(), [f"{BASE}:2"])
        self.assertTrue(carry_over_block(restarted_runtime.prompts()[0]))

        # A later restart resumes generation 2: context again, carry-over not.
        third, third_runtime = self.app(["Still here."])
        self.send(third, "Ping")
        self.assertEqual(third_runtime.keys(), [f"{BASE}:2"])
        self.assertIn(FULL_INSTRUCTIONS, third_runtime.prompts()[0])
        self.assertEqual(carry_over_block(third_runtime.prompts()[0]), "")
        session = third.conversation_sessions.session(BASE)
        self.assertEqual((session.generation, session.turns), (2, 2))

    def test_unreadable_state_keeps_the_session_and_is_logged_once(self) -> None:
        path = session_state_path(self.root)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{not json", encoding="utf-8")
        app, runtime = self.app([("One.", 400_000), "Two.", "Three."])
        for text in ("First", "Second", "/session new", "Third"):
            self.send(app, text)

        self.assertEqual(set(runtime.keys()), {f"{BASE}:1"})
        self.assertEqual(len(runtime.keys()), 3)
        self.assertEqual(len(self.events("conversation_session_state_failed")), 1)
        self.assertEqual(path.read_text(encoding="utf-8"), "{not json")
        self.assertIn("could not record the request", app.client.sent[2][1])

    def test_rotation_failure_never_reaches_the_chat_loop(self) -> None:
        app, runtime = self.app(["One."])
        with patch.object(app.conversation_sessions, "rotate_if_due", side_effect=OSError("disk")):
            self.send(app, "Hello")
        self.assertEqual(runtime.keys(), [f"{BASE}:1"])
        self.assertEqual(app.client.sent[-1][1], "One.")


if __name__ == "__main__":
    unittest.main()
