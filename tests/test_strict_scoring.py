from __future__ import annotations

from decimal import Decimal, localcontext

import pytest

from benchmarks.strict.models import Adjudication, CandidateArtifact, GoldQuestion, JudgeOutput, ValidationError
from benchmarks.strict.scoring import compare_judgments, score_question


def _gold(
    *,
    critical: bool = False,
    allow_extras: bool = False,
    fingerprint: str | None = None,
    inherited_from: str | None = None,
    forbidden_claims: list[str] | None = None,
    match: str = "exact",
    evidence_lines: tuple[int, int] | None = None,
) -> GoldQuestion:
    return GoldQuestion.from_dict({
        "id": "q-1",
        "client": "client",
        "category": "structural",
        "question": "What is configured?",
        "scope": {"repos": ["repo"], "branches": ["main"]},
        "source_snapshot": {"repo": {"main": "a" * 40}},
        "canonical_answer": "alpha and beta",
        "required_facts": [{
            "id": "fact-1",
            "description": "alpha",
            "accepted_values": ["alpha"],
            "match": match,
            "critical": critical,
        }],
        "required_sets": [{
            "id": "set-1",
            "members": ["alpha", "beta"],
            "order_sensitive": True,
            "allow_extras": allow_extras,
        }],
        "forbidden_claims": forbidden_claims or [],
        "required_evidence": [{
            "repo": "repo",
            "branch": "main",
            "file_path": "config.yaml",
            **({"line_start": evidence_lines[0], "line_end": evidence_lines[1]}
               if evidence_lines else {}),
            **({"fingerprint": fingerprint} if fingerprint else {}),
            **({"inherited_from": inherited_from} if inherited_from else {}),
        }],
        "expected_routing": {
            "required_tools": ["hivemind_read_file"],
            "forbidden_shortcuts": ["working_tree_read"],
        },
        "status": "ACTIVE",
        "active": True,
    })


def _candidate(
    *,
    branch: str = "main",
    with_error: bool = False,
    answer: str = "alpha and beta",
    evidence_lines: tuple[int, int] | None = None,
) -> CandidateArtifact:
    return CandidateArtifact.from_dict({
        "question_id": "q-1",
        "answer": answer,
        "client": "client",
        "repositories": ["repo"],
        "branches": [branch],
        "model": "GitHub Copilot",
        "session_id": "session",
        "timestamp": "2026-07-15T00:00:00Z",
        "tool_trace": [{
            "tool": "hivemind_read_file",
            "args": {},
            "result_metadata": {},
            "duration_ms": 1,
            "error": "failed" if with_error else None,
        }],
        "evidence": [{
            "repo": "repo",
            "branch": branch,
            "file_path": "config.yaml",
            **({"line_start": evidence_lines[0], "line_end": evidence_lines[1]}
               if evidence_lines else {}),
        }],
        "duration_ms": 1,
        "retrieval_errors": ["failed"] if with_error else [],
        "unavailable_tools": [],
    })


def _judgment(
    *,
    fact_status: str = "pass",
    missing: list[str] | None = None,
    extra: list[str] | None = None,
    order_correct: bool = True,
    correct_citations: int = 1,
    wrong_branch: bool = False,
    contradictions: list[str] | None = None,
    unsupported: list[str] | None = None,
    routed: bool = True,
    confidence: str = "HIGH",
) -> JudgeOutput:
    return JudgeOutput.from_dict({
        "question_id": "q-1",
        "facts": [{
            "id": "fact-1",
            "status": fact_status,
            "evidence": [],
            "reason": "checked",
        }],
        "sets": [{
            "id": "set-1",
            "missing": missing or [],
            "extra": extra or [],
            "order_correct": order_correct,
        }],
        "citations": {
            "correct": correct_citations,
            "required": 1,
            "wrong_branch": wrong_branch,
        },
        "contradictions": contradictions or [],
        "unsupported_claims": unsupported or [],
        "routing": {"required_tools_used": routed, "notes": "checked"},
        "confidence": confidence,
    })


