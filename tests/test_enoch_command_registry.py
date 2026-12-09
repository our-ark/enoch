import unittest

from pathlib import Path
import sys


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from enoch.commands import (
    CORE_COMMANDS,
    CoreCommand,
    core_command,
    core_command_names,
    help_message,
    reserved_command_names,
    retired_command_target,
    runtime_command_index,
    runtime_command_reference,
)


class CoreCommandRegistryTests(unittest.TestCase):
    def test_registry_is_the_source_for_command_names_and_help(self) -> None:
        names = tuple(command.name for command in CORE_COMMANDS)

        self.assertEqual(len(names), len(set(names)))
        self.assertEqual(core_command_names(), frozenset(names))

        overview = help_message()
        for command in CORE_COMMANDS:
            with self.subTest(command=command.name):
                self.assertIs(core_command(command.name), command)
                self.assertIs(core_command(command.command), command)
                self.assertIn(command.summary_line(), overview)
                self.assertEqual(
                    help_message(command.name),
                    command.usage_message(),
                )

    def test_removed_aliases_and_stale_thinking_help_are_not_registered(self) -> None:
        for name in (
            "tasks",
            "backlogs",
            "crons",
            "worktrees",
            "thinking",
            "feedback",
            "experience",
            "propose",
        ):
            with self.subTest(command=name):
                self.assertIsNone(core_command(name))
                self.assertIn(
                    f"No help found for /{name}.",
                    help_message(name),
                )

    def test_retired_do_is_hidden_but_reserved_and_runs_as_task(self) -> None:
        self.assertIsNone(core_command("do"))
        self.assertNotIn("do", core_command_names())
        self.assertIn("No help found for /do.", help_message("do"))
        # /doctor stays; only the retired /do command is gone.
        for text in (help_message(), help_message("--all"), runtime_command_index(), runtime_command_reference()):
            self.assertNotRegex(text, r"/do\b")
            self.assertNotRegex(text, r"\bdo or task\b")
        self.assertIn("do", reserved_command_names())
        for name in ("do", "/do", "DO"):
            with self.subTest(name=name):
                self.assertEqual(retired_command_target(name), "task")
        for name in ("task", "done", "doctor", ""):
            with self.subTest(name=name):
                self.assertIsNone(retired_command_target(name))

    def test_help_overview_prominently_explains_detailed_help(self) -> None:
        overview = help_message()

        self.assertIn(
            "Use /help <command> for detailed usage and subcommands.",
            overview,
        )
        self.assertIn("Example: /help worktree", overview)

    def test_help_uses_chat_provider_command_prefix(self) -> None:
        overview = help_message(command_prefix="!")
        evolve = help_message("evolve", command_prefix="!")

        self.assertIn(
            "Use !help <command> for detailed usage and subcommands.",
            overview,
        )
        self.assertIn("!status - show identity", overview)
        self.assertIn("!evolve propose", evolve)
        self.assertNotIn("\n/evolve propose", evolve)

    def test_all_help_flag_matches_the_full_core_overview(self) -> None:
        self.assertEqual(help_message(" --all "), help_message())

    def test_runtime_command_reference_exposes_exact_provider_commands(self) -> None:
        reference = runtime_command_reference(command_prefix="!")

        self.assertIn("!evolve config mode <disabled|co-evolve|auto-evolve>", reference)
        self.assertIn(
            "co-evolve - propose improvements for human approval; brainstorming is manual",
            reference,
        )
        self.assertIn("!evolve config schedule off to stop scheduled proposals", reference)
        self.assertNotIn("without scheduled proposals", reference)
        self.assertIn("!task resume <id|all>", reference)
        self.assertNotIn("\n/evolve", reference)

    def test_evolve_help_exposes_only_the_consolidated_surface(self) -> None:
        usage = help_message("evolve")

        self.assertIn("/evolve evidence [feedback|experience|all]", usage)
        self.assertIn("/evolve scan [feedback|experience|all]", usage)
        self.assertIn("/evolve candidates [all]", usage)
        self.assertIn("/evolve propose", usage)
        self.assertIn("/evolve config feedback-batch <1-100>", usage)
        self.assertNotIn("/evolve list", usage)
        self.assertNotIn("/evolve mode", usage)


class ReadOnlyFormTests(unittest.TestCase):
    """Which model-run actions are inspections whose raw output the human never needs."""

    READ_ONLY = {
        "help": ("", "pr", "--all"),
        "start": ("",),
        "self": ("",),
        "mission": ("",),
        "status": ("",),
        "quota": ("", "claude"),
        "usage": ("", "7d"),
        "session": ("",),
        "task": ("", "show 5"),
        "queue": ("",),
        "board": ("repost",),
        "backlog": ("",),
        "cron": ("", "show 2"),
        "ancestors": ("",),
        "inherit": ("inbox", "inspect change-1"),
        "skills": ("", "genesis"),
        "evolve": ("", "evidence", "evidence feedback", "candidates", "candidates all", "config"),
        "config": (
            "", "model", "reasoning-effort", "profiles", "providers", "runtime codex",
            "task-timeout", "session-tokens", "session-idle",
        ),
        "worktree": ("", "list", "show 3"),
        "pr": ("", "list", "show 12", "SHOW https://example.com/pull/1", "auto-merge"),
        "update": ("auto",),
    }
    STATE_CHANGING = {
        "task": ("Fix the bug", "cancel 5", "retry 5", "resume all", "--after=3 Fix", "show 5 now"),
        "stop": ("",),
        "backlog": ("p1 later", "remove 3", "promote 3"),
        "cron": ("every 1h check", "cancel 2", "pause 2", "run-now 2"),
        "board": ("", "off", "repost 1h 10", "repost off"),
        "session": ("new",),
        "mission": ("Ship smaller changes",),
        "inherit": ("", "change-1", "ignore change-1"),
        "learn": ("skill from agent",),
        "evolve": ("scan", "propose", "brainstorm", "approve c1", "remove c1", "config mode co-evolve"),
        "config": (
            "model gpt-5", "reasoning-effort xhigh", "task-timeout 20m", "profile research",
            "provider chat telegram", "runtime codex executable auto", "session-idle 2h",
        ),
        "doctor": ("",),
        "worktree": ("cleanup 3", "discard 3 force"),
        "pr": ("merge 12", "cancel 12", "auto-merge on", "auto-merge off"),
        "update": ("", "auto on", "auto off"),
        "restart": ("", "wait", "force", "cancel"),
    }

    def test_inspection_forms_are_read_only(self) -> None:
        for name, arguments in self.READ_ONLY.items():
            for argument in arguments:
                with self.subTest(command=name, argument=argument):
                    self.assertTrue(core_command(name).is_read_only(argument))

    def test_state_changing_forms_keep_receipts(self) -> None:
        for name, arguments in self.STATE_CHANGING.items():
            for argument in arguments:
                with self.subTest(command=name, argument=argument):
                    self.assertFalse(core_command(name).is_read_only(argument))

    def test_unclassified_commands_default_to_a_receipt(self) -> None:
        command = CoreCommand("probe", "probe", "", "", "probe")
        for argument in ("", "show 1", "anything at all"):
            with self.subTest(argument=argument):
                self.assertFalse(command.is_read_only(argument))

    def test_ellipsis_must_end_a_read_only_form(self) -> None:
        with self.assertRaises(ValueError):
            CoreCommand("probe", "probe", "", "", "probe", read_only_forms=("... show",))


if __name__ == "__main__":
    unittest.main()
