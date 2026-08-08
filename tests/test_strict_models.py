"""Tests for benchmarks.strict.models — spec-compliant schema validation."""

from __future__ import annotations

import copy
from decimal import Decimal
from types import MappingProxyType

import pytest

from benchmarks.strict.models import (
    Adjudication,
    CandidateArtifact,
    CitationJudgment,
    EvidenceRef,
    FactJudgment,
    GoldQuestion,
    JudgeOutput,
    RoutingJudgment,
    ScoringConfig,
    SetJudgment,
    ToolTrace,
    ValidationError,
)

SHA40 = "a" * 40
SHA40_B = "b" * 40
FP64 = "f" * 64


def _make_fact(fid: str = "fact-1") -> dict:
    return {
        "id": fid,
        "description": "Deploy stage deploys the service",
        "accepted_values": ["Deploy"],
        "match": "exact",
        "critical": True,
    }


def _make_set(sid: str = "set-1") -> dict:
    return {
        "id": sid,
        "members": ["stage-A", "stage-B"],
        "order_sensitive": False,
        "allow_extras": True,
    }


def _make_evidence(repo: str = "pipelines", branch: str = "main", **overrides: object) -> dict:
    base: dict = {"repo": repo, "branch": branch, "file_path": "deploy/pipeline.yaml"}
    base.update(overrides)
    return base


def _valid_gold() -> dict:
    return {
        "id": "q-001",
        "client": "acme",
        "category": "structural",
        "question": "Which stage deploys the service?",
        "scope": {"repos": ["pipelines"], "branches": ["main"]},
        "source_snapshot": {"pipelines": {"main": SHA40}},
        "canonical_answer": "The Deploy stage deploys the service.",
        "required_facts": [_make_fact("fact-1"), _make_fact("fact-2")],
        "required_sets": [_make_set()],
        "forbidden_claims": ["It uses ArgoCD"],
        "required_evidence": [_make_evidence()],
        "expected_routing": {
            "required_tools": ["hivemind_hti_get_skeleton"],
            "forbidden_shortcuts": ["hivemind_query_memory"],
        },
        "scoring": {"critical_error_cap": 0.5},
    }


def _valid_judge() -> dict:
    return {
        "question_id": "q-001",
        "facts": [{"id": "fact-1", "status": "pass", "evidence": ["file.yaml:L10"], "reason": "Match"}],
        "sets": [{"id": "set-1", "missing": [], "extra": [], "order_correct": True}],
        "citations": {"correct": 3, "required": 4, "wrong_branch": False},
        "contradictions": [],
        "unsupported_claims": [],
        "routing": {"required_tools_used": True, "notes": "All tools used"},
        "confidence": "HIGH",
    }


def _valid_adjudication() -> dict:
    return {
        "question_id": "q-001",
        "judgment": _valid_judge(),
        "adjudicator": "reviewer@example.com",
        "timestamp": "2026-08-05T20:00:00Z",
        "rationale": "Resolved exact-match interpretation from pinned source.",
    }


def _make_tool_trace(**overrides: object) -> dict:
    base: dict = {
        "tool": "query_memory",
        "args": {"query": "test"},
        "result_metadata": {"count": 5},
        "duration_ms": 200,
        "error": None,
    }
    base.update(overrides)
    return base


def _valid_candidate() -> dict:
    return {
        "question_id": "q-1",
        "answer": "The answer is X.",
        "client": "acme",
        "repositories": ["pipelines"],
        "branches": ["main"],
        "model": "gpt-4",
        "session_id": "sess-001",
        "timestamp": "2026-07-15T10:00:00Z",
        "tool_trace": [_make_tool_trace()],
        "evidence": [_make_evidence()],
        "duration_ms": 1500,
        "retrieval_errors": [],
        "unavailable_tools": [],
    }


# ── 1. Valid full record + judge ────────────────────────────────────────────


