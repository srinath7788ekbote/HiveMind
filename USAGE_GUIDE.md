# HiveMind Usage Guide

## Overview

HiveMind is a local-first SRE knowledge assistant that indexes your infrastructure repos (Terraform, Harness pipelines, Helm charts, Kubernetes secrets) into a searchable knowledge base and exposes them through 23 MCP tools, 7 specialist AI agents, and 17 skills — all inside VS Code. You ask questions in natural language, and HiveMind answers using your actual infrastructure data with file-path citations.

HiveMind uses a triple retrieval system: a 3-stage hybrid pipeline (ChromaDB vectors + BM25 keyword search, merged via Reciprocal Rank Fusion, then reranked by FlashRank cross-encoder) for maximum accuracy, and HTI (HiveMind Tree Intelligence) for precise structural navigation of YAML/HCL files. YAML and HCL files are chunked by structural boundaries (pipeline stages, Terraform resource blocks, Helm service sections), so retrieval returns complete coherent units.

```
  You paste logs / ask a question
       │
       ▼
  ┌──────────────────┐
  │  Copilot Chat /   │  Routes to specialist agent
  │  Claude Agent     │  (or auto-triggers on incidents)
  └────────┬─────────┘
           ▼
  ┌──────────────────┐
  │  HiveMind MCP    │  82 tools: query, search, trace,
  │  Server           │  diff, impact, graph, HTI, write...
  └────────┬─────────┘
           ▼
  ┌──────────────────┐
  │  Knowledge Base   │  JSON chunks + SQLite graph
  │  + ChromaDB       │  + ChromaDB vectors
  │  + HTI SQLite     │  + Structural skeletons/nodes
  └────────┬─────────┘
           ▼
  Answer with file-path citations from YOUR infra
```

***

## Prerequisites

* **VS Code** with GitHub Copilot extension (Enterprise or Individual with agent mode)
* **Python 3.12 or 3.13** — `py -3.12 --version` (NOT 3.14+; ChromaDB requires < 3.14)
* **Git** in PATH
* **make** (or run commands manually)
* Your infrastructure repos cloned locally on disk

***

## Initial Setup

### 1. Clone HiveMind

```Shell
git clone <your-hivemind-repo-url>
cd HiveMind
```

### 2. Create virtual environment and install dependencies

```Shell
make setup
```

This creates a `.venv` with Python 3.12 and installs all requirements.

### 3. Add your first client

```Shell
make add-client
```

The interactive wizard asks for:

* **Client name** — short identifier (e.g., `acme`)
* **Display name** — human-readable name
* **Repos** — for each repo:
  * Name (e.g., `Eastwood-terraform`)
  * Local path to the cloned repo on disk
  * Type — auto-detected from file patterns (`.tf`, `pipeline.yaml`, `Chart.yaml`)
  * Platform (e.g., `azure`, `aws`)
  * Branches to index (e.g., `main`, `develop`, `release_26_2`, `release_26_3`)
* Validates that each repo path exists on disk

### 4. Index the client

```Shell
make crawl CLIENT=<your-client>
```

This crawls all repos, classifies files, extracts relationships, builds the knowledge base, and automatically indexes HTI. Takes \~2 hours for large codebases.

### 5. Populate ChromaDB (optional but recommended)

```Shell
make chromadb CLIENT=<your-client>
```

Populates the ChromaDB vector store for semantic search. Takes \~3 hours. Without this, HiveMind falls back to BM25 keyword search, which is still accurate.

### 6. Set up HTI (structural search)

```Shell
make hti-setup CLIENT=<your-client>
```

Sets up HTI (HiveMind Tree Intelligence) for precise structural navigation of YAML/HCL files. This runs migration (creates `hti_skeletons` and `hti_nodes` tables) then indexes all repos. Takes \~5 minutes.

> **Note:** If you ran `make crawl`, HTI indexing already happened automatically. `make hti-setup` is only needed if you skipped the crawl or want to ensure HTI schema is set up.

### 7. Start the MCP server

```Shell
make server
```

Keep this running while using HiveMind. Copilot Chat and Claude Agent connect to it automatically.

### 8. VS Code setup

