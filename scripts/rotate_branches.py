"""
Automatic Branch Rotation for HiveMind KB.

Discovers the latest N release branches from git remotes, updates
shared_branches in repos.yaml, and optionally cleans up stale data
for branches that got rotated out.

The number of release branches to keep is resolved per client:
  1. an explicit --keep on the CLI (manual override), else
  2. the client's `rotate_keep` value in repos.yaml, else
  3. DEFAULT_KEEP.

Usage:
    python scripts/rotate_branches.py --client dfin            # keep from config
    python scripts/rotate_branches.py --client dfin --keep 4
    python scripts/rotate_branches.py --client dfin --cleanup
    python scripts/rotate_branches.py --client dfin --dry-run
    python scripts/rotate_branches.py --client dfin --repo dfin-harness-pipelines
    python scripts/rotate_branches.py --all-clients --cleanup  # every discovered client
"""

import argparse
import json
import re
import sqlite3
import subprocess
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

PREFIX = "[rotate_branches]"

# Release branches to keep when a client doesn't set rotate_keep in repos.yaml
# and no --keep is given on the CLI.
DEFAULT_KEEP = 4


# ---------------------------------------------------------------------------
# Client discovery + per-client keep resolution
# ---------------------------------------------------------------------------

def discover_clients(project_root: Path | None = None) -> list[str]:
    """Return sorted client names that have a repos.yaml (skip _-prefixed)."""
    root = project_root or PROJECT_ROOT
    clients_dir = root / "clients"
    if not clients_dir.exists():
        return []
    return sorted(
        d.name
        for d in clients_dir.iterdir()
        if d.is_dir()
        and not d.name.startswith("_")
        and (d / "repos.yaml").exists()
    )


def resolve_keep(config: dict, cli_keep: int | None) -> int:
    """Resolve how many release branches to keep for a client.

    Precedence: explicit --keep (manual override) > client `rotate_keep` in
    repos.yaml > DEFAULT_KEEP.
    """
    if cli_keep is not None:
        return cli_keep
    cfg_keep = config.get("rotate_keep")
    if isinstance(cfg_keep, int) and cfg_keep > 0:
        return cfg_keep
    return DEFAULT_KEEP


# ---------------------------------------------------------------------------
# Branch version parsing & sorting
# ---------------------------------------------------------------------------

def parse_release_version(branch: str) -> tuple[int, int] | None:
    """Parse 'release_YY_N' into (year, number) for sorting."""
    m = re.match(r'^release_(\d+)_(\d+)$', branch)
    if m:
        return (int(m.group(1)), int(m.group(2)))
    return None


def sort_releases(branches: list[str], *, descending: bool = True) -> list[str]:
    """Sort release branches by (year, number)."""
    with_version = []
    for b in branches:
        v = parse_release_version(b)
        if v:
            with_version.append((v, b))
    with_version.sort(key=lambda x: x[0], reverse=descending)
    return [b for _, b in with_version]


# ---------------------------------------------------------------------------
# Config loading
# ---------------------------------------------------------------------------

def _load_config(client: str, project_root: Path | None = None) -> dict:
    """Load repos.yaml for a client and return parsed config."""
    root = project_root or PROJECT_ROOT
    config_path = root / "clients" / client / "repos.yaml"
    if not config_path.exists():
        print(f"{PREFIX} ERROR: {config_path} not found")
        sys.exit(1)

    import yaml
    with open(config_path, "r", encoding="utf-8") as f:
        config = yaml.safe_load(f) or {}
    return config


def _get_repos_using_shared(config: dict) -> list[dict]:
    """Return repos that inherit shared_branches (no explicit branches override)."""
    return [r for r in config.get("repos", []) if not r.get("branches")]


def _get_discovery_repo(config: dict, repo_name: str | None = None) -> dict | None:
    """Pick the repo to use for branch discovery via git ls-remote."""
    repos = config.get("repos", [])
    if repo_name:
        for r in repos:
            if r.get("name") == repo_name:
                if r.get("branches"):
                    print(f"{PREFIX} WARNING: Repo {repo_name} has explicit branches override, "
                          "rotation doesn't apply. Using next available repo.")
                else:
                    return r
    # Fall back to first repo without explicit branches
    shared_repos = _get_repos_using_shared(config)
    return shared_repos[0] if shared_repos else None


# ---------------------------------------------------------------------------
# Remote branch discovery
# ---------------------------------------------------------------------------

