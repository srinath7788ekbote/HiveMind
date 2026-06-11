"""Tests for scripts/rotate_branches.py — automatic branch rotation."""

import json
import sqlite3
import textwrap
from pathlib import Path
from unittest.mock import patch, MagicMock

import pytest

from scripts.rotate_branches import (
    parse_release_version,
    sort_releases,
    discover_remote_releases,
    update_shared_branches_yaml,
    cleanup_branch,
    rotate,
    _get_discovery_repo,
    _get_repos_using_shared,
)

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

SAMPLE_YAML = textwrap.dedent("""\
    # DFIN Client Repository Configuration
    client_name: dfin
    display_name: "DFIN (Donnelley Financial)"

    # Shared branch list
    shared_branches:
      - main
      - release_26_3
      - release_26_4
      - release_26_5
      - release_26_6

    repos:
      - name: dfin-harness-pipelines
        path: "C:\\\\fake\\\\dfin-harness-pipelines"
        type: cicd
        description: "Harness pipelines"

      - name: Global-SRE-Tools
        path: "C:\\\\fake\\\\Global-SRE-Tools"
        branches:  # only has main
          - main
        description: "SRE tools"

      - name: sh-settings
        path: "C:\\\\fake\\\\sh-settings"
        default_branch: develop
        description: "Settings"

    default_branch: main
""")


@pytest.fixture
def tmp_client(tmp_path):
    """Create a temporary client directory with repos.yaml."""
    client_dir = tmp_path / "clients" / "test"
    client_dir.mkdir(parents=True)
    (client_dir / "repos.yaml").write_text(SAMPLE_YAML, encoding="utf-8")

    # Create memory dirs
    mem = tmp_path / "memory" / "test"
    vectors = mem / "vectors"
    vectors.mkdir(parents=True)

    return tmp_path