def test_valid_full_approved_record_and_judge() -> None:
    q = GoldQuestion.from_dict(_valid_gold())
    assert q.id == "q-001"
    assert q.client == "acme"
    assert q.category == "structural"
    assert q.scope.repos == ("pipelines",)
    assert q.scope.branches == ("main",)
    assert q.source_snapshot == {"pipelines": {"main": SHA40}}
    assert q.required_facts[0].accepted_values == ("Deploy",)
    assert q.required_sets[0].members == ("stage-A", "stage-B")
    assert q.forbidden_claims == ("It uses ArgoCD",)
    assert q.required_evidence[0].repo == "pipelines"
    assert q.expected_routing.required_tools == ("hivemind_hti_get_skeleton",)
    assert q.scoring.critical_error_cap == 0.5
    assert q.active is True
    assert q.status == "ACTIVE"
    assert q.blocked_reason is None

    j = JudgeOutput.from_dict(_valid_judge())
    assert j.question_id == "q-001"
    assert j.facts[0].status == "pass"
    assert j.sets[0].order_correct is True
    assert j.citations.correct == 3
    assert j.citations.wrong_branch is False
    assert j.routing.required_tools_used is True
    assert j.confidence == "HIGH"


# ── 2. Missing required_facts ──────────────────────────────────────────────


def test_missing_required_facts_rejected() -> None:
    record = _valid_gold()
    del record["required_facts"]
    with pytest.raises(ValidationError, match="required_facts: field is required"):
        GoldQuestion.from_dict(record)


# ── 3. Duplicate fact and set IDs ──────────────────────────────────────────


def test_duplicate_fact_ids_rejected() -> None:
    record = _valid_gold()
    record["required_facts"] = [_make_fact("dup"), _make_fact("dup")]
    with pytest.raises(ValidationError, match="duplicate ID 'dup'"):
        GoldQuestion.from_dict(record)


def test_duplicate_set_ids_rejected() -> None:
    record = _valid_gold()
    record["required_sets"] = [_make_set("s"), _make_set("s")]
    with pytest.raises(ValidationError, match="duplicate ID 's'"):
        GoldQuestion.from_dict(record)


# ── 4. Invalid category ───────────────────────────────────────────────────


def test_invalid_category_rejected() -> None:
    record = _valid_gold()
    record["category"] = "configuration"
    with pytest.raises(ValidationError, match="category: must be one of"):
        GoldQuestion.from_dict(record)


# ── 5. SHA mapping ────────────────────────────────────────────────────────


def test_bad_source_snapshot_sha_rejected() -> None:
    record = _valid_gold()
    record["source_snapshot"] = {"pipelines": {"main": "xyz"}}
    with pytest.raises(ValidationError, match="must be a 40-character hexadecimal SHA"):
        GoldQuestion.from_dict(record)


# ── 6. Missing snapshot repo ──────────────────────────────────────────────


def test_missing_snapshot_for_scope_repo() -> None:
    record = _valid_gold()
    record["scope"] = {"repos": ["pipelines", "terraform"], "branches": ["main"]}
    record["source_snapshot"] = {"pipelines": {"main": SHA40}}
    # Only pipelines has a snapshot
    with pytest.raises(ValidationError, match="missing snapshot for scope repo 'terraform'"):
        GoldQuestion.from_dict(record)


# ── 7. Extra snapshot repo ────────────────────────────────────────────────


def test_extra_snapshot_repo_not_in_scope() -> None:
    record = _valid_gold()
    record["source_snapshot"]["extra_repo"] = {"main": SHA40_B}
    with pytest.raises(ValidationError, match="extra snapshot repo 'extra_repo' not in scope"):
        GoldQuestion.from_dict(record)


# ── 8. Evidence scope validation ──────────────────────────────────────────


def test_evidence_repo_outside_scope_rejected() -> None:
    record = _valid_gold()
    record["required_evidence"] = [_make_evidence(repo="unknown_repo")]
    with pytest.raises(ValidationError, match="not in scope repos"):
        GoldQuestion.from_dict(record)


def test_evidence_branch_outside_scope_rejected() -> None:
    record = _valid_gold()
    record["required_evidence"] = [_make_evidence(branch="develop")]
    with pytest.raises(ValidationError, match="not in scope branches"):
        GoldQuestion.from_dict(record)


# ── 9. Optional lines — valid, and partial/invalid ranges ────────────────


def test_evidence_without_lines_is_valid() -> None:
    ev = EvidenceRef.from_dict(_make_evidence())
    assert ev.line_start is None
    assert ev.line_end is None


