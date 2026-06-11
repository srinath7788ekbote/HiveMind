"""Tests for sync/config_loader.py — centralized branch resolution."""

import textwrap
from pathlib import Path

import pytest

from sync.config_loader import (
    resolve_default_branch,
    resolve_repo_branches,
    load_client_config,
    load_client_repos,
)


# ---------------------------------------------------------------------------
# 1. resolve_default_branch — resolution order tests
# ---------------------------------------------------------------------------

class TestResolveDefaultBranch:
    """Test the 3-tier resolution order: explicit > first-branch > global."""

    def test_explicit_default_branch_wins(self):
        """Repo-level default_branch takes highest priority."""
        repo = {"default_branch": "develop", "branches": ["main", "release_26_5"]}
        assert resolve_default_branch(repo, global_default="main") == "develop"

    def test_first_branch_fallback(self):
        """Without explicit default_branch, first branch in list is used."""
        repo = {"branches": ["release_26_5", "release_26_6"]}
        assert resolve_default_branch(repo, global_default="main") == "release_26_5"

    def test_global_default_fallback(self):
        """Without explicit key or branches, global default is used."""
        repo = {}
        assert resolve_default_branch(repo, global_default="develop") == "develop"

    def test_global_default_with_empty_branches(self):
        """Empty branches list falls through to global default."""
        repo = {"branches": []}
        assert resolve_default_branch(repo, global_default="main") == "main"

    def test_default_fallback_is_main(self):
        """If no global_default provided, final fallback is 'main'."""
        repo = {}
        assert resolve_default_branch(repo) == "main"

    def test_explicit_overrides_first_branch(self):
        """Even if branches[0] != default_branch, explicit wins."""
        repo = {"default_branch": "develop", "branches": ["main", "develop"]}
        assert resolve_default_branch(repo, global_default="main") == "develop"


# ---------------------------------------------------------------------------
# 2. resolve_repo_branches — shared_branches inheritance tests
# ---------------------------------------------------------------------------

class TestResolveRepoBranches:
    """Test branch list resolution with shared_branches."""

    def test_explicit_branches_unchanged(self):
        """Repos with explicit branches are returned as-is."""
        repo = {"branches": ["main"]}
        result = resolve_repo_branches(repo, shared_branches=["main", "release_26_5"])
        assert result == ["main"]

    def test_inherits_shared_branches(self):
        """Repos without branches inherit from shared."""
        repo = {"name": "test-repo"}
        shared = ["main", "release_26_5", "release_26_6"]
        result = resolve_repo_branches(repo, shared_branches=shared)
        assert result == ["main", "release_26_5", "release_26_6"]

    def test_default_branch_replaces_main_in_shared(self):
        """Repo default_branch replaces 'main' in the inherited shared list."""
        repo = {"name": "settings", "default_branch": "develop"}
        shared = ["main", "release_26_5", "release_26_6"]
        result = resolve_repo_branches(repo, shared_branches=shared)
        assert result == ["develop", "release_26_5", "release_26_6"]

    def test_default_branch_no_main_in_shared(self):
        """If shared doesn't contain 'main', default_branch doesn't replace anything."""
        repo = {"name": "test", "default_branch": "develop"}
        shared = ["release_26_5", "release_26_6"]
        result = resolve_repo_branches(repo, shared_branches=shared)
        assert result == ["release_26_5", "release_26_6"]

    def test_no_shared_no_explicit_fallback(self):
        """Without shared or explicit branches, falls back to ['main']."""
        repo = {"name": "test"}
        result = resolve_repo_branches(repo, shared_branches=None)
        assert result == ["main"]

    def test_does_not_mutate_shared(self):
        """resolve_repo_branches must not mutate the shared list."""
        shared = ["main", "release_26_5"]
        repo = {"name": "test", "default_branch": "develop"}
        resolve_repo_branches(repo, shared_branches=shared)
        assert shared == ["main", "release_26_5"]


# ---------------------------------------------------------------------------
# 3. load_client_config — full config loading tests
# ---------------------------------------------------------------------------

