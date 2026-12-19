"""
HiveMind core KB tools — async MCP wrappers over tools/*.py.

Extracted from hivemind_server.py. Functions here are plain async
callables; hivemind_server.py registers everything in TOOLS on the
FastMCP instance via a loop. To add a tool: define the async function
and append it to TOOLS at the bottom.
"""

import asyncio
import json

from hivemind_mcp.tools import common
from hivemind_mcp.tools.common import _format_result, _run_with_timeout

from tools.query_memory import keyword_candidates, query_memory
from tools.query_expand import query_expand
from tools.query_graph import query_graph
from tools.dependency_query import dependency_query
from tools.get_entity import get_entity
from tools.search_files import search_files
from tools.get_pipeline import get_pipeline
from tools.get_secret_flow import get_secret_flow
from tools.impact_analysis import impact_analysis
from tools.diff_branches import diff_branches
from tools.list_branches import list_branches
from tools.set_client import set_active_client
from tools.write_file import write_file
from tools.read_file import read_file
from tools.propose_edit import propose_edit
from tools.check_branch import check_branch
from tools.save_investigation import save_investigation
from tools.recall_investigation import recall_investigation

from scripts.sync_kb import check_and_sync_if_stale

from hivemind_mcp.hti.utils import get_hti_connection


async def hivemind_query_memory(
    client: str,
    query: str,
    branch: str = None,
    filter_type: str = None,
    top_k: int = 5,
) -> str:
    """Semantic search over the HiveMind knowledge base.

    Searches indexed infrastructure files (Terraform, pipelines, Helm, etc.)
    for content matching the query.

    Results use a 3-stage hybrid retrieval pipeline:
      Stage 1: ChromaDB semantic search + BM25 keyword search (top-20 each)
      Stage 2: Reciprocal Rank Fusion (RRF, k=60) merges both into top-20
      Stage 3: FlashRank cross-encoder reranks top-20 → returns top-N

    Result fields:
    - rrf_score:       fusion confidence from RRF (higher = ranked high
                       in both BM25 and ChromaDB)
    - flashrank_score: reranker relevance score (higher = more relevant
                       to the specific query)
    - retrieval_quality: confidence gate derived from flashrank_score —
                       'high' (trust and cite), 'medium' (verify against
                       the file first), 'low' (vocabulary mismatch — do
                       NOT answer from this hit), 'unscored' (reranker
                       unavailable; treat as medium at best)
    - retrieval_method: 'hybrid_rrf_reranked' (normal) or
                        'hybrid_rrf_no_rerank' (FlashRank unavailable)

    Each result includes a `source_citation` field formatted as:
        [Source: <file_path> | repo: <repo> | branch: <branch> | relevance: <score>%]
    Use this field directly in your response to cite sources.

    Use this tool FIRST for any question about infrastructure, pipelines,
    services, secrets, or environments.

    Escalation: if the best result is 'low', do not widen by re-issuing
    near-identical queries — call hivemind_query_expand once with up to 4
    reformulations. For dependency/blast-radius questions, use
    hivemind_dependency_query instead (graph-first).

    Args:
        client: Client name (e.g. "acme"). Call get_active_client to find this.
        query: Natural language search query.
        branch: Optional branch filter (e.g. "main", "release_26_3").
        filter_type: Optional file type filter (e.g. "terraform", "pipeline").
        top_k: Number of results to return (default 5).
    """
    try:
        params = dict(client=client, query=query, branch=branch, filter_type=filter_type, top_k=top_k)
        # Keep time for a local keyword lookup when model loading consumes
        # most of the MCP deadline. A late hybrid answer still takes priority.
        hybrid = asyncio.create_task(asyncio.to_thread(query_memory, **params))
        try:
            done, _ = await asyncio.wait({hybrid}, timeout=common.TOOL_TIMEOUT_SECS * 0.7)
            if done:
                return _format_result(hybrid.result())
            fallback = asyncio.create_task(asyncio.to_thread(keyword_candidates, **params))
            try:
                async with asyncio.timeout(common.TOOL_TIMEOUT_SECS * 0.25):
                    done, _ = await asyncio.wait(
                        {hybrid, fallback}, return_when=asyncio.FIRST_COMPLETED,
                    )
                    if hybrid in done:
                        result = hybrid.result()
                    elif fallback.result():
                        result = fallback.result()
                    else:
                        result = await hybrid
            except TimeoutError:
                result = {"error": "Hybrid retrieval timed out; no verified keyword results."}
            finally:
                fallback.cancel()
        finally:
            hybrid.cancel()
        return _format_result(result)
    except Exception as e:
        return json.dumps({"error": str(e)})


