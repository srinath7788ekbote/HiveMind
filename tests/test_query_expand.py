"""
Unit Tests — Query Expand (budgeted multi-query retrieval)

Tests tools/query_expand.py: variant normalization/budget enforcement,
cross-variant RRF fusion, max-over-queries reranking, and the
end-to-end tool contract.
"""

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from tools.query_expand import (
    MAX_VARIANTS,
    _fusion_key,
    _normalize_variants,
    query_expand,
)


class TestNormalizeVariants(unittest.TestCase):
    """Budget and hygiene rules for the variant list."""

    def test_budget_clip(self):
        variants = [f"variant {i}" for i in range(MAX_VARIANTS + 3)]
        used, dropped = _normalize_variants("original", variants)
        self.assertEqual(len(used), MAX_VARIANTS)
        self.assertEqual(len(dropped), 3)

    def test_dedupe_case_insensitive(self):
        used, dropped = _normalize_variants(
            "original", ["Helm Values", "helm values", "other"])
        self.assertEqual(used, ["Helm Values", "other"])
        self.assertEqual(dropped, [])

    def test_variant_equal_to_original_dropped(self):
        used, _ = _normalize_variants("Deploy Audit", ["deploy audit", "x"])
        self.assertEqual(used, ["x"])

    def test_non_string_and_empty_skipped(self):
        used, _ = _normalize_variants("q", [None, 42, "", "  ", "ok"])
        self.assertEqual(used, ["ok"])

    def test_none_variants(self):
        used, dropped = _normalize_variants("q", None)
        self.assertEqual(used, [])
        self.assertEqual(dropped, [])


class TestFusionKey(unittest.TestCase):
    """Chunk-level identity — different chunks of one file must not collapse."""

    def test_distinct_chunks_same_file(self):
        a = {"repo": "r", "file_path": "f.yaml", "branch": "main", "chunk_index": 0}
        b = {"repo": "r", "file_path": "f.yaml", "branch": "main", "chunk_index": 1}
        self.assertNotEqual(_fusion_key(a), _fusion_key(b))

    def test_same_chunk_equal_key(self):
        a = {"repo": "r", "file_path": "f.yaml", "branch": "main", "chunk_index": 2}
        self.assertEqual(_fusion_key(a), _fusion_key(dict(a)))


class _ExpandFixture(unittest.TestCase):
    """Shared temp-KB fixture: two chunks with disjoint vocabulary."""

    CHUNKS = [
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
        {
            "id": "c2",
            "text": "helm values replicaCount for tagging service",
            "metadata": {
                "file_path": "charts/tagging/values.yaml",
                "repo": "test-repo",
                "file_type": "helm",
                "branch": "main",
                "chunk_index": 0,
            },
        },
    ]

    def setUp(self):
        import tools.query_memory as qm
        self.qm = qm
        self.client = "testclient_expand"
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        tmp_root = Path(tmp.name)
        mem_dir = tmp_root / "memory" / self.client / "vectors"
        mem_dir.mkdir(parents=True, exist_ok=True)
        with open(mem_dir / "test-repo.json", "w") as f:
            json.dump(self.CHUNKS, f)

        qm._bm25_cache.clear()
        qm._chromadb_clients.clear()
        qm._chromadb_collections.clear()
        self.addCleanup(qm._bm25_cache.clear)
        self.addCleanup(qm._chromadb_clients.clear)
        self.addCleanup(qm._chromadb_collections.clear)

        root_patch = patch.object(qm, "PROJECT_ROOT", tmp_root)
        root_patch.start()
        self.addCleanup(root_patch.stop)

        try:
            import chromadb
            mock_db = MagicMock()
            mock_db.list_collections.return_value = []
            chroma_patch = patch.object(
                chromadb, "PersistentClient", return_value=mock_db)
            chroma_patch.start()
            self.addCleanup(chroma_patch.stop)
        except ImportError:
            pass


class TestQueryExpandEndToEnd(_ExpandFixture):
    """query_expand() tool contract against the temp KB."""

    def test_returns_contract_fields(self):
        result = query_expand(self.client, "deploy audit",
                              variants=["audit pipeline"], top_k=3)
        for key in ("query", "variants_used", "variants_dropped_over_budget",
                    "budget", "retrieval_quality", "results", "guidance"):
            self.assertIn(key, result)
        self.assertEqual(result["query"], "deploy audit")
        self.assertEqual(result["variants_used"], ["audit pipeline"])
        self.assertEqual(result["budget"]["queries_executed"], 2)
        self.assertGreater(len(result["results"]), 0)

    def test_results_have_quality_and_matched_query(self):
        result = query_expand(self.client, "deploy audit",
                              variants=["audit pipeline"], top_k=3)
        for r in result["results"]:
            self.assertIn("retrieval_quality", r)
            if r.get("flashrank_score") is not None:
                self.assertIn("matched_query", r)
                self.assertIn(r["matched_query"],
                              ["deploy audit", "audit pipeline"])
            self.assertNotIn("_fusion_key", r)

    def test_variant_recovers_vocab_mismatch_chunk(self):
        """A chunk only reachable via a variant's vocabulary is returned."""
        result = query_expand(
            self.client,
            "how many copies of the tagging service run",
            variants=["helm values replicaCount"],
            top_k=3,
        )
        paths = [r["file_path"] for r in result["results"]]
        self.assertIn("charts/tagging/values.yaml", paths)

    def test_budget_enforced_and_reported(self):
        variants = [f"unique variant {i}" for i in range(MAX_VARIANTS + 2)]
        result = query_expand(self.client, "deploy audit",
                              variants=variants, top_k=2)
        self.assertEqual(len(result["variants_used"]), MAX_VARIANTS)
        self.assertEqual(len(result["variants_dropped_over_budget"]), 2)
        self.assertEqual(result["budget"]["queries_executed"], MAX_VARIANTS + 1)
        self.assertEqual(result["budget"]["max_variants"], MAX_VARIANTS)

    def test_no_variants_behaves_like_single_query(self):
        result = query_expand(self.client, "deploy audit", top_k=3)
        self.assertEqual(result["variants_used"], [])
        self.assertEqual(result["budget"]["queries_executed"], 1)
        self.assertGreater(len(result["results"]), 0)


class TestQueryExpandNoResults(unittest.TestCase):
    """Empty KB → no_results with honest guidance, no crash."""

    def test_no_results_contract(self):
        import tools.query_memory as qm
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        with patch.object(qm, "PROJECT_ROOT", Path(tmp.name)):
            result = query_expand("nonexistent_client_xyz", "anything",
                                  variants=["something else"])
        self.assertEqual(result["retrieval_quality"], "no_results")
        self.assertEqual(result["results"], [])
        self.assertIn("guidance", result)


if __name__ == "__main__":
    unittest.main()
