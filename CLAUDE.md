# CLAUDE.md — Claude Agent Configuration for HiveMind

HiveMind is a local-first SRE knowledge assistant that indexes infrastructure repos (Terraform, Harness pipelines, Helm charts, Kubernetes secrets, Spring Cloud Config settings) into a ChromaDB-backed knowledge base, then exposes 23 MCP tools + 25 Hawkeye pipeline observability tools + 24 Sherlock observability tools + 10 Atlas estate-graph tools (82 total) for semantic search, dependency graph traversal, impact analysis, secret lifecycle tracing, config lineage tracking, live pipeline diagnosis, live observability investigation, cross-estate graph joins (repo→pipeline→image→cluster→secret→monitor, bitemporal + provenance), and incident investigation across multi-repo, multi-branch client environments.

### Retrieval Pipeline

`query_memory` uses a 3-stage hybrid retrieval pipeline:
1. **ChromaDB** semantic search (top-20) + **BM25** keyword search (top-20)
2. **Reciprocal Rank Fusion** (RRF, k=60) merges both result sets
3. **FlashRank** cross-encoder (ms-marco-MiniLM-L-12-v2, ONNX, CPU-only) reranks fused results to return top-N

**Cross-branch content dedup:** an all-branch query fans out over every branch collection, so a file unchanged across branches returns once per branch with distinct chunk ids that RRF cannot collapse — one unchanged file could otherwise monopolize every top-k slot. Each lane over-fetches and collapses exact-content duplicates (same `repo`+`file_path`+text) to a single best-ranked representative before fusion, and the fused list is deduped again (`tools/query_memory.py:_dedup_by_content`). This is pure redundancy removal (identical text = identical information, no recall cost) and keys on content, not on any client's branch names. The surviving hit records the other branches it appeared in on `also_in_branches`. Distinct chunks of the same file are preserved. A branch-specific query has no cross-branch copies, so it is a no-op there.

