"""
HTI Index All Clients -- discovers all clients and runs the HTI indexer
for every client/branch combination, optionally in parallel.

Branches are read from each client's repos.yaml (shared_branches and
per-repo branch lists resolved via sync.config_loader).

Usage:
    python scripts/hti_index_all.py                # all clients, auto workers
    python scripts/hti_index_all.py --workers 4     # 4 parallel workers
    python scripts/hti_index_all.py --workers 1     # sequential
    python scripts/hti_index_all.py --verbose       # verbose output
    python scripts/hti_index_all.py --force         # force re-index all files
"""

import argparse
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))


def _default_workers() -> int:
    """Auto-detect worker count: leave 2 cores free, min 1, max 4."""
    import os
    cpus = os.cpu_count() or 4
    return max(1, min(cpus - 2, 4))


# Thread-safe print lock for parallel output
_print_lock = threading.Lock()


def discover_clients(project_root: Path | None = None) -> list[str]:
    """Return sorted list of client names that have a repos.yaml."""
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


def fetch_client_repos(client: str, project_root: Path | None = None) -> None:
    """Switch GitHub account (if configured) and fetch each repo once.

    Runs BEFORE parallel branch tasks dispatch so concurrent workers never
    fetch the same repo simultaneously.  Fast-forwards/creates the local
    branches listed in repos.yaml so branch materialization sees current
    remote state.
    """
    root = project_root or PROJECT_ROOT
    try:
        from sync.config_loader import load_client_config
        config = load_client_config(client, root)
    except Exception as exc:
        print(f"  [!] {client}: cannot load config for fetch ({exc})")
        return

    from sync.git_utils import switch_github_account, fetch_and_update_branches

    account = config.get("github_account")
    if account:
        if switch_github_account(account):
            print(f"  [>] {client}: GitHub account {account}")
        else:
            print(f"  [!] {client}: could not switch GitHub account to "
                  f"'{account}' -- fetch may fail")

    seen_paths = set()
    for repo in config.get("repos", []):
        repo_name = repo.get("name", "unknown")
        repo_path = repo.get("path", "")
        if not repo_path or repo_path in seen_paths or not Path(repo_path).exists():
            continue
        seen_paths.add(repo_path)
        result = fetch_and_update_branches(repo_path, repo.get("branches") or [])
        if not result["fetched"]:
            print(f"  [!] {client}/{repo_name}: fetch failed -- using local state")
        elif result["failed"]:
            for branch, msg in result["failed"]:
                print(f"  [!] {client}/{repo_name}/{branch} not updated: {msg}")
        else:
            print(f"  [>] {client}/{repo_name}: fetched, "
                  f"{len(result['updated'])} branch(es) updated")


def get_client_branches(client: str, project_root: Path | None = None) -> list[str]:
    """Return sorted unique branches across all repos in the client's repos.yaml.

    Branch lists are resolved via sync.config_loader (shared_branches and
    per-repo default_branch honored).  Falls back to ['main'] when the
    config is missing or defines no branches.
    """
    root = project_root or PROJECT_ROOT
    try:
        from sync.config_loader import load_client_config
        config = load_client_config(client, root)
    except Exception:
        return ["main"]

    branches: set[str] = set()
    for repo in config.get("repos", []):
        for branch in repo.get("branches") or []:
            branches.add(branch)

    return sorted(branches) if branches else ["main"]


def _run_indexer(
    python: str,
    project_root: Path,
    client: str,
    branch: str,
    verbose: bool,
    force: bool,
) -> tuple[str, str, int, str, str, float]:
    """Run the HTI indexer subprocess for one client/branch.

    Returns (client, branch, returncode, stdout, stderr, elapsed).
    """
    cmd = [
        python, str(project_root / "hivemind_mcp" / "hti" / "indexer.py"),
        "--client", client,
        "--branch", branch,
    ]
    if verbose:
        cmd.append("--verbose")
    if force:
        cmd.append("--force")

    start = time.time()
    try:
        result = subprocess.run(
            cmd, cwd=str(project_root), capture_output=True, text=True,
        )
        returncode = result.returncode
        stdout = result.stdout or ""
        stderr = result.stderr or ""
    except Exception as exc:
        returncode = 1
        stdout = ""
        stderr = str(exc)
    elapsed = time.time() - start
    return (client, branch, returncode, stdout, stderr, elapsed)