def discover_remote_releases(repo_path: str) -> list[str] | None:
    """Run git ls-remote --heads and return all release_* branches found.

    Returns None if git ls-remote fails (no network, etc).
    """
    try:
        result = subprocess.run(
            ["git", "ls-remote", "--heads", "origin"],
            cwd=repo_path,
            capture_output=True,
            text=True,
            timeout=30,
        )
        if result.returncode != 0:
            return None
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
        return None

    branches = []
    for line in result.stdout.strip().splitlines():
        # Format: <hash>\trefs/heads/<branch>
        parts = line.split("\t")
        if len(parts) == 2:
            ref = parts[1]
            branch = ref.removeprefix("refs/heads/")
            if parse_release_version(branch) is not None:
                branches.append(branch)
    return branches


# ---------------------------------------------------------------------------
# YAML update (preserves comments)
# ---------------------------------------------------------------------------

def update_shared_branches_yaml(config_path: Path, new_shared: list[str],
                                *, dry_run: bool = False) -> bool:
    """Update the shared_branches block in repos.yaml, preserving comments.

    Returns True if the file was modified.
    """
    text = config_path.read_text(encoding="utf-8")

    # Find the shared_branches block: starts at 'shared_branches:' and runs
    # until the next top-level key (line starting with a non-space, non-#, non-dash char)
    pattern = re.compile(
        r'^(shared_branches:\s*\n)'   # header line
        r'((?:\s+-\s+.+\n)*)',        # list items (indented "  - xxx\n")
        re.MULTILINE,
    )
    match = pattern.search(text)
    if not match:
        print(f"{PREFIX} ERROR: shared_branches block not found in {config_path}")
        return False

    # Build replacement
    items = "".join(f"  - {b}\n" for b in new_shared)
    replacement = f"shared_branches:\n{items}"

    new_text = text[:match.start()] + replacement + text[match.end():]
    if new_text == text:
        return False

    if not dry_run:
        config_path.write_text(new_text, encoding="utf-8")
    return True


# ---------------------------------------------------------------------------
# Cleanup stale branch data
# ---------------------------------------------------------------------------

