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
from pathlib import Path

logger = logging.getLogger(__name__)

DIMENSION = 384  # all-MiniLM-L6-v2 output dimension (default model only)

# ---------------------------------------------------------------------------
# Model registry — the single source of truth for embedding models.
#
# One short key per model.  Each client names its key in
# clients/<client>/repos.yaml (``embedding_model: <key>``); both ingest and
# query resolve through here, so switching a client is a one-line change there
# followed by a re-embed of that client.  To add a model, add one entry.
#
# Fields:
#   stamp        written into every chunk's metadata; query routing reads it
#                back to pick the matching embedder, and populate's delta/overlay
#                logic uses it to refuse mixing embedding spaces.
#   kind         "default" -> ChromaDB's ONNX MiniLM; "st" -> sentence-transformers.
#   model        (st) the HF model id.
#   backend      (st) e.g. "onnx" to run a quantized ONNX build via onnxruntime.
#   onnx_file    (st) which ONNX file in the repo (e.g. an int8 build).
#   query_prompt / doc_prompt   (st) task-prompt names for asymmetric models
#                like EmbeddingGemma; None for symmetric models.
#   max_seq      (st) sequence-length cap.  Attention is O(seq^2), so this is the
#                biggest CPU-throughput lever for long-context models.
# ---------------------------------------------------------------------------
MINILM_STAMP = "onnx-all-MiniLM-L6-v2"
DEFAULT_MODEL_KEY = "minilm"

_REGISTRY_BY_KEY: dict[str, dict] = {
    "minilm": {"stamp": MINILM_STAMP, "kind": "default"},
    "gemma-int8": {
        "stamp": "st-onnx-community/embeddinggemma-300m-ONNX",
        "kind": "st",
        "model": "onnx-community/embeddinggemma-300m-ONNX",
        "backend": "onnx",
        "onnx_file": "onnx/model_quantized.onnx",
        "query_prompt": "query",
        "doc_prompt": "document",
        "max_seq": 256,
    },
}


def _legacy_env_config() -> dict | None:
    """Model config from the legacy HIVEMIND_EMBED_* env vars, if set.

    Kept so an explicit env override still works for one-off runs and tests;
    when unset, models come from the registry via repos.yaml instead.
    """
    model = os.environ.get("HIVEMIND_EMBED_MODEL", "").strip()
    if not model:
        return None
    max_seq = os.environ.get("HIVEMIND_MAX_SEQ", "").strip()
    return {
        "stamp": f"st-{model}",
        "kind": "st",
        "model": model,
        "backend": os.environ.get("HIVEMIND_EMBED_BACKEND", "").strip() or None,
        "onnx_file": os.environ.get("HIVEMIND_EMBED_ONNX_FILE", "").strip() or None,
        "query_prompt": os.environ.get("HIVEMIND_QUERY_PROMPT", "").strip() or None,
        "doc_prompt": os.environ.get("HIVEMIND_DOC_PROMPT", "").strip() or None,
        "max_seq": int(max_seq) if max_seq else None,
    }


# stamp -> config, for query-time routing (keyed on the base stamp).
_REGISTRY_BY_STAMP: dict[str, dict] = {c["stamp"]: c for c in _REGISTRY_BY_KEY.values()}

# The active model for the *ingest* path.  A legacy env override wins at import;
# otherwise the default.  populate/crawl call set_active_model() per client from
# repos.yaml.  Query does NOT use this — it routes per collection by stamp.
_active_config: dict = _legacy_env_config() or _REGISTRY_BY_KEY[DEFAULT_MODEL_KEY]

# Back-compat: modules import this constant for display; it tracks the active
# ingest model's stamp.  Prefer active_stamp() in new code.
EMBEDDING_MODEL_NAME = _active_config["stamp"]

# Loaded sentence-transformers models, shared by ingest and query, keyed by
# stamp so a model loads at most once per process regardless of how it is reached.
_st_cache: dict[str, object] = {}


def _load_st(cfg: dict):
    """Load (and cache) the sentence-transformers model for a config dict."""
    stamp = cfg["stamp"]
    model = _st_cache.get(stamp)
    if model is None:
        from sentence_transformers import SentenceTransformer
        kwargs: dict = {}
        if cfg.get("backend"):
            kwargs["backend"] = cfg["backend"]
            if cfg.get("onnx_file"):
                kwargs["model_kwargs"] = {"file_name": cfg["onnx_file"]}
        model_source = cfg["model"]
        if cfg.get("onnx_file") and not Path(model_source).is_dir():
            from huggingface_hub import try_to_load_from_cache
            cached = try_to_load_from_cache(model_source, "config.json")
            if isinstance(cached, str):
                directory = Path(cached).parent
                if (directory / cfg["onnx_file"]).is_file():
                    # Avoid Hub tree requests when the requested ONNX revision is local.
                    model_source = str(directory)
                    kwargs["local_files_only"] = True
        model = SentenceTransformer(model_source, **kwargs)
        if cfg.get("max_seq"):
            model.max_seq_length = int(cfg["max_seq"])
        _st_cache[stamp] = model
    return model


def set_active_model(key: str) -> None:
    """Select the ingest embedding model by registry key (repos.yaml driven).

    An unknown key falls back to the default with a warning rather than raising,
    so a typo in one client's config cannot abort a whole multi-client sync.
    """
    global _active_config, EMBEDDING_MODEL_NAME
    cfg = _REGISTRY_BY_KEY.get(key)
    if cfg is None:
        logger.warning("unknown embedding_model %r; falling back to %r", key, DEFAULT_MODEL_KEY)
        cfg = _REGISTRY_BY_KEY[DEFAULT_MODEL_KEY]
    _active_config = cfg
    EMBEDDING_MODEL_NAME = cfg["stamp"]


