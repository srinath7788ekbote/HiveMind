"""Tests for benchmarks.strict.loader and benchmarks.strict.coverage."""

from __future__ import annotations

from pathlib import Path
from types import MappingProxyType

import pytest
import yaml

from benchmarks.strict.loader import StrictDataset, load_dataset
from benchmarks.strict.coverage import (
    CoverageResult,
    DEFAULT_CATEGORY_COUNTS,
    check_coverage,
)
from benchmarks.strict.models import ValidationError

SHA40 = "a" * 40


def _make_question(
    qid: str = "q-001",
    client: str = "testclient",
    category: str = "structural",
    status: str = "ACTIVE",
    scope_repos: list[str] | None = None,
    scope_branches: list[str] | None = None,
    evidence_entries: list[dict] | None = None,
    blocked_reason: str | None = None,
) -> dict:
    """Build a minimal valid gold question dict."""
    repos = scope_repos if scope_repos is not None else ["repo-a"]
    branches = scope_branches if scope_branches is not None else ["main"]
    evidence = evidence_entries if evidence_entries is not None else [
        {"repo": repos[0], "branch": branches[0], "file_path": "f.yaml"}
    ]
    active = status == "ACTIVE"
    q: dict = {
        "id": qid,
        "client": client,
        "category": category,
        "question": f"Question {qid}",
        "scope": {"repos": repos, "branches": branches},
        "source_snapshot": {r: {b: SHA40 for b in branches} for r in repos},
        "canonical_answer": "Answer",
        "required_facts": [
            {"id": "f1", "description": "d", "accepted_values": ["v"], "match": "exact", "critical": True}
        ],
        "required_sets": [],
        "forbidden_claims": [],
        "required_evidence": evidence,
        "expected_routing": {"required_tools": [], "forbidden_shortcuts": []},
        "status": status,
        "active": active,
    }
    if status == "BLOCKED":
        q["blocked_reason"] = blocked_reason or "not ready"
    return q


def _write_dataset(tmp_path: Path, questions: list[dict], client: str = "testclient") -> Path:
    """Write a benchmark YAML dataset file and return its path."""
    dataset = {
        "suite_version": "1.0.0",
        "gold_revision": SHA40,
        "client": client,
        "questions": questions,
    }
    p = tmp_path / "dataset.yaml"
    p.write_text(yaml.dump(dataset, default_flow_style=False), encoding="utf-8")
    return p


def _write_repos_yaml(tmp_path: Path, repos: list[dict], client: str = "testclient") -> Path:
    """Write a repos.yaml for a tmp client and return project root."""
    project_root = tmp_path / "project"
    client_dir = project_root / "clients" / client
    client_dir.mkdir(parents=True, exist_ok=True)
    config = {"client_name": client, "repos": repos}
    (client_dir / "repos.yaml").write_text(yaml.dump(config, default_flow_style=False), encoding="utf-8")
    return project_root


# ===========================================================================
# LOADER TESTS
# ===========================================================================


class TestLoader:
    """Tests for load_dataset / StrictDataset."""

    def test_load_valid_dataset(self, tmp_path: Path) -> None:
        questions = [_make_question(f"q-{i:03d}") for i in range(3)]
        path = _write_dataset(tmp_path, questions)
        ds = load_dataset(path)
        assert isinstance(ds, StrictDataset)
        assert ds.suite_version == "1.0.0"
        assert ds.gold_revision == SHA40
        assert ds.client == "testclient"
        assert len(ds.questions) == 3
        assert ds.questions[0].id == "q-000"

    def test_loader_path_error_missing_file(self, tmp_path: Path) -> None:
        with pytest.raises(FileNotFoundError):
            load_dataset(tmp_path / "nonexistent.yaml")

    def test_loader_invalid_yaml_root_not_mapping(self, tmp_path: Path) -> None:
        p = tmp_path / "bad.yaml"
        p.write_text("- just a list\n", encoding="utf-8")
        with pytest.raises(ValidationError, match="root"):
            load_dataset(p)

    def test_loader_missing_required_root_key(self, tmp_path: Path) -> None:
        p = tmp_path / "bad.yaml"
        p.write_text(yaml.dump({"suite_version": "1.0", "questions": []}), encoding="utf-8")
        with pytest.raises(ValidationError, match="gold_revision"):
            load_dataset(p)

    def test_loader_client_mismatch_in_question(self, tmp_path: Path) -> None:
        questions = [_make_question(client="wrong0client")]
        path = _write_dataset(tmp_path, questions, client="testclient")
        with pytest.raises(ValidationError, match="client mismatch"):
            load_dataset(path)

    def test_loader_indexed_path_errors(self, tmp_path: Path) -> None:
        """Questions with validation errors report the index in the path."""
        q = _make_question()
        q["category"] = "INVALID"
        path = _write_dataset(tmp_path, [q])
        with pytest.raises(ValidationError, match=r"questions\[0\]"):
            load_dataset(path)

    def test_dataset_is_immutable(self, tmp_path: Path) -> None:
        questions = [_make_question()]
        path = _write_dataset(tmp_path, questions)
        ds = load_dataset(path)
        with pytest.raises(AttributeError):
            ds.client = "other"  # type: ignore[misc]

    def test_loader_duplicate_question_ids(self, tmp_path: Path) -> None:
        """Duplicate question IDs within a dataset are rejected."""
        questions = [
            _make_question("q-dup"),
            _make_question("q-dup"),
        ]
        path = _write_dataset(tmp_path, questions)
        with pytest.raises(ValidationError, match="duplicate question ID"):
            load_dataset(path)

    def test_loader_empty_suite_version(self, tmp_path: Path) -> None:
        """Empty suite_version is rejected."""
        dataset = {
            "suite_version": "   ",
            "gold_revision": SHA40,
            "client": "testclient",
            "questions": [],
        }
        p = tmp_path / "empty_sv.yaml"
        p.write_text(yaml.dump(dataset), encoding="utf-8")
        with pytest.raises(ValidationError, match="suite_version.*empty"):
            load_dataset(p)

    def test_loader_empty_gold_revision(self, tmp_path: Path) -> None:
        """Empty gold_revision is rejected."""
        dataset = {
            "suite_version": "1.0.0",
            "gold_revision": "",
            "client": "testclient",
            "questions": [],
        }
        p = tmp_path / "empty_gr.yaml"
        p.write_text(yaml.dump(dataset), encoding="utf-8")
        with pytest.raises(ValidationError, match="gold_revision.*empty"):
            load_dataset(p)

    def test_loader_empty_client(self, tmp_path: Path) -> None:
        """Empty client is rejected."""
        dataset = {
            "suite_version": "1.0.0",
            "gold_revision": SHA40,
            "client": "",
            "questions": [],
        }
        p = tmp_path / "empty_cl.yaml"
        p.write_text(yaml.dump(dataset), encoding="utf-8")
        with pytest.raises(ValidationError, match="client.*empty"):
            load_dataset(p)

    def test_loader_questions_not_list(self, tmp_path: Path) -> None:
        """questions field that is not a list is rejected."""
        dataset = {
            "suite_version": "1.0.0",
            "gold_revision": SHA40,
            "client": "testclient",
            "questions": "not a list",
        }
        p = tmp_path / "bad_q.yaml"
        p.write_text(yaml.dump(dataset), encoding="utf-8")
        with pytest.raises(ValidationError, match="questions.*list"):
            load_dataset(p)

    def test_loader_traversal_client_dot(self, tmp_path: Path) -> None:
        """Client '.' is rejected (path traversal)."""
        dataset = {
            "suite_version": "1.0.0",
            "gold_revision": SHA40,
            "client": ".",
            "questions": [],
        }
        p = tmp_path / "dot.yaml"
        p.write_text(yaml.dump(dataset), encoding="utf-8")
        with pytest.raises(ValidationError, match="invalid client identifier"):
            load_dataset(p)

    def test_loader_traversal_client_dotdot(self, tmp_path: Path) -> None:
        """Client '..' is rejected (path traversal)."""
        dataset = {
            "suite_version": "1.0.0",
            "gold_revision": SHA40,
            "client": "..",
            "questions": [],
        }
        p = tmp_path / "dotdot.yaml"
        p.write_text(yaml.dump(dataset), encoding="utf-8")
        with pytest.raises(ValidationError, match="invalid client identifier"):
            load_dataset(p)

    def test_loader_invalid_client_chars(self, tmp_path: Path) -> None:
        """Client with invalid characters is rejected."""
        dataset = {
            "suite_version": "1.0.0",
            "gold_revision": SHA40,
            "client": "../evil",
            "questions": [],
        }
        p = tmp_path / "evil.yaml"
        p.write_text(yaml.dump(dataset), encoding="utf-8")
        with pytest.raises(ValidationError, match="invalid client identifier"):
            load_dataset(p)


