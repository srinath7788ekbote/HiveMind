"""Command-line workflow for source-verified, Copilot-judged strict benchmarks."""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict
from datetime import datetime, timezone
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Sequence

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from benchmarks.strict.coverage import check_coverage
from benchmarks.strict.loader import StrictDataset, load_dataset
from benchmarks.strict.models import Adjudication, CandidateArtifact, GoldQuestion, JudgeOutput, ValidationError
from benchmarks.strict.prompts import (
    build_adjudication_prompt,
    build_adjudication_template,
    build_blind_prompt,
    build_judge_prompt,
)
from benchmarks.strict.report import write_report
from benchmarks.strict.scoring import (
    QuestionScore,
    compare_judgments,
    score_question,
    validate_candidate_metadata,
)
from benchmarks.strict.source_verify import QuestionStatus, verify_dataset
from sync.config_loader import load_client_config


def _json_default(value: object) -> object:
    if isinstance(value, Decimal):
        return format(value, ".4f")
    raise TypeError(f"cannot serialize {type(value).__name__}")


_QUANT = Decimal("0.0001")


def _decimal_str(value: Decimal | None) -> str | None:
    """Round a Decimal to 4 places before it becomes a string in a score artifact.

    Scoring runs inside a 50-digit localcontext for exact intermediate math
    (see benchmarks/strict/scoring.py); values that don't terminate in base 10
    (e.g. 2/3) come out as long repeating decimals. Every score field must be
    quantized before serialization or it leaks precision noise into scores.json
    and the report tables.
    """
    if value is None:
        return None
    return str(value.quantize(_QUANT, rounding=ROUND_HALF_UP))


def _read_json_list(
    path: Path,
    model,
    label: str,
    *,
    require_nonempty: bool = False,
) -> tuple[object, ...]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValidationError(f"{label}: invalid JSON: {exc}") from exc
    if not isinstance(raw, list):
        raise ValidationError(f"{label}: root must be a list")
    if require_nonempty and not raw:
        raise ValidationError(f"{label}: must not be empty")
    return tuple(model.from_dict(item, f"{label}[{index}]") for index, item in enumerate(raw))


def _dataset_path(args: argparse.Namespace) -> Path:
    return args.dataset or PROJECT_ROOT / "benchmarks" / "strict" / "data" / f"{args.client}.yaml"


def _run_dir(args: argparse.Namespace) -> Path:
    if getattr(args, "run_dir", None):
        return args.run_dir
    run_id = getattr(args, "run_id", None) or datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return PROJECT_ROOT / "benchmarks" / "strict" / "runs" / run_id


def _load_context(args: argparse.Namespace) -> tuple[StrictDataset, object, object, dict[str, str]]:
    dataset = load_dataset(_dataset_path(args))
    if dataset.client != args.client:
        raise ValidationError(f"dataset.client: expected '{args.client}', got '{dataset.client}'")
    coverage = check_coverage(
        dataset,
        project_root=args.project_root,
        expected_count=args.expected_count,
        min_questions_per_branch=min(2, args.expected_count),
        expected_categories=None if args.no_category_check else None,
    ) if args.no_category_check else check_coverage(
        dataset,
        project_root=args.project_root,
        expected_count=args.expected_count,
        min_questions_per_branch=min(2, args.expected_count),
    )
    config = load_client_config(args.client, project_root=args.project_root)
    repo_paths = {
        str(repo["name"]): str(repo["path"])
        for repo in config.get("repos", [])
        if repo.get("name") and repo.get("path")
    }
    verification = verify_dataset(dataset, repo_paths)
    return dataset, coverage, verification, repo_paths


def _status_dict(status: QuestionStatus) -> dict[str, object]:
    return asdict(status)


def _verification_payload(dataset: StrictDataset, coverage, verification) -> dict[str, object]:
    return {
        "client": dataset.client,
        "suite_version": dataset.suite_version,
        "gold_revision": dataset.gold_revision,
        "question_count": len(dataset.questions),
        "coverage_valid": coverage.valid,
        "coverage_errors": list(coverage.errors),
        "coverage_matrix": [dict(row) for row in coverage.matrix],
        "valid_count": verification.valid_count,
        "stale_count": verification.stale_count,
        "blocked_count": verification.blocked_count,
        "statuses": [_status_dict(status) for status in verification.statuses],
    }


