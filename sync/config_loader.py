"""
Centralized Client Configuration Loader.

Provides a single source of truth for loading repos.yaml, resolving
shared_branches, and determining the default branch per repo.
"""

import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))


def resolve_default_branch(repo_config: dict, global_default: str = "main") -> str:
    """Resolve the default branch for a single repo.

    Resolution order:
        1. repo-level 'default_branch' key if present
        2. first entry in the repo's 'branches' list
        3. global_default (from client config or fallback "main")

    Args:
        repo_config: A single repo dict from repos.yaml (after branch resolution).
        global_default: The client-level default_branch value.

    Returns:
        The resolved default branch name.
    """
    # 1. Explicit repo-level default_branch
    repo_default = repo_config.get("default_branch")
    if repo_default:
        return repo_default

    # 2. First branch in the resolved branches list
    branches = repo_config.get("branches")
    if branches:
        return branches[0]

    # 3. Global default
    return global_default


def resolve_repo_branches(repo_config: dict, shared_branches: list[str] | None = None) -> list[str]:
    """Resolve the branches list for a repo.

    If the repo has explicit 'branches', use those.
    Otherwise, inherit from shared_branches (with default_branch replacement).

    Args:
        repo_config: A single repo dict from repos.yaml.
        shared_branches: The shared_branches list from the client config.

    Returns:
        The resolved list of branches for this repo.
    """
    explicit = repo_config.get("branches")
    if explicit:
        return list(explicit)

    if shared_branches:
        branches = list(shared_branches)
        # If repo specifies default_branch, replace 'main' with that value
        repo_default = repo_config.get("default_branch")
        if repo_default and "main" in branches:
            branches[branches.index("main")] = repo_default
        return branches

    return ["main"]


def load_client_config(client: str, project_root: Path | None = None) -> dict:
    """Load and resolve a client's repos.yaml configuration.

    Parses the YAML, resolves shared_branches inheritance, and returns
    the full config dict with all repos having their 'branches' list populated.

    Args:
        client: Client name (directory under clients/).
        project_root: Override project root path for testing.

    Returns:
        Full config dict with 'repos' having resolved branches.
    """
    root = project_root or PROJECT_ROOT
    config_path = root / "clients" / client / "repos.yaml"
    if not config_path.exists():
        raise FileNotFoundError(f"Client config not found: {config_path}")

    try:
        import yaml
        with open(config_path, "r", encoding="utf-8") as f:
            config = yaml.safe_load(f) or {}
    except ImportError:
        # Fallback line-based parser for environments without PyYAML
        config = _parse_yaml_fallback(config_path)

    # Resolve shared_branches for all repos
    shared = config.get("shared_branches")
    for repo in config.get("repos", []):
        if not repo.get("branches"):
            repo["branches"] = resolve_repo_branches(repo, shared)

    return config


def load_client_repos(client: str, project_root: Path | None = None) -> list[dict]:
    """Load and return just the repos list with resolved branches.

    Convenience wrapper around load_client_config.
    """
    config = load_client_config(client, project_root)
    return config.get("repos", [])


def _parse_yaml_fallback(config_path: Path) -> dict:
    """Fallback YAML parser for environments without PyYAML.

    Handles the specific repos.yaml format used by HiveMind.
    """
    config = {"repos": []}
    current_repo = None
    in_branches = False
    in_shared = False

    text = config_path.read_text(encoding="utf-8")
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue

        # Top-level keys
        if not line.startswith(" ") and not line.startswith("\t"):
            in_shared = False
            if stripped.startswith("client_name:"):
                config["client_name"] = stripped.split(":", 1)[1].strip().strip("\"'")
            elif stripped.startswith("display_name:"):
                config["display_name"] = stripped.split(":", 1)[1].strip().strip("\"'")
            elif stripped.startswith("default_branch:"):
                config["default_branch"] = stripped.split(":", 1)[1].strip().strip("\"'")
            elif stripped.startswith("shared_branches:"):
                config["shared_branches"] = []
                in_shared = True
            elif stripped.startswith("repos:"):
                in_shared = False
            continue

        # shared_branches list items
        if in_shared and stripped.startswith("- "):
            branch = stripped[2:].strip().strip("\"'")
            if branch:
                config.setdefault("shared_branches", []).append(branch)
            continue

        # Repo-level parsing
        if stripped.startswith("- name:"):
            in_shared = False
            if current_repo:
                config["repos"].append(current_repo)
            name = stripped.split(":", 1)[1].strip().strip("\"'")
            current_repo = {"name": name}
            in_branches = False
        elif current_repo:
            if stripped.startswith("branches:"):
                current_repo["branches"] = []
                in_branches = True
            elif in_branches and stripped.startswith("- "):
                branch = stripped[2:].strip().strip("\"'")
                if branch and not branch.startswith("name:"):
                    current_repo["branches"].append(branch)
            elif stripped.startswith("- ") and not stripped.startswith("- name:"):
                # Could be a branches item if branches was just set
                if in_branches:
                    branch = stripped[2:].strip().strip("\"'")
                    if branch:
                        current_repo["branches"].append(branch)
            elif ":" in stripped:
                in_branches = False
                key, val = stripped.split(":", 1)
                key = key.strip()
                val = val.strip().strip("\"'")
                if key == "path":
                    current_repo["path"] = val
                elif key == "type":
                    current_repo["type"] = val
                elif key == "platform":
                    current_repo["platform"] = val
                elif key == "description":
                    current_repo["description"] = val
                elif key == "default_branch":
                    current_repo["default_branch"] = val

    if current_repo:
        config["repos"].append(current_repo)

    return config
