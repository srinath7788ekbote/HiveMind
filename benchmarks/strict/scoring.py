"""Deterministic scoring for source-verified strict benchmark questions."""

from __future__ import annotations

from dataclasses import dataclass, replace
from decimal import Decimal, localcontext

from .models import Adjudication, CandidateArtifact, GoldQuestion, JudgeOutput, ValidationError

ZERO = Decimal("0")
ONE = Decimal("1")
HALF = Decimal("0.5")

FACT_VALUES = {
    "pass": ONE,
    "partial": HALF,
    "fail": ZERO,
    "not_verifiable": ZERO,
}

# Fact match modes whose pass/partial boundary is machine-checkable: the
# grading contract defines them as "an accepted literal must appear; ignore
# whitespace-only formatting differences", which is string containment, not
# a judgment call. `numeric` and `semantic` stay judge-graded.
DETERMINISTIC_MATCH_MODES = frozenset({"exact", "case_insensitive"})


@dataclass(frozen=True, slots=True)
class JudgmentProjection:
    facts: tuple[tuple[str, str], ...]
    sets: tuple[tuple[str, frozenset[str], frozenset[str], bool | None], ...]
    citations: tuple[int, int, bool]
    routing: bool
    has_contradictions: bool
    has_unsupported_claims: bool


@dataclass(frozen=True, slots=True)
class AgreementDiagnostics:
    raw_disagreement: bool
    material_disagreement: bool
    dimensions: tuple[str, ...]
    disputed_fact_ids: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class QuestionScore:
    """Unrounded scoring details for one question."""

    question_id: str
    status: str
    retrieval: Decimal | None
    answer: Decimal | None
    combined: Decimal | None
    evidence_score: Decimal | None
    repository_file_score: Decimal | None
    branch_score: Decimal | None
    routing_score: Decimal | None
    fact_score: Decimal | None
    set_score: Decimal | None
    set_completeness: Decimal | None
    set_precision: Decimal | None
    citation_score: Decimal | None
    integrity_score: Decimal | None
    critical_errors: tuple[str, ...]
    critical_cap_applied: bool
    disputed_fact_ids: tuple[str, ...]
    disagreement_dimensions: tuple[str, ...]
    original_status: str | None
    adjudicator: str | None
    adjudicated_at: str | None
    adjudication_rationale: str | None


def _clamp(value: Decimal) -> Decimal:
    return max(ZERO, min(ONE, value))


def _average(values: list[Decimal], *, empty: Decimal = ONE) -> Decimal:
    if not values:
        return empty
    return sum(values, ZERO) / Decimal(len(values))


def validate_candidate_metadata(candidate: CandidateArtifact) -> None:
    evidence_repos = {item.repo for item in candidate.evidence}
    if not evidence_repos <= set(candidate.repositories):
        raise ValidationError(
            f"candidate {candidate.question_id}.evidence repositories: "
            "must be declared in candidate.repositories"
        )
    evidence_branches = {item.branch for item in candidate.evidence}
    if not evidence_branches <= set(candidate.branches):
        raise ValidationError(
            f"candidate {candidate.question_id}.evidence branches: "
            "must be declared in candidate.branches"
        )


