"""
HiveMind memory garbage collection.

Reclaims disk space in memory/<client>/ without touching live data:

  1. Quarantines Chroma segment dirs on disk that are not referenced in the
     chroma.sqlite3 `segments` table (leftovers from rebuilds/rotations).
     Dirs are MOVED to memory/<client>/vectors_gc_quarantine_<date>/ so the
     operation is reversible; quarantine folders older than --keep-days are
     purged on the next --apply run.
  2. Prunes HTI rows for repo/branch combos no longer in repos.yaml
     (same prune as `hti_index_all.py --prune`, without re-indexing).
  3. Deletes embed_state_<repo>_<branch>.json files whose repo/branch combo
     is no longer configured.
  4. Runs VACUUM on chroma.sqlite3 and hti.sqlite when the SQLite freelist
     exceeds --min-vacuum-mb.

Dry-run by default: prints what would be reclaimed. Use --apply to execute.

Usage:
    python scripts/gc_memory.py                    # dry-run, all clients
    python scripts/gc_memory.py --client dfin      # dry-run, one client
    python scripts/gc_memory.py --apply            # execute, all clients
"""

import argparse
import os
import re
import shutil
import sqlite3
import sys
import time
from datetime import datetime
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
QUARANTINE_RE = re.compile(r"^vectors_gc_quarantine_(\d{8})$")
RECENT_SECONDS = 48 * 3600  # never touch anything written in the last 48h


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


def _configured_combos(client: str) -> set[tuple[str, str]]:
    """(repo, branch) pairs from repos.yaml with shared_branches resolved."""
    from hivemind_mcp.hti.indexer import _load_repos
    return {
        (repo.get("name"), branch)
        for repo in _load_repos(client, PROJECT_ROOT)
        for branch in (repo.get("branches") or ["main"])
    }


def _newest_mtime(path: Path) -> float:
    newest = path.stat().st_mtime
    for root, _, files in os.walk(path):
        for f in files:
            try:
                newest = max(newest, os.path.getmtime(os.path.join(root, f)))
            except OSError:
                pass
    return newest


def _dir_size(path: Path) -> int:
    total = 0
    for root, _, files in os.walk(path):
        for f in files:
            try:
                total += os.path.getsize(os.path.join(root, f))
            except OSError:
                pass
    return total


def _mb(n: int) -> str:
    return f"{n / 2**20:.0f} MB"


def gc_orphan_segments(client: str, mem: Path, apply: bool) -> int:
    """Quarantine on-disk segment dirs not referenced in the segments table."""
    vec = mem / "vectors"
    db = vec / "chroma.sqlite3"
    if not db.exists():
        return 0
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    seg_ids = {r[0] for r in con.execute("SELECT id FROM segments")}
    con.close()

    now = time.time()
    reclaimed = 0
    qdir = mem / f"vectors_gc_quarantine_{datetime.now():%Y%m%d}"
    for entry in sorted(vec.iterdir()):
        if not entry.is_dir() or not UUID_RE.match(entry.name):
            continue
        if entry.name in seg_ids:
            continue
        if now - _newest_mtime(entry) < RECENT_SECONDS:
            print(f"  [!] {client}: orphan {entry.name} modified <48h ago -- skipping")
            continue
        size = _dir_size(entry)
        reclaimed += size
        if apply:
            qdir.mkdir(exist_ok=True)
            entry.rename(qdir / entry.name)
            print(f"  [>] {client}: quarantined orphan segment {entry.name} ({_mb(size)})")
        else:
            print(f"  [ ] {client}: would quarantine orphan segment {entry.name} ({_mb(size)})")
    return reclaimed


def gc_old_quarantines(client: str, mem: Path, apply: bool, keep_days: int) -> int:
    """Delete quarantine folders older than keep_days."""
    reclaimed = 0
    for entry in sorted(mem.iterdir()):
        m = QUARANTINE_RE.match(entry.name)
        if not m or not entry.is_dir():
            continue
        age_days = (datetime.now() - datetime.strptime(m.group(1), "%Y%m%d")).days
        if age_days < keep_days:
            print(f"  [ ] {client}: keeping {entry.name} (age {age_days}d < {keep_days}d)")
            continue
        size = _dir_size(entry)
        reclaimed += size
        if apply:
            shutil.rmtree(entry)
            print(f"  [>] {client}: purged quarantine {entry.name} ({_mb(size)})")
        else:
            print(f"  [ ] {client}: would purge quarantine {entry.name} ({_mb(size)})")
    return reclaimed


