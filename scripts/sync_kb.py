"""
HiveMind KB Sync -- Incremental knowledge base synchronisation.

Detects changed files across all client repos and re-indexes only what
changed.  Supports multi-client operation: when no --client flag is given
it discovers all clients from the clients/ directory.

Usage:
    python scripts/sync_kb.py                          # sync all clients
    python scripts/sync_kb.py --client acme            # sync one client
    python scripts/sync_kb.py --status                 # show status (all)
    python scripts/sync_kb.py --client acme --status   # show status (one)
    python scripts/sync_kb.py --force                  # force re-index all
    python scripts/sync_kb.py --client acme --force    # force re-index one
    python scripts/sync_kb.py --client acme --repo acme-harness-pipelines
    python scripts/sync_kb.py --client acme --repo X --branch main
    python scripts/sync_kb.py --auto-yes               # no prompts (cron)
    python scripts/sync_kb.py --workers 3              # parallel with 3 workers
"""

import argparse
import hashlib
import json
import os
import subprocess
import sys
import time
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))


def _default_workers() -> int:
    """Auto-detect worker count: leave 2 cores free, min 1, max 4."""
    cpus = os.cpu_count() or 4
    return max(1, min(cpus - 2, 4))


# Thread-safe print lock for parallel output
_print_lock = threading.Lock()

# ---------------------------------------------------------------------------
# Client discovery
# ---------------------------------------------------------------------------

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


def _load_config(config_path: Path) -> dict:
    """Load client config from YAML (or JSON fallback)."""
    if not config_path.exists():
        print(f"  ERROR: config not found: {config_path}", file=sys.stderr)
        return {}
    content = config_path.read_text(encoding="utf-8")
    try:
        import yaml
        config = yaml.safe_load(content) or {}
    except ImportError:
        config = None
    if config is None:
        try:
            config = json.loads(content)
        except json.JSONDecodeError:
            config = None
    if config is None:
        # Minimal manual YAML parser
        config = {"repos": []}
        current_repo: dict | None = None
        for line in content.split("\n"):
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            if stripped.startswith("client_name:"):
                config["client_name"] = stripped.split(":", 1)[1].strip().strip("\"'")
            elif stripped.startswith("- name:"):
                if current_repo:
                    config["repos"].append(current_repo)
                current_repo = {"name": stripped.split(":", 1)[1].strip().strip("\"'"), "branches": []}
            elif current_repo and stripped.startswith("path:"):
                current_repo["path"] = stripped.split(":", 1)[1].strip().strip("\"'")
            elif current_repo and stripped.startswith("type:"):
                current_repo["type"] = stripped.split(":", 1)[1].strip().strip("\"'")
            elif current_repo and stripped.startswith("- ") and current_repo.get("branches") is not None:
                branch = stripped[2:].strip().strip("\"'")
                if branch and not branch.startswith("name:"):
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


# ---------------------------------------------------------------------------
# State management -- per-client sync state
# ---------------------------------------------------------------------------

def _state_path(client: str, project_root: Path | None = None) -> Path:
    root = project_root or PROJECT_ROOT
    return root / "memory" / client / "sync_state.json"


def _load_state(client: str, project_root: Path | None = None) -> dict:
    p = _state_path(client, project_root)
    if p.exists():
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            pass
    return {}


def _save_state(client: str, state: dict, project_root: Path | None = None):
    p = _state_path(client, project_root)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(state, indent=2), encoding="utf-8")
    tmp.replace(p)


def _bootstrap_state_from_branch_index(
    client: str,
    repos: list[dict],
    project_root: Path | None = None,
) -> dict:
    """
    Bootstrap sync_state.json from branch_index.json and current HEAD hashes.

    If the initial crawl didn't create sync_state.json, this seeds it from
    the current HEAD commits so that subsequent syncs detect only real changes.
    """
    root = project_root or PROJECT_ROOT
    state: dict = {}
    seeded = 0

    for repo in repos:
        repo_name = repo.get("name", "")
        repo_path = repo.get("path", "")
        branches = repo.get("branches", ["main"])

        if not repo_path or not Path(repo_path).exists():
            continue

        for branch in branches:
            key = f"{repo_name}/{branch}"
            head = _git_head_commit(repo_path, branch)
            if head:
                state[key] = {
                    "commit": head,
                    "synced_at": time.strftime("%Y-%m-%d %H:%M"),
                }
                seeded += 1

    if state:
        _save_state(client, state, root)
        print(f"  [i] Bootstrapped sync state for {seeded} repo/branch pairs")
        print("      Future syncs will only detect changes from this point.")

    return state


# ---------------------------------------------------------------------------
# Git helpers
# ---------------------------------------------------------------------------

def _git_fetch(repo_path: str) -> bool:
    """Fetch latest from origin for a repo."""
    try:
        result = subprocess.run(
            ["git", "fetch", "origin", "--prune"],
            capture_output=True, text=True, cwd=repo_path, timeout=120,
        )
        return result.returncode == 0
    except Exception:
        return False


