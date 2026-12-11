"""One structured status block for where a task's work ended up.

Three independent facts describe a finished task, and free-form summaries
that mixed them contradicted themselves: a worker that committed and opened
its own pull request was followed by "No files changed." because nothing
was left uncommitted. The facts are:

- Working copy: files still uncommitted in the task workspace.
- Task branch: whether the task branch moved past the revision it started from.
- Review: what the instance's own publish step did with the work.

``format_completion_status`` states each fact on its own line, always in the
same order, so a summary never claims a published review and "no changes".
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal


# published: the instance published a review for the task branch.
# local: the instance recorded the change with a local-only review provider.
# failed: the instance tried to publish and could not.
# withheld: the instance did not try, for the reason in ``detail``.
# not_attempted: the instance had no uncommitted work of its own to publish.
ReviewOutcome = Literal["published", "local", "failed", "withheld", "not_attempted"]

COMPLETION_STATUS_HEADING = "Task outcome:"
_PATH_PREVIEW = 5
_SHORT_REVISION = 12
_HEX_DIGITS = frozenset("0123456789abcdef")


@dataclass(frozen=True)
class CompletionStatus:
    branch: str = ""
    uncommitted: tuple[str, ...] = ()
    # None when the workspace was resumed and its true base is unknown.
    branch_moved: bool | None = False
    head: str = ""
    review: ReviewOutcome = "not_attempted"
    review_url: str = ""
    detail: str = ""


def format_completion_status(status: CompletionStatus, *, display_name: str = "Enoch") -> str:
    branch = f"Task branch {status.branch}" if status.branch else "Task branch"
    return "\n".join(
        (
            COMPLETION_STATUS_HEADING,
            f"- Working copy: {_working_copy(status)}",
            f"- {branch}: {_task_branch(status)}",
            f"- Review: {_review(status, display_name)}",
        )
    )


def _working_copy(status: CompletionStatus) -> str:
    paths = status.uncommitted
    if not paths:
        return "no uncommitted changes"
    shown = ", ".join(paths[:_PATH_PREVIEW])
    hidden = len(paths) - _PATH_PREVIEW
    if hidden > 0:
        shown += f" and {hidden} more"
    return f"{len(paths)} uncommitted file(s): {shown}"


def _task_branch(status: CompletionStatus) -> str:
    if status.branch_moved is None:
        return "commits beyond its base are unknown (resumed workspace)"
    if not status.branch_moved:
        return "no commits beyond its base"
    if status.head:
        return f"has commits beyond its base (head {_short_revision(status.head)})"
    return "has commits beyond its base"


def _review(status: CompletionStatus, display_name: str) -> str:
    if status.review == "published":
        return f"published {status.review_url}" if status.review_url else "published"
    if status.review == "local":
        return "recorded locally; no remote review was published"
    if status.review == "failed":
        detail = f" ({status.detail})" if status.detail else ""
        return f"not published; publication failed{detail}"
    if status.review == "withheld":
        return f"not published; {status.detail or 'publication was withheld'}"
    if not status.uncommitted and status.branch_moved is False:
        return "none; there was nothing to publish"
    if status.branch_moved:
        return (
            f"not published by {display_name}; a review the worker opened is "
            "attributed to this task only after it is verified against the task branch"
        )
    return f"not published by {display_name}"


def _short_revision(revision: str) -> str:
    text = revision.strip()
    if len(text) > _SHORT_REVISION and set(text.lower()) <= _HEX_DIGITS:
        return text[:_SHORT_REVISION]
    return text