def _require_gold_valid(coverage, verification) -> None:
    if not coverage.valid or verification.stale_count or verification.blocked_count:
        raise ValidationError("gold verification failed; inspect verify-gold output")


def _batches(questions: Sequence[GoldQuestion]) -> list[tuple[GoldQuestion, ...]]:
    return [tuple(questions[index:index + 5]) for index in range(0, len(questions), 5)]


def _write_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, default=_json_default) + "\n", encoding="utf-8")


def _command_verify(args: argparse.Namespace) -> int:
    dataset, coverage, verification, _ = _load_context(args)
    payload = _verification_payload(dataset, coverage, verification)
    print(json.dumps(payload, indent=2))
    return 0 if coverage.valid and not verification.stale_count and not verification.blocked_count else 1


def _candidate_template(question: GoldQuestion) -> dict[str, object]:
    return {
        "question_id": question.id,
        "answer": "REPLACE_WITH_SOURCE_BACKED_ANSWER",
        "client": question.client,
        "repositories": [],
        "branches": [],
        "model": "GitHub Copilot",
        "session_id": "REPLACE_WITH_FRESH_SESSION_ID",
        "timestamp": "2026-01-01T00:00:00Z",
        "tool_trace": [],
        "evidence": [],
        "duration_ms": 0,
        "retrieval_errors": [],
        "unavailable_tools": [],
    }


def _judgment_template(question: GoldQuestion) -> dict[str, object]:
    return {
        "question_id": question.id,
        "facts": [{"id": fact.id, "status": "pass", "evidence": [], "reason": "REPLACE_WITH_REASON"} for fact in question.required_facts],
        "sets": [{"id": item.id, "missing": [], "extra": [], "order_correct": True} for item in question.required_sets],
        "citations": {"correct": 0, "required": len(question.required_evidence), "wrong_branch": False},
        "contradictions": [],
        "unsupported_claims": [],
        "routing": {"required_tools_used": False, "notes": "REPLACE_WITH_NOTES"},
        "confidence": "HIGH",
    }


def _command_export_blind(args: argparse.Namespace) -> int:
    dataset, coverage, verification, _ = _load_context(args)
    _require_gold_valid(coverage, verification)
    run_dir = _run_dir(args)
    run_dir.mkdir(parents=True, exist_ok=True)
    for number, batch in enumerate(_batches([q for q in dataset.questions if q.status == "ACTIVE"]), 1):
        batch_id = f"batch-{number:02d}"
        (run_dir / f"blind-{batch_id}.md").write_text(build_blind_prompt(batch, batch_id), encoding="utf-8")
        _write_json(run_dir / f"candidate-template-{batch_id}.json", [_candidate_template(q) for q in batch])
    print(run_dir)
    return 0


def _index_unique(items: Sequence[object], label: str) -> dict[str, object]:
    result: dict[str, object] = {}
    for item in items:
        identifier = str(getattr(item, "question_id"))
        if identifier in result:
            raise ValidationError(f"{label}: duplicate question_id '{identifier}'")
        result[identifier] = item
    return result


def _command_export_judge(args: argparse.Namespace) -> int:
    dataset, coverage, verification, _ = _load_context(args)
    _require_gold_valid(coverage, verification)
    candidates = _read_json_list(args.candidates, CandidateArtifact, "candidates")
    for candidate in candidates:
        validate_candidate_metadata(candidate)
    candidate_index = _index_unique(candidates, "candidates")
    active = [q for q in dataset.questions if q.status == "ACTIVE"]
    if set(candidate_index) != {q.id for q in active}:
        raise ValidationError("candidates: IDs must exactly match active gold questions")
    run_dir = _run_dir(args)
    run_dir.mkdir(parents=True, exist_ok=True)
    for number, batch in enumerate(_batches(active), 1):
        batch_id = f"batch-{number:02d}"
        batch_candidates = [candidate_index[q.id] for q in batch]
        (run_dir / f"judge-{batch_id}.md").write_text(
            build_judge_prompt(batch, batch_candidates, batch_id), encoding="utf-8"
        )
        _write_json(run_dir / f"judgment-template-{batch_id}.json", [_judgment_template(q) for q in batch])
    print(run_dir)
    return 0