def _git_current_branch(repo_path: str) -> str | None:
    """Return the currently checked-out branch name, or None if detached."""
    try:
        result = subprocess.run(
            ["git", "branch", "--show-current"],
            capture_output=True, text=True, cwd=repo_path, timeout=10,
        )
        if result.returncode == 0 and result.stdout.strip():
            return result.stdout.strip()
    except Exception:
        pass
    return None


def _git_update_local_branch(repo_path: str, branch: str) -> tuple[bool, str]:
    """
    Fast-forward a local branch to match origin/<branch>.

    For the currently checked-out branch: git pull --ff-only.
    For other branches: git branch -f <branch> origin/<branch>.

    Returns (success, message).
    """
    current = _git_current_branch(repo_path)

    if current == branch:
        # Currently checked out — use pull --ff-only (safe, won't overwrite local changes)
        try:
            result = subprocess.run(
                ["git", "pull", "--ff-only", "origin", branch],
                capture_output=True, text=True, cwd=repo_path, timeout=60,
            )
            if result.returncode == 0:
                return True, "pulled"
            return False, result.stderr.strip()[:100]
        except Exception as e:
            return False, str(e)[:100]
    else:
        # Not checked out — force-update the local ref to match remote
        try:
            result = subprocess.run(
                ["git", "branch", "-f", branch, f"origin/{branch}"],
                capture_output=True, text=True, cwd=repo_path, timeout=30,
            )
            if result.returncode == 0:
                return True, "updated"
            return False, result.stderr.strip()[:100]
        except Exception as e:
            return False, str(e)[:100]


def _git_file_hash(repo_path: str, branch: str, file_path: str) -> str | None:
    """Return the hash of a file on a given branch via git show."""
    try:
        result = subprocess.run(
            ["git", "show", f"{branch}:{file_path}"],
            capture_output=True, cwd=repo_path, timeout=30,
        )
        if result.returncode == 0:
            return hashlib.sha256(result.stdout).hexdigest()
    except Exception:
        pass
    return None


def _git_changed_files(repo_path: str, branch: str, since_commit: str | None = None) -> list[str]:
    """Return list of files changed on *branch* since *since_commit*."""
    # Resolve the ref: local branch or origin/<branch>
    ref = branch
    try:
        check = subprocess.run(
            ["git", "rev-parse", "--verify", branch],
            capture_output=True, text=True, cwd=repo_path, timeout=10,
        )
        if check.returncode != 0:
            ref = f"origin/{branch}"
    except Exception:
        ref = f"origin/{branch}"

    try:
        if since_commit:
            result = subprocess.run(
                ["git", "diff", "--no-renames", "--name-only", "-z", since_commit, ref],
                capture_output=True, text=True, cwd=repo_path, timeout=30,
            )
        else:
            result = subprocess.run(
                ["git", "ls-tree", "-rz", "--name-only", ref],
                capture_output=True, text=True, cwd=repo_path, timeout=30,
            )
        if result.returncode == 0:
            return [f for f in result.stdout.split("\0") if f]
    except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
        raise RuntimeError(f"Cannot enumerate changes for {branch}") from exc
    raise RuntimeError(f"Git could not enumerate changes for {branch}")


def _git_head_commit(repo_path: str, branch: str) -> str | None:
    """Return HEAD commit hash for *branch*.

    Tries local branch first, then falls back to origin/<branch> for
    remote-tracking refs that haven't been checked out locally.
    """
    for ref in (branch, f"origin/{branch}"):
        try:
            result = subprocess.run(
                ["git", "rev-parse", ref],
                capture_output=True, text=True, cwd=repo_path, timeout=10,
            )
            if result.returncode == 0:
                return result.stdout.strip()
        except Exception:
            pass
    return None


# ---------------------------------------------------------------------------
# Sync logic -- single repo/branch
# ---------------------------------------------------------------------------

def _sync_repo_branch(
    repo_path: str,
    repo_name: str,
    branch: str,
    state: dict,
    force: bool = False,
) -> dict:
    """
    Check a single repo/branch for changes and return a status dict.

    Returns:
        {"status": "up_to_date"|"changed"|"error",
         "files_changed": int, "new_commit": str}
    """
    key = f"{repo_name}/{branch}"
    prev = state.get(key, {})
    prev_commit = prev.get("commit")

    head = _git_head_commit(repo_path, branch)
    if head is None:
        return {"status": "error", "files_changed": 0, "new_commit": None,
                "message": f"cannot resolve {branch}"}

    if not force and not prev.get("pending_population") and prev_commit == head:
        return {"status": "up_to_date", "files_changed": 0, "new_commit": head}

    try:
        changed = _git_changed_files(repo_path, branch, prev_commit if not force else None)
    except RuntimeError as exc:
        return {"status": "error", "files_changed": 0, "new_commit": None, "message": str(exc)}
    return {"status": "changed", "files_changed": len(changed),
            "changed_file_list": changed, "new_commit": head}


