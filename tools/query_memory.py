"""
Query Memory — Branch-aware semantic search

Searches the vector store (ChromaDB or JSON fallback) for chunks
semantically similar to the query.

Usage:
    python tools/query_memory.py --client acme --query "deploy audit service"
    python tools/query_memory.py --client acme --query "KV secret" --branch develop
    python tools/query_memory.py --client acme --query "rollout" --filter_type terraform
    python tools/query_memory.py --client acme --query "pipeline" --top_k 10
"""

import argparse
import json
import os
import re
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

# Force UTF-8 output on Windows to avoid charmap encoding errors
if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]

# ---------------------------------------------------------------------------
# Performance constants
# ---------------------------------------------------------------------------
HIGH_RELEVANCE_THRESHOLD = 0.8   # Score (0-1) considered "high quality"
JSON_SCORING_TIMEOUT_SECS = 30   # Hard timeout for JSON fallback scoring


# ---------------------------------------------------------------------------
# FlashRank cross-encoder reranker (lazy-loaded singleton)
# ---------------------------------------------------------------------------
_flashrank_ranker = None

# Reranker model is config-swappable (all FlashRank models run locally,
# free).  Default stays the low-latency ms-marco-MiniLM-L-12-v2; set
# HIVEMIND_RERANK_MODEL to e.g. "rank-T5-flan" for higher accuracy.
DEFAULT_RERANK_MODEL = "ms-marco-MiniLM-L-12-v2"


def _get_flashrank_ranker():
    """Lazy-initialize FlashRank ranker on first use.

    Uses module-level singleton to avoid reloading model per query.
    Model downloads ~50MB on first use to ~/.cache/flashrank/
    """
    global _flashrank_ranker
    if _flashrank_ranker is None:
        try:
            from flashrank import Ranker
            _flashrank_ranker = Ranker(
                model_name=os.environ.get(
                    "HIVEMIND_RERANK_MODEL", DEFAULT_RERANK_MODEL
                ).strip() or DEFAULT_RERANK_MODEL,
            )
        except ImportError:
            return None
        except Exception:
            return None
    return _flashrank_ranker


def _rerank_with_flashrank(
    query: str,
    results: list[dict],
    top_n: int = 5,
    text_field: str = "text",
) -> list[dict]:
    """Rerank results using FlashRank cross-encoder.

    Takes RRF-fused results and reranks them by true query-document
    relevance. Cross-encoder reads query+document together for each
    pair, scoring actual relevance rather than embedding similarity.

    Falls back to original RRF ordering if FlashRank unavailable.

    Args:
        query:      The original user query string
        results:    List of result dicts from RRF fusion
        top_n:      Number of results to return after reranking
        text_field: Field containing document text for reranking

    Returns:
        Reranked list of top_n results with flashrank_score field added.
        If FlashRank fails: returns original results[:top_n] unchanged.
    """
    if not results:
        return []

    ranker = _get_flashrank_ranker()
    if ranker is None:
        # FlashRank not available — graceful fallback to RRF ordering
        for r in results[:top_n]:
            r["retrieval_method"] = "hybrid_rrf_no_rerank"
        return results[:top_n]

    try:
        from flashrank import RerankRequest

        # Build FlashRank passages list
        # FlashRank expects: [{"id": ..., "text": ..., "meta": {...}}]
        passages = []
        for i, result in enumerate(results):
            text = result.get(text_field, "") or result.get("content", "")
            if not text:
                text = str(result.get("source_file", ""))
            passages.append({
                "id": i,
                "text": text[:2000],  # cap at 2000 chars — avoids OOM
                "meta": result,       # carry full result as metadata
            })

        if not passages:
            return results[:top_n]

        rerank_request = RerankRequest(query=query, passages=passages)
        reranked = ranker.rerank(rerank_request)

        # Rebuild results from reranked order
        output = []
        for item in reranked[:top_n]:
            original_result = item.get("meta", {})
            result = dict(original_result)
            result["flashrank_score"] = round(float(item.get("score", 0.0)), 6)
            result["retrieval_method"] = "hybrid_rrf_reranked"
            output.append(result)

        return output

    except Exception:
        # Any FlashRank error → fall back to RRF ordering silently
        for r in results[:top_n]:
            r["retrieval_method"] = "hybrid_rrf_no_rerank"
        return results[:top_n]


