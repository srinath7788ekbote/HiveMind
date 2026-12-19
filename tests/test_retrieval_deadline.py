import asyncio
import json
import time

from hivemind_mcp.tools import core
from tools import query_memory as retrieval


def test_keyword_fallback_keeps_scope_and_marks_partial_results(tmp_path, monkeypatch):
    from ingest import bm25_fts

    monkeypatch.setattr(retrieval, "PROJECT_ROOT", tmp_path)
    vectors = tmp_path / "memory" / "example" / "vectors"
    vectors.mkdir(parents=True)
    (vectors / bm25_fts.DB_FILENAME).touch()
    monkeypatch.setattr(core.common, "TOOL_TIMEOUT_SECS", 0.5)
    monkeypatch.setattr(core, "query_memory", lambda **kw: time.sleep(0.8))

    def lookup(path, query, *, branch, filter_type, limit):
        assert path == vectors and query == "build"
        assert branch == "stable" and filter_type == "pipeline"
        return [{"file_path": "build.yaml", "branch": branch, "text": "example"}]

    monkeypatch.setattr(bm25_fts, "search_fts", lookup)
    answer = asyncio.run(core.hivemind_query_memory("example", "build", "stable", "pipeline"))
    hit, = json.loads(answer)
    assert hit["retrieval_quality"] == "unscored"
    assert hit["retrieval_method"] == "bm25_timeout_fallback"


def test_empty_keyword_results_do_not_mask_slow_hybrid_result(monkeypatch):
    monkeypatch.setattr(core.common, "TOOL_TIMEOUT_SECS", 1)
    monkeypatch.setattr(core, "keyword_candidates", lambda **kw: [])

    def slow(**kwargs):
        time.sleep(0.8)
        return [{"retrieval_quality": "high"}]

    monkeypatch.setattr(core, "query_memory", slow)
    assert json.loads(asyncio.run(core.hivemind_query_memory("example", "build"))) == [
        {"retrieval_quality": "high"}
    ]