# ---------------------------------------------------------------------------
# Branch overlay manifest hook
# ---------------------------------------------------------------------------

def _append_overlay_shadows(
    client: str,
    repo_name: str,
    branch: str,
    changed_files: list[str],
    project_root: Path | None = None,
) -> bool:
    """Record incrementally synced files in the branch's overlay manifest.

    The crawl just embedded the changed files directly into the
    <repo>_<branch> collection; if that collection is an overlay, the
    changed (and deleted) files must also shadow their base versions.
    No-op for plain collections (no manifest).  Failures are swallowed:
    the read path's prefer-overlay dedupe rule covers the gap until the
    next populate run recomputes the manifest.
    """
    root = project_root or PROJECT_ROOT
    try:
        from ingest.overlay_manifest import append_shadowed_files
        vectors_dir = root / "memory" / client / "vectors"
        return append_shadowed_files(
            vectors_dir, f"{repo_name}_{branch}", changed_files,
        )
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Status display
# ---------------------------------------------------------------------------

def _format_time(seconds: float) -> str:
    m, s = divmod(int(seconds), 60)
    if m > 0:
        return f"{m}m {s}s"
    return f"{s}s"


def show_status(clients: list[str], project_root: Path | None = None):
    """Print sync status for one or more clients."""
    root = project_root or PROJECT_ROOT
    header = "ALL CLIENTS" if len(clients) != 1 else clients[0].upper()
    print("=" * 60)
    print(f"HIVEMIND KB STATUS -- {header}")
    print("=" * 60)

    for client in clients:
        config_path = root / "clients" / client / "repos.yaml"
        config = _load_config(config_path)
        state = _load_state(client, root)
        repos = config.get("repos", [])

        print(f"\n-- CLIENT: {client} " + "-" * (46 - len(client)))
        if not repos:
            print("  (no repos configured)")
            continue

        for repo in repos:
            repo_name = repo.get("name", "unknown")
            branches = repo.get("branches", ["main"])
            for branch in branches:
                key = f"{repo_name}/{branch}"
                info = state.get(key, {})
                commit = info.get("commit", "")[:8] if info.get("commit") else "n/a"
                ts = info.get("synced_at", "never")
                print(f"  {key:<45} {commit}  {ts}")

    print("\n" + "=" * 60)


# ---------------------------------------------------------------------------
# Sync -- single client
# ---------------------------------------------------------------------------

def _git_ls_remote(repo_path: str, branch: str) -> str | None:
    """Return the remote HEAD commit hash for a branch via git ls-remote (READ-ONLY)."""
    try:
        result = subprocess.run(
            ["git", "ls-remote", "origin", branch],
            capture_output=True, text=True, cwd=repo_path, timeout=30,
        )
        if result.returncode == 0 and result.stdout.strip():
            # Output format: "<hash>\trefs/heads/<branch>"
            return result.stdout.strip().split()[0]
    except Exception:
        pass
    return None


def _git_rev_list_count(repo_path: str, local_ref: str, remote_ref: str) -> int:
    """Count commits between local_ref and remote_ref."""
    try:
        result = subprocess.run(
            ["git", "rev-list", "--count", f"{local_ref}..{remote_ref}"],
            capture_output=True, text=True, cwd=repo_path, timeout=15,
        )
        if result.returncode == 0 and result.stdout.strip().isdigit():
            return int(result.stdout.strip())
    except Exception:
        pass
    return 0