def _simple_relevance(query: str, text: str, file_path: str = "") -> float:
    """
    Compute a simple relevance score between query and text.
    Used when ChromaDB is not available.
    Returns a score between 0.0 and 1.0.
    """
    query_lower = query.lower()
    query_tokens = set(re.findall(r'\w+', query_lower))
    text_lower = text.lower()
    text_tokens = set(re.findall(r'\w+', text_lower))

    if not query_tokens:
        return 0.0

    # Jaccard-like overlap
    overlap = query_tokens & text_tokens
    score = len(overlap) / len(query_tokens)

    # Boost for exact phrase match in text
    if query_lower in text_lower:
        score = min(1.0, score + 0.3)

    # Boost for compound name match (e.g. "cd_deploy_env" as a whole)
    # Extract potential compound names from query (underscore/hyphen-joined)
    compound_names = re.findall(r'[a-z][a-z0-9]*(?:[_-][a-z0-9]+)+', query_lower)
    for name in compound_names:
        if name in text_lower:
            score = min(1.0, score + 0.4)
        if file_path and name in file_path.lower():
            score = min(1.0, score + 0.5)

    # Boost for file path match on any individual query token
    if file_path:
        fp_lower = file_path.lower()
        path_overlap = sum(1 for t in query_tokens if t in fp_lower and len(t) > 2)
        if path_overlap > 0:
            score = min(1.0, score + 0.15 * path_overlap)

    return round(min(1.0, score), 4)


def _filter_vector_files_by_branch(
    json_files: list[Path], branch: str | None
) -> list[Path]:
    """
    Pre-filter vector JSON files by branch name.

    Vector files follow the naming convention ``<repo>_<branch>.json``
    (e.g. ``acme-harness-pipelines_release_26_2.json``).  When a branch
    is specified we can skip loading files that clearly belong to other
    branches — this avoids parsing tens of megabytes of irrelevant data.

    Falls back to all files when no branch match is found so callers
    never receive an empty list accidentally.
    """
    if not branch or branch == "all":
        return json_files

    # Normalise branch slug for filename matching
    branch_slug = branch.replace("/", "_").replace("-", "_").lower()

    filtered = [
        f for f in json_files if branch_slug in f.stem.replace("-", "_").lower()
    ]

    # Fall back to all files if nothing matched (branch may be encoded
    # differently or the naming convention is non-standard).
    return filtered if filtered else json_files


# ---------------------------------------------------------------------------
# BM25 search index (cached per client for process lifetime)
# ---------------------------------------------------------------------------
_bm25_cache: dict = {}  # client -> (bm25_index, all_chunks)


def _tokenize_bm25(text: str, file_path: str = "") -> list[str]:
    """Tokenize text for BM25 with infrastructure-aware splitting.

    Splits on word boundaries and also expands hyphenated/underscored
    compound names (e.g. "tagging-service" -> ["tagging-service", "tagging", "service"])
    so that both exact compound matches and partial matches score well.
    """
    combined = text + " " + file_path
    tokens = re.findall(r'[a-zA-Z0-9][a-zA-Z0-9_-]*', combined.lower())
    expanded = []
    for t in tokens:
        expanded.append(t)
        parts = re.split(r'[-_]', t)
        if len(parts) > 1:
            expanded.extend(p for p in parts if len(p) > 1)
    return expanded