async def hivemind_query_expand(
    client: str,
    query: str,
    variants: list = None,
    branch: str = None,
    filter_type: str = None,
    top_k: int = 5,
) -> str:
    """Budgeted multi-query retrieval — query decomposition + HyDE as a tool.

    Runs the original query PLUS up to 4 reformulations you supply through
    hybrid retrieval, fuses all result lists with RRF at chunk granularity,
    reranks each hit against every query (best score wins), and returns
    confidence-gated results. One call = one retrieval round; the budget
    is enforced in code (extra variants are dropped and reported), so
    never loop this tool.

    WHEN to use (and only then):
    - A hivemind_query_memory call returned retrieval_quality 'low' →
      vocabulary mismatch. Supply a HyDE-style variant: write 1-2 short
      sentences of hypothetical infra-doc text that WOULD answer the
      question (e.g. for "how many copies of the service run" write
      "helm values replicaCount kubernetes deployment replicas").
    - The question is genuinely multi-hop/compound → split it into
      sub-questions and pass them as variants.
    For single-hop questions with good vocabulary overlap, plain
    hivemind_query_memory is cheaper and just as accurate.

    Response fields:
    - retrieval_quality: best label across results — if still 'low',
      the KB lacks this content; do NOT answer from the results.
    - results[].matched_query: which variant scored the hit highest —
      tells you which interpretation the KB actually matched.
    - variants_dropped_over_budget: reformulations ignored (max 4).

    Args:
        client: Client name (e.g. "acme").
        query: The original user question.
        variants: Up to 4 reformulations (sub-questions or HyDE passage).
        branch: Optional branch filter.
        filter_type: Optional file type filter.
        top_k: Number of results to return (default 5).
    """
    try:
        result = await _run_with_timeout(
            query_expand,
            client=client,
            query=query,
            variants=variants,
            branch=branch,
            filter_type=filter_type,
            top_k=top_k,
        )
        return _format_result(result)
    except Exception as e:
        return json.dumps({"error": str(e)})


async def hivemind_dependency_query(
    client: str,
    entity: str,
    direction: str = "both",
    depth: int = 2,
    branch: str = None,
    top_k_chunks: int = 5,
) -> str:
    """Graph-first dependency lookup — PRIMARY tool for DEPENDENCY intent.

    For "what depends on X", "what breaks if I change X", "blast radius"
    questions, use THIS tool first, not hivemind_query_memory: dependency
    edges live in the relationship graph, and vector search only finds
    textually similar chunks. This tool runs graph traversal as the
    primary lane and attaches one budgeted vector lookup for citations.

    Response fields:
    - primary_source: 'graph' (edges are authoritative — answer from
      them) or 'vector_fallback' (entity not in graph — chunks show
      mentions only, NOT confirmed dependencies; verify before claiming).
    - graph: matched_ids, nodes, edges from BFS traversal.
    - supporting_chunks: query_memory results with retrieval_quality
      labels, for source citations.
    - guidance: what to do with (or after) this result.

    Follow up with hivemind_impact_analysis for risk classification of
    the blast radius, and hivemind_get_entity for one entity's details.

    Args:
        client: Client name (e.g. "acme").
        entity: Entity name or ID (service, secret, module, resource).
        direction: "out" (dependencies), "in" (dependents), "both".
        depth: Graph traversal depth (default 2 = direct + transitive).
        branch: Optional branch filter.
        top_k_chunks: Supporting chunks to attach (default 5).
    """
    try:
        result = await _run_with_timeout(
            dependency_query,
            client=client,
            entity=entity,
            direction=direction,
            depth=depth,
            branch=branch,
            top_k_chunks=top_k_chunks,
        )
        return _format_result(result)
    except Exception as e:
        return json.dumps({"error": str(e)})