SAMPLE_CONFIG = textwrap.dedent("""\
    client_name: testclient
    display_name: "Test Client"

    shared_branches:
      - main
      - release_26_5
      - release_26_6

    repos:
      - name: repo-alpha
        path: "/fake/repo-alpha"
        type: cicd
        default_branch: main
        description: "Alpha repo"

      - name: repo-beta
        path: "/fake/repo-beta"
        type: infrastructure
        default_branch: develop
        description: "Beta repo with develop default"

      - name: repo-gamma
        path: "/fake/repo-gamma"
        type: mixed
        branches:
          - main
        description: "Gamma repo with explicit branches"

      - name: repo-delta
        path: "/fake/repo-delta"
        type: config
        description: "Delta repo - no default_branch, no explicit branches"

    default_branch: main
""")


@pytest.fixture
def tmp_client(tmp_path):
    """Create a temporary client with repos.yaml."""
    client_dir = tmp_path / "clients" / "testclient"
    client_dir.mkdir(parents=True)
    (client_dir / "repos.yaml").write_text(SAMPLE_CONFIG, encoding="utf-8")
    return tmp_path


class TestLoadClientConfig:
    def test_loads_all_repos(self, tmp_client):
        config = load_client_config("testclient", project_root=tmp_client)
        repos = config["repos"]
        assert len(repos) == 4

    def test_shared_branches_resolved_for_non_explicit(self, tmp_client):
        config = load_client_config("testclient", project_root=tmp_client)
        repos = {r["name"]: r for r in config["repos"]}

        # repo-alpha: no explicit branches, has default_branch=main
        # shared = [main, release_26_5, release_26_6], no replacement needed
        assert repos["repo-alpha"]["branches"] == ["main", "release_26_5", "release_26_6"]

        # repo-beta: no explicit branches, has default_branch=develop
        # replaces 'main' with 'develop' in shared list
        assert repos["repo-beta"]["branches"] == ["develop", "release_26_5", "release_26_6"]

    def test_explicit_branches_preserved(self, tmp_client):
        config = load_client_config("testclient", project_root=tmp_client)
        repos = {r["name"]: r for r in config["repos"]}
        assert repos["repo-gamma"]["branches"] == ["main"]

    def test_no_default_branch_inherits_shared_unchanged(self, tmp_client):
        config = load_client_config("testclient", project_root=tmp_client)
        repos = {r["name"]: r for r in config["repos"]}
        # repo-delta: no default_branch, no explicit branches → pure shared
        assert repos["repo-delta"]["branches"] == ["main", "release_26_5", "release_26_6"]

    def test_resolve_default_branch_per_repo(self, tmp_client):
        config = load_client_config("testclient", project_root=tmp_client)
        repos = {r["name"]: r for r in config["repos"]}

        assert resolve_default_branch(repos["repo-alpha"], "main") == "main"
        assert resolve_default_branch(repos["repo-beta"], "main") == "develop"
        assert resolve_default_branch(repos["repo-gamma"], "main") == "main"
        # repo-delta: no explicit default_branch → first branch (main from shared)
        assert resolve_default_branch(repos["repo-delta"], "main") == "main"

    def test_global_default_from_config(self, tmp_client):
        config = load_client_config("testclient", project_root=tmp_client)
        assert config.get("default_branch") == "main"

    def test_file_not_found_raises(self, tmp_path):
        with pytest.raises(FileNotFoundError):
            load_client_config("nonexistent", project_root=tmp_path)


class TestLoadClientRepos:
    def test_returns_repos_list(self, tmp_client):
        repos = load_client_repos("testclient", project_root=tmp_client)
        assert len(repos) == 4
        assert all("branches" in r for r in repos)


# ---------------------------------------------------------------------------
# 4. Backward-compatibility regression test
# ---------------------------------------------------------------------------

