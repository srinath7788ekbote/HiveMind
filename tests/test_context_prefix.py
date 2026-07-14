"""
Unit tests — contextual embedding prefixes (ingest/context_prefix.py)
and the populate_chromadb contextual-mode helpers.
"""

import sys
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from ingest.context_prefix import build_context_prefix, build_embed_text
from scripts.populate_chromadb import (
    _chunk_content_hash,
    _chunk_match_hash,
    _effective_model_name,
    _embed_text_for_chunk,
    _stamped_metadata,
)
from ingest.fast_embed import EMBEDDING_MODEL_NAME


def _chunk(text="some chunk text", **meta):
    return {"id": "c1", "text": text, "metadata": meta}


class TestBuildContextPrefix(unittest.TestCase):

    def test_harness_stage(self):
        prefix = build_context_prefix(_chunk(
            chunk_type="harness_stage", stage_name="deploy_dev",
            file_path="pipelines/cd.yaml", repo="dfin-harness-pipelines",
        ))
        self.assertIn("deploy_dev", prefix)
        self.assertIn("pipelines/cd.yaml", prefix)
        self.assertIn("dfin-harness-pipelines", prefix)
        self.assertIn("Harness pipeline", prefix)

    def test_terraform_block(self):
        prefix = build_context_prefix(_chunk(
            chunk_type="terraform_block", block_type="resource",
            block_name="azurerm_key_vault.main",
            file_path="layer_01/kv.tf", repo="Eastwood-terraform",
        ))
        self.assertIn("azurerm_key_vault.main", prefix)
        self.assertIn("resource", prefix)
        self.assertIn("layer_01/kv.tf", prefix)

    def test_helm_values_section(self):
        prefix = build_context_prefix(_chunk(
            chunk_type="helm_values_section", section_key="tagging-service",
            file_path="values.yaml", repo="helm-charts",
        ))
        self.assertIn("tagging-service", prefix)
        self.assertIn("values.yaml", prefix)

    def test_yaml_section(self):
        prefix = build_context_prefix(_chunk(
            chunk_type="yaml_section", section_key="ingress",
            file_path="config.yaml",
        ))
        self.assertIn("ingress", prefix)

    def test_fixed_size_fallback_with_position(self):
        prefix = build_context_prefix(_chunk(
            file_path="notes/readme.md", repo="docs", file_type="markdown",
            chunk_index=1, total_chunks=4,
        ))
        self.assertIn("notes/readme.md", prefix)
        self.assertIn("markdown", prefix)
        self.assertIn("part 2 of 4", prefix)

    def test_empty_metadata_never_raises(self):
        prefix = build_context_prefix({"text": "x"})
        self.assertIn("unknown file", prefix)

    def test_branch_independence(self):
        """Same content on two branches must produce the identical prefix
        — branch-delta embedding copies depend on this invariant."""
        a = _chunk(chunk_type="harness_stage", stage_name="s",
                   file_path="p.yaml", repo="r", branch="main")
        b = _chunk(chunk_type="harness_stage", stage_name="s",
                   file_path="p.yaml", repo="r", branch="release_26_9")
        self.assertEqual(build_context_prefix(a), build_context_prefix(b))

    def test_embed_text_contains_prefix_and_chunk(self):
        c = _chunk(text="resource body", chunk_type="terraform_block",
                   block_type="resource", block_name="x", file_path="a.tf")
        embed_text = build_embed_text(c)
        self.assertTrue(embed_text.endswith("resource body"))
        self.assertIn("Terraform", embed_text)


class TestPopulateContextualHelpers(unittest.TestCase):

    def test_effective_model_name(self):
        self.assertEqual(_effective_model_name(False), EMBEDDING_MODEL_NAME)
        self.assertEqual(_effective_model_name(True), EMBEDDING_MODEL_NAME + "+ctx1")

    def test_embed_text_plain_is_chunk_text(self):
        c = _chunk(text="plain text")
        self.assertEqual(_embed_text_for_chunk(c, False), "plain text")

    def test_embed_text_contextual_prefixed(self):
        c = _chunk(text="plain text", file_path="a.yaml")
        embed_text = _embed_text_for_chunk(c, True)
        self.assertNotEqual(embed_text, "plain text")
        self.assertTrue(embed_text.endswith("plain text"))

    def test_match_hash_differs_between_modes(self):
        c = _chunk(text="same text", file_path="a.yaml")
        self.assertNotEqual(_chunk_match_hash(c, False), _chunk_match_hash(c, True))
        self.assertEqual(_chunk_match_hash(c, False),
                         _chunk_content_hash("same text"))

    def test_stamped_metadata_modes(self):
        c = _chunk(text="t", file_path="a.yaml")
        plain = _stamped_metadata(c)
        ctx = _stamped_metadata(c, contextual=True)
        self.assertEqual(plain["embedding_model"], EMBEDDING_MODEL_NAME)
        self.assertEqual(ctx["embedding_model"], EMBEDDING_MODEL_NAME + "+ctx1")
        self.assertNotEqual(plain["content_hash"], ctx["content_hash"])


class TestEmbedQueryCache(unittest.TestCase):
    """P5 — embed_query LRU cache (embed_texts mocked, no model load)."""

    def test_cache_hit_skips_model(self):
        from unittest.mock import patch
        import ingest.fast_embed as fe

        fe._query_embed_cache.clear()
        calls = []

        def fake_embed(texts, **kw):
            calls.append(texts)
            return [[0.1, 0.2, 0.3]]

        with patch.object(fe, "embed_texts", side_effect=fake_embed):
            first = fe.embed_query("deploy audit")
            second = fe.embed_query("deploy audit")
            third = fe.embed_query("different query")

        self.assertEqual(first, [0.1, 0.2, 0.3])
        self.assertEqual(second, [0.1, 0.2, 0.3])
        self.assertEqual(len(calls), 2)  # one per unique query
        # Returned lists are copies — mutating one must not poison the cache
        first.append(999)
        with patch.object(fe, "embed_texts", side_effect=fake_embed):
            self.assertEqual(fe.embed_query("deploy audit"), [0.1, 0.2, 0.3])
        fe._query_embed_cache.clear()

    def test_cache_eviction(self):
        from unittest.mock import patch
        import ingest.fast_embed as fe

        fe._query_embed_cache.clear()
        with patch.object(fe, "embed_texts", return_value=[[1.0]]):
            for i in range(fe.QUERY_EMBED_CACHE_SIZE + 10):
                fe.embed_query(f"query {i}")
        self.assertLessEqual(len(fe._query_embed_cache), fe.QUERY_EMBED_CACHE_SIZE)
        fe._query_embed_cache.clear()


if __name__ == "__main__":
    unittest.main()
