"""
Write File — General-purpose file writer for HiveMind agents

Creates or overwrites a file in a local client repo on a safe working branch.
Does NOT git add, commit, or push — the user reviews and does that manually.

Usage:
    python tools/write_file.py --client dfin --repo dfin-harness-pipelines \\
        --branch main --path some/path/file.yaml --content "..."

    python tools/write_file.py --client dfin --repo dfin-harness-pipelines \\
        --branch release_26_3 --path ci/precheck.yaml --content "..." \\
        --intent "create release precheck pipeline"

Workflow:
    1. Finds local repo path from clients/<client>/repos.yaml
    2. git checkout <branch> + git pull origin <branch> to get latest
    3. Creates new branch using intent-based naming (feat/*, fix/*, chore/*, release/*)
    4. Writes file content to path (creates directories if needed)
    5. Prints summary — nothing else. No git add, no commit, no push.
"""

import argparse
import os
import re
import sys
from pathlib import Path

# Force UTF-8 output on Windows to avoid charmap encoding errors
if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from sync.git_utils import run_git
from sync.branch_protection import BranchCreationError
from sync.repo_resolver import (
    find_repo_path as _resolve_repo_path,
    ensure_within_repo,
    validate_ref,
    PathTraversalError,
    InvalidRefError,
)


# ---------------------------------------------------------------------------
# Branch Naming Logic
# ---------------------------------------------------------------------------

STOP_WORDS = {
    'a', 'an', 'the', 'and', 'or', 'for', 'in', 'on', 'at', 'to', 'from',
    'with', 'we', 'i', 'it', 'is', 'are', 'be', 'this', 'that', 'please',
    'can', 'you', 'need', 'want', 'should', 'would', 'create', 'make',
    'new', 'file', 'pipeline', 'branch', 'repo', 'harness', 'just', 'also',
    'all', 'but', 'not', 'do', 'does', 'our', 'my', 'so', 'have', 'has',
}

FIX_WORDS = {'fix', 'bug', 'patch', 'hotfix', 'repair'}
CREATE_WORDS = {'create', 'add', 'new', 'generate', 'build'}
UPDATE_WORDS = {'update', 'modify', 'change', 'refactor', 'improve'}


def get_branch_name(prompt: str, source_branch: str) -> str:
    """
    Generate a conventional branch name from intent detected in the prompt.

    Examples:
        "create a release precheck pipeline" → feat/release-precheck-pipeline
        "fix the deploy stage timeout" → fix/deploy-stage-timeout
        "update terraform module versions" → chore/terraform-module-versions
        "add release precheck from release_26_2" → feat/release-precheck-release-26
    """
    prompt_lower = prompt.lower()
    words_in_prompt = set(re.findall(r'[a-z]+', prompt_lower))

    # Detect prefix from intent
    if words_in_prompt & FIX_WORDS:
        prefix = 'fix'
    elif words_in_prompt & UPDATE_WORDS:
        prefix = 'chore'
    elif words_in_prompt & CREATE_WORDS:
        prefix = 'feat'
    else:
        prefix = 'feat'

    # Slugify key words from prompt (skip stop words, take first 4 meaningful words)
    raw_words = [w.strip('.,?!:;()[]{}"\'/') for w in prompt_lower.split()]
    meaningful = [
        w for w in raw_words
        if w not in STOP_WORDS and len(w) > 2 and re.match(r'^[a-z0-9_]+$', w)
    ]
    slug = '-'.join(meaningful[:4])

    if not slug:
        # Fallback: use source branch name (no timestamps)
        clean_source = source_branch.replace('/', '-').replace('_', '-')
        slug = clean_source

    # Truncate very long slugs
    if len(slug) > 50:
        slug = slug[:50].rstrip('-')

    return f"{prefix}/{slug}"


# ---------------------------------------------------------------------------
# Repo Resolution (shared logic in sync/repo_resolver.py)
# ---------------------------------------------------------------------------

def find_repo_path(client: str, repo_name: str, file_path: str = "", content: str = "") -> str:
    """
    Find the local path for a repo from clients/<client>/repos.yaml.

    Write path: the repo name must match EXACTLY.  Fuzzy auto-resolve is
    deliberately disabled here — silently writing into a
    substring-matched repo is how content ends up in the wrong place.
    Near-misses are reported as suggestions in the error instead.

    Args:
        client: Client name (e.g., 'dfin').
        repo_name: Repository name (e.g., 'dfin-harness-pipelines').
        file_path: Unused (kept for signature compatibility).
        content: Unused (kept for signature compatibility).

    Returns:
        Absolute local path to the repo.

    Raises:
        FileNotFoundError: If repos.yaml is missing.
        ValueError: If repo is not found by exact name in repos.yaml.
    """
    return _resolve_repo_path(
        client, repo_name, project_root=PROJECT_ROOT, allow_fuzzy=False,
        file_path=file_path, content=content,
    )


