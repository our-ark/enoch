"""Inheritance methods of EnochApplication: /ancestors, /inherit and its worker.

EnochApplication inherits these methods from InheritanceMixin. The lineage
resolution, parent inbox, assessment queue and adoption code lives in the
enoch.lineage package. enoch.app.core imports this module, so this module must
not import enoch.app.core.
"""

from __future__ import annotations

from pathlib import Path
import threading

from enoch.app.epoch import (
    StaleDaemonEpoch,
    require_current_daemon_epoch,
)
from enoch.lineage.core import (
    ASSESSMENT_ASSESSED,
    ASSESSMENT_FAILED,
    find_parent_inbox_candidate,
    format_inheritance_scan_queued,
    format_lineage_assessment_complete,
    format_parent_inherit_report,
    LineageError,
    STATUS_ADOPTED,
    STATUS_LINKED,
    lineage_adaptation_request,
    lineage_candidate_context,
    link_inbox_candidate,
    load_inbox_candidates,
    load_lineage_inbox_report,
    refresh_lineage_inbox,
    resolve_lineage,
)
from enoch.lineage.assessment import (
    LineageAssessmentProgress,
    assess_lineage_inbox,
    lineage_assessment_candidates,
)
from enoch.lineage.assessment_queue import (
    LineageAssessmentJob,
    claim_lineage_assessment,
    complete_lineage_assessment,
    enqueue_lineage_assessment,
    fail_lineage_assessment,
    load_lineage_assessment_queue,
)
from enoch.lineage.lifecycle import (
    lineage_context_source,
    reconcile_lineage_adoptions,
)
from enoch.commands import (
    inherit_command,
    lineage_command,
)
from enoch.app.execution_context import (
    event_idempotency_key as _event_idempotency_key,
)