def test_evidence_with_valid_lines() -> None:
    ev = EvidenceRef.from_dict(_make_evidence(line_start=10, line_end=20))
    assert ev.line_start == 10
    assert ev.line_end == 20


def test_evidence_partial_lines_rejected() -> None:
    with pytest.raises(ValidationError, match="both be present or both absent"):
        EvidenceRef.from_dict(_make_evidence(line_start=5))


def test_evidence_invalid_line_range_rejected() -> None:
    with pytest.raises(ValidationError, match="must be >= line_start"):
        EvidenceRef.from_dict(_make_evidence(line_start=20, line_end=10))


def test_evidence_zero_line_rejected() -> None:
    with pytest.raises(ValidationError, match="must be positive"):
        EvidenceRef.from_dict(_make_evidence(line_start=0, line_end=5))


# ── 10. Scoring cap ──────────────────────────────────────────────────────


@pytest.mark.parametrize("cap", [-0.01, 1.01])
def test_scoring_cap_out_of_range(cap: float) -> None:
    with pytest.raises(ValidationError, match="must be between 0 and 1"):
        ScoringConfig.from_dict({"critical_error_cap": cap})


def test_scoring_cap_boundary_values() -> None:
    assert ScoringConfig.from_dict({"critical_error_cap": 0}).critical_error_cap == Decimal("0")
    assert ScoringConfig.from_dict({"critical_error_cap": 1}).critical_error_cap == Decimal("1")


def test_scoring_cap_preserves_exact_decimal_string() -> None:
    cap = "0.3333333333333333333333333333"
    assert ScoringConfig.from_dict({"critical_error_cap": cap}).critical_error_cap == Decimal(cap)


# ── 11. Invalid judgment ─────────────────────────────────────────────────


def test_invalid_fact_judgment_status_rejected() -> None:
    judge = _valid_judge()
    judge["facts"][0]["status"] = "unknown"
    with pytest.raises(ValidationError, match="status: must be one of"):
        JudgeOutput.from_dict(judge)


def test_citation_judgment_negative_correct_rejected() -> None:
    with pytest.raises(ValidationError, match="correct: must be >= 0"):
        CitationJudgment.from_dict({"correct": -1, "required": 3, "wrong_branch": False})


def test_citation_judgment_negative_required_rejected() -> None:
    with pytest.raises(ValidationError, match="required: must be >= 0"):
        CitationJudgment.from_dict({"correct": 0, "required": -1, "wrong_branch": False})


# ── 12. Candidate — all fields required, ToolTrace validation ───────────


def test_valid_complete_candidate() -> None:
    c = CandidateArtifact.from_dict(_valid_candidate())
    assert c.question_id == "q-1"
    assert c.answer == "The answer is X."
    assert c.client == "acme"
    assert c.repositories == ("pipelines",)
    assert c.branches == ("main",)
    assert c.model == "gpt-4"
    assert c.session_id == "sess-001"
    assert c.timestamp == "2026-07-15T10:00:00Z"
    assert len(c.tool_trace) == 1
    assert c.tool_trace[0].tool == "query_memory"
    assert c.tool_trace[0].args == {"query": "test"}
    assert c.tool_trace[0].result_metadata == {"count": 5}
    assert c.tool_trace[0].duration_ms == 200
    assert c.tool_trace[0].error is None
    assert len(c.evidence) == 1
    assert c.duration_ms == 1500
    assert c.retrieval_errors == ()
    assert c.unavailable_tools == ()


def test_candidate_negative_duration_rejected() -> None:
    record = _valid_candidate()
    record["duration_ms"] = -1
    with pytest.raises(ValidationError, match="must be >= 0"):
        CandidateArtifact.from_dict(record)


@pytest.mark.parametrize(
    "field",
    [
        "question_id",
        "answer",
        "client",
        "repositories",
        "branches",
        "model",
        "session_id",
        "timestamp",
        "tool_trace",
        "evidence",
        "duration_ms",
        "retrieval_errors",
        "unavailable_tools",
    ],
)
def test_candidate_missing_required_field_rejected(field: str) -> None:
    record = _valid_candidate()
    del record[field]
    with pytest.raises(ValidationError, match=f"{field}: field is required"):
        CandidateArtifact.from_dict(record)


