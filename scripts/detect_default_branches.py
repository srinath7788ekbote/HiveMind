"""
Detect Default Branches for HiveMind repos.

Uses `git ls-remote --symref <url> HEAD` to detect each repo's remote
default branch and writes `default_branch` into repos.yaml ONLY for
repos that don't already have the key set.

This is a one-time helper. It is NEVER run automatically in nightly sync.

Usage:
    python scripts/detect_default_branches.py --client dfin_gail_ai
    python scripts/detect_default_branches.py --client dfin --dry-run
"""

import argparse
import re
import subprocess
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

PREFIX = "[detect-defaults]"


def detect_remote_default(repo_path: str) -> str | None:
    """Detect the remote default branch using git ls-remote --symref.

    Args:
        repo_path: Local path to the cloned repo.

    Returns:
        The default branch name (e.g., "main", "develop"), or None on failure.
    """
    if not repo_path or not Path(repo_path).exists():
        return None

    try:
        result = subprocess.run(
            ["git", "ls-remote", "--symref", "origin", "HEAD"],
            cwd=repo_path,
            capture_output=True,
            text=True,
            timeout=30,
        )
        if result.returncode != 0:
            return None
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
        return None

    # Parse output: "ref: refs/heads/<branch>\tHEAD"
    for line in result.stdout.strip().splitlines():
        m = re.match(r'^ref:\s+refs/heads/(\S+)\s+HEAD$', line)
        if m:
            return m.group(1)

    return None


def update_repos_yaml(config_path: Path, updates: dict[str, str],
                      *, dry_run: bool = False) -> int:
    """Write default_branch keys into repos.yaml for repos missing them.

    Uses simple text insertion to preserve YAML formatting/comments.

    Args:
        config_path: Path to the repos.yaml file.
        updates: Dict of {repo_name: detected_default_branch}.
        dry_run: If True, print what would be done without writing.

    Returns:
        Number of repos updated.
    """
    text = config_path.read_text(encoding="utf-8")
    lines = text.splitlines(keepends=True)
    updated = 0

    # Find each repo's "- name: <repo_name>" line and insert default_branch
    # after the last known key before the next repo or section
    i = 0
    while i < len(lines):
        line = lines[i]
        stripped = line.strip()

        # Check if this is a repo entry we need to update
        for repo_name, default_branch in updates.items():
            if stripped == f"- name: {repo_name}" or stripped == f'- name: "{repo_name}"':
                # Find the indentation of this repo's keys
                indent = "    "  # default 4 spaces
                # Look ahead for the first key to determine indentation
                j = i + 1
                insert_after = i
                while j < len(lines):
                    next_line = lines[j]
                    next_stripped = next_line.strip()
                    # Stop at next repo or top-level key
                    if next_stripped.startswith("- name:") or (
                        not next_line.startswith(" ") and not next_line.startswith("\t")
                        and next_stripped and not next_stripped.startswith("#")
                    ):
                        break
                    # Track the last non-empty, non-comment line as insertion point
                    if next_stripped and not next_stripped.startswith("#"):
                        # Detect indentation from this key
                        leading = len(next_line) - len(next_line.lstrip())
                        indent = " " * leading
                        # Don't insert after branches list items
                        if not next_stripped.startswith("- ") or next_stripped.startswith("- name:"):
                            insert_after = j
                        elif ":" in next_stripped and not next_stripped.startswith("- "):
                            insert_after = j
                    j += 1

                # Insert default_branch after the last key of this repo
                new_line = f"{indent}default_branch: {default_branch}\n"
                lines.insert(insert_after + 1, new_line)
                updated += 1
                break
        i += 1

    if updated and not dry_run:
        config_path.write_text("".join(lines), encoding="utf-8")

    return updated


def detect_defaults(client: str, *, dry_run: bool = False,
                    project_root: Path | None = None) -> int:
    """Detect and write default_branch for repos missing the key.

    Args:
        client: Client name.
        dry_run: If True, only print what would be done.
        project_root: Override for testing.

    Returns:
        Exit code (0=ok, 1=error).
    """
    root = project_root or PROJECT_ROOT
    config_path = root / "clients" / client / "repos.yaml"
    if not config_path.exists():
        print(f"{PREFIX} ERROR: {config_path} not found")
        return 1

    try:
        import yaml
        with open(config_path, "r", encoding="utf-8") as f:
            config = yaml.safe_load(f) or {}
    except ImportError:
        print(f"{PREFIX} ERROR: PyYAML required for this script")
        return 1

    repos = config.get("repos", [])
    updates: dict[str, str] = {}

    print(f"{PREFIX} Client: {client}")
    print(f"{PREFIX} Checking {len(repos)} repos...")

    for repo in repos:
        repo_name = repo.get("name", "")
        repo_path = repo.get("path", "")

        if repo.get("default_branch"):
            print(f"  {repo_name}: already set to '{repo['default_branch']}' — skipping")
            continue

        detected = detect_remote_default(repo_path)
        if detected:
            print(f"  {repo_name}: detected '{detected}'")
            updates[repo_name] = detected
        else:
            print(f"  {repo_name}: detection failed (no network or no symref)")

    if not updates:
        print(f"{PREFIX} No repos need updating.")
        return 0

    tag = "[DRY RUN] " if dry_run else ""
    print(f"\n{PREFIX} {tag}Writing default_branch for {len(updates)} repos:")
    for name, branch in updates.items():
        print(f"  {name} → {branch}")

    if not dry_run:
        count = update_repos_yaml(config_path, updates)
        print(f"{PREFIX} Updated {count} repos in {config_path.relative_to(root)}")
    else:
        print(f"{PREFIX} [DRY RUN] No files modified.")

    return 0


def main():
    parser = argparse.ArgumentParser(
        description="Detect remote default branches and write to repos.yaml",
    )
    parser.add_argument("--client", required=True, help="Client name (e.g., dfin_gail_ai)")
    parser.add_argument("--dry-run", action="store_true",
                        help="Show what would happen without making changes")
    args = parser.parse_args()

    sys.exit(detect_defaults(client=args.client, dry_run=args.dry_run))


if __name__ == "__main__":
    main()
