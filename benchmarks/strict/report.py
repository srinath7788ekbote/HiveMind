"""Deterministic JSON and Markdown reporting for strict benchmark runs."""

from __future__ import annotations

import json
import os
from decimal import ROUND_HALF_UP, Decimal, localcontext
from pathlib import Path
from statistics import median
from typing import Iterable, Mapping


_DECIMAL_FIELDS = (
    "retrieval",
    "answer",
    "combined",
    "fact_score",
    "set_completeness",
    "set_precision",
    "citation_score",
    "branch_score",
)
_RESOLVED_STATUSES = frozenset({"SCORED", "ADJUDICATED"})
_COUNTED_STATUSES = frozenset({"SCORED", "ADJUDICATED", "DISPUTED", "REJUDGE_REQUIRED", "STALE", "BLOCKED"})


def _average(rows: list[Mapping[str, object]], field: str) -> str | None:
    values = [Decimal(str(row[field])) for row in rows if row.get(field) is not None]
    if not values:
        return None
    with localcontext() as context:
        context.prec = 50
        average = sum(values) / Decimal(len(values))
        return str(average.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP))


def _percentile(values: Iterable[int], percentile: Decimal) -> str | None:
    ordered = sorted(values)
    if not ordered:
        return None
    if percentile == Decimal("0.5"):
        return format(Decimal(str(median(ordered))), "f")
    rank = max(0, (Decimal(len(ordered)) * percentile).to_integral_value(rounding="ROUND_CEILING") - 1)
    return str(ordered[int(rank)])


def _validate_string_list(value: object, path: str) -> None:
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise ValueError(f"{path} must be a list of strings")


def _validate_question_rows(raw_questions: list[object]) -> list[dict[str, object]]:
    questions: list[dict[str, object]] = []
    for index, row in enumerate(raw_questions):
        if not isinstance(row, dict):
            raise ValueError(f"scores.questions[{index}] must be an object")
        for field in ("question_id", "category", "status"):
            if not isinstance(row.get(field), str) or not str(row[field]).strip():
                raise ValueError(f"scores.questions[{index}].{field} must be a non-empty string")
        if row["status"] not in _COUNTED_STATUSES:
            raise ValueError(f"scores.questions[{index}].status is invalid")
        duration = row.get("duration_ms")
        if duration is not None and (isinstance(duration, bool) or not isinstance(duration, int) or duration < 0):
            raise ValueError(f"scores.questions[{index}].duration_ms must be a non-negative integer or null")
        for field in ("failed_fact_ids", "critical_errors", "disagreement_dimensions"):
            if field in row:
                _validate_string_list(row[field], f"scores.questions[{index}].{field}")
        questions.append(row)
    return questions


def _markdown_cell(value: object) -> str:
    return str(value if value is not None else "").replace("|", "\\|").replace("\n", " ")