def _score_row(
    question: GoldQuestion,
    candidate: CandidateArtifact | None,
    judgment: JudgeOutput | None,
    score: QuestionScore | None,
    status: str,
    reason: str,
) -> dict[str, object]:
    failed_facts = [
        {"id": fact.id, "status": fact.status, "evidence": list(fact.evidence), "reason": fact.reason}
        for fact in judgment.facts
        if fact.status != "pass"
    ] if judgment else []
    exact_fact_ids = {
        fact.id for fact in question.required_facts if fact.match in {"exact", "numeric"}
    }
    judged_facts = {fact.id: fact for fact in judgment.facts} if judgment else {}
    exact_values = [
        {"pass": Decimal("1"), "partial": Decimal("0.5")}.get(judged_facts[identifier].status, Decimal("0"))
        for identifier in exact_fact_ids
        if identifier in judged_facts
    ]
    row: dict[str, object] = {
        "question_id": question.id,
        "category": question.category,
        "status": status,
        "reason": reason,
        "duration_ms": candidate.duration_ms if candidate else None,
        "failed_fact_ids": [item["id"] for item in failed_facts],
        "failed_facts": failed_facts,
        "exact_value_accuracy": (
            _decimal_str(sum(exact_values, Decimal("0")) / Decimal(len(exact_values)))
            if exact_values else None
        ),
    }
    score_fields = (
        "retrieval", "answer", "combined", "evidence_score", "repository_file_score",
        "branch_score", "routing_score", "fact_score", "set_score", "set_completeness",
        "set_precision", "citation_score", "integrity_score",
    )
    for field in score_fields:
        value = getattr(score, field) if score else None
        row[field] = _decimal_str(value)
    row["critical_errors"] = list(score.critical_errors) if score else []
    row["critical_cap_applied"] = score.critical_cap_applied if score else False
    row["disputed_fact_ids"] = list(score.disputed_fact_ids) if score else []
    row["disagreement_dimensions"] = list(score.disagreement_dimensions) if score else []
    row["original_status"] = score.original_status if score else None
    row["adjudicator"] = score.adjudicator if score else None
    row["adjudicated_at"] = score.adjudicated_at if score else None
    row["adjudication_rationale"] = score.adjudication_rationale if score else None
    return row


def _source_commits(dataset: StrictDataset) -> dict[str, dict[str, str]]:
    result: dict[str, dict[str, str]] = {}
    for question in dataset.questions:
        for repo, branches in question.source_snapshot.items():
            result.setdefault(repo, {}).update(dict(branches))
    return result


