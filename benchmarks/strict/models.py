"""Strict benchmark domain models with validation.

All models are frozen dataclasses parsed from dictionaries via ``from_dict``
class methods. Invalid input raises ``ValidationError`` (a ``ValueError``
subclass) with a path-qualified message.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from datetime import datetime, timedelta
from types import MappingProxyType
from typing import Any, Mapping


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

ALLOWED_CATEGORIES = frozenset({"structural", "lifecycle", "branch", "dependency", "negative", "adversarial"})
FACT_MATCH_MODES = frozenset({"exact", "case_insensitive", "numeric", "semantic"})
JUDGMENT_STATUSES = frozenset({"pass", "partial", "fail", "not_verifiable"})
CONFIDENCE_LEVELS = frozenset({"HIGH", "MEDIUM", "LOW"})
ALLOWED_STATUSES = frozenset({"ACTIVE", "BLOCKED"})
SHA_PATTERN = re.compile(r"^[0-9a-fA-F]{40}$")
FINGERPRINT_PATTERN = re.compile(r"^[0-9a-fA-F]{64}$")


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


class ValidationError(ValueError):
    """Raised when input data fails validation."""


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _mapping(value: object, path: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ValidationError(f"{path}: must be an object")
    return value


def _required(data: Mapping[str, Any], key: str, path: str) -> object:
    if key not in data:
        raise ValidationError(f"{path}.{key}: field is required")
    return data[key]


def _string(value: object, path: str, *, nonempty: bool = True) -> str:
    if not isinstance(value, str):
        raise ValidationError(f"{path}: must be a string")
    if nonempty and not value.strip():
        raise ValidationError(f"{path}: must not be empty")
    return value


def _bool(value: object, path: str) -> bool:
    if not isinstance(value, bool):
        raise ValidationError(f"{path}: must be a boolean")
    return value


def _int(value: object, path: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValidationError(f"{path}: must be an integer")
    return value


def _number(value: object, path: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValidationError(f"{path}: must be a number")
    return float(value)


def _string_tuple(value: object, path: str, *, nonempty: bool = False) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise ValidationError(f"{path}: must be a list")
    result = tuple(_string(item, f"{path}[{i}]") for i, item in enumerate(value))
    if nonempty and not result:
        raise ValidationError(f"{path}: must not be empty")
    return result


def _object_list(value: object, path: str) -> list[Mapping[str, Any]]:
    if not isinstance(value, list):
        raise ValidationError(f"{path}: must be a list")
    return [_mapping(item, f"{path}[{i}]") for i, item in enumerate(value)]


def _choice(value: object, path: str, choices: frozenset[str]) -> str:
    parsed = _string(value, path)
    if parsed not in choices:
        allowed = ", ".join(sorted(choices))
        raise ValidationError(f"{path}: must be one of {allowed}")
    return parsed


def _deep_freeze(value: object) -> object:
    """Recursively convert mappings to MappingProxyType, lists to tuples, sets to frozensets."""
    # Treat all Mapping implementations the same: produce a fresh MappingProxyType
    # with deeply frozen values. This ensures that even existing MappingProxyType
    # instances are re-copied so their contained values are recursively frozen
    # (fixes regression where MappingProxyType containing mutable containers
    # could be returned unchanged).
    if isinstance(value, Mapping):
        return MappingProxyType({k: _deep_freeze(v) for k, v in value.items()})
    if isinstance(value, list):
        return tuple(_deep_freeze(item) for item in value)
    if isinstance(value, tuple):
        return tuple(_deep_freeze(item) for item in value)
    if isinstance(value, set):
        return frozenset(_deep_freeze(item) for item in value)
    return value


# ---------------------------------------------------------------------------
# Domain models
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Scope:
    """Defines which repos and branches a question covers."""

    repos: tuple[str, ...]
    branches: tuple[str, ...]

    @classmethod
    def from_dict(cls, data: object, path: str = "scope") -> Scope:
        record = _mapping(data, path)
        repos = _string_tuple(_required(record, "repos", path), f"{path}.repos", nonempty=True)
        branches = _string_tuple(_required(record, "branches", path), f"{path}.branches", nonempty=True)
        return cls(repos=repos, branches=branches)


@dataclass(frozen=True, slots=True)
class ScoringConfig:
    """Per-question scoring configuration."""

    critical_error_cap: Decimal = Decimal("0.5")

    @classmethod
    def from_dict(cls, data: object, path: str = "scoring") -> ScoringConfig:
        record = _mapping(data, path)
        cap_path = f"{path}.critical_error_cap"
        raw_cap = record.get("critical_error_cap", "0.5")
        if isinstance(raw_cap, bool) or not isinstance(raw_cap, (str, int, float, Decimal)):
            raise ValidationError(f"{cap_path}: must be a number")
        try:
            cap = Decimal(str(raw_cap))
        except InvalidOperation:
            raise ValidationError(f"{cap_path}: must be a number")
        if not cap.is_finite():
            raise ValidationError(f"{cap_path}: must be finite")
        if not (Decimal("0") <= cap <= Decimal("1")):
            raise ValidationError(f"{cap_path}: must be between 0 and 1")
        return cls(critical_error_cap=cap)


@dataclass(frozen=True, slots=True)
class EvidenceRef:
    """A reference to a specific location in a repo file."""

    repo: str
    branch: str
    file_path: str
    line_start: int | None = None
    line_end: int | None = None
    structural_path: str | None = None
    fingerprint: str | None = None
    inherited_from: str | None = None

    @classmethod
    def from_dict(cls, data: object, path: str = "evidence") -> EvidenceRef:
        record = _mapping(data, path)
        repo = _string(_required(record, "repo", path), f"{path}.repo")
        branch = _string(_required(record, "branch", path), f"{path}.branch")
        file_path = _string(_required(record, "file_path", path), f"{path}.file_path")

        # Optional line range: both or neither
        has_start = "line_start" in record
        has_end = "line_end" in record
        if has_start != has_end:
            raise ValidationError(f"{path}: line_start and line_end must both be present or both absent")
        line_start: int | None = None
        line_end: int | None = None
        if has_start:
            line_start = _int(record["line_start"], f"{path}.line_start")
            line_end = _int(record["line_end"], f"{path}.line_end")
            if line_start <= 0:
                raise ValidationError(f"{path}.line_start: must be positive")
            if line_end <= 0:
                raise ValidationError(f"{path}.line_end: must be positive")
            if line_end < line_start:
                raise ValidationError(f"{path}.line_end: must be >= line_start")

        structural_path: str | None = None
        if "structural_path" in record:
            structural_path = _string(record["structural_path"], f"{path}.structural_path")

        fingerprint: str | None = None
        if "fingerprint" in record:
            fingerprint = _string(record["fingerprint"], f"{path}.fingerprint")
            if not FINGERPRINT_PATTERN.fullmatch(fingerprint):
                raise ValidationError(f"{path}.fingerprint: must be a 64-character hexadecimal string")

        inherited_from: str | None = None
        if "inherited_from" in record:
            inherited_from = _string(record["inherited_from"], f"{path}.inherited_from")

        return cls(
            repo=repo,
            branch=branch,
            file_path=file_path,
            line_start=line_start,
            line_end=line_end,
            structural_path=structural_path,
            fingerprint=fingerprint,
            inherited_from=inherited_from,
        )


@dataclass(frozen=True, slots=True)
class RequiredFact:
    """A fact that the candidate answer must demonstrate."""

    id: str
    description: str
    accepted_values: tuple[str, ...]
    match: str
    critical: bool

    @classmethod
    def from_dict(cls, data: object, path: str = "required_fact") -> RequiredFact:
        record = _mapping(data, path)
        identifier = _string(_required(record, "id", path), f"{path}.id")
        description = _string(_required(record, "description", path), f"{path}.description")
        accepted_values = _string_tuple(
            _required(record, "accepted_values", path),
            f"{path}.accepted_values",
            nonempty=True,
        )
        match = _choice(_required(record, "match", path), f"{path}.match", FACT_MATCH_MODES)
        critical = _bool(_required(record, "critical", path), f"{path}.critical")
        return cls(
            id=identifier,
            description=description,
            accepted_values=accepted_values,
            match=match,
            critical=critical,
        )


@dataclass(frozen=True, slots=True)
class RequiredSet:
    """A group of members that should appear together."""

    id: str
    members: tuple[str, ...]
    order_sensitive: bool
    allow_extras: bool

    @classmethod
    def from_dict(cls, data: object, path: str = "required_set") -> RequiredSet:
        record = _mapping(data, path)
        identifier = _string(_required(record, "id", path), f"{path}.id")
        members = _string_tuple(_required(record, "members", path), f"{path}.members", nonempty=True)
        order_sensitive = _bool(_required(record, "order_sensitive", path), f"{path}.order_sensitive")
        allow_extras = _bool(_required(record, "allow_extras", path), f"{path}.allow_extras")
        return cls(
            id=identifier,
            members=members,
            order_sensitive=order_sensitive,
            allow_extras=allow_extras,
        )


@dataclass(frozen=True, slots=True)
class RoutingExpectation:
    """Expected and forbidden tool usage."""

    required_tools: tuple[str, ...]
    forbidden_shortcuts: tuple[str, ...]

    @classmethod
    def from_dict(cls, data: object, path: str = "expected_routing") -> RoutingExpectation:
        record = _mapping(data, path)
        required_tools = _string_tuple(record.get("required_tools", []), f"{path}.required_tools")
        forbidden_shortcuts = _string_tuple(record.get("forbidden_shortcuts", []), f"{path}.forbidden_shortcuts")
        return cls(required_tools=required_tools, forbidden_shortcuts=forbidden_shortcuts)


@dataclass(frozen=True, slots=True)
class ToolTrace:
    """A single tool invocation record."""

    tool: str
    args: Mapping[str, Any]
    result_metadata: Mapping[str, Any]
    duration_ms: int
    error: str | None

    @classmethod
    def from_dict(cls, data: object, path: str = "tool_trace_entry") -> ToolTrace:
        record = _mapping(data, path)
        tool = _string(_required(record, "tool", path), f"{path}.tool")
        args = _deep_freeze(_mapping(_required(record, "args", path), f"{path}.args"))
        result_metadata = _deep_freeze(_mapping(_required(record, "result_metadata", path), f"{path}.result_metadata"))
        dur_path = f"{path}.duration_ms"
        duration_ms = _int(_required(record, "duration_ms", path), dur_path)
        if duration_ms < 0:
            raise ValidationError(f"{dur_path}: must be >= 0")
        error_raw = _required(record, "error", path)
        error: str | None = None
        if error_raw is not None:
            error = _string(error_raw, f"{path}.error")
        return cls(
            tool=tool,
            args=args,
            result_metadata=result_metadata,
            duration_ms=duration_ms,
            error=error,
        )


@dataclass(frozen=True, slots=True)
class GoldQuestion:
    """A gold-standard benchmark question with full validation."""

    id: str
    client: str
    category: str
    question: str
    scope: Scope
    source_snapshot: dict[str, dict[str, str]]
    canonical_answer: str
    required_facts: tuple[RequiredFact, ...]
    required_sets: tuple[RequiredSet, ...]
    forbidden_claims: tuple[str, ...]
    required_evidence: tuple[EvidenceRef, ...]
    expected_routing: RoutingExpectation
    scoring: ScoringConfig = field(default_factory=ScoringConfig)
    active: bool = True
    status: str = "ACTIVE"
    blocked_reason: str | None = None

    @classmethod
    def from_dict(cls, data: object, path: str = "gold_question") -> GoldQuestion:
        record = _mapping(data, path)

        identifier = _string(_required(record, "id", path), f"{path}.id")
        client = _string(_required(record, "client", path), f"{path}.client")
        category = _choice(_required(record, "category", path), f"{path}.category", ALLOWED_CATEGORIES)
        question = _string(_required(record, "question", path), f"{path}.question")

        # Scope
        scope = Scope.from_dict(_required(record, "scope", path), f"{path}.scope")

        # source_snapshot: dict[str, dict[str, str]] -- repo->branch->40hex SHA
        snap_path = f"{path}.source_snapshot"
        snap_raw = _required(record, "source_snapshot", path)
        snap_map = _mapping(snap_raw, snap_path)
        source_snapshot: dict[str, dict[str, str]] = {}

        # Repo keys must exactly match scope.repos
        scope_repos = set(scope.repos)
        snap_repos = set(snap_map.keys())
        missing_snap = scope_repos - snap_repos
        if missing_snap:
            repo = sorted(missing_snap)[0]
            raise ValidationError(f"{snap_path}: missing snapshot for scope repo '{repo}'")
        extra_snap = snap_repos - scope_repos
        if extra_snap:
            repo = sorted(extra_snap)[0]
            raise ValidationError(f"{snap_path}: extra snapshot repo '{repo}' not in scope")

        scope_branches = set(scope.branches)
        for repo_key in sorted(snap_map.keys()):
            repo_path = f"{snap_path}.{repo_key}"
            branch_map = _mapping(snap_map[repo_key], repo_path)
            branch_keys = set(branch_map.keys())
            missing_br = scope_branches - branch_keys
            if missing_br:
                br = sorted(missing_br)[0]
                raise ValidationError(f"{repo_path}: missing snapshot for scope branch '{br}'")
            extra_br = branch_keys - scope_branches
            if extra_br:
                br = sorted(extra_br)[0]
                raise ValidationError(f"{repo_path}: extra snapshot branch '{br}' not in scope")
            parsed_branches: dict[str, str] = {}
            for br_key, sha_val in branch_map.items():
                sha = _string(sha_val, f"{repo_path}.{br_key}")
                if not SHA_PATTERN.fullmatch(sha):
                    raise ValidationError(f"{repo_path}.{br_key}: must be a 40-character hexadecimal SHA")
                parsed_branches[br_key] = sha
            source_snapshot[repo_key] = parsed_branches

        canonical_answer = _string(_required(record, "canonical_answer", path), f"{path}.canonical_answer")

        # required_facts
        facts_path = f"{path}.required_facts"
        facts_raw = _object_list(_required(record, "required_facts", path), facts_path)
        required_facts = tuple(RequiredFact.from_dict(item, f"{facts_path}[{i}]") for i, item in enumerate(facts_raw))
        seen_fact_ids: set[str] = set()
        for i, fact in enumerate(required_facts):
            if fact.id in seen_fact_ids:
                raise ValidationError(f"{facts_path}[{i}].id: duplicate ID '{fact.id}'")
            seen_fact_ids.add(fact.id)
        if not required_facts:
            raise ValidationError(f"{facts_path}: must not be empty")

        # required_sets
        sets_path = f"{path}.required_sets"
        sets_raw = _object_list(_required(record, "required_sets", path), sets_path)
        required_sets = tuple(RequiredSet.from_dict(item, f"{sets_path}[{i}]") for i, item in enumerate(sets_raw))
        seen_set_ids: set[str] = set()
        for i, s in enumerate(required_sets):
            if s.id in seen_set_ids:
                raise ValidationError(f"{sets_path}[{i}].id: duplicate ID '{s.id}'")
            seen_set_ids.add(s.id)

        # forbidden_claims
        forbidden_claims = _string_tuple(_required(record, "forbidden_claims", path), f"{path}.forbidden_claims")

        # required_evidence -- validate repo/branch within scope
        ev_path = f"{path}.required_evidence"
        ev_raw = _object_list(_required(record, "required_evidence", path), ev_path)
        required_evidence = tuple(EvidenceRef.from_dict(item, f"{ev_path}[{i}]") for i, item in enumerate(ev_raw))
        for i, ev in enumerate(required_evidence):
            if ev.repo not in scope_repos:
                raise ValidationError(f"{ev_path}[{i}].repo: '{ev.repo}' not in scope repos")
            if ev.branch not in scope_branches:
                raise ValidationError(f"{ev_path}[{i}].branch: '{ev.branch}' not in scope branches")

        # expected_routing
        routing_path = f"{path}.expected_routing"
        expected_routing = RoutingExpectation.from_dict(_required(record, "expected_routing", path), routing_path)

        # scoring
        scoring_path = f"{path}.scoring"
        scoring = ScoringConfig.from_dict(record.get("scoring", {}), scoring_path)

        # active
        active = _bool(record.get("active", True), f"{path}.active")

        # status
        status = _choice(record.get("status", "ACTIVE"), f"{path}.status", ALLOWED_STATUSES)

        # blocked_reason
        blocked_reason: str | None = None
        if "blocked_reason" in record:
            blocked_reason = _string(record["blocked_reason"], f"{path}.blocked_reason")

        # Cross-field: active iff status ACTIVE
        if status == "ACTIVE" and not active:
            raise ValidationError(f"{path}.active: must be true when status is ACTIVE")
        if status == "BLOCKED" and active:
            raise ValidationError(f"{path}.active: must be false when status is BLOCKED")
        if status == "BLOCKED" and blocked_reason is None:
            raise ValidationError(f"{path}.blocked_reason: required when status is BLOCKED")
        if status == "ACTIVE" and blocked_reason is not None:
            raise ValidationError(f"{path}.blocked_reason: must not be present when status is ACTIVE")

        # ACTIVE questions require at least one evidence ref
        if status == "ACTIVE" and not required_evidence:
            raise ValidationError(f"{ev_path}: must not be empty when status is ACTIVE")

        # Deep-freeze source_snapshot for immutability
        source_snapshot_frozen: Mapping[str, Mapping[str, str]] = _deep_freeze(source_snapshot)  # type: ignore[assignment]

        return cls(
            id=identifier,
            client=client,
            category=category,
            question=question,
            scope=scope,
            source_snapshot=source_snapshot_frozen,
            canonical_answer=canonical_answer,
            required_facts=required_facts,
            required_sets=required_sets,
            forbidden_claims=forbidden_claims,
            required_evidence=required_evidence,
            expected_routing=expected_routing,
            scoring=scoring,
            active=active,
            status=status,
            blocked_reason=blocked_reason,
        )


# ---------------------------------------------------------------------------
# Candidate artifact
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class CandidateArtifact:
    """A candidate answer to be judged."""

    question_id: str
    answer: str
    client: str
    repositories: tuple[str, ...]
    branches: tuple[str, ...]
    model: str
    session_id: str
    timestamp: str
    tool_trace: tuple[ToolTrace, ...]
    evidence: tuple[EvidenceRef, ...]
    duration_ms: int
    retrieval_errors: tuple[str, ...]
    unavailable_tools: tuple[str, ...]

    @classmethod
    def from_dict(cls, data: object, path: str = "candidate") -> CandidateArtifact:
        record = _mapping(data, path)
        question_id = _string(_required(record, "question_id", path), f"{path}.question_id")
        answer = _string(_required(record, "answer", path), f"{path}.answer")
        client = _string(_required(record, "client", path), f"{path}.client")
        repositories = _string_tuple(_required(record, "repositories", path), f"{path}.repositories")
        branches = _string_tuple(_required(record, "branches", path), f"{path}.branches")
        model = _string(_required(record, "model", path), f"{path}.model", nonempty=False)
        session_id = _string(_required(record, "session_id", path), f"{path}.session_id")
        timestamp = _string(_required(record, "timestamp", path), f"{path}.timestamp")
        # Validate timestamp as ISO-8601 parseable
        ts_path = f"{path}.timestamp"
        ts_normalized = timestamp.replace("Z", "+00:00") if timestamp.endswith("Z") else timestamp
        try:
            datetime.fromisoformat(ts_normalized)
        except (ValueError, TypeError):
            raise ValidationError(f"{ts_path}: must be a valid ISO-8601 timestamp")

        # tool_trace: list of ToolTrace
        trace_path = f"{path}.tool_trace"
        trace_raw = _object_list(_required(record, "tool_trace", path), trace_path)
        tool_trace = tuple(ToolTrace.from_dict(item, f"{trace_path}[{i}]") for i, item in enumerate(trace_raw))

        # evidence
        ev_path = f"{path}.evidence"
        ev_raw = _object_list(_required(record, "evidence", path), ev_path)
        evidence = tuple(EvidenceRef.from_dict(item, f"{ev_path}[{i}]") for i, item in enumerate(ev_raw))

        # duration_ms
        dur_path = f"{path}.duration_ms"
        duration_ms = _int(_required(record, "duration_ms", path), dur_path)
        if duration_ms < 0:
            raise ValidationError(f"{dur_path}: must be >= 0")

        retrieval_errors = _string_tuple(_required(record, "retrieval_errors", path), f"{path}.retrieval_errors")
        unavailable_tools = _string_tuple(_required(record, "unavailable_tools", path), f"{path}.unavailable_tools")

        return cls(
            question_id=question_id,
            answer=answer,
            client=client,
            repositories=repositories,
            branches=branches,
            model=model,
            session_id=session_id,
            timestamp=timestamp,
            tool_trace=tool_trace,
            evidence=evidence,
            duration_ms=duration_ms,
            retrieval_errors=retrieval_errors,
            unavailable_tools=unavailable_tools,
        )


# ---------------------------------------------------------------------------
# Judgment models
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class FactJudgment:
    """Judgment of a single required fact."""

    id: str
    status: str
    evidence: tuple[str, ...]
    reason: str

    @classmethod
    def from_dict(cls, data: object, path: str = "fact_judgment") -> FactJudgment:
        record = _mapping(data, path)
        identifier = _string(_required(record, "id", path), f"{path}.id")
        status = _choice(_required(record, "status", path), f"{path}.status", JUDGMENT_STATUSES)
        evidence = _string_tuple(_required(record, "evidence", path), f"{path}.evidence")
        reason = _string(_required(record, "reason", path), f"{path}.reason")
        return cls(id=identifier, status=status, evidence=evidence, reason=reason)


@dataclass(frozen=True, slots=True)
class SetJudgment:
    """Judgment of a required set."""

    id: str
    missing: tuple[str, ...]
    extra: tuple[str, ...]
    order_correct: bool

    @classmethod
    def from_dict(cls, data: object, path: str = "set_judgment") -> SetJudgment:
        record = _mapping(data, path)
        identifier = _string(_required(record, "id", path), f"{path}.id")
        missing = _string_tuple(_required(record, "missing", path), f"{path}.missing")
        extra = _string_tuple(_required(record, "extra", path), f"{path}.extra")
        order_correct = _bool(_required(record, "order_correct", path), f"{path}.order_correct")
        return cls(
            id=identifier,
            missing=missing,
            extra=extra,
            order_correct=order_correct,
        )


@dataclass(frozen=True, slots=True)
class CitationJudgment:
    """Citation coverage judgment."""

    correct: int
    required: int
    wrong_branch: bool

    @classmethod
    def from_dict(cls, data: object, path: str = "citations") -> CitationJudgment:
        record = _mapping(data, path)
        correct = _int(_required(record, "correct", path), f"{path}.correct")
        required = _int(_required(record, "required", path), f"{path}.required")
        wrong_branch = _bool(_required(record, "wrong_branch", path), f"{path}.wrong_branch")
        if correct < 0:
            raise ValidationError(f"{path}.correct: must be >= 0")
        if required < 0:
            raise ValidationError(f"{path}.required: must be >= 0")
        if correct > required:
            raise ValidationError(f"{path}.correct: must be <= required")
        return cls(correct=correct, required=required, wrong_branch=wrong_branch)


@dataclass(frozen=True, slots=True)
class RoutingJudgment:
    """Judgment of tool routing."""

    required_tools_used: bool
    notes: str

    @classmethod
    def from_dict(cls, data: object, path: str = "routing") -> RoutingJudgment:
        record = _mapping(data, path)
        required_tools_used = _bool(
            _required(record, "required_tools_used", path),
            f"{path}.required_tools_used",
        )
        notes = _string(_required(record, "notes", path), f"{path}.notes", nonempty=False)
        return cls(required_tools_used=required_tools_used, notes=notes)


@dataclass(frozen=True, slots=True)
class JudgeOutput:
    """Complete judge output for a single question."""

    question_id: str
    facts: tuple[FactJudgment, ...]
    sets: tuple[SetJudgment, ...]
    citations: CitationJudgment
    contradictions: tuple[str, ...]
    unsupported_claims: tuple[str, ...]
    routing: RoutingJudgment
    confidence: str

    @classmethod
    def from_dict(cls, data: object, path: str = "judge_output") -> JudgeOutput:
        record = _mapping(data, path)
        question_id = _string(_required(record, "question_id", path), f"{path}.question_id")

        # facts
        facts_path = f"{path}.facts"
        facts_raw = _object_list(_required(record, "facts", path), facts_path)
        facts = tuple(FactJudgment.from_dict(item, f"{facts_path}[{i}]") for i, item in enumerate(facts_raw))
        if not facts:
            raise ValidationError(f"{facts_path}: must not be empty")

        # facts: unique IDs
        seen_fact_ids: set[str] = set()
        for i, fact in enumerate(facts):
            if fact.id in seen_fact_ids:
                raise ValidationError(f"{facts_path}[{i}].id: duplicate ID '{fact.id}'")
            seen_fact_ids.add(fact.id)

        # sets
        sets_path = f"{path}.sets"
        sets_raw = _object_list(_required(record, "sets", path), sets_path)
        sets = tuple(SetJudgment.from_dict(item, f"{sets_path}[{i}]") for i, item in enumerate(sets_raw))

        # sets: unique IDs
        seen_set_ids: set[str] = set()
        for i, s in enumerate(sets):
            if s.id in seen_set_ids:
                raise ValidationError(f"{sets_path}[{i}].id: duplicate ID '{s.id}'")
            seen_set_ids.add(s.id)

        # citations
        citations = CitationJudgment.from_dict(_required(record, "citations", path), f"{path}.citations")

        # contradictions
        contradictions = _string_tuple(_required(record, "contradictions", path), f"{path}.contradictions")

        # unsupported_claims
        unsupported_claims = _string_tuple(_required(record, "unsupported_claims", path), f"{path}.unsupported_claims")

        # routing
        routing = RoutingJudgment.from_dict(_required(record, "routing", path), f"{path}.routing")

        # confidence
        confidence = _choice(
            _required(record, "confidence", path),
            f"{path}.confidence",
            CONFIDENCE_LEVELS,
        )

        return cls(
            question_id=question_id,
            facts=facts,
            sets=sets,
            citations=citations,
            contradictions=contradictions,
            unsupported_claims=unsupported_claims,
            routing=routing,
            confidence=confidence,
        )


@dataclass(frozen=True, slots=True)
class Adjudication:
    question_id: str
    judgment: JudgeOutput
    adjudicator: str
    timestamp: str
    rationale: str

    @classmethod
    def from_dict(cls, data: object, path: str = "adjudication") -> Adjudication:
        record = _mapping(data, path)
        question_id = _string(_required(record, "question_id", path), f"{path}.question_id")
        judgment = JudgeOutput.from_dict(_required(record, "judgment", path), f"{path}.judgment")
        if judgment.question_id != question_id:
            raise ValidationError(f"{path}.question_id: must match judgment question_id")
        adjudicator = _string(_required(record, "adjudicator", path), f"{path}.adjudicator")
        timestamp = _string(_required(record, "timestamp", path), f"{path}.timestamp")
        normalized = timestamp.replace("Z", "+00:00") if timestamp.endswith("Z") else timestamp
        try:
            parsed_timestamp = datetime.fromisoformat(normalized)
        except (TypeError, ValueError):
            raise ValidationError(f"{path}.timestamp: must be a valid ISO-8601 UTC timestamp")
        if parsed_timestamp.utcoffset() != timedelta(0):
            raise ValidationError(f"{path}.timestamp: must be a UTC timestamp")
        rationale = _string(_required(record, "rationale", path), f"{path}.rationale")
        return cls(
            question_id=question_id,
            judgment=judgment,
            adjudicator=adjudicator,
            timestamp=timestamp,
            rationale=rationale,
        )
