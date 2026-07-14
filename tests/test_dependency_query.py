"""
Unit Tests — Dependency Query (graph-first, vector-second lane)

Tests tools/dependency_query.py: graph-primary routing, vector fallback
on graph miss, and honest guidance labels.
"""

import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from tools.dependency_query import dependency_query


class _GraphFixture(unittest.TestCase):
    """Temp KB with a small dependency graph + one vector chunk."""

    CLIENT = "testclient_depquery"

    def setUp(self):
        import tools.query_graph as qg
        import tools.query_memory as qm
        self.qm = qm

        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        tmp_root = Path(tmp.name)
        mem_dir = tmp_root / "memory" / self.CLIENT
        (mem_dir / "vectors").mkdir(parents=True, exist_ok=True)

        # Graph: audit-service --uses_secret--> db-secret --stored_in--> kv
        db_path = mem_dir / "graph.sqlite"
        conn = sqlite3.connect(str(db_path))
        cur = conn.cursor()
        cur.execute("CREATE TABLE nodes (id TEXT PRIMARY KEY, node_type TEXT, file TEXT, repo TEXT)")
        cur.execute("CREATE TABLE edges (source TEXT, target TEXT, edge_type TEXT, file TEXT, repo TEXT, branch TEXT, metadata TEXT)")
        cur.execute("INSERT INTO nodes VALUES ('audit-service', 'service', 'pipelines/deploy_audit.yaml', 'test-pipelines')")
        cur.execute("INSERT INTO nodes VALUES ('db-secret', 'kv_secret', 'layer_01/main.tf', 'test-terraform')")
        cur.execute("INSERT INTO edges VALUES ('audit-service', 'db-secret', 'uses_secret', 'pipelines/deploy_audit.yaml', 'test-pipelines', 'main', '')")
        conn.commit()
        conn.close()

        # One vector chunk mentioning the service
        chunks = [{
            "id": "c1",
            "text": "audit-service deployment pipeline uses db-secret",
            "metadata": {
                "file_path": "pipelines/deploy_audit.yaml",
                "repo": "test-pipelines",
                "file_type": "pipeline",
                "branch": "main",
                "chunk_index": 0,
            },
        }]
        with open(mem_dir / "vectors" / "test-pipelines.json", "w") as f:
            json.dump(chunks, f)

        qm._bm25_cache.clear()
        qm._chromadb_clients.clear()
        qm._chromadb_collections.clear()
        self.addCleanup(qm._bm25_cache.clear)
        self.addCleanup(qm._chromadb_clients.clear)
        self.addCleanup(qm._chromadb_collections.clear)

        for mod in (qg, qm):
            p = patch.object(mod, "PROJECT_ROOT", tmp_root)
            p.start()
            self.addCleanup(p.stop)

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


class TestGraphPrimary(_GraphFixture):
    """Entity present in the graph → graph is the primary source."""

    def test_graph_hit(self):
        result = dependency_query(self.CLIENT, "audit-service", depth=1)
        self.assertEqual(result["primary_source"], "graph")
        self.assertGreater(len(result["graph"]["edges"]), 0)
        edge = result["graph"]["edges"][0]
        self.assertEqual(edge["source"], "audit-service")
        self.assertEqual(edge["target"], "db-secret")

    def test_graph_hit_guidance_marks_edges_authoritative(self):
        result = dependency_query(self.CLIENT, "audit-service", depth=1)
        self.assertIn("authoritative", result["guidance"])
        self.assertIn("impact_analysis", result["guidance"])

    def test_supporting_chunks_attached_with_quality(self):
        result = dependency_query(self.CLIENT, "audit-service", depth=1)
        self.assertIsInstance(result["supporting_chunks"], list)
        for c in result["supporting_chunks"]:
            self.assertIn("retrieval_quality", c)
            self.assertIn("source_citation", c)

    def test_summary_counts_nodes_and_edges(self):
        result = dependency_query(self.CLIENT, "audit-service", depth=1)
        self.assertIn("connected entities", result["summary"])

    def test_vector_budget_is_single_lookup(self):
        result = dependency_query(self.CLIENT, "audit-service", depth=1)
        self.assertEqual(result["vector_budget"]["max_lookups"], 1)
        self.assertEqual(result["vector_budget"]["lookups_executed"], 1)


class TestVectorFallback(_GraphFixture):
    """Entity absent from the graph → labelled vector fallback."""

    def test_graph_miss_falls_back(self):
        result = dependency_query(self.CLIENT, "zzz-unknown-entity")
        self.assertEqual(result["primary_source"], "vector_fallback")
        self.assertIn("not found in the dependency graph", result["summary"])

    def test_fallback_guidance_warns_not_confirmed(self):
        result = dependency_query(self.CLIENT, "zzz-unknown-entity")
        # Either warning variant must caution against treating chunks
        # as confirmed dependency data.
        self.assertTrue(
            "NOT confirmed" in result["guidance"]
            or "Do NOT state dependencies" in result["guidance"]
        )


class TestMissingClient(unittest.TestCase):
    """No graph.sqlite at all → vector_fallback, no crash."""

    def test_missing_graph_db(self):
        import tools.query_graph as qg
        import tools.query_memory as qm
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        tmp_root = Path(tmp.name)
        with patch.object(qg, "PROJECT_ROOT", tmp_root), \
                patch.object(qm, "PROJECT_ROOT", tmp_root):
            result = dependency_query("nonexistent_client_xyz", "anything")
        self.assertEqual(result["primary_source"], "vector_fallback")
        self.assertIsInstance(result["supporting_chunks"], list)


if __name__ == "__main__":
    unittest.main()