# ---------------------------------------------------------------------------
# Main Write Logic
# ---------------------------------------------------------------------------

def write_file(
    client: str,
    repo_name: str,
    branch: str,
    file_path: str,
    content: str,
    intent: str = "",
) -> dict:
    """
    Write a file to a local repo on a safe working branch.

    Args:
        client: Client name.
        repo_name: Repository name.
        branch: Source branch to branch from.
        file_path: Relative path within the repo for the file.
        content: File content to write.
        intent: Optional intent description for branch naming.

    Returns:
        Dict with keys: branch_created, file_written, repo_name, repo_path, source_branch
    """
    # 0. Validate untrusted inputs BEFORE any disk or git access:
    #    the source branch must be a safe refname (no option injection)
    #    and the target file path must stay inside the repo.
    validate_ref(branch)

    # 1. Resolve repo path
    repo_path = find_repo_path(client, repo_name, file_path, content)
    if not os.path.isdir(repo_path):
        raise FileNotFoundError(
            f"Repo directory not found: {repo_path}\n"
            f"Clone the repo first, then update clients/{client}/repos.yaml."
        )

    # Containment check (raises PathTraversalError) — fail fast before
    # the working copy is touched.
    full_path = ensure_within_repo(repo_path, file_path)

    # 2. Checkout source branch and pull latest
    code, _, stderr = run_git(repo_path, ["checkout", branch])
    if code != 0:
        raise RuntimeError(
            f"Failed to checkout branch '{branch}' in {repo_path}: {stderr}"
        )

    code, _, stderr = run_git(repo_path, ["pull", "origin", branch])
    if code != 0:
        # Non-fatal: might be offline or branch doesn't exist on remote yet
        pass

    # 3. Create safe working branch
    if intent:
        branch_name = get_branch_name(intent, branch)
    else:
        branch_name = get_branch_name(content[:200], branch)

    # Check if branch already exists, append incremental counter
    code, _, _ = run_git(repo_path, ["rev-parse", "--verify", branch_name])
    if code == 0:
        for _i in range(2, 100):
            candidate = f"{branch_name}-{_i}"
            c, _, _ = run_git(repo_path, ["rev-parse", "--verify", candidate])
            if c != 0:
                branch_name = candidate
                break

    # Create the branch from current HEAD (already on source branch)
    code, _, stderr = run_git(repo_path, ["checkout", "-b", branch_name])
    if code != 0:
        raise BranchCreationError(
            f"Failed to create branch '{branch_name}': {stderr}"
        )

    # 4. Write the file (full_path was containment-checked in step 0)
    full_path.parent.mkdir(parents=True, exist_ok=True)
    full_path.write_text(content, encoding="utf-8")

    return {
        "branch_created": branch_name,
        "file_written": file_path,
        "repo_name": repo_name,
        "repo_path": repo_path,
        "source_branch": branch,
    }


def format_summary(result: dict) -> str:
    """Format the write result as a user-friendly summary."""
    return (
        f"[OK] Branch created: {result['branch_created']}\n"
        f"[FILE] File written: {result['file_written']}\n"
        f"[REPO] Repo: {result['repo_name']} (local path: {result['repo_path']})\n"
        f"[NEXT] Review changes, then git add / commit / push when ready"
    )


# ---------------------------------------------------------------------------
# CLI Entry Point
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description="Write a file to a local repo on a safe working branch."
    )
    parser.add_argument("--client", required=True, help="Client name (e.g., dfin)")
    parser.add_argument("--repo", required=True, help="Repository name")
    parser.add_argument("--branch", default="main", help="Source branch (default: main)")
    parser.add_argument("--path", required=True, help="Relative file path within the repo")
    parser.add_argument("--content", required=True, help="File content to write")
    parser.add_argument(
        "--intent", default="",
        help="Intent description for branch naming (e.g., 'create release precheck pipeline')"
    )

    args = parser.parse_args()

    try:
        result = write_file(
            client=args.client,
            repo_name=args.repo,
            branch=args.branch,
            file_path=args.path,
            content=args.content,
            intent=args.intent,
        )
        print(format_summary(result))
    except (FileNotFoundError, ValueError, RuntimeError, BranchCreationError) as e:
        print(f"[ERROR] {e}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