def check_and_sync_if_stale(
    client: str,
    repos: list[str] | None = None,
    branches: list[str] | None = None,
    auto_sync: bool = True,
    project_root: Path | None = None,
) -> dict:
    """
    Pre-flight check: compare sync_state.json against remote HEAD.
    If any branch is stale, run incremental sync automatically.

    This is READ-ONLY if everything is fresh (just reads state file
    and runs git ls-remote).  Only runs sync if stale branches found.

    Args:
        client: Client name (e.g. "acme").
        repos: Optional list of specific repo names to check.
        branches: Optional list of specific branch names to check.
        auto_sync: If True, automatically sync stale branches.
        project_root: Override project root path.

    Returns:
        Dict with keys: all_fresh, checked, synced, errors, message.
    """
    root = project_root or PROJECT_ROOT
    config_path = root / "clients" / client / "repos.yaml"
    config = _load_config(config_path)
    repo_list = config.get("repos", [])
    state = _load_state(client, root)

    checked = []
    synced = []
    errors = []
    sync_total_time = 0.0

    for repo in repo_list:
        repo_name = repo.get("name", "unknown")
        repo_path = repo.get("path", "")
        repo_branches = repo.get("branches", ["main"])

        # Filter repos if specified
        if repos and repo_name not in repos:
            continue

        if not repo_path or not Path(repo_path).exists():
            errors.append(f"Repo path not found: {repo_name} ({repo_path})")
            continue

        for branch in repo_branches:
            # Filter branches if specified
            if branches and branch not in branches:
                continue

            key = f"{repo_name}/{branch}"
            local_commit = state.get(key, {}).get("commit", "")

            # Step 2 — Check remote HEAD (READ-ONLY)
            remote_commit = _git_ls_remote(repo_path, branch)

            if remote_commit is None:
                # Network issue or branch doesn't exist on remote
                checked.append({
                    "repo": repo_name, "branch": branch,
                    "status": "unknown", "commits_behind": 0,
                })
                errors.append(f"Could not reach remote for {key} (network issue)")
                continue

            if local_commit == remote_commit:
                checked.append({
                    "repo": repo_name, "branch": branch,
                    "status": "fresh", "commits_behind": 0,
                })
                continue

            # Stale — count how far behind
            commits_behind = _git_rev_list_count(
                repo_path, local_commit, f"origin/{branch}"
            ) if local_commit else 0

            checked.append({
                "repo": repo_name, "branch": branch,
                "status": "stale", "commits_behind": commits_behind,
            })

            # Step 3 — Auto-sync stale branches
            if auto_sync:
                print(f"  [~] {key} is stale"
                      f"{f' ({commits_behind} commits behind)' if commits_behind else ''}."
                      f" Auto-syncing...")
                t0 = time.time()
                try:
                    sync_client(
                        client=client,
                        repo_filter=repo_name,
                        branch_filter=branch,
                        auto_yes=True,
                        force=False,
                        project_root=root,
                        fetch=True,
                    )
                    elapsed = time.time() - t0
                    sync_total_time += elapsed
                    synced.append({
                        "repo": repo_name, "branch": branch,
                        "duration": round(elapsed, 1),
                    })
                    print(f"  [✓] {key} synced in {elapsed:.0f}s")
                except Exception as exc:
                    elapsed = time.time() - t0
                    errors.append(f"Sync failed for {key}: {exc}")
                    print(f"  [X] {key} sync failed: {exc}")

    all_fresh = all(c["status"] == "fresh" for c in checked)
    stale_count = sum(1 for c in checked if c["status"] == "stale")

    if all_fresh:
        message = "All branches fresh"
    elif synced:
        message = f"Synced {len(synced)} stale branch(es) ({sync_total_time:.0f}s)"
    elif stale_count > 0 and not auto_sync:
        message = f"{stale_count} branch(es) stale (auto_sync disabled)"
    else:
        message = f"Checked {len(checked)} branch(es), {len(errors)} error(s)"

    return {
        "all_fresh": all_fresh,
        "checked": checked,
        "synced": synced,
        "errors": errors,
        "message": message,
    }