def _adjudication(judgment: JudgeOutput | None = None) -> Adjudication:
    selected = judgment or _judgment()
    return Adjudication.from_dict({
        "question_id": "q-1",
        "judgment": {
            "question_id": selected.question_id,
            "facts": [
                {"id": item.id, "status": item.status, "evidence": list(item.evidence), "reason": item.reason}
                for item in selected.facts
            ],
            "sets": [
                {
                    "id": item.id,
                    "missing": list(item.missing),
                    "extra": list(item.extra),
                    "order_correct": item.order_correct,
                }
                for item in selected.sets
            ],
            "citations": {
                "correct": selected.citations.correct,
                "required": selected.citations.required,
                "wrong_branch": selected.citations.wrong_branch,
            },
            "contradictions": list(selected.contradictions),
            "unsupported_claims": list(selected.unsupported_claims),
            "routing": {
                "required_tools_used": selected.routing.required_tools_used,
                "notes": selected.routing.notes,
            },
            "confidence": selected.confidence,
        },
        "adjudicator": "reviewer@example.com",
        "timestamp": "2026-08-05T20:00:00Z",
        "rationale": "Resolved from pinned source.",
    })


def test_perfect_question_scores_one() -> None:
    score = score_question(_gold(), _candidate(), _judgment())
    assert score.status == "SCORED"
    assert score.retrieval == Decimal("1")
    assert score.answer == Decimal("1")
    assert score.combined == Decimal("1")


@pytest.mark.parametrize(
    ("status", "expected"),
    [("pass", "1"), ("partial", "0.5"), ("fail", "0"), ("not_verifiable", "0")],
)
def test_fact_status_values(status: str, expected: str) -> None:
    judgment = _judgment(fact_status=status)
    score = score_question(
        _gold(match="semantic"),
        _candidate(),
        judgment,
        second_judgment=judgment if status == "not_verifiable" else None,
    )
    assert score.fact_score == Decimal(expected)


def test_retrieval_weights_are_independent() -> None:
    score = score_question(_gold(), _candidate(with_error=True), _judgment(routed=False))
    assert score.evidence_score == Decimal("1")
    assert score.repository_file_score == Decimal("1")
    assert score.branch_score == Decimal("1")
    assert score.routing_score == Decimal("0")
    assert score.retrieval == Decimal("0.85")


def test_private_gold_fingerprint_is_not_required_from_candidate() -> None:
    score = score_question(
        _gold(fingerprint="a" * 64),
        _candidate(),
        _judgment(),
    )
    assert score.evidence_score == Decimal("1")


def test_private_gold_inheritance_is_not_required_from_candidate() -> None:
    score = score_question(
        _gold(inherited_from="develop"),
        _candidate(),
        _judgment(),
    )
    assert score.evidence_score == Decimal("1")


def test_wrong_branch_is_critical_and_loses_branch_credit() -> None:
    score = score_question(
        _gold(),
        _candidate(branch="release"),
        _judgment(wrong_branch=True),
        second_judgment=_judgment(wrong_branch=True),
    )
    assert score.branch_score == Decimal("0")
    assert score.critical_errors
    assert score.critical_cap_applied is True
    assert score.combined <= Decimal("0.5")


def test_set_missing_member_gets_no_completeness_credit() -> None:
    score = score_question(_gold(), _candidate(), _judgment(missing=["beta"]))
    assert score.set_completeness == Decimal("0")
    assert score.set_score < Decimal("1")


def test_set_extras_reduce_precision_unless_allowed() -> None:
    penalized = score_question(_gold(), _candidate(), _judgment(extra=["gamma"]))
    allowed = score_question(_gold(allow_extras=True), _candidate(), _judgment(extra=["gamma"]))
    with localcontext() as context:
        context.prec = 50
        expected = Decimal("2") / Decimal("3")
    assert penalized.set_precision == expected
    assert allowed.set_precision == Decimal("1")