def test_candidate_with_empty_optional_tuples() -> None:
    c = CandidateArtifact.from_dict(_valid_candidate())
    assert c.retrieval_errors == ()
    assert c.unavailable_tools == ()


def test_candidate_with_populated_errors_and_tools() -> None:
    record = _valid_candidate()
    record["retrieval_errors"] = ["timeout on query_memory"]
    record["unavailable_tools"] = ["hivemind_hti_get_skeleton"]
    c = CandidateArtifact.from_dict(record)
    assert c.retrieval_errors == ("timeout on query_memory",)
    assert c.unavailable_tools == ("hivemind_hti_get_skeleton",)


# ── 13. Routing judgment ─────────────────────────────────────────────────


def test_routing_judgment_parses() -> None:
    rj = RoutingJudgment.from_dict({"required_tools_used": False, "notes": "Skipped HTI"})
    assert rj.required_tools_used is False
    assert rj.notes == "Skipped HTI"


def test_routing_judgment_bool_required() -> None:
    with pytest.raises(ValidationError, match="must be a boolean"):
        RoutingJudgment.from_dict({"required_tools_used": "yes", "notes": ""})


# ── 14. Fingerprint ──────────────────────────────────────────────────────


def test_valid_fingerprint() -> None:
    ev = EvidenceRef.from_dict(_make_evidence(fingerprint=FP64))
    assert ev.fingerprint == FP64


def test_invalid_fingerprint_rejected() -> None:
    with pytest.raises(ValidationError, match="64-character hexadecimal"):
        EvidenceRef.from_dict(_make_evidence(fingerprint="short"))


# ── 15. Blocked status / active iff ACTIVE ───────────────────────────────


def test_blocked_requires_active_false() -> None:
    record = _valid_gold()
    record["status"] = "BLOCKED"
    record["blocked_reason"] = "Data not available"
    # active defaults to True, which contradicts BLOCKED
    with pytest.raises(ValidationError, match="active: must be false when status is BLOCKED"):
        GoldQuestion.from_dict(record)


def test_blocked_requires_reason() -> None:
    record = _valid_gold()
    record["status"] = "BLOCKED"
    record["active"] = False
    with pytest.raises(ValidationError, match="required when status is BLOCKED"):
        GoldQuestion.from_dict(record)


def test_blocked_with_reason_parses() -> None:
    record = _valid_gold()
    record["status"] = "BLOCKED"
    record["active"] = False
    record["blocked_reason"] = "Data not available yet"
    q = GoldQuestion.from_dict(record)
    assert q.status == "BLOCKED"
    assert q.active is False
    assert q.blocked_reason == "Data not available yet"


def test_active_with_reason_rejected() -> None:
    record = _valid_gold()
    record["blocked_reason"] = "Should not be here"
    with pytest.raises(ValidationError, match="must not be present when status is ACTIVE"):
        GoldQuestion.from_dict(record)


def test_active_false_status_active_rejected() -> None:
    record = _valid_gold()
    record["active"] = False
    with pytest.raises(ValidationError, match="active: must be true when status is ACTIVE"):
        GoldQuestion.from_dict(record)


# ── 16. Boolean type enforcement ─────────────────────────────────────────


def test_bool_field_rejects_non_bool() -> None:
    record = _valid_gold()
    record["active"] = 1  # int, not bool
    with pytest.raises(ValidationError, match="must be a boolean"):
        GoldQuestion.from_dict(record)


# ── 17. List type enforcement ────────────────────────────────────────────


def test_required_facts_must_be_list() -> None:
    record = _valid_gold()
    record["required_facts"] = "not-a-list"
    with pytest.raises(ValidationError, match="must be a list"):
        GoldQuestion.from_dict(record)


# ── 18. Inherited_from on evidence ───────────────────────────────────────


def test_evidence_inherited_from() -> None:
    ev = EvidenceRef.from_dict(_make_evidence(inherited_from="main"))
    assert ev.inherited_from == "main"


# ── 19. Gold key omissions (Finding 1) ──────────────────────────────────


