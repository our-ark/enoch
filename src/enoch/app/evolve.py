"""Evolve methods of EnochApplication: /evolve, evidence scans and scheduled checks.

EnochApplication inherits these methods from EvolveMixin. The evolution state,
evidence and curation code lives in the enoch.evolution package. enoch.app.core
imports this module, so this module must not import enoch.app.core.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone

from enoch.channel import provider_label
from enoch.cron import parse_cron_interval
from enoch.embedding import EmbeddingConversationDenied, EvolveCommandResult
from enoch.evolution.sources.brainstorming import (
    BrainstormError,
    parse_brainstorm_response,
    prepare_brainstorm_request,
)
from enoch.evolution.core import (
    MODE_AUTO_EVOLVE,
    MODE_DISABLED,
    BrainstormCreation,
    EvidenceCandidateCreation,
    EvolveCandidate,
    EvolveProposal,
    acknowledge_evolve_schedule,
    approve_evolve_candidate,
    claim_due_evolve_schedule,
    claim_scheduled_brainstorm,
    create_brainstorm_candidates,
    disable_evolve_schedule,
    evolve_report,
    get_evolve_candidate,
    load_evolve_candidates,
    load_evolve_state,
    propose_evolve,
    remove_evolve_candidate,
    set_evolve_cron_schedule,
    set_evolve_daily_schedule,
    set_evolve_schedule,
    set_evolve_mode,
    set_evolve_theme,
    synthesize_evolve_candidates_from_evidence,
)
from enoch.evolution.evidence import (
    EVIDENCE_SOURCES,
    SCAN_FAILURE_NOTICE_COUNT,
    THRESHOLD_SCAN_BACKOFF,
    EvidenceError,
    EvidenceScanFailures,
    EvidenceScanResult,
    evidence_scan_failures,
    save_evidence_batch_size,
    scan_evidence,
    threshold_scan_backoff,
)
from enoch.evolution.curation import (
    REMOVE_CLASSIFICATIONS,
    curation_evidence_refs,
    latest_remove_suggestion,
    recent_completion_evidence,
)
from enoch.evolution.events import (
    EvolveEvent,
    close_open_proposals,
    latest_open_proposal_id,
    linked_proposal_id,
    load_evolve_events,
    record_evolve_event,
)
from enoch.memory.paths import clean_text, now as current_time
from enoch.providers.contracts import AgentRuntimeError, ConversationId
from enoch.providers.authorization import CapabilityAuthorizationError
from enoch.skills import SkillsError, load_agent_skills
from enoch.tasks.queue import TaskJob
from enoch.app.activity import record_system_event as _record_system_event
from enoch.app.auto_update import LandedReview
from enoch.app.epoch import StaleDaemonEpoch
from enoch.app.execution_context import event_idempotency_key as _event_idempotency_key
from enoch.app.parsing import unquote_schedule_text as _unquote_schedule_text
from enoch.app.presentation import evolve_usage as _evolve_usage
from enoch.app.reviews import _allowed_conversation_id
from enoch.app.reporting import (
    _evolve_check_reason,
    _evolve_skip_reason,
    _format_evolve_candidate,
    _format_evolve_candidates,
    _format_evolve_config,
    _format_evidence_report,
    _format_evidence_scan_results,
    _format_evolve_proposal,
    _format_evolve_report,
    _format_evolve_theme,
)


class EvolveMixin:
    """Evolve methods of EnochApplication."""

    def handle_evolve_command(
        self, conversation_id: ConversationId, argument: str = "",
    ) -> EvolveCommandResult:
        """Handle arguments after /evolve; the host delivers the returned reply."""

        self.effect_fence.require_current()
        if not self._chat_allowed(conversation_id):
            raise EmbeddingConversationDenied("Conversation is not allowed by the chat provider.")
        if not isinstance(argument, str):
            raise TypeError("argument must be a string containing the arguments after /evolve.")
        try:
            return EvolveCommandResult(conversation_id, self._evolve(conversation_id, argument))
        finally:
            # Handlers may translate runtime errors into replies; never hide takeover.
            self.effect_fence.require_current()

    def _evolve(self, chat_id: int, argument: str) -> str:
        parts = argument.strip().split(maxsplit=1)
        if not parts:
            return _format_evolve_report(evolve_report(self.root, refresh=False))
        subcommand = parts[0].lower()
        rest = parts[1] if len(parts) > 1 else ""
        if subcommand == "evidence":
            try:
                source = _evidence_source_selection(rest)
            except ValueError as error:
                return str(error)
            return _format_evidence_report(self.root, source=source)
        if subcommand == "scan":
            state = load_evolve_state(self.root)
            if state.mode == MODE_DISABLED:
                return (
                    "Evolve is disabled. Enable it with "
                    "/evolve config mode co-evolve before scanning."
                )
            try:
                source = _evidence_source_selection(rest)
            except ValueError as error:
                return str(error)
            results = self._scan_evidence_sources(
                chat_id,
                source=source,
                force=True,
                drain=True,
                reason="/evolve scan",
            )
            return _format_evidence_scan_results(results)
        if subcommand == "candidates":
            report = evolve_report(self.root, refresh=False)
            normalized_rest = rest.strip().lower()
            if normalized_rest not in {"", "all"}:
                return "Use /evolve candidates [all]."
            candidates = (
                load_evolve_candidates(
                    self.root,
                    include_inactive=True,
                    theme=report.state.theme,
                )
                if normalized_rest == "all"
                else report.candidates
            )
            return _format_evolve_candidates(
                candidates,
                include_inactive=normalized_rest == "all",
            )
        if subcommand == "propose":
            if rest.strip():
                return "Use /evolve propose."
            return _format_evolve_proposal(
                self._propose_evolve(chat_id, trigger="evolve-propose"),
                display_name=self.display_name,
            )
        if subcommand == "config":
            return self._evolve_config(rest)
        if subcommand == "brainstorm":
            state = load_evolve_state(self.root)
            if state.mode == MODE_DISABLED:
                return "Enable co-evolve or auto-evolve mode before brainstorming."
            theme = rest.strip() or state.theme
            if not theme:
                return (
                    "Set a theme with /evolve config theme <text>, or use "
                    "/evolve brainstorm <theme>."
                )
            if rest.strip():
                state = set_evolve_theme(theme, self.root)
            try:
                creation = self._generate_brainstorm_candidates(
                    chat_id,
                    theme,
                )
            except (
                AgentRuntimeError,
                BrainstormError,
                CapabilityAuthorizationError,
                OSError,
                RuntimeError,
                SkillsError,
                TypeError,
                ValueError,
            ) as error:
                return f"{self.display_name} could not brainstorm evolution candidates: {error}"
            report = evolve_report(self.root, refresh=False)
            if not creation.created:
                if creation.existing:
                    result = (
                        "Brainstorming found only candidate(s) that already exist: "
                        + ", ".join(candidate.id for candidate in creation.existing)
                        + "."
                    )
                else:
                    result = (
                        "Brainstorming found no sufficiently novel bounded "
                        "candidate for this theme."
                    )
            else:
                result = (
                    f"Created {len(creation.created)} theme-guided "
                    "brainstorming candidate(s)."
                )
                if creation.existing:
                    result += (
                        f" Skipped {len(creation.existing)} existing candidate(s)."
                    )
            return result + "\n\n" + _format_evolve_report(report)
        if subcommand == "remove":
            if not rest.strip():
                return "Use /evolve remove <id> [reason] to remove a self-evolution candidate."
            remove_parts = rest.strip().split(maxsplit=1)
            remove_reason = remove_parts[1] if len(remove_parts) > 1 else "human-requested-removal"
            removal_classification = ""
            removal_curation_id = ""
            removal_evidence_refs: tuple[str, ...] = ()
            reason_parts = remove_reason.split(maxsplit=1)
            requested_classification = reason_parts[0].lower()
            if requested_classification in REMOVE_CLASSIFICATIONS:
                removal_classification = requested_classification
                recorded = latest_remove_suggestion(
                    remove_parts[0],
                    self.root,
                    classification=requested_classification,
                )
                if recorded is not None:
                    curation, suggestion = recorded
                    removal_curation_id = curation.id
                    removal_evidence_refs = suggestion.evidence_refs
                    remove_reason = (
                        reason_parts[1]
                        if len(reason_parts) > 1
                        else suggestion.reason
                    )
            state = evolve_report(self.root).state
            try:
                candidate = remove_evolve_candidate(
                    remove_parts[0],
                    self.root,
                    theme=state.theme,
                    reason=remove_reason,
                    classification=removal_classification,
                    curation_id=removal_curation_id,
                    evidence_refs=removal_evidence_refs,
                )
            except ValueError as error:
                return str(error)
            return "Removed evolve candidate.\n\n" + "\n".join(_format_evolve_candidate(candidate))
        if subcommand == "approve":
            if not rest.strip():
                return "Use /evolve approve <id> to approve and queue a self-evolution candidate."
            return self._evolve_approve(rest)
        return _evolve_usage()

    def _evolve_config(self, argument: str) -> str:
        parts = argument.strip().split(maxsplit=1)
        if not parts:
            return _format_evolve_config(
                evolve_report(self.root, refresh=False)
            )
        setting = parts[0].lower()
        value = parts[1].strip() if len(parts) > 1 else ""
        if setting == "mode":
            if not value:
                return (
                    "Use /evolve config mode <disabled|co-evolve|auto-evolve>."
                )
            try:
                set_evolve_mode(value, self.root)
            except ValueError as error:
                return str(error)
        elif setting == "theme":
            if not value:
                return _format_evolve_theme(load_evolve_state(self.root))
            set_evolve_theme(value, self.root)
        elif setting in {"feedback-batch", "experience-batch"}:
            if not value:
                return f"Use /evolve config {setting} <1-100>."
            try:
                save_evidence_batch_size(
                    setting.removesuffix("-batch"),
                    value,
                    self.root,
                )
            except (TypeError, ValueError) as error:
                return str(error)
        elif setting == "schedule":
            if not value:
                return _format_evolve_config(
                    evolve_report(self.root, refresh=False)
                )
            return self._evolve_schedule(value)
        else:
            return (
                "Use /evolve config "
                "<mode|theme|feedback-batch|experience-batch|schedule> <value>."
            )
        return _format_evolve_config(
            evolve_report(self.root, refresh=False)
        )

    def _generate_brainstorm_candidates(
        self,
        chat_id: int,
        theme: str,
    ) -> BrainstormCreation:
        skills = load_agent_skills(root=self.root)
        candidates = load_evolve_candidates(
            self.root,
            include_inactive=True,
            theme=theme,
        )
        candidate_context = tuple(
            {
                "id": candidate.id,
                "source": candidate.source,
                "status": candidate.status,
                "title": candidate.title,
                "proposed_change": candidate.proposed_change,
                "theme": candidate.source_theme,
                "provenance": {
                    "source_task_id": candidate.source_task_id,
                },
            }
            for candidate in candidates[:30]
        )
        completed_work = recent_completion_evidence(
            candidate_context,
            self.root,
            authoritative_repository=self._authoritative_repository(),
        )
        request = prepare_brainstorm_request(
            theme,
            self.identity.mission,
            current_skills=(
                {
                    "name": skill.name,
                    "version": skill.version,
                    "summary": skill.summary or skill.description,
                }
                for skill in skills.skills
            ),
            existing_candidates=candidate_context,
            recent_completed_work=completed_work,
        )
        response = self._respond_isolated_evidence_turn(
            chat_id,
            request.prompt,
            phase="brainstorming",
        )
        drafts = parse_brainstorm_response(
            response,
            limit=request.limit,
        )
        return create_brainstorm_candidates(
            drafts,
            self.root,
            theme=request.theme,
            context_hash=request.context_hash,
            body_revision=self._candidate_body_revision(),
        )

    def _candidate_body_revision(self) -> str:
        """The authoritative main commit new candidates are written against.

        Read from the repository provider's authoritative base without a
        fetch: the cached ref /version also reports, which task starts and
        updates refresh. Empty when unknown; that never blocks evolve.
        """

        try:
            return clean_text(self.repository.authoritative_base(self.root).revision.id)
        except StaleDaemonEpoch:
            raise
        except Exception:  # noqa: BLE001 - an unknown revision is recorded as unknown
            return ""

    def _propose_evolve(self, chat_id: int, *, trigger: str) -> EvolveProposal:
        scan_results: tuple[EvidenceScanResult, ...] = ()
        evidence_candidates = EvidenceCandidateCreation()
        synthesis_error = ""
        brainstorm_status = ""
        brainstorm_created = 0
        brainstorm_existing = 0
        brainstorm_error = ""
        body_revision = self._candidate_body_revision()
        if load_evolve_state(self.root).mode != MODE_DISABLED:
            scan_results = self._scan_evidence_sources(
                chat_id,
                source="all",
                force=True,
                drain=True,
                reason=(
                    "evolve-scheduler"
                    if trigger == "evolve-scheduler"
                    else "/evolve propose"
                ),
            )
            try:
                evidence_candidates = synthesize_evolve_candidates_from_evidence(
                    self.root,
                    mission=self.identity.mission,
                    generator=lambda prompt: self._respond_isolated_evidence_turn(
                        chat_id,
                        prompt,
                        phase="candidate-synthesis",
                    ),
                    body_revision=body_revision,
                )
            except (
                AgentRuntimeError,
                CapabilityAuthorizationError,
                EvidenceError,
                OSError,
                RuntimeError,
                TimeoutError,
                TypeError,
                ValueError,
            ) as error:
                synthesis_error = clean_text(str(error)) or error.__class__.__name__
        if trigger == "evolve-scheduler":
            scheduled_state = load_evolve_state(self.root)
            available = evolve_report(self.root).candidates
            if scheduled_state.mode != MODE_AUTO_EVOLVE:
                brainstorm_status = "explicit-only"
            elif available:
                brainstorm_status = "not-needed"
            elif not scheduled_state.theme:
                brainstorm_status = "theme-not-set"
            elif not claim_scheduled_brainstorm(
                scheduled_state.theme,
                self.root,
            ):
                brainstorm_status = "cooldown"
            else:
                try:
                    creation = self._generate_brainstorm_candidates(
                        chat_id,
                        scheduled_state.theme,
                    )
                    brainstorm_created = len(creation.created)
                    brainstorm_existing = len(creation.existing)
                    if creation.created:
                        brainstorm_status = "created"
                    elif creation.existing:
                        brainstorm_status = "existing"
                    else:
                        brainstorm_status = "no-ideas"
                except (
                    AgentRuntimeError,
                    BrainstormError,
                    CapabilityAuthorizationError,
                    OSError,
                    RuntimeError,
                    SkillsError,
                    TypeError,
                    ValueError,
                ) as error:
                    brainstorm_status = "failed"
                    brainstorm_error = (
                        clean_text(str(error)) or error.__class__.__name__
                    )
        proposal = propose_evolve(
            self.root,
            mission=self.identity.mission,
            curator=lambda prompt: self._respond_isolated_evidence_turn(
                chat_id,
                prompt,
                phase="candidate-curation",
            ),
            # Tasks whose PRs landed here count as authoritative evidence.
            authoritative_repository=self._authoritative_repository(),
            body_revision=body_revision,
        )
        proposal = replace(
            proposal,
            evidence_scan_results=scan_results,
            evidence_candidates_added=len(evidence_candidates.created),
            evidence_candidates_dropped=len(evidence_candidates.dropped),
            evidence_synthesis_error=synthesis_error,
            scheduled_brainstorm_status=brainstorm_status,
            scheduled_brainstorm_created=brainstorm_created,
            scheduled_brainstorm_existing=brainstorm_existing,
            scheduled_brainstorm_error=brainstorm_error,
        )
        event_actor = "system" if trigger == "evolve-scheduler" else "human"
        event_trigger = (
            "evolve-scheduler"
            if event_actor == "system"
            else "/evolve propose"
        )
        self._record_evolve_event(
            "checked",
            event_actor=event_actor,
            trigger=event_trigger,
            proposal=proposal,
            reason=_evolve_check_reason(proposal),
        )
        if proposal.report.state.mode == MODE_DISABLED:
            self._record_evolve_event(
                "skipped",
                event_actor=event_actor,
                trigger=event_trigger,
                proposal=proposal,
                reason="mode-disabled",
            )
        elif proposal.top_candidate is None:
            self._record_evolve_event(
                "skipped",
                event_actor=event_actor,
                trigger=event_trigger,
                proposal=proposal,
                reason=_evolve_skip_reason(proposal),
            )
        else:
            close_open_proposals(
                self.root,
                event_actor=event_actor,
                trigger=event_trigger,
                reason="superseded-by-new-proposal",
            )
            proposed_event = self._record_evolve_event(
                "proposed",
                event_actor=event_actor,
                trigger=event_trigger,
                proposal=proposal,
                candidate=proposal.top_candidate,
            )
            if proposed_event is not None:
                proposal = replace(proposal, proposal_id=proposed_event.proposal_id)
        return proposal

    def _record_evolve_event(
        self,
        event: str,
        *,
        event_actor: str,
        trigger: str,
        proposal: EvolveProposal | None = None,
        candidate: EvolveCandidate | None = None,
        task_id: int | None = None,
        approval_actor: str = "",
        retry_of_task_id: int | None = None,
        reason: str = "",
        proposal_id: str = "",
    ) -> EvolveEvent | None:
        state = proposal.report.state if proposal is not None else load_evolve_state(self.root)
        try:
            return record_evolve_event(
                event,
                self.root,
                event_actor=event_actor,
                trigger=trigger,
                mode=state.mode,
                theme=state.theme,
                candidate=candidate,
                task_id=task_id,
                approval_actor=approval_actor,
                retry_of_task_id=retry_of_task_id,
                reason=reason,
                proposal_id=proposal_id or (proposal.proposal_id if proposal is not None else ""),
                curation_id=(proposal.curation.id if proposal is not None and proposal.curation else ""),
                recommendation_kind=(
                    proposal.curation.status if proposal is not None and proposal.curation else ""
                ),
                evidence_refs=(
                    curation_evidence_refs(proposal.curation)
                    if proposal is not None
                    else ()
                ),
            )
        except (OSError, ValueError):
            return None

    def _evolve_approve(self, candidate_id: str) -> str:
        chat_id = _allowed_conversation_id(self.client)
        if chat_id is None:
            return f"{self.display_name} needs a locked {provider_label(self.channel_name)} conversation before approving evolve work."
        state = evolve_report(self.root).state
        try:
            candidate = get_evolve_candidate(candidate_id, self.root, theme=state.theme)
        except ValueError as error:
            return str(error)
        if candidate.status != "candidate":
            return f"Evolve candidate {candidate.id} cannot be approved from status {candidate.status}."
        proposal_id = latest_open_proposal_id(candidate.id, self.root)
        self._record_evolve_event(
            "selected",
            event_actor="human",
            trigger="/evolve approve",
            candidate=candidate,
            approval_actor="human",
            proposal_id=proposal_id,
        )
        try:
            job = self.workflow.enqueue(
                chat_id,
                _evolve_task_request(candidate, state.theme),
                context=_evolve_task_context(candidate),
                context_source="evolve-approve",
                source=candidate.source,
                initiated_by="human",
                event_actor="human",
                trigger="/evolve approve",
                candidate_id=candidate.id,
                evidence_source=candidate.evidence_source or candidate.source,
                signal_actor=candidate.signal_actor,
                candidate_actor=candidate.candidate_actor,
                approval_actor="human",
                parent_candidate_id=candidate.parent_candidate_id,
                source_task_id=candidate.source_task_id,
                idempotency_key=_event_idempotency_key(
                    f"evolve-approve:{candidate.id}"
                ),
                **self._profile_task_options(),
            )
        except (OSError, ValueError):
            self._record_evolve_event(
                "skipped",
                event_actor="human",
                trigger="/evolve approve",
                candidate=candidate,
                reason="queue-failed",
                proposal_id=proposal_id,
            )
            return f"{self.display_name} could not approve and queue that evolve candidate."
        candidate = approve_evolve_candidate(
            candidate.id,
            self.root,
            theme=state.theme,
        )
        self._record_evolve_event(
            "queued",
            event_actor="human",
            trigger="/evolve approve",
            candidate=candidate,
            task_id=job.id,
            approval_actor="human",
            proposal_id=proposal_id,
        )
        return (
            f"Approved evolve candidate {candidate.id} and handed it off to "
            f"task #{job.id}.\n"
            f"Use /queue to follow it and /task retry {job.id} if it fails.\n\n"
            + "\n".join(_format_evolve_candidate(candidate))
        )

    def _record_evolve_promotion(self, landed: LandedReview) -> EvolveEvent | None:
        """Record ``promoted`` when a candidate's task review landed on the authoritative branch.

        Called after every merge Enoch performs. Each one is human-authorized
        (``landed.trigger``: an explicit merge request or the human's PR
        auto-merge policy), so the event actor is human. Reviews of tasks
        without a candidate are skipped: their landed review outcome already
        makes them authoritative completion evidence. Without the landed
        revision from the forge nothing is recorded. ``adopted`` is not
        recorded here. Never raises: the merge already happened.
        """

        try:
            if not landed.url or not self._lands_on_authoritative_branch(landed):
                return None
            task_id = self._task_for_review(landed.url)
            job = self.workflow.find(task_id) if task_id else None
            candidate_id = clean_text(job.candidate_id) if job is not None else ""
            if not candidate_id:
                return None
            details: dict[str, object] = {
                "task_id": task_id,
                "candidate_id": candidate_id,
                "review": landed.url,
                "trigger": landed.trigger,
            }
            if not landed.revision:
                _record_system_event(
                    "evolve_promotion_skipped",
                    self.root,
                    details={**details, "reason": "landed-revision-unknown"},
                )
                return None
            candidate = next(
                (
                    item
                    for item in load_evolve_candidates(self.root, include_inactive=True)
                    if item.id == candidate_id
                ),
                None,
            )
            if candidate is None:
                _record_system_event(
                    "evolve_promotion_skipped",
                    self.root,
                    details={**details, "reason": "candidate-not-found"},
                )
                return None
            if any(
                event.event == "promoted" and event.revision_id == landed.revision
                for event in load_evolve_events(self.root, task_id=task_id)
            ):
                return None
            branch = landed.base_branch or self._authoritative_branch_name()
            state = load_evolve_state(self.root)
            event = record_evolve_event(
                "promoted",
                self.root,
                event_actor="human",
                trigger=landed.trigger or "requested-merge",
                mode=state.mode,
                theme=state.theme,
                candidate=candidate,
                task_id=task_id,
                approval_actor="human",
                reason=f"{landed.label} landed on {branch}.",
                proposal_id=linked_proposal_id(
                    self.root,
                    candidate_id=candidate.id,
                    task_id=task_id,
                ),
                review_id=landed.url,
                review_urls=(landed.url,),
                # The forge landed the review on the authoritative branch, so
                # its landed revision is on that branch.
                revision_id=landed.revision,
                authoritative_revision_id=landed.revision,
                authoritative_name=branch,
                promoted_at=landed.landed_at or current_time(),
                recording_mode="realtime",
            )
        except StaleDaemonEpoch:
            raise
        except Exception as error:  # noqa: BLE001 - the merge already happened
            _record_system_event(
                "evolve_promotion_failed",
                self.root,
                status="failed",
                details={"review": landed.url, "error": str(error)},
            )
            return None
        _record_system_event(
            "evolve_promoted",
            self.root,
            details={**details, "revision": landed.revision, "event_id": event.id},
        )
        return event

    def _evolve_schedule(self, argument: str) -> str:
        text = _unquote_schedule_text(argument)
        if not text:
            return _format_evolve_report(evolve_report(self.root))
        parts = text.split(maxsplit=1)
        subcommand = parts[0].lower()
        rest = parts[1] if len(parts) > 1 else ""
        if subcommand in {"off", "disable", "disabled"}:
            disable_evolve_schedule(self.root)
            return _format_evolve_report(evolve_report(self.root))
        if subcommand == "once":
            return self._evolve_schedule_once(rest)
        if subcommand == "daily":
            if not rest.strip():
                return (
                    "Use /evolve config schedule daily HH:MM to run evolve "
                    "once per day at local time."
                )
            try:
                set_evolve_daily_schedule(rest, self.root)
            except ValueError as error:
                return str(error)
            return _format_evolve_report(evolve_report(self.root))
        if subcommand == "cron":
            if not rest.strip():
                return (
                    "Use /evolve config schedule cron '30 9 * * *' to run "
                    "evolve with a cron-style schedule."
                )
            try:
                set_evolve_cron_schedule(rest, self.root)
            except ValueError as error:
                return str(error)
            return _format_evolve_report(evolve_report(self.root))
        if subcommand != "every":
            return self._apply_evolve_schedule_text(text)
        if not rest.strip():
            return (
                "Use /evolve config schedule every <interval> to set the "
                "scheduler frequency."
            )
        try:
            interval_seconds = parse_cron_interval(rest)
            set_evolve_schedule(interval_seconds, self.root)
        except ValueError as error:
            interpreted = self._apply_evolve_schedule_text(text)
            if "could not understand" not in interpreted:
                return interpreted
            return str(error)
        return _format_evolve_report(evolve_report(self.root))

    def _evolve_schedule_once(self, argument: str) -> str:
        normalized = argument.strip().lower()
        if normalized in {"a day", "per day", "daily"}:
            set_evolve_schedule(24 * 60 * 60, self.root)
            return _format_evolve_report(evolve_report(self.root))
        prefix = "a day at "
        if normalized.startswith(prefix):
            daily_time = argument.strip()[len(prefix) :].strip()
            try:
                set_evolve_daily_schedule(daily_time, self.root)
            except ValueError as error:
                return str(error)
            return _format_evolve_report(evolve_report(self.root))
        return _evolve_usage()

    def _apply_evolve_schedule_text(self, text: str) -> str:
        normalized = text.strip().lower()
        if normalized in {"once a day", "once daily", "daily", "every day"}:
            set_evolve_schedule(24 * 60 * 60, self.root)
            return _format_evolve_report(evolve_report(self.root))
        for prefix in ("once a day at ", "daily at ", "every day at "):
            if normalized.startswith(prefix):
                daily_time = text.strip()[len(prefix) :].strip()
                try:
                    set_evolve_daily_schedule(daily_time, self.root)
                except ValueError as error:
                    return str(error)
                return _format_evolve_report(evolve_report(self.root))
        try:
            set_evolve_cron_schedule(text, self.root)
            return _format_evolve_report(evolve_report(self.root))
        except ValueError:
            pass
        try:
            interval_seconds = parse_cron_interval(text)
            set_evolve_schedule(interval_seconds, self.root)
            return _format_evolve_report(evolve_report(self.root))
        except ValueError:
            return f"{self.display_name} could not understand that schedule. Try once a day, once a day at 09:30, every 1d, or 30 9 * * *."

    def _scan_evidence_sources(
        self,
        chat_id: ConversationId,
        *,
        source: str,
        force: bool,
        drain: bool = False,
        reason: str,
    ) -> tuple[EvidenceScanResult, ...]:
        sources = (
            ("feedback", "experience")
            if source == "all"
            else (source,)
        )
        results: list[EvidenceScanResult] = []
        for evidence_source in sources:
            while True:
                result = scan_evidence(
                    evidence_source,
                    self.root,
                    generator=lambda prompt, selected=evidence_source: (
                        self._respond_isolated_evidence_turn(
                            chat_id,
                            prompt,
                            phase=f"{selected}-scan",
                        )
                    ),
                    force=force,
                    reason=reason,
                )
                results.append(result)
                if result.status == "failed":
                    self._notify_repeated_scan_failures(evidence_source)
                if (
                    not drain
                    or result.status != "completed"
                    or result.remaining <= 0
                ):
                    break
        return tuple(results)

    def _run_due_evidence_scans(self) -> tuple[EvidenceScanResult, ...]:
        """Threshold scans from the daemon loop; forced scans do not come here.

        Skipped entirely while agent runtime access is known to be unavailable.
        A source whose scans keep failing waits ``threshold_scan_backoff``
        after its last failure; a completed scan resets that.
        """

        if load_evolve_state(self.root).mode == MODE_DISABLED:
            return ()
        chat_id = _allowed_conversation_id(self.client)
        if chat_id is None:
            return ()
        if self._task_worker is not None and self._task_worker.is_alive():
            return ()
        if self._runtime_access_known_unavailable():
            return ()
        failures = evidence_scan_failures(self.root)
        now = _utc_now()
        results: list[EvidenceScanResult] = []
        for source in ("feedback", "experience"):
            retry_at = failures[source].retry_at
            if retry_at is not None and now < retry_at:
                continue
            results.extend(
                self._scan_evidence_sources(
                    chat_id,
                    source=source,
                    force=False,
                    reason="threshold",
                )
            )
        return tuple(results)

    def _runtime_access_known_unavailable(self) -> bool:
        """Whether tasks are paused until agent runtime access returns.

        enoch.runtime_access keeps a next check time exactly while such a
        pause cycle is open. Unknown state counts as available.
        """

        resumer = getattr(self, "runtime_access", None)
        try:
            return resumer is not None and resumer.next_check_at() is not None
        except StaleDaemonEpoch:
            raise
        except Exception:  # noqa: BLE001 - unreadable state must not stop the loop
            return False

    def _notify_repeated_scan_failures(self, source: str) -> None:
        """Tell the human once when scans of ``source`` failed several times in a row.

        Sent at the failure that makes the streak reach
        ``SCAN_FAILURE_NOTICE_COUNT``, so later retries of the same streak stay
        quiet, also after a restart; a completed scan starts a new streak.
        Never raises.
        """

        try:
            streak = evidence_scan_failures(self.root).get(source)
            if streak is None or streak.count != SCAN_FAILURE_NOTICE_COUNT:
                return
            chat_id = _allowed_conversation_id(self.client)
            if chat_id is None:
                return
            key = f"evolve-scan-failures:{source}:{streak.first_scan_id}"
            notified = self.__dict__.setdefault("_scan_failure_notices", set())
            if key in notified:
                return
            notified.add(key)
            error = self._safe_send_message(
                chat_id,
                _scan_failure_notice(streak),
                notification_key=key,
            )
        except StaleDaemonEpoch:
            raise
        except Exception as failure:  # noqa: BLE001 - scanning must continue
            error = str(failure) or failure.__class__.__name__
        _record_system_event(
            "evidence_scan_failure_notice",
            self.root,
            status="failed" if error else "ok",
            details={"source": source, **({"error": error} if error else {})},
        )

    def _run_due_evolve_schedule(self) -> TaskJob | None:
        claimed = claim_due_evolve_schedule(self.root)
        if claimed is None:
            return None
        chat_id = _allowed_conversation_id(self.client)
        if chat_id is None:
            self._record_evolve_event(
                "checked",
                event_actor="system",
                trigger="evolve-scheduler",
                reason="schedule-due",
            )
            self._record_evolve_event(
                "skipped",
                event_actor="system",
                trigger="evolve-scheduler",
                reason="chat-not-locked",
            )
            acknowledge_evolve_schedule(
                claimed.schedule_claim_id,
                self.root,
            )
            return None
        if claimed.mode == MODE_DISABLED:
            self._record_evolve_event(
                "checked",
                event_actor="system",
                trigger="evolve-scheduler",
                reason="schedule-due",
            )
            self._record_evolve_event(
                "skipped",
                event_actor="system",
                trigger="evolve-scheduler",
                reason="mode-disabled",
            )
            acknowledge_evolve_schedule(
                claimed.schedule_claim_id,
                self.root,
            )
            return None
        proposal = self._propose_evolve(chat_id, trigger="evolve-scheduler")
        if proposal.top_candidate is not None:
            self._record_evolve_event(
                "skipped",
                event_actor="system",
                trigger="evolve-scheduler",
                proposal=proposal,
                candidate=proposal.top_candidate,
                reason="awaiting-human-approval",
            )
        self._safe_send_message(
            chat_id,
            "Scheduled evolve check\n\n"
            + _format_evolve_proposal(proposal, display_name=self.display_name),
            notification_key=f"evolve-schedule:{claimed.schedule_claim_id}:report",
        )
        acknowledge_evolve_schedule(
            claimed.schedule_claim_id,
            self.root,
        )
        return None


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _scan_failure_notice(streak: EvidenceScanFailures) -> str:
    """The one notice for a source whose evidence scans keep failing."""

    error = clean_text(streak.last_error) or "unknown error"
    if len(error) > 300:
        error = error[:297].rstrip() + "..."
    return (
        f"⚠️ The {streak.source} evidence scan failed {streak.count} times in a row. "
        f"Last error: {error}\n"
        f"Automatic {streak.source} scans back off (next try in about "
        f"{_wait_text(threshold_scan_backoff(streak.count))}, then at most every "
        f"{_wait_text(THRESHOLD_SCAN_BACKOFF[-1])}) until one succeeds. "
        f"/evolve scan {streak.source} retries now."
    )


def _wait_text(delay: timedelta) -> str:
    minutes = max(1, round(delay.total_seconds() / 60))
    if minutes < 60:
        return f"{minutes} min"
    hours = minutes / 60
    return f"{hours:.0f} h" if hours >= 2 or minutes % 60 == 0 else f"{hours:.1f} h"


def _evidence_source_selection(value: str) -> str:
    source = value.strip().lower() or "all"
    if source not in {*EVIDENCE_SOURCES, "all"}:
        raise ValueError(
            "Evidence source must be feedback, experience, or all."
        )
    return source


def _evolve_task_request(candidate: EvolveCandidate, theme: str) -> str:
    lines = [
        f"Evolve candidate {candidate.id}: {candidate.title}",
        "",
        f"Evidence source: {candidate.evidence_source or candidate.source}",
        f"Signal actor: {candidate.signal_actor}",
        f"Candidate actor: {candidate.candidate_actor}",
        f"Evidence IDs: {', '.join(candidate.evidence_ids) or 'none'}",
        f"Evidence refs: {', '.join(candidate.evidence_refs) or 'none'}",
        f"Theme: {theme or 'not set'}",
        f"Source repository: {candidate.source_repository or 'none'}",
        f"Source revision: {candidate.source_revision or 'none'}",
        f"Source path: {candidate.source_path or 'none'}",
        f"Source version: {candidate.source_version or 'none'}",
        f"Source content hash: {candidate.source_content_hash or 'none'}",
        f"Source URL: {candidate.source_url or 'none'}",
        f"Source theme: {candidate.source_theme or 'none'}",
        f"Source context hash: {candidate.source_context_hash or 'none'}",
        f"Source created at: {candidate.source_created_at or 'none'}",
        f"Body revision when written: {candidate.body_revision or 'unknown'}",
        f"Proposed change: {candidate.proposed_change}",
        f"Expected benefit: {candidate.expected_benefit}",
        f"Risk: {candidate.risk}",
        f"Test plan: {candidate.test_plan}",
        "",
        "The candidate was written against that body revision of main. If the code "
        "it describes has changed since, check that the change still applies first.",
        "Keep the change small, reversible, and covered by focused tests. "
        "When implementation is complete and tests pass, open a ready-for-review PR for human review; do not merge it.",
        "The worker task context contains an Evolution provenance section. "
        "Include that section verbatim in the pull request body.",
    ]
    return "\n".join(lines)


def _evolve_task_context(candidate: EvolveCandidate) -> str:
    return "\n".join(
        [
            "Evolve candidate context:",
            f"ID: {candidate.id}",
            f"Evidence source: {candidate.evidence_source or candidate.source}",
            f"Signal actor: {candidate.signal_actor}",
            f"Candidate actor: {candidate.candidate_actor}",
            f"Evidence IDs: {', '.join(candidate.evidence_ids) or 'none'}",
            f"Evidence refs: {', '.join(candidate.evidence_refs) or 'none'}",
            f"Parent candidate: {candidate.parent_candidate_id or 'none'}",
            f"Source task: {f'#{candidate.source_task_id}' if candidate.source_task_id is not None else 'none'}",
            f"Source repository: {candidate.source_repository or 'none'}",
            f"Source revision: {candidate.source_revision or 'none'}",
            f"Source path: {candidate.source_path or 'none'}",
            f"Source version: {candidate.source_version or 'none'}",
            f"Source content hash: {candidate.source_content_hash or 'none'}",
            f"Source URL: {candidate.source_url or 'none'}",
            f"Source theme: {candidate.source_theme or 'none'}",
            f"Source context hash: {candidate.source_context_hash or 'none'}",
            f"Source created at: {candidate.source_created_at or 'none'}",
            f"Body revision when written: {candidate.body_revision or 'unknown'}",
            f"Score: {candidate.score}",
            f"Rationale: {candidate.rationale}",
            f"Proposed change: {candidate.proposed_change}",
            f"Expected benefit: {candidate.expected_benefit}",
            f"Risk: {candidate.risk}",
            f"Test plan: {candidate.test_plan}",
        ]
    )