def test_order_error_zeroes_order_sensitive_set() -> None:
    score = score_question(_gold(), _candidate(), _judgment(order_correct=False))
    assert score.set_score == Decimal("0")


def test_contradictions_and_unsupported_claims_zero_integrity() -> None:
    score = score_question(
        _gold(),
        _candidate(),
        _judgment(contradictions=["x"], unsupported=["y"]),
    )
    assert score.integrity_score == Decimal("0")
    assert score.answer == Decimal("0.9")


def test_critical_failure_caps_combined_score() -> None:
    score = score_question(
        _gold(critical=True, match="semantic"),
        _candidate(),
        _judgment(fact_status="fail"),
        second_judgment=_judgment(fact_status="fail"),
    )
    assert score.combined == Decimal("0.5")
    assert score.critical_cap_applied is True


def test_confirmed_false_premise_claim_is_critical_and_capped() -> None:
    judgment = _judgment(contradictions=["release is authoritative"])
    score = score_question(
        _gold(forbidden_claims=["release is authoritative"]),
        _candidate(),
        judgment,
        second_judgment=judgment,
    )
    assert "forbidden claim accepted" in score.critical_errors
    assert score.critical_cap_applied is True
    assert score.combined <= Decimal("0.5")


def test_cap_never_increases_a_low_score() -> None:
    score = score_question(
        _gold(critical=True, match="semantic"),
        _candidate(with_error=True),
        _judgment(
            fact_status="fail",
            missing=["alpha", "beta"],
            order_correct=False,
            correct_citations=0,
            contradictions=["x"],
            routed=False,
        ),
        second_judgment=_judgment(
            fact_status="fail",
            missing=["alpha", "beta"],
            order_correct=False,
            correct_citations=0,
            contradictions=["x"],
            routed=False,
        ),
    )
    assert score.combined < Decimal("0.5")


def test_unknown_or_missing_judgment_ids_are_rejected() -> None:
    raw = {
        "question_id": "q-1",
        "facts": [{"id": "other", "status": "pass", "evidence": [], "reason": "x"}],
        "sets": [],
        "citations": {"correct": 0, "required": 0, "wrong_branch": False},
        "contradictions": [],
        "unsupported_claims": [],
        "routing": {"required_tools_used": True, "notes": ""},
        "confidence": "HIGH",
    }
    with pytest.raises(ValidationError, match="fact IDs"):
        score_question(_gold(), _candidate(), JudgeOutput.from_dict(raw))


def test_fact_disagreement_is_disputed_and_unscored() -> None:
    score = score_question(
        _gold(match="semantic"),
        _candidate(),
        _judgment(fact_status="pass"),
        second_judgment=_judgment(fact_status="partial"),
    )
    assert score.status == "DISPUTED"
    assert score.retrieval is None
    assert score.answer is None
    assert score.combined is None
    assert score.disputed_fact_ids == ("fact-1",)


def test_matching_second_judgment_scores_normally() -> None:
    score = score_question(
        _gold(),
        _candidate(),
        _judgment(),
        second_judgment=_judgment(),
    )
    assert score.status == "SCORED"
    assert score.combined == Decimal("1")


def test_low_confidence_requires_second_judgment() -> None:
    raw = {
        "question_id": "q-1",
        "facts": [{"id": "fact-1", "status": "pass", "evidence": [], "reason": "x"}],
        "sets": [{"id": "set-1", "missing": [], "extra": [], "order_correct": True}],
        "citations": {"correct": 1, "required": 1, "wrong_branch": False},
        "contradictions": [],
        "unsupported_claims": [],
        "routing": {"required_tools_used": True, "notes": ""},
        "confidence": "LOW",
    }
    score = score_question(_gold(), _candidate(), JudgeOutput.from_dict(raw))
    assert score.status == "REJUDGE_REQUIRED"
    assert score.combined is None