def test_empty_required_facts_rejected() -> None:
    record = _valid_gold()
    record["required_facts"] = []
    with pytest.raises(ValidationError, match="required_facts: must not be empty"):
        GoldQuestion.from_dict(record)


@pytest.mark.parametrize(
    "key",
    [
        "required_sets",
        "forbidden_claims",
        "required_evidence",
        "expected_routing",
    ],
)
def test_gold_key_omission_rejected(key: str) -> None:
    record = _valid_gold()
    del record[key]
    with pytest.raises(ValidationError, match=f"{key}: field is required"):
        GoldQuestion.from_dict(record)


def test_gold_explicit_empty_values_accepted() -> None:
    record = _valid_gold()
    record["required_sets"] = []
    record["forbidden_claims"] = []
    # required_evidence cannot be empty for ACTIVE questions
    record["expected_routing"] = {}
    q = GoldQuestion.from_dict(record)
    assert q.required_sets == ()
    assert q.forbidden_claims == ()
    assert q.expected_routing.required_tools == ()
    assert q.expected_routing.forbidden_shortcuts == ()


# ── 20. Judge field omissions (Finding 2) ────────────────────────────────


def test_fact_judgment_missing_evidence_rejected() -> None:
    with pytest.raises(ValidationError, match="evidence: field is required"):
        FactJudgment.from_dict({"id": "f1", "status": "pass", "reason": "ok"})


def test_fact_judgment_missing_reason_rejected() -> None:
    with pytest.raises(ValidationError, match="reason: field is required"):
        FactJudgment.from_dict({"id": "f1", "status": "pass", "evidence": ["x"]})


def test_set_judgment_missing_missing_rejected() -> None:
    with pytest.raises(ValidationError, match="missing: field is required"):
        SetJudgment.from_dict({"id": "s1", "extra": [], "order_correct": True})


def test_set_judgment_missing_extra_rejected() -> None:
    with pytest.raises(ValidationError, match="extra: field is required"):
        SetJudgment.from_dict({"id": "s1", "missing": [], "order_correct": True})


@pytest.mark.parametrize(
    "field",
    [
        "facts",
        "sets",
        "citations",
        "contradictions",
        "unsupported_claims",
        "routing",
        "confidence",
    ],
)
def test_judge_missing_required_field_rejected(field: str) -> None:
    record = _valid_judge()
    del record[field]
    with pytest.raises(ValidationError, match=f"{field}: field is required"):
        JudgeOutput.from_dict(record)


def test_judge_empty_lists_accepted() -> None:
    record = _valid_judge()
    record["sets"] = []
    record["contradictions"] = []
    record["unsupported_claims"] = []
    j = JudgeOutput.from_dict(record)
    assert j.sets == ()
    assert j.contradictions == ()
    assert j.unsupported_claims == ()


# ── 21. ToolTrace validation (Finding 3) ─────────────────────────────────


def test_tool_trace_valid() -> None:
    tt = ToolTrace.from_dict(_make_tool_trace())
    assert tt.tool == "query_memory"
    assert tt.args == {"query": "test"}
    assert tt.result_metadata == {"count": 5}
    assert tt.duration_ms == 200
    assert tt.error is None


@pytest.mark.parametrize(
    "field",
    [
        "tool",
        "args",
        "result_metadata",
        "duration_ms",
        "error",
    ],
)
def test_tool_trace_missing_field_rejected(field: str) -> None:
    record = _make_tool_trace()
    del record[field]
    with pytest.raises(ValidationError, match=f"{field}: field is required"):
        ToolTrace.from_dict(record)


def test_tool_trace_negative_duration_rejected() -> None:
    with pytest.raises(ValidationError, match="must be >= 0"):
        ToolTrace.from_dict(_make_tool_trace(duration_ms=-1))


def test_tool_trace_error_null_accepted() -> None:
    tt = ToolTrace.from_dict(_make_tool_trace(error=None))
    assert tt.error is None


def test_tool_trace_error_string_accepted() -> None:
    tt = ToolTrace.from_dict(_make_tool_trace(error="connection timeout"))
    assert tt.error == "connection timeout"