def build_report(scores: Mapping[str, object]) -> dict[str, object]:
    """Reduce a validated scores artifact into deterministic report data."""
    raw_questions = scores.get("questions")
    if not isinstance(raw_questions, list):
        raise ValueError("scores.questions must be a list")
    questions = _validate_question_rows(raw_questions)
    scored = [row for row in questions if row.get("status") in _RESOLVED_STATUSES]
    summary = dict(scores.get("summary", {})) if isinstance(scores.get("summary"), dict) else {}
    agreement_fields = (
        "judgment_overlap_count",
        "raw_disagreement_count",
        "material_disagreement_count",
        "disagreement_dimensions",
    )
    agreement_diagnostics_status = (
        "reported" if all(field in summary for field in agreement_fields) else "unavailable"
    )
    question_count = len(questions)
    status_counts = {
        status: sum(row.get("status") == status for row in questions)
        for status in _COUNTED_STATUSES
    }
    declared_total = sum(int(summary.get(f"{status.lower()}_count", 0)) for status in _COUNTED_STATUSES)
    if declared_total and declared_total != question_count:
        raise ValueError("summary status counts must equal question count")
    resolved_count = len(scored)
    unresolved_count = status_counts["DISPUTED"] + status_counts["REJUDGE_REQUIRED"]
    coverage = Decimal(resolved_count) / Decimal(question_count) if question_count else Decimal("0")
    category_rows_map = {
        category: [row for row in questions if str(row.get("category", "unknown")) == category]
        for category in sorted({str(row.get("category", "unknown")) for row in questions})
    }
    empty_categories = [
        category
        for category, rows in category_rows_map.items()
        if not any(row.get("status") in _RESOLVED_STATUSES for row in rows)
    ]
    if coverage < Decimal("0.5"):
        headline_status = "INSUFFICIENT"
        warning = "Resolved coverage is below 50%; headline metrics are unavailable."
    elif coverage < Decimal("0.8") or empty_categories:
        headline_status = "PROVISIONAL"
        detail = f" Categories without resolved questions: {', '.join(empty_categories)}." if empty_categories else ""
        warning = f"Metrics cover only the resolved subset ({resolved_count}/{question_count}).{detail}"
    else:
        headline_status = "FINAL"
        warning = None
    for field in _DECIMAL_FIELDS:
        summary[field] = _average(scored, field)
    if headline_status == "INSUFFICIENT":
        for field in _DECIMAL_FIELDS:
            summary[field] = None
    durations = [int(row["duration_ms"]) for row in questions if isinstance(row.get("duration_ms"), int)]
    summary["median_retrieval_ms"] = _percentile(durations, Decimal("0.5"))
    summary["p95_retrieval_ms"] = _percentile(durations, Decimal("0.95"))
    summary["critical_error_count"] = sum(len(row.get("critical_errors", [])) for row in scored)
    summary["exact_value_accuracy"] = _average(scored, "exact_value_accuracy")
    if headline_status == "INSUFFICIENT":
        summary["exact_value_accuracy"] = None
    summary.update({
        "question_count": question_count,
        "scored_count": status_counts["SCORED"],
        "adjudicated_count": status_counts["ADJUDICATED"],
        "disputed_count": status_counts["DISPUTED"],
        "rejudge_required_count": status_counts["REJUDGE_REQUIRED"],
        "stale_count": status_counts["STALE"],
        "blocked_count": status_counts["BLOCKED"],
        "resolved_count": resolved_count,
        "unresolved_count": unresolved_count,
        "resolved_coverage": str(coverage.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)),
        "headline_status": headline_status,
        "warning": warning,
        "agreement_diagnostics_status": agreement_diagnostics_status,
    })

    categories: dict[str, dict[str, object]] = {}
    for category in sorted({str(row.get("category", "unknown")) for row in questions}):
        category_rows = [row for row in questions if str(row.get("category", "unknown")) == category]
        category_scored = [row for row in category_rows if row.get("status") in _RESOLVED_STATUSES]
        categories[category] = {
            "question_count": len(category_rows),
            "resolved_count": len(category_scored),
            "scored_count": sum(row.get("status") == "SCORED" for row in category_rows),
            "adjudicated_count": sum(row.get("status") == "ADJUDICATED" for row in category_rows),
            "stale_count": sum(row.get("status") == "STALE" for row in category_rows),
            "blocked_count": sum(row.get("status") == "BLOCKED" for row in category_rows),
            "disputed_count": sum(row.get("status") == "DISPUTED" for row in category_rows),
            "rejudge_required_count": sum(row.get("status") == "REJUDGE_REQUIRED" for row in category_rows),
            "critical_error_count": sum(len(row.get("critical_errors", [])) for row in category_scored),
            "retrieval": _average(category_scored, "retrieval"),
            "answer": _average(category_scored, "answer"),
            "combined": _average(category_scored, "combined"),
            "exact_value_accuracy": _average(category_scored, "exact_value_accuracy"),
            "set_completeness": _average(category_scored, "set_completeness"),
            "set_precision": _average(category_scored, "set_precision"),
            "citation_score": _average(category_scored, "citation_score"),
            "branch_score": _average(category_scored, "branch_score"),
            "median_retrieval_ms": _percentile(
                [int(row["duration_ms"]) for row in category_rows if isinstance(row.get("duration_ms"), int)],
                Decimal("0.5"),
            ),
            "p95_retrieval_ms": _percentile(
                [int(row["duration_ms"]) for row in category_rows if isinstance(row.get("duration_ms"), int)],
                Decimal("0.95"),
            ),
        }

    return {
        "evaluation_version": scores.get("evaluation_version", "1.0.0"),
        "suite_version": scores.get("suite_version"),
        "gold_revision": scores.get("gold_revision"),
        "client": scores.get("client"),
        "source_commits": scores.get("source_commits", {}),
        "candidate_models": scores.get("candidate_models", []),
        "judge_models": scores.get("judge_models", ["GitHub Copilot"]),
        "timestamps": scores.get("timestamps", []),
        "summary": summary,
        "categories": categories,
        "agreement_by_category": scores.get("agreement_by_category", {}),
        "coverage_matrix": scores.get("coverage_matrix", []),
        "questions": questions,
    }