def test_second_judges_must_agree_on_more_than_facts() -> None:
    score = score_question(
        _gold(),
        _candidate(),
        _judgment(),
        second_judgment=_judgment(extra=["gamma"]),
    )
    assert score.status == "DISPUTED"
    assert score.combined is None


def test_citation_denominator_must_match_gold() -> None:
    raw = {
        "question_id": "q-1",
        "facts": [{"id": "fact-1", "status": "pass", "evidence": [], "reason": "x"}],
        "sets": [{"id": "set-1", "missing": [], "extra": [], "order_correct": True}],
        "citations": {"correct": 0, "required": 0, "wrong_branch": False},
        "contradictions": [],
        "unsupported_claims": [],
        "routing": {"required_tools_used": True, "notes": ""},
        "confidence": "HIGH",
    }
    with pytest.raises(ValidationError, match="citations.required"):
        score_question(_gold(), _candidate(), JudgeOutput.from_dict(raw))


def test_set_diagnostics_must_reference_gold_members() -> None:
    with pytest.raises(ValidationError, match="missing members"):
        score_question(_gold(), _candidate(), _judgment(missing=["unknown"]))


def test_set_precision_uses_found_required_members() -> None:
    score = score_question(
        _gold(),
        _candidate(),
        _judgment(missing=["beta"], extra=["gamma"]),
    )
    assert score.set_precision == Decimal("0.5")


def test_candidate_repository_and_branch_metadata_must_match_evidence() -> None:
    raw = {
        "question_id": "q-1",
        "answer": "alpha",
        "client": "client",
        "repositories": ["repo"],
        "branches": ["main"],
        "model": "GitHub Copilot",
        "session_id": "session",
        "timestamp": "2026-07-15T00:00:00Z",
        "tool_trace": [],
        "evidence": [{"repo": "other", "branch": "release", "file_path": "config.yaml"}],
        "duration_ms": 1,
        "retrieval_errors": [],
        "unavailable_tools": [],
    }
    with pytest.raises(ValidationError, match="evidence repositories"):
        score_question(_gold(), CandidateArtifact.from_dict(raw), _judgment())


def test_reordered_equivalent_judgments_are_not_disputed() -> None:
    first = _judgment()
    raw = {
        "question_id": "q-1",
        "facts": [{"id": "fact-1", "status": "pass", "evidence": [], "reason": "other wording"}],
        "sets": [{"id": "set-1", "missing": [], "extra": [], "order_correct": True}],
        "citations": {"correct": 1, "required": 1, "wrong_branch": False},
        "contradictions": [],
        "unsupported_claims": [],
        "routing": {"required_tools_used": True, "notes": "other wording"},
        "confidence": "HIGH",
    }
    score = score_question(_gold(), _candidate(), first, second_judgment=JudgeOutput.from_dict(raw))
    assert score.status == "SCORED"


def test_order_flag_disagreement_is_ignored_for_order_insensitive_set() -> None:
    raw = {
        "id": "q-1",
        "client": "client",
        "category": "structural",
        "question": "q",
        "scope": {"repos": ["repo"], "branches": ["main"]},
        "source_snapshot": {"repo": {"main": "a" * 40}},
        "canonical_answer": "a",
        "required_facts": [{
            "id": "fact-1", "description": "a", "accepted_values": ["a"],
            "match": "exact", "critical": False,
        }],
        "required_sets": [{
            "id": "set-1", "members": ["alpha", "beta"],
            "order_sensitive": False, "allow_extras": False,
        }],
        "forbidden_claims": [],
        "required_evidence": [{"repo": "repo", "branch": "main", "file_path": "config.yaml"}],
        "expected_routing": {"required_tools": ["hivemind_read_file"], "forbidden_shortcuts": []},
        "status": "ACTIVE",
        "active": True,
    }
    score = score_question(
        GoldQuestion.from_dict(raw),
        _candidate(),
        _judgment(order_correct=True),
        second_judgment=_judgment(order_correct=False),
    )
    assert score.status == "SCORED"


