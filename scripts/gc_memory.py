"""
HiveMind memory garbage collection.

Reclaims disk space in memory/<client>/ without touching live data:

  1. Deletes Chroma collections for repo/branch combos no longer in
     repos.yaml (lingerers that rotate_branches --cleanup missed, e.g.
     when the DB was locked at rotation time). Conservative: only
     collections whose name starts with a configured repo's name are
     considered, plus `__staging` leftovers from aborted populates.
     Skipped entirely while a live populate holds the client lock.
  2. Quarantines Chroma segment dirs on disk that are not referenced in the
     chroma.sqlite3 `segments` table (leftovers from rebuilds/rotations).
     Dirs are MOVED to memory/<client>/vectors_gc_quarantine_<date>/ so the
     operation is reversible; quarantine folders older than --keep-days are
     purged on the next --apply run.
  3. Prunes HTI rows for repo/branch combos no longer in repos.yaml
     (same prune as `hti_index_all.py --prune`, without re-indexing).
  4. Deletes embed_state_<repo>_<branch>.json files whose repo/branch combo
     is no longer configured.
  5. Deletes stale <repo>_<branch>.json chunk files + .manifest.json
     sidecars for unconfigured branches, then refreshes the BM25 FTS
     index so their rows drop out too.
  6. Archives investigations older than --investigation-days into
     memory/<client>/investigations/archive.zip (compressed, nothing is
     lost) and removes them from live recall. 0 disables.
  7. Runs VACUUM on chroma.sqlite3 and hti.sqlite when the SQLite freelist
     exceeds --min-vacuum-mb.

Dry-run by default: prints what would be reclaimed. Use --apply to execute.
Runs nightly via sync_kb_nightly.bat (after rotation + sync + HTI).

Usage:
    python scripts/gc_memory.py                    # dry-run, all clients
    python scripts/gc_memory.py --client acme      # dry-run, one client
    python scripts/gc_memory.py --apply            # execute, all clients
"""

import argparse
import json
import os
import re
import shutil
import sqlite3
import sys
import time
import zipfile
from datetime import datetime, timezone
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


def _populate_lock_live(mem: Path) -> bool:
    """True when a live populate_chromadb process holds this client's lock.

    Mirrors the stale-lock logic in populate_chromadb.py: a lockfile whose
    PID is dead is treated as stale (not live). If liveness cannot be
    verified, assume live — GC must never race an active populate.
    """
    lock = mem / "populate_chromadb.lock"
    if not lock.exists():
        return False
    try:
        pid = int(lock.read_text(encoding="utf-8").strip())
    except (ValueError, OSError):
        return False
    try:
        import psutil
        return psutil.pid_exists(pid)
    except ImportError:
        return True


def _configured_repo_names(client: str) -> set[str]:
    """Repo names from repos.yaml (used as a conservative prune guard)."""
    from hivemind_mcp.hti.indexer import _load_repos
    return {
        repo.get("name")
        for repo in _load_repos(client, PROJECT_ROOT)
        if repo.get("name")
    }


# ---------------------------------------------------------------------------
# Detection helpers (read-only) — shared by gc (prints/acts) and doctor
# ---------------------------------------------------------------------------


def find_orphan_segments(mem: Path) -> tuple[list[tuple[Path, int]], list[Path]]:
    """Return (orphans, skipped_recent) for on-disk Chroma segment dirs.

    orphans: (dir, size) pairs not referenced in the segments table and
    not written to in the last 48h. skipped_recent: unreferenced dirs that
    are too fresh to touch (possibly a rebuild in flight).
    """
    vec = mem / "vectors"
    db = vec / "chroma.sqlite3"
    if not db.exists():
        return [], []
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    seg_ids = {r[0] for r in con.execute("SELECT id FROM segments")}
    con.close()

    now = time.time()
    orphans, skipped = [], []
    for entry in sorted(vec.iterdir()):
        if not entry.is_dir() or not UUID_RE.match(entry.name):
            continue
        if entry.name in seg_ids:
            continue
        if now - _newest_mtime(entry) < RECENT_SECONDS:
            skipped.append(entry)
            continue
        orphans.append((entry, _dir_size(entry)))
    return orphans, skipped