def render_markdown(report: Mapping[str, object]) -> str:
    """Render a compact human-readable report without changing score semantics."""
    summary = report.get("summary", {})
    if not isinstance(summary, Mapping):
        summary = {}
    lines = [
        "# Strict Benchmark Report",
        "",
        f"- Client: `{report.get('client')}`",
        f"- Suite: `{report.get('suite_version')}`",
        f"- Evaluation version: `{report.get('evaluation_version')}`",
        f"- Gold revision: `{report.get('gold_revision')}`",
        f"- Candidate models: {', '.join(report.get('candidate_models', []))}",
        f"- Judge models: {', '.join(report.get('judge_models', []))}",
        f"- Run timestamps: {', '.join(report.get('timestamps', []))}",
        f"- Headline status: `{summary.get('headline_status')}`",
        f"- Resolved coverage: {summary.get('resolved_count', 0)}/{summary.get('question_count', 0)} ({summary.get('resolved_coverage')})",
        f"- Scored: {summary.get('scored_count', 0)}",
        f"- Adjudicated: {summary.get('adjudicated_count', 0)}",
        f"- Stale: {summary.get('stale_count', 0)}",
        f"- Blocked: {summary.get('blocked_count', 0)}",
        f"- Disputed: {summary.get('disputed_count', 0)}",
        f"- Rejudge required: {summary.get('rejudge_required_count', 0)}",
        f"- Agreement diagnostics: {summary.get('agreement_diagnostics_status', 'unavailable')}",
        "",
        "| Metric | Exact value |",
        "|---|---:|",
    ]
    if summary.get("warning"):
        lines[lines.index("| Metric | Exact value |")] = f"> WARNING: {summary.get('warning')}\n\n| Metric | Exact value |"
    for field in ("retrieval", "answer", "combined", "fact_score", "set_completeness", "set_precision", "citation_score", "branch_score"):
        lines.append(f"| {field.replace('_', ' ').title()} | {summary.get(field)} |")
    lines.extend([
        f"| Median retrieval ms | {summary.get('median_retrieval_ms')} |",
        f"| P95 retrieval ms | {summary.get('p95_retrieval_ms')} |",
        "",
        "## Source Commits",
        "",
        "| Repository | Branch | Commit |",
        "|---|---|---|",
    ])
    source_commits = report.get("source_commits", {})
    if isinstance(source_commits, Mapping):
        for repo, branches in sorted(source_commits.items()):
            if isinstance(branches, Mapping):
                for branch, commit in sorted(branches.items()):
                    lines.append(f"| {repo} | {branch} | `{commit}` |")
    lines.extend([
        "",
        "## Coverage",
        "",
        "| Repository | Branch | Covered | Blocked | Missing |",
        "|---|---|---:|---:|---:|",
    ])
    coverage = report.get("coverage_matrix", [])
    if isinstance(coverage, list):
        for row in coverage:
            if isinstance(row, Mapping):
                lines.append(
                    f"| {row.get('repo')} | {row.get('branch')} | {row.get('covered')} | "
                    f"{row.get('blocked')} | {row.get('missing')} |"
                )
    lines.extend([
        "",
        "## Categories",
        "",
        "| Category | Resolved | Scored | Adjudicated | Stale | Blocked | Disputed | Rejudge | Critical errors | Retrieval | Answer | Combined | Exact values | Set completeness | Set precision | Citations | Branch | Median ms | P95 ms |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ])
    categories = report.get("categories", {})
    if isinstance(categories, Mapping):
        for category, values in sorted(categories.items()):
            if isinstance(values, Mapping):
                lines.append(
                    f"| {category} | {values.get('resolved_count')} | {values.get('scored_count')} | "
                    f"{values.get('adjudicated_count')} | {values.get('stale_count')} | "
                    f"{values.get('blocked_count')} | {values.get('disputed_count')} | "
                    f"{values.get('rejudge_required_count')} | {values.get('critical_error_count')} | "
                    f"{values.get('retrieval')} | {values.get('answer')} | {values.get('combined')} | "
                    f"{values.get('exact_value_accuracy')} | {values.get('set_completeness')} | "
                    f"{values.get('set_precision')} | {values.get('citation_score')} | "
                    f"{values.get('branch_score')} | {values.get('median_retrieval_ms')} | "
                    f"{values.get('p95_retrieval_ms')} |"
                )
    lines.extend([
        "",
        "## Agreement",
        "",
        f"- Judgment overlap: {summary.get('judgment_overlap_count', 'N/A')}",
        f"- Raw disagreements: {summary.get('raw_disagreement_count', 'N/A')}",
        f"- Material disagreements: {summary.get('material_disagreement_count', 'N/A')}",
        "",
        "| Dimension | Disagreements |",
        "|---|---:|",
    ])
    dimensions = summary.get("disagreement_dimensions", {})
    if isinstance(dimensions, Mapping):
        for dimension, count in sorted(dimensions.items()):
            lines.append(f"| {dimension} | {count} |")
    lines.extend([
        "",
        "| Category | Overlap | Raw disagreements | Material disagreements |",
        "|---|---:|---:|---:|",
    ])
    agreement_by_category = report.get("agreement_by_category", {})
    if isinstance(agreement_by_category, Mapping):
        for category, values in sorted(agreement_by_category.items()):
            if isinstance(values, Mapping):
                lines.append(
                    f"| {category} | {values.get('overlap_count')} | "
                    f"{values.get('raw_disagreement_count')} | "
                    f"{values.get('material_disagreement_count')} |"
                )
    adjudicated_rows = [
        row
        for row in report.get("questions", [])
        if isinstance(row, Mapping) and row.get("status") == "ADJUDICATED"
    ]
    lines.extend([
        "",
        "## Adjudications",
        "",
        "| ID | Status | Original status | Adjudicator | Adjudicated at | Rationale |",
        "|---|---|---|---|---|---|",
    ])
    for row in adjudicated_rows:
        lines.append(
            f"| {_markdown_cell(row.get('question_id'))} | {_markdown_cell(row.get('status'))} | "
            f"{_markdown_cell(row.get('original_status'))} | {_markdown_cell(row.get('adjudicator'))} | "
            f"{_markdown_cell(row.get('adjudicated_at'))} | "
            f"{_markdown_cell(row.get('adjudication_rationale'))} |"
        )
    lines.extend([
        "",
        "## Questions",
        "",
        "| ID | Status | Retrieval | Answer | Combined | Failed facts |",
        "|---|---|---:|---:|---:|---|",
    ])
    questions = report.get("questions", [])
    if isinstance(questions, list):
        for row in questions:
            if not isinstance(row, Mapping):
                continue
            failed = ", ".join(str(item) for item in row.get("failed_fact_ids", []))
            lines.append(
                f"| {row.get('question_id')} | {row.get('status')} | {row.get('retrieval')} | "
                f"{row.get('answer')} | {row.get('combined')} | {failed} |"
            )
    return "\n".join(lines) + "\n"


def write_report(scores_path: Path, run_dir: Path) -> tuple[Path, Path]:
    """Load a scores artifact and write JSON plus Markdown reports."""
    scores = json.loads(scores_path.read_text(encoding="utf-8"))
    if not isinstance(scores, dict):
        raise ValueError("scores root must be an object")
    report = build_report(scores)
    json_content = json.dumps(report, indent=2) + "\n"
    markdown_content = render_markdown(report)
    run_dir.mkdir(parents=True, exist_ok=True)
    json_path = run_dir / "report.json"
    markdown_path = run_dir / "report.md"
    json_temp = run_dir / ".report.json.tmp"
    markdown_temp = run_dir / ".report.md.tmp"
    try:
        json_temp.write_text(json_content, encoding="utf-8")
        markdown_temp.write_text(markdown_content, encoding="utf-8")
        os.replace(json_temp, json_path)
        os.replace(markdown_temp, markdown_path)
    finally:
        json_temp.unlink(missing_ok=True)
        markdown_temp.unlink(missing_ok=True)
    return json_path, markdown_path