def test_zero_evidence_branch_overlap_requires_rejudge() -> None:
    score = score_question(_gold(), _candidate(branch="release"), _judgment())
    assert score.status == "REJUDGE_REQUIRED"


def test_low_confidence_second_judgment_remains_unscored() -> None:
    raw = {
        "question_id": "q-1",
        "facts": [{"id": "fact-1", "status": "pass", "evidence": [], "reason": "x"}],
        "sets": [{"id": "set-1", "missing": [], "extra": [], "order_correct": True}],
        "citations": {"correct": 1, "required": 1, "wrong_branch": False},
        "contradictions": [],
        "unsupported_claims": [],
        "routing": {"required_tools_used": True, "notes": ""},
        "confidence": "LOW",
    }
    score = score_question(
        _gold(),
        _candidate(),
        _judgment(),
        second_judgment=JudgeOutput.from_dict(raw),
    )
    assert score.status == "REJUDGE_REQUIRED"


def test_critical_partial_requires_confirmation_and_cap() -> None:
    partial = _judgment(fact_status="partial")
    pending = score_question(_gold(critical=True, match="semantic"), _candidate(), partial)
    confirmed = score_question(
        _gold(critical=True, match="semantic"),
        _candidate(),
        partial,
        second_judgment=partial,
    )
    assert pending.status == "REJUDGE_REQUIRED"
    assert confirmed.combined == Decimal("0.5")


def test_required_set_member_cannot_be_extra() -> None:
    with pytest.raises(ValidationError, match="extra members"):
        score_question(_gold(), _candidate(), _judgment(extra=["alpha"]))


def test_integrity_wording_differences_are_not_material_disputes() -> None:
    first = _judgment(contradictions=["first wording"], unsupported=["first unsupported wording"])
    second = _judgment(contradictions=["second wording"], unsupported=["second unsupported wording"])
    diagnostics = compare_judgments(_gold(), first, second)
    assert diagnostics.raw_disagreement is True
    assert diagnostics.material_disagreement is False
    assert diagnostics.dimensions == ()
    score = score_question(_gold(), _candidate(), first, second_judgment=second)
    assert score.status == "SCORED"
    assert score.integrity_score == Decimal("0")


def test_integrity_presence_difference_is_material() -> None:
    diagnostics = compare_judgments(_gold(), _judgment(), _judgment(unsupported=["unsupported"]))
    assert diagnostics.material_disagreement is True
    assert diagnostics.dimensions == ("unsupported_claims",)
    score = score_question(
        _gold(),
        _candidate(),
        _judgment(),
        second_judgment=_judgment(unsupported=["unsupported"]),
    )
    assert score.status == "DISPUTED"
    assert score.disagreement_dimensions == ("unsupported_claims",)


def test_adjudication_resolves_material_dispute_authoritatively() -> None:
    score = score_question(
        _gold(match="semantic"),
        _candidate(),
        _judgment(fact_status="pass"),
        second_judgment=_judgment(fact_status="fail"),
        adjudication=_adjudication(_judgment(fact_status="partial")),
    )
    assert score.status == "ADJUDICATED"
    assert score.original_status == "DISPUTED"
    assert score.fact_score == Decimal("0.5")
    assert score.adjudicator == "reviewer@example.com"
    assert score.adjudicated_at == "2026-08-05T20:00:00Z"
    assert score.adjudication_rationale == "Resolved from pinned source."


def test_adjudication_resolves_rejudge_required() -> None:
    score = score_question(
        _gold(),
        _candidate(),
        _judgment(confidence="LOW"),
        adjudication=_adjudication(),
    )
    assert score.status == "ADJUDICATED"
    assert score.original_status == "REJUDGE_REQUIRED"
    assert score.combined == Decimal("1")


