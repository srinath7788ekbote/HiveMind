from __future__ import annotations

import json
from pathlib import Path

import pytest

from benchmarks.strict.report import build_report, render_markdown, write_report


def _row(identifier: int, status: str, category: str = "structural") -> dict[str, object]:
    resolved = status in {"SCORED", "ADJUDICATED"}
    return {
        "question_id": f"q-{identifier}",
        "category": category,
        "status": status,
        "duration_ms": 10,
        "combined": "0.8" if resolved else None,
        "retrieval": "0.7" if resolved else None,
        "answer": "0.9" if resolved else None,
        "fact_score": "1" if resolved else None,
        "set_completeness": "1" if resolved else None,
        "set_precision": "1" if resolved else None,
        "citation_score": "0.5" if resolved else None,
        "branch_score": "1" if resolved else None,
        "exact_value_accuracy": "1" if resolved else None,
        "critical_errors": [],
        "disagreement_dimensions": ["facts"] if status == "DISPUTED" else [],
        "failed_fact_ids": [],
    }


def _scores(rows: list[dict[str, object]]) -> dict[str, object]:
    return {
        "evaluation_version": "1.1.0",
        "suite_version": "1.0.0",
        "client": "client",
        "timestamps": ["2026-08-05T20:00:00Z"],
        "summary": {
            "question_count": len(rows),
            "scored_count": sum(row["status"] == "SCORED" for row in rows),
            "adjudicated_count": sum(row["status"] == "ADJUDICATED" for row in rows),
            "disputed_count": sum(row["status"] == "DISPUTED" for row in rows),
            "rejudge_required_count": sum(row["status"] == "REJUDGE_REQUIRED" for row in rows),
            "stale_count": 0,
            "blocked_count": 0,
            "raw_disagreement_count": 1,
            "material_disagreement_count": 1,
            "judgment_overlap_count": 1,
            "disagreement_dimensions": {"facts": 1},
        },
        "questions": rows,
        "agreement_by_category": {
            "structural": {
                "overlap_count": 1,
                "raw_disagreement_count": 1,
                "material_disagreement_count": 1,
            }
        },
    }


def test_final_report_requires_eighty_percent_and_category_coverage() -> None:
    rows = [_row(index, "SCORED") for index in range(8)] + [_row(8, "DISPUTED"), _row(9, "REJUDGE_REQUIRED")]
    report = build_report(_scores(rows))
    assert report["summary"]["headline_status"] == "FINAL"
    assert report["summary"]["resolved_count"] == 8
    assert report["summary"]["resolved_coverage"] == "0.8000"
    assert report["summary"]["combined"] == "0.8000"
    assert report["summary"]["warning"] is None


def test_provisional_report_keeps_metrics_and_warns() -> None:
    rows = [_row(index, "SCORED") for index in range(6)] + [_row(index, "DISPUTED") for index in range(6, 10)]
    report = build_report(_scores(rows))
    assert report["summary"]["headline_status"] == "PROVISIONAL"
    assert report["summary"]["resolved_coverage"] == "0.6000"
    assert report["summary"]["combined"] == "0.8000"
    assert "resolved subset" in report["summary"]["warning"]


def test_insufficient_report_suppresses_headline_metrics() -> None:
    rows = [_row(index, "ADJUDICATED") for index in range(4)] + [_row(index, "DISPUTED") for index in range(4, 10)]
    report = build_report(_scores(rows))
    assert report["summary"]["headline_status"] == "INSUFFICIENT"
    assert report["summary"]["combined"] is None
    assert report["summary"]["retrieval"] is None
    assert report["summary"]["resolved_coverage"] == "0.4000"


def test_zero_resolved_category_forces_provisional() -> None:
    rows = [_row(index, "SCORED", "structural") for index in range(9)]
    rows.append(_row(9, "DISPUTED", "negative"))
    report = build_report(_scores(rows))
    assert report["summary"]["headline_status"] == "PROVISIONAL"
    assert "negative" in report["summary"]["warning"]


def test_report_rejects_impossible_counts() -> None:
    scores = _scores([_row(0, "SCORED")])
    scores["summary"]["disputed_count"] = 1
    with pytest.raises(ValueError, match="status counts"):
        build_report(scores)


