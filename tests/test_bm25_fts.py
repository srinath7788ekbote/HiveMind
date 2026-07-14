"""
Unit tests — persisted BM25 FTS5 index (ingest/bm25_fts.py)

Covers index build, incremental refresh, branch/type filters, ranking
sanity, deleted-source cleanup, tokenizer parity with query_memory, and
the query_memory Phase 2 integration (FTS primary, in-RAM fallback).
"""

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from ingest.bm25_fts import (
    DB_FILENAME,
    _build_match_query,
    _tokenize,
    fts5_available,
    refresh_index,
    search_fts,
)


def _make_chunk(text, file_path="f.yaml", repo="r", branch="main",
                file_type="pipeline", chunk_index=0, line_start=None):
    return {
        "id": f"{file_path}:{branch}:{chunk_index}",
        "text": text,
        "metadata": {
            "file_path": file_path,
            "repo": repo,
            "branch": branch,
            "file_type": file_type,
            "chunk_index": chunk_index,
            "line_start": line_start,
        },
    }


class _VectorsDir:
    """Temp vectors dir helper."""

    def __enter__(self):
        self.root = Path(tempfile.mkdtemp(prefix="hivemind_fts_"))
        self.vectors = self.root / "vectors"
        self.vectors.mkdir(parents=True)
        return self

    def write_json(self, filename, chunks):
        path = self.vectors / filename
        with open(path, "w", encoding="utf-8") as f:
            json.dump(chunks, f)
        return path

    def __exit__(self, *exc):
        shutil.rmtree(str(self.root), ignore_errors=True)


@unittest.skipUnless(fts5_available(), "SQLite FTS5 not available")
class TestTokenizerParity(unittest.TestCase):
    """FTS tokenizer must match query_memory._tokenize_bm25 exactly."""

    def test_identical_output(self):
        from tools.query_memory import _tokenize_bm25
        samples = [
            ("deploy tagging-service to dev", "pipelines/cd_deploy_env.yaml"),
            ("azurerm_key_vault secret rotation", ""),
            ("UPPER Case Mixed-Case_Token", "path/To/File.tf"),
            ("", ""),
        ]
        for text, fp in samples:
            self.assertEqual(_tokenize(text, fp), _tokenize_bm25(text, fp))

    def test_compound_expansion(self):
        tokens = _tokenize("tagging-service")
        self.assertIn("tagging-service", tokens)
        self.assertIn("tagging", tokens)
        self.assertIn("service", tokens)


@unittest.skipUnless(fts5_available(), "SQLite FTS5 not available")
class TestMatchQuery(unittest.TestCase):

    def test_tokens_quoted_and_ored(self):
        expr = _build_match_query("deploy tagging-service")
        self.assertIn('"deploy"', expr)
        self.assertIn('"tagging-service"', expr)
        self.assertIn(" OR ", expr)

    def test_empty_query_returns_none(self):
        self.assertIsNone(_build_match_query("!!!"))