DFIN_LIKE_CONFIG = textwrap.dedent("""\
    client_name: dfin
    display_name: "DFIN"

    shared_branches:
      - main
      - release_26_4
      - release_26_5
      - release_26_6
      - release_26_7

    repos:
      - name: dfin-harness-pipelines
        path: "/fake/dfin-harness-pipelines"
        type: cicd
        default_branch: main
        description: "Harness pipelines"

      - name: Eastwood-terraform
        path: "/fake/Eastwood-terraform"
        type: infrastructure
        default_branch: main
        description: "Terraform"

      - name: Global-SRE-Management-Tools
        path: "/fake/Global-SRE-Tools"
        type: cicd
        default_branch: main
        branches:
          - main
        description: "SRE tools"

      - name: Global-SRE-Monitoring
        path: "/fake/Global-SRE-Monitoring"
        type: monitoring
        default_branch: main
        branches:
          - main
        description: "Monitoring"

      - name: Sledgehammer-dfin-sh-settings
        path: "/fake/sh-settings"
        type: config
        default_branch: develop
        description: "Settings"

      - name: newAd_Artifacts
        path: "/fake/newAd_Artifacts"
        type: mixed
        default_branch: main
        description: "Artifacts"

    default_branch: main
""")


class TestDfinBackwardCompatibility:
    """Regression test: DFIN repos resolve to the SAME branches as before."""

    @pytest.fixture
    def dfin_client(self, tmp_path):
        client_dir = tmp_path / "clients" / "dfin"
        client_dir.mkdir(parents=True)
        (client_dir / "repos.yaml").write_text(DFIN_LIKE_CONFIG, encoding="utf-8")
        return tmp_path

    def test_shared_repos_get_full_shared_list(self, dfin_client):
        config = load_client_config("dfin", project_root=dfin_client)
        repos = {r["name"]: r for r in config["repos"]}

        expected_shared = ["main", "release_26_4", "release_26_5", "release_26_6", "release_26_7"]
        assert repos["dfin-harness-pipelines"]["branches"] == expected_shared
        assert repos["Eastwood-terraform"]["branches"] == expected_shared
        assert repos["newAd_Artifacts"]["branches"] == expected_shared

    def test_settings_repo_replaces_main_with_develop(self, dfin_client):
        config = load_client_config("dfin", project_root=dfin_client)
        repos = {r["name"]: r for r in config["repos"]}
        assert repos["Sledgehammer-dfin-sh-settings"]["branches"] == [
            "develop", "release_26_4", "release_26_5", "release_26_6", "release_26_7"
        ]

    def test_explicit_branches_repos_unchanged(self, dfin_client):
        config = load_client_config("dfin", project_root=dfin_client)
        repos = {r["name"]: r for r in config["repos"]}
        assert repos["Global-SRE-Management-Tools"]["branches"] == ["main"]
        assert repos["Global-SRE-Monitoring"]["branches"] == ["main"]

    def test_default_branch_resolution_matches_baseline(self, dfin_client):
        """Every DFIN repo resolves to the same default as before the change."""
        config = load_client_config("dfin", project_root=dfin_client)
        global_default = config.get("default_branch", "main")
        repos = {r["name"]: r for r in config["repos"]}

        # Baseline from pre-change analysis:
        expected = {
            "dfin-harness-pipelines": "main",
            "Eastwood-terraform": "main",
            "Global-SRE-Management-Tools": "main",
            "Global-SRE-Monitoring": "main",
            "Sledgehammer-dfin-sh-settings": "develop",
            "newAd_Artifacts": "main",
        }

        for name, expected_branch in expected.items():
            resolved = resolve_default_branch(repos[name], global_default)
            assert resolved == expected_branch, (
                f"{name}: expected '{expected_branch}', got '{resolved}'"
            )


# ---------------------------------------------------------------------------
# 5. Regression: repos.yaml WITHOUT default_branch resolves same as before
# ---------------------------------------------------------------------------

LEGACY_CONFIG = textwrap.dedent("""\
    client_name: legacy
    display_name: "Legacy"

    shared_branches:
      - main
      - release_26_5

    repos:
      - name: some-repo
        path: "/fake/some-repo"
        type: cicd
        description: "No default_branch key at all"

    default_branch: main
""")


