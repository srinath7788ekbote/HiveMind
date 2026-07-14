"""Tests for scripts/reset_branch_collections.py and chunks-only crawl mode."""

import json
import sys
import types
from pathlib import Path

import pytest

from scripts.reset_branch_collections import (
    reset_collection,
    resolve_non_default_collections,
    run_reset,
)
from scripts.populate_chromadb import _lock_path


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


GAIL_LIKE_YAML = """\
client_name: c1
repos:
  - name: services
    default_branch: develop
    branches:
      - develop
      - release_26_6
      - release_26_7
  - name: tools
    default_branch: main
    branches:
      - main
default_branch: develop
"""


@pytest.fixture
def project(tmp_path):
    client_dir = tmp_path / "clients" / "c1"
    client_dir.mkdir(parents=True)
    (client_dir / "repos.yaml").write_text(GAIL_LIKE_YAML, encoding="utf-8")
    vectors = tmp_path / "memory" / "c1" / "vectors"
    vectors.mkdir(parents=True)
    return tmp_path


def _seed_collection_files(root: Path, name: str):
    mem = root / "memory" / "c1"
    (mem / "vectors" / f"{name}.json").write_text("[]", encoding="utf-8")
    (mem / f"embed_state_{name}.json").write_text("{}", encoding="utf-8")


class FakeDB:
    def __init__(self):
        self.deleted = []

    def delete_collection(self, name):
        if name == "missing_collection":
            raise ValueError("does not exist")
        self.deleted.append(name)


# ---------------------------------------------------------------------------
# 1. Non-default collection resolution
# ---------------------------------------------------------------------------


class TestResolveNonDefault:

    def test_resolves_release_branches_only(self, project):
        result = resolve_non_default_collections("c1", project)
        assert result == ["services_release_26_6", "services_release_26_7"]

    def test_default_collections_never_included(self, project):
        result = resolve_non_default_collections("c1", project)
        assert "services_develop" not in result
        assert "tools_main" not in result


# ---------------------------------------------------------------------------
# 2. reset_collection deletes all three artifacts
# ---------------------------------------------------------------------------


class TestResetCollection:

    def test_deletes_json_state_and_chroma(self, project):
        _seed_collection_files(project, "services_release_26_6")
        db = FakeDB()

        deleted = reset_collection("c1", "services_release_26_6", project, db)

        assert deleted == {"json": True, "state": True, "chroma": True,
                           "manifest": False, "hti": False}
        assert not (project / "memory" / "c1" / "vectors" / "services_release_26_6.json").exists()
        assert not (project / "memory" / "c1" / "embed_state_services_release_26_6.json").exists()
        assert db.deleted == ["services_release_26_6"]

    def test_missing_artifacts_reported_false(self, project):
        deleted = reset_collection("c1", "missing_collection", project, FakeDB())
        assert deleted == {"json": False, "state": False, "chroma": False,
                           "manifest": False, "hti": False}

    def test_no_db_skips_chroma(self, project):
        _seed_collection_files(project, "services_release_26_6")
        deleted = reset_collection("c1", "services_release_26_6", project, db=None)
        assert deleted == {"json": True, "state": True, "chroma": False,
                           "manifest": False, "hti": False}

    def test_hti_rows_purged_for_repo_branch(self, project):
        """HTI skeletons + nodes for the reset branch are deleted; other branches kept."""
        from hivemind_mcp.hti.utils import get_hti_connection

        conn = get_hti_connection("c1", project)
        for branch in ("develop", "release_26_6"):
            sid = f"c1:services:{branch}:app.yaml"
            conn.execute(
                "INSERT INTO hti_skeletons (id, client, repo, branch, file_path, "
                "file_type, skeleton_json, node_count, mtime_epoch) "
                "VALUES (?, 'c1', 'services', ?, 'app.yaml', 'yaml', '{}', 1, 1)",
                (sid, branch),
            )
            conn.execute(
                "INSERT INTO hti_nodes (id, skeleton_id, node_path, depth, content_json) "
                "VALUES (?, ?, 'root', 0, '{}')",
                (f"{sid}:root", sid),
            )
        conn.commit()
        conn.close()

        deleted = reset_collection("c1", "services_release_26_6", project,
                                   db=None, repo="services", branch="release_26_6")
        assert deleted["hti"] is True

        conn = get_hti_connection("c1", project)
        rows = conn.execute(
            "SELECT branch FROM hti_skeletons ORDER BY branch").fetchall()
        node_count = conn.execute("SELECT COUNT(*) FROM hti_nodes").fetchone()[0]
        conn.close()
        assert [r[0] for r in rows] == ["develop"]
        assert node_count == 1


# ---------------------------------------------------------------------------
# 3. run_reset: dry-run default, --yes deletes, lock respected
# ---------------------------------------------------------------------------


