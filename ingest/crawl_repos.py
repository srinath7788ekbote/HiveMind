"""
Crawl Repos — Main ingestion orchestrator

Reads the client's repos.yaml, clones/pulls repos, runs discovery,
extracts relationships, embeds chunks, and builds the profile.

Usage:
    python ingest/crawl_repos.py --client dfin --config clients/dfin/repos.yaml
    python ingest/crawl_repos.py --client dfin --config clients/dfin/repos.yaml --branch develop
    python ingest/crawl_repos.py --client dfin --config clients/dfin/repos.yaml --incremental
"""

import argparse
import json
import os
import sys
import time
from pathlib import Path

# Add project root to path
PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from ingest.discovery.build_profile import build_profile
from ingest.extract_relationships import extract_relationships, save_to_graph_db
from ingest.embed_chunks import embed_repo
from ingest.branch_indexer import BranchIndex, get_current_branch, get_repo_branches, classify_branch_tier
from ingest.classify_files import classify_directory, classify_file_list
from sync.git_utils import (
    get_head_hash,
    checkout_branch,
    has_uncommitted_changes,
    switch_github_account,
    fetch_and_update_branches,
)


def _load_config(config_path: str) -> dict:
    """Load client configuration from YAML or JSON file."""
    p = Path(config_path)
    if not p.exists():
        print(f"ERROR: Config file not found: {config_path}", file=sys.stderr)
        sys.exit(1)

    content = p.read_text(encoding='utf-8')

    # Try YAML first
    try:
        import yaml
        config = yaml.safe_load(content) or {}
    except ImportError:
        config = None

    if config is None:
        # Try JSON
        try:
            config = json.loads(content)
        except json.JSONDecodeError:
            config = None

    if config is None:
        # Manual YAML-like parsing for simple configs
        config = {"repos": []}
        current_repo = None
        for line in content.split('\n'):
            line = line.strip()
            if not line or line.startswith('#'):
                continue
            if line.startswith('client_name:'):
                config['client_name'] = line.split(':', 1)[1].strip().strip('"\'')
            elif line.startswith('- name:'):
                if current_repo:
                    config["repos"].append(current_repo)
                current_repo = {"name": line.split(':', 1)[1].strip().strip('"\''), "branches": []}
            elif current_repo and line.startswith('path:'):
                current_repo["path"] = line.split(':', 1)[1].strip().strip('"\'')
            elif current_repo and line.startswith('type:'):
                current_repo["type"] = line.split(':', 1)[1].strip().strip('"\'')
            elif current_repo and line.startswith('- ') and current_repo.get("branches") is not None:
                branch = line[2:].strip().strip('"\'')
                if branch and not branch.startswith('name:'):
                    current_repo["branches"].append(branch)
        if current_repo:
            config["repos"].append(current_repo)

    # Resolve shared_branches: repos without explicit branches inherit the shared list
    from sync.config_loader import resolve_repo_branches
    shared = config.get("shared_branches")
    for repo in config.get("repos", []):
        if not repo.get("branches"):
            repo["branches"] = resolve_repo_branches(repo, shared)

    return config


def _ensure_memory_dir(client: str) -> Path:
    """Create and return the memory directory for a client."""
    mem_dir = PROJECT_ROOT / "memory" / client
    mem_dir.mkdir(parents=True, exist_ok=True)
    return mem_dir


def _seed_sync_state(client: str, repos: list[dict], mem_dir: Path):
    """Create sync_state.json from current HEAD hashes so 'make sync' has a baseline."""
    state_path = mem_dir / "sync_state.json"
    state = {}
    if state_path.exists():
        try:
            state = json.loads(state_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            state = {}

    for repo_config in repos:
        repo_path = repo_config.get("path", "")
        repo_name = repo_config.get("name", "")
        if not repo_path or not Path(repo_path).exists():
            continue
        for branch in repo_config.get("branches", ["main"]):
            key = f"{repo_name}/{branch}"
            commit = get_head_hash(repo_path, branch)
            if commit:
                state[key] = {
                    "commit": commit,
                    "synced_at": time.strftime("%Y-%m-%d %H:%M"),
                }

    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps(state, indent=2), encoding="utf-8")