def sync_client(
    client: str,
    force: bool = False,
    repo_filter: str | None = None,
    branch_filter: str | None = None,
    auto_yes: bool = False,
    project_root: Path | None = None,
    fetch: bool = False,
    max_workers: int = 1,
    fetch_only: bool = False,
    skip_hti: bool = False,
) -> dict:
    """
    Sync a single client. Returns summary dict.

    When max_workers > 1, repo/branch pairs are crawled in parallel.
    """
    root = project_root or PROJECT_ROOT
    config_path = root / "clients" / client / "repos.yaml"
    config = _load_config(config_path)
    repos = config.get("repos", [])
    state = _load_state(client, root)

    # Fetch latest from remotes and update local branches if requested
    errors = 0
    if fetch or fetch_only:
        account = config.get("github_account")
        if account:
            from sync.git_utils import switch_github_account
            if switch_github_account(account):
                print(f"  [>] GitHub account: {account}")
            else:
                raise RuntimeError("Could not select the configured GitHub account")
        fetched_repos = set()
        for repo in repos:
            repo_name = repo.get("name", "unknown")
            repo_path = repo.get("path", "")
            branches = repo.get("branches", ["main"])
            if repo_filter and repo_name != repo_filter:
                continue
            if not repo_path or not Path(repo_path).exists():
                print(f"  [X] {repo_name}: missing repository")
                errors += 1
                continue
            if branch_filter:
                branches = [branch_filter] if branch_filter in branches else []
            if repo_path not in fetched_repos:
                print(f"  [>] Fetching {repo_name}...", end="", flush=True)
                if _git_fetch(repo_path):
                    print(" done")
                else:
                    print(" FAILED (fetch)")
                    errors += 1
                    fetched_repos.add(repo_path)
                    continue
                fetched_repos.add(repo_path)
            # Fast-forward only the specific branches listed in repos.yaml
            for branch in branches:
                ok, msg = _git_update_local_branch(repo_path, branch)
                if ok:
                    print(f"      {branch}: {msg}")
                else:
                    print(f"      {branch}: FAILED ({msg})")
                    errors += 1

        if fetch_only or errors:
            return {"client": client, "synced": 0, "skipped": 0, "errors": errors, "elapsed": 0.0}

    # A branch index alone does not prove that vector population finished.
    # Only the explicit --bootstrap command may seed commits without indexing.
    synced = 0
    skipped = 0
    start = time.time()

    # --- Phase 1: Collect all repo/branch pairs that need syncing ---
    to_sync = []  # list of (repo_name, repo_path, branch, changed_list, new_commit)

    for repo in repos:
        repo_name = repo.get("name", "unknown")
        repo_path = repo.get("path", "")

        if repo_filter and repo_name != repo_filter:
            continue

        if not repo_path or not Path(repo_path).exists():
            print(f"  [X] {repo_name} -- path not found: {repo_path}")
            errors += 1
            continue

        branches = repo.get("branches", ["main"])
        if branch_filter:
            branches = [branch_filter] if branch_filter in branches else []

        for branch in branches:
            result = _sync_repo_branch(repo_path, repo_name, branch, state, force)
            key = f"{repo_name}/{branch}"

            if result["status"] == "up_to_date":
                print(f"  [OK] {key} -- up to date")
                skipped += 1
            elif result["status"] == "changed":
                n_changed = result['files_changed']
                changed_list = result.get('changed_file_list', [])
                print(f"  [!] {key} -- {n_changed} files changed")
                if not auto_yes and not force:
                    answer = input(f"    Re-index {key}? [Y/n] ").strip().lower()
                    if answer and answer != "y":
                        skipped += 1
                        continue
                to_sync.append((repo_name, repo_path, branch, changed_list, result["new_commit"]))
            else:
                print(f"  [X] {key} -- {result.get('message', 'error')}")
                errors += 1

    # --- Phase 2: Crawl all changed repo/branch pairs ---
    # A branch with no chunk JSON yet is NEW (e.g. a freshly rotated-in release
    # branch).  New branches are crawled chunks-only and embedded afterwards via
    # the branch-delta/overlay populate pass, so they collapse to their diff vs
    # the default branch instead of triggering a multi-hour full embed.  Existing
    # branches keep the fast incremental path: direct-embed only the changed
    # files and mark them as overlay shadows.
    pending = {}
    if to_sync:
        from ingest.crawl_repos import crawl
        from sync.config_loader import resolve_default_branch
        vectors_dir = root / "memory" / client / "vectors"
        defaults = {r["name"]: resolve_default_branch(r, config.get("default_branch", "main"))
                    for r in repos}
        deltas = {}

        # Decide crawl mode per branch BEFORE crawling (crawl creates the JSON).
        sync_plan = []  # (repo, path, branch, changed_list, new_commit, is_new)
        for repo_name, repo_path, branch, changed_list, new_commit in to_sync:
            key = f"{repo_name}/{branch}"
            is_new = (not (vectors_dir / f"{repo_name}_{branch}.json").exists()
                      or state.get(key, {}).get("pending_population", False))
            if is_new:
                state.setdefault(key, {})["pending_population"] = True
            sync_plan.append(
                (repo_name, repo_path, branch, changed_list, new_commit, is_new))
        _save_state(client, state, root)

        # Prepare only from a previously completed base at the exact same tip.
        # A base being rebuilt this run is not a safe source for sparse crawling.
        rebuilding = {f"{name}/{branch}" for name, _, branch, *_ in sync_plan}
        for name, path, branch, _, commit, is_new in sync_plan:
            base = defaults[name]
            base_key = f"{name}/{base}"
            if not is_new or force or base_key in rebuilding:
                continue
            checkpoint = state.get(base_key, {})
            base_commit = checkpoint.get("commit")
            if (not base_commit or checkpoint.get("pending_population")
                    or base_commit != _git_head_commit(path, base)):
                continue
            from ingest.release_delta import release_delta
            from scripts.populate_chromadb import prepare_release

            paths = release_delta(Path(path), base_commit, commit)
            if paths is None:
                continue
            token = prepare_release(client, f"{name}_{base}", root)
            if token is not None:
                deltas[f"{name}_{branch}"] = (paths, token)
                print(f"  {name}/{branch}: {len(paths)} Git changes vs {base}")

        def _crawl_one(repo_name, repo_path, branch, changed_list, expected_commit, is_new):
            """Crawl a single repo/branch. Returns (key, elapsed, error).

            New branches crawl chunks-only (embedded later via overlay populate);
            existing branches direct-embed the changed files.
            """
            key = f"{repo_name}/{branch}"
            t0 = time.time()
            try:
                # When parallel, suppress per-file progress to avoid interleaved output
                verbose = max_workers <= 1
                delta = deltas.get(f"{repo_name}_{branch}")
                result = crawl(
                    client=client,
                    config_path=str(config_path),
                    branches=[branch],
                    verbose=verbose,
                    changed_files=None if force or is_new else changed_list,
                    repo_name_filter=repo_name,
                    chunks_only=is_new,
                    replace_snapshot=is_new,
                    stage_delta=delta is not None,
                    embed_changed_files=delta[0] if delta is not None else None,
                )
                if result.get("skipped_branches"):
                    raise RuntimeError("branch not crawled; checkout unavailable")
                if _git_head_commit(repo_path, branch) != expected_commit:
                    raise RuntimeError("branch moved during crawl; retry required")
                elapsed_branch = time.time() - t0
                return key, elapsed_branch, None
            except Exception as exc:
                elapsed_branch = time.time() - t0
                return key, elapsed_branch, str(exc)

        def _record_synced(repo_name, branch, new_commit, changed_list, is_new):
            """Update state + overlay shadows for a successfully synced branch."""
            if is_new:
                pending[f"{repo_name}_{branch}"] = (f"{repo_name}/{branch}", new_commit)
                return
            # Existing overlays: the changed files diverge by definition, so mark
            # them shadowed.  New branches get a fresh manifest from the overlay
            # populate pass below, so skip the append (and force syncs list every
            # file, which must not all be shadowed).
            if not is_new and not force and changed_list:
                _append_overlay_shadows(client, repo_name, branch, changed_list, root)
            state[f"{repo_name}/{branch}"] = {
                "commit": new_commit,
                "synced_at": time.strftime("%Y-%m-%d %H:%M"),
            }
            _save_state(client, state, root)

        effective_workers = min(max_workers, len(sync_plan))

        if effective_workers <= 1:
            # Sequential (original behavior with progress output)
            for repo_name, repo_path, branch, changed_list, new_commit, is_new in sync_plan:
                key = f"{repo_name}/{branch}"
                print(f"    Syncing {key}{' (new branch -> overlay)' if is_new else ''}...")
                key, elapsed_branch, error = _crawl_one(
                    repo_name, repo_path, branch, changed_list, new_commit, is_new)
                if error:
                    print(f"    [X] Error re-indexing {key}: {error}")
                    errors += 1
                else:
                    print(f"    {'Chunked' if is_new else 'Synced'} {key} ({elapsed_branch:.0f}s)")
                    synced += int(not is_new)
                    _record_synced(repo_name, branch, new_commit, changed_list, is_new)
        else:
            # Parallel crawling
            print(f"\n  Syncing {len(sync_plan)} branches with {effective_workers} workers...")
            with ThreadPoolExecutor(max_workers=effective_workers) as executor:
                future_to_info = {}
                for repo_name, repo_path, branch, changed_list, new_commit, is_new in sync_plan:
                    future = executor.submit(
                        _crawl_one, repo_name, repo_path, branch, changed_list, new_commit, is_new)
                    future_to_info[future] = (repo_name, branch, changed_list, new_commit, is_new)

                for future in as_completed(future_to_info):
                    repo_name, branch, changed_list, new_commit, is_new = future_to_info[future]
                    key, elapsed_branch, error = future.result()
                    with _print_lock:
                        if error:
                            print(f"    [X] Error re-indexing {key}: {error}")
                            errors += 1
                        else:
                            print(f"    {'Chunked' if is_new else 'Synced'} {key} ({elapsed_branch:.0f}s)")
                            synced += int(not is_new)
                            _record_synced(repo_name, branch, new_commit, changed_list, is_new)

    # --- Embed newly-added branches via the branch-delta/overlay path ---
    # New branches were crawled chunks-only above; embed them here so they copy
    # identical chunks from the default-branch collection and embed only their
    # diffs (building overlays when dedup_branches is set).  Scoped to just the
    # new collections so existing overlays aren't re-checked.
    if pending:
        from scripts.populate_chromadb import (
            populate, BATCH_SIZE, SLEEP_BETWEEN_BATCHES, MAX_MEMORY_PERCENT,
        )
        print(f"  Embedding {len(pending)} new branch(es) "
              f"via branch-delta/overlay...")
        def non_default(collection):
            repo, branch = pending[collection][0].split("/", 1)
            return branch != defaults[repo]

        for collection in sorted(pending, key=non_default):
            key, commit = pending[collection]
            outcome = populate(
                client=client,
                batch_size=BATCH_SIZE,
                sleep_secs=SLEEP_BETWEEN_BATCHES,
                max_mem_pct=MAX_MEMORY_PERCENT,
                collections=[collection],
                project_root=root,
                delta_files_by_collection=(
                    {collection: deltas[collection]} if collection in deltas else None
                ),
            )
            completed = outcome.get("collections_done", 0) + outcome.get("collections_skipped", 0)
            if (outcome.get("skipped_lock") or outcome.get("interrupted")
                    or outcome.get("collections_failed") or completed != 1):
                print(f"  [X] Population incomplete: {key}; will retry", file=sys.stderr)
                errors += 1
                continue
            state[key] = {"commit": commit, "synced_at": time.strftime("%Y-%m-%d %H:%M")}
            _save_state(client, state, root)
            synced += 1
            print(f"    Synced {key}: {outcome.get('total_embedded', 0)} embedded, "
                  f"{outcome.get('total_copied', 0)} copied")

    # Update state for up-to-date branches too (needs separate pass over repos)
    for repo in repos:
        repo_name = repo.get("name", "unknown")
        repo_path = repo.get("path", "")
        if repo_filter and repo_name != repo_filter:
            continue
        if not repo_path or not Path(repo_path).exists():
            continue
        branches = repo.get("branches", ["main"])
        if branch_filter:
            branches = [branch_filter] if branch_filter in branches else []
        for branch in branches:
            key = f"{repo_name}/{branch}"
            result = _sync_repo_branch(repo_path, repo_name, branch, state, force=False)
            if result["status"] == "up_to_date" and result["new_commit"]:
                if key not in state:
                    state[key] = {}
                state[key]["commit"] = result["new_commit"]
                if "synced_at" not in state[key] or state[key]["synced_at"] in ("initial", "bootstrapped"):
                    state[key]["synced_at"] = time.strftime("%Y-%m-%d %H:%M")

    _save_state(client, state, root)

    # --- HTI incremental sync (fast — only re-indexes changed files) ---
    if synced > 0 and not skip_hti:
        try:
            from hivemind_mcp.hti.indexer import index_client as hti_index_client
            hti_result = hti_index_client(client, force=False, project_root=root)
            hti_skels = hti_result.get("skeleton_count", 0)
            print(f"  HTI: {hti_skels} skeletons updated")
        except ImportError:
            pass  # HTI not available, skip silently
        except Exception as e:
            print(f"  HTI sync warning: {e}")  # Don't fail sync if HTI fails

    elapsed = time.time() - start

    return {
        "client": client,
        "synced": synced,
        "skipped": skipped,
        "errors": errors,
        "elapsed": elapsed,
    }