def _get_bm25_index(vectors_dir: Path):
    """Build or retrieve cached BM25 index for a vectors directory.

    On first call, loads all JSON vector files and builds a BM25Okapi
    index.  Subsequent calls return the cached index.

    Uses the full directory path as cache key so that test patches to
    PROJECT_ROOT produce isolated caches.
    """
    cache_key = str(vectors_dir)
    if cache_key in _bm25_cache:
        return _bm25_cache[cache_key]

    if not vectors_dir.exists():
        return None, []

    all_chunks = []
    for jf in sorted(vectors_dir.glob("*.json")):
        # Skip overlay manifest sidecars -- they are dicts, not chunk lists
        if jf.name.endswith(".manifest.json"):
            continue
        try:
            with open(jf, 'r', encoding='utf-8') as f:
                data = json.load(f)
                if isinstance(data, list):
                    all_chunks.extend(data)
        except (json.JSONDecodeError, OSError):
            continue

    if not all_chunks:
        return None, []

    tokenized = [
        _tokenize_bm25(
            c.get("text", ""),
            c.get("metadata", {}).get("file_path", ""),
        )
        for c in all_chunks
    ]

    from rank_bm25 import BM25Plus
    bm25 = BM25Plus(tokenized)
    _bm25_cache[cache_key] = (bm25, all_chunks)
    return bm25, all_chunks


# ---------------------------------------------------------------------------
# Reciprocal Rank Fusion (RRF)
# ---------------------------------------------------------------------------


def _reciprocal_rank_fusion(
    result_lists: list[list[dict]],
    k: int = 60,
    id_field: str = "chunk_id",
) -> list[dict]:
    """Merge multiple ranked result lists using Reciprocal Rank Fusion.

    Each result in each list must have an id_field (e.g. chunk_id).
    The fused list preserves all metadata from the highest-ranked
    occurrence of each document across all lists.

    Args:
        result_lists: List of ranked result lists. Each list is a list
                      of result dicts (with chunk_id, text, metadata etc)
        k:            RRF constant. k=60 is the proven industry default.
        id_field:     Field to use as unique document identifier.

    Returns:
        Single fused list sorted by descending RRF score,
        with rrf_score added to each result dict.
    """
    scores: dict[str, float] = {}
    best_result: dict[str, dict] = {}  # id -> best result dict

    for result_list in result_lists:
        for rank, result in enumerate(result_list):
            doc_id = (
                result.get(id_field)
                or result.get("source_file")
                or result.get("file_path")
                or str(rank)
            )
            scores[doc_id] = scores.get(doc_id, 0.0) + 1.0 / (k + rank + 1)
            # Keep the result dict from the highest-ranked occurrence
            if doc_id not in best_result or rank == 0:
                best_result[doc_id] = result

    # Build fused result list sorted by RRF score descending
    fused = []
    for doc_id, score in sorted(scores.items(), key=lambda x: x[1], reverse=True):
        result = dict(best_result[doc_id])
        result["rrf_score"] = round(score, 6)
        result["retrieval_method"] = "hybrid_rrf"
        fused.append(result)

    return fused


# ---------------------------------------------------------------------------
# ChromaDB caches (avoids 250ms+ PersistentClient creation per query)
# ---------------------------------------------------------------------------
_chromadb_clients: dict = {}  # vectors_path -> chromadb.PersistentClient
_chromadb_collections: dict = {}  # vectors_path -> {col_name: Collection}
_model_stamp_cache: dict = {}  # vectors_path -> embedding_model stamp (routing)


def _collection_model_stamp(collection) -> str | None:
    """Read the embedding_model stamp off one stored chunk, or None.

    The stamp records which model produced a collection's vectors, so the query
    must be embedded with the same one.  Read once per vector store and cached.
    """
    try:
        got = collection.get(limit=1, include=["metadatas"])
        metas = got.get("metadatas") or []
        if metas:
            return metas[0].get("embedding_model")
    except Exception:
        pass
    return None

# ---------------------------------------------------------------------------
# Branch overlay manifests (mtime-cached so the long-running MCP server
# notices rebuilds without restarting)
# ---------------------------------------------------------------------------
_overlay_manifest_cache: dict = {}  # vectors_path -> {col_name: (mtime_ns, manifest)}

# Extra base results requested when shadow filtering may consume hits
OVERLAY_BASE_RESULT_BUFFER = 10