def _validate_inputs(
    gold: GoldQuestion,
    candidate: CandidateArtifact,
    judgment: JudgeOutput,
) -> None:
    if candidate.question_id != gold.id:
        raise ValidationError("candidate.question_id: does not match gold question")
    if judgment.question_id != gold.id:
        raise ValidationError("judge_output.question_id: does not match gold question")
    if candidate.client != gold.client:
        raise ValidationError("candidate.client: does not match gold question")

    validate_candidate_metadata(candidate)

    expected_facts = {fact.id for fact in gold.required_facts}
    actual_facts = {fact.id for fact in judgment.facts}
    if actual_facts != expected_facts:
        raise ValidationError(
            "judge_output.fact IDs: must exactly match gold fact IDs "
            f"(expected {sorted(expected_facts)}, got {sorted(actual_facts)})"
        )

    expected_sets = {required_set.id for required_set in gold.required_sets}
    actual_sets = {set_judgment.id for set_judgment in judgment.sets}
    if actual_sets != expected_sets:
        raise ValidationError(
            "judge_output.set IDs: must exactly match gold set IDs "
            f"(expected {sorted(expected_sets)}, got {sorted(actual_sets)})"
        )

    expected_citations = len(gold.required_evidence)
    evidence_keys = [_evidence_key(item) for item in gold.required_evidence]
    if len(evidence_keys) != len(set(evidence_keys)):
        raise ValidationError("gold.required_evidence: duplicate gold evidence references are not allowed")
    if judgment.citations.required != expected_citations:
        raise ValidationError(
            "judge_output.citations.required: must equal the number of gold evidence references "
            f"({expected_citations})"
        )

    gold_sets = {required_set.id: required_set for required_set in gold.required_sets}
    for set_judgment in judgment.sets:
        required_set = gold_sets[set_judgment.id]
        missing = set(set_judgment.missing)
        extra = set(set_judgment.extra)
        if len(missing) != len(set_judgment.missing) or len(extra) != len(set_judgment.extra):
            raise ValidationError(f"judge_output.sets[{set_judgment.id}]: missing and extra must be unique")
        unknown_missing = missing - set(required_set.members)
        if unknown_missing:
            raise ValidationError(
                f"judge_output.sets[{set_judgment.id}].missing members: not in gold set: "
                f"{sorted(unknown_missing)}"
            )
        if missing & extra:
            raise ValidationError(f"judge_output.sets[{set_judgment.id}]: missing and extra must be disjoint")
        invalid_extra = extra & set(required_set.members)
        if invalid_extra:
            raise ValidationError(
                f"judge_output.sets[{set_judgment.id}].extra members: required members cannot be extra: "
                f"{sorted(invalid_extra)}"
            )


def _evidence_key(evidence) -> tuple[object, ...]:
    return (
        evidence.repo,
        evidence.branch,
        evidence.file_path,
        evidence.line_start,
        evidence.line_end,
        evidence.structural_path,
    )


def _strip_whitespace(text: str) -> str:
    return "".join(text.split())


def _literal_present(answer: str, fact) -> bool:
    """Whitespace-insensitive containment check for a fact's accepted literals."""
    haystack = _strip_whitespace(answer)
    if fact.match == "case_insensitive":
        haystack = haystack.casefold()
        return any(_strip_whitespace(value).casefold() in haystack for value in fact.accepted_values)
    return any(_strip_whitespace(value) in haystack for value in fact.accepted_values)


def normalize_exact_facts(
    gold: GoldQuestion,
    candidate: CandidateArtifact,
    judgment: JudgeOutput,
) -> JudgeOutput:
    """Reconcile judge fact statuses with a deterministic literal check.

    For facts whose match mode is machine-checkable (`exact`,
    `case_insensitive`), the pass/partial boundary is decided by string
    containment against the candidate's answer text, ignoring all
    whitespace, exactly as the grading contract defines it:

    - accepted literal appears verbatim -> status raised to `pass`
      (over a judge's `partial`/`fail`/`not_verifiable`);
    - accepted literal absent -> a judge's `pass` is capped at `partial`.
      The `partial` vs `fail` distinction (non-contradicting paraphrase
      vs omission/contradiction) stays with the judge — a string check
      cannot tell those apart.

    `numeric` and `semantic` facts are returned untouched. Applying this
    to every judgment before scoring and dispute comparison removes the
    dominant source of judge variance (quote-style, prefix, and
    formatting disputes over literals) from the pipeline.
    """
    facts_by_id = {fact.id: fact for fact in gold.required_facts}
    new_facts = []
    changed = False
    for item in judgment.facts:
        fact = facts_by_id.get(item.id)
        if fact is None or fact.match not in DETERMINISTIC_MATCH_MODES:
            new_facts.append(item)
            continue
        present = _literal_present(candidate.answer, fact)
        if present and item.status != "pass":
            item = replace(
                item,
                status="pass",
                reason=item.reason + " [deterministic: accepted literal appears verbatim "
                                     "in the answer (whitespace-insensitive); raised to pass]",
            )
            changed = True
        elif not present and item.status == "pass":
            item = replace(
                item,
                status="partial",
                reason=item.reason + " [deterministic: accepted literal absent from the "
                                     "answer; pass capped at partial per exact-match contract]",
            )
            changed = True
        new_facts.append(item)
    if not changed:
        return judgment
    return replace(judgment, facts=tuple(new_facts))


def _spans_overlap(a_start: int, a_end: int, b_start: int, b_end: int) -> bool:
    return not (a_end < b_start or a_start > b_end)