async def hivemind_query_graph(
    client: str,
    entity: str,
    direction: str = "both",
    depth: int = 1,
    branch: str = None,
) -> str:
    """Traverse the entity relationship graph.

    Finds entities connected to the given entity via dependency edges.
    Supports outbound (what does it depend on), inbound (what depends on it),
    or both directions.

    Use this to understand dependency chains, service relationships,
    and infrastructure connections.

    Args:
        client: Client name (e.g. "acme").
        entity: Entity name or ID to search from.
        direction: "out" (dependencies), "in" (dependents), or "both".
        depth: How many hops to traverse (default 1).
        branch: Optional branch filter.
    """
    try:
        result = await _run_with_timeout(
            query_graph,
            client=client,
            entity=entity,
            direction=direction,
            depth=depth,
            branch=branch,
        )
        return _format_result(result)
    except Exception as e:
        return json.dumps({"error": str(e)})


async def hivemind_get_entity(
    client: str,
    name: str,
    branch: str = None,
) -> str:
    """Look up a specific entity by name.

    Returns full details of a named entity including its type, file location,
    repo, and all inbound/outbound relationships.

    Use this when you know the exact name of a resource, pipeline, service,
    or secret and want its full details.

    Args:
        client: Client name (e.g. "acme").
        name: Entity name to look up.
        branch: Optional branch filter.
    """
    try:
        result = await _run_with_timeout(
            get_entity,
            client=client,
            name=name,
            branch=branch,
        )
        return _format_result(result)
    except Exception as e:
        return json.dumps({"error": str(e)})


async def hivemind_search_files(
    client: str,
    query: str = "",
    file_type: str = None,
    repo: str = None,
    branch: str = None,
    limit: int = 25,
) -> str:
    """Search for indexed files by name, type, or repo.

    Finds files in the knowledge base matching the given criteria.
    Useful for locating Terraform files, pipeline YAMLs, Helm charts, etc.

    Args:
        client: Client name (e.g. "acme").
        query: Search pattern for file names/paths.
        file_type: File type filter (e.g. "terraform", "pipeline", "helm_values").
        repo: Repository name filter.
        branch: Optional branch filter.
        limit: Maximum results (default 25).
    """
    try:
        result = await _run_with_timeout(
            search_files,
            client=client,
            query=query,
            file_type=file_type,
            repo=repo,
            branch=branch,
            limit=limit,
        )
        return _format_result(result)
    except Exception as e:
        return json.dumps({"error": str(e)})


async def hivemind_get_pipeline(
    client: str,
    name: str = None,
    file: str = None,
    repo: str = None,
    branch: str = None,
) -> str:
    """Deep-parse a Harness pipeline YAML.

    Retrieves and parses a pipeline definition, extracting stages, steps,
    template references, service references, environment bindings,
    variables, connectors, triggers, and approval gates.

    Args:
        client: Client name (e.g. "acme").
        name: Pipeline name or identifier to find.
        file: Exact file path of the pipeline YAML.
        repo: Repository name to search in.
        branch: Optional branch filter.
    """
    try:
        result = await _run_with_timeout(
            get_pipeline,
            client=client,
            name=name,
            file=file,
            repo=repo,
            branch=branch,
        )
        return _format_result(result)
    except Exception as e:
        return json.dumps({"error": str(e)})


async def hivemind_get_secret_flow(
    client: str,
    secret: str,
    branch: str = None,
) -> str:
    """Trace the full lifecycle of a secret.

    Follows a secret from creation in Key Vault -> Kubernetes secret ->
    Helm mount -> consuming service pod. Returns the complete chain with
    file paths at each stage.

    Use this for any question about secrets, credentials, Key Vault,
    or secret rotation.

    Args:
        client: Client name (e.g. "acme").
        secret: Secret name to trace (e.g. "automation-dev-dbauditservice").
        branch: Optional branch filter.
    """
    try:
        result = await _run_with_timeout(
            get_secret_flow,
            client=client,
            secret=secret,
            branch=branch,
        )
        return _format_result(result)
    except Exception as e:
        return json.dumps({"error": str(e)})


async def hivemind_impact_analysis(
    client: str,
    file: str = None,
    entity: str = None,
    repo: str = None,
    branch: str = None,
    depth: int = 3,
) -> str:
    """Assess the blast radius of changing an entity or file.

    Finds all direct and transitive dependents of a given entity or file,
    classifies risk level (LOW/MEDIUM/HIGH/CRITICAL), and lists affected
    services and environments.

    Use this BEFORE making changes to understand impact.

    Args:
        client: Client name (e.g. "acme").
        file: File path to analyse (provide file or entity, not both).
        entity: Entity name to analyse.
        repo: Repository name filter.
        branch: Optional branch filter.
        depth: Traversal depth for transitive dependencies (default 3).
    """
    try:
        result = await _run_with_timeout(
            impact_analysis,
            client=client,
            file=file,
            entity=entity,
            repo=repo,
            branch=branch,
            depth=depth,
        )
        return _format_result(result)
    except Exception as e:
        return json.dumps({"error": str(e)})


