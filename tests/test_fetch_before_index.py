"""Tests for pre-index fetching and GitHub account switching.

Covers sync/git_utils.switch_github_account + fetch_and_update_branches,
the crawl --fetch path, and hti_index_all's fetch_client_repos.
"""

import subprocess
from pathlib import Path

import pytest

import sync.git_utils as git_utils
from sync.git_utils import fetch_and_update_branches, switch_github_account


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, f"git {' '.join(args)} failed: {result.stderr}"
    return result.stdout.strip()


def _make_origin_and_clone(tmp_path: Path) -> tuple[Path, Path]:
    """Origin repo with main + release_x; clone where release_x is remote-only."""
    origin = tmp_path / "origin"
    origin.mkdir()
    _git(origin, "init")
    _git(origin, "config", "user.email", "t@t.local")
    _git(origin, "config", "user.name", "T")
    _git(origin, "checkout", "-b", "main")
    (origin / "f.yaml").write_text("v: 1\n", encoding="utf-8")
    _git(origin, "add", "-A")
    _git(origin, "commit", "-m", "c1")
    _git(origin, "checkout", "-b", "release_x")
    (origin / "f.yaml").write_text("v: release\n", encoding="utf-8")
    _git(origin, "add", "-A")
    _git(origin, "commit", "-m", "c2")
    _git(origin, "checkout", "main")

    clone = tmp_path / "clone"
    _git(tmp_path, "clone", str(origin), str(clone))
    return origin, clone


# ---------------------------------------------------------------------------
# 1. switch_github_account
# ---------------------------------------------------------------------------


class TestSwitchGithubAccount:

    def test_runs_gh_auth_switch(self, monkeypatch):
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            class R:
                returncode = 0
            return R()

        monkeypatch.setattr(git_utils.subprocess, "run", fake_run)
        assert switch_github_account("work-account") is True
        assert calls == [["gh", "auth", "switch", "-u", "work-account"]]

    def test_failure_returns_false(self, monkeypatch):
        def fake_run(cmd, **kwargs):
            class R:
                returncode = 1
            return R()

        monkeypatch.setattr(git_utils.subprocess, "run", fake_run)
        assert switch_github_account("nope") is False

    def test_gh_missing_returns_false(self, monkeypatch):
        def fake_run(cmd, **kwargs):
            raise FileNotFoundError("gh not found")

        monkeypatch.setattr(git_utils.subprocess, "run", fake_run)
        assert switch_github_account("any") is False


# ---------------------------------------------------------------------------
# 2. fetch_and_update_branches (real git repos)
# ---------------------------------------------------------------------------


class TestFetchAndUpdateBranches:

    def test_creates_local_branch_from_remote_only(self, tmp_path):
        origin, clone = _make_origin_and_clone(tmp_path)
        local = _git(clone, "branch", "--format=%(refname:short)")
        assert "release_x" not in local.splitlines()

        result = fetch_and_update_branches(str(clone), ["main", "release_x"])

        assert result["fetched"] is True
        assert "release_x" in result["updated"]
        assert _git(clone, "rev-parse", "release_x") == _git(origin, "rev-parse", "release_x")

    def test_fast_forwards_stale_local_branch(self, tmp_path):
        origin, clone = _make_origin_and_clone(tmp_path)
        # Materialize local release_x at current origin state
        fetch_and_update_branches(str(clone), ["release_x"])
        # Advance origin's release_x
        _git(origin, "checkout", "release_x")
        (origin / "f.yaml").write_text("v: release-2\n", encoding="utf-8")
        _git(origin, "add", "-A")
        _git(origin, "commit", "-m", "c3")
        _git(origin, "checkout", "main")

        result = fetch_and_update_branches(str(clone), ["release_x"])

        assert "release_x" in result["updated"]
        assert _git(clone, "rev-parse", "release_x") == _git(origin, "rev-parse", "release_x")

    def test_current_branch_pulled_ff_only(self, tmp_path):
        origin, clone = _make_origin_and_clone(tmp_path)
        (origin / "f.yaml").write_text("v: 2\n", encoding="utf-8")
        _git(origin, "add", "-A")
        _git(origin, "commit", "-m", "c3")

        result = fetch_and_update_branches(str(clone), ["main"])

        assert "main" in result["updated"]
        assert (clone / "f.yaml").read_text(encoding="utf-8") == "v: 2\n"

    def test_missing_remote_branch_reported_failed(self, tmp_path):
        _, clone = _make_origin_and_clone(tmp_path)
        result = fetch_and_update_branches(str(clone), ["ghost_branch"])
        assert result["fetched"] is True
        assert [b for b, _ in result["failed"]] == ["ghost_branch"]

    def test_default_placeholder_skipped(self, tmp_path):
        _, clone = _make_origin_and_clone(tmp_path)
        result = fetch_and_update_branches(str(clone), ["default", ""])
        assert result["updated"] == []
        assert result["failed"] == []