def _evidence_item_score(gold_item, candidate_evidence) -> Decimal:
    """Credit for one gold evidence reference against the candidate's citations.

    Matching is at repo+branch+file granularity: the retrieval pipeline's
    job is to surface the right file on the right branch, and a candidate
    tool that emits no line numbers must not be scored as if it had cited
    the wrong file. Line spans refine rather than gate the credit:

    - no citation of the gold file at all -> 0
    - correct file cited without a line span -> full credit
    - correct file cited with a span overlapping gold's pinned span -> full credit
    - correct file cited but every provided span misses gold's span -> half
      credit (the candidate actively pointed at the wrong location)
    """
    matches = [
        item for item in candidate_evidence
        if (item.repo, item.branch, item.file_path)
        == (gold_item.repo, gold_item.branch, gold_item.file_path)
    ]
    if not matches:
        return ZERO
    if gold_item.line_start is None:
        return ONE
    best = ZERO
    for item in matches:
        if item.line_start is None:
            best = max(best, ONE)
        elif _spans_overlap(item.line_start, item.line_end, gold_item.line_start, gold_item.line_end):
            best = max(best, ONE)
        else:
            best = max(best, HALF)
    return best


def _retrieval_components(
    gold: GoldQuestion,
    candidate: CandidateArtifact,
    judgment: JudgeOutput,
) -> tuple[Decimal, Decimal, Decimal, Decimal]:
    evidence_score = (
        _average([
            _evidence_item_score(item, candidate.evidence)
            for item in gold.required_evidence
        ])
        if gold.required_evidence
        else ONE
    )

    required_files = {(item.repo, item.file_path) for item in gold.required_evidence}
    candidate_files = {(item.repo, item.file_path) for item in candidate.evidence}
    file_score = (
        Decimal(len(required_files & candidate_files)) / Decimal(len(required_files))
        if required_files
        else ONE
    )
    required_repos = set(gold.scope.repos)
    candidate_repos = set(candidate.repositories)
    repo_score = Decimal(len(required_repos & candidate_repos)) / Decimal(len(required_repos))
    repository_file_score = (repo_score + file_score) / Decimal("2")

    required_branches = set(gold.scope.branches)
    evidence_branches = {item.branch for item in candidate.evidence}
    branch_overlap = Decimal(len(required_branches & evidence_branches)) / Decimal(len(required_branches))
    branch_score = ZERO if judgment.citations.wrong_branch else branch_overlap

    used_tools = {trace.tool for trace in candidate.tool_trace if trace.error is None}
    required_tools_present = set(gold.expected_routing.required_tools) <= used_tools
    forbidden_used = bool(set(gold.expected_routing.forbidden_shortcuts) & {trace.tool for trace in candidate.tool_trace})
    has_errors = bool(
        candidate.retrieval_errors
        or candidate.unavailable_tools
        or any(trace.error is not None for trace in candidate.tool_trace)
    )
    routing_score = ONE if (
        judgment.routing.required_tools_used
        and required_tools_present
        and not forbidden_used
        and not has_errors
    ) else ZERO

    return tuple(map(_clamp, (evidence_score, repository_file_score, branch_score, routing_score)))


def _answer_components(
    gold: GoldQuestion,
    judgment: JudgeOutput,
) -> tuple[Decimal, Decimal, Decimal, Decimal, Decimal, Decimal]:
    facts_by_id = {item.id: item for item in judgment.facts}
    fact_score = _average([FACT_VALUES[facts_by_id[fact.id].status] for fact in gold.required_facts])

    sets_by_id = {item.id: item for item in judgment.sets}
    completeness_values: list[Decimal] = []
    precision_values: list[Decimal] = []
    set_values: list[Decimal] = []
    for required_set in gold.required_sets:
        judged = sets_by_id[required_set.id]
        completeness = ZERO if judged.missing else ONE
        if required_set.allow_extras:
            precision = ONE
        else:
            found_count = len(required_set.members) - len(judged.missing)
            denominator = found_count + len(judged.extra)
            precision = Decimal(found_count) / Decimal(denominator) if denominator else ONE
        order = ONE if (not required_set.order_sensitive or judged.order_correct) else ZERO
        completeness_values.append(completeness)
        precision_values.append(precision)
        set_values.append(completeness * precision * order)

    set_completeness = _average(completeness_values)
    set_precision = _average(precision_values)
    set_score = _average(set_values)
    citation_score = (
        Decimal(judgment.citations.correct) / Decimal(judgment.citations.required)
        if judgment.citations.required
        else ONE
    )
    if judgment.citations.wrong_branch:
        citation_score = ZERO
    integrity_score = ONE if not judgment.contradictions and not judgment.unsupported_claims else ZERO

    return tuple(map(_clamp, (
        fact_score,
        set_score,
        set_completeness,
        set_precision,
        citation_score,
        integrity_score,
    )))