Result fields: `rrf_score` (fusion confidence), `flashrank_score` (cross-encoder relevance — most important), `retrieval_quality` (confidence gate: `high` ≥ 0.50 → trust and cite; `medium` 0.05–0.50 → verify against the file first; `low` < 0.05 → vocabulary mismatch, do NOT answer from the hit; `unscored` → reranker unavailable; thresholds env-tunable via `HIVEMIND_RERANK_HIGH_THRESHOLD`/`HIVEMIND_RERANK_LOW_THRESHOLD` when swapping rerank models), `retrieval_method` (`hybrid_rrf_reranked` or `hybrid_rrf_no_rerank`), `also_in_branches` (present when a hit's content is shared by other branches).

**Escalation ladder (budgets enforced in code, not prose):** if the best `query_memory` hit is `low`, call `hivemind_query_expand` ONCE with up to 4 reformulations (HyDE-style hypothetical infra-doc text for vocabulary mismatch, or decomposed sub-questions for multi-hop questions). It fans all queries over hybrid retrieval, RRF-fuses at chunk granularity, reranks every candidate against every query (best score wins → `matched_query`), and confidence-gates the output; extra variants are dropped and reported, and the tool never recurses. If quality is still `low`, fall back to `search_files` — do not loop expansions. For DEPENDENCY-intent questions ("what depends on X", "blast radius", "what breaks"), skip vector-first entirely: `hivemind_dependency_query` runs graph traversal as the primary lane (`primary_source: graph` = edges are authoritative) with one budgeted vector lookup attached for citations, and reports `primary_source: vector_fallback` when the entity is not in the graph (mentions only — not confirmed dependencies).

BM25 is served from a persisted SQLite FTS5 index (`memory/<client>/vectors/bm25_fts.sqlite3`, module `ingest/bm25_fts.py`) — zero resident RAM, ~100ms searches, refreshed incrementally at the end of every populate run and lazily at query time when a JSON chunk file changes (`python scripts/build_bm25_fts.py` warms it manually). The legacy in-RAM rank_bm25 path remains only as a fallback for Pythons without FTS5. Query embeddings are LRU-cached per query text (`ingest/fast_embed.py:embed_query`). Both models are config-swappable via env vars with defaults unchanged: `HIVEMIND_EMBED_MODEL` (any local sentence-transformers model; changes the embedding-model stamp → full re-embed on next populate) and `HIVEMIND_RERANK_MODEL` (any FlashRank model).

**Contextual embedding prefixes** (per-client `contextual_embeddings: true` in `repos.yaml`, or `--contextual`/`--no-contextual` on `populate_chromadb.py`; default OFF): chunks are embedded as `<templated situating context>\n\n<chunk text>` (Anthropic Contextual Retrieval, LLM-free — the context is templated from structural chunk metadata by `ingest/context_prefix.py`). Stored documents, JSON files, and BM25 stay plain, and queries embed without a prefix. Enabling it suffixes the embedding-model stamp with `+ctx1`, which triggers a one-time full re-embed of that client on the next populate — plan an overnight run before flipping it.

**Branch overlay dedup** (per-client `dedup_branches: true` in `repos.yaml` — enabled for acme + acme_ai and defaulted on by the add-client wizard and `_example` template; CLI override `--dedup-branches` / `--no-dedup-branches` on `populate_chromadb.py`): non-default branch collections store only chunks from files that diverge from the default-branch collection. The flag is honored automatically by **every** populate-based path — `make chromadb`, `make rebuild-branches` (step 3), `make crawl`, `make sync`/`full-sync` — so overlay is the default behavior, not a separate pass. A sidecar manifest (`memory/<client>/vectors/<repo>_<branch>.manifest.json`) marks the collection as an overlay. At query time a branch query transparently merges overlay + base: shadowed files come from the overlay only, shared files from the base. Base-served hits carry `inherited_from: "<base branch>"` and their citation reads `branch: <branch> (shared with <base branch>)`. BM25 and the JSON chunk files stay full per branch — only ChromaDB storage is deduplicated. Manifest presence (not the flag) drives the read path; collections without manifests behave exactly as before.

### Structural Chunking

YAML and HCL files are chunked by structural boundaries via `ingest/chunkers/structural_chunker.py`:
- `.tf`/`.tfvars` → one chunk per resource/variable block
- Harness pipeline YAML → one chunk per pipeline stage
- `values.yaml` → one chunk per top-level service section
- Other YAML → one chunk per top-level key
- All other files → fixed-size chunking (fallback)

Dependency: `flashrank>=0.2.9` (lazy-loaded singleton, ~50MB model downloaded on first use).

***

## Claude Agent Capabilities

Claude Agent has capabilities beyond Copilot Chat. Use them.

### Direct File Access

Read local files to get runtime state without MCP tool calls:

* `memory/active_client.txt` — current client context
* `memory/active_branch.txt` — current branch context
* `memory/clients/{client}/discovered_profile.yaml` — auto-discovered architecture (services, environments, Terraform layers, naming conventions, secret patterns)
* `memory/sync_state.json` — last sync timestamps per repo/branch
* `clients/{client}/repos.yaml` — repo configuration for each client

### Safe Terminal Commands

Run these freely — they are read-only or non-destructive:

```
python scripts/sync_kb.py --status
python scripts/sync_kb.py --client <client> --auto-yes --workers 4
python tools/query_memory.py --client <client> --query <query>
python -m pytest tests/ -q
python scripts/populate_chromadb.py --verify
python hivemind_mcp/hivemind_server.py --test
python scripts/hti_index_all.py --workers 4
python scripts/doctor.py                # read-only health dashboard (make doctor)
python scripts/gc_memory.py             # GC dry-run (make gc); --apply needs user approval
```

### Unsafe Commands (require explicit user approval)

Do NOT run these without asking the user first:

```
python ingest/crawl_repos.py          # Takes 2+ hours, re-indexes all repos
python scripts/populate_chromadb.py   # Long-running, rebuilds vector store (branch-delta embedding is default; --no-delta forces full embed; --dedup-branches/--no-dedup-branches overrides the per-client overlay flag)
git push                              # User must push manually
git commit                            # User reviews changes first
```

***

## Subagent Orchestration

### When to Use Subagents

| Scenario                                      | Action                           |
| --------------------------------------------- | -------------------------------- |
| Simple KB lookup ("where is X defined?")      | Handle inline, no subagents      |
| Single-domain question (one agent can answer) | Handle inline, no subagents      |
| Incident investigation (multi-domain)         | Fire parallel data lanes + spawn subagents |
| Multi-repo or multi-service analysis          | Spawn parallel subagents         |
| Impact analysis + runbook generation          | Sequential: analyst then planner |

### Parallel Adaptive Investigation Pattern

When an incident is detected or a complex multi-domain question arrives:

**Phase 1 — Data Lanes (fire in parallel based on intent):**
```
KB Lane (ALWAYS)       → query_memory + get_entity + impact_analysis
Atlas Lane (structural)→ hivemind_atlas_deployment_chain / _dependency_query / _secret_flow (cited graph; confirm file content in KB)
Sherlock Lane (live)   → connect_account → golden_signals + k8s_health + search_logs
Hawkeye Lane (deploy)  → diagnose + get_failure_pattern
```

**Phase 2 — Agent Analysis (using data lane results):**
```
hivemind-investigator  → cross-reference all lane results (root cause)
hivemind-security      → get_secret_flow (if secrets/credentials involved)
hivemind-devops        → pipeline + Helm analysis + Hawkeye correlation
hivemind-architect     → Terraform/infra analysis (if infra involved)
```

**Phase 3 — Synthesis:**
The team-lead agent synthesizes all parallel results into a single response with:

* Cross-referenced findings from KB + Sherlock + Hawkeye
* Consolidated findings from each specialist agent
* Merged source citations table
* Single confidence rating (lowest of all agents)
* Recommended fix with specific file paths

### Agent Roster

| Agent                   | Specialty                                    | Subagent Role                     |
| ----------------------- | -------------------------------------------- | --------------------------------- |
| `hivemind-team-lead`    | Orchestrator, router, synthesizer            | Spawns and coordinates all others |
| `hivemind-investigator` | Root cause analysis, cross-domain tracing    | Worker: incident investigation    |
| `hivemind-devops`       | Pipelines, Helm, CI/CD, deployments          | Worker: pipeline/deploy analysis  |
| `hivemind-architect`    | Terraform, IaC, infra layers, resource deps  | Worker: infrastructure analysis   |
| `hivemind-security`     | RBAC, managed identities, Key Vault, secrets | Worker: security analysis         |
| `hivemind-analyst`      | Impact analysis, blast radius, change risk   | Worker: risk assessment           |
| `hivemind-planner`      | Runbooks, migration plans, procedures        | Worker: runbook generation        |

### Handoff Chains

Supported handoff paths between agents:

```
team-lead ──→ investigator ──→ devops/security/architect ──→ team-lead (synthesize)
team-lead ──→ analyst ──→ planner ──→ devops (implement)
investigator ──→ team-lead (root cause found → generate postmortem)
planner ──→ devops (plan ready → start implementation)
```

Maximum 3 handoff hops per investigation. Maximum 8 total consultations per task.

### Nested Subagent Support (VS Code 1.113+)

With `chat.subagents.allowInvocationsFromSubagents: true` in
.vscode/settings.json, specialists can invoke other specialists
directly without routing through team-lead. Each specialist's
agent.md frontmatter defines an allowlist of agents it can invoke.
Subagents get isolated context and return summary only.

Direct delegation paths:
- investigator → security, devops, architect
- devops → architect, security
- architect → security, devops
- security → architect
- analyst → planner
- planner → devops

No specialist can invoke team-lead (prevents upward recursion).
The 3-hop maximum counts total depth including nested calls.

### CrewAI-Inspired Coordination Model

Agents now use **phased parallel execution** with a **shared investigation registry**:

* **Semantic Intent Classification**: Team-lead classifies user intent semantically (INCIDENT, STRUCTURAL, DEPENDENCY, DIFF, SECRET\_FLOW, PLANNING, GENERAL) and routes accordingly. No keyword matching — reads the full message context.
* **Phased Execution**: Phase 1 (raw data gathering, parallel) → Phase 2 (specialized analysis using Phase 1 results, parallel) → Phase 3 (synthesis + completeness audit by team-lead).
* **Shared Investigation Registry**: Team-lead creates a registry of found files, confirmed repos, search coverage, and open gaps. Every subagent receives this registry and does NOT re-search files already listed.
* **Mandatory Output Contract**: Every agent produces structured output with: FOUND FILES table, specialist findings, WHAT I DELIBERATELY SKIPPED, OPEN GAPS with criticality, CONFIDENCE LEVELS per finding, and HANDOFF TO NEXT AGENT.
* **Completeness Audit**: Analyst agent runs a structured completeness check (Helm, Terraform, CI, CD, cross-repo, secret chain coverage) before team-lead produces the final report. Confidence downgrades and contradiction detection included.

***

## MCP Tools (82 tools: 23 HiveMind + 25 Hawkeye + 24 Sherlock + 10 Atlas)

All 82 tools are available via `.vscode/mcp.json`. The tools are shared between Copilot Chat and Claude Agent — no separate configuration needed. Tool definitions live in `hivemind_mcp/tools/{core,hawkeye,sherlock,atlas}.py` (registered by a loop in `hivemind_mcp/hivemind_server.py`). Atlas is bridged as a subprocess MCP server via `hivemind_mcp/atlas_bridge.py` (spawns `atlas mcp` using Atlas's own venv), the same pattern as Hawkeye/Sherlock.

**Atlas tools (10, prefix `hivemind_atlas_`):** `hivemind_atlas_deployment_chain`, `hivemind_atlas_blast_radius`, `hivemind_atlas_monitors_for`, `hivemind_atlas_secret_flow`, `hivemind_atlas_describe`, `hivemind_atlas_query_graph`, `hivemind_atlas_dependency_query`, `hivemind_atlas_impact_analysis`, `hivemind_atlas_get_secret_flow`, `hivemind_atlas_status`. Use them for STRUCTURAL/DEPENDENCY/"built vs running" questions (cited graph traversal), then confirm file content with `query_memory`/`read_file`. See the team-lead agent's "Atlas ↔ KB routing" for the confidence-gated escalation policy.

**HiveMind core tools (23):** `hivemind_get_active_client`, `hivemind_query_memory`, `hivemind_query_expand`, `hivemind_query_graph`, `hivemind_dependency_query`, `hivemind_get_entity`, `hivemind_search_files`, `hivemind_get_pipeline`, `hivemind_get_secret_flow`, `hivemind_impact_analysis`, `hivemind_diff_branches`, `hivemind_list_branches`, `hivemind_set_client`, `hivemind_write_file`, `hivemind_read_file`, `hivemind_propose_edit`, `hivemind_check_branch`, `hivemind_ensure_fresh`, `hivemind_get_active_branch`, `hivemind_save_investigation`, `hivemind_recall_investigation`, `hivemind_hti_get_skeleton`, `hivemind_hti_fetch_nodes`.

**Hawkeye tools (25, prefix `hivemind_hawkeye_`)** and **Sherlock tools (24, prefix `hivemind_sherlock_`)** are enumerated in `hivemind_mcp/tools/hawkeye.py` / `hivemind_mcp/tools/sherlock.py` and in the tool tables of `.github/copilot-instructions.md` §5 — the canonical rules source. They are discoverable at runtime via MCP; do not restate the lists here.

### Tool Tiers (Quick Reference)

* **Tier 1** (parallel-safe, read-only): query\_memory, query\_graph, get\_entity, search\_files, hti\_\*, check\_branch, list\_branches, read\_file, recall\_investigation, ensure\_fresh, get\_active\_\*, all hawkeye\_\* tools, all sherlock\_\* tools
* **Tier 2** (serial, analysis): impact\_analysis, dependency\_query, query\_expand, diff\_branches, get\_pipeline, get\_secret\_flow, save\_investigation, set\_client
* **Tier 3** (user approval): write\_file, propose\_edit

***

## Hawkeye Integration (Pipeline Observability)

Hawkeye is integrated as a subprocess MCP server via `hivemind_mcp/hawkeye_bridge.py`. It connects to the Harness API to fetch live pipeline execution data, logs, and investigation results.

**Architecture:** HiveMind MCP Server → HawkeyeBridge (MCP client) → Hawkeye MCP Server (child process, stdio)

**Key workflow — Pipeline failure investigation:**
1. User provides a Harness URL or execution ID
2. Call `hivemind_hawkeye_diagnose(url=...)` to get full failure analysis from live Harness APIs
3. Extract service name, error type, and failed stage from the Hawkeye output
4. Call `hivemind_query_memory` to cross-reference with KB (Helm values, Terraform, secrets)
5. Call `hivemind_impact_analysis` to assess blast radius
6. Synthesize findings from both live pipeline data AND indexed infrastructure knowledge

**When to use Hawkeye tools:**
- User provides a Harness pipeline URL → `hivemind_hawkeye_diagnose`
- User asks about a specific execution → `hivemind_hawkeye_get_execution`
- User asks about delegate health → `hivemind_hawkeye_list_delegates` / `hivemind_hawkeye_check_delegate`
- User asks about connector status → `hivemind_hawkeye_list_connectors`
- User wants Terraform plan summary → `hivemind_hawkeye_parse_terraform_plan`
- User wants failure patterns → `hivemind_hawkeye_get_failure_pattern`

**Configuration:** Hawkeye credentials are stored in `~/.hawkeye/profiles.json` (configured via `make connect` in the Hawkeye project). The bridge uses Hawkeye's own venv at `<hawkeye-root>/.venv/`, where `<hawkeye-root>` defaults to `~/Documents/Hawkeye` and is overridable via the `HAWKEYE_ROOT` env var.

***

## Sherlock Integration (New Relic Observability)

Sherlock is integrated as a subprocess MCP server via `hivemind_mcp/sherlock_bridge.py`. It connects to the New Relic API to fetch APM metrics, K8s health, logs, alerts, synthetics, and service dependency data.

**Architecture:** HiveMind MCP Server → SherlockBridge (MCP client) → Sherlock MCP Server (child process, stdio)

**Key workflow — Service health investigation:**
1. Call `hivemind_sherlock_connect_account(profile_name=...)` to connect to the New Relic account
2. Call `hivemind_sherlock_learn_account()` to discover entities
3. Call `hivemind_sherlock_get_service_golden_signals(service_name=...)` for golden signals
4. Call `hivemind_sherlock_get_k8s_health(service_name=...)` for K8s pod/container health
5. Call `hivemind_sherlock_search_logs(service_name=..., severity="ERROR")` for error logs
6. Cross-reference with HiveMind KB via `hivemind_query_memory` for Helm/Terraform config

**When to use Sherlock tools:**
- Service performance investigation → `hivemind_sherlock_get_service_golden_signals`
- K8s pod health check → `hivemind_sherlock_get_k8s_health`
- Log search → `hivemind_sherlock_search_logs`
- Synthetic monitor failures → `hivemind_sherlock_investigate_synthetic`
- Alert/incident review → `hivemind_sherlock_get_alerts` / `hivemind_sherlock_get_service_incidents`
- Deployment correlation → `hivemind_sherlock_get_deployments`
- Custom NRQL queries → `hivemind_sherlock_run_nrql_query`
- Service dependency mapping → `hivemind_sherlock_get_service_dependencies`

**Configuration:** Sherlock credentials are stored in keychain profiles (configured via `connect_account` or `.env` auto-connect). The bridge uses Sherlock's own venv at `<sherlock-root>/.venv/`, where `<sherlock-root>` defaults to `~/Documents/sherlock` and is overridable via the `SHERLOCK_ROOT` env var.

The bridge launches `python -m sherlock.main` for the `sherlock/main.py`
package layout, with root-level `main.py` retained as a legacy fallback.
For OneDrive installations, set `HAWKEYE_ROOT` and `SHERLOCK_ROOT` in the
HiveMind MCP server's `env` configuration to the actual sibling project
directories. Restart the HiveMind server after changing those values.

All three bridges use `hivemind_mcp/bridge_lifecycle.py` to open and close
persistent MCP client contexts in a dedicated owner task, not a short-lived
tool-request task. Connection startup has a 30-second timeout. The server's
lifespan closes the bridges on shutdown; cancelled or failed startup also
cleans up in the owner task. See [bridge troubleshooting](USAGE_GUIDE.md#bridge-project-not-found-or-timeouts).

***

## Atlas Integration (Estate Knowledge Graph)

Atlas is integrated as a subprocess MCP server via `hivemind_mcp/atlas_bridge.py`. It exposes Atlas's bitemporal, provenance-tracked estate graph — repo→pipeline→image@digest→cluster→secret→monitor joins with confidence on every edge — through 10 `hivemind_atlas_*` tools.

**Architecture:** HiveMind MCP Server → AtlasBridge (MCP client) → Atlas MCP Server (child process, stdio, launched as `python -m atlas.cli mcp`).

**Atlas vs HiveMind KB:** the KB searches file *content* (semantic + BM25); Atlas answers *structural* questions by graph traversal (what connects to X, blast radius, secret flow, "is running == built / when did it drift"), with citations. They are complementary — Atlas gives the pointer + how it connects, the KB confirms the file content.

**Routing (confidence-gated — the token-saver):**
1. STRUCTURAL / DEPENDENCY intent → Atlas graph FIRST (`hivemind_atlas_deployment_chain` / `_dependency_query` / `_blast_radius` / `_secret_flow` / `_describe`), then confirm content with `query_memory` / `read_file`.
2. SEMANTIC intent (can't name the entity) → `query_memory` first to find it, then `hivemind_atlas_describe` / `_dependency_query` to traverse.
3. If Atlas and KB agree and both are high-confidence → answer with merged citations and STOP (no specialist fan-out). If they disagree or either is low → escalate to specialists, TARGETED at the named files only. See the team-lead agent's "Atlas ↔ KB routing".

**When to use Atlas tools:**
- "What is X connected to / what breaks if X changes" → `hivemind_atlas_dependency_query` / `hivemind_atlas_blast_radius`
- Full deployment spine for a service → `hivemind_atlas_deployment_chain`
- Secret lifecycle across the estate → `hivemind_atlas_secret_flow`
- Everything known about an entity (with provenance) → `hivemind_atlas_describe`
- Coverage/freshness check before trusting a graph answer → `hivemind_atlas_status`

**Configuration:** Atlas holds its own store (`~/.atlas/facts.db`) and credentials (Hawkeye/Sherlock profiles + its client configs under `~/.atlas/clients/`); HiveMind holds none of them. The bridge uses Atlas's own venv at `<atlas-root>/.venv/`, where `<atlas-root>` is derived as a sibling of HiveMind from the bridge file's own location (robust against OneDrive known-folder-move) and is overridable via the `ATLAS_ROOT` env var. Atlas's graph is refreshed out of band by its nightly job (`Atlas/scripts/nightly.cmd`, which runs HiveMind's sync first, then Atlas collect); Atlas answers only what its last collect saw.

***

## File Reference Format

All file citations must use `repo/path/to/file.ext:L<line>` for VS Code
click-to-open navigation. When line numbers are unavailable, use path only:
`repo/path/to/file.ext`. See `.github/copilot-instructions.md` section 1.2
for full rules.

***

## HTI — Structural Retrieval

Two tools for precise YAML/HCL navigation:

* `hivemind_hti_get_skeleton` → returns file skeleton (keys + paths, no values)
* `hivemind_hti_fetch_nodes` → fetches full content at specific node paths

Use these for any structural query (specific stages, configs, variables, specs). See `.github/copilot-instructions.md` for full routing rules.

Note: HTI provides exact structural lookups from the parsed YAML/HCL tree. For broad semantic search, use `query_memory` which returns results with `rrf_score` and `flashrank_score` from the 3-stage retrieval pipeline.

Claude Agent advantage: can iterate — if first `node_paths` are wrong, call `fetch_nodes` again with corrected paths. The skeleton stays in context.

***

## Full Instructions Reference

For complete HiveMind rules, anti-hallucination requirements, citation format, branch protection, incident auto-detection, tool selection guide, and response templates, see `.github/copilot-instructions.md` — loaded automatically by both Copilot Chat and Claude Agent.