async def hivemind_diff_branches(
    client: str,
    repo: str,
    base: str,
    compare: str,
) -> str:
    """Compare two branches of a repository.

    Shows files added, modified, and deleted between the base and compare
    branches, categorised by file type.

    Args:
        client: Client name (e.g. "acme").
        repo: Repository name.
        base: Base branch name (e.g. "main").
        compare: Compare branch name (e.g. "release_26_3").
    """
    try:
        result = await _run_with_timeout(
            diff_branches,
            client=client,
            repo=repo,
            base=base,
            compare=compare,
        )
        return _format_result(result)
    except Exception as e:
        return json.dumps({"error": str(e)})


async def hivemind_list_branches(
    client: str,
    repo: str = "all",
) -> str:
    """List indexed branches for a client's repositories.

    Shows all branches with their tier classification (production,
    integration, release, feature), last commit time, and indexing status.

    Args:
        client: Client name (e.g. "acme").
        repo: Repository name, or "all" for all repos (default "all").
    """
    try:
        result = await _run_with_timeout(
            list_branches,
            client=client,
            repo=repo,
        )
        return _format_result(result)
    except Exception as e:
        return json.dumps({"error": str(e)})


async def hivemind_set_client(
    client: str,
) -> str:
    """Switch the active client context.

    Sets the active client for all subsequent tool calls. Validates that
    the client configuration exists.

    Args:
        client: Client name to activate (e.g. "acme").
    """
    try:
        result = await _run_with_timeout(
            set_active_client,
            client=client,
        )
        return _format_result(result)
    except Exception as e:
        return json.dumps({"error": str(e)})


async def hivemind_write_file(
    client: str,
    repo_name: str,
    branch: str,
    file_path: str,
    content: str,
    intent: str = "",
) -> str:
    """Write a file to a repository with branch protection.

    Creates or updates a file in a local repo clone. Automatically creates
    a working branch if the target is a protected branch (main, release_*,
    etc.) — never writes directly to protected branches.

    Args:
        client: Client name (e.g. "acme").
        repo_name: Repository name.
        branch: Target branch name.
        file_path: Path within the repo for the file.
        content: File content to write.
        intent: Optional description of the change intent.
    """
    try:
        result = await _run_with_timeout(
            write_file,
            client=client,
            repo_name=repo_name,
            branch=branch,
            file_path=file_path,
            content=content,
            intent=intent,
        )
        return _format_result(result)
    except Exception as e:
        return json.dumps({"error": str(e)})


async def hivemind_save_investigation(
    client: str,
    service_name: str,
    incident_type: str,
    root_cause_summary: str,
    resolution: str,
    files_cited: str = "[]",
    tags: str = "",
) -> str:
    """Save a completed investigation to memory for future recall.

    Call ONLY when the user explicitly asks to save or remember the
    investigation (e.g. "save this investigation", "remember the fix").
    Never auto-save.

    Args:
        client: Client name (e.g. "acme").
        service_name: Primary service investigated.
        incident_type: One of: CrashLoopBackOff, OOMKilled, SecretMount,
            ProbeFailure, PipelineFailure, InfraFailure, AppStartup,
            NetworkPolicy, ImagePull, Unknown.
        root_cause_summary: 2-3 sentence factual summary of root cause.
        resolution: What fix was applied or recommended.
        files_cited: JSON string — list of {file_path, repo, branch, relevance}.
        tags: Comma-separated searchable tags (e.g. "keyvault,spring-boot").
    """
    try:
        parsed_files = []
        if files_cited:
            try:
                parsed_files = json.loads(files_cited)
            except (json.JSONDecodeError, TypeError):
                parsed_files = []

        parsed_tags = [t.strip() for t in tags.split(",") if t.strip()] if tags else []

        result = await _run_with_timeout(
            save_investigation,
            client=client,
            service_name=service_name,
            incident_type=incident_type,
            root_cause_summary=root_cause_summary,
            resolution=resolution,
            files_cited=parsed_files,
            tags=parsed_tags,
        )
        return _format_result(result)
    except Exception as e:
        return json.dumps({"error": str(e)})