class TestRunReset:

    def _fake_chromadb(self, monkeypatch):
        db = FakeDB()
        fake = types.ModuleType("chromadb")
        fake.PersistentClient = lambda path: db
        monkeypatch.setitem(sys.modules, "chromadb", fake)
        return db

    def test_dry_run_deletes_nothing(self, project, monkeypatch, capsys):
        self._fake_chromadb(monkeypatch)
        _seed_collection_files(project, "services_release_26_6")

        summary = run_reset("c1", ["services_release_26_6"], yes=False,
                            project_root=project)

        assert summary["reset"] == []
        assert summary["planned"] == ["services_release_26_6"]
        assert (project / "memory" / "c1" / "vectors" / "services_release_26_6.json").exists()
        assert "DRY RUN" in capsys.readouterr().out

    def test_yes_deletes_everything(self, project, monkeypatch):
        db = self._fake_chromadb(monkeypatch)
        _seed_collection_files(project, "services_release_26_6")
        _seed_collection_files(project, "services_release_26_7")

        summary = run_reset(
            "c1", ["services_release_26_6", "services_release_26_7"],
            yes=True, project_root=project,
        )

        assert summary["reset"] == ["services_release_26_6", "services_release_26_7"]
        assert sorted(db.deleted) == ["services_release_26_6", "services_release_26_7"]
        vectors = project / "memory" / "c1" / "vectors"
        assert not (vectors / "services_release_26_6.json").exists()
        assert not (vectors / "services_release_26_7.json").exists()

    def test_lock_held_aborts(self, project, monkeypatch, capsys):
        self._fake_chromadb(monkeypatch)
        _seed_collection_files(project, "services_release_26_6")
        lock = _lock_path("c1", project)
        lock.parent.mkdir(parents=True, exist_ok=True)
        lock.write_text("999999", encoding="utf-8")
        monkeypatch.setattr("psutil.pid_exists", lambda pid: True)

        summary = run_reset("c1", ["services_release_26_6"], yes=True,
                            project_root=project)

        assert summary.get("skipped_lock") is True
        assert summary["reset"] == []
        assert (project / "memory" / "c1" / "vectors" / "services_release_26_6.json").exists()

    def test_lock_released_after_reset(self, project, monkeypatch):
        self._fake_chromadb(monkeypatch)
        _seed_collection_files(project, "services_release_26_6")
        run_reset("c1", ["services_release_26_6"], yes=True, project_root=project)
        assert not _lock_path("c1", project).exists()

    def test_empty_collection_list(self, project):
        summary = run_reset("c1", [], yes=True, project_root=project)
        assert summary["reset"] == []


# ---------------------------------------------------------------------------
# 4. Chunks-only embedding mode (embed_repo skip_embed)
# ---------------------------------------------------------------------------


class TestChunksOnlyMode:

    def test_skip_embed_writes_json_not_chromadb(self, tmp_path):
        from ingest.embed_chunks import embed_repo

        repo = tmp_path / "repo"
        repo.mkdir()
        (repo / "app.yaml").write_text("service:\n  name: test\n", encoding="utf-8")
        mem = tmp_path / "memory"

        result = embed_repo(
            repo_path=str(repo),
            memory_dir=str(mem),
            branch="release_1",
            collection_name="repo_release_1",
            skip_embed=True,
        )

        assert result["skip_embed"] is True
        assert result["chunk_count"] > 0
        json_file = mem / "vectors" / "repo_release_1.json"
        assert json_file.exists()
        chunks = json.loads(json_file.read_text(encoding="utf-8"))
        assert len(chunks) == result["chunk_count"]
        assert chunks[0]["metadata"]["branch"] == "release_1"
        # No ChromaDB store was created
        assert not (mem / "vectors" / "chroma.sqlite3").exists()
        # Embed state saved so the next sync stays incremental
        assert (mem / "embed_state_repo_release_1.json").exists()

    def test_skip_embed_respects_mtime_state(self, tmp_path):
        from ingest.embed_chunks import embed_repo

        repo = tmp_path / "repo"
        repo.mkdir()
        (repo / "app.yaml").write_text("key: value\n", encoding="utf-8")
        mem = tmp_path / "memory"

        r1 = embed_repo(repo_path=str(repo), memory_dir=str(mem),
                        branch="main", collection_name="repo_main",
                        skip_embed=True)
        r2 = embed_repo(repo_path=str(repo), memory_dir=str(mem),
                        branch="main", collection_name="repo_main",
                        skip_embed=True)

        assert r1["chunk_count"] > 0
        assert r2["chunk_count"] == 0
        assert r2["skipped_files"] > 0

    def test_crawl_passes_chunks_only_to_embed(self, tmp_path, monkeypatch):
        import ingest.crawl_repos as crawl_repos

        monkeypatch.setattr(crawl_repos, "PROJECT_ROOT", tmp_path)
        captured = {}

        def fake_embed(repo_path, memory_dir, branch="default",
                       collection_name=None, verbose=False, skip_embed=False,
                       **kwargs):
            captured[branch] = skip_embed
            return {"chunk_count": 0, "file_count": 0, "skipped_files": 0}

        monkeypatch.setattr(crawl_repos, "embed_repo", fake_embed)
        monkeypatch.setattr(crawl_repos, "extract_relationships", lambda *a, **k: [])
        monkeypatch.setattr(crawl_repos, "save_to_graph_db", lambda e, p: None)
        monkeypatch.setattr(crawl_repos, "build_profile", lambda **k: {})

        repo = tmp_path / "repo"
        repo.mkdir()
        (repo / "app.yaml").write_text("a: 1\n", encoding="utf-8")
        config = tmp_path / "repos.yaml"
        repo_posix = str(repo).replace("\\", "/")
        config.write_text(
            f"client_name: c1\nrepos:\n  - name: repo\n    path: \"{repo_posix}\"\n"
            f"    branches:\n      - default\n",
            encoding="utf-8",
        )

        crawl_repos.crawl(client="c1", config_path=str(config), chunks_only=True)
        assert captured == {"default": True}
