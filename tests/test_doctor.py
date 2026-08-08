"""
Unit Tests — Health dashboard (scripts/doctor.py)

client_report() is exercised against a synthetic client; the scheduled-
task and benchmark helpers are tested with patched externals so the
suite stays fast and Windows-agnostic.
"""

import json
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import scripts.doctor as doctor_mod
import scripts.gc_memory as gc_mod
from scripts.doctor import (
    _embedding_gaps,
    _sqlite_stats,
    _sync_ages,
    benchmark_status,
    client_report,
)


class _TempClient(unittest.TestCase):
    CLIENT = "docclient"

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
            "    branches: [main]\n",
            encoding="utf-8",
        )
        self.mem = self.root / "memory" / self.CLIENT
        self.vec = self.mem / "vectors"
        self.vec.mkdir(parents=True)

        for mod in (doctor_mod, gc_mod):
            p = patch.object(mod, "PROJECT_ROOT", self.root)
            p.start()
            self.addCleanup(p.stop)

    def _write_chroma_db(self):
        db = self.vec / "chroma.sqlite3"
        con = sqlite3.connect(str(db))
        con.execute("CREATE TABLE collections (id TEXT, name TEXT)")
        con.execute("CREATE TABLE segments (id TEXT)")
        con.commit()
        con.close()
        return db


class TestSqliteStats(_TempClient):
    def test_stats_shape(self):
        db = self._write_chroma_db()
        stats = _sqlite_stats(db)
        self.assertIsNotNone(stats)
        self.assertGreater(stats["size"], 0)
        self.assertGreaterEqual(stats["bloat_pct"], 0.0)

    def test_missing_db_none(self):
        self.assertIsNone(_sqlite_stats(self.vec / "nope.sqlite3"))


class TestSyncAges(_TempClient):
    def test_parses_and_sorts_oldest_first(self):
        now = datetime.now()
        state = {
            "repo-a/main": {"commit": "abc",
                            "synced_at": now.strftime("%Y-%m-%d %H:%M")},
            "repo-a/old": {"commit": "def",
                           "synced_at": (now - timedelta(days=10))
                           .strftime("%Y-%m-%d %H:%M")},
            "repo-a/bad": {"commit": "ghi", "synced_at": "not-a-date"},
        }
        (self.mem / "sync_state.json").write_text(
            json.dumps(state), encoding="utf-8")
        ages = _sync_ages(self.mem)
        self.assertEqual(len(ages), 2)  # bad entry skipped
        self.assertEqual(ages[0][0], "repo-a/old")
        self.assertGreater(ages[0][1], 9)

    def test_no_state_file(self):
        self.assertEqual(_sync_ages(self.mem), [])


class TestClientReport(_TempClient):
    def test_healthy_client_no_warnings(self):
        self._write_chroma_db()
        now = datetime.now()
        (self.mem / "sync_state.json").write_text(json.dumps({
            "repo-a/main": {"commit": "abc",
                            "synced_at": now.strftime("%Y-%m-%d %H:%M")},
        }), encoding="utf-8")
        (self.vec / "bm25_fts.sqlite3").write_bytes(b"stub")

        report = client_report(self.CLIENT)
        self.assertEqual(report["warnings"], [])
        self.assertTrue(any("disk:" in line for line in report["lines"]))
        self.assertTrue(any("sync:" in line for line in report["lines"]))

    def test_stale_sync_warns(self):
        self._write_chroma_db()
        old = datetime.now() - timedelta(days=20)
        (self.mem / "sync_state.json").write_text(json.dumps({
            "repo-a/main": {"commit": "abc",
                            "synced_at": old.strftime("%Y-%m-%d %H:%M")},
        }), encoding="utf-8")
        (self.vec / "bm25_fts.sqlite3").write_bytes(b"stub")

        report = client_report(self.CLIENT)
        self.assertTrue(any("not synced" in w for w in report["warnings"]))

    def test_missing_bm25_warns(self):
        self._write_chroma_db()
        report = client_report(self.CLIENT)
        self.assertTrue(any("BM25 FTS" in w for w in report["warnings"]))

    def test_missing_client_dir(self):
        report = client_report("no_such_client")
        self.assertTrue(report["warnings"])