def gc_hti_stale_branches(client: str, apply: bool) -> None:
    """Prune HTI rows for repo/branch combos no longer in repos.yaml."""
    from hivemind_mcp.hti.indexer import prune_unconfigured_branches, get_hti_connection
    if not apply:
        # dry-run: report what prune would remove
        try:
            conn = get_hti_connection(client, PROJECT_ROOT)
        except Exception:
            return
        configured = _configured_combos(client)
        for repo, branch in conn.execute(
                "SELECT DISTINCT repo, branch FROM hti_skeletons"):
            if (repo, branch) not in configured:
                n = conn.execute(
                    "SELECT count(*) FROM hti_skeletons WHERE repo=? AND branch=?",
                    (repo, branch)).fetchone()[0]
                print(f"  [ ] {client}: would prune HTI {repo}/{branch} ({n} skeletons)")
        conn.close()
        return
    pruned = prune_unconfigured_branches(client, PROJECT_ROOT)
    for combo, count in pruned.items():
        print(f"  [>] {client}: pruned HTI {combo} ({count} skeletons)")


def gc_stale_embed_state(client: str, mem: Path, apply: bool) -> int:
    """Delete embed_state files for repo/branch combos no longer configured."""
    configured = _configured_combos(client)
    expected = {f"embed_state_{repo}_{branch}.json" for repo, branch in configured}
    now = time.time()
    reclaimed = 0
    for f in sorted(mem.glob("embed_state_*.json")):
        if f.name in expected:
            continue
        if now - f.stat().st_mtime < RECENT_SECONDS:
            continue  # possibly a live __staging checkpoint mid-rebuild
        size = f.stat().st_size
        reclaimed += size
        if apply:
            f.unlink()
            print(f"  [>] {client}: deleted stale {f.name}")
        else:
            print(f"  [ ] {client}: would delete stale {f.name}")
    return reclaimed


def gc_vacuum(client: str, mem: Path, apply: bool, min_vacuum_mb: int) -> int:
    """VACUUM sqlite DBs whose freelist exceeds the threshold."""
    reclaimed = 0
    for db in (mem / "vectors" / "chroma.sqlite3", mem / "hti.sqlite"):
        if not db.exists():
            continue
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        free_bytes = (con.execute("PRAGMA freelist_count").fetchone()[0]
                      * con.execute("PRAGMA page_size").fetchone()[0])
        con.close()
        if free_bytes < min_vacuum_mb * 2**20:
            continue
        if not apply:
            print(f"  [ ] {client}: would VACUUM {db.name} (~{_mb(free_bytes)} free)")
            reclaimed += free_bytes
            continue
        before = db.stat().st_size
        con = sqlite3.connect(db, timeout=60)
        con.execute("PRAGMA busy_timeout = 60000")
        try:
            con.execute("VACUUM")
            saved = before - db.stat().st_size
            reclaimed += saved
            print(f"  [>] {client}: VACUUM {db.name} saved {_mb(saved)}")
        except sqlite3.OperationalError as exc:
            print(f"  [!] {client}: VACUUM {db.name} skipped ({exc})")
        finally:
            con.close()
    return reclaimed


def main():
    parser = argparse.ArgumentParser(description="HiveMind memory GC")
    parser.add_argument("--client", help="Single client (default: all)")
    parser.add_argument("--apply", action="store_true",
                        help="Execute (default is dry-run)")
    parser.add_argument("--keep-days", type=int, default=7,
                        help="Purge quarantine folders older than this (default 7)")
    parser.add_argument("--min-vacuum-mb", type=int, default=64,
                        help="VACUUM only when freelist exceeds this (default 64)")
    args = parser.parse_args()

    clients = [args.client] if args.client else discover_clients()
    if not clients:
        print("No clients found.")
        sys.exit(1)

    mode = "APPLY" if args.apply else "DRY-RUN (use --apply to execute)"
    print(f"HiveMind memory GC -- {mode}\n")
    total = 0
    for client in clients:
        mem = PROJECT_ROOT / "memory" / client
        if not mem.exists():
            continue
        print(f"[{client}]")
        total += gc_orphan_segments(client, mem, args.apply)
        total += gc_old_quarantines(client, mem, args.apply, args.keep_days)
        gc_hti_stale_branches(client, args.apply)
        total += gc_stale_embed_state(client, mem, args.apply)
        total += gc_vacuum(client, mem, args.apply, args.min_vacuum_mb)
        print()

    verb = "reclaimed" if args.apply else "reclaimable"
    print(f"Total {verb}: {total / 2**30:.2f} GB")
    print("Note: quarantined segment dirs free disk only after purge "
          f"(kept {args.keep_days} days).")


if __name__ == "__main__":
    main()