def test_tool_trace_args_must_be_mapping() -> None:
    with pytest.raises(ValidationError, match="args: must be an object"):
        ToolTrace.from_dict(_make_tool_trace(args="not-a-mapping"))


def test_tool_trace_result_metadata_must_be_mapping() -> None:
    with pytest.raises(ValidationError, match="result_metadata: must be an object"):
        ToolTrace.from_dict(_make_tool_trace(result_metadata="not-a-mapping"))


# ── 22. source_snapshot multi-branch per repo ────────────────────────────


def test_snapshot_multi_branch_same_repo() -> None:
    record = _valid_gold()
    record["scope"] = {"repos": ["pipelines"], "branches": ["main", "develop"]}
    record["source_snapshot"] = {"pipelines": {"main": SHA40, "develop": SHA40_B}}
    record["required_evidence"] = [_make_evidence(branch="main")]
    q = GoldQuestion.from_dict(record)
    assert q.source_snapshot == {"pipelines": {"main": SHA40, "develop": SHA40_B}}


def test_snapshot_missing_branch_rejected() -> None:
    record = _valid_gold()
    record["scope"] = {"repos": ["pipelines"], "branches": ["main", "develop"]}
    record["source_snapshot"] = {"pipelines": {"main": SHA40}}
    with pytest.raises(ValidationError, match="missing snapshot for scope branch 'develop'"):
        GoldQuestion.from_dict(record)


def test_snapshot_extra_branch_rejected() -> None:
    record = _valid_gold()
    record["source_snapshot"] = {"pipelines": {"main": SHA40, "develop": SHA40_B}}
    with pytest.raises(ValidationError, match="extra snapshot branch 'develop' not in scope"):
        GoldQuestion.from_dict(record)


def test_snapshot_bad_nested_sha_rejected() -> None:
    record = _valid_gold()
    record["source_snapshot"] = {"pipelines": {"main": "not-a-sha"}}
    with pytest.raises(ValidationError, match="must be a 40-character hexadecimal SHA"):
        GoldQuestion.from_dict(record)


def test_snapshot_branch_value_must_be_mapping() -> None:
    record = _valid_gold()
    record["source_snapshot"] = {"pipelines": SHA40}  # flat string, not mapping
    with pytest.raises(ValidationError, match="must be an object"):
        GoldQuestion.from_dict(record)


def test_snapshot_multi_repo_multi_branch() -> None:
    record = _valid_gold()
    record["scope"] = {"repos": ["pipelines", "terraform"], "branches": ["main", "release"]}
    record["source_snapshot"] = {
        "pipelines": {"main": SHA40, "release": SHA40_B},
        "terraform": {"main": SHA40_B, "release": SHA40},
    }
    record["required_evidence"] = [_make_evidence(repo="pipelines", branch="main")]
    q = GoldQuestion.from_dict(record)
    assert set(q.source_snapshot.keys()) == {"pipelines", "terraform"}
    assert set(q.source_snapshot["pipelines"].keys()) == {"main", "release"}
    assert set(q.source_snapshot["terraform"].keys()) == {"main", "release"}


# ── 23. JudgeOutput.facts must be nonempty ───────────────────────────────


def test_judge_empty_facts_rejected() -> None:
    record = _valid_judge()
    record["facts"] = []
    with pytest.raises(ValidationError, match="facts: must not be empty"):
        JudgeOutput.from_dict(record)


# ── 24. CandidateArtifact session_id / timestamp validation ─────────────


def test_candidate_empty_session_id_rejected() -> None:
    record = _valid_candidate()
    record["session_id"] = ""
    with pytest.raises(ValidationError, match="session_id: must not be empty"):
        CandidateArtifact.from_dict(record)


def test_candidate_empty_timestamp_rejected() -> None:
    record = _valid_candidate()
    record["timestamp"] = ""
    with pytest.raises(ValidationError, match="timestamp: must not be empty"):
        CandidateArtifact.from_dict(record)


def test_candidate_invalid_timestamp_rejected() -> None:
    record = _valid_candidate()
    record["timestamp"] = "not-a-date"
    with pytest.raises(ValidationError, match="must be a valid ISO-8601 timestamp"):
        CandidateArtifact.from_dict(record)