def _judgment_projection(gold: GoldQuestion, judgment: JudgeOutput) -> JudgmentProjection:
    order_sensitive = {item.id: item.order_sensitive for item in gold.required_sets}
    return JudgmentProjection(
        facts=tuple(sorted((item.id, item.status) for item in judgment.facts)),
        sets=tuple(sorted((
            item.id,
            frozenset(item.missing),
            frozenset(item.extra),
            item.order_correct if order_sensitive[item.id] else None,
        ) for item in judgment.sets)),
        citations=(
            judgment.citations.correct,
            judgment.citations.required,
            judgment.citations.wrong_branch,
        ),
        routing=judgment.routing.required_tools_used,
        has_contradictions=bool(judgment.contradictions),
        has_unsupported_claims=bool(judgment.unsupported_claims),
    )


def compare_judgments(
    gold: GoldQuestion,
    first: JudgeOutput,
    second: JudgeOutput,
) -> AgreementDiagnostics:
    first_projection = _judgment_projection(gold, first)
    second_projection = _judgment_projection(gold, second)
    dimensions: list[str] = []
    if first_projection.facts != second_projection.facts:
        dimensions.append("facts")
    if first_projection.sets != second_projection.sets:
        dimensions.append("sets")
    if first_projection.citations != second_projection.citations:
        dimensions.append("citations")
    if first_projection.routing != second_projection.routing:
        dimensions.append("routing")
    if first_projection.has_contradictions != second_projection.has_contradictions:
        dimensions.append("contradictions")
    if first_projection.has_unsupported_claims != second_projection.has_unsupported_claims:
        dimensions.append("unsupported_claims")
    first_statuses = dict(first_projection.facts)
    second_statuses = dict(second_projection.facts)
    disputed_fact_ids = tuple(sorted(
        identifier
        for identifier, status in first_statuses.items()
        if second_statuses[identifier] != status
    ))
    return AgreementDiagnostics(
        raw_disagreement=first != second,
        material_disagreement=bool(dimensions),
        dimensions=tuple(dimensions),
        disputed_fact_ids=disputed_fact_ids,
    )


def _unscored(
    gold: GoldQuestion,
    status: str,
    disputed_fact_ids: tuple[str, ...] = (),
    disagreement_dimensions: tuple[str, ...] = (),
) -> QuestionScore:
    return QuestionScore(
        question_id=gold.id,
        status=status,
        retrieval=None,
        answer=None,
        combined=None,
        evidence_score=None,
        repository_file_score=None,
        branch_score=None,
        routing_score=None,
        fact_score=None,
        set_score=None,
        set_completeness=None,
        set_precision=None,
        citation_score=None,
        integrity_score=None,
        critical_errors=(),
        critical_cap_applied=False,
        disputed_fact_ids=disputed_fact_ids,
        disagreement_dimensions=disagreement_dimensions,
        original_status=None,
        adjudicator=None,
        adjudicated_at=None,
        adjudication_rationale=None,
    )


