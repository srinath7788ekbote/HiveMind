"""Verify a local export against its Git tree before using it as a branch."""

import hashlib
import subprocess
from pathlib import Path


def verified_root(repo: dict, branch: str) -> Path:
    item = repo["verified_snapshots"][branch]
    root = Path(item["path"]).resolve(strict=True)
    if root.name != repo["name"] or not root.is_dir():
        raise ValueError("Incorrect export root")
    command = ["git", "--no-pager", "-C", repo["path"]]
    head = subprocess.check_output(
        [*command, "log", "-1", "--format=%H", f"refs/heads/{branch}"], timeout=30,
    ).decode().strip()
    if not head or head != item["commit"]:
        raise ValueError("Stale export")
    tree = subprocess.check_output([*command, "ls-tree", "-rz", head], timeout=60)
    seen: set[Path] = set()
    for record in tree.split(b"\0"):
        if not record:
            continue
        info, raw = record.split(b"\t", 1)
        mode, kind, oid = info.split()
        relative = Path(raw.decode().replace("\\", "/"))
        if (mode not in (b"100644", b"100755") or kind != b"blob" or relative.anchor
                or ".." in relative.parts or ":" in str(relative) or relative in seen):
            raise ValueError("Unsupported or colliding snapshot entry")
        seen.add(relative)
        path = root / relative
        if path.resolve() != path or not path.is_file():
            raise ValueError("Missing or redirected snapshot file")
        content = path.read_bytes()
        digest = hashlib.new("sha256" if len(oid) == 64 else "sha1", usedforsecurity=False)
        digest.update(b"blob " + str(len(content)).encode() + b"\0")
        digest.update(content)
        if digest.hexdigest().encode() != oid:
            raise ValueError("Snapshot differs from Git")
    if {f.relative_to(root) for f in root.rglob("*") if f.is_file()} != seen:
        raise ValueError("Unexpected snapshot files")
    return root