def _merge_entities(
    entities_path: str,
    new_entities: list[dict],
    crawled_combos: set[tuple[str, str]],
    incremental: bool,
) -> list[dict]:
    """Merge freshly-crawled entities into the existing entities.json contents.

    - Full crawl of a (repo, branch): replace ALL of that combo's prior entries
      with the freshly classified set (so deletions are reflected), and keep
      every other repo/branch untouched.
    - Incremental crawl (changed_files): upsert per (repo, branch, file) so the
      unchanged files' entities survive.

    This prevents a targeted/incremental crawl from clobbering the global
    entities index that search_files / get_secret_flow / impact_analysis read.
    """
    existing: list[dict] = []
    p = Path(entities_path)
    if p.exists():
        try:
            loaded = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(loaded, list):
                existing = [e for e in loaded if isinstance(e, dict)]
        except (json.JSONDecodeError, OSError):
            existing = []

    if not existing:
        return new_entities

    if incremental:
        # Upsert by (repo, branch, file)
        by_key = {(e.get("repo"), e.get("branch"), e.get("file")): e for e in existing}
        for e in new_entities:
            by_key[(e.get("repo"), e.get("branch"), e.get("file"))] = e
        return list(by_key.values())

    # Full crawl: drop prior entries for the combos we just rebuilt, keep the rest
    kept = [e for e in existing
            if (e.get("repo"), e.get("branch")) not in crawled_combos]
    return kept + new_entities


