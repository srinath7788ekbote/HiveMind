"""End-to-end tests for the strict benchmark command-line workflow."""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from benchmarks.strict.report import build_report


PROJECT_ROOT = Path(__file__).resolve().parents[1]
CLI = PROJECT_ROOT / "benchmarks" / "run_strict_benchmark.py"


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=Test", "-c", "user.email=test@example.com", *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()


def _fixture(tmp_path: Path, *, answer: str = "authoritative value") -> dict[str, Path | str]:
    repo = tmp_path / "repo-a"
    repo.mkdir(parents=True)
    _git(repo, "init", "--initial-branch", "main")
    source = "authoritative value\n"
    (repo / "answer.txt").write_text(source, encoding="utf-8")
    _git(repo, "add", "answer.txt")
    _git(repo, "commit", "-m", "gold")
    tip = _git(repo, "rev-parse", "HEAD")

    project_root = tmp_path / "project"
    config_dir = project_root / "clients" / "fixture"
    config_dir.mkdir(parents=True)
    (config_dir / "repos.yaml").write_text(
        yaml.safe_dump({
            "client_name": "fixture",
            "repos": [{"name": "repo-a", "path": str(repo), "branches": ["main"]}],
        }),
        encoding="utf-8",
    )
    dataset = tmp_path / "fixture.yaml"
    dataset.write_text(
        yaml.safe_dump({
            "suite_version": "1.0.0",
            "gold_revision": "fixture-rev",
            "client": "fixture",
            "questions": [{
                "id": "FIX-001",
                "client": "fixture",
                "category": "structural",
                "question": "What is the authoritative value?",
                "scope": {"repos": ["repo-a"], "branches": ["main"]},
                "source_snapshot": {"repo-a": {"main": tip}},
                "canonical_answer": "authoritative value",
                "required_facts": [{
                    "id": "fact-1",
                    "description": "Names the authoritative value",
                    "accepted_values": ["authoritative value"],
                    "match": "exact",
                    "critical": True,
                }],
                "required_sets": [],
                "forbidden_claims": [],
                "required_evidence": [{
                    "repo": "repo-a",
                    "branch": "main",
                    "file_path": "answer.txt",
                    "fingerprint": hashlib.sha256(source.encode()).hexdigest(),
                }],
                "expected_routing": {"required_tools": ["hivemind_read_file"], "forbidden_shortcuts": []},
                "status": "ACTIVE",
                "active": True,
            }],
        }, sort_keys=False),
        encoding="utf-8",
    )
    candidate = tmp_path / "candidates.json"
    candidate.write_text(json.dumps([{
        "question_id": "FIX-001",
        "answer": answer,
        "client": "fixture",
        "repositories": ["repo-a"],
        "branches": ["main"],
        "model": "GitHub Copilot",
        "session_id": "answer-session",
        "timestamp": "2026-07-15T00:00:00Z",
        "tool_trace": [{
            "tool": "hivemind_read_file",
            "args": {},
            "result_metadata": {},
            "duration_ms": 10,
            "error": None,
        }],
        "evidence": [{
            "repo": "repo-a",
            "branch": "main",
            "file_path": "answer.txt",
            "fingerprint": hashlib.sha256(source.encode()).hexdigest(),
        }],
        "duration_ms": 10,
        "retrieval_errors": [],
        "unavailable_tools": [],
    }]), encoding="utf-8")
    judgment = tmp_path / "judgments.json"
    judgment.write_text(json.dumps([{
        "question_id": "FIX-001",
        "facts": [{"id": "fact-1", "status": "pass", "evidence": ["repo-a/answer.txt"], "reason": "verified"}],
        "sets": [],
        "citations": {"correct": 1, "required": 1, "wrong_branch": False},
        "contradictions": [],
        "unsupported_claims": [],
        "routing": {"required_tools_used": True, "notes": "verified"},
        "confidence": "HIGH",
    }]), encoding="utf-8")
    return {
        "repo": repo,
        "project_root": project_root,
        "dataset": dataset,
        "candidate": candidate,
        "judgment": judgment,
    }