def _scored(
    gold: GoldQuestion,
    candidate: CandidateArtifact,
    judgment: JudgeOutput,
    *,
    status: str,
    diagnostics: AgreementDiagnostics | None = None,
    original_status: str | None = None,
    adjudication: Adjudication | None = None,
) -> QuestionScore:
    facts_by_id = {item.id: item for item in judgment.facts}
    with localcontext() as context:
        context.prec = 50
        evidence, repository_file, branch, routing = _retrieval_components(gold, candidate, judgment)
        fact, set_score, set_completeness, set_precision, citations, integrity = _answer_components(gold, judgment)
        retrieval = _clamp(
            Decimal("0.40") * evidence
            + Decimal("0.25") * repository_file
            + Decimal("0.20") * branch
            + Decimal("0.15") * routing
        )
        answer = _clamp(
            Decimal("0.60") * fact
            + Decimal("0.20") * set_score
            + Decimal("0.10") * citations
            + Decimal("0.10") * integrity
        )
        raw_combined = _clamp(Decimal("0.40") * retrieval + Decimal("0.60") * answer)
    critical_errors = [
        f"critical fact failed: {required_fact.id}"
        for required_fact in gold.required_facts
        if required_fact.critical and facts_by_id[required_fact.id].status != "pass"
    ]
    if judgment.citations.wrong_branch or branch == ZERO:
        critical_errors.append("wrong branch")
    if gold.forbidden_claims and judgment.contradictions:
        critical_errors.append("forbidden claim accepted")
    cap = gold.scoring.critical_error_cap
    combined = min(raw_combined, cap) if critical_errors else raw_combined
    return QuestionScore(
        question_id=gold.id,
        status=status,
        retrieval=retrieval,
        answer=answer,
        combined=combined,
        evidence_score=evidence,
        repository_file_score=repository_file,
        branch_score=branch,
        routing_score=routing,
        fact_score=fact,
        set_score=set_score,
        set_completeness=set_completeness,
        set_precision=set_precision,
        citation_score=citations,
        integrity_score=integrity,
        critical_errors=tuple(critical_errors),
        critical_cap_applied=bool(critical_errors and raw_combined > cap),
        disputed_fact_ids=diagnostics.disputed_fact_ids if diagnostics else (),
        disagreement_dimensions=diagnostics.dimensions if diagnostics else (),
        original_status=original_status,
        adjudicator=adjudication.adjudicator if adjudication else None,
        adjudicated_at=adjudication.timestamp if adjudication else None,
        adjudication_rationale=adjudication.rationale if adjudication else None,
    )


def score_question(
    gold: GoldQuestion,
    candidate: CandidateArtifact,
    judgment: JudgeOutput,
    *,
    second_judgment: JudgeOutput | None = None,
    adjudication: Adjudication | None = None,
) -> QuestionScore:
    """Calculate an exact, deterministic score from structured artifacts."""
    _validate_inputs(gold, candidate, judgment)
    if second_judgment is not None:
        _validate_inputs(gold, candidate, second_judgment)
    if adjudication is not None:
        _validate_inputs(gold, candidate, adjudication.judgment)
        if adjudication.question_id != gold.id:
            raise ValidationError("adjudication.question_id: does not match gold question")
    # Reconcile machine-checkable fact statuses BEFORE dispute comparison and
    # scoring, so literal-formatting disagreements between judges neither
    # trigger DISPUTED nor survive into the fact score.
    judgment = normalize_exact_facts(gold, candidate, judgment)
    if second_judgment is not None:
        second_judgment = normalize_exact_facts(gold, candidate, second_judgment)
    if adjudication is not None:
        adjudication = replace(
            adjudication,
            judgment=normalize_exact_facts(gold, candidate, adjudication.judgment),
        )
    diagnostics = compare_judgments(gold, judgment, second_judgment) if second_judgment else None
    if diagnostics and diagnostics.material_disagreement:
        unresolved_status = "DISPUTED"
    else:
        _, _, branch, _ = _retrieval_components(gold, candidate, judgment)
        judgments = (judgment,) if second_judgment is None else (judgment, second_judgment)
        rejudge_required = any(
            current.confidence == "LOW"
            or any(item.status == "not_verifiable" for item in current.facts)
            or any(
                required_fact.critical
                and {item.id: item.status for item in current.facts}[required_fact.id] != "pass"
                for required_fact in gold.required_facts
            )
            or current.citations.wrong_branch
            for current in judgments
        ) or branch == ZERO
        if rejudge_required and second_judgment is None:
            unresolved_status = "REJUDGE_REQUIRED"
        elif second_judgment is not None and any(current.confidence == "LOW" for current in judgments):
            unresolved_status = "REJUDGE_REQUIRED"
        else:
            unresolved_status = "SCORED"

    if adjudication is not None:
        if unresolved_status == "SCORED":
            raise ValidationError("adjudication: question already resolves to SCORED")
        return _scored(
            gold,
            candidate,
            adjudication.judgment,
            status="ADJUDICATED",
            diagnostics=diagnostics,
            original_status=unresolved_status,
            adjudication=adjudication,
        )
    if unresolved_status != "SCORED":
        return _unscored(
            gold,
            unresolved_status,
            diagnostics.disputed_fact_ids if diagnostics else (),
            diagnostics.dimensions if diagnostics else (),
        )
    return _scored(gold, candidate, judgment, status="SCORED", diagnostics=diagnostics)