def cleanup_branch(client: str, branch: str, repos: list[dict],
                   *, dry_run: bool = False,
                   project_root: Path | None = None) -> dict:
    """Delete all KB data for a branch across the given repos.

    Returns a summary dict of what was deleted.
    """
    root = project_root or PROJECT_ROOT
    mem = root / "memory" / client
    vectors_dir = mem / "vectors"
    summary = {
        "sync_state_keys": 0,
        "chunk_files": 0,
        "chromadb_collections": 0,
        "manifest_files": 0,
        "embed_state_files": 0,
        "hti_skeletons": 0,
        "hti_nodes": 0,
        "branch_index_keys": 0,
    }

    repo_names = [r["name"] for r in repos]

    # 1. sync_state.json — delete keys "{repo}/{branch}"
    sync_state_path = mem / "sync_state.json"
    if sync_state_path.exists():
        try:
            with open(sync_state_path, "r", encoding="utf-8") as f:
                sync_state = json.load(f)
            keys_to_remove = [k for k in sync_state
                              if k.endswith(f"/{branch}") and
                              k.rsplit("/", 1)[0] in repo_names]
            if keys_to_remove:
                for k in keys_to_remove:
                    del sync_state[k]
                summary["sync_state_keys"] = len(keys_to_remove)
                if not dry_run:
                    with open(sync_state_path, "w", encoding="utf-8") as f:
                        json.dump(sync_state, f, indent=2)
        except (json.JSONDecodeError, OSError):
            pass

    # 2. Chunk JSON files — delete memory/<client>/vectors/<repo>_<branch>.json
    #    plus the overlay manifest sidecar (<repo>_<branch>.manifest.json)
    if vectors_dir.exists():
        for repo_name in repo_names:
            chunk_file = vectors_dir / f"{repo_name}_{branch}.json"
            if chunk_file.exists():
                summary["chunk_files"] += 1
                if not dry_run:
                    chunk_file.unlink()
            manifest_file = vectors_dir / f"{repo_name}_{branch}.manifest.json"
            if manifest_file.exists():
                summary["manifest_files"] += 1
                if not dry_run:
                    manifest_file.unlink()

    # 3. ChromaDB collections — delete collection named "<repo>_<branch>"
    if vectors_dir.exists():
        try:
            import chromadb
            chroma_client = chromadb.PersistentClient(path=str(vectors_dir))
            collections = chroma_client.list_collections()
            for c in collections:
                name = c.name if hasattr(c, "name") else str(c)
                if name in {f"{rn}_{branch}" for rn in repo_names}:
                    summary["chromadb_collections"] += 1
                    if not dry_run:
                        chroma_client.delete_collection(name)
        except Exception:
            pass  # ChromaDB not available or locked

    # 4. embed_state files — delete memory/<client>/embed_state_<repo>_<branch>.json
    for repo_name in repo_names:
        es_file = mem / f"embed_state_{repo_name}_{branch}.json"
        if es_file.exists():
            summary["embed_state_files"] += 1
            if not dry_run:
                es_file.unlink()

    # 5. HTI sqlite — delete skeletons + nodes for this branch
    hti_db = mem / "hti.sqlite"
    if hti_db.exists():
        try:
            conn = sqlite3.connect(str(hti_db))
            # Count before deleting
            for repo_name in repo_names:
                skel_count = conn.execute(
                    "SELECT COUNT(*) FROM hti_skeletons WHERE branch = ? AND repo = ?",
                    (branch, repo_name),
                ).fetchone()[0]
                summary["hti_skeletons"] += skel_count

                # Nodes reference skeleton_id which contains branch
                node_count = conn.execute(
                    "SELECT COUNT(*) FROM hti_nodes WHERE skeleton_id LIKE ?",
                    (f"%:{repo_name}:{branch}:%",),
                ).fetchone()[0]
                summary["hti_nodes"] += node_count

            if not dry_run and (summary["hti_skeletons"] or summary["hti_nodes"]):
                for repo_name in repo_names:
                    conn.execute(
                        "DELETE FROM hti_skeletons WHERE branch = ? AND repo = ?",
                        (branch, repo_name),
                    )
                    conn.execute(
                        "DELETE FROM hti_nodes WHERE skeleton_id LIKE ?",
                        (f"%:{repo_name}:{branch}:%",),
                    )
                conn.commit()
            conn.close()
        except (sqlite3.OperationalError, OSError):
            pass

    # 6. branch_index.json — delete keys containing branch name
    bi_path = mem / "branch_index.json"
    if bi_path.exists():
        try:
            with open(bi_path, "r", encoding="utf-8") as f:
                bi = json.load(f)
            keys_to_remove = [k for k in bi if branch in k]
            if keys_to_remove:
                for k in keys_to_remove:
                    del bi[k]
                summary["branch_index_keys"] = len(keys_to_remove)
                if not dry_run:
                    with open(bi_path, "w", encoding="utf-8") as f:
                        json.dump(bi, f, indent=2)
        except (json.JSONDecodeError, OSError):
            pass

    return summary


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def rotate(client: str, keep: int | None = None, *,
           cleanup: bool = False,
           dry_run: bool = False,
           repo_name: str | None = None,
           project_root: Path | None = None) -> int:
    """Run the branch rotation. Returns exit code (0=ok, 1=error).

    keep=None resolves the count from the client's repos.yaml (`rotate_keep`)
    or DEFAULT_KEEP; an explicit value overrides config.
    """
    root = project_root or PROJECT_ROOT
    tag = "[DRY RUN] " if dry_run else ""

    print(f"{PREFIX} Client: {client}")

    config = _load_config(client, root)
    keep = resolve_keep(config, keep)
    print(f"{PREFIX} Keep: {keep} release branch(es)")
    shared = config.get("shared_branches")
    if not shared:
        print(f"{PREFIX} [!] shared_branches not found in config -- skipping "
              f"(this client uses the legacy per-repo branches format)")
        return 0

    # Pick discovery repo
    disco_repo = _get_discovery_repo(config, repo_name)
    if not disco_repo:
        print(f"{PREFIX} ERROR: No repo available for branch discovery "
              "(all repos have explicit branches override)")
        return 1

    disco_name = disco_repo["name"]
    disco_path = disco_repo.get("path", "")
    print(f"{PREFIX} Discovery repo: {disco_name}")

    # Step 1: Discover remote releases
    remote_releases = discover_remote_releases(disco_path)
    if remote_releases is None:
        print(f"{PREFIX} [!] Cannot reach remote for {disco_name} — skipping rotation")
        return 0  # graceful exit

    sorted_releases = sort_releases(remote_releases, descending=True)
    print(f"{PREFIX} Remote releases found: {', '.join(sorted_releases) if sorted_releases else '(none)'}")

    if not sorted_releases:
        print(f"{PREFIX} No release branches found on remote. Nothing to do.")
        return 0

    # Step 2: Take top N and compare
    latest = sorted_releases[:keep]
    # Re-sort ascending for the YAML list
    latest_ascending = sort_releases(latest, descending=False)

    current_releases = [b for b in shared if b.startswith("release_")]

    added = set(latest_ascending) - set(current_releases)
    removed = set(current_releases) - set(latest_ascending)

    print(f"{PREFIX} Keeping latest {min(keep, len(sorted_releases))}: "
          f"{', '.join(latest_ascending)}")

    if not added and not removed:
        print(f"{PREFIX} No rotation needed — shared_branches is up to date")
        return 0

    if added:
        print(f"{PREFIX} {tag}Added: {', '.join(sorted(added))}")
    if removed:
        print(f"{PREFIX} {tag}Removed: {', '.join(sorted(removed))}")

    # Step 3: Update repos.yaml
    # Keep 'main' (and any non-release entries) + new release list
    non_release = [b for b in shared if not b.startswith("release_")]
    new_shared = non_release + latest_ascending

    config_path = root / "clients" / client / "repos.yaml"
    updated = update_shared_branches_yaml(config_path, new_shared, dry_run=dry_run)
    if updated:
        print(f"{PREFIX} {tag}Updated shared_branches in {config_path.relative_to(root)}")
    else:
        print(f"{PREFIX} shared_branches already matches target (file unchanged)")

    # Step 4: Cleanup
    if cleanup and removed:
        repos_shared = _get_repos_using_shared(config)
        for branch in sorted(removed):
            summary = cleanup_branch(client, branch, repos_shared,
                                     dry_run=dry_run, project_root=root)
            repo_count = len(repos_shared)
            if summary["sync_state_keys"]:
                print(f"{PREFIX} {tag}Cleanup: deleted sync_state entries for "
                      f"{branch} ({summary['sync_state_keys']} keys)")
            if summary["chunk_files"]:
                print(f"{PREFIX} {tag}Cleanup: deleted {summary['chunk_files']} "
                      f"chunk JSON files for {branch}")
            if summary["chromadb_collections"]:
                print(f"{PREFIX} {tag}Cleanup: deleted {summary['chromadb_collections']} "
                      f"ChromaDB collections for {branch}")
            if summary["manifest_files"]:
                print(f"{PREFIX} {tag}Cleanup: deleted {summary['manifest_files']} "
                      f"overlay manifest(s) for {branch}")
            if summary["embed_state_files"]:
                print(f"{PREFIX} {tag}Cleanup: deleted {summary['embed_state_files']} "
                      f"embed_state files for {branch}")
            if summary["hti_skeletons"] or summary["hti_nodes"]:
                print(f"{PREFIX} {tag}Cleanup: deleted HTI data for {branch} "
                      f"({summary['hti_skeletons']:,} skeletons, "
                      f"{summary['hti_nodes']:,} nodes)")
            if summary["branch_index_keys"]:
                print(f"{PREFIX} {tag}Cleanup: updated branch_index.json "
                      f"(removed {summary['branch_index_keys']} keys for {branch})")

    print(f"{PREFIX} Done.")
    return 0