# ---------------------------------------------------------------------------
# Multi-client orchestration
# ---------------------------------------------------------------------------

def sync_all(
    clients: list[str],
    force: bool = False,
    repo_filter: str | None = None,
    branch_filter: str | None = None,
    auto_yes: bool = False,
    project_root: Path | None = None,
    fetch: bool = False,
    max_workers: int = 1,
    fetch_only: bool = False,
    skip_hti: bool = False,
):
    """Sync one or many clients, with summary output."""
    root = project_root or PROJECT_ROOT
    multi = len(clients) > 1

    if multi:
        print("=" * 60)
        print("HIVEMIND KB SYNC -- ALL CLIENTS")
        print("=" * 60)
        print(f"Discovered clients: {', '.join(clients)}")

    summaries = []
    total_start = time.time()

    for client in clients:
        print(f"\n-- CLIENT: {client} " + "-" * (46 - len(client)))
        summary = sync_client(
            client=client,
            force=force,
            repo_filter=repo_filter,
            branch_filter=branch_filter,
            auto_yes=auto_yes,
            project_root=root,
            fetch=fetch,
            max_workers=max_workers,
            fetch_only=fetch_only,
            skip_hti=skip_hti,
        )
        summaries.append(summary)

    total_elapsed = time.time() - total_start
    total_synced = sum(s["synced"] for s in summaries)
    total_skipped = sum(s["skipped"] for s in summaries)

    if multi:
        print("\n" + "=" * 60)
        print("SYNC FINISHED WITH ERRORS" if any(s["errors"] for s in summaries)
              else "SYNC COMPLETE -- ALL CLIENTS")
        print("=" * 60)
        for s in summaries:
            print(f"  {s['client']:<12} {s['synced']} synced, {s['skipped']} skipped")
        print(f"  {'Total':<12} {total_synced} synced, {total_skipped} skipped, "
              f"{_format_time(total_elapsed)}")
        print("=" * 60)
    else:
        s = summaries[0]
        print(f"\nSync complete: {s['synced']} synced, {s['skipped']} skipped, "
              f"{_format_time(s['elapsed'])}")
    return sum(s["errors"] for s in summaries)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description="HiveMind KB Sync -- incremental knowledge base synchronisation"
    )
    parser.add_argument("--client", default=None,
                        help="Sync a specific client (default: all discovered clients)")
    parser.add_argument("--status", action="store_true",
                        help="Show sync status without syncing")
    parser.add_argument("--force", action="store_true",
                        help="Force re-index (ignore cached state)")
    parser.add_argument("--repo", default=None,
                        help="Sync a specific repo only (requires --client)")
    parser.add_argument("--branch", default=None,
                        help="Sync a specific branch only (requires --repo)")
    parser.add_argument("--auto-yes", action="store_true",
                        help="Skip confirmation prompts (for scheduled runs)")
    parser.add_argument("--fetch", action="store_true",
                        help="Fetch latest from all remotes before syncing")
    parser.add_argument("--fetch-only", action="store_true",
                        help="Prepare repository refs without crawling or indexing")
    parser.add_argument("--skip-hti", action="store_true",
                        help="Leave HTI to the separate nightly indexing stage")
    parser.add_argument("--bootstrap", action="store_true",
                        help="Bootstrap sync state from current HEAD (no re-index)")
    parser.add_argument("--bootstrap-embed", action="store_true",
                        help="Seed embed state from current ChromaDB data (run once after full-sync)")
    parser.add_argument("--check-freshness", action="store_true",
                        help="Check branch freshness vs remote (no sync, report only)")
    parser.add_argument("--workers", type=int, default=None,
                        help="Number of parallel workers for crawling "
                             f"(default: auto = {_default_workers()}, based on CPU count)")
    args = parser.parse_args()

    # Determine client list
    if args.client:
        clients = [args.client]
    else:
        clients = discover_clients(PROJECT_ROOT)
        if not clients:
            print("No clients found in clients/ directory.")
            print("Run: make add-client  (or create clients/<name>/repos.yaml)")
            sys.exit(0)

    # Validate flags
    if args.repo and not args.client:
        parser.error("--repo requires --client")
    if args.branch and not args.repo:
        parser.error("--branch requires --repo")

    if args.bootstrap_embed:
        from ingest.embed_chunks import bootstrap_embed_state
        for client in clients:
            # Discover indexed branches from branch_index.json
            bi_path = PROJECT_ROOT / "memory" / client / "branch_index.json"
            indexed_branches: list[str] = []
            if bi_path.exists():
                try:
                    bi = json.loads(bi_path.read_text(encoding="utf-8"))
                    for key, info in bi.items():
                        # Keys are "repo:branch" with info dict or flat strings
                        branch = info.get("branch", "") if isinstance(info, dict) else ""
                        if not branch and ":" in key:
                            branch = key.split(":", 1)[1]
                        if branch:
                            indexed_branches.append(branch)
                except (json.JSONDecodeError, OSError):
                    pass
            # Deduplicate
            branch_set = sorted(set(indexed_branches)) if indexed_branches else ["main"]
            for branch in branch_set:
                summary = bootstrap_embed_state(client, branch)
                total_files = sum(summary.values())
                cols = len(summary)
                print(f"Bootstrapped embed state for {client}/{branch}: "
                      f"{total_files} files across {cols} collections")
        print("\nDone. Future syncs will only re-embed changed files.")
        sys.exit(0)

    if args.bootstrap:
        for client in clients:
            config_path = PROJECT_ROOT / "clients" / client / "repos.yaml"
            config = _load_config(config_path)
            repos = config.get("repos", [])
            print(f"\n-- CLIENT: {client} " + "-" * (46 - len(client)))
            _bootstrap_state_from_branch_index(client, repos, PROJECT_ROOT)
        print("\nDone. Run 'make sync' to detect only new changes.")
    elif args.check_freshness:
        for client in clients:
            print(f"\n-- FRESHNESS CHECK: {client} " + "-" * (38 - len(client)))
            result = check_and_sync_if_stale(
                client=client,
                repos=[args.repo] if args.repo else None,
                branches=[args.branch] if args.branch else None,
                auto_sync=False,
                project_root=PROJECT_ROOT,
            )
            for entry in result["checked"]:
                key = f"{entry['repo']}/{entry['branch']}"
                if entry["status"] == "fresh":
                    print(f"  ✅ {key:<45} up to date")
                elif entry["status"] == "stale":
                    behind = entry.get("commits_behind", "?")
                    print(f"  ⚠️  {key:<45} {behind} commits behind")
                else:
                    print(f"  ❓ {key:<45} unknown (network issue)")
            if result["errors"]:
                for err in result["errors"]:
                    print(f"  ⚠️  {err}")
            print(f"\n  {result['message']}")
    elif args.status:
        show_status(clients, PROJECT_ROOT)
    else:
        max_workers = args.workers if args.workers is not None else _default_workers()
        if max_workers > 1:
            print(f"Workers: {max_workers} (CPUs: {os.cpu_count()})")
        failures = sync_all(
            clients=clients,
            force=args.force,
            repo_filter=args.repo,
            branch_filter=args.branch,
            auto_yes=args.auto_yes,
            project_root=PROJECT_ROOT,
            fetch=args.fetch,
            max_workers=max_workers,
            fetch_only=args.fetch_only,
            skip_hti=args.skip_hti,
        )
        if failures:
            print(f"Sync reported {failures} error(s)", file=sys.stderr)
            sys.exit(1)


if __name__ == "__main__":
    main()
