"""
Overlay manifest helpers for branch-overlay ChromaDB collections.

A non-default <repo>_<branch> collection can be stored as an "overlay":
it holds only the chunks of files that diverge from the repo's
default-branch collection (the "base").  A sidecar manifest at
memory/<client>/vectors/<repo>_<branch>.manifest.json marks the
collection as an overlay and lists which base files must be hidden
for branch queries.

The single correctness rule is file-level: for a branch query, each
file's chunks come from exactly one place -- the overlay if the file
is in `shadowed_files`, otherwise the base.

Manifest presence (not any config flag) drives the read path: a
collection without a manifest is treated as a plain full collection.
The manifest is written atomically (tmp + os.replace) and acts as the
commit marker for an overlay rebuild -- a crash before the rename
leaves no manifest, which degrades to today's "interrupted populate"
behavior.
"""

import hashlib
import json
import os
from datetime import datetime
from pathlib import Path
from typing import Iterable

SCHEMA_VERSION = 1


def manifest_path(vectors_dir: Path, collection_name: str) -> Path:
    """Return the sidecar manifest path for a collection."""
    return Path(vectors_dir) / f"{collection_name}.manifest.json"


def load_manifest(vectors_dir: Path, collection_name: str) -> dict | None:
    """Load the overlay manifest for a collection.

    Returns None when the manifest is missing, unreadable, or not an
    overlay manifest -- callers then treat the collection as a plain
    full collection.
    """
    path = manifest_path(vectors_dir, collection_name)
    if not path.exists():
        return None
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None
    if not isinstance(manifest, dict) or manifest.get("mode") != "overlay":
        return None
    return manifest


def write_manifest(vectors_dir: Path, collection_name: str, manifest: dict) -> None:
    """Atomically write the manifest (tmp + os.replace) as the commit marker."""
    path = manifest_path(vectors_dir, collection_name)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(manifest, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def delete_manifest(vectors_dir: Path, collection_name: str) -> bool:
    """Delete the manifest if present. Returns True if a file was removed."""
    path = manifest_path(vectors_dir, collection_name)
    try:
        if path.exists():
            path.unlink()
            return True
    except OSError:
        pass
    return False


def build_manifest(
    base_collection: str,
    embedding_model: str,
    base_fingerprint: str,
    shadowed_files: list[str],
    overlay_chunks: int,
    shared_files: int,
) -> dict:
    """Assemble a schema-versioned overlay manifest dict."""
    return {
        "schema_version": SCHEMA_VERSION,
        "mode": "overlay",
        "base_collection": base_collection,
        "embedding_model": embedding_model,
        "built_at": datetime.now().isoformat(timespec="seconds"),
        "base_fingerprint": base_fingerprint,
        "shadowed_files": sorted(shadowed_files),
        "stats": {
            "overlay_chunks": overlay_chunks,
            "shared_files": shared_files,
            "shadowed": len(shadowed_files),
        },
    }


def append_shadowed_files(
    vectors_dir: Path, collection_name: str, files: Iterable[str]
) -> bool:
    """Add files to an existing manifest's shadowed_files (incremental sync hook).

    After an incremental sync embeds changed files directly into an
    overlay collection, those files must also shadow their base versions.
    Returns False when no overlay manifest exists (plain collection) or
    nothing new was added.
    """
    manifest = load_manifest(vectors_dir, collection_name)
    if manifest is None:
        return False
    shadowed = set(manifest.get("shadowed_files") or [])
    added = {f.replace("\\", "/") for f in files} - shadowed
    if not added:
        return False
    manifest["shadowed_files"] = sorted(shadowed | added)
    stats = manifest.setdefault("stats", {})
    stats["shadowed"] = len(manifest["shadowed_files"])
    write_manifest(vectors_dir, collection_name, manifest)
    return True


def compute_fingerprint(content_hashes: Iterable[str]) -> str:
    """SHA256 over the sorted content hashes of a base collection.

    A matching fingerprint means the base has not changed since the
    overlay was built -- the cheap "nothing to do" check.
    """
    joined = "\n".join(sorted(content_hashes))
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()