def active_stamp() -> str:
    """Stamp for the active ingest model — what freshly embedded chunks get tagged with."""
    return _active_config["stamp"]


def model_key_for_client(client: str, project_root=None) -> str:
    """Read a client's embedding_model key from its repos.yaml (default: minilm)."""
    try:
        from pathlib import Path
        import yaml
        root = Path(project_root) if project_root else Path(__file__).resolve().parent.parent
        with open(root / "clients" / client / "repos.yaml", encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
        key = str(data.get("embedding_model") or DEFAULT_MODEL_KEY).strip()
        return key or DEFAULT_MODEL_KEY
    except Exception:
        return DEFAULT_MODEL_KEY


def use_client_model(client: str, project_root=None) -> str:
    """Set the active ingest model from a client's repos.yaml; returns the key."""
    key = model_key_for_client(client, project_root)
    set_active_model(key)
    return key

_default_ef = None


def get_chromadb_ef():
    """Return the embedding function (default ONNX MiniLM, or the
    HIVEMIND_EMBED_MODEL sentence-transformers override).

    Cached as a singleton so the model loads only once per process.
    """
    global _default_ef
    if _default_ef is None:
        from chromadb.utils.embedding_functions import DefaultEmbeddingFunction
        # For the default (no custom model) path this IS the embedder — ONNX
        # MiniLM.  For a custom model it is only a placeholder bound to the
        # collection: every add/query passes explicit vectors from
        # _get_st_model, so this EF is never invoked to embed.  Returning the
        # lightweight default here (rather than a second copy of the custom
        # model) avoids the EF-type conflict ChromaDB raises when a collection's
        # persisted EF differs from the one supplied, and keeps memory flat.
        _default_ef = DefaultEmbeddingFunction()
    return _default_ef


def embed_texts(
    texts: list[str],
    batch_size: int = 256,
    verbose: bool = False,
    is_query: bool = False,
    *,
    model_stamp: str | None = None,
) -> list[list[float]]:
    """
    Compute embeddings for a list of texts with the active ingest model.

    The active model is set per client by populate/crawl from repos.yaml (or a
    legacy env override).  For the ``default`` (ONNX MiniLM) model this uses
    ChromaDB's embedding function; for a sentence-transformers model it embeds
    directly so the task prompt applies — the document prompt at ingest
    (``is_query=False``) and the query prompt for search (``is_query=True``).
    Batches internally to bound memory and show progress.
    """
    if not texts:
        return []

    cfg = _active_config if model_stamp is None else _REGISTRY_BY_STAMP[model_stamp]

    # sentence-transformers model — prompt-aware, normalized.
    if cfg["kind"] != "default":
        model = _load_st(cfg)
        prompt = cfg.get("query_prompt") if is_query else cfg.get("doc_prompt")
        embs = model.encode(
            texts,
            batch_size=batch_size,
            prompt_name=(prompt or None),
            normalize_embeddings=True,
            show_progress_bar=verbose,
        )
        return [e.tolist() for e in embs]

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
    embedding = embed_texts([text], is_query=True)[0]
    _query_embed_cache[text] = tuple(embedding)
    while len(_query_embed_cache) > QUERY_EMBED_CACHE_SIZE:
        _query_embed_cache.popitem(last=False)
    return list(embedding)


# ---------------------------------------------------------------------------
# Per-collection model routing (stamp-based)
#
# One MCP server process serves several clients, and different clients may be
# embedded with different models (e.g. a small client on a larger, higher-recall
# model while a very large one stays on the fast default because it is
# impractical to re-embed on a CPU-only box).  A global HIVEMIND_EMBED_MODEL
# cannot express that.  So the query path routes on each
# collection's stored ``embedding_model`` stamp instead: whatever a collection
# was ingested with is what its queries embed with.  Switching a client's model
# is then a data operation (restore a differently-stamped vector store) — no
# code or config change, which is what makes the swap reversible and safe.
#
# The registry maps a base stamp (the part before any ``+ctx`` suffix) to how
# that model is loaded and prompted.  An unknown stamp falls back to the ONNX
# MiniLM default — the historical behavior — so pre-existing stores keep working.
# ---------------------------------------------------------------------------

_routed_query_cache: OrderedDict = OrderedDict()  # (base stamp, text) -> tuple


def _base_stamp(stamp: str | None) -> str:
    """Strip the contextual-embedding suffix so 'X+ctx1' resolves like 'X'."""
    return (stamp or MINILM_STAMP).split("+", 1)[0]


def embed_query_for_stamp(stamp: str | None, text: str) -> list[float]:
    """Embed a query with the model a collection was ingested with.

    ``stamp`` is the collection's stored ``embedding_model``; unknown or missing
    stamps use the MiniLM default.  Resolves through the same registry and model
    cache as ingest, and caches per (model, text) so two models never collide on
    the same query text.
    """
    base = _base_stamp(stamp)
    key = (base, text)
    cached = _routed_query_cache.get(key)
    if cached is not None:
        _routed_query_cache.move_to_end(key)
        return list(cached)

    cfg = _REGISTRY_BY_STAMP.get(base) or _REGISTRY_BY_KEY[DEFAULT_MODEL_KEY]
    embedding = embed_texts([text], is_query=True, model_stamp=cfg["stamp"])[0]

    _routed_query_cache[key] = tuple(embedding)
    while len(_routed_query_cache) > QUERY_EMBED_CACHE_SIZE:
        _routed_query_cache.popitem(last=False)
    return list(embedding)