def _fixture_three_facts(tmp_path: Path) -> dict[str, Path | str]:
    """A fixture with three required facts whose pass/fail mix averages to a
    repeating decimal (1/3), to exercise scoring's 50-digit localcontext math."""
    repo = tmp_path / "repo-a"
    repo.mkdir(parents=True)
    _git(repo, "init", "--initial-branch", "main")
    source = "authoritative value\n"
    (repo / "answer.txt").write_text(source, encoding="utf-8")
    _git(repo, "add", "answer.txt")
    _git(repo, "commit", "-m", "gold")
    tip = _git(repo, "rev-parse", "HEAD")

    project_root = tmp_path / "project"
    config_dir = project_root / "clients" / "fixture"
    config_dir.mkdir(parents=True)
    (config_dir / "repos.yaml").write_text(
        yaml.safe_dump({
            "client_name": "fixture",
            "repos": [{"name": "repo-a", "path": str(repo), "branches": ["main"]}],
        }),
        encoding="utf-8",
    )
    fingerprint = hashlib.sha256(source.encode()).hexdigest()
    facts = [
        {
            "id": f"fact-{n}",
            "description": f"Fact {n}",
            "accepted_values": ["authoritative value"],
            "match": "semantic",
            "critical": False,
        }
        for n in range(1, 4)
    ]
    dataset = tmp_path / "fixture.yaml"
    dataset.write_text(
        yaml.safe_dump({
            "suite_version": "1.0.0",
            "gold_revision": "fixture-rev",
            "client": "fixture",
            "questions": [{
                "id": "FIX-001",
                "client": "fixture",
                "category": "structural",
                "question": "What is the authoritative value?",
                "scope": {"repos": ["repo-a"], "branches": ["main"]},
                "source_snapshot": {"repo-a": {"main": tip}},
                "canonical_answer": "authoritative value",
                "required_facts": facts,
                "required_sets": [],
                "forbidden_claims": [],
                "required_evidence": [{
                    "repo": "repo-a",
                    "branch": "main",
                    "file_path": "answer.txt",
                    "fingerprint": fingerprint,
                }],
                "expected_routing": {"required_tools": ["hivemind_read_file"], "forbidden_shortcuts": []},
                "status": "ACTIVE",
                "active": True,
            }],
        }, sort_keys=False),
        encoding="utf-8",
    )
    candidate = tmp_path / "candidates.json"
    candidate.write_text(json.dumps([{
        "question_id": "FIX-001",
        "answer": "authoritative value",
        "client": "fixture",
        "repositories": ["repo-a"],
        "branches": ["main"],
        "model": "GitHub Copilot",
        "session_id": "answer-session",
        "timestamp": "2026-07-15T00:00:00Z",
        "tool_trace": [{
            "tool": "hivemind_read_file",
            "args": {},
            "result_metadata": {},
            "duration_ms": 10,
            "error": None,
        }],
        "evidence": [{
            "repo": "repo-a",
            "branch": "main",
            "file_path": "answer.txt",
            "fingerprint": fingerprint,
        }],
        "duration_ms": 10,
        "retrieval_errors": [],
        "unavailable_tools": [],
    }]), encoding="utf-8")
    judgment = tmp_path / "judgments.json"
    judgment.write_text(json.dumps([{
        "question_id": "FIX-001",
        "facts": [
            {"id": "fact-1", "status": "pass", "evidence": ["repo-a/answer.txt"], "reason": "verified"},
            {"id": "fact-2", "status": "fail", "evidence": [], "reason": "not stated"},
            {"id": "fact-3", "status": "fail", "evidence": [], "reason": "not stated"},
        ],
        "sets": [],
        "citations": {"correct": 1, "required": 1, "wrong_branch": False},
        "contradictions": [],
        "unsupported_claims": [],
        "routing": {"required_tools_used": True, "notes": "verified"},
        "confidence": "HIGH",
    }]), encoding="utf-8")
    return {
        "repo": repo,
        "project_root": project_root,
        "dataset": dataset,
        "candidate": candidate,
        "judgment": judgment,
    }


