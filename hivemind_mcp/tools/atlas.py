"""
Atlas estate-graph tools — MCP-to-MCP bridge.

Thin async wrappers that proxy calls to the Atlas MCP server running as a
subprocess (`atlas mcp`). Atlas is HiveMind one level up: it joins repos,
pipelines, image digests, clusters, secrets and monitors into one
bitemporal, provenance-tracked graph across the whole estate, and every
answer carries which source claimed it and how confident to be.

Use these for STRUCTURAL / DEPENDENCY / "built vs running" questions where a
cited graph traversal beats semantic search — then confirm the file contents
with HiveMind's own `query_memory` / `read_file`. Registered by the loop in
hivemind_server.py.

Note: Atlas projects a GLOBAL graph (all clients). Entities resolve by full
URN (e.g. `atlas:service:<client>/<name>`) or a unique name; a bare name that
several clients share is ambiguous — pass the URN in that case.
"""

from hivemind_mcp.atlas_bridge import get_atlas_bridge


async def hivemind_atlas_deployment_chain(service: str) -> str:
    """Trace a service repo -> CI pipeline -> image@digest -> cluster -> monitoring.

    The full deployment spine for a service, with each link's provenance and
    confidence. Where the chain breaks (a missing image, an unmonitored
    workload) it is reported, not skipped.

    Args:
        service: Service name or full Atlas URN (atlas:service:<client>/<name>).
    """
    return await get_atlas_bridge().call_tool("atlas_deployment_chain", {"service": service})


async def hivemind_atlas_blast_radius(entity: str, depth: int = 2) -> str:
    """What else is affected if this entity changes or breaks.

    Args:
        entity: Entity name or full Atlas URN.
        depth: How many hops to traverse (default 2).
    """
    return await get_atlas_bridge().call_tool(
        "atlas_blast_radius", {"entity": entity, "depth": depth}
    )


async def hivemind_atlas_monitors_for(service: str) -> str:
    """Observability coverage for a service — New Relic entities, alert
    conditions, and the gaps.

    Args:
        service: Service name or full Atlas URN.
    """
    return await get_atlas_bridge().call_tool("atlas_monitors_for", {"service": service})


async def hivemind_atlas_secret_flow(service: str) -> str:
    """Trace a service's secret lifecycle across the estate: shared vault ->
    per-environment vault -> Kubernetes secret -> pod env var. References
    only — Atlas never stores secret values.

    Args:
        service: Service name or full Atlas URN.
    """
    return await get_atlas_bridge().call_tool("atlas_secret_flow", {"service": service})


async def hivemind_atlas_describe(entity: str) -> str:
    """Everything Atlas currently knows about one entity, with provenance and
    confidence on every claim.

    Args:
        entity: Entity name or full Atlas URN (atlas:<type>:<...>). Prefer the
            full URN when a bare name may be shared across clients.
    """
    return await get_atlas_bridge().call_tool("atlas_describe", {"entity": entity})


async def hivemind_atlas_query_graph(
    node_type: str = "",
    edge_type: str = "",
    search: str = "",
    limit: int = 50,
) -> str:
    """Filtered listing of Atlas graph nodes or edges (authoritative estate graph).

    Args:
        node_type: Restrict to this entity type (e.g. service, pipeline, image).
        edge_type: Restrict to this relationship type (e.g. DEPLOYS, RUNS_IMAGE).
        search: Substring to match in node ids/labels.
        limit: Max rows to return (default 50).
    """
    args: dict = {"limit": limit}
    if node_type:
        args["node_type"] = node_type
    if edge_type:
        args["edge_type"] = edge_type
    if search:
        args["search"] = search
    return await get_atlas_bridge().call_tool("query_graph", args)


async def hivemind_atlas_dependency_query(
    entity: str,
    direction: str = "downstream",
    depth: int = 2,
) -> str:
    """Dependencies of an entity in either direction, over the estate graph.

    Args:
        entity: Entity name or full Atlas URN.
        direction: "downstream" (what it depends on) or "upstream" (what
            depends on it).
        depth: How many hops to traverse (default 2).
    """
    return await get_atlas_bridge().call_tool(
        "dependency_query",
        {"entity": entity, "direction": direction, "depth": depth},
    )


async def hivemind_atlas_impact_analysis(entity: str, depth: int = 2) -> str:
    """Impact of a change to an entity, over the estate graph (Atlas projection).

    Args:
        entity: Entity name or full Atlas URN.
        depth: How many hops to traverse (default 2).
    """
    return await get_atlas_bridge().call_tool(
        "impact_analysis",
        {"entity": entity, "depth": depth},
    )


async def hivemind_atlas_get_secret_flow(service: str) -> str:
    """Secret lifecycle for a service (Atlas projection, HiveMind-compatible name).

    Args:
        service: Service name or full Atlas URN.
    """
    return await get_atlas_bridge().call_tool("get_secret_flow", {"service": service})


async def hivemind_atlas_status() -> str:
    """Atlas store + projection counters: what Atlas currently knows, by fact
    class, plus its most recent collector runs. Use to check freshness/coverage
    before trusting a graph answer."""
    return await get_atlas_bridge().call_tool("atlas_status", {})


TOOLS = [
    hivemind_atlas_deployment_chain,
    hivemind_atlas_blast_radius,
    hivemind_atlas_monitors_for,
    hivemind_atlas_secret_flow,
    hivemind_atlas_describe,
    hivemind_atlas_query_graph,
    hivemind_atlas_dependency_query,
    hivemind_atlas_impact_analysis,
    hivemind_atlas_get_secret_flow,
    hivemind_atlas_status,
]
