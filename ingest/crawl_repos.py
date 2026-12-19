"""
Crawl Repos — Main ingestion orchestrator

Reads the client's repos.yaml, clones/pulls repos, runs discovery,
extracts relationships, embeds chunks, and builds the profile.

Usage:
    python ingest/crawl_repos.py --client acme --config clients/acme/repos.yaml
    python ingest/crawl_repos.py --client acme --config clients/acme/repos.yaml --branch develop
    python ingest/crawl_repos.py --client acme --config clients/acme/repos.yaml --incremental
"""

import argparse
import json
import sqlite3
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager, nullcontext
from pathlib import Path

# Add project root to path
PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from ingest.discovery.build_profile import build_profile
from ingest.extract_relationships import extract_relationships, save_to_graph_db
from ingest.embed_chunks import embed_repo
from ingest.branch_indexer import BranchIndex
from ingest.classify_files import classify_directory, classify_file_list
from sync.git_utils import (
    get_current_branch,
    get_head_hash,
    checkout_branch,
    has_uncommitted_changes,
    switch_github_account,
    fetch_and_update_branches,
)

_index_lock = threading.Lock()
_repo_locks: dict[Path, threading.Lock] = {}


@contextmanager
def _working_tree(
    repo_path: str, repo_name: str, branches: list[str], fetch: bool,
) -> Iterator[Callable[[str], bool]]:
    """Keep branch selection, all file reads and restoration exclusive per worktree."""
    root = Path(repo_path).resolve()
    with _index_lock:
        lock = _repo_locks.setdefault(root, threading.Lock())
    with lock:
        if fetch:
            result = fetch_and_update_branches(repo_path, branches)
            if not result["fetched"]:
                print(f"  WARNING: fetch failed for {repo_name} -- indexing local state")
            else:
                for branch, msg in result["failed"]:
                    print(f"  WARNING: {repo_name}/{branch} not updated: {msg}")

        original = get_current_branch(repo_path) or get_head_hash(repo_path)
        current = original
        dirty = has_uncommitted_changes(repo_path)

        def select(branch: str) -> bool:
            nonlocal current
            target = original if branch in ("default", "") else branch
            if target == current:
                return True
            if dirty:
                print(f"      WARNING: {repo_name} has uncommitted changes -- "
                      f"cannot checkout '{target}', skipping branch '{branch}'")
                return False
            if not original or not checkout_branch(repo_path, target):
                print(f"      WARNING: checkout of '{target}' failed in "
                      f"{repo_name} -- skipping branch '{branch}'")
                return False
            current = target
            return True

        try:
            yield select
        finally:
            if current != original and not checkout_branch(repo_path, original):
                print(f"      WARNING: could not restore original branch '{original}' in {repo_name}")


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