def _command_validate(args: argparse.Namespace) -> int:
    dataset, coverage, verification, _ = _load_context(args)
    if not coverage.valid:
        raise ValidationError("gold coverage validation failed; run verify-gold for details")
    candidates = _read_json_list(args.candidates, CandidateArtifact, "candidates")
    judgments = _read_json_list(args.judgments, JudgeOutput, "judgments")
    second = _read_json_list(
        args.second_judgments,
        JudgeOutput,
        "second_judgments",
        require_nonempty=True,
    ) if args.second_judgments else ()
    adjudications = _read_json_list(
        args.adjudications,
        Adjudication,
        "adjudications",
        require_nonempty=True,
    ) if args.adjudications else ()
    candidate_index = _index_unique(candidates, "candidates")
    judgment_index = _index_unique(judgments, "judgments")
    second_index = _index_unique(second, "second_judgments")
    adjudication_index = _index_unique(adjudications, "adjudications")
    expected_ids = {question.id for question in dataset.questions if question.status == "ACTIVE"}
    if set(candidate_index) != expected_ids:
        raise ValidationError("candidates: IDs must exactly match active gold questions")
    if set(judgment_index) != expected_ids:
        raise ValidationError("judgments: IDs must exactly match active gold questions")
    if not set(second_index) <= expected_ids:
        raise ValidationError("second_judgments: IDs must be active gold questions")
    if not set(adjudication_index) <= expected_ids:
        raise ValidationError("adjudications: IDs must be active gold questions")
    status_index = {status.question_id: status for status in verification.statuses}
    invalid_adjudications = sorted(
        identifier
        for identifier in adjudication_index
        if status_index[identifier].status != "VALID"
    )
    if invalid_adjudications:
        raise ValidationError(
            "adjudications: questions must be source-valid: "
            + ", ".join(invalid_adjudications)
        )
    rows: list[dict[str, object]] = []
    for question in dataset.questions:
        source_status = status_index[question.id]
        candidate = candidate_index.get(question.id)
        if source_status.status != "VALID":
            rows.append(_score_row(question, candidate, None, None, source_status.status, source_status.reason))
            continue
        if not isinstance(candidate, CandidateArtifact) or not isinstance(judgment_index.get(question.id), JudgeOutput):
            raise ValidationError(f"question {question.id}: candidate and judgment are required")
        judgment = judgment_index[question.id]
        second_judgment = second_index.get(question.id)
        adjudication = adjudication_index.get(question.id)
        score = score_question(
            question,
            candidate,
            judgment,
            second_judgment=second_judgment if isinstance(second_judgment, JudgeOutput) else None,
            adjudication=adjudication if isinstance(adjudication, Adjudication) else None,
        )
        effective_judgment = adjudication.judgment if isinstance(adjudication, Adjudication) else judgment
        rows.append(_score_row(
            question,
            candidate,
            effective_judgment,
            score,
            score.status,
            "deterministic scoring",
        ))

    counts = {name: sum(row["status"] == name for row in rows) for name in ("SCORED", "ADJUDICATED", "STALE", "BLOCKED", "DISPUTED", "REJUDGE_REQUIRED")}
    overlap_ids = sorted(set(judgment_index) & set(second_index))
    agreement = [
        compare_judgments(
            next(question for question in dataset.questions if question.id == identifier),
            judgment_index[identifier],
            second_index[identifier],
        )
        for identifier in overlap_ids
    ]
    agreement_by_id = dict(zip(overlap_ids, agreement, strict=True))
    dimension_counts = {
        dimension: sum(dimension in item.dimensions for item in agreement)
        for dimension in ("facts", "sets", "citations", "routing", "contradictions", "unsupported_claims")
    }
    agreement_by_category = {
        category: {
            "overlap_count": len(items),
            "raw_disagreement_count": sum(item.raw_disagreement for item in items),
            "material_disagreement_count": sum(item.material_disagreement for item in items),
        }
        for category in sorted({question.category for question in dataset.questions})
        if (items := [
            agreement_by_id[question.id]
            for question in dataset.questions
            if question.category == category and question.id in agreement_by_id
        ])
    }
    payload = {
        "evaluation_version": "1.2.0",
        "suite_version": dataset.suite_version,
        "gold_revision": dataset.gold_revision,
        "client": dataset.client,
        "source_commits": _source_commits(dataset),
        "candidate_models": sorted({item.model for item in candidates}),
        "judge_models": [args.judge_model],
        "timestamps": sorted({item.timestamp for item in candidates}),
        "coverage_matrix": [dict(row) for row in coverage.matrix],
        "agreement_by_category": agreement_by_category,
        "summary": {
            "question_count": len(rows),
            "scored_count": counts["SCORED"],
            "adjudicated_count": counts["ADJUDICATED"],
            "stale_count": counts["STALE"],
            "blocked_count": counts["BLOCKED"],
            "disputed_count": counts["DISPUTED"],
            "rejudge_required_count": counts["REJUDGE_REQUIRED"],
            "coverage_valid": coverage.valid,
            "judgment_overlap_count": len(overlap_ids),
            "raw_disagreement_count": sum(item.raw_disagreement for item in agreement),
            "material_disagreement_count": sum(item.material_disagreement for item in agreement),
            "disagreement_dimensions": dimension_counts,
        },
        "questions": rows,
    }
    run_dir = _run_dir(args)
    _write_json(run_dir / "scores.json", payload)
    print(run_dir / "scores.json")
    return 0


