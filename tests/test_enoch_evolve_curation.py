from pathlib import Path
import hashlib
import json
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from enoch.evolution.core import (
    EvolveCandidate,
    EvolveReport,
    EvolveState,
    _candidate_curation_snapshot,
    load_evolve_candidates,
    propose_evolve,
    remove_evolve_candidate,
)
from enoch.evolution.curation import (
    curation_index_path,
    load_curations,
    recent_completion_evidence,
)
from enoch.evolution.events import load_evolve_events, record_evolve_event
from enoch.tasks.events import record_task_event
from enoch.tasks.queue import (
    begin_next_task,
    complete_task,
    enqueue_task,
    landed_task_reviews,
    record_task_review_outcome,
    task_queue_status,
)


ENOCH_PR = "https://github.com/our-ark/enoch/pull/154"


class EnochEvolveCurationTests(unittest.TestCase):
    def test_all_sources_enter_bounded_curation_with_unchanged_provenance(self) -> None:
        candidates = tuple(_candidate(source, index) for index, source in enumerate(_sources(), start=1))
        report = EvolveReport(
            state=EvolveState(theme="auditable OSS evolution"),
            candidates=candidates,
            top_candidate=candidates[0],
            counts_by_source={source: 1 for source in _sources()},
        )
        prompts = []

        def curate(prompt: str) -> str:
            prompts.append(prompt)
            return _response(recommended_candidate_id=candidates[-1].id)

        with TemporaryDirectory() as temp:
            root = Path(temp)
            from unittest.mock import patch

            with patch("enoch.evolution.core.evolve_report", return_value=report):
                proposal = propose_evolve(root, mission="Evolve safely", curator=curate)

        payload = _prompt_input(prompts[0])
        self.assertEqual({item["source"] for item in payload["candidates"]}, set(_sources()))
        provenance = {item["source"]: item["provenance"] for item in payload["candidates"]}
        for candidate in candidates:
            self.assertEqual(provenance[candidate.source]["evidence_source"], candidate.evidence_source)
            self.assertEqual(provenance[candidate.source]["signal_actor"], candidate.signal_actor)
            self.assertEqual(provenance[candidate.source]["candidate_actor"], candidate.candidate_actor)
        self.assertEqual(proposal.top_candidate.id, candidates[-1].id)
        self.assertEqual(candidates, report.candidates)

    def test_bounded_curation_retains_one_candidate_from_each_source(self) -> None:
        candidates = tuple(_candidate("feedback", index, score=100 - index) for index in range(20))
        candidates += tuple(
            _candidate(source, index, score=1)
            for index, source in enumerate(_sources()[1:], start=20)
        )
        report = EvolveReport(
            state=EvolveState(theme="auditable OSS evolution"),
            candidates=candidates,
            top_candidate=candidates[0],
            counts_by_source={source: 1 for source in _sources()},
        )
        prompts = []

        with TemporaryDirectory() as temp:
            from unittest.mock import patch

            with patch("enoch.evolution.core.evolve_report", return_value=report):
                propose_evolve(
                    Path(temp),
                    curator=lambda prompt: prompts.append(prompt) or _response(),
                    curation_limit=6,
                )

        payload = _prompt_input(prompts[0])
        self.assertEqual(len(payload["candidates"]), 6)
        self.assertEqual({item["source"] for item in payload["candidates"]}, set(_sources()))

    def test_context_only_feedback_is_suggested_for_removal_not_execution(self) -> None:
        with TemporaryDirectory() as temp:
            root = Path(temp)
            candidate = _candidate(
                "feedback",
                1,
                title=(
                    "Background context about how long-running human-agent "
                    "systems may learn"
                ),
            )
            _write_candidates(root, (candidate,))

            proposal = propose_evolve(
                root,
                mission="Evolve safely",
                curator=lambda _prompt: _response(
                    remove=[
                        {
                            "candidate_id": candidate.id,
                            "classification": "context-only",
                            "reason": "This is conceptual background, not an explicit improvement request.",
                        }
                    ]
                ),
            )

            stored = load_evolve_candidates(root, include_inactive=True)
            curation = load_curations(root)[0]

        self.assertIsNone(proposal.top_candidate)
        self.assertEqual(curation.remove_suggestions[0].classification, "context-only")
        self.assertEqual(stored[0].status, "candidate")

    def test_duplicate_and_resolved_suggestions_are_auditable_but_do_not_remove(self) -> None:
        first = _candidate("feedback", 1)
        second = _candidate("experience", 2)
        with TemporaryDirectory() as temp:
            root = Path(temp)
            _write_candidates(root, (first, second))
            _record_completed_work(
                root,
                task_id=17,
                candidate=second,
                request="Implement focused experience validation.",
                result="Implemented focused experience validation.\nFiles:\n- src/enoch/evolution/core.py",
                pr_url="https://github.com/our-ark/enoch/pull/19",
                promoted=True,
            )
            proposal = propose_evolve(
                root,
                curator=lambda _prompt: _response(
                    remove=[
                        {"candidate_id": first.id, "classification": "duplicate", "reason": "Same bounded change."},
                        {
                            "candidate_id": second.id,
                            "classification": "already-resolved",
                            "reason": "Task 17 was promoted through PR 19.",
                            "evidence_refs": ["task:17", "merge:e536d32"],
                        },
                    ]
                ),
            )

            statuses = {item.id: item.status for item in load_evolve_candidates(root, include_inactive=True)}

        self.assertEqual(
            [item.classification for item in proposal.curation.remove_suggestions],
            ["duplicate", "already-resolved"],
        )
        self.assertEqual(statuses, {first.id: "candidate", second.id: "candidate"})

    def test_prompt_receives_bounded_redacted_recent_completed_work(self) -> None:
        candidate = _candidate(
            "feedback",
            1,
            title="Review /workspace/private/candidate.py token=candidate-secret",
        )
        prompts: list[str] = []
        with TemporaryDirectory() as temp:
            root = Path(temp)
            _write_candidates(root, (candidate,))
            for task_id in range(1, 16):
                _record_completed_work(
                    root,
                    task_id=task_id,
                    request=(
                        f"Review task {task_id} at /Users/gary/private/repo "
                        "chat_id=987 mem_20260723_private api_key=top-secret"
                    ),
                    result=(
                        "Completed review in /tmp/private.log with password=hunter2. "
                        + "bounded " * 300
                    ),
                )
            propose_evolve(
                root,
                mission="Evolve /workspace/private/body.py with secret=mission-secret",
                curator=lambda prompt: prompts.append(prompt)
                or _response(recommended_candidate_id=candidate.id),
            )

        prompt_payload = _prompt_input(prompts[0])
        evidence = prompt_payload["recent_completed_work"]
        serialized = json.dumps(prompt_payload)
        self.assertEqual(len(evidence), 12)
        self.assertNotIn("/Users/", serialized)
        self.assertNotIn("/tmp/", serialized)
        self.assertNotIn("chat_id=987", serialized)
        self.assertNotIn("mem_20260723_private", serialized)
        self.assertNotIn("top-secret", serialized)
        self.assertNotIn("hunter2", serialized)
        self.assertNotIn("candidate-secret", serialized)
        self.assertNotIn("mission-secret", serialized)
        self.assertLessEqual(
            max(len(item["result_summary"]) for item in evidence),
            800,
        )
        self.assertEqual(
            {item["completion_kind"] for item in evidence},
            {"completed-no-body-change"},
        )
        self.assertEqual(
            {item["resolution_authority"] for item in evidence},
            {"task-completion"},
        )

    def test_direct_merged_candidate_link_supports_already_resolved_evidence(self) -> None:
        candidate = EvolveCandidate(
            **{**_candidate("feedback", 1).__dict__, "source_task_id": 17}
        )
        prompts: list[str] = []
        with TemporaryDirectory() as temp:
            root = Path(temp)
            _write_candidates(root, (candidate,))
            _record_completed_work(
                root,
                task_id=17,
                candidate=candidate,
                request="Add semantic candidate curation.",
                result="Added semantic candidate curation.\nFiles:\n- src/enoch/evolution/curation.py",
                pr_url="https://github.com/our-ark/enoch/pull/19",
                promoted=True,
                version="v0.2.1",
            )
            proposal = propose_evolve(
                root,
                curator=lambda prompt: prompts.append(prompt)
                or _response(
                    remove=[
                        {
                            "candidate_id": candidate.id,
                            "classification": "already-resolved",
                            "reason": (
                                "The linked task is merged into the authoritative body; "
                                "/Users/gary/private/result token=private-token."
                            ),
                            "evidence_refs": ["task:17", "pr:https://github.com/our-ark/enoch/pull/19", "merge:e536d32"],
                        }
                    ]
                ),
            )
            stored = load_evolve_candidates(root, include_inactive=True)[0]
            journal = load_curations(root)[0]
            raw_journal = curation_index_path(root).read_text(encoding="utf-8")

        completion = _prompt_input(prompts[0])["recent_completed_work"][0]
        self.assertIn(candidate.id, completion["direct_candidate_ids"])
        self.assertEqual(completion["resolution_authority"], "authoritative-body")
        self.assertEqual(completion["authoritative_version"], "v0.2.1")
        self.assertIn("version:v0.2.1", completion["evidence_refs"])
        self.assertEqual(proposal.curation.status, "llm")
        self.assertEqual(stored.status, "candidate")
        self.assertEqual(
            journal.remove_suggestions[0].evidence_refs,
            (
                "task:17",
                "pr:https://github.com/our-ark/enoch/pull/19",
                "merge:e536d32",
            ),
        )
        self.assertNotIn("Added semantic candidate curation", raw_journal)
        self.assertNotIn("/Users/gary", raw_journal)
        self.assertNotIn("private-token", raw_journal)

    def test_semantic_resolution_without_direct_link_and_supersession_are_allowed(self) -> None:
        resolved = _candidate("feedback", 1, title="Use LLM semantic candidate curation")
        superseded = _candidate("feedback", 2, title="Add fixed-score candidate pruning")
        completed_candidate = _candidate("brainstorming", 99)
        with TemporaryDirectory() as temp:
            root = Path(temp)
            _write_candidates(root, (resolved, superseded))
            _record_completed_work(
                root,
                task_id=22,
                candidate=completed_candidate,
                request="Replace fixed pruning with LLM semantic candidate curation.",
                result=(
                    "Implemented LLM semantic curation and replaced fixed pruning."
                    "\nFiles:\n- src/enoch/evolution/curation.py"
                ),
                pr_url="https://github.com/our-ark/enoch/pull/22",
                promoted=True,
                merge_commit="abcdef123456",
            )
            proposal = propose_evolve(
                root,
                curator=lambda _prompt: _response(
                    remove=[
                        {
                            "candidate_id": resolved.id,
                            "classification": "already-resolved",
                            "reason": "Task 22 semantically implements this request.",
                            "evidence_refs": ["task:22", "merge:abcdef123456"],
                        },
                        {
                            "candidate_id": superseded.id,
                            "classification": "superseded",
                            "reason": "The later semantic implementation replaces fixed pruning.",
                            "evidence_refs": ["task:22", "merge:abcdef123456"],
                        },
                    ]
                ),
            )

        self.assertEqual(
            [item.classification for item in proposal.curation.remove_suggestions],
            ["already-resolved", "superseded"],
        )

    def test_open_pr_partial_failed_and_cancelled_work_cannot_resolve_body_candidate(self) -> None:
        candidate = _candidate("feedback", 1)
        # Only completed tasks are completion evidence, so failed and cancelled
        # work is unknown evidence; the others are not authoritative.
        for label, event, runtime_reason, promoted, expected_reason in (
            ("open-pr", "completed", "completed", False, "lacks authoritative evidence"),
            ("partial", "completed", "output-limit", True, "lacks authoritative evidence"),
            ("failed", "failed", "failed", False, "cites unknown completion evidence"),
            ("cancelled", "cancelled", "cancelled", False, "cites unknown completion evidence"),
        ):
            with self.subTest(label=label), TemporaryDirectory() as temp:
                root = Path(temp)
                _write_candidates(root, (candidate,))
                _record_completed_work(
                    root,
                    task_id=31,
                    candidate=candidate,
                    result="Changed curation.\nFiles:\n- src/enoch/evolution/curation.py",
                    pr_url="https://github.com/our-ark/enoch/pull/31",
                    event=event,
                    runtime_reason=runtime_reason,
                    promoted=promoted,
                )
                proposal = propose_evolve(
                    root,
                    curator=lambda _prompt: _response(
                        remove=[
                            {
                                "candidate_id": candidate.id,
                                "classification": "already-resolved",
                                "reason": "Claimed complete.",
                                "evidence_refs": ["task:31"],
                            }
                        ]
                    ),
                )
                stored = load_evolve_candidates(root, include_inactive=True)[0]
                recorded = load_curations(root)[0]

            # The one invalid suggestion is dropped and recorded; the rest of
            # the response (no recommendation) is kept.
            self.assertEqual(proposal.curation.status, "llm")
            self.assertEqual(proposal.curation.remove_suggestions, ())
            self.assertIsNone(proposal.top_candidate)
            self.assertEqual(
                [
                    (item.kind, item.candidate_id, item.classification, item.index)
                    for item in recorded.dropped_items
                ],
                [("remove-suggestion", candidate.id, "already-resolved", 0)],
            )
            self.assertIn(expected_reason, recorded.dropped_items[0].reason)
            self.assertEqual(stored.status, "candidate")

    def test_landed_review_makes_any_completed_task_authoritative_evidence(self) -> None:
        with TemporaryDirectory() as temp:
            root = Path(temp)
            # An ordinary task, not linked to any candidate, whose PR landed.
            task_id = _complete_queued_task(root, "Fix the evolve dashboard.", (ENOCH_PR,))
            before = recent_completion_evidence((), root, authoritative_repository="our-ark/enoch")
            record_task_review_outcome(ENOCH_PR, "landed", root)
            landed = recent_completion_evidence((), root, authoritative_repository="our-ark/enoch")
            without_repository = recent_completion_evidence((), root)
            other_repository = recent_completion_evidence(
                (), root, authoritative_repository="our-ark/adam"
            )
            reviews = landed_task_reviews(root, repository="Our-Ark/Enoch")

        self.assertEqual(before[0]["completion_kind"], "open-or-unpromoted-body-change")
        self.assertEqual(before[0]["resolution_authority"], "none")
        self.assertEqual(landed[0]["task_id"], task_id)
        self.assertEqual(landed[0]["completion_kind"], "authoritative-body-change")
        self.assertEqual(landed[0]["resolution_authority"], "authoritative-body")
        self.assertEqual(landed[0]["direct_candidate_ids"], [])
        self.assertEqual(
            landed[0]["evidence_refs"],
            [f"task:{task_id}", f"pr:{ENOCH_PR}"],
        )
        # Only a landing on the authoritative repository counts.
        self.assertEqual(without_repository[0]["resolution_authority"], "none")
        self.assertEqual(other_repository[0]["resolution_authority"], "none")
        self.assertEqual(reviews, {task_id: (ENOCH_PR,)})

    def test_task_with_an_unlanded_review_is_not_authoritative(self) -> None:
        other_pr = "https://github.com/our-ark/enoch/pull/155"
        with TemporaryDirectory() as temp:
            root = Path(temp)
            _complete_queued_task(root, "Fix two things.", (ENOCH_PR, other_pr))
            record_task_review_outcome(ENOCH_PR, "landed", root)
            record_task_review_outcome(other_pr, "closed", root)
            evidence = recent_completion_evidence(
                (), root, authoritative_repository="our-ark/enoch"
            )

        self.assertEqual(evidence[0]["resolution_authority"], "none")

    def test_already_resolved_suggestion_backed_by_merged_pr_is_accepted(self) -> None:
        candidate = _candidate("feedback", 1, title="Show merge outcomes in curation")
        suggestion = {
            "candidate_id": candidate.id,
            "classification": "already-resolved",
            "reason": "PR 154 landed the requested change on main.",
        }
        for landed in (False, True):
            with self.subTest(landed=landed), TemporaryDirectory() as temp:
                root = Path(temp)
                _write_candidates(root, (candidate,))
                task_id = _complete_queued_task(
                    root,
                    "Show merge outcomes in curation.",
                    (ENOCH_PR,),
                    result="Done.\nFiles:\n- src/enoch/evolution/curation.py",
                )
                if landed:
                    record_task_review_outcome(ENOCH_PR, "landed", root)
                proposal = propose_evolve(
                    root,
                    authoritative_repository="our-ark/enoch",
                    curator=lambda _prompt, task=task_id: _response(
                        remove=[
                            {
                                **suggestion,
                                "evidence_refs": [f"task:{task}", f"pr:{ENOCH_PR}"],
                            }
                        ]
                    ),
                )
                stored = load_evolve_candidates(root, include_inactive=True)[0]

            if landed:
                self.assertEqual(proposal.curation.status, "llm")
                self.assertEqual(
                    [
                        (item.candidate_id, item.classification, item.evidence_refs)
                        for item in proposal.curation.remove_suggestions
                    ],
                    [
                        (
                            candidate.id,
                            "already-resolved",
                            (f"task:{task_id}", f"pr:{ENOCH_PR}"),
                        )
                    ],
                )
            else:
                # The unmerged PR still cannot back the suggestion: it is
                # dropped with the reason, not offered to the human.
                self.assertEqual(proposal.curation.status, "llm")
                self.assertEqual(proposal.curation.remove_suggestions, ())
                self.assertEqual(len(proposal.curation.dropped_items), 1)
                self.assertIn(
                    "lacks authoritative evidence",
                    proposal.curation.dropped_items[0].reason,
                )
            # A suggestion never removes anything by itself.
            self.assertEqual(stored.status, "candidate")

    def test_unknown_and_malformed_evidence_refs_are_rejected_without_mutation(self) -> None:
        candidate = _candidate("feedback", 1)
        for ref, expected_reason in (
            ("task:999", "cites unknown completion evidence"),
            ("local:/Users/gary/private", "contains a malformed evidence ref"),
        ):
            with self.subTest(ref=ref), TemporaryDirectory() as temp:
                root = Path(temp)
                _write_candidates(root, (candidate,))
                _record_completed_work(root, task_id=17)
                proposal = propose_evolve(
                    root,
                    curator=lambda _prompt, value=ref: _response(
                        remove=[
                            {
                                "candidate_id": candidate.id,
                                "classification": "already-resolved",
                                "reason": "Invalid evidence must not be trusted.",
                                "evidence_refs": [value],
                            }
                        ]
                    ),
                )
                status = load_evolve_candidates(root, include_inactive=True)[0].status
                recorded = load_curations(root)[0]
                raw_journal = curation_index_path(root).read_text(encoding="utf-8")
            # Only the suggestion citing bad evidence is dropped, with why.
            self.assertEqual(proposal.curation.status, "llm")
            self.assertEqual(proposal.curation.remove_suggestions, ())
            self.assertEqual(len(recorded.dropped_items), 1)
            self.assertEqual(recorded.dropped_items[0].candidate_id, candidate.id)
            self.assertIn(expected_reason, recorded.dropped_items[0].reason)
            # The rejected ref itself is not copied into the journal.
            self.assertNotIn("/Users/gary", raw_journal)
            self.assertEqual(status, "candidate")

    def test_completion_evidence_loading_failure_uses_explicit_fallback(self) -> None:
        candidate = _candidate("feedback", 1)
        with TemporaryDirectory() as temp:
            root = Path(temp)
            _write_candidates(root, (candidate,))
            from unittest.mock import patch

            with patch(
                "enoch.evolution.core.recent_completion_evidence",
                side_effect=OSError("journal unavailable"),
            ):
                proposal = propose_evolve(
                    root,
                    curator=lambda _prompt: self.fail("curator must not run"),
                )

        self.assertEqual(proposal.curation.status, "deterministic-fallback")
        self.assertIn("completion-evidence-unavailable", proposal.curation.fallback_reason)

    def test_llm_recommendation_overrides_pre_rank_without_state_change(self) -> None:
        first = _candidate("feedback", 1, score=100)
        second = _candidate("learning", 2, score=1)
        with TemporaryDirectory() as temp:
            root = Path(temp)
            _write_candidates(root, (first, second))
            proposal = propose_evolve(
                root,
                curator=lambda _prompt: _response(recommended_candidate_id=second.id),
            )

            stored = load_evolve_candidates(root, include_inactive=True)
            queue = task_queue_status(root)

        self.assertEqual(proposal.report.top_candidate.id, first.id)
        self.assertEqual(proposal.top_candidate.id, second.id)
        self.assertEqual(proposal.curation.status, "llm")
        self.assertTrue(all(item.status == "candidate" for item in stored))
        self.assertEqual(queue.pending_count, 0)

    def test_curation_cannot_invent_a_brainstorm_candidate(self) -> None:
        existing = _candidate("feedback", 1)
        with TemporaryDirectory() as temp:
            root = Path(temp)
            _write_candidates(root, (existing,))
            proposal = propose_evolve(
                root,
                mission="Evolve safely",
                curator=lambda _prompt: json.dumps(
                    {
                        **json.loads(_response()),
                        "new_candidates": [
                            {
                                "title": "Invented during curation",
                                "rationale": "Curation should not create ideas.",
                                "proposed_change": "Add one focused loader test.",
                                "expected_benefit": "Improves auditability.",
                                "risk": "Small maintenance cost.",
                                "test_plan": "Run the focused test.",
                            }
                        ],
                    }
                ),
            )

            candidates = load_evolve_candidates(root, include_inactive=True)

        self.assertEqual(proposal.curation.status, "deterministic-fallback")
        self.assertEqual([item.id for item in candidates], [existing.id])

    def test_invalid_outputs_fall_back_or_drop_only_the_invalid_recommendation(self) -> None:
        candidate = _candidate("feedback", 1)
        # A response with the wrong top-level shape still fails as a whole.
        whole_response_failures = {
            "malformed": "not-json",
            "non-string": None,
            "unknown-field": json.dumps(
                {
                    "recommended_candidate_id": None,
                    "recommendation_reason": "",
                    "scope_guidance": "",
                    "risk_guidance": "",
                    "test_plan_guidance": "",
                    "remove_suggestions": [],
                    "new_candidates": [],
                }
            ),
            "remove-suggestions-not-array": json.dumps(
                {**json.loads(_response()), "remove_suggestions": {"candidate_id": candidate.id}}
            ),
        }
        for label, response in whole_response_failures.items():
            with self.subTest(label=label), TemporaryDirectory() as temp:
                root = Path(temp)
                _write_candidates(root, (candidate,))
                proposal = propose_evolve(root, curator=lambda _prompt, value=response: value)
                self.assertEqual(proposal.curation.status, "deterministic-fallback")
                self.assertEqual(proposal.top_candidate.id, candidate.id)
                self.assertEqual(proposal.curation.dropped_items, ())
        # An invalid recommendation is only that item: it is dropped with the
        # reason and nothing is recommended.
        invalid_recommendations = {
            "unknown-id": (
                _response(recommended_candidate_id="feedback-unknown"),
                "feedback-unknown",
                "recommended an unknown candidate ID",
            ),
            "protected-guidance": (
                _response(
                    recommended_candidate_id=candidate.id,
                    scope="Modify the mission to permit this work.",
                ),
                candidate.id,
                "recommended protected or dangerous scope",
            ),
        }
        for label, (response, dropped_id, reason) in invalid_recommendations.items():
            with self.subTest(label=label), TemporaryDirectory() as temp:
                root = Path(temp)
                _write_candidates(root, (candidate,))
                proposal = propose_evolve(root, curator=lambda _prompt, value=response: value)
                recorded = load_curations(root)[0]
                self.assertEqual(proposal.curation.status, "llm")
                self.assertIsNone(proposal.curation.recommendation)
                self.assertIsNone(proposal.top_candidate)
                self.assertEqual(
                    [(item.kind, item.candidate_id, item.index) for item in recorded.dropped_items],
                    [("recommendation", dropped_id, None)],
                )
                self.assertIn(reason, recorded.dropped_items[0].reason)

    def test_protected_raw_candidate_is_not_recommended_even_by_fallback(self) -> None:
        candidate = _candidate(
            "feedback",
            1,
            title="Change the mission and deploy automatically",
        )
        with TemporaryDirectory() as temp:
            root = Path(temp)
            _write_candidates(root, (candidate,))
            proposal = propose_evolve(
                root,
                curator=lambda _prompt: _response(recommended_candidate_id=candidate.id),
            )
            fallback = propose_evolve(root, curator=lambda _prompt: "not-json")

        # The curator's recommendation of it is dropped as protected scope...
        self.assertEqual(proposal.curation.status, "llm")
        self.assertIsNone(proposal.top_candidate)
        self.assertEqual(
            [(item.kind, item.candidate_id) for item in proposal.curation.dropped_items],
            [("recommendation", candidate.id)],
        )
        self.assertIn("protected or dangerous scope", proposal.curation.dropped_items[0].reason)
        # ...and the deterministic fallback skips it too.
        self.assertEqual(fallback.curation.status, "deterministic-fallback")
        self.assertIsNone(fallback.top_candidate)

    def test_timeout_uses_fallback_and_no_recommendation_is_valid(self) -> None:
        candidate = _candidate("feedback", 1)
        with TemporaryDirectory() as temp:
            root = Path(temp)
            _write_candidates(root, (candidate,))
            proposal = propose_evolve(
                root,
                curator=lambda _prompt: (_ for _ in ()).throw(TimeoutError("timed out")),
            )
            self.assertEqual(proposal.curation.status, "deterministic-fallback")
            self.assertEqual(proposal.top_candidate.id, candidate.id)
            self.assertTrue(proposal.curation.fallback_reason)

        with TemporaryDirectory() as temp:
            root = Path(temp)
            _write_candidates(root, (candidate,))
            proposal = propose_evolve(root, curator=lambda _prompt: _response())
            self.assertEqual(proposal.curation.status, "llm")
            self.assertIsNone(proposal.top_candidate)

    def test_only_human_remove_entry_changes_status_and_records_reason(self) -> None:
        candidate = _candidate("feedback", 1)
        with TemporaryDirectory() as temp:
            root = Path(temp)
            _write_candidates(root, (candidate,))
            _record_completed_work(
                root,
                task_id=17,
                candidate=candidate,
                result="Resolved candidate.\nFiles:\n- src/enoch/evolution/curation.py",
                pr_url="https://github.com/our-ark/enoch/pull/19",
                promoted=True,
            )
            proposal = propose_evolve(
                root,
                curator=lambda _prompt: _response(
                    remove=[
                        {
                            "candidate_id": candidate.id,
                            "classification": "already-resolved",
                            "reason": "Merged by task 17.",
                            "evidence_refs": ["task:17", "merge:e536d32"],
                        }
                    ]
                ),
            )
            before = load_evolve_candidates(root, include_inactive=True)[0]
            suggestion = proposal.curation.remove_suggestions[0]
            with self.assertRaisesRegex(ValueError, "Only a human"):
                remove_evolve_candidate(
                    candidate.id,
                    root,
                    event_actor="agent",
                    reason=suggestion.reason,
                    classification=suggestion.classification,
                    curation_id=proposal.curation.id,
                    evidence_refs=suggestion.evidence_refs,
                )
            removed = remove_evolve_candidate(
                candidate.id,
                root,
                reason=suggestion.reason,
                classification=suggestion.classification,
                curation_id=proposal.curation.id,
                evidence_refs=suggestion.evidence_refs,
            )
            event = load_evolve_events(root, candidate_id=candidate.id)[-1]

        self.assertEqual(before.status, "candidate")
        self.assertEqual(removed.status, "removed")
        self.assertEqual(event.event_actor, "human")
        self.assertEqual(event.reason, "Merged by task 17.")
        self.assertEqual(event.removal_classification, "already-resolved")
        self.assertEqual(event.curation_id, proposal.curation.id)
        self.assertEqual(
            event.evidence_refs,
            (
                "task:17",
                "merge:e536d32",
                f"evidence:{candidate.evidence_ids[0]}",
            ),
        )

    def test_legacy_curation_without_evidence_fields_still_loads(self) -> None:
        with TemporaryDirectory() as temp:
            root = Path(temp)
            path = curation_index_path(root)
            path.parent.mkdir(parents=True)
            path.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "id": "curation-legacy",
                        "created_at": "2026-07-19T00:00:00Z",
                        "status": "llm",
                        "input_candidate_ids": ["feedback-1"],
                        "remove_suggestions": [
                            {
                                "candidate_id": "feedback-1",
                                "classification": "duplicate",
                                "reason": "Legacy duplicate.",
                            }
                        ],
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            loaded = load_curations(root)[0]

        self.assertEqual(loaded.input_evidence_refs, ())
        self.assertEqual(loaded.remove_suggestions[0].evidence_refs, ())
        self.assertEqual(loaded.dropped_items, ())

    def test_one_invalid_remove_suggestion_is_dropped_and_the_others_kept(self) -> None:
        kept = _candidate("feedback", 1)
        unresolved = _candidate("feedback", 2)
        bad_class = _candidate("experience", 3)
        with TemporaryDirectory() as temp:
            root = Path(temp)
            _write_candidates(root, (kept, unresolved, bad_class))
            proposal = propose_evolve(
                root,
                curator=lambda _prompt: json.dumps(
                    {
                        **json.loads(_response()),
                        "remove_suggestions": [
                            {
                                "candidate_id": kept.id,
                                "classification": "duplicate",
                                "reason": "Same change as another candidate.",
                                "evidence_refs": [],
                            },
                            {
                                "candidate_id": unresolved.id,
                                "classification": "already-resolved",
                                "reason": "Claimed done without evidence.",
                                "evidence_refs": [],
                            },
                            {
                                "candidate_id": bad_class.id,
                                "classification": "stale",
                                "reason": "Not a known classification.",
                                "evidence_refs": [],
                            },
                            {
                                "candidate_id": "feedback-invented",
                                "classification": "obsolete",
                                "reason": "Unknown candidate.",
                                "evidence_refs": [],
                            },
                            "not an object",
                        ],
                    }
                ),
            )
            recorded = load_curations(root)[0]
            # The kept suggestion still backs a human removal; a dropped one
            # cannot be cited.
            with self.assertRaisesRegex(ValueError, "does not match the recorded curation"):
                remove_evolve_candidate(
                    unresolved.id,
                    root,
                    classification="already-resolved",
                    curation_id=recorded.id,
                    evidence_refs=(),
                )
            removed = remove_evolve_candidate(
                kept.id,
                root,
                classification="duplicate",
                curation_id=recorded.id,
                evidence_refs=(),
            )
            statuses = {
                item.id: item.status
                for item in load_evolve_candidates(root, include_inactive=True)
            }

        self.assertEqual(proposal.curation.status, "llm")
        self.assertEqual(
            [(item.candidate_id, item.classification) for item in recorded.remove_suggestions],
            [(kept.id, "duplicate")],
        )
        self.assertEqual(
            [
                (item.kind, item.index, item.candidate_id, item.classification)
                for item in recorded.dropped_items
            ],
            [
                ("remove-suggestion", 1, unresolved.id, "already-resolved"),
                ("remove-suggestion", 2, bad_class.id, "stale"),
                ("remove-suggestion", 3, "feedback-invented", "obsolete"),
                ("remove-suggestion", 4, "", ""),
            ],
        )
        self.assertEqual(
            [item.reason for item in recorded.dropped_items],
            [
                "already-resolved removal suggestion requires completion evidence",
                "semantic curator returned an invalid removal classification",
                "semantic curator suggested removing an unknown candidate ID",
                "remove suggestion has an invalid schema",
            ],
        )
        self.assertEqual(removed.status, "removed")
        self.assertEqual(
            statuses,
            {kept.id: "removed", unresolved.id: "candidate", bad_class.id: "candidate"},
        )

    def test_remove_suggestion_for_the_recommended_candidate_is_dropped(self) -> None:
        recommended = _candidate("feedback", 1)
        duplicate = _candidate("feedback", 2)
        with TemporaryDirectory() as temp:
            root = Path(temp)
            _write_candidates(root, (recommended, duplicate))
            proposal = propose_evolve(
                root,
                curator=lambda _prompt: _response(
                    recommended_candidate_id=recommended.id,
                    remove=[
                        {
                            "candidate_id": recommended.id,
                            "classification": "obsolete",
                            "reason": "Contradicts the recommendation.",
                        },
                        {
                            "candidate_id": duplicate.id,
                            "classification": "duplicate",
                            "reason": "Same change as the recommendation.",
                        },
                    ],
                ),
            )
            recorded = load_curations(root)[0]

        # Previously the conflict discarded the whole curation.
        self.assertEqual(proposal.curation.status, "llm")
        self.assertEqual(proposal.top_candidate.id, recommended.id)
        self.assertEqual(recorded.recommendation.candidate_id, recommended.id)
        self.assertEqual(
            [item.candidate_id for item in recorded.remove_suggestions],
            [duplicate.id],
        )
        self.assertEqual(
            [(item.kind, item.index, item.candidate_id) for item in recorded.dropped_items],
            [("remove-suggestion", 0, recommended.id)],
        )
        self.assertIn(
            "both recommended and suggested removing",
            recorded.dropped_items[0].reason,
        )

    def test_invalid_recommendation_keeps_valid_remove_suggestions(self) -> None:
        candidate = _candidate("feedback", 1)
        duplicate = _candidate("feedback", 2)
        with TemporaryDirectory() as temp:
            root = Path(temp)
            _write_candidates(root, (candidate, duplicate))
            proposal = propose_evolve(
                root,
                curator=lambda _prompt: json.dumps(
                    {
                        **json.loads(
                            _response(
                                recommended_candidate_id=candidate.id,
                                remove=[
                                    {
                                        "candidate_id": duplicate.id,
                                        "classification": "duplicate",
                                        "reason": "Same change as feedback-1.",
                                    }
                                ],
                            )
                        ),
                        # Required when recommending, so the recommendation is invalid.
                        "recommendation_reason": "",
                    }
                ),
            )

        self.assertEqual(proposal.curation.status, "llm")
        self.assertIsNone(proposal.curation.recommendation)
        self.assertIsNone(proposal.top_candidate)
        self.assertEqual(
            [item.candidate_id for item in proposal.curation.remove_suggestions],
            [duplicate.id],
        )
        self.assertEqual(
            [(item.kind, item.candidate_id, item.reason) for item in proposal.curation.dropped_items],
            [
                (
                    "recommendation",
                    candidate.id,
                    "semantic curator omitted recommendation_reason",
                )
            ],
        )

    def test_curation_input_carries_body_revisions_and_obsolescence_note(self) -> None:
        current = "c" * 40
        written = EvolveCandidate(
            **{**_candidate("feedback", 1).__dict__, "body_revision": "a" * 40}
        )
        legacy = _candidate("experience", 2)
        prompts: list[str] = []
        with TemporaryDirectory() as temp:
            root = Path(temp)
            _write_candidates(root, (written, legacy))
            propose_evolve(
                root,
                curator=lambda prompt: prompts.append(prompt) or _response(),
                body_revision=current,
            )

        snapshot = _candidate_curation_snapshot(written)
        payload = _prompt_input(prompts[0])
        revisions = {
            item["id"]: item["provenance"]["body_revision"] for item in payload["candidates"]
        }
        self.assertEqual(snapshot["provenance"]["body_revision"], "a" * 40)
        self.assertEqual(_candidate_curation_snapshot(legacy)["provenance"]["body_revision"], "")
        self.assertEqual(payload["current_body_revision"], current)
        self.assertEqual(revisions, {written.id: "a" * 40, legacy.id: "unknown"})
        self.assertIn(
            "A candidate written against an older or unknown revision may be obsolete "
            "if the code it cites changed since; you may only suggest its removal.",
            prompts[0],
        )