def crawl(
    client: str,
    config_path: str,
    branches: list[str] = None,
    incremental: bool = False,
    verbose: bool = False,
    changed_files: list[str] | None = None,
    repo_name_filter: str | None = None,
    chunks_only: bool = False,
    fetch: bool = False,
) -> dict:
    """
    Main crawl function. Orchestrates all ingestion steps.

    Args:
        client: Client name.
        config_path: Path to repos.yaml.
        branches: Specific branches to index. If None, use config defaults.
        incremental: Only update changed files.
        verbose: Print detailed progress.
        changed_files: Optional list of relative file paths that changed.
            When provided, only these files are classified/embedded (fast sync).
        repo_name_filter: Optional repo name to process. Skips all other repos.
        chunks_only: Skip ChromaDB embedding -- write JSON chunk files only.
            Pair with populate_chromadb.py (branch-delta) to embed cheaply.
        fetch: Switch GitHub account (config 'github_account', if set) and
            fetch + fast-forward each repo's configured branches before
            indexing, so checkouts see current remote state.

    Returns:
        Summary dict with counts and timing.
    """
    start_time = time.time()
    config = _load_config(config_path)
    mem_dir = _ensure_memory_dir(client)

    repos = config.get("repos", [])
    if not repos:
        print("ERROR: No repos configured.", file=sys.stderr)
        return {"error": "No repos configured"}

    if fetch:
        account = config.get("github_account")
        if account:
            if switch_github_account(account):
                print(f"  [>] GitHub account: {account}")
            else:
                print(f"  [!] Could not switch GitHub account to '{account}' "
                      f"-- fetch may fail")

    # Initialize indexes
    branch_index = BranchIndex(str(mem_dir / "branch_index.json"))
    graph_db_path = str(mem_dir / "graph.sqlite")
    entities_path = str(mem_dir / "entities.json")

    total_chunks = 0
    total_edges = 0
    total_files = 0
    all_entities = []
    crawled_combos: set[tuple[str, str]] = set()  # (repo, branch) processed this run
    repos_processed = 0

    for repo_config in repos:
        repo_path = repo_config.get("path", "")
        repo_name = repo_config.get("name", Path(repo_path).name if repo_path else "unknown")

        # Skip repos that don't match the filter
        if repo_name_filter and repo_name != repo_name_filter:
            continue

        if not repo_path or not Path(repo_path).exists():
            if verbose:
                print(f"  SKIP: {repo_name} — path does not exist: {repo_path}")
            continue

        if verbose:
            print(f"\n  Processing: {repo_name} ({repo_path})")

        # Determine branches to index
        repo_branches = branches or repo_config.get("branches", ["default"])

        # Fetch + fast-forward the branches we are about to index
        if fetch:
            fetch_result = fetch_and_update_branches(repo_path, repo_branches)
            if not fetch_result["fetched"]:
                print(f"  WARNING: fetch failed for {repo_name} -- "
                      f"indexing local state")
            elif fetch_result["failed"]:
                for fbranch, msg in fetch_result["failed"]:
                    print(f"  WARNING: {repo_name}/{fbranch} not updated: {msg}")

        original_branch = get_current_branch(repo_path)
        # Restore target: branch name, or HEAD hash when detached
        original_ref = original_branch or get_head_hash(repo_path)
        repo_dirty = has_uncommitted_changes(repo_path)
        checked_out = original_branch
        switched = False

        try:
            for branch in repo_branches:
                if verbose:
                    print(f"    Branch: {branch}")

                # --- Make the working tree match the branch being indexed.
                #     Without this, every branch would index the currently
                #     checked-out branch's files under a wrong branch label. ---
                target = branch if branch not in ("default", "") else original_branch
                if target and target != checked_out:
                    if repo_dirty:
                        print(f"      WARNING: {repo_name} has uncommitted changes -- "
                              f"cannot checkout '{target}', skipping branch '{branch}'")
                        continue
                    if not checkout_branch(repo_path, target):
                        print(f"      WARNING: checkout of '{target}' failed in "
                              f"{repo_name} -- skipping branch '{branch}'")
                        continue
                    checked_out = target
                    switched = True

                # Build absolute paths for changed files if provided
                abs_changed = None
                if changed_files:
                    abs_changed = []
                    for f in changed_files:
                        fp = Path(repo_path) / f
                        if fp.exists():
                            abs_changed.append(str(fp))
                    if verbose and abs_changed:
                        print(f"      (incremental: {len(abs_changed)} changed files)")

                # Classify files — fast path when changed_files is provided
                if verbose:
                    print(f"      [1/3] Classifying files...", end="", flush=True)
                if abs_changed:
                    classifications = classify_file_list(abs_changed, repo_path)
                else:
                    classifications = classify_directory(repo_path, repo_path)
                total_files += len(classifications)
                if verbose:
                    print(f" {len(classifications)} files")

                # Extract relationships — only from changed files when available
                if verbose:
                    print(f"      [2/3] Extracting relationships...", end="", flush=True)
                if abs_changed and len(abs_changed) < 200:
                    # For small change sets, extract from changed files only
                    # (existing edges from unchanged files are already in graph DB)
                    edges = extract_relationships(repo_path, file_classifications=classifications)
                else:
                    edges = extract_relationships(repo_path)
                for edge in edges:
                    edge["branch"] = branch
                total_edges += len(edges)
                if verbose:
                    print(f" {len(edges)} edges")

                # Save edges to graph DB
                save_to_graph_db(edges, graph_db_path)

                # Embed chunks — mtime-based skip handles incremental automatically
                if verbose:
                    print(f"      [3/3] Embedding chunks...", flush=True)
                result = embed_repo(
                    repo_path=repo_path,
                    memory_dir=str(mem_dir),
                    branch=branch,
                    collection_name=f"{repo_name}_{branch}",
                    verbose=verbose,
                    skip_embed=chunks_only,
                    scrub_secrets=config.get("scrub_secrets", True),
                )
                total_chunks += result.get("chunk_count", 0)

                if verbose:
                    skipped = result.get("skipped_files", 0)
                    embedded = result.get("file_count", 0)
                    chunks = result.get("chunk_count", 0)
                    print(f"      Done: {chunks} chunks from {embedded} files ({skipped} unchanged skipped)")

                # Mark branch as indexed with commit hash for incremental sync
                commit_hash = get_head_hash(repo_path, branch)
                branch_index.mark_indexed(repo_name, branch, commit_hash)

                # Collect entities
                crawled_combos.add((repo_name, branch))
                for clf in classifications:
                    if clf["classification"] not in ("skip", "unknown"):
                        all_entities.append({
                            "name": Path(clf["relative_path"]).stem,
                            "type": clf["classification"],
                            "file": clf["relative_path"],
                            "repo": repo_name,
                            "branch": branch,
                        })
        finally:
            # Always restore the branch that was checked out before the crawl
            if switched and original_ref and checked_out != original_ref:
                if not checkout_branch(repo_path, original_ref):
                    print(f"      WARNING: could not restore original branch "
                          f"'{original_ref}' in {repo_name}")

        repos_processed += 1

    # Save entities -- MERGE into the existing entities.json rather than
    # overwriting.  A targeted/incremental crawl (one repo/branch) must not
    # erase entities for repos/branches it didn't touch (search_files,
    # get_secret_flow and impact_analysis all read this global file).
    all_entities = _merge_entities(
        entities_path, all_entities, crawled_combos, incremental=bool(changed_files),
    )
    with open(entities_path, 'w', encoding='utf-8') as f:
        json.dump(all_entities, f, indent=2)

    # Build profile and seed state only for full crawls, not incremental syncs
    if not repo_name_filter and not changed_files:
        if verbose:
            print("\n  Building discovered profile...")

        profile = build_profile(
            client_name=client,
            repo_configs=repos,
            output_dir=str(mem_dir),
        )

        # Set active branch
        default_branch = config.get("default_branch", "develop")
        active_branch_file = mem_dir / "active_branch.txt"
        active_branch_file.write_text(default_branch, encoding='utf-8')

        # Seed sync_state.json so "make sync" has a baseline
        _seed_sync_state(client, repos, mem_dir)

    elapsed = time.time() - start_time

    summary = {
        "client": client,
        "repos_processed": repos_processed,
        "total_files": total_files,
        "total_chunks": total_chunks,
        "total_edges": total_edges,
        "total_entities": len(all_entities),
        "elapsed_seconds": round(elapsed, 2),
        "profile_path": str(mem_dir / "discovered_profile.yaml"),
        "graph_db_path": graph_db_path,
    }

    if verbose:
        print(f"\n  Done in {elapsed:.1f}s")
        print(f"  Files: {total_files} | Chunks: {total_chunks} | Edges: {total_edges} | Entities: {len(all_entities)}")

    return summary