def _run(*args: object) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(CLI), *map(str, args)],
        cwd=PROJECT_ROOT,
        capture_output=True,
        text=True,
    )


def _common(fixture: dict[str, Path | str]) -> tuple[object, ...]:
    return (
        "--client", "fixture",
        "--dataset", fixture["dataset"],
        "--project-root", fixture["project_root"],
        "--expected-count", "1",
        "--no-category-check",
    )


def _write_second_judgment(fixture: dict[str, Path | str], path: Path) -> Path:
    judgments = json.loads(Path(fixture["judgment"]).read_text(encoding="utf-8"))
    judgments[0]["facts"][0]["status"] = "fail"
    judgments[0]["facts"][0]["reason"] = "independent disagreement"
    path.write_text(json.dumps(judgments), encoding="utf-8")
    return path


def _write_adjudication(
    fixture: dict[str, Path | str],
    path: Path,
    *,
    question_id: str = "FIX-001",
    fact_status: str = "pass",
) -> Path:
    judgment = json.loads(Path(fixture["judgment"]).read_text(encoding="utf-8"))[0]
    judgment["question_id"] = question_id
    judgment["facts"][0]["status"] = fact_status
    path.write_text(json.dumps([{
        "question_id": question_id,
        "judgment": judgment,
        "adjudicator": "reviewer@example.com",
        "timestamp": "2026-08-05T20:00:00Z",
        "rationale": "Resolved against the pinned source.",
    }]), encoding="utf-8")
    return path


def test_verify_and_prompt_exports(tmp_path: Path) -> None:
    fixture = _fixture(tmp_path)
    run_dir = tmp_path / "run"

    verified = _run("verify-gold", *_common(fixture))
    assert verified.returncode == 0, verified.stderr
    assert '"valid_count": 1' in verified.stdout

    blind = _run("export-blind", *_common(fixture), "--run-dir", run_dir)
    assert blind.returncode == 0, blind.stderr
    assert (run_dir / "blind-batch-01.md").is_file()
    assert (run_dir / "candidate-template-batch-01.json").is_file()

    judge = _run(
        "export-judge", *_common(fixture), "--run-dir", run_dir,
        "--candidates", fixture["candidate"],
    )
    assert judge.returncode == 0, judge.stderr
    assert (run_dir / "judge-batch-01.md").is_file()
    assert (run_dir / "judgment-template-batch-01.json").is_file()


def test_validate_and_report_write_exact_scores(tmp_path: Path) -> None:
    fixture = _fixture(tmp_path)
    run_dir = tmp_path / "run"
    validated = _run(
        "validate-judgments", *_common(fixture), "--run-dir", run_dir,
        "--candidates", fixture["candidate"], "--judgments", fixture["judgment"],
    )
    assert validated.returncode == 0, validated.stderr
    scores = json.loads((run_dir / "scores.json").read_text(encoding="utf-8"))
    assert scores["summary"]["scored_count"] == 1
    assert scores["questions"][0]["combined"] == "1.0000"

    reported = _run("report", "--scores", run_dir / "scores.json", "--run-dir", run_dir)
    assert reported.returncode == 0, reported.stderr
    report = json.loads((run_dir / "report.json").read_text(encoding="utf-8"))
    assert report["summary"]["combined"] == "1.0000"
    assert report["summary"]["median_retrieval_ms"] == "10"
    assert report["categories"]["structural"]["citation_score"] == "1.0000"
    assert report["categories"]["structural"]["exact_value_accuracy"] == "1.0000"
    assert report["candidate_models"] == ["GitHub Copilot"]
    assert report["judge_models"] == ["GitHub Copilot"]
    assert report["source_commits"]["repo-a"]["main"]
    markdown = (run_dir / "report.md").read_text(encoding="utf-8")
    assert "## Source Commits" in markdown
    assert "## Coverage" in markdown
    assert (run_dir / "report.md").is_file()


