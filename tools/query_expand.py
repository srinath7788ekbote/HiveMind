"""
Query Expand — Multi-query retrieval with an enforced iteration budget

Turns the prose instruction "widen KB search with alternative names" into
a real tool.  The calling agent supplies up to MAX_VARIANTS reformulations
of the original query — decomposed sub-questions for multi-hop questions,
or a HyDE-style hypothetical infra doc passage for vocabulary mismatch —
and this tool executes all of them in one budgeted pass:

    1. Hybrid retrieval (ChromaDB + BM25 + RRF) per query variant
    2. Cross-variant Reciprocal Rank Fusion at chunk granularity
    3. One FlashRank rerank pass against the ORIGINAL query
    4. Confidence gating (retrieval_quality per result)

The budget is enforced in code, not prose: variants beyond MAX_VARIANTS
are dropped and reported, and the tool never recurses — one call is one
retrieval round.  This keeps multi-hop retrieve→reason→retrieve loops
from running away on cost.

When to use: only after a plain query_memory call came back with
retrieval_quality low (vocabulary mismatch) or the question is genuinely
multi-hop.  For single-hop questions with good vocabulary overlap, plain
query_memory is cheaper and just as accurate.

Usage:
    python tools/query_expand.py --client acme --query "how does the app get its db password" \
        --variants "key vault secret database connection string" "spring datasource credentials"
"""

import argparse
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

# Force UTF-8 output on Windows to avoid charmap encoding errors
if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]

from tools.query_memory import (
    _annotate_retrieval_quality,
    _reciprocal_rank_fusion,
    _rerank_with_flashrank,
    _retrieve_fused_candidates,
)

# ---------------------------------------------------------------------------
# Budget — enforced in code, not agent prose
# ---------------------------------------------------------------------------
MAX_VARIANTS = 4                       # hard cap on variant queries per call
MAX_TOTAL_QUERIES = MAX_VARIANTS + 1   # variants + the original query
RERANK_CANDIDATE_POOL = 20             # fused candidates fed to the reranker


def _fusion_key(result: dict) -> str:
    """Chunk-level identity for cross-variant fusion.

    The generic RRF helper falls back to file_path as the document id,
    which would collapse different chunks of the same file.  Fuse at
    (repo, file, branch, chunk) granularity instead.
    """
    return "|".join((
        str(result.get("repo", "")),
        str(result.get("file_path", "")),
        str(result.get("branch", "")),
        str(result.get("chunk_index", "")),
    ))


def _normalize_variants(query: str, variants: list | None) -> tuple[list[str], list[str]]:
    """Clean, dedupe, and budget-clip the variant list.

    Returns (variants_used, variants_dropped_over_budget).
    """
    cleaned: list[str] = []
    seen = {query.strip().lower()}
    for v in variants or []:
        if not isinstance(v, str):
            continue
        v = v.strip()
        if not v:
            continue
        key = v.lower()
        if key in seen:
            continue
        seen.add(key)
        cleaned.append(v)
    return cleaned[:MAX_VARIANTS], cleaned[MAX_VARIANTS:]


def _rerank_max_over_queries(
    all_queries: list[str],
    candidates: list[dict],
    top_k: int,
) -> list[dict] | None:
    """Score every candidate against every query; keep the max per chunk.

    Reranking only against the original query would re-penalize exactly
    the vocabulary-mismatch hits the expansion recovered (the cross-
    encoder can't connect "copies of the service" to "replicas" any
    better than the retriever could).  Scoring against each variant too
    lets a hit prove its relevance to ANY interpretation the agent asked
    for; matched_query records which one it was.

    Returns the top_k results sorted by best score, or None when the
    reranker is unavailable (caller falls back to fused RRF order).
    """
    best: dict[str, dict] = {}  # fusion_key -> best-scoring result
    for q in all_queries:
        reranked = _rerank_with_flashrank(q, candidates, top_n=len(candidates))
        for r in reranked:
            score = r.get("flashrank_score")
            if score is None:
                return None  # reranker unavailable
            key = r.get("_fusion_key", "")
            prev = best.get(key)
            if prev is None or score > prev["flashrank_score"]:
                r["matched_query"] = q
                best[key] = r
    ranked = sorted(
        best.values(), key=lambda r: r["flashrank_score"], reverse=True
    )
    return ranked[:top_k]