async def hivemind_recall_investigation(
    client: str,
    query: str,
    service_name: str = None,
    incident_type: str = None,
    top_k: int = 3,
) -> str:
    """Search past saved investigations for similar incidents.

    Use when the user says 'have we seen this before', 'similar issue',
    'last time this happened', or 'recall'. Also use at the start of
    any new investigation to check for prior art.

    Args:
        client: Client name (e.g. "acme").
        query: Natural language search query.
        service_name: Optional exact-match filter on service name.
        incident_type: Optional exact-match filter on incident type.
        top_k: Number of results to return (default 3).
    """
    try:
        result = await _run_with_timeout(
            recall_investigation,
            client=client,
            query=query,
            service_name=service_name,
            incident_type=incident_type,
            top_k=top_k,
        )
        return _format_result(result)
    except Exception as e:
        return json.dumps({"error": str(e)})


async def hivemind_read_file(
    client: str,
    repo: str,
    file_path: str,
    branch: str = None,
) -> str:
    """Read actual file content from a repo.

    Searches the HiveMind KB first for chunk coverage, then reads from
    disk for complete content.  Use BEFORE proposing any edits — always
    read before writing.

    Args:
        client: Client name (e.g. "acme").
        repo: Repository name (e.g. "acme-harness-pipelines").
        file_path: Path within the repo (e.g. "newad/cd/cd_deploy_env/pipeline.yaml").
        branch: Optional branch to read from (uses git show).
    """
    try:
        result = await _run_with_timeout(
            read_file,
            client=client,
            repo=repo,
            file_path=file_path,
            branch=branch,
        )
        return _format_result(result)
    except Exception as e:
        return json.dumps({"error": str(e)})


async def hivemind_propose_edit(
    client: str,
    repo: str,
    file_path: str,
    branch: str,
    description: str,
    proposed_changes: str,
    auto_apply: bool = False,
) -> str:
    """Propose or apply an edit to a file in a repo.

    Auto-applies to non-protected branches (never commits or pushes).
    Always reads the file first and shows a diff preview.
    NEVER use on main/release/hotfix branches.

    Args:
        client: Client name (e.g. "acme").
        repo: Repository name.
        file_path: Path within the repo.
        branch: Target branch for the edit.
        description: Human-readable description of the edit.
        proposed_changes: The new file content (full replacement).
        auto_apply: If True and branch is safe, write to disk (default False).
    """
    try:
        result = await _run_with_timeout(
            propose_edit,
            client=client,
            repo=repo,
            file_path=file_path,
            branch=branch,
            description=description,
            proposed_changes=proposed_changes,
            auto_apply=auto_apply,
        )
        return _format_result(result)
    except Exception as e:
        return json.dumps({"error": str(e)})


async def hivemind_check_branch(
    client: str,
    repo: str,
    branch: str,
) -> str:
    """Check if a branch is indexed and/or exists on remote.

    Always call this BEFORE any branch-specific investigation, comparison,
    or analysis. Returns whether the branch is indexed in HiveMind,
    whether it exists on the remote repo, and suggests the closest
    indexed branch if not indexed.

    Args:
        client: Client name (e.g. "acme").
        repo: Repository name (e.g. "Eastwood-terraform").
        branch: Branch name to check (e.g. "release_26_1").
    """
    try:
        result = await _run_with_timeout(
            check_branch,
            client=client,
            repo=repo,
            branch=branch,
        )
        return _format_result(result)
    except Exception as e:
        return json.dumps({"error": str(e)})


async def hivemind_get_active_client() -> str:
    """Get the currently active client name.

    Reads from memory/active_client.txt. Call this FIRST before any other
    tool to know which client context to use.

    Returns the client name string, or an error if no client is configured.
    """
    try:
        if common.ACTIVE_CLIENT_FILE.exists():
            client = common.ACTIVE_CLIENT_FILE.read_text(encoding="utf-8").strip()
            if client:
                return json.dumps({"client": client})
            return json.dumps({"error": "active_client.txt is empty. Run set_client first."})
        return json.dumps({"error": "No active_client.txt found. Run set_client first."})
    except Exception as e:
        return json.dumps({"error": str(e)})