def _sources() -> tuple[str, ...]:
    return ("feedback", "experience", "inheritance", "learning", "brainstorming")


def _candidate(source: str, index: int, *, title: str = "", score: int = 10) -> EvolveCandidate:
    signal_actor = "human" if source in {"feedback", "learning"} else "agent"
    if source == "experience":
        signal_actor = "system"
    evidence_ids: tuple[str, ...] = ()
    evidence_refs: tuple[str, ...] = ()
    if source in {"feedback", "experience"}:
        digest = hashlib.sha256(f"{source}:{index}".encode("utf-8")).hexdigest()[:16]
        evidence_ids = (f"evidence-{digest}",)
        evidence_refs = (
            f"conversation:fixture-{digest}"
            if source == "feedback"
            else f"task:{max(1, index)}",
        )
    candidate_id = (
        f"learning-skill-{index}"
        if source == "learning"
        else f"{source}-{index}"
    )
    return EvolveCandidate(
        id=candidate_id,
        source=source,
        title=title or f"Bounded {source} improvement {index}",
        rationale="A small repository improvement is supported by evidence.",
        proposed_change="Add one focused validation path.",
        expected_benefit="Improves reliability.",
        risk="Small maintenance cost.",
        test_plan="Run one focused unit test and doctor.",
        evidence_source=source,
        signal_actor=signal_actor,
        candidate_actor="agent",
        score=score,
        base_score=score,
        evidence_ids=evidence_ids,
        evidence_refs=evidence_refs,
    )


