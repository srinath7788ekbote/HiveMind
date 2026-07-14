"""
Unit Tests — Memory GC (scripts/gc_memory.py)

Covers the stale-collection / stale-chunk-file detection added for
automated nightly cleanup, investigation aging with compressed archive,
and the populate-lock safety guard.
"""

import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import scripts.gc_memory as gc_mod
from scripts.gc_memory import (
    _populate_lock_live,
    find_old_investigations,
    find_stale_chunk_files,
    find_stale_collections,
    gc_old_investigations,
    gc_stale_collections,
)

OLD = time.time() - 30 * 86400  # well past the 48h recency guard


def _age(path: Path, ts: float = OLD):
    os.utime(path, (ts, ts))


class _TempClient(unittest.TestCase):
    """Temp project root with clients/<c>/repos.yaml + memory/<c>/vectors."""

    CLIENT = "gcclient"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

        cfg_dir = self.root / "clients" / self.CLIENT
        cfg_dir.mkdir(parents=True)
        (cfg_dir / "repos.yaml").write_text(
            "repos:\n"
            "  - name: repo-a\n"
            "    local_path: C:/fake/repo-a\n"
            "    branches: [main, release_2]\n",
            encoding="utf-8",
        )

        self.mem = self.root / "memory" / self.CLIENT
        self.vec = self.mem / "vectors"
        self.vec.mkdir(parents=True)

        # Patch PROJECT_ROOT in gc module (detection helpers pass it on
        # to populate_chromadb/_load_repos themselves).
        p = patch.object(gc_mod, "PROJECT_ROOT", self.root)
        p.start()
        self.addCleanup(p.stop)

    def _write_chroma_db(self, collections):
        db = self.vec / "chroma.sqlite3"
        con = sqlite3.connect(str(db))
        con.execute("CREATE TABLE collections (id TEXT, name TEXT)")
        con.execute("CREATE TABLE segments (id TEXT)")
        con.executemany(
            "INSERT INTO collections VALUES (?, ?)",
            [(str(i), n) for i, n in enumerate(collections)],
        )
        con.commit()
        con.close()
        return db


class TestFindStaleCollections(_TempClient):
    """Detection rules: configured-repo prefix + branch not in repos.yaml."""

    def test_detects_stale_and_staging(self):
        self._write_chroma_db([
            "repo-a_main",              # valid
            "repo-a_release_2",         # valid
            "repo-a_release_1",         # stale branch
            "repo-a_main__staging",     # aborted populate leftover
            "investigations",           # special, never touched
            "other-repo_main",          # repo not configured — left alone
        ])
        stale, staging = find_stale_collections(self.CLIENT, self.mem)
        self.assertEqual(stale, ["repo-a_release_1"])
        self.assertEqual(staging, ["repo-a_main__staging"])

    def test_no_db_returns_empty(self):
        stale, staging = find_stale_collections(self.CLIENT, self.mem)
        self.assertEqual((stale, staging), ([], []))

    def test_unreadable_config_prunes_nothing(self):
        self._write_chroma_db(["repo-a_release_1"])
        (self.root / "clients" / self.CLIENT / "repos.yaml").unlink()
        stale, staging = find_stale_collections(self.CLIENT, self.mem)
        self.assertEqual((stale, staging), ([], []))


class TestGcStaleCollections(_TempClient):
    """Apply/dry-run behavior + populate-lock guard."""

    def test_dry_run_deletes_nothing(self):
        self._write_chroma_db(["repo-a_main", "repo-a_release_1"])
        mock_chroma = MagicMock()
        with patch.dict(sys.modules, {"chromadb": mock_chroma}):
            gc_stale_collections(self.CLIENT, self.mem, apply=False)
        mock_chroma.PersistentClient.assert_not_called()

    def test_apply_deletes_stale_only(self):
        self._write_chroma_db([
            "repo-a_main", "repo-a_release_1", "repo-a_main__staging",
            "investigations",
        ])
        mock_db = MagicMock()
        mock_chroma = MagicMock()
        mock_chroma.PersistentClient.return_value = mock_db
        with patch.dict(sys.modules, {"chromadb": mock_chroma}):
            gc_stale_collections(self.CLIENT, self.mem, apply=True)
        deleted = [c.args[0] for c in mock_db.delete_collection.call_args_list]
        self.assertEqual(sorted(deleted),
                         ["repo-a_main__staging", "repo-a_release_1"])

    def test_live_populate_lock_skips(self):
        self._write_chroma_db(["repo-a_release_1"])
        (self.mem / "populate_chromadb.lock").write_text(
            str(os.getpid()), encoding="utf-8")
        mock_chroma = MagicMock()
        with patch.dict(sys.modules, {"chromadb": mock_chroma}):
            gc_stale_collections(self.CLIENT, self.mem, apply=True)
        mock_chroma.PersistentClient.assert_not_called()


