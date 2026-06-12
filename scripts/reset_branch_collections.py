"""
Reset (delete) branch collections for a client so they can be rebuilt.

For each <repo>_<branch> collection this removes:
  - memory/<client>/vectors/<collection>.json     (chunk JSON)
  - memory/<client>/embed_state_<collection>.json (mtime checkpoint)
  - the ChromaDB collection inside memory/<client>/vectors/

Default-branch collections are never touched unless named explicitly
via --collections.

Typical use: branch collections crawled before the per-branch checkout
fix contain mislabeled default-branch content.  Reset them, re-crawl
with --chunks-only, then run populate_chromadb.py so the branch-delta
path copies unchanged embeddings from the default-branch collection.

Usage:
    python scripts/reset_branch_collections.py --client dfin_gail_ai --non-default
    python scripts/reset_branch_collections.py --client dfin_gail_ai --non-default --yes
    python scripts/reset_branch_collections.py --client dfin_gail_ai --collections Repo_release_1 --yes

Without --yes the script only lists what would be deleted.
"""

import argparse
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from scripts.populate_chromadb import _acquire_lock, _release_lock  # noqa: E402


def resolve_non_default_collections(client: str, project_root: Path | None = None) -> list[str]:
    """Return '{repo}_{branch}' names for every non-default branch in repos.yaml."""
    root = project_root or PROJECT_ROOT
    from sync.config_loader import load_client_config, resolve_default_branch
    config = load_client_config(client, root)

    global_default = config.get("default_branch", "main")
    collections = []
    for repo in config.get("repos", []):
        repo_name = repo.get("name", "")
        if not repo_name:
            continue
        default = resolve_default_branch(repo, global_default)
        for branch in repo.get("branches") or []:
            if branch != default:
                collections.append(f"{repo_name}_{branch}")
    return collections


def reset_collection(client: str, collection_name: str,
                     project_root: Path | None = None, db=None) -> dict:
    """Delete the JSON, embed state, and ChromaDB collection for one collection.

    Returns {"json": bool, "state": bool, "chroma": bool} -- True where
    something existed and was deleted.
    """
    root = project_root or PROJECT_ROOT
    mem = root / "memory" / client
    deleted = {"json": False, "state": False, "chroma": False}

    json_file = mem / "vectors" / f"{collection_name}.json"
    if json_file.exists():
        json_file.unlink()
        deleted["json"] = True

    state_file = mem / f"embed_state_{collection_name}.json"
    if state_file.exists():
        state_file.unlink()
        deleted["state"] = True

    if db is not None:
        try:
            db.delete_collection(collection_name)
            deleted["chroma"] = True
        except Exception:
            pass  # collection doesn't exist

    return deleted


def run_reset(client: str, collections: list[str], yes: bool = False,
              project_root: Path | None = None) -> dict:
    """Reset the given collections for a client. Returns a summary dict.

    Without yes=True, only lists what would be deleted.
    """
    root = project_root or PROJECT_ROOT
    vectors_dir = root / "memory" / client / "vectors"

    if not collections:
        print("  Nothing to reset -- no collections matched.")
        return {"client": client, "reset": [], "planned": []}

    print(f"\n  Client: {client}")
    print(f"  Collections to reset ({len(collections)}):")
    for name in collections:
        json_file = vectors_dir / f"{name}.json"
        size = f"{json_file.stat().st_size / 1024 / 1024:.1f} MB" if json_file.exists() else "no JSON"
        print(f"    - {name} ({size})")

    if not yes:
        print("\n  DRY RUN -- nothing deleted. Re-run with --yes to delete.")
        return {"client": client, "reset": [], "planned": collections}

    if not _acquire_lock(client, root):
        print(f"  [!] {client} -- another populate/reset run holds the lock, aborting")
        return {"client": client, "reset": [], "planned": collections, "skipped_lock": True}

    try:
        db = None
        if vectors_dir.exists():
            try:
                import chromadb
                db = chromadb.PersistentClient(path=str(vectors_dir))
            except Exception as exc:
                print(f"  WARNING: could not open ChromaDB ({exc}) -- "
                      f"only JSON/state files will be deleted")

        reset_names = []
        for name in collections:
            deleted = reset_collection(client, name, root, db)
            parts = [k for k, v in deleted.items() if v]
            print(f"    Reset {name}: deleted {', '.join(parts) if parts else 'nothing (already gone)'}")
            reset_names.append(name)

        print(f"\n  Done -- {len(reset_names)} collection(s) reset.")
        print("  Next steps:")
        print("    1. python ingest/crawl_repos.py --client <client> --config clients/<client>/repos.yaml "
              "--branch <branch> --chunks-only")
        print("    2. python scripts/populate_chromadb.py --client <client>")
        return {"client": client, "reset": reset_names, "planned": collections}
    finally:
        _release_lock(client, root)


def main():
    parser = argparse.ArgumentParser(
        description="Delete branch collections (JSON + embed state + ChromaDB) for rebuild."
    )
    parser.add_argument("--client", required=True, help="Client name")
    parser.add_argument("--collections", nargs="+", default=None,
                        help="Explicit '{repo}_{branch}' collection names to reset")
    parser.add_argument("--non-default", action="store_true",
                        help="Reset every non-default branch collection from repos.yaml")
    parser.add_argument("--yes", action="store_true",
                        help="Actually delete (default is a dry-run listing)")
    args = parser.parse_args()

    if not args.collections and not args.non_default:
        parser.error("provide --collections or --non-default")

    collections = list(args.collections or [])
    if args.non_default:
        for name in resolve_non_default_collections(args.client, PROJECT_ROOT):
            if name not in collections:
                collections.append(name)

    run_reset(args.client, collections, yes=args.yes, project_root=PROJECT_ROOT)


if __name__ == "__main__":
    main()