def main():
    parser = argparse.ArgumentParser(description="HiveMind Repo Crawler — ingest repositories")
    parser.add_argument("--client", required=True, help="Client name (e.g., dfin)")
    parser.add_argument("--config", required=True, help="Path to repos.yaml config file")
    parser.add_argument("--branch", action="append", dest="branches", help="Specific branch(es) to index")
    parser.add_argument("--incremental", action="store_true", help="Only update changed files")
    parser.add_argument("--chunks-only", action="store_true",
                        help="Write JSON chunk files only, skip ChromaDB embedding "
                             "(embed later via populate_chromadb.py branch-delta)")
    parser.add_argument("--fetch", action="store_true",
                        help="Switch GitHub account (config github_account) and "
                             "fetch + fast-forward branches before indexing")
    parser.add_argument("--verbose", "-v", action="store_true", help="Verbose output")
    args = parser.parse_args()

    print("=" * 60)
    print("HIVEMIND REPO CRAWLER")
    print("=" * 60)
    print(f"Client: {args.client}")
    print(f"Config: {args.config}")
    if args.branches:
        print(f"Branches: {', '.join(args.branches)}")
    print()

    summary = crawl(
        client=args.client,
        config_path=args.config,
        branches=args.branches,
        incremental=args.incremental,
        verbose=args.verbose,
        chunks_only=args.chunks_only,
        fetch=args.fetch,
    )

    print("\n" + "=" * 60)
    print("CRAWL COMPLETE")
    print("=" * 60)
    for key, value in summary.items():
        print(f"  {key}: {value}")
    print("=" * 60)


if __name__ == "__main__":
    main()