class _FakeCollection:
    def __init__(self, name):
        self.name = name


class _FakeChromaClient:
    def __init__(self, collection_names):
        self._names = collection_names

    def list_collections(self):
        return [_FakeCollection(n) for n in self._names]


class TestEmbeddingGaps(_TempClient):
    """Regression coverage for the 'chunks extracted but never embedded'
    class of bug found via populate_chromadb.py --verify (a collection
    that sync_state.json expects has no ChromaDB collection at all)."""

    def _write_sync_state(self, keys):
        now = datetime.now().strftime("%Y-%m-%d %H:%M")
        state = {k: {"commit": "abc", "synced_at": now} for k in keys}
        (self.mem / "sync_state.json").write_text(json.dumps(state), encoding="utf-8")

    def test_no_gaps_when_all_collections_exist(self):
        self._write_sync_state(["repo-a/main"])
        with patch("chromadb.PersistentClient",
                    return_value=_FakeChromaClient(["repo-a_main"])):
            self.assertEqual(_embedding_gaps(self.CLIENT, self.mem), [])

    def test_flags_entirely_missing_collection(self):
        self._write_sync_state(["repo-a/main", "repo-a/release_26_10"])
        with patch("chromadb.PersistentClient",
                    return_value=_FakeChromaClient(["repo-a_main"])):
            gaps = _embedding_gaps(self.CLIENT, self.mem)
        self.assertEqual(gaps, ["repo-a_release_26_10"])

    def test_zero_own_chunks_overlay_is_not_a_gap(self):
        """A branch overlay collection can legitimately exist with 0 own
        chunks (byte-identical to its base branch) -- presence in
        list_collections() is what matters, not chunk count."""
        self._write_sync_state(["repo-a/main", "repo-a/release_26_7"])
        with patch("chromadb.PersistentClient",
                    return_value=_FakeChromaClient(["repo-a_main", "repo-a_release_26_7"])):
            self.assertEqual(_embedding_gaps(self.CLIENT, self.mem), [])

    def test_no_sync_state_returns_empty(self):
        self.assertEqual(_embedding_gaps(self.CLIENT, self.mem), [])

    def test_chromadb_error_returns_empty_gracefully(self):
        self._write_sync_state(["repo-a/main"])
        with patch("chromadb.PersistentClient", side_effect=RuntimeError("boom")):
            self.assertEqual(_embedding_gaps(self.CLIENT, self.mem), [])

    def test_client_report_warns_on_gap(self):
        self._write_chroma_db()
        self._write_sync_state(["repo-a/main", "repo-a/release_26_10"])
        (self.vec / "bm25_fts.sqlite3").write_bytes(b"stub")
        with patch("chromadb.PersistentClient",
                    return_value=_FakeChromaClient(["repo-a_main"])):
            report = client_report(self.CLIENT)
        self.assertTrue(any("NO ChromaDB collection" in w for w in report["warnings"]))


class TestBenchmarkStatus(_TempClient):
    def test_missing_results(self):
        self.assertIsNone(benchmark_status())

    def test_total_row_extracted(self):
        bench = self.root / "benchmarks"
        bench.mkdir()
        (bench / "results.md").write_text(
            "| Category | Score | Max | Accuracy | Target |\n"
            "| **TOTAL** | **61** | **90** | **68%** | ~75% |\n",
            encoding="utf-8",
        )
        status = benchmark_status()
        self.assertIn("61/90", status)
        self.assertIn("68%", status)


class TestNightlyTaskStatus(unittest.TestCase):
    def test_non_windows_reports_unavailable(self):
        with patch.object(doctor_mod.os, "name", "posix"):
            status = doctor_mod.nightly_task_status()
        self.assertFalse(status["available"])

    def test_query_failure_tolerated(self):
        with patch.object(doctor_mod.subprocess, "run",
                          side_effect=OSError("no powershell")):
            status = doctor_mod.nightly_task_status()
        self.assertFalse(status["available"])


if __name__ == "__main__":
    unittest.main()
