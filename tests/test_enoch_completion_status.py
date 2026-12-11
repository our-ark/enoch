from pathlib import Path
import re
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from enoch.app.completion_status import (
    COMPLETION_STATUS_HEADING,
    CompletionStatus,
    format_completion_status,
)
from enoch.app.core import EnochApplication
from enoch.app.models import WorkOutcome
from enoch.app.task_workflow import (
    publication_completion_status,
    task_branch_moved,
    workspace_completion_status,
)
from enoch.config import write_section_value
from enoch.identity import load_identity
from enoch.providers.contracts import (
    ChangeCaptureRequest,
    RepositoryRevision,
    RepositoryWorkspace,
    ReviewProviderError,
    WorkingCopyState,
)
from enoch.tasks.worktree import TaskWorktree
from our_ark_provider_kit import BranchlessRepositoryFixture, IndependentReviewFixture
from tests.test_enoch_application import _Chat
from tests.test_enoch_validation_repair import ControlledRuntime, doctor_result


BRANCH = "enoch/task-7"
SHA = "3f75bda0c1e2d3f4a5b6c7d8e9f0a1b2c3d4e5f6"
URL = "https://github.com/our-ark/enoch/pull/30"


def status_lines(summary: str) -> dict[str, str]:
    """The status block's facet lines by label; fails when the block is malformed."""

    lines = summary.splitlines()
    start = lines.index(COMPLETION_STATUS_HEADING)
    block = lines[start + 1:start + 4]
    labels = [line[2:].split(":", 1)[0] for line in block]
    assert len(block) == 3 and all(line.startswith("- ") for line in block), block
    assert labels[0] == "Working copy" and labels[2] == "Review", labels
    assert labels[1].startswith("Task branch"), labels
    return {
        "working copy": block[0].split(": ", 1)[1],
        "branch": block[1].split(": ", 1)[1],
        "review": block[2].split(": ", 1)[1],
    }


class CompletionSummaryAssertions(unittest.TestCase):
    def assert_consistent(self, summary: str) -> dict[str, str]:
        """One status block whose three facets never contradict each other."""

        self.assertEqual(summary.count(COMPLETION_STATUS_HEADING), 1, summary)
        self.assertNotIn("No files changed", summary)
        facts = status_lines(summary)
        clean = facts["working copy"] == "no uncommitted changes"
        committed = facts["branch"].startswith("has commits beyond its base")
        unchanged = facts["branch"] == "no commits beyond its base"
        self.assertTrue(
            clean or re.fullmatch(r"\d+ uncommitted file\(s\): .+", facts["working copy"]),
            facts,
        )
        self.assertEqual(
            sum((committed, unchanged, "unknown" in facts["branch"])), 1, facts
        )
        if facts["review"].startswith("published") or facts["review"].startswith("recorded"):
            # A review always points at a commit and leaves nothing uncommitted.
            self.assertTrue(clean and committed, facts)
        if "nothing to publish" in facts["review"]:
            self.assertTrue(clean and unchanged, facts)
        if clean and unchanged:
            self.assertFalse(facts["review"].startswith("published"), facts)
        return facts


class FormatCompletionStatusTests(CompletionSummaryAssertions):
    CASES = (
        (
            "local-only changes",
            CompletionStatus(
                branch=BRANCH, uncommitted=("b.py", "a.py"), review="withheld",
                detail="doctor failed after 2 automatic repair attempt(s)",
            ),
            {
                "working copy": "2 uncommitted file(s): b.py, a.py",
                "branch": "no commits beyond its base",
                "review": "not published; doctor failed after 2 automatic repair attempt(s)",
            },
        ),
        (
            "committed task branch",
            CompletionStatus(branch=BRANCH, branch_moved=True, head=SHA),
            {
                "working copy": "no uncommitted changes",
                "branch": "has commits beyond its base (head 3f75bda0c1e2)",
                "review": (
                    "not published by Noah; a review the worker opened is attributed "
                    "to this task only after it is verified against the task branch"
                ),
            },
        ),
        (
            "published pull request",
            CompletionStatus(
                branch=BRANCH, branch_moved=True, head=SHA,
                review="published", review_url=URL,
            ),
            {
                "working copy": "no uncommitted changes",
                "branch": "has commits beyond its base (head 3f75bda0c1e2)",
                "review": f"published {URL}",
            },
        ),
        (
            "no-op task",
            CompletionStatus(branch=BRANCH),
            {
                "working copy": "no uncommitted changes",
                "branch": "no commits beyond its base",
                "review": "none; there was nothing to publish",
            },
        ),
        (
            "publication failure after capture",
            CompletionStatus(
                branch=BRANCH, branch_moved=True, head="r2",
                review="failed", detail="review_publication_failed",
            ),
            {
                "working copy": "no uncommitted changes",
                "branch": "has commits beyond its base (head r2)",
                "review": "not published; publication failed (review_publication_failed)",
            },
        ),
        (
            "publication failure before capture",
            CompletionStatus(branch=BRANCH, uncommitted=("a.py",), review="failed"),
            {
                "working copy": "1 uncommitted file(s): a.py",
                "branch": "no commits beyond its base",
                "review": "not published; publication failed",
            },
        ),
        (
            "local review provider",
            CompletionStatus(branch=BRANCH, branch_moved=True, head="r1", review="local"),
            {
                "working copy": "no uncommitted changes",
                "branch": "has commits beyond its base (head r1)",
                "review": "recorded locally; no remote review was published",
            },
        ),
        (
            "resumed workspace",
            CompletionStatus(branch=BRANCH, branch_moved=None),
            {
                "working copy": "no uncommitted changes",
                "branch": "commits beyond its base are unknown (resumed workspace)",
                "review": "not published by Noah",
            },
        ),
        (
            "many uncommitted files",
            CompletionStatus(uncommitted=tuple(f"f{index}.py" for index in range(7))),
            {
                "working copy": (
                    "7 uncommitted file(s): f0.py, f1.py, f2.py, f3.py, f4.py and 2 more"
                ),
                "branch": "no commits beyond its base",
                "review": "not published by Noah",
            },
        ),
    )

    def test_each_terminal_state_renders_one_consistent_block(self):
        for name, status, expected in self.CASES:
            with self.subTest(name):
                summary = format_completion_status(status, display_name="Noah")
                self.assertTrue(summary.startswith(COMPLETION_STATUS_HEADING))
                self.assertEqual(len(summary.splitlines()), 4)
                self.assertEqual(self.assert_consistent(summary), expected)

    def test_branch_name_labels_the_task_branch_line(self):
        self.assertIn(
            f"- Task branch {BRANCH}: ",
            format_completion_status(CompletionStatus(branch=BRANCH)),
        )
        self.assertIn("- Task branch: ", format_completion_status(CompletionStatus()))