async def hivemind_get_active_branch() -> str:
    """Get the currently active branch.

    Reads from memory/active_branch.txt. Use this to know which branch
    context is active for the current workspace.

    Returns the branch name string.
    """
    try:
        if common.ACTIVE_BRANCH_FILE.exists():
            branch = common.ACTIVE_BRANCH_FILE.read_text(encoding="utf-8").strip()
            if branch:
                return json.dumps({"branch": branch})
            return json.dumps({"error": "active_branch.txt is empty."})
        return json.dumps({"error": "No active_branch.txt found."})
    except Exception as e:
        return json.dumps({"error": str(e)})


async def hivemind_ensure_fresh(
    client: str,
    repos: str = None,
    branches: str = None,
) -> str:
    """Pre-flight freshness check: compare local sync state against remote HEAD.

    If any branch is stale, automatically runs incremental sync before
    returning.  Fast (~1-2s) if everything is fresh.  Safe — only reads
    remote refs and never pushes.  Network failures are warnings, not errors.

    Call this FIRST at the start of every investigation to ensure the KB
    has the latest data.

    Args:
        client: Client name (e.g. "acme").
        repos: Optional comma-separated repo names to check (default: all).
        branches: Optional comma-separated branch names to check (default: all).
    """
    try:
        repo_list = [r.strip() for r in repos.split(",") if r.strip()] if repos else None
        branch_list = [b.strip() for b in branches.split(",") if b.strip()] if branches else None

        result = await _run_with_timeout(
            check_and_sync_if_stale,
            client=client,
            repos=repo_list,
            branches=branch_list,
            auto_sync=True,
            timeout=180,
        )
        return _format_result(result)
    except Exception as e:
        return json.dumps({"error": str(e), "message": "Freshness check failed — proceeding with cached data."})


async def hivemind_hti_get_skeleton(
    client: str,
    repo: str = "all",
    file_type: str = "all",
    file_path: str = None,
    branch: str = None,
    max_skeletons: int = 50,
) -> str:
    """Get the structural skeleton of YAML/HCL infrastructure files
    for reasoning-based retrieval. Returns a compact JSON tree showing file
    structure (keys, paths, metadata) without full values. Use this when you
    need to find specific structural elements like pipeline stages, Terraform
    modules, Helm values, or approval gates. After receiving the skeleton,
    identify the node_paths that likely contain the answer, then call
    hivemind_hti_fetch_nodes to get the full content.

    Args:
        client: Client name (e.g. "acme"). Call get_active_client to find this.
        repo: Repository name, or "all" for all repos (default "all").
        file_type: Filter by type: "harness", "terraform", "helm", "generic", or "all".
        file_path: Optional specific file path to look up.
        branch: Optional branch filter.
        max_skeletons: Maximum number of skeleton files to return (default 50).
    """
    try:
        def _get_skeletons():
            conn = get_hti_connection(client)
            cursor = conn.cursor()

            query = "SELECT id, file_path, repo, branch, file_type, node_count, skeleton_json FROM hti_skeletons WHERE client = ?"
            params = [client]

            if repo != "all":
                query += " AND repo = ?"
                params.append(repo)

            if file_type != "all":
                query += " AND file_type = ?"
                params.append(file_type)

            if file_path:
                query += " AND file_path LIKE ?"
                params.append(f"%{file_path}%")

            if branch:
                query += " AND branch = ?"
                params.append(branch)

            query += " ORDER BY indexed_at DESC LIMIT ?"
            params.append(max_skeletons)

            cursor.execute(query, params)
            rows = cursor.fetchall()

            # Get total count for this filter
            count_query = "SELECT COUNT(*) FROM hti_skeletons WHERE client = ?"
            count_params = [client]
            if repo != "all":
                count_query += " AND repo = ?"
                count_params.append(repo)
            if file_type != "all":
                count_query += " AND file_type = ?"
                count_params.append(file_type)
            if file_path:
                count_query += " AND file_path LIKE ?"
                count_params.append(f"%{file_path}%")
            if branch:
                count_query += " AND branch = ?"
                count_params.append(branch)

            cursor.execute(count_query, count_params)
            total = cursor.fetchone()[0]

            conn.close()

            skeletons = []
            for row in rows:
                skeletons.append({
                    "skeleton_id": row[0],
                    "file_path": row[1],
                    "repo": row[2],
                    "branch": row[3],
                    "file_type": row[4],
                    "node_count": row[5],
                    "skeleton": json.loads(row[6]),
                })

            return {
                "skeletons": skeletons,
                "total_found": total,
                "returned": len(skeletons),
                "usage_hint": "Identify node_paths from the skeletons above, then call hivemind_hti_fetch_nodes",
            }

        result = await _run_with_timeout(_get_skeletons)
        return _format_result(result)
    except Exception as e:
        return json.dumps({"error": str(e)})


