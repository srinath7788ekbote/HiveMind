"""HTI Indexer — Walk repos and index YAML/HCL files into SQLite.

Reads clients/<client>/repos.yaml, walks each repo for infrastructure
files, extracts skeleton trees and nodes, and stores them in hti.sqlite.

Usage:
    python hivemind_mcp/hti/indexer.py --client acme
    python hivemind_mcp/hti/indexer.py --client acme --branch release_26_2
    python hivemind_mcp/hti/indexer.py --client acme --force
"""

import argparse
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import yaml

from hivemind_mcp.hti.extractor import extract_yaml_tree, extract_hcl_tree
from hivemind_mcp.hti.utils import detect_file_type, get_hti_connection


# Directories to skip during file walking
SKIP_DIRS = {
    "node_modules", ".git", "__pycache__", "vendor", ".terraform",
    ".pytest_cache", ".mypy_cache", "__pycache__", ".venv", "venv",
}

# File extensions to index
INDEX_EXTENSIONS = {".yaml", ".yml", ".tf", ".hcl", ".json"}


def _load_repos(client: str, project_root: Path = None) -> list:
    """Load repo configs from clients/<client>/repos.yaml."""
    root = project_root or PROJECT_ROOT
    repos_yaml = root / "clients" / client / "repos.yaml"
    if not repos_yaml.exists():
        raise FileNotFoundError(f"Client config not found: {repos_yaml}")

    with open(repos_yaml, "r", encoding="utf-8") as f:
        config = yaml.safe_load(f)

    # Resolve shared_branches: repos without explicit branches inherit the shared list
    from sync.config_loader import resolve_repo_branches
    shared = config.get("shared_branches")
    for repo in config.get("repos", []):
        if not repo.get("branches"):
            repo["branches"] = resolve_repo_branches(repo, shared)

    return config.get("repos", [])


def _walk_repo_files(repo_path: str) -> list:
    """Walk a repo and yield relevant infrastructure file paths."""
    repo = Path(repo_path)
    if not repo.exists():
        return []

    files = []
    for root, dirs, filenames in os.walk(repo):
        # Skip unwanted directories in-place
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]

        for fname in filenames:
            ext = Path(fname).suffix.lower()
            if ext in INDEX_EXTENSIONS:
                files.append(Path(root) / fname)

    return files


