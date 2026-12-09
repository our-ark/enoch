"""/worktree command methods of EnochApplication.

EnochApplication inherits _worktree from WorktreeCommandsMixin. It lists,
shows, cleans up and discards isolated task worktrees. enoch.app.core imports
this module, so this module must not import enoch.app.core.
"""

from __future__ import annotations

from pathlib import Path

from enoch.app.activity import record_system_event as _record_system_event
from enoch.app.reviews import _review_label
from enoch.commands import worktree_usage
from enoch.providers.authorization import CapabilityAuthorizationError
from enoch.providers.contracts import ConversationId
from enoch.tasks.queue import TaskJob, TaskQueueStatus
from enoch.tasks.worktree import (
    TaskWorktreeState,
    list_task_worktrees,
    remove_managed_task_worktree,
    task_worktree_state,
)
from enoch.vcs_tools import VcsError


class WorktreeCommandsMixin:
    """/worktree command methods of EnochApplication."""

    def _worktree(self, chat_id: ConversationId, argument: str) -> str:
        parts = argument.split()
        if not parts or (len(parts) == 1 and parts[0].lower() == "list"):
            try:
                self.authorization.require("vcs.list-worktrees", ("vcs.read",))
                states = list_task_worktrees(self.root)
            except (VcsError, CapabilityAuthorizationError) as error:
                return f"{self.display_name} could not list task worktrees: {error}"
            return _format_task_worktrees(states, self.workflow.inspect())

        action = parts[0].lower()
        if action == "show" and len(parts) == 2:
            task_id = _positive_task_id(parts[1])
            if task_id is None:
                return worktree_usage()
            try:
                self.authorization.require("vcs.inspect-worktree", ("vcs.read",))
                state = task_worktree_state(self.root, task_id)
            except (VcsError, CapabilityAuthorizationError) as error:
                return f"{self.display_name} could not inspect task #{task_id} worktree: {error}"
            if state is None:
                return f"Task #{task_id} has no registered task worktree."
            return _format_task_worktree(state, self.workflow.inspect())

        cleanup = action == "cleanup" and len(parts) == 2
        discard = action == "discard" and len(parts) == 3 and parts[2].lower() == "force"
        if not cleanup and not discard:
            return worktree_usage()
        task_id = _positive_task_id(parts[1])
        if task_id is None:
            return worktree_usage()
        if not self._action_allowed():
            return self._action_lock_message()
        try:
            state = task_worktree_state(self.root, task_id)
        except VcsError as error:
            return f"{self.display_name} could not inspect task #{task_id} worktree: {error}"
        if state is None:
            return f"Task #{task_id} has no registered task worktree."
        queue_status = self.workflow.inspect()
        active = _active_tasks_for_worktree(state, queue_status)
        if active:
            labels = ", ".join(f"#{job.id} [{job.status}]" for job in active)
            return (
                f"{self.display_name} will not remove task #{task_id} worktree because it is still "
                f"used by {labels}."
            )
        open_reviews = self._open_unfinished_reviews(_tasks_for_worktree(state, queue_status))
        if open_reviews:
            labels = ", ".join(_review_label(url) for url in open_reviews)
            return (
                f"{self.display_name} will not remove task #{task_id} worktree while {labels} "
                "from its unfinished task is open. Merge or close it first, or use "
                f"{self.command_prefix}task retry to continue on it."
            )
        try:
            result = self.effect_fence.run_authorized(
                "vcs.remove-worktree",
                ("vcs.write",),
                remove_managed_task_worktree,
                self.root,
                task_id,
                discard=discard,
            )
        except (VcsError, CapabilityAuthorizationError) as error:
            return f"{self.display_name} could not remove task #{task_id} worktree: {error}"
        self.effect_fence.run(
            _record_system_event,
            "task_worktree_discarded" if discard else "task_worktree_cleaned",
            self.root,
            details={
                "task_id": task_id,
                "path": str(state.path),
                "branch": state.branch,
            },
        )
        return result


def _format_task_worktrees(
    states: tuple[TaskWorktreeState, ...],
    status: TaskQueueStatus,
) -> str:
    if not states:
        return "Task worktrees: none"
    lines = [f"Task worktrees ({len(states)}):"]
    for state in states:
        condition = "unknown" if state.inspection_error else ("clean" if state.clean else "dirty")
        branch = state.branch or "(unknown branch)"
        linked = _tasks_for_worktree(state, status)
        tasks = ", ".join(f"#{job.id} [{job.status}]" for job in linked) or "no recent task record"
        lines.extend(
            [
                f"- task path #{state.task_id} [{condition}] {branch}",
                f"  Tasks: {tasks}",
                f"  Path: {state.path}",
            ]
        )
    return "\n".join(lines)


def _format_task_worktree(
    state: TaskWorktreeState,
    status: TaskQueueStatus,
) -> str:
    condition = "unknown" if state.inspection_error else ("clean" if state.clean else "dirty")
    linked = _tasks_for_worktree(state, status)
    tasks = ", ".join(f"#{job.id} [{job.status}]" for job in linked) or "none in recent queue history"
    lines = [
        f"Task worktree #{state.task_id}",
        f"Status: {condition}",
        f"Branch: {state.branch or '(unknown)'}",
        f"Path: {state.path}",
        f"Linked tasks: {tasks}",
    ]
    if state.changed_files:
        lines.extend(["Changed files:", *(f"- {path}" for path in state.changed_files)])
    if state.inspection_error:
        lines.append(f"Inspection error: {state.inspection_error}")
    return "\n".join(lines)


def _tasks_for_worktree(
    state: TaskWorktreeState,
    status: TaskQueueStatus,
) -> tuple[TaskJob, ...]:
    jobs = [*status.pending, *status.paused, *status.awaiting, *status.history]
    if status.running is not None:
        jobs.append(status.running)
    state_path = state.path.resolve()
    linked = []
    for job in jobs:
        same_path = False
        if job.workspace_path:
            try:
                same_path = Path(job.workspace_path).expanduser().resolve() == state_path
            except OSError:
                same_path = False
        if same_path or (state.branch and job.workspace_id == state.branch):
            linked.append(job)
    return tuple(sorted(linked, key=lambda job: job.id))


def _active_tasks_for_worktree(
    state: TaskWorktreeState,
    status: TaskQueueStatus,
) -> tuple[TaskJob, ...]:
    return tuple(
        job
        for job in _tasks_for_worktree(state, status)
        if job.status in {"pending", "running", "paused", "retrying", "awaiting_completion"}
    )


def _positive_task_id(value: str) -> int | None:
    try:
        task_id = int(value.lstrip("#"))
    except ValueError:
        return None
    return task_id if task_id > 0 else None