def test_adjudication_cannot_target_already_scored_question() -> None:
    with pytest.raises(ValidationError, match="already resolves to SCORED"):
        score_question(_gold(), _candidate(), _judgment(), adjudication=_adjudication())


def test_duplicate_gold_evidence_is_rejected() -> None:
    raw = {
        "id": "q-1",
        "client": "client",
        "category": "structural",
        "question": "q",
        "scope": {"repos": ["repo"], "branches": ["main"]},
        "source_snapshot": {"repo": {"main": "a" * 40}},
        "canonical_answer": "a",
        "required_facts": [{
            "id": "fact-1", "description": "a", "accepted_values": ["a"],
            "match": "exact", "critical": False,
        }],
        "required_sets": [{
            "id": "set-1", "members": ["alpha", "beta"],
            "order_sensitive": True, "allow_extras": False,
        }],
        "forbidden_claims": [],
        "required_evidence": [
            {"repo": "repo", "branch": "main", "file_path": "config.yaml"},
            {"repo": "repo", "branch": "main", "file_path": "config.yaml"},
        ],
        "expected_routing": {"required_tools": ["hivemind_read_file"], "forbidden_shortcuts": []},
        "status": "ACTIVE",
        "active": True,
    }
    with pytest.raises(ValidationError, match="duplicate gold evidence"):
        score_question(GoldQuestion.from_dict(raw), _candidate(), _judgment())


# ---------------------------------------------------------------------------
# Deterministic exact-fact reconciliation (evaluation v1.2.0)
# ---------------------------------------------------------------------------


def test_exact_literal_present_overrides_judge_partial_to_pass() -> None:
    score = score_question(_gold(), _candidate(), _judgment(fact_status="partial"))
    assert score.fact_score == Decimal("1")


def test_exact_literal_present_overrides_judge_fail_to_pass() -> None:
    score = score_question(_gold(), _candidate(), _judgment(fact_status="fail"))
    assert score.fact_score == Decimal("1")


def test_exact_literal_absent_caps_judge_pass_at_partial() -> None:
    score = score_question(
        _gold(),
        _candidate(answer="something else entirely"),
        _judgment(fact_status="pass"),
    )
    assert score.fact_score == Decimal("0.5")


def test_exact_literal_absent_keeps_judge_fail() -> None:
    judgment = _judgment(fact_status="fail")
    score = score_question(
        _gold(),
        _candidate(answer="something else entirely"),
        judgment,
        second_judgment=judgment,
    )
    assert score.fact_score == Decimal("0")


def test_exact_match_ignores_all_whitespace() -> None:
    # Accepted literal "alpha" cannot show whitespace variance, so use a
    # spaced literal via a custom gold fact against a compacted answer.
    gold = GoldQuestion.from_dict({
        "id": "q-1", "client": "client", "category": "structural",
        "question": "?", "scope": {"repos": ["repo"], "branches": ["main"]},
        "source_snapshot": {"repo": {"main": "a" * 40}},
        "canonical_answer": "restapi = {",
        "required_facts": [{
            "id": "fact-1", "description": "x",
            "accepted_values": ["restapi = {"], "match": "exact", "critical": False,
        }],
        "required_sets": [{
            "id": "set-1", "members": ["alpha", "beta"],
            "order_sensitive": True, "allow_extras": False,
        }],
        "forbidden_claims": [],
        "required_evidence": [{"repo": "repo", "branch": "main", "file_path": "config.yaml"}],
        "expected_routing": {"required_tools": ["hivemind_read_file"], "forbidden_shortcuts": []},
        "status": "ACTIVE", "active": True,
    })
    score = score_question(
        gold,
        _candidate(answer="the block is restapi={ and beta"),
        _judgment(fact_status="partial"),
    )
    assert score.fact_score == Decimal("1")


