"""
Dependency Query — Graph-first, vector-second lane for DEPENDENCY intent

For "what depends on X / what breaks if I change X / blast radius"
questions, graph traversal beats vector search: the relationship graph
(graph.sqlite) holds the actual dependency edges, while semantic search
only finds textually similar chunks.  This tool wires that routing into
code instead of agent prose:

    PRIMARY   — query_graph traversal (nodes + edges, BFS to depth N)
    SECONDARY — one budgeted query_memory call to attach supporting
                chunks (citations + confidence gating) for the entity

If the entity is not in the graph, the tool falls back to vector-only
results but says so explicitly (primary_source: "vector_fallback") so
the calling agent treats the answer as unconfirmed dependency data.

Usage:
    python tools/dependency_query.py --client acme --entity "audit-service"
    python tools/dependency_query.py --client acme --entity "rollout_k8s" --direction in --depth 2
"""

import argparse
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

# Force UTF-8 output on Windows to avoid charmap encoding errors
if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]

from tools.query_graph import query_graph
from tools.query_memory import query_memory

# Budget: enrichment is exactly one vector lookup — the graph is the
# primary source and must not be drowned in speculative chunk fetches.
MAX_VECTOR_LOOKUPS = 1


def dependency_query(
    client: str,
    entity: str,
    direction: str = "both",
    depth: int = 2,
    branch: str = None,
    top_k_chunks: int = 5,
) -> dict:
    """
    Graph-first dependency lookup with vector enrichment.

    Args:
        client: Client name.
        entity: Entity name or ID to analyze (service, secret, resource...).
        direction: "out" (dependencies), "in" (dependents), or "both".
        depth: Graph traversal depth (default 2 — direct + transitive).
        branch: Optional branch filter.
        top_k_chunks: Supporting chunks to attach from vector search.

    Returns:
        dict with keys:
            entity, primary_source ("graph" | "vector_fallback"),
            graph (query_graph output: matched_ids, nodes, edges),
            supporting_chunks (query_memory results with retrieval_quality),
            guidance, summary
    """
    graph_result = query_graph(
        client=client, entity=entity,
        direction=direction, depth=depth, branch=branch,
    )
    graph_hit = (
        not graph_result.get("error")
        and bool(graph_result.get("nodes") or graph_result.get("edges"))
    )

    # Secondary lane: a single budgeted vector call.  On a graph hit it
    # only decorates the answer with citable file content; on a miss it
    # becomes the (clearly labelled) fallback.
    try:
        supporting_chunks = query_memory(
            client=client, query=entity, branch=branch, top_k=top_k_chunks,
        )
    except Exception:
        supporting_chunks = []

    if graph_hit:
        primary_source = "graph"
        nodes = graph_result.get("nodes", [])
        edges = graph_result.get("edges", [])
        summary = (
            f"Graph traversal from '{entity}' "
            f"(direction={direction}, depth={depth}): "
            f"{len(nodes)} connected entities via {len(edges)} edges."
        )
        guidance = (
            "Graph edges are the authoritative dependency data — base the "
            "blast-radius answer on them. supporting_chunks are enrichment "
            "for citations only. For risk classification of this radius, "
            "follow up with impact_analysis."
        )
    else:
        primary_source = "vector_fallback"
        graph_error = graph_result.get("error") or "no nodes/edges matched"
        summary = (
            f"'{entity}' not found in the dependency graph ({graph_error}); "
            f"returning vector search results only."
        )
        chunk_qualities = {c.get("retrieval_quality") for c in supporting_chunks}
        if supporting_chunks and chunk_qualities <= {"low"}:
            guidance = (
                "Graph miss AND all vector hits are low-confidence — the KB "
                "has no reliable dependency data for this entity. Do NOT "
                "state dependencies from these chunks; try query_expand with "
                "alternative entity names, or get_entity to find the exact id."
            )
        else:
            guidance = (
                "Vector-only results — these show where the entity is "
                "mentioned, NOT confirmed dependency edges. Verify any "
                "dependency claim against the cited files, or retry with the "
                "exact entity id from get_entity."
            )

    return {
        "entity": entity,
        "primary_source": primary_source,
        "graph": graph_result,
        "supporting_chunks": supporting_chunks,
        "vector_budget": {
            "max_lookups": MAX_VECTOR_LOOKUPS,
            "lookups_executed": 1,
        },
        "guidance": guidance,
        "summary": summary,
    }


def main():
    parser = argparse.ArgumentParser(
        description="HiveMind Dependency Query — graph-first dependency lane"
    )
    parser.add_argument("--client", required=True, help="Client name")
    parser.add_argument("--entity", required=True, help="Entity name or ID")
    parser.add_argument("--direction", default="both", choices=["out", "in", "both"],
                        help="Traversal direction")
    parser.add_argument("--depth", type=int, default=2, help="Traversal depth")
    parser.add_argument("--branch", default=None, help="Branch filter")
    parser.add_argument("--top_k_chunks", type=int, default=5,
                        help="Supporting chunks to attach")
    args = parser.parse_args()

    result = dependency_query(
        client=args.client,
        entity=args.entity,
        direction=args.direction,
        depth=args.depth,
        branch=args.branch,
        top_k_chunks=args.top_k_chunks,
    )

    print(result["summary"])
    print(f"Primary source: {result['primary_source']}")
    print(f"Guidance: {result['guidance']}\n")

    graph = result["graph"]
    if graph.get("edges"):
        print(f"Edges ({len(graph['edges'])}):")
        for edge in graph["edges"]:
            print(f"  {edge['source']} --{edge['edge_type']}--> {edge['target']}")
    if graph.get("nodes"):
        print(f"\nNodes ({len(graph['nodes'])}):")
        for node in graph["nodes"]:
            print(f"  [{node['node_type']}] {node['id']} — {node['file']}")

    if result["supporting_chunks"]:
        print(f"\nSupporting chunks ({len(result['supporting_chunks'])}):")
        for c in result["supporting_chunks"]:
            print(f"  {c.get('source_citation', c.get('file_path', ''))} "
                  f"(quality: {c.get('retrieval_quality', 'unscored')})")


if __name__ == "__main__":
    main()