def _seed_sync_state(commits: dict[tuple[str, str], str], mem_dir: Path) -> None:
    """Seed sync_state.json with exactly the commits successfully crawled."""
    state_path = mem_dir / "sync_state.json"
    state = {}
    if state_path.exists():
        try:
            state = json.loads(state_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            state = {}

    for (repo_name, branch), commit in commits.items():
        if commit:
            state[f"{repo_name}/{branch}"] = {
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
    changed_files: list[str] | None = None,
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
        # Remove affected entries even if a file was deleted or is now skipped.
        changed = {f.replace("\\", "/") for f in changed_files or []}
        by_key = {
            (e.get("repo"), e.get("branch"), e.get("file")): e for e in existing
            if (e.get("repo"), e.get("branch")) not in crawled_combos
            or e.get("file", "").replace("\\", "/") not in changed
        }
        for e in new_entities:
            by_key[(e.get("repo"), e.get("branch"), e.get("file"))] = e
        return list(by_key.values())

    # Full crawl: drop prior entries for the combos we just rebuilt, keep the rest
    kept = [e for e in existing
            if (e.get("repo"), e.get("branch")) not in crawled_combos]
    return kept + new_entities


def _save_graph_delta(
    edges: list[dict], graph_db_path: str, repo_path: str, branch: str, changed_files: list[str],
) -> None:
    """Retire only prior edges owned by the changed files, including deletions."""
    if not Path(graph_db_path).exists():
        if edges:
            save_to_graph_db(edges, graph_db_path)
        return

    with closing(sqlite3.connect(graph_db_path)) as db:
        has_edges = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='edges'").fetchone()
        last_id = db.execute("SELECT MAX(id) FROM edges").fetchone()[0] if has_edges else None
        if edges:
            save_to_graph_db(edges, graph_db_path)
        if last_id is not None:
            # The graph writer stores branch in metadata on legacy/default rows.
            with db:
                db.execute(
                    r"""DELETE FROM edges WHERE id <= ? AND repo = ?
                        AND COALESCE(CASE WHEN json_valid(metadata)
                            THEN json_extract(metadata, '$.branch') END, branch) = ?
                        AND replace(file, '\', '/') IN (SELECT value FROM json_each(?))""",
                    (last_id, Path(repo_path).name, branch,
                     json.dumps([f.replace("\\", "/") for f in changed_files])),
                )


def crawl(
    client: str,
    config_path: str,
    branches: list[str] | None = None,
    incremental: bool = False,
    verbose: bool = False,
    changed_files: list[str] | None = None,
    repo_name_filter: str | None = None,
    chunks_only: bool = False,
    fetch: bool = False,
    embed_changed_files: list[str] | None = None,
    replace_snapshot: bool = False,
    stage_delta: bool = False,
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
        embed_changed_files: Override the vector file list without narrowing
            graph/entity discovery (including an empty first release delta).
        replace_snapshot: Build a new vector snapshot rather than merging.
        stage_delta: Stage sparse chunks for the subsequent overlay pass.

    Returns:
        Summary dict with counts, timing and skipped_branches (repo/branch keys).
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
    graph_db_path = str(mem_dir / "graph.sqlite")
    entities_path = str(mem_dir / "entities.json")

    total_chunks = 0
    total_edges = 0
    total_files = 0
    all_entities = []
    commits: dict[tuple[str, str], str] = {}
    repos_processed = 0
    skipped_branches: list[str] = []
    vector_files = changed_files if embed_changed_files is None else embed_changed_files

    for repo_config in repos:
        repo_path = repo_config.get("path", "")
        repo_name = repo_config.get("name", Path(repo_path).name if repo_path else "unknown")

        # Skip repos that don't match the filter
        if repo_name_filter and repo_name != repo_name_filter:
            continue

        repo_branches = branches or repo_config.get("branches", ["default"])
        if not repo_path or not Path(repo_path).exists():
            skipped_branches.extend(f"{repo_name}/{b}" for b in repo_branches)
            if verbose:
                print(f"  SKIP: {repo_name} — path does not exist: {repo_path}")
            continue

        if verbose:
            print(f"\n  Processing: {repo_name} ({repo_path})")

        snapshots = repo_config.get("verified_snapshots", {})
        source = repo_path
        if snapshots and fetch:
            raise ValueError("Refresh immutable snapshots before crawling")
        checkout = (nullcontext(None) if snapshots
                    else _working_tree(source, repo_name, repo_branches, fetch))
        with checkout as select:
            for branch in repo_branches:
                if verbose:
                    print(f"    Branch: {branch}")

                if snapshots:
                    from ingest.snapshot import verified_root
                    repo_path = str(verified_root(repo_config, branch))
                elif select is None or not select(branch):
                    skipped_branches.append(f"{repo_name}/{branch}")
                    continue

                # Classify files — fast path when changed_files is provided
                if verbose:
                    print("      [1/3] Classifying files...", end="", flush=True)
                if changed_files is None:
                    classifications = classify_directory(repo_path, repo_path)
                else:
                    root = Path(repo_path).resolve()
                    abs_changed = []
                    for name in dict.fromkeys(changed_files):
                        relative = Path(name.replace("\\", "/"))
                        if relative.anchor or ".." in relative.parts:
                            raise ValueError("changed_files must contain repository-relative paths")
                        path = Path(repo_path) / relative
                        if path.is_file() and path.resolve().is_relative_to(root):
                            abs_changed.append(str(path))
                    classifications = classify_file_list(abs_changed, repo_path) if abs_changed else []
                total_files += len(classifications)
                if verbose:
                    print(f" {len(classifications)} files")

                # Extract relationships — only from changed files when available
                if verbose:
                    print("      [2/3] Extracting relationships...", end="", flush=True)
                if changed_files is None:
                    edges = extract_relationships(repo_path)
                elif classifications:
                    edges = extract_relationships(repo_path, file_classifications=classifications)
                else:
                    edges = []
                for edge in edges:
                    edge["branch"] = branch
                total_edges += len(edges)
                if verbose:
                    print(f" {len(edges)} edges")

                if verbose:
                    print("      [3/3] Embedding chunks...", flush=True)
                result = embed_repo(
                    repo_path=repo_path,
                    memory_dir=str(mem_dir),
                    branch=branch,
                    collection_name=f"{repo_name}_{branch}",
                    verbose=verbose,
                    skip_embed=chunks_only,
                    scrub_secrets=config.get("scrub_secrets", True),
                    changed_files=vector_files,
                    replace_snapshot=replace_snapshot,
                    stage_delta=stage_delta,
                )
                total_chunks += result.get("chunk_count", 0)

                if verbose:
                    skipped = result.get("skipped_files", 0)
                    embedded = result.get("file_count", 0)
                    chunks = result.get("chunk_count", 0)
                    print(f"      Done: {chunks} chunks from {embedded} files ({skipped} unchanged skipped)")

                if changed_files == [] and not vector_files and not (replace_snapshot or stage_delta):
                    continue

                commit_hash = get_head_hash(source, branch)
                with _index_lock:
                    if changed_files is None:
                        save_to_graph_db(edges, graph_db_path)
                    elif changed_files:
                        _save_graph_delta(edges, graph_db_path, repo_path, branch, changed_files)
                    # BranchIndex loads the entire JSON file in its constructor.
                    branch_index = BranchIndex(str(mem_dir / "branch_index.json"))
                    branch_index.mark_indexed(repo_name, branch, commit_hash)

                # Collect entities
                commits[repo_name, branch] = commit_hash
                for clf in classifications:
                    if clf["classification"] not in ("skip", "unknown"):
                        all_entities.append({
                            "name": Path(clf["relative_path"]).stem,
                            "type": clf["classification"],
                            "file": clf["relative_path"],
                            "repo": repo_name,
                            "branch": branch,
                        })
        repos_processed += 1

    if commits and changed_files != []:
        with _index_lock:
            all_entities = _merge_entities(
                entities_path, all_entities, set(commits),
                incremental=changed_files is not None, changed_files=changed_files,
            )
            with open(entities_path, 'w', encoding='utf-8') as f:
                json.dump(all_entities, f, indent=2)

    # Build profile and seed state only for full crawls, not incremental syncs
    if not repo_name_filter and changed_files is None and commits:
        if verbose:
            print("\n  Building discovered profile...")

        build_profile(
            client_name=client,
            repo_configs=repos,
            output_dir=str(mem_dir),
        )

        # Set active branch
        default_branch = config.get("default_branch", "develop")
        active_branch_file = mem_dir / "active_branch.txt"
        active_branch_file.write_text(default_branch, encoding='utf-8')

        # Seed sync_state.json so "make sync" has a baseline
        with _index_lock:
            _seed_sync_state(commits, mem_dir)

    elapsed = time.time() - start_time

    summary = {
        "client": client,
        "repos_processed": repos_processed,
        "skipped_branches": skipped_branches,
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
    parser.add_argument("--client", required=True, help="Client name (e.g., acme)")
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