class TestLegacyNoDefaultBranch:
    """Repos without default_branch resolve identically to pre-change behavior."""

    @pytest.fixture
    def legacy_client(self, tmp_path):
        client_dir = tmp_path / "clients" / "legacy"
        client_dir.mkdir(parents=True)
        (client_dir / "repos.yaml").write_text(LEGACY_CONFIG, encoding="utf-8")
        return tmp_path

    def test_branches_resolved_from_shared(self, legacy_client):
        config = load_client_config("legacy", project_root=legacy_client)
        repos = config["repos"]
        assert repos[0]["branches"] == ["main", "release_26_5"]

    def test_default_branch_is_first_branch(self, legacy_client):
        config = load_client_config("legacy", project_root=legacy_client)
        global_default = config.get("default_branch", "main")
        resolved = resolve_default_branch(config["repos"][0], global_default)
        assert resolved == "main"

    def test_no_default_branch_no_shared_fallback(self, tmp_path):
        """Without shared_branches and without default_branch, fallback is ['main']."""
        config_text = textwrap.dedent("""\
            client_name: bare
            repos:
              - name: bare-repo
                path: "/fake/bare"
                type: cicd
        """)
        client_dir = tmp_path / "clients" / "bare"
        client_dir.mkdir(parents=True)
        (client_dir / "repos.yaml").write_text(config_text, encoding="utf-8")

        config = load_client_config("bare", project_root=tmp_path)
        assert config["repos"][0]["branches"] == ["main"]
        assert resolve_default_branch(config["repos"][0]) == "main"


# ---------------------------------------------------------------------------
# 6. rotate_branches preserves default_branch keys
# ---------------------------------------------------------------------------

ROTATE_YAML = textwrap.dedent("""\
    client_name: dfin
    display_name: "DFIN"

    shared_branches:
      - main
      - release_26_4
      - release_26_5
      - release_26_6

    repos:
      - name: dfin-harness-pipelines
        path: "/fake/dfin-harness-pipelines"
        type: cicd
        default_branch: main
        description: "Harness pipelines"

      - name: sh-settings
        path: "/fake/sh-settings"
        type: config
        default_branch: develop
        description: "Settings"

      - name: Global-SRE-Tools
        path: "/fake/Global-SRE-Tools"
        type: cicd
        default_branch: main
        branches:
          - main
        description: "SRE tools"

    default_branch: main
""")


class TestRotateBranchesPreservesDefaultBranch:
    """Verify rotate_branches.py does not alter default_branch keys."""

    @pytest.fixture
    def rotate_client(self, tmp_path):
        client_dir = tmp_path / "clients" / "dfin"
        client_dir.mkdir(parents=True)
        config_path = client_dir / "repos.yaml"
        config_path.write_text(ROTATE_YAML, encoding="utf-8")
        # Create memory dir for cleanup
        mem = tmp_path / "memory" / "dfin"
        mem.mkdir(parents=True)
        return tmp_path

    def test_update_shared_branches_preserves_default_branch(self, rotate_client):
        from scripts.rotate_branches import update_shared_branches_yaml

        config_path = rotate_client / "clients" / "dfin" / "repos.yaml"
        new_shared = ["main", "release_26_5", "release_26_6", "release_26_7"]

        update_shared_branches_yaml(config_path, new_shared)

        text = config_path.read_text(encoding="utf-8")
        # Verify default_branch keys are preserved
        assert "default_branch: main" in text
        assert "default_branch: develop" in text
        # Verify new shared branches are there
        assert "release_26_7" in text
        # Verify old branch removed
        assert "release_26_4" not in text

    def test_full_rotation_preserves_default_branch(self, rotate_client):
        from unittest.mock import patch, MagicMock
        from scripts.rotate_branches import rotate

        remote_branches = ["release_26_5", "release_26_6", "release_26_7"]
        ls_output = "\n".join(
            f"abc123\trefs/heads/{b}" for b in remote_branches + ["main"]
        )

        with patch("scripts.rotate_branches.subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0, stdout=ls_output)
            code = rotate("dfin", keep=3, project_root=rotate_client)

        assert code == 0
        text = (rotate_client / "clients" / "dfin" / "repos.yaml").read_text()
        # Both default_branch values must survive rotation
        assert "default_branch: main" in text
        assert "default_branch: develop" in text
        # shared_branches updated
        assert "release_26_7" in text
