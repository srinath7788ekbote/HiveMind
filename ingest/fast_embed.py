"""
Embedding functions used by ingest and query.

Default model: ChromaDB's built-in ONNX all-MiniLM-L6-v2 (CPU, offline
after first download, zero cost).

Config-swappable (P2): set HIVEMIND_EMBED_MODEL to any local
sentence-transformers model name (e.g. "BAAI/bge-small-en-v1.5",
"Snowflake/snowflake-arctic-embed-s") to upgrade retrieval quality.
The model downloads once from HuggingFace (free) and runs fully local.
EMBEDDING_MODEL_NAME is derived from the choice, so the delta/overlay
stamp checks in populate_chromadb.py automatically refuse to mix
embeddings from different models — switching models triggers a clean
full re-embed on the next populate instead of silently corrupting
collections.  Gate any switch behind a benchmarks/ A/B run.

Used by both embed_chunks.py (ingest) and query_memory.py (search)
to ensure consistent embeddings.

At ingest: pre-computes embeddings for all chunks (one-time batch cost).
At query: embeds a single query string (~200ms after warmup), with an
LRU cache over query text so repeated phrasings are free.
"""

import logging
import os
from collections import OrderedDict

logger = logging.getLogger(__name__)

DIMENSION = 384  # all-MiniLM-L6-v2 output dimension (default model only)

# Optional model override — empty means the ONNX MiniLM default.
_CUSTOM_MODEL = os.environ.get("HIVEMIND_EMBED_MODEL", "").strip()

# Stamp written into chunk metadata so delta-embedding can verify that
# copied embeddings were produced by the same model.
EMBEDDING_MODEL_NAME = (
    f"st-{_CUSTOM_MODEL}" if _CUSTOM_MODEL else "onnx-all-MiniLM-L6-v2"
)

_default_ef = None


def get_chromadb_ef():
    """Return the embedding function (default ONNX MiniLM, or the
    HIVEMIND_EMBED_MODEL sentence-transformers override).

    Cached as a singleton so the model loads only once per process.
    """
    global _default_ef
    if _default_ef is None:
        if _CUSTOM_MODEL:
            try:
                from chromadb.utils.embedding_functions import (
                    SentenceTransformerEmbeddingFunction,
                )
                _default_ef = SentenceTransformerEmbeddingFunction(
                    model_name=_CUSTOM_MODEL,
                )
            except ImportError as exc:
                raise RuntimeError(
                    f"HIVEMIND_EMBED_MODEL={_CUSTOM_MODEL!r} requires the "
                    f"sentence-transformers package: pip install "
                    f"sentence-transformers ({exc})"
                ) from exc
        else:
            from chromadb.utils.embedding_functions import DefaultEmbeddingFunction
            _default_ef = DefaultEmbeddingFunction()
    return _default_ef


def embed_texts(texts: list[str], batch_size: int = 256, verbose: bool = False) -> list[list[float]]:
    """
    Compute embeddings for a list of texts using the ONNX model.

    Batches internally to avoid memory pressure and provide progress.
    """
    if not texts:
        return []
    ef = get_chromadb_ef()

    # Small list — embed in one shot
    if len(texts) <= batch_size:
        return ef(texts)

    # Large list — batch with progress
    all_embeddings = []
    total = len(texts)
    for i in range(0, total, batch_size):
        batch = texts[i:i + batch_size]
        all_embeddings.extend(ef(batch))
        done = min(i + batch_size, total)
        if verbose:
            print(f"             Embedded {done}/{total} chunks...", flush=True)
    return all_embeddings


# ---------------------------------------------------------------------------
# Query-embedding LRU cache
#
# Agents re-issue identical query phrasings constantly during multi-lane
# investigations; each hit saves a ~200ms model forward pass.  Entries are
# stored as tuples and copied on return so callers can't mutate the cache.
# ---------------------------------------------------------------------------
QUERY_EMBED_CACHE_SIZE = 256
_query_embed_cache: OrderedDict = OrderedDict()  # query text -> tuple(embedding)


def embed_query(text: str) -> list[float]:
    """Embed a single query string with a process-wide LRU cache."""
    cached = _query_embed_cache.get(text)
    if cached is not None:
        _query_embed_cache.move_to_end(text)
        return list(cached)
    embedding = embed_texts([text])[0]
    _query_embed_cache[text] = tuple(embedding)
    while len(_query_embed_cache) > QUERY_EMBED_CACHE_SIZE:
        _query_embed_cache.popitem(last=False)
    return list(embedding)