# ===========================================================================
# COVERAGE TESTS
# ===========================================================================


class TestCoverage:
    """Tests for check_coverage."""

    _UNSET = object()

    def _setup(
        self,
        tmp_path: Path,
        repos_config: list[dict],
        questions: list[dict],
        client: str = "testclient",
        expected_count: int | None = None,
        expected_categories: dict[str, int] | None | object = _UNSET,
    ) -> CoverageResult:
        project_root = _write_repos_yaml(tmp_path, repos_config, client)
        path = _write_dataset(tmp_path, questions, client)
        ds = load_dataset(path)
        kwargs: dict = {"project_root": project_root}
        if expected_count is not None:
            kwargs["expected_count"] = expected_count
        if expected_categories is not self._UNSET:
            kwargs["expected_categories"] = expected_categories
        return check_coverage(ds, **kwargs)

    def test_full_combo_covered(self, tmp_path: Path) -> None:
        """All configured combos covered → valid."""
        repos_config = [
            {"name": "repo-a", "branches": ["main", "release_1"]},
        ]
        questions = [
            _make_question(
                f"q-{i:03d}",
                scope_repos=["repo-a"],
                scope_branches=["main", "release_1"],
                evidence_entries=[
                    {"repo": "repo-a", "branch": "main", "file_path": "f.yaml"},
                    {"repo": "repo-a", "branch": "release_1", "file_path": "f.yaml"},
                ],
            )
            for i in range(5)
        ]
        result = self._setup(tmp_path, repos_config, questions, expected_count=5, expected_categories=None)
        assert result.valid
        assert not result.missing
        assert not result.errors

    def test_missing_combo(self, tmp_path: Path) -> None:
        """A configured combo not covered by any active question → missing."""
        repos_config = [
            {"name": "repo-a", "branches": ["main", "release_1"]},
        ]
        # Only covers main, not release_1
        questions = [
            _make_question(
                f"q-{i:03d}",
                scope_repos=["repo-a"],
                scope_branches=["main"],
                evidence_entries=[
                    {"repo": "repo-a", "branch": "main", "file_path": "f.yaml"},
                ],
            )
            for i in range(5)
        ]
        result = self._setup(tmp_path, repos_config, questions, expected_count=5, expected_categories=None)
        assert not result.valid
        assert ("repo-a", "release_1") in result.missing

    def test_branch_min_two_questions(self, tmp_path: Path) -> None:
        """Every configured branch must appear in at least 2 distinct active questions."""
        repos_config = [
            {"name": "repo-a", "branches": ["main", "release_1"]},
        ]
        # release_1 appears in only 1 question
        questions = [
            _make_question(
                "q-000",
                scope_repos=["repo-a"],
                scope_branches=["main", "release_1"],
                evidence_entries=[
                    {"repo": "repo-a", "branch": "main", "file_path": "f.yaml"},
                    {"repo": "repo-a", "branch": "release_1", "file_path": "f.yaml"},
                ],
            ),
        ] + [
            _make_question(
                f"q-{i:03d}",
                scope_repos=["repo-a"],
                scope_branches=["main"],
                evidence_entries=[
                    {"repo": "repo-a", "branch": "main", "file_path": "f.yaml"},
                ],
            )
            for i in range(1, 5)
        ]
        result = self._setup(tmp_path, repos_config, questions, expected_count=5, expected_categories=None)
        assert not result.valid
        assert any("release_1" in e and "at least 2" in e for e in result.errors)

    def test_exact_40_configurable_expected_count(self, tmp_path: Path) -> None:
        """Default is 40, but configurable expected_count overrides."""
        repos_config = [{"name": "repo-a", "branches": ["main"]}]
        questions = [
            _make_question(
                f"q-{i:03d}",
                scope_repos=["repo-a"],
                scope_branches=["main"],
                evidence_entries=[{"repo": "repo-a", "branch": "main", "file_path": "f.yaml"}],
            )
            for i in range(3)
        ]
        # expected_count=3 with categories disabled → valid
        result = self._setup(tmp_path, repos_config, questions, expected_count=3, expected_categories=None)
        assert result.valid

        # Default (40) → invalid (only 3 active)
        result2 = self._setup(tmp_path, repos_config, questions, expected_categories=None)
        assert not result2.valid
        assert any("40" in e for e in result2.errors)

    def test_unknown_repo_branch_in_evidence(self, tmp_path: Path) -> None:
        """Evidence referencing repo/branch not in config → unknown → invalid."""
        repos_config = [{"name": "repo-a", "branches": ["main"]}]
        # Question has evidence on repo-b which is not in config
        questions = [
            _make_question(
                f"q-{i:03d}",
                scope_repos=["repo-a", "repo-b"],
                scope_branches=["main"],
                evidence_entries=[
                    {"repo": "repo-a", "branch": "main", "file_path": "f.yaml"},
                    {"repo": "repo-b", "branch": "main", "file_path": "g.yaml"},
                ],
            )
            for i in range(5)
        ]
        result = self._setup(tmp_path, repos_config, questions, expected_count=5, expected_categories=None)
        assert ("repo-b", "main") in result.unknown
        assert not result.valid

    def test_blocked_not_covered(self, tmp_path: Path) -> None:
        """BLOCKED questions contribute to blocked combos; blocked not counted as missing."""
        repos_config = [{"name": "repo-a", "branches": ["main", "release_1"]}]
        # Only BLOCKED question covers release_1
        questions = [
            _make_question(
                "q-000",
                status="BLOCKED",
                scope_repos=["repo-a"],
                scope_branches=["main", "release_1"],
                evidence_entries=[
                    {"repo": "repo-a", "branch": "release_1", "file_path": "f.yaml"},
                    {"repo": "repo-a", "branch": "main", "file_path": "f.yaml"},
                ],
            ),
        ] + [
            _make_question(
                f"q-{i:03d}",
                scope_repos=["repo-a"],
                scope_branches=["main"],
                evidence_entries=[
                    {"repo": "repo-a", "branch": "main", "file_path": "f.yaml"},
                ],
            )
            for i in range(1, 5)
        ]
        result = self._setup(tmp_path, repos_config, questions, expected_count=4, expected_categories=None)
        assert ("repo-a", "release_1") in result.blocked
        # Blocked does NOT count as missing (missing = configured - covered - blocked)
        assert ("repo-a", "release_1") not in result.missing
        assert ("repo-a", "release_1") not in result.covered

    def test_category_mismatch(self, tmp_path: Path) -> None:
        """Category counts mismatch raises error when expected_categories given."""
        repos_config = [{"name": "repo-a", "branches": ["main"]}]
        # 5 structural, 0 lifecycle
        questions = [
            _make_question(
                f"q-{i:03d}",
                category="structural",
                scope_repos=["repo-a"],
                scope_branches=["main"],
                evidence_entries=[{"repo": "repo-a", "branch": "main", "file_path": "f.yaml"}],
            )
            for i in range(5)
        ]
        result = check_coverage(
            load_dataset(_write_dataset(tmp_path, questions)),
            project_root=_write_repos_yaml(tmp_path, repos_config),
            expected_count=5,
            expected_categories={"structural": 3, "lifecycle": 2},
        )
        assert not result.valid
        assert any("lifecycle" in e for e in result.errors)

    def test_scope_combos_not_configured(self, tmp_path: Path) -> None:
        """Question scope references combos not in client config → unknown → invalid."""
        repos_config = [{"name": "repo-a", "branches": ["main"]}]
        # Question scope has release_1 which config doesn't have
        questions = [
            _make_question(
                f"q-{i:03d}",
                scope_repos=["repo-a"],
                scope_branches=["main", "release_1"],
                evidence_entries=[
                    {"repo": "repo-a", "branch": "main", "file_path": "f.yaml"},
                    {"repo": "repo-a", "branch": "release_1", "file_path": "f.yaml"},
                ],
            )
            for i in range(5)
        ]
        result = self._setup(tmp_path, repos_config, questions, expected_count=5, expected_categories=None)
        # Unknown from scope Cartesian product
        assert ("repo-a", "release_1") in result.unknown
        assert not result.valid

    def test_coverage_result_immutable(self, tmp_path: Path) -> None:
        """CoverageResult is a frozen dataclass."""
        repos_config = [{"name": "repo-a", "branches": ["main"]}]
        questions = [
            _make_question(
                "q-000",
                scope_repos=["repo-a"],
                scope_branches=["main"],
                evidence_entries=[{"repo": "repo-a", "branch": "main", "file_path": "f.yaml"}],
            )
        ]
        result = self._setup(tmp_path, repos_config, questions, expected_count=1, expected_categories=None)
        with pytest.raises((AttributeError, TypeError)):
            result.configured = frozenset()  # type: ignore[misc]

    # ------------------------------------------------------------------
    # NEW TESTS: Task 2 review findings
    # ------------------------------------------------------------------

    def test_branch_frequency_passes_but_combo_missing(self, tmp_path: Path) -> None:
        """Branch appears in >=2 questions but its combo is still missing → invalid."""
        repos_config = [
            {"name": "repo-a", "branches": ["main"]},
            {"name": "repo-b", "branches": ["main"]},
        ]
        # Both questions reference main in repo-a only; repo-b/main is never evidenced.
        questions = [
            _make_question(
                f"q-{i:03d}",
                scope_repos=["repo-a"],
                scope_branches=["main"],
                evidence_entries=[
                    {"repo": "repo-a", "branch": "main", "file_path": "f.yaml"},
                ],
            )
            for i in range(5)
        ]
        result = self._setup(tmp_path, repos_config, questions, expected_count=5, expected_categories=None)
        # Branch 'main' frequency is fine (>=2) but combo (repo-b, main) is missing
        assert result.branch_question_counts.get("main", 0) >= 2
        assert ("repo-b", "main") in result.missing
        assert not result.valid

    def test_unknown_scope_only_no_evidence(self, tmp_path: Path) -> None:
        """Scope references unconfigured combo even without evidence for it → unknown."""
        repos_config = [{"name": "repo-a", "branches": ["main"]}]
        # Scope says repo-b/develop but evidence only references configured combo
        questions = [
            _make_question(
                f"q-{i:03d}",
                scope_repos=["repo-a", "repo-b"],
                scope_branches=["main", "develop"],
                evidence_entries=[
                    {"repo": "repo-a", "branch": "main", "file_path": "f.yaml"},
                    {"repo": "repo-b", "branch": "main", "file_path": "f.yaml"},
                    {"repo": "repo-a", "branch": "develop", "file_path": "f.yaml"},
                    {"repo": "repo-b", "branch": "develop", "file_path": "f.yaml"},
                ],
            )
            for i in range(5)
        ]
        result = self._setup(tmp_path, repos_config, questions, expected_count=5, expected_categories=None)
        # Scope Cartesian: (repo-b, main), (repo-b, develop), (repo-a, develop) not configured
        assert ("repo-b", "main") in result.unknown
        assert ("repo-b", "develop") in result.unknown
        assert ("repo-a", "develop") in result.unknown
        assert not result.valid

    def test_unknown_blocked_evidence(self, tmp_path: Path) -> None:
        """Blocked evidence referencing unconfigured combo → unknown."""
        repos_config = [{"name": "repo-a", "branches": ["main"]}]
        questions = [
            _make_question(
                "q-000",
                status="BLOCKED",
                scope_repos=["repo-a"],
                scope_branches=["main"],
                evidence_entries=[
                    {"repo": "repo-a", "branch": "main", "file_path": "f.yaml"},
                ],
            ),
            _make_question(
                "q-001",
                status="BLOCKED",
                scope_repos=["repo-z"],
                scope_branches=["main"],
                evidence_entries=[
                    {"repo": "repo-z", "branch": "main", "file_path": "f.yaml"},
                ],
            ),
        ] + [
            _make_question(
                f"q-{i:03d}",
                scope_repos=["repo-a"],
                scope_branches=["main"],
                evidence_entries=[
                    {"repo": "repo-a", "branch": "main", "file_path": "f.yaml"},
                ],
            )
            for i in range(2, 7)
        ]
        result = self._setup(tmp_path, repos_config, questions, expected_count=5, expected_categories=None)
        # repo-z/main is not configured → shows up in unknown
        assert ("repo-z", "main") in result.unknown

    def test_overlap_blocked_and_covered(self, tmp_path: Path) -> None:
        """A combo that is both blocked AND covered produces errors and invalid."""
        repos_config = [{"name": "repo-a", "branches": ["main", "release_1"]}]
        questions = [
            # BLOCKED question with evidence on release_1
            _make_question(
                "q-000",
                status="BLOCKED",
                scope_repos=["repo-a"],
                scope_branches=["main", "release_1"],
                evidence_entries=[
                    {"repo": "repo-a", "branch": "release_1", "file_path": "f.yaml"},
                    {"repo": "repo-a", "branch": "main", "file_path": "f.yaml"},
                ],
            ),
        ] + [
            # ACTIVE questions covering BOTH main AND release_1
            _make_question(
                f"q-{i:03d}",
                scope_repos=["repo-a"],
                scope_branches=["main", "release_1"],
                evidence_entries=[
                    {"repo": "repo-a", "branch": "main", "file_path": "f.yaml"},
                    {"repo": "repo-a", "branch": "release_1", "file_path": "f.yaml"},
                ],
            )
            for i in range(1, 6)
        ]
        result = self._setup(tmp_path, repos_config, questions, expected_count=5, expected_categories=None)
        # release_1 is in both blocked and covered
        assert ("repo-a", "release_1") in result.blocked
        assert ("repo-a", "release_1") in result.covered
        assert not result.valid
        assert any("both blocked and covered" in e for e in result.errors)

    def test_nested_immutability(self, tmp_path: Path) -> None:
        """branch_question_counts, category_counts, matrix rows are deeply immutable."""
        repos_config = [{"name": "repo-a", "branches": ["main"]}]
        questions = [
            _make_question(
                f"q-{i:03d}",
                scope_repos=["repo-a"],
                scope_branches=["main"],
                evidence_entries=[{"repo": "repo-a", "branch": "main", "file_path": "f.yaml"}],
            )
            for i in range(3)
        ]
        result = self._setup(tmp_path, repos_config, questions, expected_count=3, expected_categories=None)

        # branch_question_counts is a MappingProxyType
        assert isinstance(result.branch_question_counts, MappingProxyType)
        with pytest.raises(TypeError):
            result.branch_question_counts["main"] = 999  # type: ignore[index]

        # category_counts is a MappingProxyType
        assert isinstance(result.category_counts, MappingProxyType)
        with pytest.raises(TypeError):
            result.category_counts["structural"] = 999  # type: ignore[index]

        # matrix rows are MappingProxyType
        assert len(result.matrix) > 0
        row = result.matrix[0]
        assert isinstance(row, MappingProxyType)
        with pytest.raises(TypeError):
            row["repo"] = "hacked"  # type: ignore[index]

        # matrix itself is a tuple
        assert isinstance(result.matrix, tuple)

    def test_traversal_client_coverage(self, tmp_path: Path) -> None:
        """Coverage rejects traversal-style client identifiers."""
        repos_config = [{"name": "repo-a", "branches": ["main"]}]
        # We need to construct a StrictDataset directly with a bad client
        # but the loader would also reject it. So test coverage independently.
        from benchmarks.strict.coverage import _validate_client_id

        with pytest.raises(ValidationError):
            _validate_client_id("..", "test")
        with pytest.raises(ValidationError):
            _validate_client_id(".", "test")
        with pytest.raises(ValidationError):
            _validate_client_id("../evil", "test")
        with pytest.raises(ValidationError):
            _validate_client_id("", "test")

    def test_valid_false_when_missing_nonempty(self, tmp_path: Path) -> None:
        """valid property is False when missing is nonempty (even no errors)."""
        repos_config = [
            {"name": "repo-a", "branches": ["main", "dev"]},
        ]
        # Cover only main; dev is missing
        questions = [
            _make_question(
                f"q-{i:03d}",
                scope_repos=["repo-a"],
                scope_branches=["main"],
                evidence_entries=[
                    {"repo": "repo-a", "branch": "main", "file_path": "f.yaml"},
                ],
            )
            for i in range(5)
        ]
        result = self._setup(tmp_path, repos_config, questions, expected_count=5, expected_categories=None)
        assert result.missing  # dev is missing
        assert not result.valid

    def test_valid_false_when_unknown_nonempty(self, tmp_path: Path) -> None:
        """valid property is False when unknown is nonempty."""
        repos_config = [{"name": "repo-a", "branches": ["main"]}]
        questions = [
            _make_question(
                f"q-{i:03d}",
                scope_repos=["repo-a", "repo-unknown"],
                scope_branches=["main"],
                evidence_entries=[
                    {"repo": "repo-a", "branch": "main", "file_path": "f.yaml"},
                    {"repo": "repo-unknown", "branch": "main", "file_path": "f.yaml"},
                ],
            )
            for i in range(5)
        ]
        result = self._setup(tmp_path, repos_config, questions, expected_count=5, expected_categories=None)
        assert result.unknown
        assert not result.valid

    def test_deterministic_sorted_errors_and_matrix(self, tmp_path: Path) -> None:
        """Errors and matrix rows are sorted deterministically."""
        repos_config = [
            {"name": "repo-b", "branches": ["main"]},
            {"name": "repo-a", "branches": ["main"]},
        ]
        # No questions match anything
        questions = [
            _make_question(
                f"q-{i:03d}",
                scope_repos=["repo-a", "repo-b"],
                scope_branches=["main"],
                evidence_entries=[
                    {"repo": "repo-a", "branch": "main", "file_path": "f.yaml"},
                    {"repo": "repo-b", "branch": "main", "file_path": "f.yaml"},
                ],
            )
            for i in range(5)
        ]
        result = self._setup(tmp_path, repos_config, questions, expected_count=5, expected_categories=None)
        # Matrix is sorted by (repo, branch)
        repo_names = [row["repo"] for row in result.matrix]
        assert repo_names == sorted(repo_names)
        # Errors are sorted
        assert list(result.errors) == sorted(result.errors)

    def test_explicit_empty_evidence(self, tmp_path: Path) -> None:
        """Passing explicit empty evidence_entries=[] works with BLOCKED status."""
        repos_config = [{"name": "repo-a", "branches": ["main", "release_1"]}]
        questions = [
            _make_question(
                "q-000",
                status="BLOCKED",
                scope_repos=["repo-a"],
                scope_branches=["release_1"],
                evidence_entries=[],
            ),
        ] + [
            _make_question(
                f"q-{i:03d}",
                scope_repos=["repo-a"],
                scope_branches=["main", "release_1"],
                evidence_entries=[
                    {"repo": "repo-a", "branch": "main", "file_path": "f.yaml"},
                    {"repo": "repo-a", "branch": "release_1", "file_path": "f.yaml"},
                ],
            )
            for i in range(1, 6)
        ]
        result = self._setup(tmp_path, repos_config, questions, expected_count=5, expected_categories=None)
        # No crash; blocked question with empty evidence is fine
        # release_1 ends up in blocked (from scope) but also covered by active questions
        # blocked & covered overlap is expected here; this test validates no crash on empty evidence
        assert ("repo-a", "release_1") in result.blocked
        assert not result.errors or all("both blocked and covered" in e for e in result.errors)

    # ------------------------------------------------------------------
    # DEFAULT_CATEGORY_COUNTS enforcement
    # ------------------------------------------------------------------

    def test_40_structural_invalid_by_default(self, tmp_path: Path) -> None:
        """40 questions all 'structural' is invalid under default category counts."""
        repos_config = [{"name": "repo-a", "branches": ["main"]}]
        questions = [
            _make_question(
                f"q-{i:03d}",
                category="structural",
                scope_repos=["repo-a"],
                scope_branches=["main"],
                evidence_entries=[{"repo": "repo-a", "branch": "main", "file_path": "f.yaml"}],
            )
            for i in range(40)
        ]
        # Default call enforces DEFAULT_CATEGORY_COUNTS
        result = self._setup(tmp_path, repos_config, questions)
        assert not result.valid
        # Errors mention category mismatches
        assert any("structural" in e for e in result.errors)
        assert any("lifecycle" in e for e in result.errors)

    def test_exact_distribution_valid(self, tmp_path: Path) -> None:
        """Dataset with exact DEFAULT_CATEGORY_COUNTS distribution is valid."""
        repos_config = [
            {"name": "repo-a", "branches": ["main", "release"]},
            {"name": "repo-b", "branches": ["main"]},
        ]
        questions = []
        idx = 0
        for cat, count in DEFAULT_CATEGORY_COUNTS.items():
            for _ in range(count):
                evidence = [{"repo": "repo-a", "branch": "main", "file_path": f"{idx}-f.yaml"}]
                repos = ["repo-a"]
                branches = ["main"]
                question_text = f"Question q-{idx:03d}"
                if cat == "lifecycle":
                    evidence.extend([
                        {"repo": "repo-a", "branch": "main", "file_path": f"{idx}-g.yaml"},
                        {"repo": "repo-b" if idx == 6 else "repo-a", "branch": "main", "file_path": f"{idx}-h.yaml"},
                    ])
                    if idx == 6:
                        repos.append("repo-b")
                elif cat == "branch":
                    branches = ["main", "release"]
                    evidence.append({"repo": "repo-a", "branch": "release", "file_path": f"{idx}-f.yaml"})
                elif cat == "dependency":
                    question_text += " Which downstream consumer depends on it?"
                elif cat == "negative":
                    question_text += " Confirm the setting is absent."
                elif cat == "adversarial":
                    question_text += " Resolve the ambiguous premise."
                questions.append(
                    _make_question(
                        f"q-{idx:03d}",
                        category=cat,
                        scope_repos=repos,
                        scope_branches=branches,
                        evidence_entries=evidence,
                    )
                )
                questions[-1]["question"] = question_text
                verdict_terms = {
                    "lifecycle": "lifecycle verdict",
                    "branch": "branch verdict",
                    "dependency": "dependency verdict",
                    "negative": "negative verdict",
                    "adversarial": "premise verdict",
                }
                if cat in verdict_terms:
                    accepted_verdict = "supported verdict"
                    if cat == "branch":
                        accepted_verdict = (
                            "DIVERGENT across configured branches"
                            if not any(
                                fact.get("description") == "branch verdict"
                                for question in questions[:-1]
                                for fact in question["required_facts"]
                            )
                            else "STABLE across configured branches"
                        )
                    questions[-1]["required_facts"].append({
                        "id": "verdict",
                        "description": verdict_terms[cat],
                        "accepted_values": [accepted_verdict],
                        "match": "semantic",
                        "critical": True,
                    })
                idx += 1
        questions[25]["required_evidence"].append(
            {"repo": "repo-a", "branch": "main", "file_path": "dependency.yaml"}
        )
        for question in questions[:8]:
            question["required_sets"] = [{
                "id": "set-1",
                "members": ["v"],
                "order_sensitive": False,
                "allow_extras": False,
            }]
        for question in questions[:6]:
            question["forbidden_claims"] = ["false premise"]
        # Default expected_count=40, default expected_categories=DEFAULT_CATEGORY_COUNTS
        result = self._setup(tmp_path, repos_config, questions)
        assert result.valid

    @pytest.mark.parametrize(
        ("category", "question", "evidence", "expected_error"),
        [
            ("lifecycle", "Trace this lifecycle", [{"repo": "repo-a", "branch": "main", "file_path": "f.yaml"}], "Lifecycle question"),
            ("branch", "Compare branches", [{"repo": "repo-a", "branch": "main", "file_path": "f.yaml"}], "Branch question"),
            ("dependency", "Show related config", [{"repo": "repo-a", "branch": "main", "file_path": "f.yaml"}], "Dependency question"),
            ("negative", "Show config", [{"repo": "repo-a", "branch": "main", "file_path": "f.yaml"}], "Negative question"),
            ("adversarial", "Show config", [{"repo": "repo-a", "branch": "main", "file_path": "f.yaml"}], "Adversarial question"),
        ],
    )
    def test_category_labels_require_matching_semantics(
        self,
        tmp_path: Path,
        category: str,
        question: str,
        evidence: list[dict],
        expected_error: str,
    ) -> None:
        repos_config = [{"name": "repo-a", "branches": ["main"]}]
        record = _make_question("q-001", category=category, evidence_entries=evidence)
        record["question"] = question
        result = self._setup(
            tmp_path,
            repos_config,
            [record],
            expected_count=1,
            expected_categories=None,
        )
        assert any(expected_error in error for error in result.errors)

    def test_duplicate_normalized_questions_are_rejected(self, tmp_path: Path) -> None:
        repos_config = [{"name": "repo-a", "branches": ["main"]}]
        first = _make_question("q-001")
        second = _make_question("q-002")
        first["question"] = "Which setting is enabled?"
        second["question"] = "  WHICH   setting is enabled?  "
        result = self._setup(
            tmp_path,
            repos_config,
            [first, second],
            expected_count=2,
            expected_categories=None,
        )
        assert any("Duplicate question" in error for error in result.errors)

    def test_duplicate_required_evidence_is_rejected(self, tmp_path: Path) -> None:
        repos_config = [{"name": "repo-a", "branches": ["main"]}]
        evidence = {"repo": "repo-a", "branch": "main", "file_path": "same.yaml"}
        record = _make_question("q-001", evidence_entries=[evidence, evidence.copy()])
        result = self._setup(
            tmp_path,
            repos_config,
            [record],
            expected_count=1,
            expected_categories=None,
        )
        assert any("duplicate required evidence" in error for error in result.errors)

    def test_reasoning_categories_cannot_reuse_evidence_set(self, tmp_path: Path) -> None:
        repos_config = [{"name": "repo-a", "branches": ["main"]}]
        evidence = [
            {"repo": "repo-a", "branch": "main", "file_path": "first.yaml"},
            {"repo": "repo-a", "branch": "main", "file_path": "second.yaml"},
        ]
        dependency = _make_question("q-001", category="dependency", evidence_entries=evidence)
        dependency["question"] = "Which downstream declaration depends on the upstream declaration?"
        dependency["required_facts"].append({
            "id": "verdict",
            "description": "dependency verdict",
            "accepted_values": ["supported"],
            "match": "semantic",
            "critical": True,
        })
        negative = _make_question("q-002", category="negative", evidence_entries=evidence)
        negative["question"] = "Is the declaration absent?"
        negative["required_facts"].append({
            "id": "verdict",
            "description": "negative verdict",
            "accepted_values": ["present"],
            "match": "semantic",
            "critical": True,
        })
        result = self._setup(
            tmp_path,
            repos_config,
            [dependency, negative],
            expected_count=2,
            expected_categories=None,
        )
        assert any("reuses the evidence set" in error for error in result.errors)

    def test_40_question_dataset_requires_cross_repo_lifecycles(self, tmp_path: Path) -> None:
        repos_config = [
            {"name": "repo-a", "branches": ["main", "release"]},
            {"name": "repo-b", "branches": ["main", "release"]},
        ]
        questions: list[dict] = []
        index = 0
        for category, count in DEFAULT_CATEGORY_COUNTS.items():
            for _ in range(count):
                record = _make_question(f"q-{index:03d}", category=category)
                record["question"] = f"Question {index}"
                if category == "lifecycle":
                    record["question"] += " trace lifecycle"
                    record["scope"]["repos"] = ["repo-a", "repo-b"]
                    record["source_snapshot"]["repo-b"] = {"main": SHA40}
                    record["required_evidence"] = [
                        {"repo": "repo-a", "branch": "main", "file_path": f"{index}-a.yaml"},
                        {"repo": "repo-a", "branch": "main", "file_path": f"{index}-b.yaml"},
                        {"repo": "repo-a", "branch": "main", "file_path": f"{index}-c.yaml"},
                    ]
                elif category == "branch":
                    record["question"] += " compare branches"
                    record["scope"]["branches"] = ["main", "release"]
                    record["source_snapshot"]["repo-a"]["release"] = SHA40
                    record["required_evidence"].append(
                        {"repo": "repo-a", "branch": "release", "file_path": f"{index}.yaml"}
                    )
                elif category == "dependency":
                    record["question"] += " downstream depends on upstream"
                    record["required_evidence"].append(
                        {"repo": "repo-a", "branch": "main", "file_path": f"{index}-dependency.yaml"}
                    )
                elif category == "negative":
                    record["question"] += " is absent"
                elif category == "adversarial":
                    record["question"] += " resolve ambiguous premise"
                verdict_terms = {
                    "lifecycle": "lifecycle verdict",
                    "branch": "branch verdict",
                    "dependency": "dependency verdict",
                    "negative": "negative verdict",
                    "adversarial": "premise verdict",
                }
                if category in verdict_terms:
                    record["required_facts"].append({
                        "id": "verdict",
                        "description": verdict_terms[category],
                        "accepted_values": ["supported"],
                        "match": "semantic",
                        "critical": True,
                    })
                record["required_sets"] = [{
                    "id": "set-1", "members": ["v"], "order_sensitive": False, "allow_extras": False,
                }]
                record["forbidden_claims"] = ["false premise"]
                questions.append(record)
                index += 1
        result = self._setup(tmp_path, repos_config, questions)
        assert any("cross-repository lifecycle" in error for error in result.errors)

    def test_40_question_dataset_requires_divergent_branch_verdict(self, tmp_path: Path) -> None:
        repos_config = [{"name": "repo-a", "branches": ["main", "release"]}]
        questions: list[dict] = []
        for index, category in enumerate(
            category for category, count in DEFAULT_CATEGORY_COUNTS.items() for _ in range(count)
        ):
            evidence = [{"repo": "repo-a", "branch": "main", "file_path": f"{index}-a.yaml"}]
            branches = ["main"]
            if category == "lifecycle":
                evidence.extend([
                    {"repo": "repo-a", "branch": "main", "file_path": f"{index}-b.yaml"},
                    {"repo": "repo-a", "branch": "main", "file_path": f"{index}-c.yaml"},
                ])
            elif category == "branch":
                branches.append("release")
                evidence.append({"repo": "repo-a", "branch": "release", "file_path": f"{index}-a.yaml"})
            elif category == "dependency":
                evidence.append({"repo": "repo-a", "branch": "main", "file_path": f"{index}-b.yaml"})
            record = _make_question(
                f"q-{index:03d}", category=category, scope_branches=branches, evidence_entries=evidence
            )
            record["question"] = f"Question {index} trace lifecycle compare branches downstream depends absent ambiguous"
            if "release" in branches:
                record["source_snapshot"]["repo-a"]["release"] = SHA40
            verdict_terms = {
                "lifecycle": "lifecycle verdict",
                "branch": "branch verdict",
                "dependency": "dependency verdict",
                "negative": "negative verdict",
                "adversarial": "premise verdict",
            }
            if category in verdict_terms:
                record["required_facts"].append({
                    "id": "verdict",
                    "description": verdict_terms[category],
                    "accepted_values": ["STABLE across configured branches" if category == "branch" else "supported"],
                    "match": "semantic",
                    "critical": True,
                })
            record["required_sets"] = [{
                "id": "set-1", "members": ["v"], "order_sensitive": False, "allow_extras": False,
            }]
            record["forbidden_claims"] = ["false premise"]
            questions.append(record)
        result = self._setup(tmp_path, repos_config, questions)
        assert any("divergent verdict" in error for error in result.errors)

    @pytest.mark.parametrize(
        ("category", "verdict_term"),
        [
            ("lifecycle", "lifecycle verdict"),
            ("branch", "branch verdict"),
            ("dependency", "dependency verdict"),
            ("negative", "negative verdict"),
            ("adversarial", "premise verdict"),
        ],
    )
    def test_reasoning_categories_require_graded_verdict_fact(
        self,
        tmp_path: Path,
        category: str,
        verdict_term: str,
    ) -> None:
        repos_config = [{"name": "repo-a", "branches": ["main", "release"]}]
        evidence = [{"repo": "repo-a", "branch": "main", "file_path": "f.yaml"}]
        branches = ["main"]
        if category == "lifecycle":
            evidence.extend([
                {"repo": "repo-a", "branch": "main", "file_path": "g.yaml"},
                {"repo": "repo-a", "branch": "main", "file_path": "h.yaml"},
            ])
        elif category == "branch":
            branches.append("release")
            evidence.append({"repo": "repo-a", "branch": "release", "file_path": "f.yaml"})
        record = _make_question(
            "q-001",
            category=category,
            scope_branches=branches,
            evidence_entries=evidence,
        )
        record["question"] = "Trace the lifecycle and impact; confirm it is not absent and resolve the premise."
        result = self._setup(
            tmp_path,
            repos_config,
            [record],
            expected_count=1,
            expected_categories=None,
        )
        assert any(verdict_term in error for error in result.errors)

    def test_40_question_dataset_requires_set_questions(self, tmp_path: Path) -> None:
        repos_config = [{"name": "repo-a", "branches": ["main"]}]
        questions = []
        index = 0
        for category, count in DEFAULT_CATEGORY_COUNTS.items():
            for _ in range(count):
                question = _make_question(f"q-{index:03d}", category=category)
                question["forbidden_claims"] = ["false premise"]
                questions.append(question)
                index += 1
        result = self._setup(tmp_path, repos_config, questions)
        assert any("Set questions" in error for error in result.errors)

    def test_40_question_dataset_requires_false_premises(self, tmp_path: Path) -> None:
        repos_config = [{"name": "repo-a", "branches": ["main"]}]
        questions = []
        index = 0
        for category, count in DEFAULT_CATEGORY_COUNTS.items():
            for _ in range(count):
                question = _make_question(f"q-{index:03d}", category=category)
                question["required_sets"] = [{
                    "id": "set-1",
                    "members": ["v"],
                    "order_sensitive": False,
                    "allow_extras": False,
                }]
                questions.append(question)
                index += 1
        result = self._setup(tmp_path, repos_config, questions)
        assert any("False-premise questions" in error for error in result.errors)

    def test_explicit_none_disables_categories(self, tmp_path: Path) -> None:
        """Passing expected_categories=None explicitly disables category enforcement."""
        repos_config = [{"name": "repo-a", "branches": ["main"]}]
        questions = [
            _make_question(
                f"q-{i:03d}",
                category="structural",
                scope_repos=["repo-a"],
                scope_branches=["main"],
                evidence_entries=[{"repo": "repo-a", "branch": "main", "file_path": "f.yaml"}],
            )
            for i in range(5)
        ]
        # Explicit None disables category enforcement
        result = self._setup(tmp_path, repos_config, questions, expected_count=5, expected_categories=None)
        assert result.valid

    # ------------------------------------------------------------------
    # BLOCKED scope Cartesian combos into blocked set
    # ------------------------------------------------------------------

    def test_blocked_scope_cartesian_into_blocked(self, tmp_path: Path) -> None:
        """BLOCKED question scope Cartesian combos go into blocked (configured) or unknown."""
        repos_config = [{"name": "repo-a", "branches": ["main", "release_1"]}]
        questions = [
            _make_question(
                "q-000",
                status="BLOCKED",
                scope_repos=["repo-a"],
                scope_branches=["main", "release_1"],
                evidence_entries=[],  # no evidence, but scope still derives combos
            ),
        ] + [
            _make_question(
                f"q-{i:03d}",
                scope_repos=["repo-a"],
                scope_branches=["main"],
                evidence_entries=[
                    {"repo": "repo-a", "branch": "main", "file_path": "f.yaml"},
                ],
            )
            for i in range(1, 6)
        ]
        result = self._setup(tmp_path, repos_config, questions, expected_count=5, expected_categories=None)
        # Blocked scope combos: (repo-a, main) and (repo-a, release_1) both configured → both in blocked
        assert ("repo-a", "release_1") in result.blocked
        assert ("repo-a", "main") in result.blocked
        # release_1 is blocked so NOT missing
        assert ("repo-a", "release_1") not in result.missing

    def test_blocked_scope_unconfigured_into_unknown(self, tmp_path: Path) -> None:
        """BLOCKED scope combo referencing unconfigured repo/branch → unknown."""
        repos_config = [{"name": "repo-a", "branches": ["main"]}]
        questions = [
            _make_question(
                "q-000",
                status="BLOCKED",
                scope_repos=["repo-a", "repo-x"],
                scope_branches=["main", "develop"],
                evidence_entries=[],
            ),
        ] + [
            _make_question(
                f"q-{i:03d}",
                scope_repos=["repo-a"],
                scope_branches=["main"],
                evidence_entries=[
                    {"repo": "repo-a", "branch": "main", "file_path": "f.yaml"},
                ],
            )
            for i in range(1, 6)
        ]
        result = self._setup(tmp_path, repos_config, questions, expected_count=5, expected_categories=None)
        # (repo-x, main), (repo-x, develop), (repo-a, develop) → unknown
        assert ("repo-x", "main") in result.unknown
        assert ("repo-x", "develop") in result.unknown
        assert ("repo-a", "develop") in result.unknown
        # (repo-a, main) is configured → goes to blocked
        assert ("repo-a", "main") in result.blocked

    # ------------------------------------------------------------------
    # Windows reserved names in client ID
    # ------------------------------------------------------------------

    def test_loader_rejects_windows_reserved_names(self, tmp_path: Path) -> None:
        """Client identifiers using Windows reserved device names are rejected."""
        reserved_names = ["CON", "PRN", "AUX", "NUL", "COM1", "COM9", "LPT1", "LPT9"]
        for name in reserved_names:
            dataset = {
                "suite_version": "1.0.0",
                "gold_revision": SHA40,
                "client": name,
                "questions": [],
            }
            p = tmp_path / f"reserved_{name}.yaml"
            p.write_text(yaml.dump(dataset), encoding="utf-8")
            with pytest.raises(ValidationError, match="reserved device name"):
                load_dataset(p)

    def test_loader_rejects_reserved_case_insensitive(self, tmp_path: Path) -> None:
        """Reserved names are rejected case-insensitively."""
        for name in ["con", "Con", "CON", "nul", "Aux", "com1", "lpt3"]:
            dataset = {
                "suite_version": "1.0.0",
                "gold_revision": SHA40,
                "client": name,
                "questions": [],
            }
            p = tmp_path / f"reserved_{name}.yaml"
            p.write_text(yaml.dump(dataset), encoding="utf-8")
            with pytest.raises(ValidationError, match="reserved device name"):
                load_dataset(p)

    def test_loader_rejects_reserved_with_extension(self, tmp_path: Path) -> None:
        """Reserved names with extension (e.g. CON.txt) are rejected."""
        dataset = {
            "suite_version": "1.0.0",
            "gold_revision": SHA40,
            "client": "CON.txt",
            "questions": [],
        }
        p = tmp_path / "con_ext.yaml"
        p.write_text(yaml.dump(dataset), encoding="utf-8")
        with pytest.raises(ValidationError, match="reserved device name"):
            load_dataset(p)

    def test_loader_rejects_trailing_dot(self, tmp_path: Path) -> None:
        """Client ending with '.' is rejected (Windows strips trailing dots)."""
        dataset = {
            "suite_version": "1.0.0",
            "gold_revision": SHA40,
            "client": "myproject.",
            "questions": [],
        }
        p = tmp_path / "trailing_dot.yaml"
        p.write_text(yaml.dump(dataset), encoding="utf-8")
        with pytest.raises(ValidationError, match="must not end with"):
            load_dataset(p)

    def test_loader_rejects_trailing_space(self, tmp_path: Path) -> None:
        """Client ending with space is rejected (Windows strips trailing spaces)."""
        # Note: regex already rejects spaces, but trailing space has a specific check
        dataset = {
            "suite_version": "1.0.0",
            "gold_revision": SHA40,
            "client": "myproject ",
            "questions": [],
        }
        p = tmp_path / "trailing_space.yaml"
        p.write_text(yaml.dump(dataset), encoding="utf-8")
        with pytest.raises(ValidationError, match="invalid client identifier"):
            load_dataset(p)

    def test_loader_allows_valid_prefixed_reserved(self, tmp_path: Path) -> None:
        """Names like 'mycon' or 'contest' that contain reserved stems are fine."""
        for name in ["mycon", "contest", "auxiliary", "comet", "null-ptr"]:
            dataset = {
                "suite_version": "1.0.0",
                "gold_revision": SHA40,
                "client": name,
                "questions": [],
            }
            p = tmp_path / f"valid_{name}.yaml"
            p.write_text(yaml.dump(dataset), encoding="utf-8")
            ds = load_dataset(p)
            assert ds.client == name