def test_case_insensitive_match_ignores_case() -> None:
    score = score_question(
        _gold(match="case_insensitive"),
        _candidate(answer="ALPHA and beta"),
        _judgment(fact_status="partial"),
    )
    assert score.fact_score == Decimal("1")


def test_exact_match_is_case_sensitive() -> None:
    score = score_question(
        _gold(),
        _candidate(answer="ALPHA and beta"),
        _judgment(fact_status="partial"),
    )
    assert score.fact_score == Decimal("0.5")


def test_semantic_and_numeric_facts_stay_judge_graded() -> None:
    semantic = score_question(
        _gold(match="semantic"), _candidate(), _judgment(fact_status="partial"),
    )
    numeric = score_question(
        _gold(match="numeric"), _candidate(), _judgment(fact_status="partial"),
    )
    assert semantic.fact_score == Decimal("0.5")
    assert numeric.fact_score == Decimal("0.5")


def test_literal_formatting_dispute_dissolves_after_normalization() -> None:
    # Judges split pass vs partial over quote style; the literal IS present,
    # so both normalize to pass and the question scores instead of DISPUTED.
    score = score_question(
        _gold(),
        _candidate(),
        _judgment(fact_status="pass"),
        second_judgment=_judgment(fact_status="partial"),
    )
    assert score.status == "SCORED"
    assert score.fact_score == Decimal("1")


def test_normalization_applies_to_adjudication_judgment() -> None:
    # Literal absent from the answer: the first judge's pass caps to partial,
    # the second judge's fail stands (partial vs fail -> genuine dispute), and
    # the adjudicator's pass is ALSO capped to partial by the same
    # deterministic check -- normalization covers all three judgment sources.
    score = score_question(
        _gold(),
        _candidate(answer="something else entirely"),
        _judgment(fact_status="pass"),
        second_judgment=_judgment(fact_status="fail"),
        adjudication=_adjudication(_judgment(fact_status="pass")),
    )
    assert score.status == "ADJUDICATED"
    assert score.fact_score == Decimal("0.5")


# ---------------------------------------------------------------------------
# Evidence granularity (evaluation v1.2.0)
# ---------------------------------------------------------------------------


def test_file_level_citation_earns_full_credit_against_line_pinned_gold() -> None:
    score = score_question(
        _gold(evidence_lines=(10, 12)),
        _candidate(),
        _judgment(),
    )
    assert score.evidence_score == Decimal("1")


def test_overlapping_line_span_earns_full_credit() -> None:
    score = score_question(
        _gold(evidence_lines=(10, 12)),
        _candidate(evidence_lines=(12, 20)),
        _judgment(),
    )
    assert score.evidence_score == Decimal("1")


def test_non_overlapping_line_span_earns_half_credit() -> None:
    score = score_question(
        _gold(evidence_lines=(10, 12)),
        _candidate(evidence_lines=(200, 210)),
        _judgment(),
    )
    assert score.evidence_score == Decimal("0.5")


def test_wrong_file_still_earns_no_evidence_credit() -> None:
    candidate = CandidateArtifact.from_dict({
        "question_id": "q-1",
        "answer": "alpha and beta",
        "client": "client",
        "repositories": ["repo"],
        "branches": ["main"],
        "model": "GitHub Copilot",
        "session_id": "session",
        "timestamp": "2026-07-15T00:00:00Z",
        "tool_trace": [{
            "tool": "hivemind_read_file", "args": {}, "result_metadata": {},
            "duration_ms": 1, "error": None,
        }],
        "evidence": [{"repo": "repo", "branch": "main", "file_path": "other.yaml"}],
        "duration_ms": 1,
        "retrieval_errors": [],
        "unavailable_tools": [],
    })
    score = score_question(_gold(evidence_lines=(10, 12)), candidate, _judgment())
    assert score.evidence_score == Decimal("0")