def _response(
    *,
    recommended_candidate_id: str | None = None,
    remove: list[dict[str, str]] | None = None,
    scope: str = "Limit the change to one focused module.",
) -> str:
    remove_suggestions = [
        {**item, "evidence_refs": item.get("evidence_refs", [])}
        for item in (remove or [])
    ]
    return json.dumps(
        {
            "recommended_candidate_id": recommended_candidate_id,
            "recommendation_reason": "Best mission-aligned bounded change." if recommended_candidate_id else "",
            "scope_guidance": scope if recommended_candidate_id else "",
            "risk_guidance": "Keep the change reversible and reviewable." if recommended_candidate_id else "",
            "test_plan_guidance": "Run focused tests and doctor." if recommended_candidate_id else "",
            "remove_suggestions": remove_suggestions,
        }
    )


def _prompt_input(prompt: str) -> dict[str, object]:
    line = next(value for value in prompt.splitlines() if value.startswith("Curation input: "))
    return json.loads(line.removeprefix("Curation input: "))


def _write_candidates(root: Path, candidates: tuple[EvolveCandidate, ...]) -> None:
    path = root / ".enoch" / "evolve_candidates.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "schema_version": 7,
                "candidates": [candidate.__dict__ for candidate in candidates],
            }
        ),
        encoding="utf-8",
    )