async def hivemind_hti_fetch_nodes(
    skeleton_id: str,
    node_paths: str,
) -> str:
    """Fetch full content of specific nodes from YAML/HCL files by
    node path. Call this after hivemind_hti_get_skeleton — provide the
    node_paths you identified from the skeleton. Returns complete subtree
    content at each path with full values, ready to answer the original query.

    Args:
        skeleton_id: Skeleton ID from hivemind_hti_get_skeleton result.
        node_paths: Comma-separated list of node paths to fetch,
                    e.g. "root.pipeline.stages[2],root.pipeline.variables".
    """
    try:
        def _fetch_nodes():
            # Parse skeleton_id to get client
            parts = skeleton_id.split(":", 3)
            if len(parts) < 4:
                return {"error": f"Invalid skeleton_id format: {skeleton_id}"}

            client = parts[0]
            conn = get_hti_connection(client)
            cursor = conn.cursor()

            # Get skeleton metadata
            cursor.execute(
                "SELECT file_path, repo, branch FROM hti_skeletons WHERE id = ?",
                (skeleton_id,),
            )
            skel_row = cursor.fetchone()
            if not skel_row:
                conn.close()
                return {"error": f"Skeleton not found: {skeleton_id}"}

            file_path, repo, branch = skel_row

            # Parse requested paths
            requested = [p.strip() for p in node_paths.split(",") if p.strip()]

            found_nodes = []
            missing_paths = []

            for req_path in requested:
                cursor.execute(
                    "SELECT node_path, depth, content_json FROM hti_nodes WHERE skeleton_id = ? AND node_path = ?",
                    (skeleton_id, req_path),
                )
                row = cursor.fetchone()
                if row:
                    found_nodes.append({
                        "node_path": row[0],
                        "depth": row[1],
                        "content": json.loads(row[2]),
                        "found": True,
                    })
                else:
                    # Try prefix match for partial paths
                    cursor.execute(
                        "SELECT node_path, depth, content_json FROM hti_nodes WHERE skeleton_id = ? AND node_path LIKE ? ORDER BY depth LIMIT 1",
                        (skeleton_id, f"{req_path}%"),
                    )
                    prefix_row = cursor.fetchone()
                    if prefix_row:
                        found_nodes.append({
                            "node_path": prefix_row[0],
                            "depth": prefix_row[1],
                            "content": json.loads(prefix_row[2]),
                            "found": True,
                            "matched_via": "prefix",
                        })
                    else:
                        missing_paths.append(req_path)
                        found_nodes.append({
                            "node_path": req_path,
                            "depth": -1,
                            "content": None,
                            "found": False,
                        })

            conn.close()

            return {
                "file_path": file_path,
                "repo": repo,
                "branch": branch,
                "nodes": found_nodes,
                "missing_paths": missing_paths,
            }

        result = await _run_with_timeout(_fetch_nodes)
        return _format_result(result)
    except Exception as e:
        return json.dumps({"error": str(e)})



# Registered by the loop in hivemind_server.py — append new tools here.
TOOLS = [
    hivemind_query_memory,
    hivemind_query_expand,
    hivemind_dependency_query,
    hivemind_query_graph,
    hivemind_get_entity,
    hivemind_search_files,
    hivemind_get_pipeline,
    hivemind_get_secret_flow,
    hivemind_impact_analysis,
    hivemind_diff_branches,
    hivemind_list_branches,
    hivemind_set_client,
    hivemind_write_file,
    hivemind_save_investigation,
    hivemind_recall_investigation,
    hivemind_read_file,
    hivemind_propose_edit,
    hivemind_check_branch,
    hivemind_get_active_client,
    hivemind_get_active_branch,
    hivemind_ensure_fresh,
    hivemind_hti_get_skeleton,
    hivemind_hti_fetch_nodes,
]
