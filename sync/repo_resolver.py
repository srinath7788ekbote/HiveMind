"""
Repo Resolver — shared repo resolution, path containment, and ref validation

Single home for the logic that was previously copy-pasted across
tools/read_file.py, tools/write_file.py, and tools/propose_edit.py:

  * find_repo_path()     resolve a repo name to its local path via
                         clients/<client>/repos.yaml (exact match, with
                         optional fuzzy auto-resolve for read-only callers)
  * ensure_within_repo() resolve a user-supplied file path against a repo
                         root and reject any path that escapes it
                         (../ traversal, absolute paths, rooted paths)
  * validate_ref()       reject branch/ref names that could be interpreted
                         as git options or are not valid refnames

Security model: repo *names* and *file paths* arrive from LLM agents via
MCP tool calls, so they are untrusted input.  Repo *paths* come from
clients/<client>/repos.yaml which is user-maintained local config and is
treated as trusted.
"""

import re
import sys
from pathlib import Path

import yaml


# ---------------------------------------------------------------------------
# Exceptions (subclass ValueError so existing `except ValueError` handlers
# in callers keep working unchanged)
# ---------------------------------------------------------------------------

class PathTraversalError(ValueError):
    """Raised when a file path would escape its repo root."""


class InvalidRefError(ValueError):
    """Raised when a branch/ref name is unsafe or malformed."""


# ---------------------------------------------------------------------------
# Path containment
# ---------------------------------------------------------------------------

def ensure_within_repo(repo_path: str, file_path: str) -> Path:
    """
    Resolve *file_path* against *repo_path* and guarantee containment.

    Rejects:
      * empty paths
      * absolute paths (``C:\\x``, ``/etc/passwd``)
      * rooted / drive-relative paths (``\\x``, ``C:x``) which escape on join
      * ``..`` traversal that resolves outside the repo root
      * symlink escapes (resolution follows existing symlinks)

    Returns:
        The fully resolved absolute Path inside the repo.

    Raises:
        PathTraversalError: if the path is empty or escapes the repo.
    """
    if not file_path or not str(file_path).strip():
        raise PathTraversalError("file path is empty")

    candidate = Path(str(file_path))
    # .anchor covers absolute paths, rooted paths ("\\x") and
    # drive-relative paths ("C:x") — all of which hijack the join.
    if candidate.is_absolute() or candidate.anchor:
        raise PathTraversalError(
            f"absolute or rooted paths are not allowed: {file_path!r}"
        )

    repo_root = Path(repo_path).resolve()
    resolved = (repo_root / candidate).resolve()

    if resolved != repo_root and not resolved.is_relative_to(repo_root):
        raise PathTraversalError(
            f"path escapes repo root: {file_path!r} "
            f"(resolved to {resolved}, repo root is {repo_root})"
        )
    return resolved


# ---------------------------------------------------------------------------
# Git ref validation
# ---------------------------------------------------------------------------

# Characters git forbids in refnames, plus whitespace and control chars.
_REF_FORBIDDEN_CHARS = re.compile(r"[\s~^:?*\[\\\x00-\x1f\x7f]")


def validate_ref(ref: str) -> str:
    """
    Validate a branch/ref name before it is passed to a git subprocess.

    Primary goal is preventing option injection (``-b``, ``--force``) and
    revision-range tricks (``a..b``, ``@{u}``); secondarily it enforces the
    common git refname rules.

    Returns the ref unchanged when valid.

    Raises:
        InvalidRefError: for empty, option-like, or malformed refs.
    """
    if not ref or not str(ref).strip():
        raise InvalidRefError("branch name is empty")
    ref = str(ref)
    if ref.startswith("-"):
        raise InvalidRefError(
            f"branch name may not start with '-' (looks like a git option): {ref!r}"
        )
    if ".." in ref or "@{" in ref:
        raise InvalidRefError(f"branch name contains a revision operator: {ref!r}")
    if _REF_FORBIDDEN_CHARS.search(ref):
        raise InvalidRefError(f"branch name contains forbidden characters: {ref!r}")
    if ref.startswith(".") or ref.startswith("/") or ref.endswith("/") or ref.endswith(".lock") or ref.endswith("."):
        raise InvalidRefError(f"malformed branch name: {ref!r}")
    return ref


# ---------------------------------------------------------------------------
# Repo type hints (used for fuzzy disambiguation on read paths)
# ---------------------------------------------------------------------------