def test_markdown_matches_coverage_and_agreement_diagnostics() -> None:
    rows = [_row(index, "SCORED") for index in range(5)] + [_row(index, "DISPUTED") for index in range(5, 10)]
    report = build_report(_scores(rows))
    markdown = render_markdown(report)
    assert "Headline status: `PROVISIONAL`" in markdown
    assert "Resolved coverage: 5/10 (0.5000)" in markdown
    assert "Adjudicated: 0" in markdown
    assert "Rejudge required: 0" in markdown
    assert "## Agreement" in markdown
    assert "Material disagreements" in markdown
    assert report["agreement_by_category"]["structural"]["material_disagreement_count"] == 1
    assert "| structural | 1 | 1 | 1 |" in markdown
    assert "| facts | 1 |" in markdown
    assert "Evaluation version: `1.1.0`" in markdown
    assert "Agreement diagnostics: reported" in markdown
    assert "Run timestamps: 2026-08-05T20:00:00Z" in markdown
    assert "| Category | Resolved | Scored | Adjudicated | Stale | Blocked | Disputed | Rejudge | Critical errors | Retrieval | Answer | Combined | Exact values | Set completeness | Set precision | Citations | Branch | Median ms | P95 ms |" in markdown


def test_v1_report_labels_missing_agreement_diagnostics_unavailable() -> None:
    scores = _scores([_row(0, "SCORED")])
    scores.pop("evaluation_version")
    scores.pop("agreement_by_category")
    for key in (
        "judgment_overlap_count",
        "raw_disagreement_count",
        "material_disagreement_count",
        "disagreement_dimensions",
    ):
        scores["summary"].pop(key)
    report = build_report(scores)
    markdown = render_markdown(report)
    assert report["evaluation_version"] == "1.0.0"
    assert report["summary"]["agreement_diagnostics_status"] == "unavailable"
    assert "Agreement diagnostics: unavailable" in markdown
    assert "Raw disagreements: N/A" in markdown


def test_report_rejects_non_mapping_rows() -> None:
    scores = _scores([_row(0, "SCORED")])
    scores["questions"].append("invalid")
    with pytest.raises(ValueError, match=r"questions\[1\]"):
        build_report(scores)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("question_id", None),
        ("category", []),
        ("status", "BOGUS"),
        ("duration_ms", True),
    ],
)
def test_report_rejects_malformed_required_row_fields(field: str, value: object) -> None:
    scores = _scores([_row(0, "SCORED")])
    if value is None:
        scores["questions"][0].pop(field)
    else:
        scores["questions"][0][field] = value
    with pytest.raises(ValueError, match=field):
        build_report(scores)


def test_markdown_renders_adjudication_provenance() -> None:
    row = _row(0, "ADJUDICATED")
    row.update({
        "original_status": "DISPUTED",
        "adjudicator": "reviewer@example.com",
        "adjudicated_at": "2026-08-05T20:00:00Z",
        "adjudication_rationale": "Resolved against pinned source.",
    })
    markdown = render_markdown(build_report(_scores([row])))
    assert "| q-0 | ADJUDICATED | DISPUTED | reviewer@example.com | 2026-08-05T20:00:00Z | Resolved against pinned source. |" in markdown


def test_write_report_validates_before_replacing_outputs(tmp_path: Path) -> None:
    scores = _scores([_row(0, "SCORED")])
    scores["questions"][0]["failed_fact_ids"] = None
    scores_path = tmp_path / "scores.json"
    scores_path.write_text(json.dumps(scores), encoding="utf-8")
    json_path = tmp_path / "report.json"
    markdown_path = tmp_path / "report.md"
    json_path.write_text("original json", encoding="utf-8")
    markdown_path.write_text("original markdown", encoding="utf-8")
    with pytest.raises(ValueError, match="failed_fact_ids"):
        write_report(scores_path, tmp_path)
    assert json_path.read_text(encoding="utf-8") == "original json"
    assert markdown_path.read_text(encoding="utf-8") == "original markdown"