def test_candidate_timestamp_trailing_z_accepted() -> None:
    record = _valid_candidate()
    record["timestamp"] = "2026-07-15T10:00:00Z"
    c = CandidateArtifact.from_dict(record)
    assert c.timestamp == "2026-07-15T10:00:00Z"


def test_candidate_timestamp_with_offset_accepted() -> None:
    record = _valid_candidate()
    record["timestamp"] = "2026-07-15T10:00:00+05:30"
    c = CandidateArtifact.from_dict(record)
    assert c.timestamp == "2026-07-15T10:00:00+05:30"


def test_candidate_timestamp_no_timezone_accepted() -> None:
    record = _valid_candidate()
    record["timestamp"] = "2026-07-15T10:00:00"
    c = CandidateArtifact.from_dict(record)
    assert c.timestamp == "2026-07-15T10:00:00"


def test_candidate_empty_model_accepted() -> None:
    record = _valid_candidate()
    record["model"] = ""
    c = CandidateArtifact.from_dict(record)
    assert c.model == ""


# ── 25. ACTIVE requires nonempty required_evidence ───────────────────────


def test_active_empty_evidence_rejected() -> None:
    record = _valid_gold()
    record["required_evidence"] = []
    with pytest.raises(ValidationError, match="required_evidence: must not be empty when status is ACTIVE"):
        GoldQuestion.from_dict(record)


def test_blocked_empty_evidence_accepted() -> None:
    record = _valid_gold()
    record["status"] = "BLOCKED"
    record["active"] = False
    record["blocked_reason"] = "Evidence not yet available"
    record["required_evidence"] = []
    q = GoldQuestion.from_dict(record)
    assert q.required_evidence == ()


# ── 26. Deep immutability — source_snapshot ──────────────────────────────


def test_source_snapshot_immutable_after_parse() -> None:
    raw = _valid_gold()
    input_snap = raw["source_snapshot"]
    q = GoldQuestion.from_dict(raw)
    # Mutate the caller-owned dict after parse
    input_snap["pipelines"]["main"] = "0" * 40
    # Model value must be unchanged
    assert q.source_snapshot["pipelines"]["main"] == SHA40


def test_source_snapshot_not_writable_through_model() -> None:
    q = GoldQuestion.from_dict(_valid_gold())
    with pytest.raises(TypeError):
        q.source_snapshot["pipelines"] = {}  # type: ignore[index]
    with pytest.raises(TypeError):
        q.source_snapshot["pipelines"]["main"] = "0" * 40  # type: ignore[index]


# ── 27. Deep immutability — ToolTrace.args / result_metadata ─────────────


def test_tool_trace_args_immutable_after_parse() -> None:
    raw = _make_tool_trace()
    input_args = raw["args"]
    tt = ToolTrace.from_dict(raw)
    # Mutate caller-owned dict
    input_args["query"] = "mutated"
    assert tt.args["query"] == "test"


def test_tool_trace_args_not_writable_through_model() -> None:
    tt = ToolTrace.from_dict(_make_tool_trace())
    with pytest.raises(TypeError):
        tt.args["query"] = "mutated"  # type: ignore[index]


def test_tool_trace_result_metadata_immutable_after_parse() -> None:
    raw = _make_tool_trace()
    input_meta = raw["result_metadata"]
    tt = ToolTrace.from_dict(raw)
    input_meta["count"] = 999
    assert tt.result_metadata["count"] == 5


def test_tool_trace_result_metadata_not_writable_through_model() -> None:
    tt = ToolTrace.from_dict(_make_tool_trace())
    with pytest.raises(TypeError):
        tt.result_metadata["count"] = 999  # type: ignore[index]


def test_tool_trace_nested_args_deep_frozen() -> None:
    raw = _make_tool_trace(args={"outer": {"inner": "value"}})
    tt = ToolTrace.from_dict(raw)
    # Mutate caller-owned nested dict
    raw["args"]["outer"]["inner"] = "mutated"
    assert tt.args["outer"]["inner"] == "value"
    with pytest.raises(TypeError):
        tt.args["outer"]["inner"] = "mutated"  # type: ignore[index]


