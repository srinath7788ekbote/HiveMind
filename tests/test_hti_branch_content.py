"""Tests for per-branch content materialization in the HTI indexer.

Regression tests for the bug where index_client walked the working tree
for every branch, so all branch skeletons contained the checked-out
branch's content with only the branch label differing.

The fix materializes non-current branches into a temp dir via
`git archive` (no checkout -- safe under hti_index_all's parallel
branch workers). Non-git directories keep the old walk behavior.
"""

import subprocess
from pathlib import Path

import pytest

from hivemind_mcp.hti.indexer import index_client, _materialize_branch
from hivemind_mcp.hti.utils import get_hti_connection


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, f"git {' '.join(args)} failed: {result.stderr}"
    return result.stdout.strip()


def _make_two_branch_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "fakerepo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@test.local")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "checkout", "-b", "main")

    (repo / "app.yaml").write_text("main_marker:\n  value: from-main\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "main commit")

    _git(repo, "checkout", "-b", "release_x")
    (repo / "app.yaml").write_text("release_marker:\n  value: from-release\n", encoding="utf-8")
    (repo / "extra.yaml").write_text("only_on_release: true\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "release commit")

    _git(repo, "checkout", "main")
    return repo


@pytest.fixture
def hti_project(tmp_path):
    repo = _make_two_branch_repo(tmp_path)
    client_dir = tmp_path / "clients" / "testclient"
    client_dir.mkdir(parents=True)
    (tmp_path / "memory" / "testclient").mkdir(parents=True)
    repo_posix = str(repo).replace("\\", "/")
    (client_dir / "repos.yaml").write_text(
        f"client_name: testclient\n"
        f"repos:\n"
        f"  - name: fakerepo\n"
        f"    path: \"{repo_posix}\"\n"
        f"    branches:\n"
        f"      - main\n"
        f"      - release_x\n",
        encoding="utf-8",
    )
    return {"root": tmp_path, "repo": repo}


def _skeletons(root: Path, branch: str) -> dict[str, str]:
    conn = get_hti_connection("testclient", root)
    rows = conn.execute(
        "SELECT file_path, skeleton_json FROM hti_skeletons WHERE branch = ?",
        (branch,),
    ).fetchall()
    conn.close()
    return {r[0]: r[1] for r in rows}


class TestHTIBranchContent:

    def test_non_current_branch_indexes_branch_content(self, hti_project):
        """Regression: release skeletons must hold release content, not main's."""
        result = index_client("testclient", branch="release_x", force=True,
                              project_root=hti_project["root"])
        assert result["skeleton_count"] == 2

        skels = _skeletons(hti_project["root"], "release_x")
        assert "release_marker" in skels["app.yaml"]
        assert "main_marker" not in skels["app.yaml"]
        assert "extra.yaml" in skels

    def test_current_branch_indexes_working_tree(self, hti_project):
        result = index_client("testclient", branch="main", force=True,
                              project_root=hti_project["root"])
        assert result["skeleton_count"] == 1

        skels = _skeletons(hti_project["root"], "main")
        assert "main_marker" in skels["app.yaml"]
        assert "extra.yaml" not in skels

    def test_two_branches_differ_in_db(self, hti_project):
        """The exact bug symptom: branch rows identical apart from the label."""
        index_client("testclient", branch="main", force=True,
                     project_root=hti_project["root"])
        index_client("testclient", branch="release_x", force=True,
                     project_root=hti_project["root"])

        main = _skeletons(hti_project["root"], "main")
        release = _skeletons(hti_project["root"], "release_x")
        assert main != release
        assert main["app.yaml"] != release["app.yaml"]

    def test_working_tree_untouched_and_dirty_safe(self, hti_project):
        """Materialization never checks out: dirty working tree is fine."""
        dirty = hti_project["repo"] / "app.yaml"
        dirty.write_text("uncommitted: edit\n", encoding="utf-8")

        result = index_client("testclient", branch="release_x", force=True,
                              project_root=hti_project["root"])
        assert result["skeleton_count"] == 2
        assert dirty.read_text(encoding="utf-8") == "uncommitted: edit\n"
        assert _git(hti_project["repo"], "branch", "--show-current") == "main"

    def test_remote_only_branch_uses_origin_fallback(self, hti_project, tmp_path):
        """Branches that exist only as origin/<branch> (the acme-ai topology)."""
        clone = tmp_path / "clone"
        _git(tmp_path, "clone", str(hti_project["repo"]), str(clone))
        local = _git(clone, "branch", "--format=%(refname:short)")
        assert "release_x" not in local.splitlines()

        client_dir = hti_project["root"] / "clients" / "cloneclient"
        client_dir.mkdir(parents=True)
        clone_posix = str(clone).replace("\\", "/")
        (client_dir / "repos.yaml").write_text(
            f"client_name: cloneclient\nrepos:\n"
            f"  - name: clonerepo\n    path: \"{clone_posix}\"\n"
            f"    branches:\n      - main\n      - release_x\n",
            encoding="utf-8",
        )
        result = index_client("cloneclient", branch="release_x", force=True,
                              project_root=hti_project["root"])
        assert result["skeleton_count"] == 2

        conn = get_hti_connection("cloneclient", hti_project["root"])
        row = conn.execute(
            "SELECT skeleton_json FROM hti_skeletons "
            "WHERE branch='release_x' AND file_path='app.yaml'").fetchone()
        conn.close()
        assert "release_marker" in row[0]

    def test_missing_branch_skipped_with_warning(self, hti_project, capsys):
        """A CONFIGURED branch that doesn't exist in git warns and skips."""
        client_dir = hti_project["root"] / "clients" / "testclient"
        repo_posix = str(hti_project["repo"]).replace("\\", "/")
        (client_dir / "repos.yaml").write_text(
            f"client_name: testclient\nrepos:\n"
            f"  - name: fakerepo\n    path: \"{repo_posix}\"\n"
            f"    branches:\n      - main\n      - ghost_branch\n",
            encoding="utf-8",
        )
        result = index_client("testclient", branch="ghost_branch", force=True,
                              project_root=hti_project["root"])
        assert result["skeleton_count"] == 0
        assert "cannot materialize branch" in capsys.readouterr().out

    def test_unconfigured_branch_skipped_silently(self, hti_project):
        """A branch not in the repo's config is skipped without git work."""
        result = index_client("testclient", branch="no_such_branch", force=True,
                              project_root=hti_project["root"])
        assert result["skeleton_count"] == 0

    def test_non_git_directory_keeps_old_behavior(self, tmp_path):
        """Plain directories (test fixtures, exports) are walked as before."""
        plain = tmp_path / "plainrepo"
        plain.mkdir()
        (plain / "cfg.yaml").write_text("a: 1\n", encoding="utf-8")
        client_dir = tmp_path / "clients" / "plainclient"
        client_dir.mkdir(parents=True)
        plain_posix = str(plain).replace("\\", "/")
        (client_dir / "repos.yaml").write_text(
            f"client_name: plainclient\nrepos:\n"
            f"  - name: plainrepo\n    path: \"{plain_posix}\"\n"
            f"    branches:\n      - main\n      - release_y\n",
            encoding="utf-8",
        )
        r1 = index_client("plainclient", branch="main", force=True,
                          project_root=tmp_path)
        r2 = index_client("plainclient", branch="release_y", force=True,
                          project_root=tmp_path)
        assert r1["skeleton_count"] == 1
        assert r2["skeleton_count"] == 1


class TestBranchConfigFiltering:

    @pytest.fixture
    def two_repo_project(self, tmp_path):
        """Two plain repos with different configured branch sets."""
        repo_a = tmp_path / "repoA"
        repo_a.mkdir()
        (repo_a / "a.yaml").write_text("a: 1\n", encoding="utf-8")
        repo_b = tmp_path / "repoB"
        repo_b.mkdir()
        (repo_b / "b.yaml").write_text("b: 1\n", encoding="utf-8")

        client_dir = tmp_path / "clients" / "fc"
        client_dir.mkdir(parents=True)
        a_posix = str(repo_a).replace("\\", "/")
        b_posix = str(repo_b).replace("\\", "/")
        (client_dir / "repos.yaml").write_text(
            f"client_name: fc\nrepos:\n"
            f"  - name: repoA\n    path: \"{a_posix}\"\n"
            f"    branches:\n      - develop\n      - release_1\n"
            f"  - name: repoB\n    path: \"{b_posix}\"\n"
            f"    branches:\n      - main\n",
            encoding="utf-8",
        )
        return tmp_path

    def test_unconfigured_branch_skipped_per_repo(self, two_repo_project):
        """Indexing branch 'main' must not touch repoA (develop/release only)."""
        result = index_client("fc", branch="main", force=True,
                              project_root=two_repo_project)
        assert result["skeleton_count"] == 1  # repoB only

        conn = get_hti_connection("fc", two_repo_project)
        repos = [r[0] for r in conn.execute(
            "SELECT DISTINCT repo FROM hti_skeletons WHERE branch='main'").fetchall()]
        conn.close()
        assert repos == ["repoB"]

    def test_prune_removes_unconfigured_combos(self, two_repo_project):
        """prune_unconfigured_branches deletes junk rows, keeps configured ones."""
        from hivemind_mcp.hti.indexer import prune_unconfigured_branches

        conn = get_hti_connection("fc", two_repo_project)
        for repo_name, branch in (("repoA", "develop"), ("repoA", "main"),
                                  ("repoB", "main"), ("repoB", "develop"),
                                  ("gone-repo", "main")):
            sid = f"fc:{repo_name}:{branch}:x.yaml"
            conn.execute(
                "INSERT INTO hti_skeletons (id, client, repo, branch, file_path, "
                "file_type, skeleton_json, node_count, mtime_epoch) "
                "VALUES (?, 'fc', ?, ?, 'x.yaml', 'yaml', '{}', 1, 1)",
                (sid, repo_name, branch),
            )
            conn.execute(
                "INSERT INTO hti_nodes (id, skeleton_id, node_path, depth, content_json) "
                "VALUES (?, ?, 'root', 0, '{}')",
                (f"{sid}:root", sid),
            )
        conn.commit()
        conn.close()

        pruned = prune_unconfigured_branches("fc", two_repo_project)

        assert pruned == {"repoA/main": 1, "repoB/develop": 1, "gone-repo/main": 1}
        conn = get_hti_connection("fc", two_repo_project)
        remaining = sorted(conn.execute(
            "SELECT repo, branch FROM hti_skeletons").fetchall())
        node_count = conn.execute("SELECT COUNT(*) FROM hti_nodes").fetchone()[0]
        conn.close()
        assert remaining == [("repoA", "develop"), ("repoB", "main")]
        assert node_count == 2


class TestMaterializeBranch:

    def test_materialize_extracts_branch_files(self, tmp_path):
        import shutil
        repo = _make_two_branch_repo(tmp_path)
        out = _materialize_branch(str(repo), "release_x")
        try:
            assert out is not None
            assert (Path(out) / "extra.yaml").exists()
            content = (Path(out) / "app.yaml").read_text(encoding="utf-8")
            assert "release_marker" in content
            # No .git in the extraction
            assert not (Path(out) / ".git").exists()
        finally:
            if out:
                shutil.rmtree(out, ignore_errors=True)

    def test_materialize_unknown_ref_returns_none(self, tmp_path):
        repo = _make_two_branch_repo(tmp_path)
        assert _materialize_branch(str(repo), "ghost_branch") is None