# ---------------------------------------------------------------------------
# 3. crawl --fetch wiring
# ---------------------------------------------------------------------------


class TestCrawlFetch:

    @pytest.fixture
    def crawl_setup(self, tmp_path, monkeypatch):
        import ingest.crawl_repos as crawl_repos
        monkeypatch.setattr(crawl_repos, "PROJECT_ROOT", tmp_path)
        monkeypatch.setattr(crawl_repos, "embed_repo",
                            lambda **k: {"chunk_count": 0, "file_count": 0,
                                         "skipped_files": 0})
        monkeypatch.setattr(crawl_repos, "extract_relationships", lambda *a, **k: [])
        monkeypatch.setattr(crawl_repos, "save_to_graph_db", lambda e, p: None)
        monkeypatch.setattr(crawl_repos, "build_profile", lambda **k: {})

        repo = tmp_path / "repo"
        repo.mkdir()
        (repo / "a.yaml").write_text("a: 1\n", encoding="utf-8")
        repo_posix = str(repo).replace("\\", "/")
        config = tmp_path / "repos.yaml"
        config.write_text(
            f"client_name: c1\n"
            f"github_account: test-account\n"
            f"repos:\n"
            f"  - name: repo\n    path: \"{repo_posix}\"\n"
            f"    branches:\n      - default\n",
            encoding="utf-8",
        )
        return {"module": crawl_repos, "config": config, "repo": repo}

    def test_fetch_switches_account_and_fetches_repos(self, crawl_setup, monkeypatch):
        switched = []
        fetched = []
        monkeypatch.setattr(crawl_setup["module"], "switch_github_account",
                            lambda acct: switched.append(acct) or True)
        monkeypatch.setattr(
            crawl_setup["module"], "fetch_and_update_branches",
            lambda path, branches: fetched.append((path, list(branches)))
            or {"fetched": True, "updated": [], "failed": []},
        )

        crawl_setup["module"].crawl(client="c1",
                                    config_path=str(crawl_setup["config"]),
                                    fetch=True)

        assert switched == ["test-account"]
        assert len(fetched) == 1
        assert Path(fetched[0][0]) == crawl_setup["repo"]

    def test_no_fetch_by_default(self, crawl_setup, monkeypatch):
        called = []
        monkeypatch.setattr(crawl_setup["module"], "switch_github_account",
                            lambda acct: called.append(acct) or True)
        monkeypatch.setattr(crawl_setup["module"], "fetch_and_update_branches",
                            lambda *a: called.append(a) or
                            {"fetched": True, "updated": [], "failed": []})

        crawl_setup["module"].crawl(client="c1",
                                    config_path=str(crawl_setup["config"]))
        assert called == []


# ---------------------------------------------------------------------------
# 4. hti_index_all fetch_client_repos
# ---------------------------------------------------------------------------


class TestHTIFetchClientRepos:

    @pytest.fixture
    def hti_client(self, tmp_path):
        repo = tmp_path / "repo"
        repo.mkdir()
        client_dir = tmp_path / "clients" / "c1"
        client_dir.mkdir(parents=True)
        repo_posix = str(repo).replace("\\", "/")
        (client_dir / "repos.yaml").write_text(
            f"client_name: c1\n"
            f"github_account: hti-account\n"
            f"repos:\n"
            f"  - name: repoA\n    path: \"{repo_posix}\"\n"
            f"    branches:\n      - main\n      - release_1\n"
            f"  - name: repoA-alias\n    path: \"{repo_posix}\"\n"
            f"    branches:\n      - main\n",
            encoding="utf-8",
        )
        return {"root": tmp_path, "repo": repo}

    def test_fetches_each_unique_repo_once(self, hti_client, monkeypatch):
        import scripts.hti_index_all as hti
        import sync.git_utils as gu

        switched = []
        fetched = []
        monkeypatch.setattr(gu, "switch_github_account",
                            lambda acct: switched.append(acct) or True)
        monkeypatch.setattr(
            gu, "fetch_and_update_branches",
            lambda path, branches: fetched.append((path, list(branches)))
            or {"fetched": True, "updated": list(branches), "failed": []},
        )

        hti.fetch_client_repos("c1", hti_client["root"])

        assert switched == ["hti-account"]
        # Same path listed twice in config -- fetched only once
        assert len(fetched) == 1
        assert Path(fetched[0][0]) == hti_client["repo"]
        assert fetched[0][1] == ["main", "release_1"]

    def test_missing_config_does_not_raise(self, tmp_path, capsys):
        import scripts.hti_index_all as hti
        hti.fetch_client_repos("ghost_client", tmp_path)
        assert "cannot load config" in capsys.readouterr().out