def test_tool_trace_mappingproxy_nested_list_deep_frozen_regression() -> None:
    # Regression test: a MappingProxyType wrapping a mapping that contains a
    # nested mutable list must be deeply frozen (copied) so subsequent
    # mutations to the caller-owned list do not affect the parsed model.
    nested: dict = {"nested": []}
    mp = MappingProxyType(nested)
    raw = _make_tool_trace(args=mp, result_metadata={"count": 1})
    # Build the model; this should deep-freeze the MappingProxyType contents
    tt = ToolTrace.from_dict(raw)
    # Mutate the original nested list owned by the caller
    nested["nested"].append("mutated")
    # The model's args must remain unchanged and immutable
    assert tt.args == {"nested": ()}
    with pytest.raises(AttributeError):
        tt.args["nested"].append("x")  # type: ignore[attr-defined]


def test_tool_trace_mappingproxy_nested_tuple_with_mutable_regression() -> None:
    # Regression test: tuple values must be deep-copied as well so that a
    # caller-owned mutable contained inside a tuple cannot mutate the model.
    caller_owned_list: list = []
    mp = MappingProxyType({"nested": (caller_owned_list,)})
    raw = _make_tool_trace(args=mp, result_metadata={"count": 1})
    tt = ToolTrace.from_dict(raw)
    # Mutate the original list after parsing
    caller_owned_list.append("late")
    # Parsed model must not be affected and must be immutable
    assert tt.args == {"nested": ((),)}
    with pytest.raises(AttributeError):
        tt.args["nested"][0].append("x")  # type: ignore[attr-defined]


# ── 28. CitationJudgment correct <= required ─────────────────────────────


def test_citation_correct_exceeds_required_rejected() -> None:
    with pytest.raises(ValidationError, match="correct: must be <= required"):
        CitationJudgment.from_dict({"correct": 5, "required": 2, "wrong_branch": False})


def test_citation_correct_equals_required_accepted() -> None:
    cj = CitationJudgment.from_dict({"correct": 4, "required": 4, "wrong_branch": False})
    assert cj.correct == 4
    assert cj.required == 4


# ── 29. JudgeOutput duplicate fact/set IDs ───────────────────────────────


def test_judge_duplicate_fact_ids_rejected() -> None:
    record = _valid_judge()
    record["facts"].append(dict(record["facts"][0]))
    with pytest.raises(ValidationError, match=r"facts\[1\]\.id: duplicate ID 'fact-1'"):
        JudgeOutput.from_dict(record)


def test_judge_duplicate_set_ids_rejected() -> None:
    record = _valid_judge()
    record["sets"].append(dict(record["sets"][0]))
    with pytest.raises(ValidationError, match=r"sets\[1\]\.id: duplicate ID 'set-1'"):
        JudgeOutput.from_dict(record)


def test_valid_adjudication_is_immutable() -> None:
    adjudication = Adjudication.from_dict(_valid_adjudication())
    assert adjudication.question_id == "q-001"
    assert adjudication.judgment.question_id == "q-001"
    assert adjudication.adjudicator == "reviewer@example.com"
    assert adjudication.timestamp == "2026-08-05T20:00:00Z"
    assert adjudication.rationale.startswith("Resolved exact-match")
    with pytest.raises(AttributeError):
        adjudication.rationale = "changed"  # type: ignore[misc]


@pytest.mark.parametrize("field", ["adjudicator", "rationale"])
def test_adjudication_requires_nonempty_reviewer_metadata(field: str) -> None:
    record = _valid_adjudication()
    record[field] = "  "
    with pytest.raises(ValidationError, match=field):
        Adjudication.from_dict(record)


@pytest.mark.parametrize(
    "timestamp",
    ["not-a-date", "2026-08-05T20:00:00", "2026-08-05T20:00:00+05:30"],
)
def test_adjudication_requires_utc_timestamp(timestamp: str) -> None:
    record = _valid_adjudication()
    record["timestamp"] = timestamp
    with pytest.raises(ValidationError, match="timestamp"):
        Adjudication.from_dict(record)


def test_adjudication_question_id_must_match_judgment() -> None:
    record = _valid_adjudication()
    record["judgment"]["question_id"] = "q-002"
    with pytest.raises(ValidationError, match="must match judgment"):
        Adjudication.from_dict(record)