def find_stale_collections(client: str, mem: Path) -> tuple[list[str], list[str]]:
    """Return (stale, staging) Chroma collection names for this client.

    stale:   collections named <repo>_<branch> where the repo IS still
             configured but the branch is no longer in repos.yaml.
             Collections of fully-removed repos are deliberately left
             alone (a typo'd repos.yaml must never nuke a whole repo).
    staging: <name>__staging leftovers from an aborted populate.

    Read-only detection; never touches the special `investigations`
    collection. Returns ([], []) when the config is unreadable — no
    valid set means no safe prune decision.
    """
    db = mem / "vectors" / "chroma.sqlite3"
    if not db.exists():
        return [], []
    try:
        from scripts.populate_chromadb import _get_valid_collections
        valid = _get_valid_collections(client, PROJECT_ROOT)
        repo_names = _configured_repo_names(client)
    except Exception:
        return [], []
    if not valid or not repo_names:
        return [], []

    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        names = [r[0] for r in con.execute("SELECT name FROM collections")]
        con.close()
    except sqlite3.Error:
        return [], []

    stale, staging = [], []
    for name in names:
        if name == "investigations":
            continue
        if name.endswith("__staging"):
            staging.append(name)
            continue
        if name in valid:
            continue
        if any(name.startswith(f"{repo}_") for repo in repo_names):
            stale.append(name)
    return sorted(stale), sorted(staging)


def find_stale_chunk_files(client: str, mem: Path) -> list[Path]:
    """Stale <repo>_<branch>.json chunk files + .manifest.json sidecars.

    Same conservative rules as find_stale_collections (configured repo
    prefix, branch not in repos.yaml), plus the 48h recency guard.
    """
    vec = mem / "vectors"
    if not vec.is_dir():
        return []
    try:
        from scripts.populate_chromadb import _get_valid_collections
        valid = _get_valid_collections(client, PROJECT_ROOT)
        repo_names = _configured_repo_names(client)
    except Exception:
        return []
    if not valid or not repo_names:
        return []

    now = time.time()
    stale = []
    for f in sorted(vec.glob("*.json")):
        if f.name.endswith(".manifest.json"):
            base = f.name[: -len(".manifest.json")]
        else:
            base = f.stem
        if base in valid:
            continue
        if not any(base.startswith(f"{repo}_") for repo in repo_names):
            continue
        try:
            if now - f.stat().st_mtime < RECENT_SECONDS:
                continue
        except OSError:
            continue
        stale.append(f)
    return stale