class TestPopulateLockLive(_TempClient):
    def test_no_lock(self):
        self.assertFalse(_populate_lock_live(self.mem))

    def test_live_pid(self):
        (self.mem / "populate_chromadb.lock").write_text(
            str(os.getpid()), encoding="utf-8")
        self.assertTrue(_populate_lock_live(self.mem))

    def test_dead_pid(self):
        (self.mem / "populate_chromadb.lock").write_text("12345", encoding="utf-8")
        with patch("psutil.pid_exists", return_value=False):
            self.assertFalse(_populate_lock_live(self.mem))

    def test_garbage_lock_is_not_live(self):
        (self.mem / "populate_chromadb.lock").write_text("not-a-pid", encoding="utf-8")
        self.assertFalse(_populate_lock_live(self.mem))


class TestFindStaleChunkFiles(_TempClient):
    def test_detects_stale_json_and_manifest(self):
        keep_valid = self.vec / "repo-a_main.json"
        stale_json = self.vec / "repo-a_release_1.json"
        stale_manifest = self.vec / "repo-a_release_1.manifest.json"
        unrelated = self.vec / "other-repo_main.json"
        fresh_stale = self.vec / "repo-a_release_0.json"
        for f in (keep_valid, stale_json, stale_manifest, unrelated, fresh_stale):
            f.write_text("[]", encoding="utf-8")
        _age(keep_valid)
        _age(stale_json)
        _age(stale_manifest)
        _age(unrelated)
        # fresh_stale keeps its just-created mtime -> recency guard keeps it

        stale = find_stale_chunk_files(self.CLIENT, self.mem)
        names = sorted(f.name for f in stale)
        self.assertEqual(names,
                         ["repo-a_release_1.json", "repo-a_release_1.manifest.json"])


class TestInvestigationAging(_TempClient):
    def _write_investigation(self, inv_id: str, age_days: int):
        inv_dir = self.mem / "investigations"
        inv_dir.mkdir(exist_ok=True)
        ts = (datetime.now(timezone.utc) - timedelta(days=age_days)).isoformat()
        path = inv_dir / f"{inv_id}.json"
        path.write_text(json.dumps({
            "id": inv_id, "timestamp": ts,
            "root_cause_summary": "x", "resolution": "y",
        }), encoding="utf-8")
        return path

    def test_find_old_by_timestamp_field(self):
        self._write_investigation("old1", 200)
        self._write_investigation("recent1", 10)
        old = find_old_investigations(self.mem, 180)
        self.assertEqual([f.stem for f, _ in old], ["old1"])

    def test_zero_days_disables(self):
        self._write_investigation("old1", 400)
        self.assertEqual(find_old_investigations(self.mem, 0), [])

    def test_dry_run_keeps_files(self):
        p = self._write_investigation("old1", 200)
        gc_old_investigations(self.CLIENT, self.mem, apply=False, max_age_days=180)
        self.assertTrue(p.exists())
        self.assertFalse((self.mem / "investigations" / "archive.zip").exists())

    def test_apply_archives_and_deletes(self):
        old_path = self._write_investigation("old1", 200)
        keep_path = self._write_investigation("recent1", 10)
        gc_old_investigations(self.CLIENT, self.mem, apply=True, max_age_days=180)

        self.assertFalse(old_path.exists())
        self.assertTrue(keep_path.exists())
        archive = self.mem / "investigations" / "archive.zip"
        self.assertTrue(archive.exists())
        with zipfile.ZipFile(archive) as zf:
            self.assertIn("old1.json", zf.namelist())
            data = json.loads(zf.read("old1.json"))
            self.assertEqual(data["id"], "old1")

    def test_apply_appends_to_existing_archive(self):
        self._write_investigation("old1", 200)
        gc_old_investigations(self.CLIENT, self.mem, apply=True, max_age_days=180)
        self._write_investigation("old2", 190)
        gc_old_investigations(self.CLIENT, self.mem, apply=True, max_age_days=180)
        archive = self.mem / "investigations" / "archive.zip"
        with zipfile.ZipFile(archive) as zf:
            self.assertEqual(sorted(zf.namelist()), ["old1.json", "old2.json"])


if __name__ == "__main__":
    unittest.main()