def _get_overlay_manifest(vectors_path: str, col_name: str) -> tuple[dict | None, bool]:
    """Return (manifest, rebuilt) for a collection; manifest is None for plain ones.

    Re-stats the manifest file on every call (cheap) so a populate run
    that rebuilds an overlay is picked up by the next query.  `rebuilt`
    is True when the manifest changed (or disappeared) since it was last
    seen -- the signal that populate swapped the underlying collection
    and any cached Collection object is stale.
    """
    cache = _overlay_manifest_cache.setdefault(vectors_path, {})
    mpath = Path(vectors_path) / f"{col_name}.manifest.json"
    try:
        mtime = mpath.stat().st_mtime_ns
    except OSError:
        rebuilt = col_name in cache  # manifest removed -> rebuilt as full
        cache.pop(col_name, None)
        return None, rebuilt

    cached = cache.get(col_name)
    if cached is not None and cached[0] == mtime:
        return cached[1], False

    rebuilt = cached is not None  # manifest (re)written since last seen
    try:
        manifest = json.loads(mpath.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None, rebuilt
    if not isinstance(manifest, dict) or manifest.get("mode") != "overlay":
        manifest = None
    cache[col_name] = (mtime, manifest)
    return manifest, rebuilt


# ---------------------------------------------------------------------------
# Cross-branch content dedup
# ---------------------------------------------------------------------------
# An all-branch query (branch=None) fans out over every branch collection, so
# a file that is unchanged across branches comes back once PER branch. Those
# copies carry different chunk_ids (the id hashes in the branch name), so RRF
# never collapses them — one unchanged file can occupy every top-k slot and
# starve out other, more relevant files. Collapsing exact-content duplicates
# is pure redundancy removal (same text = same information), so it never costs
# recall, and it is client-agnostic: it keys on content, not on any client's
# branch names. For a branch-specific query there are no cross-branch copies,
# so this is a no-op there.

# Over-fetch factor for the keyword lane: a single file's branch-copies can
# fill the raw top-N, so pull a wider net before dedup + cut.
DEDUP_OVERFETCH = 5


def _dedup_by_content(results: list[dict], limit: int | None = None) -> list[dict]:
    """Collapse results with identical (repo, file_path, text).

    Input must be sorted best-first so the surviving representative is the
    highest-ranked copy. The branches the duplicates came from are recorded
    on ``also_in_branches`` for citation transparency. When *limit* is given,
    returns at most that many DISTINCT results.
    """
    seen: dict[tuple, dict] = {}
    out: list[dict] = []
    for r in results:
        key = (r.get("repo", ""), r.get("file_path", ""), r.get("text", ""))
        rep = seen.get(key)
        if rep is not None:
            br = r.get("branch")
            if br and br != rep.get("branch"):
                others = rep.setdefault("also_in_branches", [])
                if br not in others:
                    others.append(br)
            continue
        seen[key] = r
        out.append(r)
        if limit is not None and len(out) >= limit:
            break
    return out


def _retrieve_fused_candidates(
    client: str,
    query: str,
    branch: str = None,
    filter_type: str = None,
    n_candidates: int = 20,
) -> list[dict]:
    """
    Run hybrid retrieval (ChromaDB semantic + BM25 keyword) and fuse the
    two ranked lists with Reciprocal Rank Fusion.

    Returns the fused candidate list (top-20, pre-rerank) with rrf_score
    set on every result.  This is the shared stage-1+2 of the retrieval
    pipeline, reused by query_memory (single query) and query_expand
    (multi-query fan-out, which fuses candidates across variants before
    a single rerank pass).
    """
    mem_dir = PROJECT_ROOT / "memory" / client

    # ------------------------------------------------------------------
    # Phase 1: ChromaDB semantic search
    # ------------------------------------------------------------------
    chroma_results = []
    try:
        import chromadb
    except ImportError:
        chromadb = None

    # Only open ChromaDB when the client's vectors dir already exists.
    # PersistentClient CREATES the directory it is pointed at, so querying
    # a nonexistent/typo'd client would otherwise scaffold a junk
    # memory/<client>/vectors/ with an empty chroma.sqlite3.
    if chromadb is not None and (mem_dir / "vectors").is_dir():
        try:
            vectors_path = str(mem_dir / "vectors")
            if vectors_path not in _chromadb_clients:
                _chromadb_clients[vectors_path] = chromadb.PersistentClient(path=vectors_path)
            client_db = _chromadb_clients[vectors_path]

            # Cache collection objects to avoid repeated get_collection overhead
            if vectors_path not in _chromadb_collections:
                from ingest.fast_embed import get_chromadb_ef
                ef = get_chromadb_ef()
                col_map = {}
                for col_info in client_db.list_collections():
                    col_name = col_info.name if hasattr(col_info, 'name') else str(col_info)
                    col_map[col_name] = client_db.get_collection(col_name, embedding_function=ef)
                _chromadb_collections[vectors_path] = col_map

            col_map = _chromadb_collections[vectors_path]
            # __staging collections are mid-populate artifacts -- never query
            col_names = [n for n in col_map if not str(n).endswith("__staging")]

            # Filter collections by branch name when a branch is specified
            if branch and col_names:
                branch_slug = branch.replace("/", "_").replace("-", "_").lower()
                filtered = [n for n in col_names if branch_slug in n.replace("-", "_").lower()]
                if filtered:
                    col_names = filtered

            if col_names:
                from ingest.fast_embed import embed_query_for_stamp

                # Route on the collection's stored embedding_model stamp so the
                # query is embedded with the same model its vectors were — one
                # server can serve clients on different models this way.  The
                # stamp is read once per vector store and cached; embed_query_for_stamp
                # LRU-caches per (model, text), so re-issued phrasings stay free.
                stamp = _model_stamp_cache.get(vectors_path)
                if stamp is None:
                    stamp = _collection_model_stamp(col_map[col_names[0]]) or ""
                    _model_stamp_cache[vectors_path] = stamp
                query_embedding = embed_query_for_stamp(stamp, query)

                # Build where filter once — skip branch filter when collections
                # are already branch-specific (avoids redundant metadata scan)
                where_filter = {}
                if filter_type:
                    where_filter["file_type"] = filter_type

                query_args = where_filter if where_filter else None
                base_n = max(n_candidates, 20)

                # Build query plans: each branch-matched collection is queried
                # as-is; overlay collections (manifest present) additionally
                # query their base, hiding shadowed files.  All-branch queries
                # (branch=None) never expand to bases -- unchanged behavior.
                # Plan tuple: (collection, n_results, shadow_set, branch_label)
                # where branch_label is set only for base-of-overlay queries.
                query_plans = []
                for name in col_names:
                    manifest, rebuilt = _get_overlay_manifest(vectors_path, name)
                    if rebuilt:
                        # populate swapped the collection underneath us --
                        # the cached Collection object points at a deleted
                        # collection and must be re-fetched
                        try:
                            from ingest.fast_embed import get_chromadb_ef
                            col_map[name] = client_db.get_collection(
                                name, embedding_function=get_chromadb_ef())
                        except Exception:
                            pass
                    query_plans.append((col_map[name], base_n, None, None))
                    if not branch or not manifest:
                        continue
                    base_col = col_map.get(manifest.get("base_collection", ""))
                    if base_col is None:
                        continue
                    shadow = set(manifest.get("shadowed_files") or [])
                    n_results = base_n + (OVERLAY_BASE_RESULT_BUFFER if shadow else 0)
                    query_plans.append((base_col, n_results, shadow, branch))

                def _query_one(plan):
                    """Query one collection per its plan. Returns (hits, is_base)."""
                    collection, n_results, shadow, branch_label = plan
                    try:
                        results = collection.query(
                            query_embeddings=[query_embedding],
                            n_results=n_results,
                            where=query_args,
                        )
                    except Exception:
                        return [], branch_label is not None

                    hits = []
                    if results and results.get("documents"):
                        docs = results["documents"][0]
                        metas = results["metadatas"][0] if results.get("metadatas") else [{}] * len(docs)
                        distances = results["distances"][0] if results.get("distances") else [0] * len(docs)

                        for doc, meta, dist in zip(docs, metas, distances):
                            rel = max(0.0, 1.0 - dist)
                            fp = meta.get("file_path", "")
                            rp = meta.get("repo", "")
                            br = meta.get("branch", "default")
                            ls = meta.get("line_start")
                            if shadow is not None and fp in shadow:
                                # Overlay (or deletion) owns this file -- the
                                # base version must not leak into the branch
                                continue
                            hit = {
                                "text": doc,
                                "file_path": fp,
                                "repo": rp,
                                "branch": br,
                                "relevance": round(rel, 4),
                                "relevance_pct": round(rel * 100, 1),
                                "chunk_index": meta.get("chunk_index", 0),
                                "file_type": meta.get("file_type", "unknown"),
                                "line_start": int(ls) if ls is not None else None,
                                "source_citation": f"[Source: {fp} | repo: {rp} | branch: {br} | relevance: {round(rel * 100, 1)}%]",
                            }
                            if branch_label is not None:
                                # Shared content served from the base for a
                                # branch query: label with the queried branch,
                                # keep the true origin in inherited_from
                                hit["branch"] = branch_label
                                hit["inherited_from"] = br
                                hit["source_citation"] = (
                                    f"[Source: {fp} | repo: {rp} | "
                                    f"branch: {branch_label} (shared with {br}) | "
                                    f"relevance: {round(rel * 100, 1)}%]")
                            hits.append(hit)
                    return hits, branch_label is not None

                # Query all plans in parallel
                own_results, base_results = [], []
                with ThreadPoolExecutor(max_workers=min(len(query_plans), 16)) as pool:
                    for hits, is_base in pool.map(_query_one, query_plans):
                        (base_results if is_base else own_results).extend(hits)

                # Prefer-overlay dedupe: if the same file appears in both the
                # overlay and its base, the overlay hit wins.  Keeps the read
                # path correct even before the next populate refreshes the
                # manifest after an incremental sync.
                if base_results:
                    own_keys = {(h["repo"], h["file_path"]) for h in own_results}
                    base_results = [
                        h for h in base_results
                        if (h["repo"], h["file_path"]) not in own_keys
                    ]

                all_results = own_results + base_results

                # Sort by relevance, collapse cross-branch duplicate content
                # (frees slots a single unchanged file would otherwise take
                # once per branch), then keep top-20 for RRF fusion.
                all_results.sort(key=lambda r: r["relevance_pct"], reverse=True)
                chroma_results = _dedup_by_content(all_results, limit=20)
        except Exception:
            chroma_results = []

    # ------------------------------------------------------------------
    # Phase 2: BM25 keyword search
    #
    # Primary path: persisted SQLite FTS5 index (ingest/bm25_fts.py) —
    # zero resident RAM, incremental refresh, survives process restarts.
    # Legacy path: in-RAM rank_bm25 over all JSON files, kept only as a
    # fallback for Pythons without FTS5 or an unreadable index.
    # ------------------------------------------------------------------
    bm25_results = []
    fts_results = None
    try:
        from ingest.bm25_fts import search_fts
        # Over-fetch: a file's branch-copies can fill the raw top-20, so pull
        # a wider net and collapse duplicate content down to a distinct top-20.
        fts_results = search_fts(
            mem_dir / "vectors", query,
            branch=branch, filter_type=filter_type, limit=20 * DEDUP_OVERFETCH,
        )
    except Exception:
        fts_results = None

    if fts_results is not None:
        bm25_results = _dedup_by_content(fts_results, limit=20)
        bm25 = None  # FTS answered — skip the in-RAM fallback entirely
    else:
        bm25, all_chunks = _get_bm25_index(mem_dir / "vectors")
    if bm25 is not None:
        query_tokens = _tokenize_bm25(query)
        scores = bm25.get_scores(query_tokens)

        # Build scored results with branch/type filtering
        scored: list[tuple] = []
        for i in range(len(all_chunks)):
            if scores[i] <= 0:
                continue
            meta = all_chunks[i].get("metadata", {})
            if branch and meta.get("branch") != branch:
                continue
            if filter_type and meta.get("file_type") != filter_type:
                continue
            scored.append((scores[i], i))

        if scored:
            scored.sort(key=lambda x: x[0], reverse=True)
            # Over-fetch, then collapse cross-branch duplicate content below
            # so a distinct top-20 survives (same rationale as the FTS lane).
            scored = scored[:20 * DEDUP_OVERFETCH]

            max_score = scored[0][0]
            for score, idx in scored:
                chunk = all_chunks[idx]
                meta = chunk.get("metadata", {})
                fp = meta.get("file_path", "")
                rp = meta.get("repo", "")
                br = meta.get("branch", "default")
                ls = meta.get("line_start")
                rel_pct = round((score / max_score) * 100, 1) if max_score > 0 else 0
                bm25_results.append({
                    "text": chunk.get("text", ""),
                    "file_path": fp,
                    "repo": rp,
                    "branch": br,
                    "relevance": round(rel_pct / 100, 4),
                    "relevance_pct": rel_pct,
                    "chunk_index": meta.get("chunk_index", 0),
                    "file_type": meta.get("file_type", "unknown"),
                    "line_start": int(ls) if ls is not None else None,
                    "source_citation": f"[Source: {fp} | repo: {rp} | branch: {br} | relevance: {rel_pct}%]",
                })
        bm25_results = _dedup_by_content(bm25_results, limit=20)

    # ------------------------------------------------------------------
    # Phase 3: Reciprocal Rank Fusion
    # ------------------------------------------------------------------
    if chroma_results and bm25_results:
        fused = _reciprocal_rank_fusion([chroma_results, bm25_results])
        # The two lanes may keep different branch representatives of the same
        # file (distinct chunk_ids), so RRF can still surface both — collapse
        # any that slipped through before handing candidates to the reranker.
        fused = _dedup_by_content(fused)
        # Keep top-N for reranker input (more candidates = better reranking)
        return fused[:n_candidates]
    elif chroma_results:
        # BM25 unavailable — return ChromaDB results with RRF metadata
        for rank, r in enumerate(chroma_results):
            r["rrf_score"] = round(1.0 / (60 + rank + 1), 6)
            r["retrieval_method"] = "hybrid_rrf"
        return chroma_results[:n_candidates]
    elif bm25_results:
        # ChromaDB unavailable — return BM25 results with RRF metadata
        for rank, r in enumerate(bm25_results):
            r["rrf_score"] = round(1.0 / (60 + rank + 1), 6)
            r["retrieval_method"] = "hybrid_rrf"
        return bm25_results[:n_candidates]
    else:
        return []


# ---------------------------------------------------------------------------
# Confidence-gated retrieval: quality labels derived from flashrank_score
# ---------------------------------------------------------------------------
# The reranker (ms-marco-MiniLM-L-12-v2) emits sigmoid scores in (0, 1)
# with a strongly bimodal distribution on infra content: genuine matches
# land well above 0.5 while vocabulary-mismatch noise sits below ~0.05.
# Thresholds are env-tunable because HIVEMIND_RERANK_MODEL is swappable
# and other rerankers have different score distributions.
DEFAULT_QUALITY_HIGH_THRESHOLD = 0.50
DEFAULT_QUALITY_LOW_THRESHOLD = 0.05


def _quality_thresholds() -> tuple[float, float]:
    """Return (high, low) flashrank_score thresholds, env-overridable."""
    def _read(env_name: str, default: float) -> float:
        try:
            return float(os.environ.get(env_name, "").strip() or default)
        except ValueError:
            return default

    high = _read("HIVEMIND_RERANK_HIGH_THRESHOLD", DEFAULT_QUALITY_HIGH_THRESHOLD)
    low = _read("HIVEMIND_RERANK_LOW_THRESHOLD", DEFAULT_QUALITY_LOW_THRESHOLD)
    if low > high:
        low = high
    return high, low


def _annotate_retrieval_quality(results: list[dict]) -> list[dict]:
    """Add a retrieval_quality label (high/medium/low/unscored) per result.

    Gating contract for agents:
      high     — trust the hit; cite it directly
      medium   — usable but verify against the file before strong claims
      low      — likely vocabulary mismatch; widen with query_expand or
                 decompose the question instead of answering from this hit
      unscored — reranker unavailable (retrieval_method ends in
                 no_rerank); treat as medium at best
    """
    high, low = _quality_thresholds()
    for r in results:
        score = r.get("flashrank_score")
        if score is None:
            r["retrieval_quality"] = "unscored"
        elif score >= high:
            r["retrieval_quality"] = "high"
        elif score >= low:
            r["retrieval_quality"] = "medium"
        else:
            r["retrieval_quality"] = "low"
    return results


def keyword_candidates(client: str, query: str, branch: str | None, filter_type: str | None,
                       top_k: int) -> list[dict]:
    """A bounded fallback for slow model startup, never a scored semantic answer."""
    from ingest.bm25_fts import DB_FILENAME, search_fts

    memory = (PROJECT_ROOT / "memory").resolve()
    vectors = (memory / client / "vectors").resolve()
    if vectors.parent.parent != memory or vectors.parent.name != client:
        raise ValueError("Invalid client directory")
    if top_k <= 0 or not (vectors / DB_FILENAME).is_file():
        return []
    rows = search_fts(vectors, query,
                      branch=branch, filter_type=filter_type, limit=20 * DEDUP_OVERFETCH)
    if not rows:
        return []
    results = _dedup_by_content(rows, limit=top_k)
    for row in results:
        row["retrieval_method"] = "bm25_timeout_fallback"
        row["retrieval_quality"] = "unscored"
    return results


def query_memory(
    client: str,
    query: str,
    branch: str = None,
    filter_type: str = None,
    top_k: int = 5,
) -> list[dict]:
    """
    Search the vector store for chunks matching the query.

    Pipeline: ChromaDB + BM25 (top-20 each) → RRF fusion (k=60) →
    FlashRank cross-encoder rerank → top_k with quality labels.

    Args:
        client: Client name.
        query: Search query text.
        branch: Optional branch filter.
        filter_type: Optional file type filter (e.g., "terraform", "pipeline").
        top_k: Number of results to return.

    Returns:
        List of result dicts with keys:
            text, file_path, repo, branch, relevance_pct, chunk_index, file_type,
            rrf_score, flashrank_score, retrieval_method,
            retrieval_quality  (high/medium/low/unscored — confidence gate),
            source_citation  (pre-formatted citation string for agent responses)
    """
    candidates = _retrieve_fused_candidates(
        client, query, branch=branch, filter_type=filter_type,
        n_candidates=max(top_k, 20),
    )
    if not candidates:
        return []
    reranked = _rerank_with_flashrank(query, candidates, top_n=top_k)
    return _annotate_retrieval_quality(reranked)


def main():
    parser = argparse.ArgumentParser(description="HiveMind Memory Query — semantic search")
    parser.add_argument("--client", required=True, help="Client name")
    parser.add_argument("--query", required=True, help="Search query")
    parser.add_argument("--branch", default=None, help="Branch filter")
    parser.add_argument("--filter_type", default=None, help="File type filter")
    parser.add_argument("--top_k", type=int, default=5, help="Number of results")
    args = parser.parse_args()

    results = query_memory(
        client=args.client,
        query=args.query,
        branch=args.branch,
        filter_type=args.filter_type,
        top_k=args.top_k,
    )

    if not results:
        print("No results found.")
        return

    # Print timeout warning if present
    if results and results[0].get("_warning"):
        print(f"⚠️  {results[0]['_warning']}\n")

    print(f"Found {len(results)} results:\n")
    for i, r in enumerate(results, 1):
        quality = r.get("retrieval_quality", "unscored")
        fr_score = r.get("flashrank_score")
        fr_str = f" | flashrank: {fr_score}" if fr_score is not None else ""
        print(f"--- Result {i} (relevance: {r['relevance_pct']}% | quality: {quality}{fr_str}) ---")
        print(f"File: {r['file_path']}")
        print(f"Repo: {r['repo']} | Branch: {r['branch']} | Type: {r['file_type']}")
        line_start = r.get('line_start')
        print(f"Line Start: {line_start}")
        print(f"Text: {r['text'][:200]}...")
        print()


if __name__ == "__main__":
    main()