def test_score_fields_never_leak_localcontext_precision(tmp_path: Path) -> None:
    """Regression for the frozen v1.0 reference report showing scores like
    0.67500000000000000000000000000000000000000000000001: scoring computes
    inside a 50-digit Decimal localcontext, and non-terminating fractions
    (here 1 pass + 2 fail across 3 required facts = 1/3) must be rounded to
    4 places before they reach scores.json or any report table."""
    fixture = _fixture_three_facts(tmp_path)
    run_dir = tmp_path / "run"
    validated = _run(
        "validate-judgments", *_common(fixture), "--run-dir", run_dir,
        "--candidates", fixture["candidate"], "--judgments", fixture["judgment"],
    )
    assert validated.returncode == 0, validated.stderr
    scores = json.loads((run_dir / "scores.json").read_text(encoding="utf-8"))
    row = scores["questions"][0]
    assert row["fact_score"] == "0.3333"
    decimal_fields = (
        "retrieval", "answer", "combined", "evidence_score", "repository_file_score",
        "branch_score", "routing_score", "fact_score", "set_score", "set_completeness",
        "set_precision", "citation_score", "integrity_score", "exact_value_accuracy",
    )
    for field in decimal_fields:
        value = row[field]
        assert value is None or re.fullmatch(r"-?\d+\.\d{4}", value), f"{field}={value!r}"

    reported = _run("report", "--scores", run_dir / "scores.json", "--run-dir", run_dir)
    assert reported.returncode == 0, reported.stderr
    markdown = (run_dir / "report.md").read_text(encoding="utf-8")
    assert "0.3333" in markdown
    for line in markdown.splitlines():
        for token in re.findall(r"-?\d+\.\d{5,}", line):
            pytest.fail(f"report.md leaked unrounded precision: {token!r} in line {line!r}")


def test_invalid_json_exits_nonzero_without_scores(tmp_path: Path) -> None:
    fixture = _fixture(tmp_path)
    run_dir = tmp_path / "run"
    invalid = tmp_path / "invalid.json"
    invalid.write_text("{not-json", encoding="utf-8")

    result = _run(
        "validate-judgments", *_common(fixture), "--run-dir", run_dir,
        "--candidates", fixture["candidate"], "--judgments", invalid,
    )
    assert result.returncode != 0
    assert not (run_dir / "scores.json").exists()


def test_validation_rejects_invalid_coverage_and_extra_artifact_ids(tmp_path: Path) -> None:
    fixture = _fixture(tmp_path)
    config_path = Path(fixture["project_root"]) / "clients" / "fixture" / "repos.yaml"
    config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    config["repos"].append({"name": "uncovered", "path": str(fixture["repo"]), "branches": ["main"]})
    config_path.write_text(yaml.safe_dump(config), encoding="utf-8")
    run_dir = tmp_path / "coverage-run"
    invalid_coverage = _run(
        "validate-judgments", *_common(fixture), "--run-dir", run_dir,
        "--candidates", fixture["candidate"], "--judgments", fixture["judgment"],
    )
    assert invalid_coverage.returncode != 0
    assert not (run_dir / "scores.json").exists()

    fresh = _fixture(tmp_path / "fresh")
    candidates = json.loads(Path(fresh["candidate"]).read_text(encoding="utf-8"))
    candidates.append({**candidates[0], "question_id": "EXTRA-001"})
    extra_candidates = tmp_path / "extra-candidates.json"
    extra_candidates.write_text(json.dumps(candidates), encoding="utf-8")
    extra_dir = tmp_path / "extra-run"
    invalid_ids = _run(
        "validate-judgments", *_common(fresh), "--run-dir", extra_dir,
        "--candidates", extra_candidates, "--judgments", fresh["judgment"],
    )
    assert invalid_ids.returncode != 0
    assert not (extra_dir / "scores.json").exists()


def test_report_averages_exact_values_before_rounding() -> None:
    report = build_report({
        "questions": [
            {"question_id": "q-1", "status": "SCORED", "category": "structural", "combined": "0.12344"},
            {"question_id": "q-2", "status": "SCORED", "category": "structural", "combined": "0.12346"},
        ],
        "summary": {},
    })
    assert report["summary"]["combined"] == "0.1235"


