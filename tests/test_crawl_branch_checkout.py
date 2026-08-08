"""Tests for per-branch checkout in ingest/crawl_repos.py.

Regression tests for the bug where crawl() read the working tree for every
branch without checking it out, producing branch collections whose chunk
text was byte-for-byte identical (only the branch metadata label differed).

Uses real temp git repos with genuinely different content per branch.
Heavy pipeline steps (embedding, relationships, profile) are mocked.
"""

import subprocess
import sys
from pathlib import Path

import pytest

import ingest.crawl_repos as crawl_repos
from sync.git_utils import get_current_branch


# ---------------------------------------------------------------------------
# Git helpers
# ---------------------------------------------------------------------------


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, f"git {' '.join(args)} failed: {result.stderr}"
    return result.stdout.strip()


def _make_two_branch_repo(tmp_path: Path) -> Path:
    """Create a git repo where main and release_x have different content."""
    repo = tmp_path / "fakerepo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@test.local")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "checkout", "-b", "main")

    (repo / "app.yaml").write_text("env: main-content\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "main commit")

    _git(repo, "checkout", "-b", "release_x")
    (repo / "app.yaml").write_text("env: release-content\n", encoding="utf-8")
    (repo / "extra.yaml").write_text("only: on-release\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "release commit")

    _git(repo, "checkout", "main")
    return repo


def _write_config(tmp_path: Path, repo: Path, branches: list[str]) -> Path:
    config = tmp_path / "repos.yaml"
    repo_posix = str(repo).replace("\\", "/")
    branch_lines = "\n".join(f"      - {b}" for b in branches)
    config.write_text(
        f"client_name: testclient\n"
        f"repos:\n"
        f"  - name: fakerepo\n"
        f"    path: \"{repo_posix}\"\n"
        f"    branches:\n{branch_lines}\n",
        encoding="utf-8",
    )
    return config


# ---------------------------------------------------------------------------
# Fixture: mock the heavy pipeline, snapshot working tree per embed call
# ---------------------------------------------------------------------------


@pytest.fixture
def crawl_env(tmp_path, monkeypatch):
    """Temp project root + mocked pipeline. Records the working-tree content
    visible to embed_repo for every (branch) it is called with."""
    monkeypatch.setattr(crawl_repos, "PROJECT_ROOT", tmp_path)

    snapshots: dict[str, dict[str, str]] = {}

    def fake_embed_repo(repo_path, memory_dir, branch="default",
                        collection_name=None, verbose=False, **kwargs):
        seen = {}
        for f in Path(repo_path).rglob("*.yaml"):
            if ".git" in f.parts:
                continue
            seen[f.name] = f.read_text(encoding="utf-8")
        snapshots[branch] = seen
        return {"chunk_count": len(seen), "file_count": len(seen),
                "skipped_files": 0, "collection_name": collection_name}

    monkeypatch.setattr(crawl_repos, "embed_repo", fake_embed_repo)
    monkeypatch.setattr(crawl_repos, "extract_relationships",
                        lambda *a, **k: [])
    monkeypatch.setattr(crawl_repos, "save_to_graph_db",
                        lambda edges, path: None)
    monkeypatch.setattr(crawl_repos, "build_profile",
                        lambda **k: {})

    repo = _make_two_branch_repo(tmp_path)
    return {"root": tmp_path, "repo": repo, "snapshots": snapshots}


def _run_crawl(env, branches_in_config, **kwargs):
    config = _write_config(env["root"], env["repo"], branches_in_config)
    return crawl_repos.crawl(
        client="testclient",
        config_path=str(config),
        **kwargs,
    )


# ---------------------------------------------------------------------------
# 1. Each branch is indexed with its own content
# ---------------------------------------------------------------------------


class TestBranchContentIsolation:

    def test_each_branch_indexes_its_own_files(self, crawl_env):
        """Regression: branches must NOT all index the checked-out tree."""
        _run_crawl(crawl_env, ["main", "release_x"])
        snaps = crawl_env["snapshots"]

        assert snaps["main"]["app.yaml"] == "env: main-content\n"
        assert snaps["release_x"]["app.yaml"] == "env: release-content\n"
        # File that only exists on the release branch
        assert "extra.yaml" not in snaps["main"]
        assert snaps["release_x"]["extra.yaml"] == "only: on-release\n"

    def test_branch_content_differs_between_branches(self, crawl_env):
        """The exact symptom of the bug: identical text across branches."""
        _run_crawl(crawl_env, ["main", "release_x"])
        snaps = crawl_env["snapshots"]
        assert snaps["main"] != snaps["release_x"]

    def test_current_branch_indexed_without_checkout(self, crawl_env, monkeypatch):
        """Indexing only the checked-out branch performs no checkout."""
        calls = []
        real_checkout = crawl_repos.checkout_branch
        monkeypatch.setattr(
            crawl_repos, "checkout_branch",
            lambda repo_path, branch, **kw: (calls.append(branch),
                                             real_checkout(repo_path, branch, **kw))[1],
        )
        _run_crawl(crawl_env, ["main"])
        assert calls == []
        assert crawl_env["snapshots"]["main"]["app.yaml"] == "env: main-content\n"


# ---------------------------------------------------------------------------
# 2. Original branch restoration
# ---------------------------------------------------------------------------


class TestBranchRestoration:

    def test_original_branch_restored_after_crawl(self, crawl_env):
        assert get_current_branch(str(crawl_env["repo"])) == "main"
        _run_crawl(crawl_env, ["main", "release_x"])
        assert get_current_branch(str(crawl_env["repo"])) == "main"

    def test_restores_even_when_starting_on_non_default(self, crawl_env):
        _git(crawl_env["repo"], "checkout", "release_x")
        _run_crawl(crawl_env, ["main", "release_x"])
        assert get_current_branch(str(crawl_env["repo"])) == "release_x"

    def test_restores_when_embed_raises(self, crawl_env, monkeypatch):
        """Branch is restored even if a pipeline step blows up mid-crawl."""
        def exploding_embed(repo_path, memory_dir, branch="default",
                            collection_name=None, verbose=False, **kwargs):
            if branch == "release_x":
                raise RuntimeError("boom")
            return {"chunk_count": 0, "file_count": 0, "skipped_files": 0}

        monkeypatch.setattr(crawl_repos, "embed_repo", exploding_embed)
        with pytest.raises(RuntimeError):
            _run_crawl(crawl_env, ["main", "release_x"])
        assert get_current_branch(str(crawl_env["repo"])) == "main"


# ---------------------------------------------------------------------------
# 3. Safety: dirty working tree and bad branches
# ---------------------------------------------------------------------------


class TestCheckoutSafety:

    def test_dirty_repo_skips_other_branches(self, crawl_env, capsys):
        """Uncommitted changes must never be clobbered by a checkout."""
        dirty_file = crawl_env["repo"] / "app.yaml"
        dirty_file.write_text("env: UNCOMMITTED-EDIT\n", encoding="utf-8")

        _run_crawl(crawl_env, ["main", "release_x"])
        out = capsys.readouterr().out
        snaps = crawl_env["snapshots"]

        assert "uncommitted changes" in out
        # Current branch still indexed; other branch skipped
        assert "main" in snaps
        assert "release_x" not in snaps
        # Dirty edit preserved, branch unchanged
        assert dirty_file.read_text(encoding="utf-8") == "env: UNCOMMITTED-EDIT\n"
        assert get_current_branch(str(crawl_env["repo"])) == "main"

    def test_nonexistent_branch_skipped_with_warning(self, crawl_env, capsys):
        _run_crawl(crawl_env, ["main", "no_such_branch"])
        out = capsys.readouterr().out
        snaps = crawl_env["snapshots"]

        assert "checkout of 'no_such_branch' failed" in out
        assert "main" in snaps
        assert "no_such_branch" not in snaps
        assert get_current_branch(str(crawl_env["repo"])) == "main"

    def test_remote_only_branch_checked_out_via_tracking(self, crawl_env):
        """Branches existing only as origin/<branch> (cloned repos, the acme-ai
        topology) are checked out via git's tracking-branch DWIM."""
        origin = crawl_env["repo"]
        clone = crawl_env["root"] / "clonerepo"
        _git(crawl_env["root"], "clone", str(origin), str(clone))
        local = _git(clone, "branch", "--format=%(refname:short)")
        assert "release_x" not in local.splitlines()

        config = _write_config(crawl_env["root"], clone, ["main", "release_x"])
        crawl_repos.crawl(client="testclient", config_path=str(config))

        snaps = crawl_env["snapshots"]
        assert snaps["release_x"]["app.yaml"] == "env: release-content\n"
        assert get_current_branch(str(clone)) == "main"

    def test_failed_branch_not_marked_indexed(self, crawl_env):
        """A skipped branch must not be recorded in branch_index.json."""
        import json
        _run_crawl(crawl_env, ["main", "no_such_branch"])
        index_path = crawl_env["root"] / "memory" / "testclient" / "branch_index.json"
        if index_path.exists():
            index = json.loads(index_path.read_text(encoding="utf-8"))
            assert "no_such_branch" not in json.dumps(index)


# ---------------------------------------------------------------------------
# entities.json merge — a targeted/incremental crawl must not clobber the
# global entities index that search_files / get_secret_flow / impact_analysis read.
# ---------------------------------------------------------------------------

class TestMergeEntities:

    def _write(self, tmp_path, data):
        import json
        p = tmp_path / "entities.json"
        p.write_text(json.dumps(data), encoding="utf-8")
        return str(p)

    def _ent(self, repo, branch, file):
        return {"name": file.split("/")[-1], "type": "yaml",
                "file": file, "repo": repo, "branch": branch}

    def test_no_existing_returns_new(self, tmp_path):
        new = [self._ent("r1", "main", "a.yaml")]
        out = crawl_repos._merge_entities(
            str(tmp_path / "missing.json"), new, {("r1", "main")}, incremental=False)
        assert out == new

    def test_full_crawl_replaces_combo_keeps_others(self, tmp_path):
        existing = [
            self._ent("r1", "main", "old.yaml"),   # same combo as crawl -> dropped
            self._ent("r2", "main", "keep.yaml"),   # other repo -> kept
            self._ent("r1", "dev", "keepbranch.yaml"),  # other branch -> kept
        ]
        path = self._write(tmp_path, existing)
        new = [self._ent("r1", "main", "fresh.yaml")]
        out = crawl_repos._merge_entities(path, new, {("r1", "main")}, incremental=False)

        files = {(e["repo"], e["branch"], e["file"]) for e in out}
        assert ("r1", "main", "fresh.yaml") in files     # new combo content
        assert ("r1", "main", "old.yaml") not in files   # old combo content dropped
        assert ("r2", "main", "keep.yaml") in files      # untouched repo preserved
        assert ("r1", "dev", "keepbranch.yaml") in files  # untouched branch preserved

    def test_incremental_upserts_per_file(self, tmp_path):
        existing = [
            self._ent("r1", "main", "changed.yaml"),
            self._ent("r1", "main", "unchanged.yaml"),
            self._ent("r2", "main", "other.yaml"),
        ]
        path = self._write(tmp_path, existing)
        # changed.yaml re-classified (e.g. type changed), unchanged.yaml not touched
        new = [{"name": "changed.yaml", "type": "terraform",
                "file": "changed.yaml", "repo": "r1", "branch": "main"}]
        out = crawl_repos._merge_entities(path, new, {("r1", "main")}, incremental=True)

        by = {(e["repo"], e["branch"], e["file"]): e for e in out}
        assert by[("r1", "main", "changed.yaml")]["type"] == "terraform"  # upserted
        assert ("r1", "main", "unchanged.yaml") in by   # survived incremental
        assert ("r2", "main", "other.yaml") in by       # other repo survived