def _make_git_ls_remote_output(branches: list[str]) -> str:
    """Build fake git ls-remote --heads output."""
    lines = []
    for b in branches:
        lines.append(f"abc123def456\trefs/heads/{b}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 1. test_parse_release_version
# ---------------------------------------------------------------------------

class TestParseReleaseVersion:
    def test_valid(self):
        assert parse_release_version("release_26_3") == (26, 3)
        assert parse_release_version("release_26_12") == (26, 12)
        assert parse_release_version("release_27_1") == (27, 1)

    def test_invalid(self):
        assert parse_release_version("main") is None
        assert parse_release_version("develop") is None
        assert parse_release_version("release_abc") is None
        assert parse_release_version("feature/foo") is None

    def test_sorting_order(self):
        """release_26_12 > release_26_2, release_27_1 > release_26_12."""
        branches = ["release_26_2", "release_26_12", "release_27_1", "release_26_3"]
        result = sort_releases(branches, descending=True)
        assert result == ["release_27_1", "release_26_12", "release_26_3", "release_26_2"]


# ---------------------------------------------------------------------------
# 2. test_rotation_adds_new_branch
# ---------------------------------------------------------------------------

class TestRotationAddsNewBranch:
    def test_adds_new_branch(self, tmp_client):
        remote_branches = ["release_26_4", "release_26_5", "release_26_6", "release_26_7"]
        ls_output = _make_git_ls_remote_output(remote_branches + ["main", "develop"])

        with patch("scripts.rotate_branches.subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0, stdout=ls_output)
            code = rotate("test", keep=4, project_root=tmp_client)

        assert code == 0
        # Verify repos.yaml was updated
        yaml_text = (tmp_client / "clients" / "test" / "repos.yaml").read_text()
        assert "release_26_7" in yaml_text
        assert "release_26_3" not in yaml_text  # old one removed


# ---------------------------------------------------------------------------
# 3. test_rotation_removes_old_branch
# ---------------------------------------------------------------------------

class TestRotationRemovesOldBranch:
    def test_drops_oldest(self, tmp_client):
        # Remote only has 26_5, 26_6, 26_7 — 26_3 and 26_4 should be dropped
        remote_branches = ["release_26_5", "release_26_6", "release_26_7"]
        ls_output = _make_git_ls_remote_output(remote_branches)

        with patch("scripts.rotate_branches.subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0, stdout=ls_output)
            code = rotate("test", keep=3, project_root=tmp_client)

        assert code == 0
        yaml_text = (tmp_client / "clients" / "test" / "repos.yaml").read_text()
        assert "release_26_3" not in yaml_text
        assert "release_26_4" not in yaml_text
        assert "release_26_5" in yaml_text
        assert "release_26_6" in yaml_text
        assert "release_26_7" in yaml_text


# ---------------------------------------------------------------------------
# 4. test_no_rotation_when_up_to_date
# ---------------------------------------------------------------------------

class TestNoRotationWhenUpToDate:
    def test_no_changes(self, tmp_client, capsys):
        # Remote has exactly the same branches as config
        remote_branches = ["release_26_3", "release_26_4", "release_26_5", "release_26_6"]
        ls_output = _make_git_ls_remote_output(remote_branches)

        with patch("scripts.rotate_branches.subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0, stdout=ls_output)
            code = rotate("test", keep=4, project_root=tmp_client)

        assert code == 0
        output = capsys.readouterr().out
        assert "No rotation needed" in output


# ---------------------------------------------------------------------------
# 5. test_graceful_failure_no_network
# ---------------------------------------------------------------------------

class TestGracefulFailureNoNetwork:
    def test_git_ls_remote_fails(self, tmp_client, capsys):
        with patch("scripts.rotate_branches.subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=128, stdout="")
            code = rotate("test", keep=4, project_root=tmp_client)

        assert code == 0  # graceful exit
        output = capsys.readouterr().out
        assert "Cannot reach remote" in output

    def test_git_ls_remote_timeout(self, tmp_client, capsys):
        import subprocess as real_subprocess
        with patch("scripts.rotate_branches.subprocess.run",
                    side_effect=real_subprocess.TimeoutExpired("git", 30)):
            code = rotate("test", keep=4, project_root=tmp_client)

        assert code == 0
        output = capsys.readouterr().out
        assert "Cannot reach remote" in output


# ---------------------------------------------------------------------------
# 6. test_cleanup_deletes_stale_data
# ---------------------------------------------------------------------------

class TestCleanupDeletesStaleData:
    def test_all_data_types_cleaned(self, tmp_client):
        mem = tmp_client / "memory" / "test"
        vectors = mem / "vectors"

        repos = [
            {"name": "dfin-harness-pipelines"},
            {"name": "sh-settings"},
        ]
        branch = "release_26_3"

        # Seed sync_state.json
        sync_state = {
            "dfin-harness-pipelines/release_26_3": {"commit": "abc"},
            "dfin-harness-pipelines/main": {"commit": "def"},
            "sh-settings/release_26_3": {"commit": "ghi"},
        }
        (mem / "sync_state.json").write_text(json.dumps(sync_state))

        # Seed chunk JSON files
        for repo in repos:
            f = vectors / f"{repo['name']}_{branch}.json"
            f.write_text(json.dumps([{"id": "1", "content": "x"}]))

        # Seed embed_state files
        for repo in repos:
            f = mem / f"embed_state_{repo['name']}_{branch}.json"
            f.write_text(json.dumps({"files": {}}))

        # Seed branch_index.json
        bi = {
            f"dfin-harness-pipelines/{branch}": ["file1.yaml"],
            "dfin-harness-pipelines/main": ["file2.yaml"],
        }
        (mem / "branch_index.json").write_text(json.dumps(bi))

        # Seed HTI sqlite
        hti_db = mem / "hti.sqlite"
        conn = sqlite3.connect(str(hti_db))
        conn.execute("""CREATE TABLE hti_skeletons (
            id TEXT PRIMARY KEY, client TEXT, repo TEXT, branch TEXT,
            file_path TEXT, file_type TEXT, skeleton_json TEXT,
            node_count INTEGER, mtime_epoch INTEGER, indexed_at TIMESTAMP)""")
        conn.execute("""CREATE TABLE hti_nodes (
            id TEXT PRIMARY KEY, skeleton_id TEXT, node_path TEXT,
            depth INTEGER, content_json TEXT)""")
        conn.execute(
            "INSERT INTO hti_skeletons VALUES (?,?,?,?,?,?,?,?,?,?)",
            ("test:dfin-harness-pipelines:release_26_3:file.yaml",
             "test", "dfin-harness-pipelines", "release_26_3",
             "file.yaml", "yaml", "{}", 1, 0, "2024-01-01"),
        )
        conn.execute(
            "INSERT INTO hti_nodes VALUES (?,?,?,?,?)",
            ("n1", "test:dfin-harness-pipelines:release_26_3:file.yaml",
             "root.key", 0, "{}"),
        )
        # Also add a skeleton that should NOT be deleted
        conn.execute(
            "INSERT INTO hti_skeletons VALUES (?,?,?,?,?,?,?,?,?,?)",
            ("test:dfin-harness-pipelines:main:file.yaml",
             "test", "dfin-harness-pipelines", "main",
             "file.yaml", "yaml", "{}", 1, 0, "2024-01-01"),
        )
        conn.commit()
        conn.close()

        # Run cleanup
        summary = cleanup_branch("test", branch, repos, project_root=tmp_client)

        # Verify all cleaned
        assert summary["sync_state_keys"] == 2
        assert summary["chunk_files"] == 2
        assert summary["embed_state_files"] == 2
        assert summary["hti_skeletons"] == 1
        assert summary["hti_nodes"] == 1
        assert summary["branch_index_keys"] == 1

        # Verify files actually gone
        assert not (vectors / f"dfin-harness-pipelines_{branch}.json").exists()
        assert not (mem / f"embed_state_dfin-harness-pipelines_{branch}.json").exists()

        # Verify sync_state only has main left
        ss = json.loads((mem / "sync_state.json").read_text())
        assert "dfin-harness-pipelines/release_26_3" not in ss
        assert "dfin-harness-pipelines/main" in ss

        # Verify HTI main skeleton survived
        conn = sqlite3.connect(str(hti_db))
        count = conn.execute("SELECT COUNT(*) FROM hti_skeletons").fetchone()[0]
        assert count == 1  # only 'main' skeleton remains
        conn.close()


# ---------------------------------------------------------------------------
# 7. test_dry_run_no_changes
# ---------------------------------------------------------------------------

class TestDryRunNoChanges:
    def test_dry_run(self, tmp_client, capsys):
        remote_branches = ["release_26_5", "release_26_6", "release_26_7"]
        ls_output = _make_git_ls_remote_output(remote_branches)

        # Save original yaml
        config_path = tmp_client / "clients" / "test" / "repos.yaml"
        original = config_path.read_text()

        with patch("scripts.rotate_branches.subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0, stdout=ls_output)
            code = rotate("test", keep=3, cleanup=True,
                          dry_run=True, project_root=tmp_client)

        assert code == 0
        # File should be unchanged
        assert config_path.read_text() == original
        output = capsys.readouterr().out
        assert "[DRY RUN]" in output


# ---------------------------------------------------------------------------
# 8. test_explicit_branches_repos_unaffected
# ---------------------------------------------------------------------------

class TestExplicitBranchesReposUnaffected:
    def test_repos_with_override_not_in_shared(self, tmp_client):
        import yaml
        config_path = tmp_client / "clients" / "test" / "repos.yaml"
        config = yaml.safe_load(config_path.read_text())

        shared_repos = _get_repos_using_shared(config)
        names = [r["name"] for r in shared_repos]
        assert "Global-SRE-Tools" not in names
        assert "dfin-harness-pipelines" in names
        assert "sh-settings" in names

    def test_cleanup_skips_override_repos(self, tmp_client):
        """Cleanup should only touch repos that inherit shared_branches."""
        mem = tmp_client / "memory" / "test"
        vectors = mem / "vectors"

        # Create a chunk file for the override repo — should NOT be deleted
        override_file = vectors / "Global-SRE-Tools_release_26_3.json"
        override_file.write_text(json.dumps([{"id": "1"}]))

        # Repos that use shared (not Global-SRE-Tools)
        repos = [{"name": "dfin-harness-pipelines"}, {"name": "sh-settings"}]
        cleanup_branch("test", "release_26_3", repos, project_root=tmp_client)

        # Override repo's file should still exist
        assert override_file.exists()


# ---------------------------------------------------------------------------
# 9. test_fewer_than_keep_branches
# ---------------------------------------------------------------------------

class TestFewerThanKeepBranches:
    def test_keep_all_when_fewer(self, tmp_client, capsys):
        # Only 2 release branches on remote, keep=4 → keep both
        remote_branches = ["release_26_5", "release_26_6"]
        ls_output = _make_git_ls_remote_output(remote_branches)

        with patch("scripts.rotate_branches.subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0, stdout=ls_output)
            code = rotate("test", keep=4, project_root=tmp_client)

        assert code == 0
        yaml_text = (tmp_client / "clients" / "test" / "repos.yaml").read_text()
        assert "release_26_5" in yaml_text
        assert "release_26_6" in yaml_text


# ---------------------------------------------------------------------------
# 10. test_yaml_comments_preserved
# ---------------------------------------------------------------------------

class TestYamlCommentsPreserved:
    def test_comments_survive_update(self, tmp_client):
        config_path = tmp_client / "clients" / "test" / "repos.yaml"

        remote_branches = ["release_26_5", "release_26_6", "release_26_7"]
        ls_output = _make_git_ls_remote_output(remote_branches)

        with patch("scripts.rotate_branches.subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0, stdout=ls_output)
            rotate("test", keep=3, project_root=tmp_client)

        updated = config_path.read_text()
        # Comments should be preserved
        assert "# DFIN Client Repository Configuration" in updated
        assert "# Shared branch list" in updated
        assert "# only has main" in updated
        # New branches present
        assert "release_26_7" in updated
        # Old branches gone
        assert "release_26_3" not in updated
        assert "release_26_4" not in updated