@unittest.skipUnless(fts5_available(), "SQLite FTS5 not available")
class TestSearchFts(unittest.TestCase):

    def test_build_and_search(self):
        with _VectorsDir() as vd:
            vd.write_json("repo_main.json", [
                _make_chunk("pipeline deploy audit service to dev",
                            file_path="pipelines/deploy_audit.yaml"),
                _make_chunk("terraform azurerm_key_vault secrets",
                            file_path="layer/kv.tf", file_type="terraform",
                            chunk_index=1, line_start=10),
            ])
            results = search_fts(vd.vectors, "deploy audit")
            self.assertIsNotNone(results)
            self.assertGreater(len(results), 0)
            top = results[0]
            self.assertEqual(top["file_path"], "pipelines/deploy_audit.yaml")
            self.assertIn("relevance_pct", top)
            self.assertIn("source_citation", top)
            self.assertEqual(top["relevance_pct"], 100.0)
            # DB persisted on disk
            self.assertTrue((vd.vectors / DB_FILENAME).exists())

    def test_no_match_returns_empty_list(self):
        with _VectorsDir() as vd:
            vd.write_json("repo_main.json", [_make_chunk("alpha beta")])
            self.assertEqual(search_fts(vd.vectors, "zzznope"), [])

    def test_missing_dir_returns_none(self):
        self.assertIsNone(search_fts(Path("Z:/does/not/exist"), "query"))

    def test_branch_filter(self):
        with _VectorsDir() as vd:
            vd.write_json("repo_main.json", [
                _make_chunk("deploy audit main", branch="main"),
            ])
            vd.write_json("repo_release.json", [
                _make_chunk("deploy audit release", branch="release_26_2"),
            ])
            results = search_fts(vd.vectors, "deploy audit", branch="release_26_2")
            self.assertEqual({r["branch"] for r in results}, {"release_26_2"})

    def test_file_type_filter(self):
        with _VectorsDir() as vd:
            vd.write_json("repo_main.json", [
                _make_chunk("deploy audit", file_type="pipeline"),
                _make_chunk("deploy audit tf", file_path="a.tf",
                            file_type="terraform", chunk_index=1),
            ])
            results = search_fts(vd.vectors, "deploy audit", filter_type="terraform")
            self.assertTrue(results)
            for r in results:
                self.assertEqual(r["file_type"], "terraform")

    def test_incremental_refresh_picks_up_changes(self):
        with _VectorsDir() as vd:
            p = vd.write_json("repo_main.json", [_make_chunk("original content here")])
            self.assertTrue(search_fts(vd.vectors, "original"))
            # Rewrite the source file with different content + signature
            import os
            vd.write_json("repo_main.json", [_make_chunk("replacement text entirely")])
            os.utime(p, ns=(1, 1))  # force a distinct mtime signature
            results_old = search_fts(vd.vectors, "original")
            results_new = search_fts(vd.vectors, "replacement")
            self.assertEqual(results_old, [])
            self.assertTrue(results_new)

    def test_deleted_source_rows_dropped(self):
        with _VectorsDir() as vd:
            keep = vd.write_json("keep_main.json", [_make_chunk("keep me around")])
            gone = vd.write_json("gone_main.json",
                                 [_make_chunk("disappearing content",
                                              file_path="g.yaml")])
            self.assertTrue(search_fts(vd.vectors, "disappearing"))
            gone.unlink()
            self.assertEqual(search_fts(vd.vectors, "disappearing"), [])
            self.assertTrue(search_fts(vd.vectors, "keep"))
            self.assertTrue(keep.exists())

    def test_manifest_sidecars_skipped(self):
        with _VectorsDir() as vd:
            vd.write_json("repo_main.json", [_make_chunk("real chunk data")])
            (vd.vectors / "repo_dev.manifest.json").write_text(
                json.dumps({"mode": "overlay", "shadowed_files": []}),
                encoding="utf-8",
            )
            results = search_fts(vd.vectors, "real chunk")
            self.assertTrue(results)

    def test_corrupt_json_does_not_crash(self):
        with _VectorsDir() as vd:
            vd.write_json("good_main.json", [_make_chunk("healthy chunk")])
            (vd.vectors / "bad_main.json").write_text("{oops", encoding="utf-8")
            results = search_fts(vd.vectors, "healthy")
            self.assertTrue(results)

    def test_refresh_index_direct(self):
        with _VectorsDir() as vd:
            vd.write_json("repo_main.json", [_make_chunk("something")])
            self.assertTrue(refresh_index(vd.vectors))
            # Second refresh is a no-op and still reports usable
            self.assertTrue(refresh_index(vd.vectors))


@unittest.skipUnless(fts5_available(), "SQLite FTS5 not available")
class TestQueryMemoryIntegration(unittest.TestCase):
    """query_memory Phase 2 should use FTS and not build the in-RAM index."""

    def test_fts_path_used(self):
        import tools.query_memory as qm

        with _VectorsDir() as vd:
            client_root = vd.root
            mem = client_root / "memory" / "ftsclient" / "vectors"
            mem.mkdir(parents=True)
            with open(mem / "repo_main.json", "w", encoding="utf-8") as f:
                json.dump([_make_chunk("pipeline deploy audit service")], f)

            qm._bm25_cache.clear()
            with patch.object(qm, "PROJECT_ROOT", client_root), \
                 patch.object(qm, "_get_bm25_index",
                              side_effect=AssertionError("in-RAM fallback used")):
                results = qm.query_memory("ftsclient", "deploy audit")
            self.assertTrue(results)

    def test_fallback_when_fts_unavailable(self):
        import tools.query_memory as qm

        with _VectorsDir() as vd:
            client_root = vd.root
            mem = client_root / "memory" / "fbclient" / "vectors"
            mem.mkdir(parents=True)
            with open(mem / "repo_main.json", "w", encoding="utf-8") as f:
                json.dump([_make_chunk("pipeline deploy audit service")], f)

            qm._bm25_cache.clear()
            try:
                with patch.object(qm, "PROJECT_ROOT", client_root), \
                     patch("ingest.bm25_fts.search_fts", return_value=None):
                    results = qm.query_memory("fbclient", "deploy audit")
                self.assertTrue(results)
            finally:
                qm._bm25_cache.clear()


if __name__ == "__main__":
    unittest.main()