def rotate_all_clients(keep: int | None = None, *,
                       cleanup: bool = False,
                       dry_run: bool = False,
                       project_root: Path | None = None) -> int:
    """Rotate every discovered client. Returns 0 if none errored.

    Each client resolves its own keep (per-client `rotate_keep` unless --keep
    overrides). New clients are picked up automatically as long as they have a
    clients/<name>/repos.yaml; legacy-format clients (no shared_branches) are
    skipped with a notice rather than failing the run.
    """
    root = project_root or PROJECT_ROOT
    clients = discover_clients(root)
    if not clients:
        print(f"{PREFIX} No clients discovered under clients/")
        return 0

    print(f"{PREFIX} Discovered clients: {', '.join(clients)}")
    worst = 0
    for client in clients:
        print(f"{PREFIX} {'-' * 50}")
        try:
            code = rotate(client, keep, cleanup=cleanup, dry_run=dry_run,
                          project_root=root)
        except Exception as exc:
            print(f"{PREFIX} ERROR: {client} rotation failed "
                  f"({type(exc).__name__}: {str(exc)[:120]}) -- continuing")
            code = 1
        worst = max(worst, code)
    return worst


def main():
    parser = argparse.ArgumentParser(
        description="Automatic branch rotation for HiveMind KB",
    )
    parser.add_argument("--client", default=None, help="Client name (e.g., dfin)")
    parser.add_argument("--all-clients", action="store_true",
                        help="Rotate every discovered client (auto-detects new ones)")
    parser.add_argument("--keep", type=int, default=None,
                        help="Release branches to keep (default: per-client rotate_keep, "
                             f"else {DEFAULT_KEEP})")
    parser.add_argument("--cleanup", action="store_true",
                        help="Delete stale data for removed branches")
    parser.add_argument("--dry-run", action="store_true",
                        help="Show what would happen without making changes")
    parser.add_argument("--repo", default=None,
                        help="Repo to use for branch discovery (default: first shared repo)")
    args = parser.parse_args()

    if not args.client and not args.all_clients:
        parser.error("provide --client <name> or --all-clients")
    if args.client and args.all_clients:
        parser.error("--client and --all-clients are mutually exclusive")

    if args.all_clients:
        sys.exit(rotate_all_clients(
            keep=args.keep,
            cleanup=args.cleanup,
            dry_run=args.dry_run,
        ))

    sys.exit(rotate(
        client=args.client,
        keep=args.keep,
        cleanup=args.cleanup,
        dry_run=args.dry_run,
        repo_name=args.repo,
    ))


if __name__ == "__main__":
    main()