def test_stale_and_disputed_questions_are_unscored(tmp_path: Path) -> None:
    fixture = _fixture(tmp_path)
    stale_dir = tmp_path / "stale-run"
    repo = fixture["repo"]
    assert isinstance(repo, Path)
    (repo / "answer.txt").write_text("changed\n", encoding="utf-8")
    _git(repo, "add", "answer.txt")
    _git(repo, "commit", "-m", "drift")

    stale = _run(
        "validate-judgments", *_common(fixture), "--run-dir", stale_dir,
        "--candidates", fixture["candidate"], "--judgments", fixture["judgment"],
    )
    assert stale.returncode == 0, stale.stderr
    stale_scores = json.loads((stale_dir / "scores.json").read_text(encoding="utf-8"))
    assert stale_scores["summary"]["stale_count"] == 1
    assert stale_scores["summary"]["scored_count"] == 0
    assert stale_scores["questions"][0]["combined"] is None

    fresh = _fixture(tmp_path / "second", answer="a different reading entirely")
    second = tmp_path / "second-judgments.json"
    second_data = json.loads(Path(fresh["judgment"]).read_text(encoding="utf-8"))
    second_data[0]["facts"][0]["status"] = "fail"
    second.write_text(json.dumps(second_data), encoding="utf-8")
    disputed_dir = tmp_path / "disputed-run"
    disputed = _run(
        "validate-judgments", *_common(fresh), "--run-dir", disputed_dir,
        "--candidates", fresh["candidate"], "--judgments", fresh["judgment"],
        "--second-judgments", second,
    )
    assert disputed.returncode == 0, disputed.stderr
    disputed_scores = json.loads((disputed_dir / "scores.json").read_text(encoding="utf-8"))
    assert disputed_scores["summary"]["disputed_count"] == 1
    assert disputed_scores["summary"]["scored_count"] == 0
    assert disputed_scores["questions"][0]["combined"] is None


def test_export_adjudication_and_validate_authoritative_resolution(tmp_path: Path) -> None:
    fixture = _fixture(tmp_path, answer="a different reading entirely")
    run_dir = tmp_path / "run"
    second = _write_second_judgment(fixture, tmp_path / "second.json")
    exported = _run(
        "export-adjudication", *_common(fixture), "--run-dir", run_dir,
        "--candidates", fixture["candidate"], "--judgments", fixture["judgment"],
        "--second-judgments", second,
    )
    assert exported.returncode == 0, exported.stderr
    assert (run_dir / "adjudication-prompt.md").is_file()
    template = json.loads((run_dir / "adjudication-template.json").read_text(encoding="utf-8"))
    assert [item["question_id"] for item in template] == ["FIX-001"]

    adjudications = _write_adjudication(fixture, tmp_path / "adjudications.json", fact_status="fail")
    validated = _run(
        "validate-judgments", *_common(fixture), "--run-dir", run_dir,
        "--candidates", fixture["candidate"], "--judgments", fixture["judgment"],
        "--second-judgments", second, "--adjudications", adjudications,
    )
    assert validated.returncode == 0, validated.stderr
    scores = json.loads((run_dir / "scores.json").read_text(encoding="utf-8"))
    assert scores["evaluation_version"] == "1.2.0"
    assert scores["summary"]["adjudicated_count"] == 1
    assert scores["summary"]["material_disagreement_count"] == 1
    assert scores["agreement_by_category"]["structural"] == {
        "overlap_count": 1,
        "raw_disagreement_count": 1,
        "material_disagreement_count": 1,
    }
    assert scores["questions"][0]["status"] == "ADJUDICATED"
    assert scores["questions"][0]["original_status"] == "DISPUTED"
    assert scores["questions"][0]["fact_score"] == "0.0000"
    assert scores["questions"][0]["failed_fact_ids"] == ["fact-1"]
    assert scores["questions"][0]["exact_value_accuracy"] == "0.0000"