def _worktree(*, created=True, workspace=True, base="r0"):
    revision = RepositoryRevision(base)
    return TaskWorktree(
        task_id=7,
        path=Path("/tmp/task-7"),
        workspace_id=BRANCH,
        created=created,
        repository_workspace=(
            RepositoryWorkspace(
                id=BRANCH, path=Path("/tmp/task-7"),
                base_revision=revision, current_revision=revision,
            )
            if workspace else None
        ),
    )


def _state(head="r0", *paths):
    return WorkingCopyState(
        revision=RepositoryRevision(head), clean=not paths, changed_paths=paths,
    )


class CompletionStatusSourceTests(CompletionSummaryAssertions):
    def test_task_branch_moves_only_past_a_known_base(self):
        cases = (
            ("fresh workspace at its base", _worktree(), "r0", False),
            ("fresh workspace with commits", _worktree(), "r1", True),
            ("resumed workspace at its listed base", _worktree(created=False), "r0", None),
            ("resumed workspace with new commits", _worktree(created=False), "r1", True),
            ("no repository workspace", _worktree(workspace=False), "r1", None),
        )
        for name, worktree, head, expected in cases:
            with self.subTest(name):
                self.assertIs(task_branch_moved(worktree, RepositoryRevision(head)), expected)

    def test_workspace_status_reads_uncommitted_files_and_branch_head(self):
        status = workspace_completion_status(_worktree(), _state("r3", "b.py", "a.py"))
        self.assertEqual(status.uncommitted, ("a.py", "b.py"))
        self.assertIs(status.branch_moved, True)
        self.assertEqual(status.head, "r3")
        self.assertEqual(status.branch, BRANCH)

    def test_publication_status_follows_the_structured_publish_outcome(self):
        before = _state("r0", "a.py")
        cases = (
            (
                "published review",
                WorkOutcome.completed(
                    "", completed_stages=("captured", "review_published"),
                    revision_id="r1", review_url=URL,
                ),
                CompletionStatus(
                    branch=BRANCH, branch_moved=True, head="r1",
                    review="published", review_url=URL,
                ),
            ),
            (
                "local review provider",
                WorkOutcome.completed("", completed_stages=("captured",), revision_id="r1"),
                CompletionStatus(branch=BRANCH, branch_moved=True, head="r1", review="local"),
            ),
            (
                "review failed after capture",
                WorkOutcome.failure(
                    "", code="review_publication_failed", status="publish_incomplete",
                    completed_stages=("captured",), revision_id="r1",
                ),
                CompletionStatus(
                    branch=BRANCH, branch_moved=True, head="r1",
                    review="failed", detail="review_publication_failed",
                ),
            ),
            (
                "capture failed",
                WorkOutcome.failure("", code="publish_failed"),
                CompletionStatus(
                    branch=BRANCH, uncommitted=("a.py",),
                    review="failed", detail="publish_failed",
                ),
            ),
            (
                "unstructured completed outcome",
                WorkOutcome.completed("Published."),
                CompletionStatus(branch=BRANCH, uncommitted=("a.py",)),
            ),
            (
                "workspace cleanup failed after publishing",
                WorkOutcome.failure(
                    "", code="publish_failed", status="publish_incomplete",
                    completed_stages=("captured", "review_published"),
                    revision_id="r1", review_url=URL,
                ),
                CompletionStatus(
                    branch=BRANCH, branch_moved=True, head="r1",
                    review="published", review_url=URL,
                ),
            ),
        )
        for name, outcome, expected in cases:
            with self.subTest(name):
                status = publication_completion_status(_worktree(), before, outcome)
                self.assertEqual(status, expected)
                self.assert_consistent(format_completion_status(status))