def guess_repo_type(file_path: str = "", content: str = "") -> list:
    """
    Guess the likely repo type/platform from a file path and content.
    Returns a list of type/platform hints (e.g., ['cicd', 'harness']).
    """
    hints = []
    fp = file_path.lower()
    c = content.lower() if content else ""

    # CI/CD / Harness signals
    if any(kw in fp for kw in ['pipeline', 'stage', 'step', '.harness']):
        hints.extend(['cicd', 'harness'])
    if any(kw in c for kw in ['pipeline:', 'stage:', 'step:', 'type: pipeline']):
        hints.extend(['cicd', 'harness'])

    # Terraform signals
    if fp.endswith(('.tf', '.tfvars')) or 'terraform' in fp:
        hints.extend(['infrastructure', 'terraform'])
    if any(kw in c for kw in ['resource "', 'provider "', 'module "', 'terraform {']):
        hints.extend(['infrastructure', 'terraform'])

    # Helm signals
    if any(kw in fp for kw in ['values', 'chart', 'templates/', 'helm']):
        hints.extend(['mixed', 'helm'])
    if any(kw in c for kw in ['apiversion:', 'kind:', 'helm.sh']):
        hints.extend(['mixed', 'helm'])

    return list(set(hints))


# ---------------------------------------------------------------------------
# Repo resolution
# ---------------------------------------------------------------------------

def find_repo_path(
    client: str,
    repo_name: str,
    *,
    project_root: Path,
    allow_fuzzy: bool = True,
    file_path: str = "",
    content: str = "",
) -> str:
    """
    Find the local path for a repo from clients/<client>/repos.yaml.

    Args:
        client: Client name (e.g., 'dfin').
        repo_name: Repository name (e.g., 'dfin-harness-pipelines').
        project_root: HiveMind project root (callers pass their module-level
            PROJECT_ROOT so test patches keep working).
        allow_fuzzy: When True (read paths), a single unambiguous substring
            match is auto-resolved with a stderr warning.  When False
            (write paths), only exact names resolve — fuzzy candidates are
            reported as suggestions in the error instead.  Auto-resolving a
            write target by substring is how content ends up in the wrong
            repo, so writers must always pass the exact name.
        file_path: Optional file path hint for type-based disambiguation
            (fuzzy mode only).
        content: Optional content hint for type-based disambiguation
            (fuzzy mode only).

    Returns:
        Local path to the repo as configured in repos.yaml.

    Raises:
        FileNotFoundError: If repos.yaml is missing.
        ValueError: If the repo cannot be (safely) resolved.
    """
    repos_yaml = Path(project_root) / "clients" / client / "repos.yaml"
    if not repos_yaml.exists():
        raise FileNotFoundError(
            f"Client config not found: {repos_yaml}\n"
            f"Ensure clients/{client}/repos.yaml exists."
        )

    with open(repos_yaml, "r", encoding="utf-8") as f:
        config = yaml.safe_load(f)

    repos = config.get("repos", []) if config else []
    for repo in repos:
        if repo.get("name") == repo_name:
            repo_path = repo.get("path", "")
            if not repo_path:
                raise ValueError(
                    f"Repo '{repo_name}' has no path in {repos_yaml}"
                )
            return repo_path

    available = [r.get("name", "?") for r in repos]

    # Fuzzy match: repo_name is a substring of a configured name or vice versa
    fuzzy = [
        r.get("name", "")
        for r in repos
        if repo_name.lower() in r.get("name", "").lower()
        or r.get("name", "").lower() in repo_name.lower()
    ]

    if not allow_fuzzy:
        hint = f"\nDid you mean one of: {', '.join(fuzzy)}?" if fuzzy else ""
        raise ValueError(
            f"Repo '{repo_name}' not found in {repos_yaml} "
            f"(exact name required for this operation).\n"
            f"Available repos: {', '.join(available)}{hint}"
        )

    if len(fuzzy) == 1:
        match = fuzzy[0]
        matched_repo = next(r for r in repos if r.get("name") == match)
        repo_path = matched_repo.get("path", "")
        if repo_path:
            print(
                f"[WARN] Repo '{repo_name}' not found exactly; "
                f"auto-resolved to '{match}'.",
                file=sys.stderr,
            )
            return repo_path
    elif len(fuzzy) > 1:
        # Multiple fuzzy matches — try type-based disambiguation using
        # the file_path extension or content hints
        type_hints = guess_repo_type(file_path, content)
        scored = []
        for name in fuzzy:
            repo_entry = next(r for r in repos if r.get("name") == name)
            score = 0
            rtype = repo_entry.get("type", "").lower()
            rplatform = repo_entry.get("platform", "").lower()
            for hint_type in type_hints:
                if hint_type in (rtype, rplatform):
                    score += 2
            scored.append((name, score))
        scored.sort(key=lambda x: x[1], reverse=True)
        if scored[0][1] > scored[1][1]:
            match = scored[0][0]
            matched_repo = next(r for r in repos if r.get("name") == match)
            repo_path = matched_repo.get("path", "")
            if repo_path:
                print(
                    f"[WARN] Repo '{repo_name}' not found exactly; "
                    f"auto-resolved to '{match}' (type-based disambiguation).",
                    file=sys.stderr,
                )
                return repo_path

    hint = ""
    if fuzzy:
        hint = f"\nDid you mean one of: {', '.join(fuzzy)}?"

    raise ValueError(
        f"Repo '{repo_name}' not found in {repos_yaml}.\n"
        f"Available repos: {', '.join(available)}{hint}"
    )