def query_expand(
    client: str,
    query: str,
    variants: list = None,
    branch: str = None,
    filter_type: str = None,
    top_k: int = 5,
) -> dict:
    """
    Multi-query retrieval: fan the original query plus agent-supplied
    variants out over hybrid retrieval, fuse across variants with RRF,
    rerank against all queries (max score wins), and confidence-gate.

    Args:
        client: Client name.
        query: The original user question.
        variants: Up to MAX_VARIANTS reformulations — decomposed
            sub-questions and/or a HyDE-style hypothetical doc passage.
            Extras beyond the budget are dropped and reported.
        branch: Optional branch filter.
        filter_type: Optional file type filter.
        top_k: Number of results to return.

    Returns:
        dict with keys:
            query, variants_used, variants_dropped_over_budget,
            budget (queries_executed, per-variant hit counts),
            retrieval_quality (best label across results),
            results (query_memory-shaped, each with retrieval_quality and
                matched_query — the query variant that scored it highest),
            guidance (what the calling agent should do next)
    """
    used, dropped = _normalize_variants(query, variants)
    all_queries = [query.strip()] + used

    def _retrieve(q: str) -> list[dict]:
        try:
            return _retrieve_fused_candidates(
                client, q, branch=branch, filter_type=filter_type,
                n_candidates=RERANK_CANDIDATE_POOL,
            )
        except Exception:
            return []

    with ThreadPoolExecutor(max_workers=min(len(all_queries), MAX_TOTAL_QUERIES)) as pool:
        per_query = list(pool.map(_retrieve, all_queries))

    budget = {
        "max_variants": MAX_VARIANTS,
        "queries_executed": len(all_queries),
        "per_query_hit_counts": {
            q: len(hits) for q, hits in zip(all_queries, per_query)
        },
    }

    result_lists = [lst for lst in per_query if lst]
    if not result_lists:
        return {
            "query": query,
            "variants_used": used,
            "variants_dropped_over_budget": dropped,
            "budget": budget,
            "retrieval_quality": "no_results",
            "results": [],
            "guidance": (
                "No results for the original query or any variant — the KB "
                "likely does not index this content. Do not invent an answer; "
                "try search_files or check the client/branch context."
            ),
        }

    # Cross-variant fusion at chunk granularity, then rerank each
    # candidate against every query and keep its best score.
    for lst in result_lists:
        for r in lst:
            r["_fusion_key"] = _fusion_key(r)
    fused = _reciprocal_rank_fusion(result_lists, id_field="_fusion_key")
    candidates = fused[:RERANK_CANDIDATE_POOL]
    reranked = _rerank_max_over_queries(all_queries, candidates, top_k)
    if reranked is None:
        # Reranker unavailable — standard single-pass fallback keeps the
        # fused RRF order and tags results hybrid_rrf_no_rerank.
        reranked = _rerank_with_flashrank(query, candidates, top_n=top_k)
    results = _annotate_retrieval_quality(reranked)
    for r in results:
        r.pop("_fusion_key", None)

    qualities = [r.get("retrieval_quality") for r in results]
    if "high" in qualities:
        best = "high"
        guidance = "High-confidence hits found — cite them directly."
    elif "medium" in qualities:
        best = "medium"
        guidance = (
            "Only medium-confidence hits — verify against the cited files "
            "before making strong claims."
        )
    elif "unscored" in qualities:
        best = "unscored"
        guidance = (
            "Reranker unavailable — treat results as medium confidence at best."
        )
    else:
        best = "low"
        guidance = (
            "All hits are low-confidence even after expansion — the KB likely "
            "lacks this content. Do NOT answer from these results; state the "
            "gap and suggest search_files or a different client/branch."
        )

    return {
        "query": query,
        "variants_used": used,
        "variants_dropped_over_budget": dropped,
        "budget": budget,
        "retrieval_quality": best,
        "results": results,
        "guidance": guidance,
    }


def main():
    parser = argparse.ArgumentParser(
        description="HiveMind Query Expand — budgeted multi-query retrieval"
    )
    parser.add_argument("--client", required=True, help="Client name")
    parser.add_argument("--query", required=True, help="Original search query")
    parser.add_argument(
        "--variants", nargs="*", default=[],
        help=f"Up to {MAX_VARIANTS} query reformulations (HyDE passage or sub-questions)",
    )
    parser.add_argument("--branch", default=None, help="Branch filter")
    parser.add_argument("--filter_type", default=None, help="File type filter")
    parser.add_argument("--top_k", type=int, default=5, help="Number of results")
    args = parser.parse_args()

    result = query_expand(
        client=args.client,
        query=args.query,
        variants=args.variants,
        branch=args.branch,
        filter_type=args.filter_type,
        top_k=args.top_k,
    )

    print(f"Query: {result['query']}")
    print(f"Variants used: {result['variants_used']}")
    if result["variants_dropped_over_budget"]:
        print(f"Dropped (over budget): {result['variants_dropped_over_budget']}")
    print(f"Overall quality: {result['retrieval_quality']}")
    print(f"Guidance: {result['guidance']}\n")

    for i, r in enumerate(result["results"], 1):
        quality = r.get("retrieval_quality", "unscored")
        print(f"--- Result {i} (quality: {quality} | flashrank: {r.get('flashrank_score')}) ---")
        print(f"File: {r['file_path']}")
        print(f"Repo: {r['repo']} | Branch: {r['branch']} | Type: {r['file_type']}")
        print(f"Text: {r['text'][:200]}...")
        print()

    if not result["results"]:
        print("No results found.")
    print(json.dumps(result["budget"], indent=2))


if __name__ == "__main__":
    main()