def _report_result(
    client: str,
    branch: str,
    returncode: int,
    stdout: str,
    stderr: str,
    elapsed: float,
    verbose: bool,
) -> bool:
    """Print one client/branch result. Returns True on success."""
    with _print_lock:
        if returncode != 0:
            print(f"  [X] {client}/{branch} -- failed (exit {returncode}, {elapsed:.1f}s)")
            tail = (stderr or stdout).strip().splitlines()[-5:]
            for line in tail:
                print(f"      {line}")
            return False
        print(f"  [OK] {client}/{branch} -- indexed ({elapsed:.1f}s)")
        if verbose and stdout.strip():
            for line in stdout.strip().splitlines():
                print(f"      {line}")
        return True


def main():
    parser = argparse.ArgumentParser(
        description="Run the HTI indexer for every client/branch combination."
    )
    parser.add_argument("--workers", type=int, default=_default_workers(),
                        help="Parallel indexer subprocesses (default: auto, %(default)s)")
    parser.add_argument("--verbose", "-v", action="store_true",
                        help="Verbose output")
    parser.add_argument("--force", action="store_true",
                        help="Force re-index all files")
    parser.add_argument("--fetch", action="store_true",
                        help="Switch GitHub account (config github_account) and "
                             "fetch each repo before indexing")
    parser.add_argument("--prune", action="store_true",
                        help="Delete HTI rows for repo/branch combos no longer "
                             "in repos.yaml before indexing")
    args = parser.parse_args()

    clients = discover_clients(PROJECT_ROOT)
    if not clients:
        print("No clients found in clients/ directory.")
        print("Run: make add-client  (or create clients/<name>/repos.yaml)")
        sys.exit(0)

    if args.fetch:
        print("Fetching repos before indexing...")
        for client in clients:
            fetch_client_repos(client, PROJECT_ROOT)
        print()

    if args.prune:
        from hivemind_mcp.hti.indexer import prune_unconfigured_branches
        print("Pruning HTI rows for unconfigured repo/branch combos...")
        for client in clients:
            try:
                pruned = prune_unconfigured_branches(client, PROJECT_ROOT)
            except Exception as exc:
                print(f"  [!] {client}: prune failed ({exc})")
                continue
            for combo, count in pruned.items():
                print(f"  [>] {client}: pruned {combo} ({count} skeletons)")
            if not pruned:
                print(f"  [>] {client}: nothing to prune")
        print()

    tasks = [
        (client, branch)
        for client in clients
        for branch in get_client_branches(client, PROJECT_ROOT)
    ]

    print("=" * 60)
    print("HIVEMIND -- HTI INDEX ALL CLIENTS")
    print("=" * 60)
    print(f"Discovered clients: {', '.join(clients)}")
    print(f"Client/branch tasks: {len(tasks)}, workers: {args.workers}\n")

    python = sys.executable
    failed = []
    overall_start = time.time()

    if args.workers <= 1:
        # Sequential path
        for client, branch in tasks:
            result = _run_indexer(python, PROJECT_ROOT, client, branch,
                                  args.verbose, args.force)
            if not _report_result(*result, verbose=args.verbose):
                failed.append(f"{result[0]}/{result[1]}")
    else:
        with ThreadPoolExecutor(max_workers=args.workers) as executor:
            futures = {
                executor.submit(_run_indexer, python, PROJECT_ROOT, client,
                                branch, args.verbose, args.force): (client, branch)
                for client, branch in tasks
            }
            for future in as_completed(futures):
                result = future.result()
                if not _report_result(*result, verbose=args.verbose):
                    failed.append(f"{result[0]}/{result[1]}")

    elapsed = time.time() - overall_start
    print("\n" + "=" * 60)
    if failed:
        print(f"HTI INDEX COMPLETE -- {len(failed)} task(s) had errors: "
              f"{', '.join(failed)} ({elapsed:.1f}s)")
    else:
        print(f"HTI INDEX COMPLETE -- all {len(tasks)} client/branch task(s) "
              f"indexed successfully ({elapsed:.1f}s)")
    print("=" * 60)
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