def test_adjudication_export_rejects_resolved_run_and_preserves_outputs(tmp_path: Path) -> None:
    fixture = _fixture(tmp_path)
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    prompt = run_dir / "adjudication-prompt.md"
    template = run_dir / "adjudication-template.json"
    prompt.write_text("existing prompt", encoding="utf-8")
    template.write_text("existing template", encoding="utf-8")
    result = _run(
        "export-adjudication", *_common(fixture), "--run-dir", run_dir,
        "--candidates", fixture["candidate"], "--judgments", fixture["judgment"],
    )
    assert result.returncode != 0
    assert prompt.read_text(encoding="utf-8") == "existing prompt"
    assert template.read_text(encoding="utf-8") == "existing template"


def test_validation_rejects_unknown_and_unnecessary_adjudications(tmp_path: Path) -> None:
    fixture = _fixture(tmp_path)
    unnecessary = _write_adjudication(fixture, tmp_path / "unnecessary.json")
    run_dir = tmp_path / "unnecessary-run"
    result = _run(
        "validate-judgments", *_common(fixture), "--run-dir", run_dir,
        "--candidates", fixture["candidate"], "--judgments", fixture["judgment"],
        "--adjudications", unnecessary,
    )
    assert result.returncode != 0
    assert "already resolves to SCORED" in result.stderr
    assert not (run_dir / "scores.json").exists()

    unknown = _write_adjudication(fixture, tmp_path / "unknown.json", question_id="UNKNOWN")
    unknown_dir = tmp_path / "unknown-run"
    invalid = _run(
        "validate-judgments", *_common(fixture), "--run-dir", unknown_dir,
        "--candidates", fixture["candidate"], "--judgments", fixture["judgment"],
        "--adjudications", unknown,
    )
    assert invalid.returncode != 0
    assert "active gold questions" in invalid.stderr
    assert not (unknown_dir / "scores.json").exists()


def test_validation_rejects_adjudication_for_stale_question(tmp_path: Path) -> None:
    fixture = _fixture(tmp_path)
    repo = fixture["repo"]
    assert isinstance(repo, Path)
    (repo / "answer.txt").write_text("changed\n", encoding="utf-8")
    _git(repo, "add", "answer.txt")
    _git(repo, "commit", "-m", "drift")
    adjudications = _write_adjudication(fixture, tmp_path / "adjudications.json")
    run_dir = tmp_path / "run"
    result = _run(
        "validate-judgments", *_common(fixture), "--run-dir", run_dir,
        "--candidates", fixture["candidate"], "--judgments", fixture["judgment"],
        "--adjudications", adjudications,
    )
    assert result.returncode != 0
    assert "source-valid" in result.stderr
    assert not (run_dir / "scores.json").exists()


@pytest.mark.parametrize("option", ["--second-judgments", "--adjudications"])
def test_validation_rejects_explicit_empty_optional_artifacts(tmp_path: Path, option: str) -> None:
    fixture = _fixture(tmp_path)
    empty = tmp_path / "empty.json"
    empty.write_text("[]", encoding="utf-8")
    run_dir = tmp_path / option.removeprefix("--")
    result = _run(
        "validate-judgments", *_common(fixture), "--run-dir", run_dir,
        "--candidates", fixture["candidate"], "--judgments", fixture["judgment"],
        option, empty,
    )
    assert result.returncode != 0
    assert "must not be empty" in result.stderr
    assert not (run_dir / "scores.json").exists()


def test_export_judge_rejects_candidate_evidence_outside_declared_metadata(tmp_path: Path) -> None:
    fixture = _fixture(tmp_path)
    candidates = json.loads(Path(fixture["candidate"]).read_text(encoding="utf-8"))
    candidates[0]["evidence"][0]["branch"] = "release"
    invalid = tmp_path / "invalid-candidates.json"
    invalid.write_text(json.dumps(candidates), encoding="utf-8")
    run_dir = tmp_path / "run"
    result = _run(
        "export-judge", *_common(fixture), "--run-dir", run_dir,
        "--candidates", invalid,
    )
    assert result.returncode != 0
    assert "FIX-001" in result.stderr
    assert "evidence branches" in result.stderr
    assert not (run_dir / "judge-batch-01.md").exists()
