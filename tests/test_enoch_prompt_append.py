import sys
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from enoch.prompt_append import (
    EDIT_REQUEST_END,
    EDIT_REQUEST_START,
    MEMORY_REQUEST_END,
    MEMORY_REQUEST_START,
    TASK_REGRESSION_END,
    TASK_REGRESSION_START,
    conversation_session_instructions,
    extract_edit_request,
    extract_memory_requests,
    extract_task_regression_signals,
    read_only_turn_prompt,
    repository_handoff_note,
    work_request_prompt,
)


class EnochPromptAppendTests(unittest.TestCase):
    def test_read_only_prompt_points_work_to_commands(self) -> None:
        prompt = read_only_turn_prompt("make the CLI clearer")

        self.assertIn("make the CLI clearer", prompt)
        self.assertIn("You are in read-only mode.", prompt)
        self.assertIn("Do not request an automatic edit", prompt)
        self.assertNotRegex(prompt, r"/do\b")
        self.assertIn("/task", prompt)
        self.assertIn("/backlog", prompt)
        self.assertNotIn(EDIT_REQUEST_START, prompt)
        self.assertIn(MEMORY_REQUEST_START, prompt)
        self.assertIn(TASK_REGRESSION_START, prompt)
        self.assertIn("Enoch owns regression bookkeeping", prompt)
        self.assertNotIn("Roy", prompt)

    def test_read_only_prompt_uses_secondary_chat_command_prefix(self) -> None:
        prompt = read_only_turn_prompt(
            "make the CLI clearer",
            command_prefix="!",
        )

        self.assertNotIn("!do", prompt)
        self.assertIn("!task", prompt)
        self.assertIn("!backlog", prompt)
        self.assertIn("!help <command>", prompt)
        self.assertIn("use a direct command", prompt)
        self.assertNotIn("use /do", prompt)

    def test_conversation_instructions_use_task_for_implementation_work(self) -> None:
        instructions = conversation_session_instructions()

        self.assertIn("For implementation, research, or other substantial work, use task", instructions)
        self.assertIn('{"command":"task","argument":"Implement the feature', instructions)
        self.assertNotIn('"command":"do"', instructions)
        self.assertNotRegex(instructions, r"/do\b")
        self.assertNotRegex(instructions, r"\bdo or task\b|\btask \(or do\)")

    def test_conversation_instructions_ask_for_short_self_contained_answers(self) -> None:
        instructions = conversation_session_instructions()

        self.assertIn(
            "Results of read-only actions are not shown to the human, so your reply must include "
            "the answer itself",
            instructions,
        )
        self.assertIn("Match the answer's length to the question", instructions)
        self.assertIn("one or two short lines with just the answer", instructions)
        self.assertIn("give details only when asked", instructions)

    def test_work_request_prompt_allows_complete_jobs(self) -> None:
        prompt = work_request_prompt("Update README.")

        self.assertIn("Proceed with this work request:", prompt)
        self.assertIn("Update README.", prompt)
        self.assertIn("Complete the requested work directly.", prompt)
        self.assertIn("already an isolated task worktree", prompt)
        self.assertIn("Stay on the current branch", prompt)
        self.assertIn("do not switch to or check out main", prompt)
        self.assertIn("creating a pull request", prompt)
        self.assertIn("ready for review, not draft", prompt)
        self.assertIn("intentionally incomplete", prompt)
        self.assertIn("Evolution provenance", prompt)
        self.assertIn("Never merge a pull request from a work request", prompt)
        self.assertIn("/pr merge <PR number or PR URL>", prompt)
        self.assertIn("forward-fixed", prompt)

    def test_work_request_prompt_uses_local_handoff_without_remote_forge(self) -> None:
        prompt = work_request_prompt("Update README.", remote_review=False)

        self.assertIn("No remote review forge is configured", prompt)
        self.assertIn("preserve the local task branch", prompt)
        self.assertNotIn("publish the pull request", prompt)

    def test_work_request_prompt_points_workers_at_managed_test_environment(self) -> None:
        for remote_review in (True, False):
            with self.subTest(remote_review=remote_review):
                prompt = work_request_prompt(
                    "Fix the parser.",
                    remote_review=remote_review,
                    test_python="/managed env/bin/python",
                )

                self.assertIn("Python test environment:", prompt)
                self.assertIn("persistent test environment", prompt)
                self.assertIn("`'/managed env/bin/python' -m pytest -q`", prompt)
                self.assertIn(
                    "`'/managed env/bin/python' -m unittest discover -s tests -t .`",
                    prompt,
                )
                self.assertIn("including pytest and setuptools", prompt)
                self.assertIn("libraries/* packages in editable mode", prompt)
                self.assertIn("Do not create, install into, or delete virtualenvs", prompt)
                self.assertIn("do not pip install into this shared environment", prompt)
                self.assertLess(
                    prompt.index("Python test environment:"),
                    prompt.index("Repository state:"),
                )

    def test_work_request_prompt_explains_missing_test_environment(self) -> None:
        prompt = work_request_prompt("Fix the parser.")

        self.assertIn("Python test environment:", prompt)
        self.assertIn("not ready for this checkout yet", prompt)
        self.assertIn("Doctor creates or repairs it", prompt)
        self.assertIn("instead of building a temporary virtualenv", prompt)
        self.assertNotIn("-m pytest", prompt)

    def test_extract_edit_request_strips_marker_from_visible_reply(self) -> None:
        reply = f"I can do that.\n\n{EDIT_REQUEST_START}\nUpdate README.\n{EDIT_REQUEST_END}"

        request = extract_edit_request(reply)

        self.assertIsNotNone(request)
        assert request is not None
        self.assertEqual(request.visible_reply, "I can do that.")
        self.assertEqual(request.request, "Update README.")

    def test_extract_memory_requests_strips_markers_from_visible_reply(self) -> None:
        reply = (
            "I will remember that.\n\n"
            f"{MEMORY_REQUEST_START}\nUser likes apples.\n{MEMORY_REQUEST_END}\n\n"
            f"{MEMORY_REQUEST_START}\nProject prefers PRs.\n{MEMORY_REQUEST_END}"
        )

        result = extract_memory_requests(reply)

        self.assertEqual(result.visible_reply, "I will remember that.")
        self.assertEqual(result.requests, ("User likes apples.", "Project prefers PRs."))

    def test_extract_task_regression_signal_strips_internal_json(self) -> None:
        reply = (
            "The rollback is complete.\n\n"
            f"{TASK_REGRESSION_START}\n"
            '{"task_id": 7, "reason": "Deploy check failed.", "resolution": "reverted"}\n'
            f"{TASK_REGRESSION_END}"
        )

        result = extract_task_regression_signals(reply)

        self.assertEqual(result.visible_reply, "The rollback is complete.")
        self.assertEqual(len(result.signals), 1)
        self.assertEqual(result.signals[0].task_id, 7)
        self.assertEqual(result.signals[0].reason, "Deploy check failed.")
        self.assertEqual(result.signals[0].resolution, "reverted")

    def test_invalid_task_regression_signal_is_hidden_and_ignored(self) -> None:
        reply = (
            "I could not identify the task.\n"
            f"{TASK_REGRESSION_START}\nnot-json\n{TASK_REGRESSION_END}"
        )

        result = extract_task_regression_signals(reply)

        self.assertEqual(result.visible_reply, "I could not identify the task.")
        self.assertEqual(result.signals, ())

    def test_repository_handoff_note_warns_not_to_assume_landing(self) -> None:
        note = repository_handoff_note(
            "enoch/turn-readme",
            "https://github.com/our-ark/enoch/pull/1",
            "agent/enoch-gary",
            "trunk",
        )

        self.assertIn("enoch/turn-readme", note)
        self.assertIn("Do not assume the review was landed.", note)
        self.assertIn("The resident workspace is `agent/enoch-gary`.", note)
        self.assertIn("authoritative target `trunk`", note)


if __name__ == "__main__":
    unittest.main()