class TaskCompletionSummaryTests(CompletionSummaryAssertions):
    """Each terminal path of a real task run ends with one consistent block."""

    def setUp(self):
        for name in ("_sync_session_activity", "ensure_long_term_memory", "log_conversation_turn"):
            patcher = patch("enoch.app.core." + name)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch("enoch.app.activity.ensure_long_term_memory")
        patcher.start()
        self.addCleanup(patcher.stop)
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.repository = BranchlessRepositoryFixture()
        self.review = IndependentReviewFixture()
        self.runtime = ControlledRuntime()
        self.app = EnochApplication(
            load_identity(), self.root, _Chat(), runtime=self.runtime,
            repository=self.repository, review=self.review,
        )

    def run_task(self, action, *, doctor=None):
        self.runtime.action = action
        self.app.workflow.enqueue("room-1", "Implement value 2")
        job = self.app.workflow.start_next()
        with patch(
            "enoch.app.core.run_immune_system",
            return_value=doctor or doctor_result(passed=True),
        ):
            self.app._run_task_job(job)
        return self.app.workflow.find(job.id)

    def edit(self, *paths):
        def action(_message, cwd, _execution):
            cwd.mkdir(parents=True, exist_ok=True)
            self.repository.mark_changed(*paths)
            return "Implemented value 2."
        return action

    def test_no_op_task_reports_nothing_to_publish(self):
        job = self.run_task(lambda *_args: "Checked; nothing needed changing.")

        self.assertEqual(job.status, "completed")
        facts = self.assert_consistent(job.result)
        self.assertEqual(facts["working copy"], "no uncommitted changes")
        self.assertEqual(facts["branch"], "no commits beyond its base")
        self.assertEqual(facts["review"], "none; there was nothing to publish")
        self.assertFalse(self.review.reviews)

    def test_worker_committed_branch_is_not_reported_as_unchanged(self):
        def commit(_message, _cwd, _execution):
            self.repository.capture_change(
                ChangeCaptureRequest(message="Worker commit", paths=("value.txt",))
            )
            return f"Committed and opened PR {URL}."

        job = self.run_task(commit)

        self.assertEqual(job.status, "completed")
        self.assertIn(f"opened PR {URL}", job.result)
        facts = self.assert_consistent(job.result)
        self.assertEqual(facts["working copy"], "no uncommitted changes")
        self.assertEqual(facts["branch"], "has commits beyond its base (head r1)")
        self.assertTrue(facts["review"].startswith("not published by Enoch;"), facts)
        self.assertFalse(self.review.reviews)

    def test_published_review_reports_the_captured_commit(self):
        job = self.run_task(self.edit("value.txt"))

        self.assertEqual(job.status, "completed")
        facts = self.assert_consistent(job.result)
        self.assertEqual(facts["working copy"], "no uncommitted changes")
        self.assertEqual(facts["branch"], "has commits beyond its base (head r1)")
        self.assertEqual(facts["review"], "published https://reviews.invalid/review-1")
        self.assertTrue(job.result.rstrip().endswith(facts["review"]))

    def test_failed_doctor_reports_local_only_changes(self):
        write_section_value("task", "validation_repair_attempts", "0", self.root)

        job = self.run_task(self.edit("value.txt"), doctor=doctor_result())

        self.assertEqual(job.status, "failed")
        self.assertEqual(job.failure_code, "validation_failed")
        facts = self.assert_consistent(job.result)
        self.assertEqual(facts["working copy"], "1 uncommitted file(s): value.txt")
        self.assertEqual(facts["branch"], "no commits beyond its base")
        self.assertEqual(
            facts["review"], "not published; doctor failed after 0 automatic repair attempt(s)"
        )
        self.assertIn("was preserved for inspection", job.result)
        self.assertFalse(self.review.reviews)

    def test_publication_failure_reports_the_unpublished_commit(self):
        with patch.object(
            self.review, "publish_review", side_effect=ReviewProviderError("forge is down")
        ):
            job = self.run_task(self.edit("value.txt"))

        self.assertIn("forge is down", job.result)
        facts = self.assert_consistent(job.result)
        self.assertEqual(facts["working copy"], "no uncommitted changes")
        self.assertEqual(facts["branch"], "has commits beyond its base (head r1)")
        self.assertTrue(facts["review"].startswith("not published; publication failed"), facts)
        self.assertFalse(self.review.reviews)


if __name__ == "__main__":
    unittest.main()