def _command_export_adjudication(args: argparse.Namespace) -> int:
    dataset, coverage, verification, _ = _load_context(args)
    _require_gold_valid(coverage, verification)
    candidates = _read_json_list(args.candidates, CandidateArtifact, "candidates")
    judgments = _read_json_list(args.judgments, JudgeOutput, "judgments")
    second = _read_json_list(
        args.second_judgments,
        JudgeOutput,
        "second_judgments",
        require_nonempty=True,
    ) if args.second_judgments else ()
    candidate_index = _index_unique(candidates, "candidates")
    judgment_index = _index_unique(judgments, "judgments")
    second_index = _index_unique(second, "second_judgments")
    active = [question for question in dataset.questions if question.status == "ACTIVE"]
    expected_ids = {question.id for question in active}
    if set(candidate_index) != expected_ids:
        raise ValidationError("candidates: IDs must exactly match active gold questions")
    if set(judgment_index) != expected_ids:
        raise ValidationError("judgments: IDs must exactly match active gold questions")
    if not set(second_index) <= expected_ids:
        raise ValidationError("second_judgments: IDs must be active gold questions")
    unresolved: list[GoldQuestion] = []
    for question in active:
        score = score_question(
            question,
            candidate_index[question.id],
            judgment_index[question.id],
            second_judgment=second_index.get(question.id),
        )
        if score.status in {"DISPUTED", "REJUDGE_REQUIRED"}:
            unresolved.append(question)
    if not unresolved:
        raise ValidationError("adjudication export: no unresolved questions")
    run_dir = _run_dir(args)
    prompt_path = run_dir / "adjudication-prompt.md"
    template_path = run_dir / "adjudication-template.json"
    for path in (prompt_path, template_path):
        if path.exists() and path.stat().st_size:
            raise ValidationError(f"adjudication export: refuses to overwrite non-empty {path.name}")
    unresolved_ids = {question.id for question in unresolved}
    prompt = build_adjudication_prompt(
        unresolved,
        [candidate_index[question.id] for question in unresolved],
        [judgment_index[question.id] for question in unresolved],
        [second_index[identifier] for identifier in sorted(unresolved_ids & set(second_index))],
        "manual-adjudication",
    )
    run_dir.mkdir(parents=True, exist_ok=True)
    prompt_path.write_text(prompt, encoding="utf-8")
    _write_json(template_path, build_adjudication_template(unresolved))
    print(run_dir)
    return 0


def _command_report(args: argparse.Namespace) -> int:
    json_path, markdown_path = write_report(args.scores, _run_dir(args))
    print(json_path)
    print(markdown_path)
    return 0


def _add_gold_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--client", required=True)
    parser.add_argument("--dataset", type=Path)
    parser.add_argument("--project-root", type=Path, default=PROJECT_ROOT)
    parser.add_argument("--expected-count", type=int, default=40)
    parser.add_argument("--no-category-check", action="store_true")


def _add_run_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--run-id")
    parser.add_argument("--run-dir", type=Path)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    verify = commands.add_parser("verify-gold")
    _add_gold_options(verify)
    verify.set_defaults(handler=_command_verify)

    blind = commands.add_parser("export-blind")
    _add_gold_options(blind)
    _add_run_options(blind)
    blind.set_defaults(handler=_command_export_blind)

    judge = commands.add_parser("export-judge")
    _add_gold_options(judge)
    _add_run_options(judge)
    judge.add_argument("--candidates", type=Path, required=True)
    judge.set_defaults(handler=_command_export_judge)

    validate = commands.add_parser("validate-judgments")
    _add_gold_options(validate)
    _add_run_options(validate)
    validate.add_argument("--candidates", type=Path, required=True)
    validate.add_argument("--judgments", type=Path, required=True)
    validate.add_argument("--second-judgments", type=Path)
    validate.add_argument("--adjudications", type=Path)
    validate.add_argument("--judge-model", default="GitHub Copilot")
    validate.set_defaults(handler=_command_validate)

    adjudicate = commands.add_parser("export-adjudication")
    _add_gold_options(adjudicate)
    _add_run_options(adjudicate)
    adjudicate.add_argument("--candidates", type=Path, required=True)
    adjudicate.add_argument("--judgments", type=Path, required=True)
    adjudicate.add_argument("--second-judgments", type=Path)
    adjudicate.set_defaults(handler=_command_export_adjudication)

    report = commands.add_parser("report")
    _add_run_options(report)
    report.add_argument("--scores", type=Path, required=True)
    report.set_defaults(handler=_command_report)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    try:
        args = build_parser().parse_args(argv)
        return int(args.handler(args))
    except (FileNotFoundError, ValidationError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
