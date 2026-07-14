"""
Unit Tests — Confidence-gated retrieval (retrieval_quality labels)

Tests _annotate_retrieval_quality() / _quality_thresholds() and their
integration with query_memory().
"""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from tools.query_memory import (
    DEFAULT_QUALITY_HIGH_THRESHOLD,
    DEFAULT_QUALITY_LOW_THRESHOLD,
    _annotate_retrieval_quality,
    _quality_thresholds,
)


def _result(score):
    r = {"text": "t", "file_path": "f.yaml", "repo": "r", "branch": "main"}
    if score is not None:
        r["flashrank_score"] = score
    return r


class TestQualityThresholds(unittest.TestCase):
    """_quality_thresholds() defaults and env overrides."""

    def test_defaults(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("HIVEMIND_RERANK_HIGH_THRESHOLD", None)
            os.environ.pop("HIVEMIND_RERANK_LOW_THRESHOLD", None)
            high, low = _quality_thresholds()
        self.assertEqual(high, DEFAULT_QUALITY_HIGH_THRESHOLD)
        self.assertEqual(low, DEFAULT_QUALITY_LOW_THRESHOLD)

    def test_env_override(self):
        with patch.dict(os.environ, {
            "HIVEMIND_RERANK_HIGH_THRESHOLD": "0.9",
            "HIVEMIND_RERANK_LOW_THRESHOLD": "0.1",
        }):
            high, low = _quality_thresholds()
        self.assertEqual(high, 0.9)
        self.assertEqual(low, 0.1)

    def test_invalid_env_falls_back_to_default(self):
        with patch.dict(os.environ, {
            "HIVEMIND_RERANK_HIGH_THRESHOLD": "not-a-number",
        }):
            high, _ = _quality_thresholds()
        self.assertEqual(high, DEFAULT_QUALITY_HIGH_THRESHOLD)

    def test_low_clamped_to_high(self):
        """low > high is nonsensical config — low gets clamped down."""
        with patch.dict(os.environ, {
            "HIVEMIND_RERANK_HIGH_THRESHOLD": "0.2",
            "HIVEMIND_RERANK_LOW_THRESHOLD": "0.8",
        }):
            high, low = _quality_thresholds()
        self.assertEqual(high, 0.2)
        self.assertEqual(low, 0.2)


class TestAnnotateRetrievalQuality(unittest.TestCase):
    """Label assignment per flashrank_score band."""

    def test_high(self):
        results = _annotate_retrieval_quality([_result(0.95)])
        self.assertEqual(results[0]["retrieval_quality"], "high")

    def test_boundary_high(self):
        results = _annotate_retrieval_quality(
            [_result(DEFAULT_QUALITY_HIGH_THRESHOLD)])
        self.assertEqual(results[0]["retrieval_quality"], "high")

    def test_medium(self):
        results = _annotate_retrieval_quality([_result(0.2)])
        self.assertEqual(results[0]["retrieval_quality"], "medium")

    def test_boundary_medium(self):
        results = _annotate_retrieval_quality(
            [_result(DEFAULT_QUALITY_LOW_THRESHOLD)])
        self.assertEqual(results[0]["retrieval_quality"], "medium")

    def test_low(self):
        results = _annotate_retrieval_quality([_result(0.0001)])
        self.assertEqual(results[0]["retrieval_quality"], "low")

    def test_unscored_when_no_flashrank_score(self):
        results = _annotate_retrieval_quality([_result(None)])
        self.assertEqual(results[0]["retrieval_quality"], "unscored")

    def test_empty_list(self):
        self.assertEqual(_annotate_retrieval_quality([]), [])

    def test_mixed_batch(self):
        results = _annotate_retrieval_quality(
            [_result(0.99), _result(0.1), _result(0.001), _result(None)])
        self.assertEqual(
            [r["retrieval_quality"] for r in results],
            ["high", "medium", "low", "unscored"],
        )


class TestQueryMemoryAddsQuality(unittest.TestCase):
    """query_memory() end-to-end: every result carries retrieval_quality."""

    def test_query_memory_results_have_quality(self):
        import tools.query_memory as qm

        client_name = "testclient_quality"
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        tmp_root = Path(tmp.name)
        mem_dir = tmp_root / "memory" / client_name / "vectors"
        mem_dir.mkdir(parents=True, exist_ok=True)

        chunks = [
            {
                "id": "c1",
                "text": "pipeline deploy audit service to dev environment",
                "metadata": {
                    "file_path": "pipelines/deploy_audit.yaml",
                    "repo": "test-repo",
                    "file_type": "pipeline",
                    "branch": "main",
                    "chunk_index": 0,
                },
            },
        ]
        with open(mem_dir / "test-repo.json", "w") as f:
            json.dump(chunks, f)

        qm._bm25_cache.clear()
        qm._chromadb_clients.clear()
        qm._chromadb_collections.clear()
        try:
            import chromadb
            has_chromadb = True
        except ImportError:
            has_chromadb = False

        try:
            with patch.object(qm, "PROJECT_ROOT", tmp_root):
                if has_chromadb:
                    mock_db = MagicMock()
                    mock_db.list_collections.return_value = []
                    with patch.object(chromadb, "PersistentClient",
                                      return_value=mock_db):
                        results = qm.query_memory(client_name, "deploy audit")
                else:
                    results = qm.query_memory(client_name, "deploy audit")

            self.assertGreater(len(results), 0)
            for r in results:
                self.assertIn("retrieval_quality", r)
                self.assertIn(
                    r["retrieval_quality"],
                    ("high", "medium", "low", "unscored"),
                )
        finally:
            qm._bm25_cache.clear()
            qm._chromadb_clients.clear()
            qm._chromadb_collections.clear()


if __name__ == "__main__":
    unittest.main()