def _run_git(repo_path: str, args: list[str], timeout: int = 60):
    """Run git in a repo, returning the CompletedProcess (or None on error)."""
    try:
        return subprocess.run(
            ["git"] + args, cwd=repo_path,
            capture_output=True, text=True, timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None


def _is_git_repo(repo_path: str) -> bool:
    result = _run_git(repo_path, ["rev-parse", "--git-dir"])
    return result is not None and result.returncode == 0


def _get_current_branch(repo_path: str) -> str:
    result = _run_git(repo_path, ["branch", "--show-current"])
    if result is not None and result.returncode == 0:
        return result.stdout.strip()
    return ""


def _materialize_branch(repo_path: str, branch: str) -> str | None:
    """Extract a branch's content into a temp dir via `git archive`.

    Never touches the working tree, so parallel branch-indexing tasks
    cannot race on checkouts and a dirty working tree is irrelevant.
    Tries the local branch first, then origin/<branch> for remote-only
    branches.  Returns the temp dir path, or None if the branch cannot
    be resolved.  Caller must delete the returned directory.
    """
    ref = None
    for candidate in (branch, f"origin/{branch}"):
        result = _run_git(repo_path, ["rev-parse", "--verify", "--quiet", candidate])
        if result is not None and result.returncode == 0:
            ref = candidate
            break
    if ref is None:
        return None

    tmp = tempfile.mkdtemp(prefix="hti_branch_")
    proc = None
    try:
        proc = subprocess.Popen(
            ["git", "archive", "--format=tar", ref],
            cwd=repo_path, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        )
        with proc.stdout as stream:
            with tarfile.open(fileobj=stream, mode="r|") as tar:
                # HTI reads regular files, never links into a different checkout.
                for member in tar:
                    if member.isfile():
                        tar.extract(member, tmp, filter="data")
            # A tar reader stops at the end marker. Drain Git's final padding
            # before waiting so the producer cannot block on a full Windows pipe.
            while stream.read(65536):
                pass
        if proc.wait(timeout=300) != 0:
            raise OSError(f"git archive {ref} failed")
        return tmp
    except (OSError, tarfile.TarError, subprocess.SubprocessError) as exc:
        print(f"HTI archive failed for {branch}: {type(exc).__name__}", file=sys.stderr)
        if proc is not None:
            try:
                proc.kill()
                proc.wait(timeout=10)
            except OSError:
                pass
        shutil.rmtree(tmp, ignore_errors=True)
        return None


def index_client(
    client: str,
    branch: str = None,
    force: bool = False,
    project_root: Path = None,
    verbose: bool = False,
) -> dict:
    """Index all repos for a client into hti.sqlite.

    Args:
        client: Client name (e.g., "acme").
        branch: Optional branch filter. If None, uses "main".
        force: If True, re-index all files regardless of mtime.
        project_root: Override project root for testing.
        verbose: Print progress details.

    Returns:
        Summary dict with file_count, node_count, skeleton_count, etc.
    """
    root = project_root or PROJECT_ROOT
    repos = _load_repos(client, root)

    if not repos:
        return {"error": "No repos configured", "file_count": 0}

    effective_branch = branch or "main"
    total_files = 0
    total_nodes = 0
    total_skeletons = 0
    skipped = 0

    # --- Phase 1: Read mtime cache to know what to skip ---
    existing_mtimes = {}
    if not force:
        conn = get_hti_connection(client, root)
        cursor = conn.cursor()
        cursor.execute("SELECT id, mtime_epoch FROM hti_skeletons WHERE branch = ?",
                       (effective_branch,))
        for row in cursor.fetchall():
            existing_mtimes[row[0]] = row[1]
        conn.close()

    # --- Phase 2: Parse all files in memory (CPU-bound, parallel-safe) ---
    parsed_data = []  # list of (skeleton_id, repo_name, rel_path, file_type,
                      #          skeleton_json, nodes, file_mtime)

    for repo_config in repos:
        repo_name = repo_config.get("name", "unknown")
        repo_path = repo_config.get("path", "")

        if not repo_path or not Path(repo_path).exists():
            if verbose:
                print(f"  SKIP: {repo_name} — path not found: {repo_path}")
            continue

        # Only index branches this repo actually has configured -- the
        # branch task list is a union across repos, so without this check
        # repos get indexed for branches that exist in git but were never
        # requested in repos.yaml
        repo_branches = repo_config.get("branches") or ["main"]
        if effective_branch not in repo_branches:
            if verbose:
                print(f"  SKIP: {repo_name} — branch '{effective_branch}' not configured")
            continue

        if verbose:
            print(f"\n  Parsing: {repo_name} ({repo_path})")

        # --- Make sure we parse the *branch's* content, not whatever is
        #     checked out.  For a different branch, materialize it into a
        #     temp dir via git archive (no checkout -- parallel-safe).
        #     Non-git directories keep the old walk-the-dir behavior. ---
        walk_root = repo_path
        temp_dir = None
        if repo_config.get("verified_snapshots"):
            from ingest.snapshot import verified_root
            walk_root = str(verified_root(repo_config, effective_branch))
        elif _is_git_repo(repo_path) and effective_branch != _get_current_branch(repo_path):
            temp_dir = _materialize_branch(repo_path, effective_branch)
            if temp_dir is None:
                print(f"  WARNING: cannot materialize branch '{effective_branch}' "
                      f"for {repo_name} -- skipping (would index wrong content)")
                continue
            walk_root = temp_dir

        try:
            files = _walk_repo_files(walk_root)
            repo_file_count = 0

            for file_path in files:
                try:
                    rel_path = str(file_path.relative_to(walk_root)).replace("\\", "/")
                except ValueError:
                    rel_path = str(file_path)

                skeleton_id = f"{client}:{repo_name}:{effective_branch}:{rel_path}"

                # Incremental: check mtime
                file_mtime = int(file_path.stat().st_mtime)
                if not force:
                    prev_mtime = existing_mtimes.get(skeleton_id)
                    if prev_mtime is not None and prev_mtime >= file_mtime:
                        skipped += 1
                        continue

                # Read and extract
                ext = file_path.suffix.lower()
                try:
                    content = file_path.read_text(encoding="utf-8")
                except (OSError, UnicodeDecodeError):
                    continue

                file_type = detect_file_type(rel_path, content)

                if ext in (".tf", ".hcl"):
                    try:
                        skeleton, nodes = extract_hcl_tree(str(file_path))
                    except ImportError:
                        continue
                else:
                    skeleton, nodes = extract_yaml_tree(str(file_path))

                if "_error" in skeleton:
                    continue

                skeleton_json = json.dumps(skeleton, separators=(",", ":"))
                parsed_data.append((skeleton_id, repo_name, rel_path, file_type,
                                    skeleton_json, nodes, file_mtime))
                repo_file_count += 1

            total_files += repo_file_count
            if verbose:
                print(f"    Files parsed: {repo_file_count}")
        finally:
            if temp_dir:
                shutil.rmtree(temp_dir, ignore_errors=True)

    # --- Phase 3: Write to SQLite in batches with retry ---
    if parsed_data:
        if verbose:
            print(f"\n  Writing {len(parsed_data)} skeletons to SQLite...")

        BATCH_SIZE = 50
        max_retries = 5

        for batch_start in range(0, len(parsed_data), BATCH_SIZE):
            batch = parsed_data[batch_start:batch_start + BATCH_SIZE]

            for attempt in range(max_retries):
                conn = None
                try:
                    conn = get_hti_connection(client, root)
                    cursor = conn.cursor()

                    for (skeleton_id, repo_name, rel_path, file_type,
                         skeleton_json, nodes, file_mtime) in batch:

                        cursor.execute(
                            """INSERT OR REPLACE INTO hti_skeletons
                               (id, client, repo, branch, file_path, file_type, skeleton_json,
                                node_count, mtime_epoch, indexed_at)
                               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)""",
                            (skeleton_id, client, repo_name, effective_branch, rel_path,
                             file_type, skeleton_json, len(nodes), file_mtime),
                        )

                        cursor.execute(
                            "DELETE FROM hti_nodes WHERE skeleton_id = ?",
                            (skeleton_id,),
                        )

                        for node in nodes:
                            node_id = f"{skeleton_id}:{node['node_path']}"
                            cursor.execute(
                                """INSERT OR REPLACE INTO hti_nodes
                                   (id, skeleton_id, node_path, depth, content_json)
                                   VALUES (?, ?, ?, ?, ?)""",
                                (node_id, skeleton_id, node["node_path"],
                                 node["depth"], node["content_json"]),
                            )

                        total_nodes += len(nodes)
                        total_skeletons += 1

                    conn.commit()
                    conn.close()
                    break  # Success — exit retry loop
                except Exception as e:
                    if conn:
                        try:
                            conn.close()
                        except Exception:
                            pass
                    if "database is locked" in str(e) and attempt < max_retries - 1:
                        import time as _time
                        wait = (attempt + 1) * 2  # 2, 4, 6, 8, 10 seconds
                        if verbose:
                            print(f"    DB locked, retry {attempt + 1}/{max_retries} in {wait}s...")
                        _time.sleep(wait)
                    else:
                        raise

    return {
        "client": client,
        "branch": effective_branch,
        "file_count": total_files,
        "skeleton_count": total_skeletons,
        "node_count": total_nodes,
        "skipped_unchanged": skipped,
        "force": force,
    }


def prune_unconfigured_branches(client: str, project_root: Path = None) -> dict:
    """Delete HTI rows for repo/branch combos not present in repos.yaml.

    Removes leftovers from rotated-out branches and from the old union
    behavior that indexed every repo for every branch.  Returns
    {"repo/branch": deleted_skeleton_count} for what was pruned.
    """
    root = project_root or PROJECT_ROOT
    repos = _load_repos(client, root)
    configured = {
        (repo.get("name"), branch)
        for repo in repos
        for branch in (repo.get("branches") or ["main"])
    }

    conn = get_hti_connection(client, root)
    try:
        existing = conn.execute(
            "SELECT DISTINCT repo, branch FROM hti_skeletons").fetchall()
        pruned = {}
        for repo_name, branch in existing:
            if (repo_name, branch) in configured:
                continue
            conn.execute(
                "DELETE FROM hti_nodes WHERE skeleton_id IN "
                "(SELECT id FROM hti_skeletons WHERE repo = ? AND branch = ?)",
                (repo_name, branch),
            )
            cursor = conn.execute(
                "DELETE FROM hti_skeletons WHERE repo = ? AND branch = ?",
                (repo_name, branch),
            )
            pruned[f"{repo_name}/{branch}"] = cursor.rowcount
        conn.commit()
        return pruned
    finally:
        conn.close()


def main():
    parser = argparse.ArgumentParser(description="HTI Indexer — index YAML/HCL files")
    parser.add_argument("--client", required=True, help="Client name (e.g., acme)")
    parser.add_argument("--branch", default=None, help="Branch to index (default: main)")
    parser.add_argument("--force", action="store_true", help="Re-index all files")
    parser.add_argument("--verbose", "-v", action="store_true", help="Verbose output")
    args = parser.parse_args()

    print("=" * 50)
    print("HTI INDEXER")
    print("=" * 50)
    print(f"Client: {args.client}")
    if args.branch:
        print(f"Branch: {args.branch}")
    if args.force:
        print("Mode: FORCE (re-index all)")
    print()

    try:
        summary = index_client(
            client=args.client,
            branch=args.branch,
            force=args.force,
            verbose=args.verbose,
        )
    except FileNotFoundError as e:
        print(f"[ERROR] {e}", file=sys.stderr)
        sys.exit(1)

    print("\n" + "=" * 50)
    print("INDEXING COMPLETE")
    print("=" * 50)
    for key, value in summary.items():
        print(f"  {key}: {value}")


if __name__ == "__main__":
    main()
