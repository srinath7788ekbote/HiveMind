"""Tests for benchmarks.strict.source_verify — read-only source verification."""

from __future__ import annotations

import hashlib
import subprocess
import textwrap
from pathlib import Path

import pytest

import benchmarks.strict.source_verify as source_verify
from benchmarks.strict.source_verify import (
    QuestionStatus,
    SourceVerificationResult,
    verify_dataset,
)
from benchmarks.strict.loader import StrictDataset
from benchmarks.strict.models import GoldQuestion

SHA40 = "a" * 40
SHA64 = "b" * 64


# ---------------------------------------------------------------------------
# Helpers — temp git repo creation
# ---------------------------------------------------------------------------


def _git(repo_path: Path, *args: str) -> str:
    """Run git command in repo_path, return stdout."""
    result = subprocess.run(
        ["git", "-C", str(repo_path), "-c", "user.name=Test", "-c", "user.email=test@test.com", *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()


def _init_repo(tmp_path: Path, name: str = "repo-a") -> Path:
    """Create a bare-minimum git repo with an initial commit."""
    repo = tmp_path / name
    repo.mkdir()
    _git(repo, "init", "--initial-branch", "main")
    (repo / "hello.txt").write_text("hello world\n", encoding="utf-8")
    _git(repo, "add", "hello.txt")
    _git(repo, "commit", "-m", "initial")
    return repo


def _get_tip(repo_path: Path, branch: str = "main") -> str:
    return _git(repo_path, "rev-parse", f"refs/heads/{branch}")


def _make_question(
    qid: str = "q-001",
    client: str = "testclient",
    repos: list[str] | None = None,
    branches: list[str] | None = None,
    source_snapshot: dict | None = None,
    evidence: list[dict] | None = None,
    status: str = "ACTIVE",
    blocked_reason: str | None = None,
) -> dict:
    """Build a minimal valid gold question dict."""
    r = repos or ["repo-a"]
    b = branches or ["main"]
    snap = source_snapshot or {repo: {br: SHA40 for br in b} for repo in r}
    ev = evidence if evidence is not None else [
        {"repo": r[0], "branch": b[0], "file_path": "hello.txt"}
    ]
    active = status == "ACTIVE"
    q: dict = {
        "id": qid,
        "client": client,
        "category": "structural",
        "question": f"Question {qid}",
        "scope": {"repos": r, "branches": b},
        "source_snapshot": snap,
        "canonical_answer": "Answer",
        "required_facts": [
            {
                "id": "f1",
                "description": "d",
                "accepted_values": ["v"],
                "match": "semantic",
                "critical": True,
            }
        ],
        "required_sets": [],
        "forbidden_claims": [],
        "required_evidence": ev,
        "expected_routing": {"required_tools": [], "forbidden_shortcuts": []},
        "status": status,
        "active": active,
    }
    if status == "BLOCKED":
        q["blocked_reason"] = blocked_reason or "branch not indexed"
    return q


def _make_dataset(questions: list[dict], client: str = "testclient") -> StrictDataset:
    """Build a StrictDataset from question dicts."""
    parsed = tuple(GoldQuestion.from_dict(q, f"q[{i}]") for i, q in enumerate(questions))
    return StrictDataset(
        suite_version="1.0.0",
        gold_revision="rev-abc",
        client=client,
        questions=parsed,
    )


def _repo_paths(mapping: dict[str, Path]) -> dict[str, str]:
    """Return {repo_name: str(path)} for verify_dataset."""
    return {k: str(v) for k, v in mapping.items()}


# ---------------------------------------------------------------------------
# Tests — VALID scenarios
# ---------------------------------------------------------------------------


class TestValid:
    """Source verification returns VALID when everything matches."""

    def test_basic_valid(self, tmp_path: Path) -> None:
        repo = _init_repo(tmp_path)
        tip = _get_tip(repo)
        snap = {"repo-a": {"main": tip}}
        q = _make_question(source_snapshot=snap)
        ds = _make_dataset([q])

        result = verify_dataset(ds, _repo_paths({"repo-a": repo}))

        assert isinstance(result, SourceVerificationResult)
        assert result.valid_count == 1
        assert result.stale_count == 0
        assert result.blocked_count == 0
        assert result.statuses[0].status == "VALID"

    def test_uppercase_snapshot_sha_is_valid(self, tmp_path: Path) -> None:
        repo = _init_repo(tmp_path)
        tip = _get_tip(repo)
        question = _make_question(
            source_snapshot={"repo-a": {"main": tip.upper()}},
        )

        result = verify_dataset(
            _make_dataset([question]),
            _repo_paths({"repo-a": repo}),
        )

        assert result.statuses[0].status == "VALID"

    def test_valid_with_line_range(self, tmp_path: Path) -> None:
        repo = _init_repo(tmp_path)
        (repo / "multi.txt").write_text("line1\nline2\nline3\n", encoding="utf-8")
        _git(repo, "add", "multi.txt")
        _git(repo, "commit", "-m", "multi")
        tip = _get_tip(repo)
        snap = {"repo-a": {"main": tip}}
        ev = [{"repo": "repo-a", "branch": "main", "file_path": "multi.txt",
               "line_start": 1, "line_end": 2}]
        q = _make_question(source_snapshot=snap, evidence=ev)
        ds = _make_dataset([q])

        result = verify_dataset(ds, _repo_paths({"repo-a": repo}))
        assert result.statuses[0].status == "VALID"

    def test_valid_with_fingerprint_whole_file(self, tmp_path: Path) -> None:
        repo = _init_repo(tmp_path)
        tip = _get_tip(repo)
        # Compute fingerprint: SHA256 of file content with \n normalization
        content = "hello world\n"
        normalized = content.replace("\r\n", "\n").replace("\r", "\n")
        fp = hashlib.sha256(normalized.encode("utf-8")).hexdigest()
        snap = {"repo-a": {"main": tip}}
        ev = [{"repo": "repo-a", "branch": "main", "file_path": "hello.txt",
               "fingerprint": fp}]
        q = _make_question(source_snapshot=snap, evidence=ev)
        ds = _make_dataset([q])

        result = verify_dataset(ds, _repo_paths({"repo-a": repo}))
        assert result.statuses[0].status == "VALID"

    def test_valid_with_uppercase_fingerprint(self, tmp_path: Path) -> None:
        repo = _init_repo(tmp_path)
        tip = _get_tip(repo)
        fingerprint = hashlib.sha256(b"hello world\n").hexdigest().upper()
        evidence = [{
            "repo": "repo-a",
            "branch": "main",
            "file_path": "hello.txt",
            "fingerprint": fingerprint,
        }]
        question = _make_question(
            source_snapshot={"repo-a": {"main": tip}},
            evidence=evidence,
        )

        result = verify_dataset(
            _make_dataset([question]),
            _repo_paths({"repo-a": repo}),
        )

        assert result.statuses[0].status == "VALID"

    def test_valid_with_fingerprint_line_range(self, tmp_path: Path) -> None:
        repo = _init_repo(tmp_path)
        (repo / "multi.txt").write_text("line1\nline2\nline3\n", encoding="utf-8")
        _git(repo, "add", "multi.txt")
        _git(repo, "commit", "-m", "add multi")
        tip = _get_tip(repo)
        # Fingerprint of lines 2-3 text
        selected = "line2\nline3\n"
        fp = hashlib.sha256(selected.encode("utf-8")).hexdigest()
        snap = {"repo-a": {"main": tip}}
        ev = [{"repo": "repo-a", "branch": "main", "file_path": "multi.txt",
               "line_start": 2, "line_end": 3, "fingerprint": fp}]
        q = _make_question(source_snapshot=snap, evidence=ev)
        ds = _make_dataset([q])

        result = verify_dataset(ds, _repo_paths({"repo-a": repo}))
        assert result.statuses[0].status == "VALID"

    def test_line_range_fingerprint_preserves_missing_final_newline(self, tmp_path: Path) -> None:
        repo = _init_repo(tmp_path)
        (repo / "multi.txt").write_text("line1\nline2", encoding="utf-8")
        _git(repo, "add", "multi.txt")
        _git(repo, "commit", "-m", "no final newline")
        tip = _get_tip(repo)
        evidence = [{
            "repo": "repo-a",
            "branch": "main",
            "file_path": "multi.txt",
            "line_start": 2,
            "line_end": 2,
            "fingerprint": hashlib.sha256(b"line2").hexdigest(),
        }]
        question = _make_question(
            source_snapshot={"repo-a": {"main": tip}},
            evidence=evidence,
        )

        result = verify_dataset(
            _make_dataset([question]),
            _repo_paths({"repo-a": repo}),
        )

        assert result.statuses[0].status == "VALID"


# ---------------------------------------------------------------------------
# Tests — BLOCKED scenarios
# ---------------------------------------------------------------------------


class TestBlocked:
    """Source verification returns BLOCKED for missing repo/branch config."""

    def test_missing_repo_path(self, tmp_path: Path) -> None:
        """Repo not in repo_paths mapping -> BLOCKED."""
        repo = _init_repo(tmp_path)
        tip = _get_tip(repo)
        snap = {"repo-a": {"main": tip}}
        q = _make_question(source_snapshot=snap)
        ds = _make_dataset([q])

        # Empty repo_paths — repo-a not configured
        result = verify_dataset(ds, {})
        assert result.blocked_count == 1
        assert result.statuses[0].status == "BLOCKED"
        assert "repo-a" in result.statuses[0].reason

    def test_missing_branch(self, tmp_path: Path) -> None:
        """Branch does not exist in the repo -> BLOCKED."""
        repo = _init_repo(tmp_path)
        tip = _get_tip(repo)
        snap = {"repo-a": {"feature-x": tip}}
        ev = [{"repo": "repo-a", "branch": "feature-x", "file_path": "hello.txt"}]
        q = _make_question(
            branches=["feature-x"],
            source_snapshot=snap,
            evidence=ev,
        )
        ds = _make_dataset([q])

        result = verify_dataset(ds, _repo_paths({"repo-a": repo}))
        assert result.blocked_count == 1
        assert result.statuses[0].status == "BLOCKED"
        assert "feature-x" in result.statuses[0].reason

    def test_model_blocked_stays_blocked_notes_refresh(self, tmp_path: Path) -> None:
        """Questions with model status BLOCKED remain BLOCKED but note refresh."""
        repo = _init_repo(tmp_path)
        # The branch exists now — but the model says BLOCKED
        tip = _get_tip(repo)
        snap = {"repo-a": {"main": tip}}
        q = _make_question(
            source_snapshot=snap,
            status="BLOCKED",
            blocked_reason="branch not indexed",
        )
        ds = _make_dataset([q])

        result = verify_dataset(ds, _repo_paths({"repo-a": repo}))
        assert result.blocked_count == 1
        assert result.statuses[0].status == "BLOCKED"
        # Should note that the branch is now available
        assert result.statuses[0].refresh_available is True


# ---------------------------------------------------------------------------
# Tests — STALE scenarios
# ---------------------------------------------------------------------------


class TestStale:
    """Source verification returns STALE for drift/missing content."""

    def test_missing_commit(self, tmp_path: Path) -> None:
        """Recorded SHA doesn't exist in the repo -> STALE."""
        repo = _init_repo(tmp_path)
        fake_sha = "deadbeef" * 5  # 40 hex chars, doesn't exist
        snap = {"repo-a": {"main": fake_sha}}
        q = _make_question(source_snapshot=snap)
        ds = _make_dataset([q])

        result = verify_dataset(ds, _repo_paths({"repo-a": repo}))
        assert result.stale_count == 1
        assert result.statuses[0].status == "STALE"
        assert "commit" in result.statuses[0].reason.lower()

    def test_tip_drift(self, tmp_path: Path) -> None:
        """Recorded SHA is valid but not tip of branch -> STALE."""
        repo = _init_repo(tmp_path)
        old_tip = _get_tip(repo)
        # Make a new commit so old_tip is no longer the branch tip
        (repo / "new.txt").write_text("new\n", encoding="utf-8")
        _git(repo, "add", "new.txt")
        _git(repo, "commit", "-m", "second")

        snap = {"repo-a": {"main": old_tip}}
        q = _make_question(source_snapshot=snap)
        ds = _make_dataset([q])

        result = verify_dataset(ds, _repo_paths({"repo-a": repo}))
        assert result.stale_count == 1
        assert result.statuses[0].status == "STALE"
        assert "tip" in result.statuses[0].reason.lower() or "drift" in result.statuses[0].reason.lower()

    def test_missing_file(self, tmp_path: Path) -> None:
        """File referenced in evidence doesn't exist at that commit -> STALE."""
        repo = _init_repo(tmp_path)
        tip = _get_tip(repo)
        snap = {"repo-a": {"main": tip}}
        ev = [{"repo": "repo-a", "branch": "main", "file_path": "nonexistent.yaml"}]
        q = _make_question(source_snapshot=snap, evidence=ev)
        ds = _make_dataset([q])

        result = verify_dataset(ds, _repo_paths({"repo-a": repo}))
        assert result.stale_count == 1
        assert result.statuses[0].status == "STALE"
        assert "file" in result.statuses[0].reason.lower()

    def test_line_out_of_range(self, tmp_path: Path) -> None:
        """Line range exceeds file content -> STALE."""
        repo = _init_repo(tmp_path)
        # hello.txt has 1 line
        tip = _get_tip(repo)
        snap = {"repo-a": {"main": tip}}
        ev = [{"repo": "repo-a", "branch": "main", "file_path": "hello.txt",
               "line_start": 1, "line_end": 100}]
        q = _make_question(source_snapshot=snap, evidence=ev)
        ds = _make_dataset([q])

        result = verify_dataset(ds, _repo_paths({"repo-a": repo}))
        assert result.stale_count == 1
        assert result.statuses[0].status == "STALE"
        assert "line" in result.statuses[0].reason.lower()

    def test_fingerprint_mismatch(self, tmp_path: Path) -> None:
        """Fingerprint doesn't match file content -> STALE."""
        repo = _init_repo(tmp_path)
        tip = _get_tip(repo)
        snap = {"repo-a": {"main": tip}}
        wrong_fp = "c" * 64
        ev = [{"repo": "repo-a", "branch": "main", "file_path": "hello.txt",
               "fingerprint": wrong_fp}]
        q = _make_question(source_snapshot=snap, evidence=ev)
        ds = _make_dataset([q])

        result = verify_dataset(ds, _repo_paths({"repo-a": repo}))
        assert result.stale_count == 1
        assert result.statuses[0].status == "STALE"
        assert "fingerprint" in result.statuses[0].reason.lower()

    def test_exact_gold_fact_must_exist_in_required_evidence(self, tmp_path: Path) -> None:
        repo = _init_repo(tmp_path)
        tip = _get_tip(repo)
        question = _make_question(source_snapshot={"repo-a": {"main": tip}})
        question["required_facts"][0]["accepted_values"] = ["invented value"]
        question["required_facts"][0]["match"] = "exact"

        result = verify_dataset(
            _make_dataset([question]),
            _repo_paths({"repo-a": repo}),
        )

        assert result.statuses[0].status == "STALE"
        assert "required fact 'f1'" in result.statuses[0].reason

    def test_required_set_members_must_exist_in_required_evidence(self, tmp_path: Path) -> None:
        repo = _init_repo(tmp_path)
        tip = _get_tip(repo)
        question = _make_question(source_snapshot={"repo-a": {"main": tip}})
        question["required_facts"][0]["accepted_values"] = ["hello world"]
        question["required_facts"][0]["match"] = "exact"
        question["required_sets"] = [{
            "id": "set-1",
            "members": ["hello world", "invented member"],
            "order_sensitive": False,
            "allow_extras": False,
        }]

        result = verify_dataset(
            _make_dataset([question]),
            _repo_paths({"repo-a": repo}),
        )

        assert result.statuses[0].status == "STALE"
        assert "required set 'set-1'" in result.statuses[0].reason

    def test_negative_exact_witness_must_exist_in_required_evidence(self, tmp_path: Path) -> None:
        repo = _init_repo(tmp_path)
        tip = _get_tip(repo)
        question = _make_question(source_snapshot={"repo-a": {"main": tip}})
        question["category"] = "negative"
        question["required_facts"][0]["accepted_values"] = ["invented positive witness"]
        question["required_facts"][0]["match"] = "exact"

        result = verify_dataset(
            _make_dataset([question]),
            _repo_paths({"repo-a": repo}),
        )

        assert result.statuses[0].status == "STALE"
        assert "required fact 'f1'" in result.statuses[0].reason

    def test_inherited_evidence_requires_identical_recorded_source(self, tmp_path: Path) -> None:
        repo = _init_repo(tmp_path)
        main_tip = _get_tip(repo)
        _git(repo, "checkout", "-b", "release")
        (repo / "hello.txt").write_text("changed in release\n", encoding="utf-8")
        _git(repo, "add", "hello.txt")
        _git(repo, "commit", "-m", "release change")
        release_tip = _get_tip(repo, "release")
        evidence = [{
            "repo": "repo-a",
            "branch": "release",
            "file_path": "hello.txt",
            "inherited_from": "main",
        }]
        question = _make_question(
            branches=["main", "release"],
            source_snapshot={"repo-a": {"main": main_tip, "release": release_tip}},
            evidence=evidence,
        )

        result = verify_dataset(
            _make_dataset([question]),
            _repo_paths({"repo-a": repo}),
        )

        assert result.statuses[0].status == "STALE"
        assert "inherit" in result.statuses[0].reason.lower()


# ---------------------------------------------------------------------------
# Tests — No fallback
# ---------------------------------------------------------------------------


class TestNoFallback:
    """Verifier never falls back to current checkout/default branch."""

    def test_no_fallback_to_current_branch(self, tmp_path: Path) -> None:
        """Even if file exists on current checkout, missing branch -> BLOCKED."""
        repo = _init_repo(tmp_path)
        # File exists on main, but question references nonexistent branch
        tip = _get_tip(repo)
        snap = {"repo-a": {"develop": tip}}
        ev = [{"repo": "repo-a", "branch": "develop", "file_path": "hello.txt"}]
        q = _make_question(
            branches=["develop"],
            source_snapshot=snap,
            evidence=ev,
        )
        ds = _make_dataset([q])

        result = verify_dataset(ds, _repo_paths({"repo-a": repo}))
        # Must be BLOCKED because branch "develop" doesn't exist, not VALID
        assert result.statuses[0].status == "BLOCKED"

    def test_reads_recorded_commit_instead_of_checkout(self, tmp_path: Path) -> None:
        repo = _init_repo(tmp_path)
        recorded_tip = _get_tip(repo)
        fingerprint = hashlib.sha256(b"hello world\n").hexdigest()
        _git(repo, "checkout", "-b", "working")
        (repo / "hello.txt").write_text("working tree value\n", encoding="utf-8")
        evidence = [{
            "repo": "repo-a",
            "branch": "main",
            "file_path": "hello.txt",
            "fingerprint": fingerprint,
        }]
        question = _make_question(
            source_snapshot={"repo-a": {"main": recorded_tip}},
            evidence=evidence,
        )

        result = verify_dataset(
            _make_dataset([question]),
            _repo_paths({"repo-a": repo}),
        )

        assert result.statuses[0].status == "VALID"

    def test_origin_tip_is_authoritative_when_local_branch_is_stale(self, tmp_path: Path) -> None:
        repo = _init_repo(tmp_path)
        local_tip = _get_tip(repo)
        (repo / "remote.txt").write_text("remote\n", encoding="utf-8")
        _git(repo, "add", "remote.txt")
        _git(repo, "commit", "-m", "remote tip")
        remote_tip = _get_tip(repo)
        _git(repo, "update-ref", "refs/remotes/origin/main", remote_tip)
        _git(repo, "reset", "--hard", local_tip)
        question = _make_question(source_snapshot={"repo-a": {"main": local_tip}})

        result = verify_dataset(
            _make_dataset([question]),
            _repo_paths({"repo-a": repo}),
        )

        assert result.statuses[0].status == "STALE"
        assert remote_tip[:8] in result.statuses[0].reason


class TestGitFailures:
    """Operational Git failures are reported without source-state guesses."""

    def test_invalid_repository_is_blocked_with_git_error(self, tmp_path: Path) -> None:
        invalid_repo = tmp_path / "not-a-repository"
        invalid_repo.mkdir()
        question = _make_question()

        result = verify_dataset(
            _make_dataset([question]),
            {"repo-a": str(invalid_repo)},
        )

        assert result.statuses[0].status == "BLOCKED"
        assert "git error" in result.statuses[0].reason.lower()

    def test_late_git_error_is_contained_per_question(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        repo = _init_repo(tmp_path)
        tip = _get_tip(repo)
        dataset = _make_dataset([
            _make_question(qid="q-001", source_snapshot={"repo-a": {"main": tip}}),
            _make_question(qid="q-002", source_snapshot={"repo-a": {"main": tip}}),
        ])
        original = source_verify._git_run
        failed = False

        def fail_first_commit_check(repo_path: str, *args: str):
            nonlocal failed
            if not failed and args[:2] == ("cat-file", "-e"):
                failed = True
                raise source_verify.GitExecutionError("simulated timeout")
            return original(repo_path, *args)

        monkeypatch.setattr(source_verify, "_git_run", fail_first_commit_check)

        result = verify_dataset(dataset, _repo_paths({"repo-a": repo}))

        assert result.statuses[0].status == "BLOCKED"
        assert "simulated timeout" in result.statuses[0].reason
        assert result.statuses[1].status == "VALID"


# ---------------------------------------------------------------------------
# Tests — Multi-repo/branch
# ---------------------------------------------------------------------------


class TestMultiRepoAndBranch:
    """Verification across multiple repos and branches."""

    def test_multi_repo(self, tmp_path: Path) -> None:
        repo_a = _init_repo(tmp_path, "repo-a")
        repo_b = _init_repo(tmp_path, "repo-b")
        tip_a = _get_tip(repo_a)
        tip_b = _get_tip(repo_b)
        snap = {"repo-a": {"main": tip_a}, "repo-b": {"main": tip_b}}
        ev = [
            {"repo": "repo-a", "branch": "main", "file_path": "hello.txt"},
            {"repo": "repo-b", "branch": "main", "file_path": "hello.txt"},
        ]
        q = _make_question(
            repos=["repo-a", "repo-b"],
            source_snapshot=snap,
            evidence=ev,
        )
        ds = _make_dataset([q])

        result = verify_dataset(ds, _repo_paths({"repo-a": repo_a, "repo-b": repo_b}))
        assert result.valid_count == 1

    def test_multi_branch(self, tmp_path: Path) -> None:
        repo = _init_repo(tmp_path)
        _git(repo, "checkout", "-b", "develop")
        (repo / "dev.txt").write_text("dev\n", encoding="utf-8")
        _git(repo, "add", "dev.txt")
        _git(repo, "commit", "-m", "dev commit")
        tip_main = _get_tip(repo, "main")
        tip_dev = _get_tip(repo, "develop")
        snap = {"repo-a": {"main": tip_main, "develop": tip_dev}}
        ev = [
            {"repo": "repo-a", "branch": "main", "file_path": "hello.txt"},
            {"repo": "repo-a", "branch": "develop", "file_path": "dev.txt"},
        ]
        q = _make_question(
            branches=["main", "develop"],
            source_snapshot=snap,
            evidence=ev,
        )
        ds = _make_dataset([q])

        result = verify_dataset(ds, _repo_paths({"repo-a": repo}))
        assert result.valid_count == 1

    def test_branch_fact_must_match_its_own_branch_evidence(self, tmp_path: Path) -> None:
        repo = _init_repo(tmp_path)
        _git(repo, "checkout", "-b", "release")
        (repo / "hello.txt").write_text("enabled: true\n", encoding="utf-8")
        _git(repo, "add", "hello.txt")
        _git(repo, "commit", "-m", "release value")
        tip_main = _get_tip(repo, "main")
        tip_release = _get_tip(repo, "release")
        question = _make_question(
            branches=["main", "release"],
            source_snapshot={"repo-a": {"main": tip_main, "release": tip_release}},
            evidence=[
                {"repo": "repo-a", "branch": "main", "file_path": "hello.txt"},
                {"repo": "repo-a", "branch": "release", "file_path": "hello.txt"},
            ],
        )
        question["category"] = "branch"
        question["required_facts"] = [{
            "id": "branch-main",
            "description": "Reports exact marker for branch main",
            "accepted_values": ["enabled: true"],
            "match": "exact",
            "critical": True,
        }]
        result = verify_dataset(
            _make_dataset([question]),
            _repo_paths({"repo-a": repo}),
        )
        assert result.stale_count == 1
        assert "branch-main" in result.statuses[0].reason


# ---------------------------------------------------------------------------
# Tests — Immutability
# ---------------------------------------------------------------------------


class TestImmutable:
    """Verification result is immutable."""

    def test_result_immutable(self, tmp_path: Path) -> None:
        repo = _init_repo(tmp_path)
        tip = _get_tip(repo)
        snap = {"repo-a": {"main": tip}}
        q = _make_question(source_snapshot=snap)
        ds = _make_dataset([q])

        result = verify_dataset(ds, _repo_paths({"repo-a": repo}))

        # Cannot modify the result
        with pytest.raises((TypeError, AttributeError)):
            result.statuses[0] = None  # type: ignore[index]
        with pytest.raises((TypeError, AttributeError)):
            result.valid_count = 99  # type: ignore[misc]


# ---------------------------------------------------------------------------
# Tests — structural_path is metadata only
# ---------------------------------------------------------------------------


class TestStructuralPath:
    """structural_path is metadata-only, not verified against file."""

    def test_structural_path_not_verified(self, tmp_path: Path) -> None:
        repo = _init_repo(tmp_path)
        tip = _get_tip(repo)
        snap = {"repo-a": {"main": tip}}
        ev = [{"repo": "repo-a", "branch": "main", "file_path": "hello.txt",
               "structural_path": "root.nonexistent.deeply.nested.key"}]
        q = _make_question(source_snapshot=snap, evidence=ev)
        ds = _make_dataset([q])

        result = verify_dataset(ds, _repo_paths({"repo-a": repo}))
        # Should still be VALID — structural_path is informational only
        assert result.statuses[0].status == "VALID"