class InheritanceMixin:
    def _ancestors(self, chat_id: int, text: str) -> str:
        return lineage_command(
            text,
            self.root,
            command_name="ancestors",
            resolve_lineage_fn=resolve_lineage,
        )

    def _inherit(self, chat_id: int, text: str) -> str:
        parts = text.split(maxsplit=2)
        subcommand = parts[1].lower() if len(parts) >= 2 else ""
        argument = parts[2].strip() if len(parts) >= 3 else ""
        if subcommand != "inbox":
            self._reconcile_lineage_adoptions()
        if not subcommand:
            return self._scan_and_queue_lineage_assessment(chat_id)
        if subcommand not in {"inbox", "inspect", "ignore"}:
            return self._adopt_lineage_candidate(chat_id, subcommand)
        reply = inherit_command(
            text,
            self.root,
            command_name="inherit",
        )
        if subcommand == "inspect":
            candidate = find_parent_inbox_candidate(argument, self.root)
            if candidate is not None:
                self._queue_session_sync(chat_id, lineage_candidate_context(candidate))
        return reply

    def _scan_and_queue_lineage_assessment(self, chat_id: int) -> str:
        try:
            active = load_lineage_assessment_queue(self.root).current
            if active is not None:
                return "\n".join(
                    [
                        (
                            "Inheritance assessment is already "
                            f"{active.status} for {active.total_count} change(s)."
                        ),
                        "No additional scan was started.",
                        "Use /inherit inbox to view the stored inbox while it runs.",
                    ]
                )
            report = refresh_lineage_inbox(self.root, scope="parent")
            candidates = lineage_assessment_candidates(report, self.root)
            if not candidates:
                return format_parent_inherit_report(report)
            job, created = enqueue_lineage_assessment(
                chat_id,
                tuple(candidate.id for candidate in candidates),
                self.root,
                new_count=report.new_count,
            )
        except (LineageError, OSError, RuntimeError, ValueError) as error:
            return f"{self.display_name} could not scan the inheritance inbox: {error}"
        if not created:
            return (
                f"Inheritance assessment is already {job.status}. "
                "Use /inherit inbox to view the stored inbox."
            )
        return format_inheritance_scan_queued(report, job.total_count)

    def _maybe_start_lineage_worker(self) -> None:
        if self._stopping:
            return
        with self._lineage_worker_lock:
            if self._lineage_worker is not None and self._lineage_worker.is_alive():
                return
            job = claim_lineage_assessment(
                self.daemon_epoch.token,
                self.root,
            )
            if job is None:
                return
            worker = threading.Thread(
                target=self._run_lineage_assessment_worker,
                args=(job,),
                name=f"enoch-lineage-assessment-{job.id[-8:]}",
                daemon=True,
            )
            self._lineage_worker = worker
            worker.start()

    def _run_lineage_assessment_worker(
        self,
        job: LineageAssessmentJob,
    ) -> None:
        try:
            report = load_lineage_inbox_report(self.root, scope="parent")
            assess_lineage_inbox(
                report,
                self.root,
                generator=lambda prompt: self._respond_isolated_evidence_turn(
                    job.conversation_id,
                    prompt,
                    phase="lineage-assessment",
                ),
                mission=self.identity.mission,
                candidate_ids=job.candidate_ids,
                progress_callback=lambda progress: self._lineage_assessment_progress(
                    job,
                    progress,
                ),
                guard=lambda: require_current_daemon_epoch(
                    self.daemon_epoch,
                    self.root,
                ),
            )
            require_current_daemon_epoch(self.daemon_epoch, self.root)
            assessed_count, failed_count = self._lineage_assessment_counts(job)
            final_report = load_lineage_inbox_report(self.root, scope="parent")
            self._safe_send_message(
                job.conversation_id,
                format_lineage_assessment_complete(
                    final_report.candidates,
                    assessed_count=assessed_count,
                    failed_count=failed_count,
                ),
                notification_key=f"lineage-assessment:{job.id}:final",
            )
            complete_lineage_assessment(
                job.id,
                self.root,
                owner_epoch=job.owner_epoch,
                assessed_count=assessed_count,
                failed_count=failed_count,
            )
        except StaleDaemonEpoch:
            return
        except Exception as error:
            failed = fail_lineage_assessment(
                job.id,
                str(error),
                self.root,
                owner_epoch=job.owner_epoch,
            )
            if failed is not None:
                self._safe_send_message(
                    job.conversation_id,
                    "\n".join(
                        [
                            "Inheritance assessment stopped.",
                            f"Failure: {' '.join(str(error).split())[:1000]}",
                            "The inbox was preserved. Run /inherit to retry.",
                        ]
                    ),
                    notification_key=f"lineage-assessment:{job.id}:failed",
                )
        finally:
            with self._lineage_worker_lock:
                if self._lineage_worker is threading.current_thread():
                    self._lineage_worker = None

    def _lineage_assessment_progress(
        self,
        job: LineageAssessmentJob,
        progress: LineageAssessmentProgress,
    ) -> None:
        if progress.processed_count >= progress.total_count:
            return
        stride = max(1, (progress.batch_count + 3) // 4)
        if progress.batch_index != 1 and progress.batch_index % stride:
            return
        require_current_daemon_epoch(self.daemon_epoch, self.root)
        assessed_count, failed_count = self._lineage_assessment_counts(job)
        processed = min(job.total_count, assessed_count + failed_count)
        self._safe_send_message(
            job.conversation_id,
            "\n".join(
                [
                    "Inheritance assessment progress",
                    f"Processed: {processed}/{job.total_count}",
                    f"Assessed: {assessed_count}",
                    f"Failed: {failed_count}",
                    f"{self.display_name} remains available for other messages.",
                ]
            ),
            notification_key=(
                f"lineage-assessment:{job.id}:progress:{processed}"
            ),
        )

    def _lineage_assessment_counts(
        self,
        job: LineageAssessmentJob,
    ) -> tuple[int, int]:
        selected = set(job.candidate_ids)
        candidates = (
            candidate
            for candidate in load_inbox_candidates(
                self.root,
                include_inactive=True,
            )
            if candidate.id in selected
        )
        assessed_count = 0
        failed_count = 0
        for candidate in candidates:
            if candidate.assessment_status == ASSESSMENT_ASSESSED:
                assessed_count += 1
            elif candidate.assessment_status == ASSESSMENT_FAILED:
                failed_count += 1
        return assessed_count, failed_count

    def _adopt_lineage_candidate(self, chat_id: int, candidate_id: str) -> str:
        if not candidate_id:
            return "Use /inherit <change_id>."
        candidate = _find_lineage_adopt_candidate(candidate_id, self.root)
        if candidate is None:
            return f"{self.display_name} could not find direct-parent change {candidate_id}. Run /inherit first."
        if candidate.status == STATUS_ADOPTED:
            return (
                f"Direct-parent change {candidate.id} is already adopted"
                + (
                    f" at revision {candidate.adopted_revision}."
                    if candidate.adopted_revision
                    else "."
                )
            )
        if candidate.status == STATUS_LINKED:
            return (
                f"Direct-parent change {candidate.id} is already linked to "
                f"task #{candidate.linked_task_id}."
            )
        if candidate.assessment_status != ASSESSMENT_ASSESSED:
            return (
                f"Direct-parent change {candidate.id} has not been assessed successfully. "
                "Run /inherit to let Codex assess or retry it first."
            )
        if not self._action_allowed():
            return self._action_lock_message()
        try:
            job = self.workflow.enqueue(
                chat_id,
                lineage_adaptation_request(candidate),
                context=lineage_candidate_context(candidate),
                context_source=lineage_context_source(candidate.id),
                source="inheritance",
                initiated_by="human",
                event_actor="human",
                trigger="/inherit",
                idempotency_key=_event_idempotency_key(
                    f"inherit:{candidate.id}"
                ),
                **self._profile_task_options(),
            )
        except (OSError, RuntimeError, ValueError):
            return f"{self.display_name} could not queue inheritance task for {candidate.id}."
        try:
            link_inbox_candidate(
                candidate.id,
                job.id,
                self.root,
            )
        except LineageError as error:
            self.workflow.cancel(
                job.id,
                result=f"Could not link lineage change: {error}",
                event_actor="system",
                trigger="lineage-link-failed",
            )
            return f"{self.display_name} could not link {candidate.id} to its task: {error}"
        return (
            f"Queued task #{job.id} to adapt direct-parent change {candidate.id} "
            "through the standard worktree, validation, commit, push, and PR workflow."
        )

    def _reconcile_lineage_adoptions(self) -> None:
        status = self.workflow.inspect()
        tasks = tuple(
            job
            for job in (
                status.running,
                *status.pending,
                *status.paused,
                *status.awaiting,
                *status.history,
            )
            if job is not None
        )
        reconcile_lineage_adoptions(
            self.root,
            tasks,
            review=self.review,
        )


def _find_lineage_adopt_candidate(candidate_id: str, root: Path):
    return find_parent_inbox_candidate(candidate_id, root)
