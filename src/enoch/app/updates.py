"""Auto-update and restart methods of EnochApplication.

EnochApplication inherits these methods from UpdatesMixin. enoch.app.core
imports this module, so this module must not import enoch.app.core.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
import threading

from enoch.channel import provider_label
from enoch.app.activity import record_system_event as _record_system_event
from enoch.app.epoch import StaleDaemonEpoch
from enoch.formatting import summarize_for_log
from enoch.logs import log_system_event
from enoch.memory.store import ensure_long_term_memory
from enoch.providers.contracts import ConversationId
from enoch.providers.authorization import CapabilityAuthorizationError
from enoch.tasks.queue import DAEMON_RESTART_PAUSE_TRIGGER, TaskJob
from enoch.app.auto_update import (
    LandedReview,
    auto_restart_note,
    clear_update_pending,
    doctor_failed_alert,
    load_auto_update_state,
    mark_update_pending,
    take_restart_note,
    update_failed_alert,
)
from enoch.app.restarts import (
    RESTART_MODES,
    RESTARTED_RESUME_TRIGGER,
    deferred_restart_message,
    deferred_update_message,
    forced_restart_message,
    restart_pause_message,
    restart_resumed_notice,
    restart_usage,
)
from enoch.commands import auto_update_status, update_usage
from enoch.tasks.config import auto_update_enabled, save_auto_update
from enoch.operations.updater import UpdateResult, update_from_authoritative
from enoch.app.presentation import clip_activity_text as _clip_activity_text
from enoch.state import StateCorruptionError
from enoch.app.pending_merges import parse_review_url
from enoch.app.reviews import _allowed_conversation_id
from enoch.app.task_workflow import activity_sync_note as _activity_sync_note


class UpdatesMixin:
    """Auto-update, manual update and restart methods of EnochApplication."""

    def _update_from_chat(self, chat_id: ConversationId, argument: str = "") -> str:
        parts = argument.split()
        if parts:
            if parts[0].lower() != "auto":
                return update_usage(self.command_prefix)
            return self._update_auto(chat_id, parts[1:])
        reply = self._update()
        self._queue_session_sync(
            chat_id,
            _activity_sync_note(
                "User ran /update.",
                f"Result: {_clip_activity_text(reply)}",
            ),
        )
        return reply

    # Automatic update after a requested merge ------------------------------

    def _mark_update_pending(self, landed: LandedReview) -> None:
        """Mark an update pending for a review Enoch landed on its own repository.

        Never raises: the merge already happened.
        """

        try:
            if not auto_update_enabled(self.root):
                return
            if not self._lands_on_authoritative_branch(landed):
                _record_system_event(
                    "auto_update_skipped",
                    self.root,
                    details={"review": landed.url or landed.label, "reason": "not-authoritative-branch"},
                )
                return
            state = mark_update_pending(
                landed.label,
                datetime.now().astimezone().isoformat(timespec="seconds"),
                self.root,
            )
        except StaleDaemonEpoch:
            raise
        except Exception as error:  # noqa: BLE001 - the merge already happened
            _record_system_event(
                "auto_update_mark_failed",
                self.root,
                status="failed",
                details={"review": landed.url or landed.label, "error": str(error)},
            )
            return
        _record_system_event(
            "auto_update_pending",
            self.root,
            details={"review": landed.url or landed.label, "pending": list(state.pending)},
        )

    def _lands_on_authoritative_branch(self, landed: LandedReview) -> bool:
        """Whether ``landed`` went into the authoritative branch of this repository."""

        repository, _number = parse_review_url(landed.url)
        repository = repository or landed.repository
        expected = self._authoritative_repository()
        if not repository or not expected or repository.casefold() != expected.casefold():
            return False
        base = landed.base_branch.strip()
        if not base:
            return True
        branch = self._authoritative_branch_name().strip()
        return not branch or branch == base or branch.endswith(f"/{base}")

    def _auto_update_pending(self) -> tuple[str, ...]:
        """Reviews waiting for an automatic update; empty when none or when off."""

        try:
            if not auto_update_enabled(self.root):
                return ()
            return load_auto_update_state(self.root).pending
        except Exception:  # noqa: BLE001 - unreadable state never blocks work
            return ()

    def _auto_update_waits_for_merges(self) -> bool:
        """Whether another merge on this repository is still pending.

        It lands soon (or stops), and one update then covers both merges.
        """

        try:
            entries = self.pending_merges.entries()
        except Exception:  # noqa: BLE001 - unknown means do not wait
            return False
        return any(
            self._lands_on_authoritative_branch(
                LandedReview(
                    label=entry.label,
                    url=entry.url,
                    repository=entry.repository,
                    base_branch=entry.base_branch,
                )
            )
            for entry in entries
        )

    def _auto_update_holds_work(self) -> bool:
        """New tasks wait while an automatic update is running or ready to run."""

        if self._auto_update_running:
            return True
        return bool(self._auto_update_pending()) and not self._auto_update_waits_for_merges()

    def _auto_update_admits_only_ci_fixes(self) -> bool:
        """An update is pending but waits for another merge on this repository.

        Meanwhile only CI fix tasks start, since that merge may need one, and
        nothing is promoted from backlog, as with the land-before-next hold.
        Any other task would start on the old code and delay the update until
        it finished. The other merge lands or stops within its bounded wait,
        and the update then runs before new work. Never raises.
        """

        if self._auto_update_running:
            return False  # _auto_update_holds_work already holds everything
        return bool(self._auto_update_pending()) and self._auto_update_waits_for_merges()

    def _maybe_run_auto_update(self) -> None:
        """Run a pending automatic update once no task is running. Never raises."""

        try:
            pending = self._auto_update_pending()
            if not pending or self._auto_update_running:
                return
            # A restart is already coming; the next daemon picks the flag up.
            if self.restarts.pending or self._auto_update_waits_for_merges():
                return
            with self._task_worker_lock:
                if self._stopping:
                    return
                if self._task_worker is not None and self._task_worker.is_alive():
                    return
                if self.restarts.busy_tasks():
                    return
                self._auto_update_running = True
            try:
                self._run_auto_update(pending)
            finally:
                self._auto_update_running = False
        except StaleDaemonEpoch:
            raise
        except Exception as error:  # noqa: BLE001 - polling must continue
            try:
                clear_update_pending(None, self.root)
            except Exception:  # noqa: BLE001 - reported below
                pass
            _record_system_event(
                "auto_update_failed",
                self.root,
                status="failed",
                details={"error": str(error)},
            )
            self._send_auto_update_alert(update_failed_alert((), f"{error}."))

    def _run_auto_update(self, pending: tuple[str, ...]) -> None:
        """The /update flow for merged reviews: update, doctor, restart if it passed."""

        _record_system_event(
            "auto_update_started",
            self.root,
            details={"reviews": list(pending)},
        )
        result = self._perform_update()
        if isinstance(result, str):
            clear_update_pending(pending, self.root)
            self._send_auto_update_alert(update_failed_alert(pending, result))
            return
        if result.doctor_failed_checks:
            clear_update_pending(pending, self.root)
            _record_system_event(
                "auto_update_doctor_failed",
                self.root,
                status="failed",
                details={"reviews": list(pending), "checks": list(result.doctor_failed_checks)},
            )
            self._send_auto_update_alert(
                doctor_failed_alert(
                    pending,
                    result.doctor_failed_checks,
                    result.previous_revision_id,
                )
            )
            return
        if not result.revision_id:
            clear_update_pending(pending, self.root)
            self._send_auto_update_alert(update_failed_alert(pending, result.message))
            return
        if not result.restart_required:
            # Already at the authoritative revision: nothing to restart into.
            clear_update_pending(pending, self.root)
            _record_system_event(
                "auto_update_current",
                self.root,
                details={"reviews": list(pending), "revision": result.revision_id},
            )
            return
        clear_update_pending(pending, self.root, restarted_into=result.revision_id)
        _record_system_event(
            "auto_update_restarting",
            self.root,
            details={"reviews": list(pending), "revision": result.revision_id},
        )
        # The shared deferred-restart path: never while a task is running.
        if not self.restarts.defer("auto update"):
            self.restarts.restart_now("auto update")

    def _send_auto_update_alert(self, message: str) -> None:
        chat_id = _allowed_conversation_id(self.client)
        if chat_id is None:
            return
        error = self._safe_send_message(chat_id, message)
        if error:
            _record_system_event(
                "auto_update_notification_failed",
                self.root,
                status="failed",
                details={"error": error, "message": message},
            )

    def _with_auto_update_note(self, message: str) -> str:
        """Name the new revision in the startup message after an automatic restart."""

        try:
            state = load_auto_update_state(self.root)
        except Exception:  # noqa: BLE001 - the startup message must still go out
            return message
        if not state.restarted_into:
            return message
        lines = message.split("\n")
        note = auto_restart_note(state.restarted_into, state.restarted_for)
        return "\n".join([lines[0], note, *lines[1:]])

    def _clear_auto_update_note(self) -> None:
        try:
            take_restart_note(self.root)
        except Exception:  # noqa: BLE001 - never block startup
            pass

    def _update_auto(self, chat_id: ConversationId, values: list[str]) -> str:
        command = f"{self.command_prefix}update auto"
        if not values:
            return (
                f"Auto-update after merge: {auto_update_status(self.root)}. "
                f"Change it with {command} on|off."
            )
        if len(values) != 1 or values[0].lower() not in {"on", "off"}:
            return f"Use {command} on|off, or {command} to show the setting."
        allowed_chat_id = _allowed_conversation_id(self.client)
        if allowed_chat_id is None or allowed_chat_id != chat_id:
            return (
                f"{self.display_name} will only change auto-update from her locked "
                f"{provider_label(self.channel_name)} conversation."
            )
        try:
            enabled = save_auto_update(values[0].lower() == "on", self.root)
            if not enabled:
                clear_update_pending(None, self.root)
        except (OSError, StateCorruptionError, ValueError) as error:
            return f"{self.display_name} could not save auto-update: {error}"
        _record_system_event(
            "auto_update_changed",
            self.root,
            details={"enabled": enabled},
        )
        if enabled:
            return (
                "Auto-update is on. After I land a PR into this repository because you "
                f"asked, I run {self.command_prefix}update once no task is running and "
                "restart only if doctor passes."
            )
        return (
            f"Auto-update is off. Run {self.command_prefix}update yourself after a merge."
        )

    def _perform_update(self) -> UpdateResult | str:
        """Update from the authoritative repository and run doctor; no restart.

        Shared by /update and the automatic update after a merge. Returns a
        refusal message instead of a result when the update may not run.
        """

        if not self._action_allowed():
            return self._action_lock_message()
        try:
            result = self.effect_fence.run_authorized(
                "vcs.update",
                ("vcs.inspect", "vcs.authoritative", "vcs.ancestry", "vcs.restore"),
                update_from_authoritative,
                self.root,
                repository=self.repository,
                application_name=self.presentation.resolved_display_name(
                    self.identity
                ),
            )
        except CapabilityAuthorizationError as error:
            return str(error)
        if result.direct_action_result:
            _record_direct_action(
                "update from authoritative repository",
                result.direct_action_result,
                self.root,
            )
        return result

    def _update(self) -> str:
        result = self._perform_update()
        if isinstance(result, str):
            return result
        # A manual update covers merges waiting for an automatic one.
        try:
            clear_update_pending(None, self.root)
        except (OSError, StateCorruptionError):
            pass
        if result.restart_required:
            waiting_for = self.restarts.defer("update")
            if waiting_for:
                # Never kill a running task: the new code is checked out and
                # doctor passed, so restart as soon as the queue is idle.
                return deferred_update_message(result.revision_id, waiting_for)
            self._restart_after_reply = True
        return result.message

    def _restart_from_chat(self, argument: str = "") -> str:
        if _allowed_conversation_id(self.client) is None:
            label = provider_label(self.channel_name)
            return "\n".join(
                [
                    f"{self.display_name} will not restart from {label} unless it is locked to one conversation.",
                    self._action_lock_message(),
                ]
            )
        mode = RESTART_MODES.get(argument.strip().lower())
        if mode is None:
            return restart_usage(self.command_prefix)
        if mode == "cancel":
            if self.restarts.cancel():
                return f"{self.display_name} will not restart after the running task."
            return f"{self.display_name} has no restart waiting for a task."
        busy = self.restarts.busy_tasks()
        if busy and mode == "wait":
            waiting_for = self.restarts.defer("restart")
            if waiting_for:
                return deferred_restart_message(self.display_name, waiting_for)
        self._restart_after_reply = True
        if busy and mode == "force":
            return forced_restart_message(self.display_name, busy)
        return "\n".join(
            [
                f"{self.display_name} is restarting.",
                "Daemon mode will restart after this reply is delivered.",
            ]
        )

    def _restart_blocking_tasks(self) -> tuple[int, ...]:
        """Tasks a restart would interrupt: the running task and live direct workers."""

        task_ids: list[int] = []
        running = self.workflow.inspect().running
        if running is not None:
            task_ids.append(running.id)
        current = threading.current_thread()
        for task_id, worker in tuple(self._direct_workers.items()):
            if worker is current or not worker.is_alive() or task_id in task_ids:
                continue
            task_ids.append(task_id)
        return tuple(task_ids)

    def _resume_tasks_interrupted_by_restart(
        self,
        recovered: TaskJob | None,
    ) -> tuple[TaskJob, ...]:
        """Resume tasks a restart interrupted, through the same pause/resume path.

        A task paused during a graceful shutdown is already paused. A task whose
        worker died with the daemon (crash or kill) comes back from recovery as
        pending; it is paused first so both cases resume the same way.
        """

        if (
            recovered is not None
            and recovered.status == "pending"
            and recovered.failure_code == "worker_interrupted"
        ):
            self.workflow.pause(
                recovered.id,
                result=restart_pause_message(recovered.id),
                event_actor="system",
                trigger=DAEMON_RESTART_PAUSE_TRIGGER,
            )
        interrupted = [
            job
            for job in self.workflow.inspect().paused
            if job.pause_trigger == DAEMON_RESTART_PAUSE_TRIGGER
        ]
        resumed: list[TaskJob] = []
        # Each resume moves the task to the front; go backwards to keep order.
        for job in reversed(interrupted):
            resumed[:0] = self.workflow.resume(
                task_id=job.id,
                event_actor="system",
                trigger=RESTARTED_RESUME_TRIGGER,
            )
        return tuple(resumed)

    def _announce_restart_resumed_tasks(self) -> None:
        resumed, self._restart_resumed_tasks = self._restart_resumed_tasks, ()
        if not resumed:
            return
        by_chat: dict[ConversationId, list[TaskJob]] = {}
        for job in resumed:
            by_chat.setdefault(job.chat_id, []).append(job)
        for chat_id, jobs in by_chat.items():
            self._safe_send_message(
                chat_id,
                restart_resumed_notice(jobs),
                notification_key=(
                    f"daemon:{self.daemon_epoch.generation}:restart-resumed:"
                    + ",".join(str(job.id) for job in jobs)
                ),
                thread_id=jobs[0].thread_id,
            )
        self._continue_resumed_tasks(
            resumed,
            latest_update="Resumed after the restart.",
        )


def _record_direct_action(message: str, result: str, root: Path) -> None:
    try:
        log_system_event(
            "direct_action",
            root=root,
            details={
                "request": _summarize_for_log(message),
                "result": _summarize_for_log(result),
            },
        )
        ensure_long_term_memory(root)
    except OSError:
        return


def _summarize_for_log(text: str, limit: int = 2000) -> str:
    return summarize_for_log(text, limit)
