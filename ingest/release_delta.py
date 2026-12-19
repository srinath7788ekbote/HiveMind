"""Compare two local Git trees without switching branches or reading the working tree."""

import os
from pathlib import Path
import subprocess


def release_delta(repo_path: Path, base_ref: str, branch_ref: str) -> list[str] | None:
    """Return changed paths (both sides of moves), [] for identical trees, None on failure."""
    if any(not ref or ref.startswith("-") or "\0" in ref for ref in (base_ref, branch_ref)):
        return None
    try:
        result = subprocess.run(
            ["git", "--no-pager", "diff", "--no-ext-diff", "--no-textconv",
             "--ignore-submodules=none", "--no-renames", "--name-only", "-z",
             f"{base_ref}^{{tree}}", f"{branch_ref}^{{tree}}", "--"],
            cwd=repo_path, env={**os.environ, "GIT_NO_LAZY_FETCH": "1"},
            capture_output=True, check=True, timeout=60,
        )
        paths = result.stdout.decode("utf-8").split("\0")
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return None
    return sorted({path.replace("\\", "/") for path in paths if path})