* Open VS Code in the HiveMind project folder
* Verify `.vscode/mcp.json` exists (it should — it's checked into the repo)
* Open Copilot Chat (Ctrl+Alt+I)
* HiveMind tools load automatically via MCP

***

## Using HiveMind with GitHub Copilot Chat

### Starting a session

1. Open VS Code (with HiveMind as the workspace)
2. Make sure `make server` is running
3. Open Copilot Chat (Ctrl+Alt+I)
4. Ensure agent mode is on (click the `@` button)
5. HiveMind tools load automatically via the MCP configuration

### How to ask questions

Just ask naturally. HiveMind will call the right tools and cite sources.

***

**Example 1 — Simple KB query:**

```
You:  What are the resource limits for tagging-service?
```

HiveMind calls `hivemind_query_memory` → returns exact CPU/memory values from the Helm chart with file path citation:

```
📋 Finding: tagging-service has cpu: 500m, memory: 512Mi (request), cpu: 1, memory: 1Gi (limit)
📁 Sources:
  - `charts/tagging-service/values.yaml` [repo: acme-artifacts, branch: release_26_3]
```

***

**Example 2 — Incident investigation (paste logs):**

```
You:  [paste CrashLoopBackOff pod logs here]
```

HiveMind **auto-triggers** an investigation without being asked:

1. Extracts service name from pod logs
2. Calls `query_memory` + `impact_analysis`
3. Routes to the investigator agent
4. Returns root cause with KB citations, dependency chain, and recommended fix

***

**Example 3 — Secret flow trace:**

```
You:  How does tagging-service get its database password?
```

HiveMind calls `get_secret_flow` → traces the full chain:

```
Terraform creates secret in Key Vault
  → azurerm_key_vault_secret in layer_5/secrets_tagging_service.tf
  → CSI SecretProviderClass mounts it to the pod
  → Helm values.yaml injects it as DB_PASSWORD env var
```

***

**Example 4 — Pipeline lookup:**

```
You:  Show me the deployment pipeline for newAd services
```

HiveMind calls `get_pipeline` → returns pipeline YAML reference with stages, template refs, service refs, environment bindings, and approval gates.

***

**Example 5 — Impact analysis:**

```
You:  If I change auth-service, what breaks?
```

HiveMind calls `impact_analysis` → returns the dependency tree:

```
Risk Level: HIGH (8 dependents)
Direct: tagging-service, billing-service, notification-service
Transitive: audit-service, reporting-service (via billing-service)
```

***

### Slash commands (Copilot skills)

| Command          | When to use                              | What it does                                                                                                 |
| ---------------- | ---------------------------------------- | ------------------------------------------------------------------------------------------------------------ |
| `/triage`        | Paste any logs or error messages         | Full incident triage: KB search + observability + root cause + remediation                                   |
| `/k8s`           | Pod, node, or Kubernetes issues          | Deep K8s investigation: pod lifecycle, container diagnosis, node health                                      |
| `/secrets`       | Secret, KeyVault, or credential failures | Full secret chain audit: Terraform → KeyVault → CSI → Pod → App                                              |
| `/postmortem`    | After an investigation is complete       | Generates structured RCA report with timeline, contributing factors, MTTR                                    |
| `/recall`        | "Have we seen this before?"              | Searches past saved investigations for similar incidents                                                     |
| `/cert-audit`    | TLS, certificate, or mTLS failures       | TLS/certificate chain investigation: Istio mTLS, cert-manager, KeyVault certs, JVM truststores, ingress TLS  |
| `/db`            | Database or messaging issues             | Database and messaging investigation: connection pools, migrations, deadlocks, replication, message queues   |
| `/perf`          | Performance degradation or slowness      | Performance investigation: latency, throughput, memory leaks, CPU throttling, GC pressure, thread exhaustion |
| `/diff-branches` | Compare branches                         | Structured diff between Git branches categorized by file type (pipeline/terraform/helm)                      |
| `/get-entity`    | Entity details lookup                    | Full entity profile: metadata, graph edges, related files                                                    |

**How to invoke each:**

```
/triage [paste your error logs here]

/k8s tagging-service-pod-xyz  default

/secrets tagging-service

/postmortem
(run this after you've completed an investigation in the same chat)

/recall tagging-service CrashLoopBackOff

/cert-audit tagging-service
(investigates TLS/cert issues for the service)

/db tagging-service
(investigates database connectivity, pool exhaustion, migration issues)

/perf tagging-service
(investigates latency spikes, memory leaks, CPU throttling)

/diff-branches release_26_2 release_26_3
(compare two branches with categorized file diffs)

/get-entity auth-service
(full entity profile with relationships and file references)
```

***

### Using specific agents

You can invoke agents directly using the `@` syntax:

| Agent                    | When to use                       | Example                                                               |
| ------------------------ | --------------------------------- | --------------------------------------------------------------------- |
| `@hivemind-team-lead`    | Full investigation coordinator    | `@hivemind-team-lead investigate this incident: [logs]`               |
| `@hivemind-investigator` | Direct KB investigation           | `@hivemind-investigator what caused the tagging-service crash?`       |
| `@hivemind-devops`       | Pipeline and Helm questions       | `@hivemind-devops Show me the deploy pipeline for client-service`     |
| `@hivemind-architect`    | Terraform and infra questions     | `@hivemind-architect What Terraform layer owns the AKS cluster?`      |
| `@hivemind-security`     | Secret and identity questions     | `@hivemind-security Why is tagging-service failing to mount secrets?` |
| `@hivemind-analyst`      | Impact and blast radius questions | `@hivemind-analyst What's the blast radius of changing auth-service?` |
| `@hivemind-planner`      | Runbook and plan creation         | `@hivemind-planner Create a runbook for upgrading tagging-service`    |

***

### Saving and recalling investigations

After completing an investigation:

```
You:  Save this investigation
```

HiveMind saves the root cause, resolution, files cited, and tags to memory.

Next time you see a similar issue:

```
You:  /recall tagging-service CrashLoopBackOff
```

Or:

```
You:  Have we seen CrashLoopBackOff on tagging-service before?
```

HiveMind searches past saved investigations and returns matching root causes and resolutions.

***

## Using HiveMind with Claude Agent in VS Code

### Setup (one time)

1. **Enable Claude Agent** in VS Code settings:
   ```JSON
   "github.copilot.chat.claudeAgent.enabled": true
   ```
2. **Enable third-party agents** in GitHub Copilot settings (see [GitHub docs on enabling third-party agents](https://docs.github.com/en/copilot/using-github-copilot/using-extensions-to-integrate-external-tools-with-copilot-chat))
3. **Verify CLAUDE.md** exists at the project root (it does — checked into the repo)

### Starting a Claude Agent session

1. Open Chat view (Ctrl+Alt+I)
2. Click New Chat (+)
3. Session Type dropdown → select **"Claude" (local)**
   OR: Session Type → "Cloud" → Partner Agent → "Claude"
4. HiveMind MCP tools load automatically (same `.vscode/mcp.json`)

### Claude Agent slash commands

| Command          | What it does                                       |
| ---------------- | -------------------------------------------------- |
| `/memory`        | View/edit CLAUDE.md (HiveMind persistent context)  |
| `/init`          | Initialize CLAUDE.md if missing                    |
| `/agents`        | Create and manage HiveMind subagents               |
| `/triage`        | Same as Copilot — incident triage                  |
| `/k8s`           | Same as Copilot — K8s debug                        |
| `/secrets`       | Same as Copilot — secret audit                     |
| `/postmortem`    | Same as Copilot — explicit postmortem only         |
| `/recall`        | Same as Copilot — investigation memory             |
| `/cert-audit`    | Same as Copilot — TLS/certificate investigation    |
| `/db`            | Same as Copilot — database/messaging investigation |
| `/perf`          | Same as Copilot — performance investigation        |
| `/diff-branches` | Same as Copilot — structured branch diff           |
| `/get-entity`    | Same as Copilot — entity profile lookup            |

### Parallel subagents (Claude Agent exclusive)

This is the key advantage of Claude Agent over Copilot Chat.

* **Copilot Chat**: agents work one at a time (sequential handoffs)
* **Claude Agent**: agents work simultaneously (parallel subagents)

```
  You paste logs
       │
       ▼
  team-lead spawns IN PARALLEL:
  ┌────────────────────────────────────────────┐
  │  [investigator] → queries KB for root cause │
  │  [security]     → checks secret flow        │
  │  [devops]       → checks Helm/pipeline       │
  │  [analyst]      → checks impact/blast radius  │
  └────────────────────────────────────────────┘
       │
       ▼  All finish simultaneously
  team-lead synthesizes → single unified answer
```

**How to trigger parallel investigation:**

Just paste logs — `team-lead` auto-detects the incident and delegates to specialists in parallel.

Or explicitly:

```
@hivemind-team-lead investigate this incident: [paste logs]
```

### Handoff chains

After an agent responds, handoff buttons appear:

* After investigation → **"Generate Postmortem"** button appears
* After planning → **"Start Implementation"** button appears

Click the handoff button → switches to the target agent with all context pre-filled.

Full handoff chains:

```
Incident → investigator → team-lead → postmortem
Request  → planner → devops (implement)
```

Maximum 3 handoff hops per investigation. Maximum 8 total consultations per task.

### Using agents directly in Claude Agent

Same `@` syntax works:

```
@hivemind-investigator investigate tagging-service CrashLoopBackOff
@hivemind-security audit secret mounts for tagging-service
@hivemind-devops show me the deploy pipeline for client-service
```

***

## All 23 MCP Tools Reference

All tools are exposed via the HiveMind MCP server and callable from both Copilot Chat and Claude Agent.

| Tool                            | Description                                                  | Example use                                     |
| ------------------------------- | ------------------------------------------------------------ | ----------------------------------------------- |
| `hivemind_get_active_client`    | Get the currently active client name                         | "Which client am I working with?"               |
| `hivemind_get_active_branch`    | Get the currently active branch                              | "Which branch am I on?"                         |
| `hivemind_query_memory`         | 3-stage hybrid search (BM25+ChromaDB → RRF → FlashRank), confidence-gated via `retrieval_quality` | "Resource limits for tagging-service"           |
| `hivemind_query_expand`         | Budgeted multi-query retrieval (≤4 variants, HyDE/decomposition) when query_memory quality is low | "How does the app get its DB password?" (after a low-quality hit) |
| `hivemind_query_graph`          | Traverse entity relationship graph (BFS)                     | "What depends on auth-service?"                 |
| `hivemind_dependency_query`     | Graph-first dependency lane (+1 budgeted vector lookup for citations) | "What breaks if auth-service changes?"          |
| `hivemind_get_entity`           | Look up a specific entity by name                            | "Get full details of tagging-service"           |
| `hivemind_search_files`         | Search indexed files by name, type, or repo                  | "Find all values.yaml files"                    |
| `hivemind_get_pipeline`         | Deep-parse a Harness pipeline YAML                           | "Deployment pipeline for newAd"                 |
| `hivemind_get_secret_flow`      | Trace secret lifecycle (Key Vault → K8s → Pod)               | "How does tagging-service get its DB password?" |
| `hivemind_impact_analysis`      | Assess blast radius of a change                              | "What breaks if auth-service changes?"          |
| `hivemind_diff_branches`        | Compare two branches of a repository                         | "Diff release\_26\_2 vs release\_26\_3"         |
| `hivemind_list_branches`        | List indexed branches with tier classification               | "What branches are indexed?"                    |
| `hivemind_check_branch`         | Validate a branch is indexed / exists on remote              | "Is release\_26\_4 indexed?"                    |
| `hivemind_set_client`           | Switch active client context                                 | "Switch to client2"                             |
| `hivemind_write_file`           | Write file with branch protection enforcement                | "Create a fix on the working branch"            |
| `hivemind_read_file`            | Read actual file content from a repo                         | "Show me the full pipeline YAML"                |
| `hivemind_propose_edit`         | Propose or apply an edit to a file                           | "Change the replica count to 3"                 |
| `hivemind_save_investigation`   | Save investigation to memory for future recall               | "Save this investigation"                       |
| `hivemind_recall_investigation` | Search past saved investigations                             | "Have we seen this before?"                     |
| `hivemind_hti_get_skeleton`     | Get YAML/HCL file skeleton for structural navigation         | "Show me the structure of the deploy pipeline"  |
| `hivemind_hti_fetch_nodes`      | Fetch full content at specific node paths                    | "Get the Deploy stage steps"                    |
| `hivemind_ensure_fresh`         | Compare sync state vs remote HEAD, auto-sync if stale        | "Is my KB up to date?"                          |

***

## HTI — Structural Navigation (Tools #19 and #20)

HTI (HiveMind Tree Intelligence) is HiveMind's precision retrieval system for navigating YAML and HCL infrastructure files by structure, not by keyword similarity.

### When to use HTI vs query\_memory

| Use HTI when...                                     | Use query\_memory when...                |
| --------------------------------------------------- | ---------------------------------------- |
| "What are the steps in the Deploy stage?"           | "Which services use KeyVault?"           |
| "What Terraform variables are in prod module?"      | "Find all liveness probe configs"        |
| "Show the rollback config for presentation-service" | "Which pipelines reference connector X?" |
| "What Helm values override staging vs production?"  | "Find anything about nginx"              |
| Specific structural element in a known file         | Search across all repos                  |

### How HTI works (what Copilot/Claude does automatically)

When you ask a structural question, Copilot/Claude:

1. Calls `hivemind_hti_get_skeleton` → gets the file's structure (keys + paths)
2. Reasons over the skeleton: "Deploy stage is at `root.pipeline.stages[3]`"
3. Calls `hivemind_hti_fetch_nodes` → gets exact content at that path
4. Answers with complete, path-annotated content

You don't need to invoke HTI explicitly — just ask structural questions.

### Example HTI queries that work well

* "What are all the steps in the Deploy stage of cd\_deploy\_env?"
* "Show me all approval gates in the presentation-service pipeline"
* "What Terraform variables are defined in Eastwood layer 5?"
* "What resource limits are set for tagging-service in Helm?"
* "Show the versioning stage configuration for newAd pipelines"
* "What environment variables does presentation-service inject?"

### HTI Setup (for new clients)

After crawling a new client, also set up HTI:

```Shell
make hti-setup CLIENT=<client>
```

This runs migration (creates `hti_skeletons` and `hti_nodes` tables) then indexes all repos (3,369 files = \~140K nodes for acme).

### Keeping HTI updated

HTI updates automatically when you run:

* `make sync` → syncs KB and HTI together (incremental, fast)
* `make crawl` → full crawl also re-indexes HTI

HTI uses mtime-based incremental indexing — only re-indexes changed files. A typical daily sync updates HTI in < 30 seconds.

### HTI index status

Check what's indexed:

```Shell
make hti-status
make hti-status CLIENT=acme
```

***

## Benchmark Suite

HiveMind includes an automated benchmark to validate KB accuracy after indexing, syncing, or making changes.

For exact accuracy measurement across both configured projects, use the separate [Strict Copilot Benchmark Guide](benchmarks/STRICT_BENCHMARK_GUIDE.md). It defines 40 source-pinned ACME questions and 40 ACME_AI questions, blind five-question Copilot batches, independent judging, deterministic scoring, reproducibility artifacts, and the zero-external-API boundary.

### Overview

Two question sets are available:

| Version | Questions | Difficulty | Source                                                                                                                                                                                                               |
| ------- | --------- | ---------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **v1**  | 30        | Standard   | Manual benchmark questions covering HTI structural, broad search, and cross-repo queries                                                                                                                             |
| **v2**  | 30        | Hard       | Generated from deep exploration of all 7 ACME repos — tests non-obvious details like Redis ACL patterns, CIDR calculations, init container sidecars, KEDA autoscaling, disabled role assignments, and ASB queue RBAC |

Each question defines a tool call sequence and validators. Scoring: 3=correct+citation+path, 2=correct+citation, 1=correct only, 0=wrong/missing.

### Running benchmarks

```Shell
# Run v2 (default — 30 hard questions)
make benchmark

# Run v1 (30 original questions)
make benchmark-v1

# Run only structural questions (category A)
make benchmark-quick

# Save report to file
make benchmark-report

# Advanced: single question, JSON output, custom client
python benchmarks/run_benchmark.py --question A1 --verbose
python benchmarks/run_benchmark.py --json > results.json
python benchmarks/run_benchmark.py --client other-client --version v1
```

### Exit code

The benchmark exits with code 0 if accuracy >= 75%, otherwise 1. This makes it usable in CI pipelines.

### When to run

* After `make crawl` or `make sync` — verify nothing regressed
* After `make chromadb` — confirm vector search is working
* After `make hti-setup` — confirm structural retrieval works
* Before a release — full validation of KB quality

***

## Daily Workflow

### Morning routine (2 minutes)

```Shell
make sync
make sync WORKERS=4          # optional: use parallel workers for faster sync
```

* Runs automatically at 01:00 daily via the `HiveMind-NightlySync` scheduled task (runs `sync_kb_nightly.bat`: branch rotation → sync → HTI index → memory GC)
* A failed stage is recorded in `memory\sync_log.txt` and returns a nonzero nightly result even if later stages succeed. If Windows denies access to an expired quarantine, GC logs a warning, excludes it from reclaimed space and retries on the next run without changing permissions.
* The nightly wrapper sets `PYTHONUNBUFFERED=1` for its child processes. Follow stage starts and completed embedding batches with `Get-Content .\memory\sync_log.txt -Tail 20 -Wait`. A long batch may not print anything until it finishes.
* The optional local Atlas orchestrator calls `sync_kb_nightly.bat` in stages: `--prepare` (rotate and fetch), `--sync` (index without fetching), `--hti`, and `--gc`. The standalone wrapper still runs the complete sequence. Both paths defer HTI to its own stage instead of doing it twice. Only run cleanup with operator approval.
* Parallel workers check each branch against its own starting commit. If a branch moves during indexing, it retries on the next sync without blocking other completed branches.
* A new branch stays pending until vector population succeeds. Interrupted work retries on the next sync. Keep local client configuration, generated indexes, and checkpoint files outside version control. Do not use `--bootstrap` to recover incomplete embeddings: it explicitly trusts current branch tips.
* New release branches can share unchanged vectors when the configured default branch has a verified compatible index at its current commit. Git identifies changed paths; the graph still covers the whole release. Missing or incompatible baseline evidence requires a full crawl. This does not repair old indexes automatically.
* Shows which repos have changes
* Re-indexes only changed files (\~2-5 minutes)
* **Automatically updates HTI index** (incremental, < 30 seconds for unchanged files)

### Nightly task setup (survives a machine rebuild)

The nightly task is registered with one command — re-run it any time, it
converges on the same definition:

```Shell
make nightly-setup
```

This registers `\HiveMind\HiveMind-NightlySync` (daily 01:00, runs
`sync_kb_nightly.bat`) with the wake-from-sleep settings baked in:
WakeToRun, StartWhenAvailable, run-on-battery, don't-stop-on-battery, and
wake timers enabled while on battery. It self-elevates (UAC prompt) because
replacing the task and the powercfg step need admin. Use
`-Time 02:30`-style override via
`powershell -File scripts\setup_nightly_task.ps1 -Time 02:30`.

`scripts/fix_nightly_task.ps1` remains as a minimal elevated repair that
patches wake settings onto an existing task without re-registering it.

### Health check

```Shell
make doctor              # all clients
make doctor CLIENT=acme  # one client
```

One read-only command that reports: disk per client, SQLite freelist
bloat %, orphaned segment dirs, stale collections, last sync age per
repo/branch, BM25 FTS index state, embedding-model stamp, investigation
counts, nightly task health (last run/result/WakeToRun), and the latest
benchmark score. Warnings tell you exactly which command fixes what
(usually `make gc APPLY=1`). `python scripts/doctor.py --strict` exits 1
on any warning for scripting.

### Before investigating an incident

```Shell
make status CLIENT=acme
```

Check that the KB is fresh. If stale:

```Shell
make sync CLIENT=acme
```

### During investigation

1. Open Copilot Chat or Claude Agent session
2. Paste logs or describe the issue
3. HiveMind auto-investigates (incident detection is automatic)
4. If it's a new incident pattern: say **"Save this investigation"**

### New release branch (every 2 weeks)

```Shell
make sync
```

Sync detects new branches on remote and asks if you want to add them. Answer `y` to add and index the new branch. Takes \~30 minutes for one new branch.

### Automatic branch rotation (after a release cut)

The nightly job (`sync_kb_nightly.bat`) runs branch rotation for **every** client before syncing, so a release cut is picked up without manual edits. After sync + HTI it also runs `make gc`-equivalent cleanup (`scripts/gc_memory.py --apply`), so collections for rotated-out branches that lingered (e.g. a locked DB at rotation time), orphaned segment dirs, stale HTI rows, old investigations, and SQLite freelist bloat are reclaimed automatically over time:

```Shell
make rotate-branches                 # all discovered clients (uses per-client rotate_keep)
make rotate-branches CLIENT=acme     # one client
make rotate-branches CLIENT=acme KEEP=4   # override the keep count for this run
```

Rotation reads each client's remotes, keeps the newest `rotate_keep` release branches (set per client in `repos.yaml`; defaults to 4), updates `shared_branches`, and with `--cleanup` deletes the data for branches that aged out. Requirements and notes:

* The client must use the **`shared_branches`** format (a top-level list + repos that inherit it). Clients still on the legacy per-repo `branches` format are skipped with a notice — convert them by moving the shared release branches into a `shared_branches` block and adding `default_branch` per repo (a repo whose default isn't `main`, e.g. `develop`, gets `main` swapped for its default when inheriting).
* New clients are auto-detected: any `clients/<name>/repos.yaml` with `shared_branches` is rotated automatically — no nightly edit needed.
* Pin `branches:` on a repo to opt it out of rotation (e.g. repos that only track `main`).
* Preview first with `--dry-run`: `python scripts/rotate_branches.py --all-clients --cleanup --dry-run`.

***

## Keeping the KB Updated

### When to run what

| Situation                   | Command                          | KB updated | HTI updated | Time                 |
| --------------------------- | -------------------------------- | :--------: | :---------: | -------------------- |
| Daily changes               | `make sync`                      |     Yes    |  Yes (auto) | \~2-5 min            |
| New release branch          | `make sync` (auto-detects)       |     Yes    |  Yes (auto) | \~30 min             |
| New repo added              | `make add-client` → `make crawl` |     Yes    |  Yes (auto) | \~2 hours            |
| Full re-index               | `make crawl CLIENT=x`            |     Yes    |  Yes (auto) | \~2 hours            |
| Full re-index (all clients) | `make crawl-all`                 |     Yes    |  Yes (auto) | \~2 hours per client |
| Populate ChromaDB           | `make chromadb CLIENT=x`         |      -     |      -      | \~3 hours            |
| HTI only                    | `make hti-index CLIENT=x`        |     No     |     Yes     | \~5 min              |
| Check KB status             | `make status`                    |      -     |      -      | instant              |
| Check HTI status            | `make hti-status`                |      -     |      -      | instant              |

### ChromaDB vs BM25

HiveMind's `query_memory` uses a 3-stage hybrid retrieval pipeline:

1. **BM25 keyword search** + **ChromaDB semantic search** run in parallel (top-20 each)
2. **Reciprocal Rank Fusion** (RRF, k=60) merges both result sets by rank
3. **FlashRank cross-encoder** reranks the fused results for true query-document relevance

Result fields: `rrf_score` (fusion confidence — high when both methods agree), `flashrank_score` (cross-encoder relevance — most important for your specific query), `retrieval_method` (`hybrid_rrf_reranked` or `hybrid_rrf_no_rerank` if FlashRank is unavailable).

Both search backends are always used together. ChromaDB is better at understanding synonyms and related concepts (e.g., searching "memory limits" also finds "resource requests"). BM25 is better for exact matches.

BM25 is served from a persisted SQLite FTS5 index (`memory/<client>/vectors/bm25_fts.sqlite3`) — searches take ~100ms with near-zero RAM, instead of loading every JSON chunk file into memory per process. The index refreshes itself: incrementally after every populate/sync, and lazily at query time when a chunk JSON changes. `python scripts/build_bm25_fts.py` warms it manually (e.g. for a brand-new client before the first query). Query embeddings are also cached per query text, so repeated phrasings skip the embedding step.

Run `make chromadb CLIENT=x` once to populate ChromaDB from existing JSON data. After that, `make sync` keeps both in sync.

**Optional retrieval upgrades** (all local, no paid services, defaults unchanged):
- `HIVEMIND_EMBED_MODEL=<sentence-transformers model>` — swap the embedding model (e.g. `BAAI/bge-small-en-v1.5`). Triggers a full re-embed on the next populate; benchmark with `make benchmark` before committing.
- `HIVEMIND_RERANK_MODEL=<flashrank model>` — swap the FlashRank reranker.
- If hybrid search is still loading after 70% of the MCP time budget, a local keyword lookup competes for the remaining time. `bm25_timeout_fallback` results are `unscored` leads, not semantic matches. Verify the cited source before relying on them.
- `contextual_embeddings: true` in a client's `repos.yaml` — embed each chunk with a templated situating context (Anthropic Contextual Retrieval, LLM-free). One-time full re-embed of that client on the next populate; run overnight.

### Branch overlay dedup

Release branches usually share 95%+ of their content with the default branch, yet a full per-branch ChromaDB collection stores a complete copy. With branch overlay dedup, non-default branch collections store **only the chunks of files that diverge** from the default branch; identical chunks are copied (not re-embedded) and queries transparently merge the overlay with the default-branch collection for everything else. JSON chunk files and BM25 are unaffected (they stay full per branch and remain the rebuildable source of truth).

This is **on by default** for acme and acme_ai (`dedup_branches: true` in their `repos.yaml`) and is defaulted on by the add-client wizard, so new clients get it automatically. Once the flag is set, **every** re-embed path honors it without any extra flag — `make chromadb`, `make rebuild-branches`, `make crawl`, and `make sync`/`make full-sync` all build overlays directly rather than full collections.

**Enabling for a client that doesn't have it** — add to its `repos.yaml` and repopulate:

```yaml
dedup_branches: true
```

```
make chromadb CLIENT=<client>
```

(A one-time `make chromadb` after enabling converts existing full release collections into overlays — fast, since identical chunks are copied from the base, not re-embedded.)

**Legacy collections need a one-time restamp.** Overlay (and the delta copy) only engages when the repo's *default* collection carries the current `embedding_model` stamp and per-chunk `content_hash`. Collections embedded before stamping existed carry neither, so populate falls back to a full re-embed of their release branches (you'll see `embedding model stamp mismatch ... (source=None)` warnings). Fix it without re-embedding:

```
make restamp CLIENT=<client>                              # all collections for the client
python scripts/populate_chromadb.py --client <client> --restamp --collections <name> ...   # specific ones
```

`restamp` pages through each unstamped collection and writes `embedding_model` + `content_hash` onto the existing records **in place** (ChromaDB metadata update — embeddings are never recomputed), so it finishes in minutes even for a 400k-chunk collection. It only touches collections whose stamp is missing; a collection stamped with a genuinely *different* model is left alone (re-embed that one instead). After restamping the defaults, `make rebuild-branches` / `make chromadb` build true overlays for every release branch.

Each non-default collection gets a sidecar manifest at `memory/<client>/vectors/<repo>_<branch>.manifest.json` recording its base collection, the shadowed (divergent/deleted) files, and a base fingerprint. Populate recomputes overlay membership on every run, so base drift (the default branch moving ahead nightly) is handled automatically — an unchanged base is a cheap fingerprint-match skip.

**Verifying:**

```
python scripts/populate_chromadb.py --client <client> --verify
```

Overlay collections report `[OK] OVERLAY` with a `N own + M via <base>` breakdown. `[!] STALE` means the base changed since the overlay was built — run populate again. In query results, content served from the base for a branch query carries `inherited_from` and a citation like `branch: release_26_6 (shared with develop)`.

**Rolling back** — remove the flag (or pass `--no-dedup-branches`) and rebuild:

```
make rebuild-branches CLIENT=<client>
```

This deletes the manifests and restores full branch collections from the retained JSON via delta-copy (minutes, not hours). A plain `make chromadb` with the flag off also rebuilds overlays back into full collections.

***

## Troubleshooting

### HiveMind tools not appearing in Copilot Chat

1. Check `make server` is running in a terminal
2. Check `.vscode/mcp.json` has the correct Python path
3. Restart VS Code (Copilot re-reads MCP config on startup)

### Bridge project not found or timeouts

Set `HAWKEYE_ROOT` and `SHERLOCK_ROOT` in the HiveMind server's `env` block in
the effective MCP configuration, pointing to the actual project directories.
User-level and workspace-level MCP entries can both exist; keep their paths
consistent. Restart the HiveMind MCP server after configuration or bridge code
changes. Sherlock supports the `sherlock/main.py` package entrypoint and the
older root-level `main.py` layout.

Atlas defaults to HiveMind's sibling `Atlas` directory; `ATLAS_ROOT` overrides
it. A successful standalone bridge call does not verify the full MCP request
path. Check through HiveMind with `hivemind_hawkeye_ping`,
`hivemind_sherlock_list_profiles`, and `hivemind_atlas_status`, including a repeat
call. Client contexts are owned by dedicated tasks and closed at server
shutdown to prevent request-task cancel-scope errors.

### Wrong results or stale data

1. Run `make sync` to update the KB with latest repo changes
2. Run `make status` to see which branches are indexed and when they were last synced

### ChromaDB slow or empty

1. Run `make chromadb CLIENT=<client>` to populate it
2. HiveMind falls back to BM25 automatically if ChromaDB is empty — no data loss

### New branch not found

1. Run `make sync` — it detects new branches on remote automatically
2. Answer `y` when it asks to add the new branch

### Investigation saved but /recall finds nothing

1. Check `memory/<client>/investigations/` folder exists
2. Run manually: `python tools/recall_investigation.py --client <client> --query "<search terms>"`

### Claude Agent not seeing HiveMind tools

1. Verify `CLAUDE.md` exists at the project root
2. Check VS Code setting: `github.copilot.chat.claudeAgent.enabled = true`
3. Restart VS Code and start a fresh Claude session

### HTI not returning results

1. Run `make hti-status CLIENT=<client>` to check if HTI is indexed
2. If not indexed: `make hti-setup CLIENT=<client>`
3. If indexed but stale: `make hti-index CLIENT=<client> FORCE=true`

### `ModuleNotFoundError`

Run `make setup` to install dependencies into the virtual environment.

### First query is slow (~2-5 seconds)

Normal. The FlashRank cross-encoder model (~50MB) loads on first query and is then cached for the session. Subsequent queries use the cached model (~500ms total retrieval).

### ChromaDB import error

Use Python 3.12 or 3.13 — ChromaDB does not support Python 3.14+.

***

## Quick Reference Card

### 5 Most Common Prompts

```
1. "What are the resource limits for <service>?"
2. [paste error logs]  ← auto-triggers investigation
3. "How does <service> get its database password?"
4. "If I change <service>, what breaks?"
5. "Have we seen this before?" or /recall <service> <error>
```

### All 10 Slash Commands

```
/triage [paste logs]           Full incident investigation
/k8s <pod-name> <namespace>   Deep K8s debugging
/secrets <service-name>        Secret chain audit
/postmortem                    Generate RCA report (after investigation)
/recall <service> <error>      Search past investigations
/cert-audit <service-name>     TLS/certificate chain investigation
/db <service-name>             Database/messaging investigation
/perf <service-name>           Performance degradation investigation
/diff-branches <branch1> <branch2>  Structured branch diff
/get-entity <entity-name>     Full entity profile lookup
```

### All 23 MCP Tools

See the [All 23 MCP Tools Reference](#all-23-mcp-tools-reference) table
above — one canonical list per document, so the cheat sheet can't drift
out of sync with it. (Definitions: `hivemind_mcp/tools/core.py`.)

### Make Commands Cheat Sheet

```
make setup              First-time setup (venv + deps)
make add-client         Add a new client (interactive wizard)
make crawl CLIENT=x     Index a single client (~2 hours) + HTI
make chromadb CLIENT=x  Populate ChromaDB (~3 hours, optional)
make chromadb-all       Populate ChromaDB for all clients
make server             Start MCP server (keep running)
make start              Start HiveMind background watcher daemon
make stop               Stop HiveMind background watcher daemon
make sync               Daily sync — updates KB + HTI (~5 min, or ~2 min with WORKERS=4)
make sync WORKERS=4     Sync with parallel workers
make status             Check what's indexed (instant)
make doctor             Health dashboard (disk, bloat, sync age, nightly task)
make gc                 Show reclaimable disk (dry-run)
make gc APPLY=1         Reclaim disk (stale collections, orphans, VACUUM)
make nightly-setup      Register/repair the nightly scheduled task
make test               Run test suite
make verify             Run tests + KB status + ChromaDB + HTI check
make crawl-all          Re-index all clients (slow) + HTI
make recall CLIENT=x QUERY=y  Search past investigations
make full-sync          Fetch remotes + sync + ChromaDB + HTI
make full-sync CLIENT=x Full sync pipeline for one client
make bootstrap-state    Seed sync baseline from current HEAD
make bootstrap-embed    Seed embed state from ChromaDB
make check-freshness    Check branch freshness vs remote
make benchmark          Run v2 benchmark (30 hard questions)
make benchmark-v1       Run v1 benchmark (30 original questions)
make benchmark-quick    Run one benchmark category
make benchmark-report   Run v2 + save report to file
make hti-setup CLIENT=x Full HTI setup (migrate + index)
make hti-index CLIENT=x Index repos into HTI structural DB
make hti-index          Index all clients into HTI
make hti-index WORKERS=4 Index HTI with parallel workers
make hti-status         Show HTI index status
make hti-migrate CLIENT=x Run HTI schema migration
```

### When to Use Copilot Chat vs Claude Agent

| Feature                               | Copilot Chat | Claude Agent |
| ------------------------------------- | ------------ | ------------ |
| HiveMind KB access                    | Yes          | Yes          |
| All 23 MCP tools                      | Yes          | Yes          |
| Slash commands (/triage, /k8s, etc.)  | Yes          | Yes          |
| Sequential agent handoffs             | Yes          | Yes          |
| Parallel subagent investigation       | No           | Yes          |
| Handoff chain buttons                 | No           | Yes          |
| Direct file access (read local files) | No           | Yes          |
| Terminal command execution            | No           | Yes          |
| /memory command (CLAUDE.md)           | No           | Yes          |

**Rule of thumb:** Use Copilot Chat for quick questions. Use Claude Agent for complex incidents that benefit from parallel investigation.