def find_old_investigations(mem: Path, max_age_days: int) -> list[tuple[Path, int]]:
    """Return (json_path, age_days) for investigations older than the cutoff.

    Age comes from the record's own `timestamp` field; file mtime is the
    fallback for records without one. The archive zip is never a candidate.
    """
    inv_dir = mem / "investigations"
    if max_age_days <= 0 or not inv_dir.is_dir():
        return []
    now = datetime.now(timezone.utc)
    old = []
    for f in sorted(inv_dir.glob("*.json")):
        age_days = None
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
            ts = data.get("timestamp")
            if ts:
                saved = datetime.fromisoformat(ts)
                if saved.tzinfo is None:
                    saved = saved.replace(tzinfo=timezone.utc)
                age_days = (now - saved).days
        except (json.JSONDecodeError, OSError, ValueError):
            pass
        if age_days is None:
            try:
                age_days = int((time.time() - f.stat().st_mtime) // 86400)
            except OSError:
                continue
        if age_days >= max_age_days:
            old.append((f, age_days))
    return old


# ---------------------------------------------------------------------------
# GC passes
# ---------------------------------------------------------------------------


def gc_stale_collections(client: str, mem: Path, apply: bool) -> None:
    """Delete Chroma collections for branches no longer in repos.yaml."""
    if _populate_lock_live(mem):
        print(f"  [!] {client}: populate in progress -- skipping collection prune")
        return
    stale, staging = find_stale_collections(client, mem)
    to_delete = stale + staging
    if not to_delete:
        return
    if not apply:
        for name in stale:
            print(f"  [ ] {client}: would delete stale collection {name}")
        for name in staging:
            print(f"  [ ] {client}: would delete staging leftover {name}")
        return
    try:
        import chromadb
        db = chromadb.PersistentClient(path=str(mem / "vectors"))
    except Exception as exc:
        print(f"  [!] {client}: cannot open ChromaDB ({exc}) -- skipping collection prune")
        return
    for name in to_delete:
        kind = "staging leftover" if name.endswith("__staging") else "stale collection"
        try:
            db.delete_collection(name)
            print(f"  [>] {client}: deleted {kind} {name}")
        except Exception as exc:
            print(f"  [!] {client}: could not delete {name} ({exc})")


def gc_orphan_segments(client: str, mem: Path, apply: bool) -> int:
    """Quarantine on-disk segment dirs not referenced in the segments table."""
    orphans, skipped = find_orphan_segments(mem)
    for entry in skipped:
        print(f"  [!] {client}: orphan {entry.name} modified <48h ago -- skipping")

    reclaimed = 0
    qdir = mem / f"vectors_gc_quarantine_{datetime.now():%Y%m%d}"
    for entry, size in orphans:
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
        if apply:
            try:
                shutil.rmtree(entry)
            except PermissionError as exc:
                print(f"  [!] {client}: deferred quarantine purge until next run: {exc}",
                      file=sys.stderr)
                continue
            print(f"  [>] {client}: purged quarantine {entry.name} ({_mb(size)})")
        else:
            print(f"  [ ] {client}: would purge quarantine {entry.name} ({_mb(size)})")
        reclaimed += size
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


def gc_stale_chunk_files(client: str, mem: Path, apply: bool) -> int:
    """Delete stale chunk JSONs + manifests, then refresh the BM25 index.

    refresh_index drops FTS rows for deleted source files, so BM25 stays
    consistent without a manual rebuild.
    """
    stale = find_stale_chunk_files(client, mem)
    reclaimed = 0
    deleted_any = False
    for f in stale:
        try:
            size = f.stat().st_size
        except OSError:
            continue
        reclaimed += size
        if apply:
            try:
                f.unlink()
                deleted_any = True
                print(f"  [>] {client}: deleted stale {f.name} ({_mb(size)})")
            except OSError as exc:
                print(f"  [!] {client}: could not delete {f.name} ({exc})")
        else:
            print(f"  [ ] {client}: would delete stale {f.name} ({_mb(size)})")
    if deleted_any:
        try:
            from ingest.bm25_fts import refresh_index
            refresh_index(mem / "vectors", blocking=True)
            print(f"  [>] {client}: BM25 FTS refreshed (stale rows dropped)")
        except Exception:
            pass  # next query-time refresh will catch up
    return reclaimed


def gc_old_investigations(client: str, mem: Path, apply: bool, max_age_days: int) -> int:
    """Archive investigations older than max_age_days into archive.zip.

    The JSON is stored compressed inside the zip before the original is
    deleted, so nothing is lost — recall just stops matching it. The
    matching entry in the Chroma `investigations` collection is removed
    best-effort. 0 disables the pass entirely.
    """
    old = find_old_investigations(mem, max_age_days)
    if not old:
        return 0
    inv_dir = mem / "investigations"
    archive = inv_dir / "archive.zip"
    reclaimed = 0

    if not apply:
        for f, age in old:
            print(f"  [ ] {client}: would archive investigation {f.name} (age {age}d)")
        return sum(f.stat().st_size for f, _ in old if f.exists())

    archived_ids = []
    with zipfile.ZipFile(archive, "a", compression=zipfile.ZIP_DEFLATED) as zf:
        for f, age in old:
            try:
                size = f.stat().st_size
                zf.write(f, arcname=f.name)
                f.unlink()
                archived_ids.append(f.stem)
                reclaimed += size
                print(f"  [>] {client}: archived investigation {f.name} (age {age}d)")
            except OSError as exc:
                print(f"  [!] {client}: could not archive {f.name} ({exc})")

    # Best-effort removal from the Chroma investigations collection so the
    # vector side doesn't accumulate entries recall can no longer serve.
    if archived_ids and not _populate_lock_live(mem) \
            and (mem / "vectors" / "chroma.sqlite3").exists():
        try:
            import chromadb
            db = chromadb.PersistentClient(path=str(mem / "vectors"))
            db.get_collection("investigations").delete(ids=archived_ids)
        except Exception:
            pass
    if archived_ids:
        print(f"  [>] {client}: archive at {archive.relative_to(PROJECT_ROOT)}")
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
    parser.add_argument("--investigation-days", type=int, default=180,
                        help="Archive investigations older than this many days "
                             "into investigations/archive.zip (0 disables; "
                             "default 180)")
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
        gc_stale_collections(client, mem, args.apply)
        total += gc_orphan_segments(client, mem, args.apply)
        total += gc_old_quarantines(client, mem, args.apply, args.keep_days)
        gc_hti_stale_branches(client, args.apply)
        total += gc_stale_embed_state(client, mem, args.apply)
        total += gc_stale_chunk_files(client, mem, args.apply)
        total += gc_old_investigations(client, mem, args.apply,
                                       args.investigation_days)
        total += gc_vacuum(client, mem, args.apply, args.min_vacuum_mb)
        print()

    verb = "reclaimed" if args.apply else "reclaimable"
    print(f"Total {verb}: {total / 2**30:.2f} GB")
    print("Note: quarantined segment dirs free disk only after purge "
          f"(kept {args.keep_days} days).")


if __name__ == "__main__":
    main()