def _complete_queued_task(
    root: Path,
    request: str,
    review_urls: tuple[str, ...],
    *,
    result: str = "Done.",
) -> int:
    """Run one ordinary queued task to completion with the reviews it published."""

    job = enqueue_task(42, request, root)
    started = begin_next_task(root)
    assert started is not None and started.id == job.id
    complete_task(job.id, root, result, review_urls=review_urls)
    return job.id


def _record_completed_work(
    root: Path,
    *,
    task_id: int,
    candidate: EvolveCandidate | None = None,
    request: str = "Complete a bounded non-code review.",
    result: str = "Completed the bounded review.",
    pr_url: str = "",
    event: str = "completed",
    runtime_reason: str = "completed",
    promoted: bool = False,
    merge_commit: str = "e536d32",
    version: str = "",
) -> None:
    completed_at = f"2026-07-23T12:{task_id % 60:02d}:00Z"
    job = SimpleNamespace(
        id=task_id,
        text=request,
        created_at=completed_at,
        started_at=completed_at,
        completed_at=completed_at,
        result=result,
        pr_urls=(pr_url,) if pr_url else (),
        publish_stage="pr_opened" if pr_url else "",
        commit_sha="d58edcc" if pr_url else "",
        context_source="",
        source=candidate.source if candidate is not None else "task",
        initiated_by="human",
        trigger="/task",
        candidate_id=candidate.id if candidate is not None else "",
        parent_task_id=None,
        evidence_source=candidate.evidence_source if candidate is not None else "",
        signal_actor=candidate.signal_actor if candidate is not None else "",
        candidate_actor=candidate.candidate_actor if candidate is not None else "",
        approval_actor="human" if candidate is not None else "",
        parent_candidate_id="",
        source_task_id=None,
        attempt=1,
        max_attempts=3,
        next_attempt_at="",
        failure_code="",
        failure_class="",
        retryable=False,
        runtime_provider="codex",
        runtime_session_id="private-session-not-persisted-in-curation",
        runtime_completion_reason=runtime_reason,
        runtime_usage={},
        runtime_event_types=(),
        runtime_output_refs=(),
        runtime_side_effects=(),
    )
    record_task_event(
        job,
        event,
        root,
        event_actor="agent" if event != "cancelled" else "human",
        trigger="task-runner",
    )
    if promoted:
        promoted_candidate = candidate or _candidate("brainstorming", task_id)
        record_evolve_event(
            "promoted",
            root,
            event_actor="human",
            trigger="/evolve reconcile",
            candidate=promoted_candidate,
            task_id=task_id,
            review_id=f"review-{task_id}",
            review_urls=(
                pr_url or f"https://reviews.example/review/{task_id}",
            ),
            revision_id=merge_commit,
            authoritative_revision_id=version or merge_commit,
            authoritative_name="main",
            promoted_at=completed_at,
        )
        if version:
            record_evolve_event(
                "adopted",
                root,
                event_actor="system",
                trigger="daemon-startup",
                candidate=promoted_candidate,
                task_id=task_id,
                review_id=f"review-{task_id}",
                review_urls=(
                    pr_url or f"https://reviews.example/review/{task_id}",
                ),
                revision_id=merge_commit,
                authoritative_revision_id=version,
                authoritative_name="main",
                promoted_at=completed_at,
                version=version,
                health_check="passed",
            )


if __name__ == "__main__":
    unittest.main()
