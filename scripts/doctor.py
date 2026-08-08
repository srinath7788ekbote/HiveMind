"""
HiveMind health dashboard — one command to see if the system is healthy.

Reports, per client:
  - disk usage (memory/<client> total, vectors dir, quarantine)
  - SQLite freelist bloat % for chroma.sqlite3 and hti.sqlite
  - orphaned Chroma segment dirs (count + reclaimable size)
  - stale collections / staging leftovers / stale chunk files
  - last sync age per repo/branch (warns when older than 2 days)
  - BM25 FTS index presence + age
  - embedding-model stamp (from overlay manifests, when present)
  - investigation count + archive candidates

And globally:
  - active client/branch
  - configured embedding + rerank models
  - nightly scheduled task health (last run, result, WakeToRun)
  - latest benchmark score (benchmarks/results.md)

Read-only: never modifies anything. Exit code is 0 unless --strict is
passed, in which case any warning exits 1 (scriptable health gate).

Usage:
    python scripts/doctor.py                 # all clients
    python scripts/doctor.py --client acme   # one client
    python scripts/doctor.py --strict        # exit 1 on any warning
"""

import argparse
import json
import os
import sqlite3
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from scripts.gc_memory import (
    QUARANTINE_RE,
    _dir_size,
    _populate_lock_live,
    discover_clients,
    find_old_investigations,
    find_orphan_segments,
    find_stale_chunk_files,
    find_stale_collections,
)

SYNC_STALE_DAYS = 2          # nightly sync should keep everything < 1 day
BLOAT_WARN_PCT = 20.0        # freelist % that suggests a VACUUM is due
BLOAT_WARN_MIN_MB = 64       # ...but only when the absolute size matters
INVESTIGATION_AGE_DAYS = 180  # matches gc_memory default


def _gb(n: int) -> str:
    return f"{n / 2**30:.2f} GB"


def _mb(n: int) -> str:
    return f"{n / 2**20:.0f} MB"


def _sqlite_stats(db: Path) -> dict | None:
    """Size + freelist bloat for a SQLite file; None when absent/unreadable."""
    if not db.exists():
        return None
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        freelist = con.execute("PRAGMA freelist_count").fetchone()[0]
        page_size = con.execute("PRAGMA page_size").fetchone()[0]
        page_count = con.execute("PRAGMA page_count").fetchone()[0]
        con.close()
    except sqlite3.Error:
        return None
    return {
        "size": db.stat().st_size,
        "free_bytes": freelist * page_size,
        "bloat_pct": (freelist / page_count * 100) if page_count else 0.0,
    }


def _sync_ages(mem: Path) -> list[tuple[str, float]]:
    """(repo/branch, age_days) pairs from sync_state.json, oldest first."""
    f = mem / "sync_state.json"
    if not f.exists():
        return []
    try:
        state = json.loads(f.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return []
    now = datetime.now()
    ages = []
    for key, entry in state.items():
        ts = (entry or {}).get("synced_at", "")
        try:
            synced = datetime.strptime(ts, "%Y-%m-%d %H:%M")
        except (ValueError, TypeError):
            continue
        ages.append((key, (now - synced).total_seconds() / 86400))
    ages.sort(key=lambda x: x[1], reverse=True)
    return ages


def _embedding_stamp(mem: Path) -> str | None:
    """Embedding-model stamp from the newest overlay manifest, if any."""
    newest, stamp = 0.0, None
    for mf in (mem / "vectors").glob("*.manifest.json"):
        try:
            mtime = mf.stat().st_mtime
            if mtime <= newest:
                continue
            data = json.loads(mf.read_text(encoding="utf-8"))
            model = data.get("embedding_model")
            if model:
                newest, stamp = mtime, model
        except (json.JSONDecodeError, OSError):
            continue
    return stamp


def _embedding_gaps(client: str, mem: Path) -> list[str]:
    """Collection names that sync_state.json expects but that have no
    ChromaDB collection at all -- a lightweight, list_collections()-only
    check (no JSON chunk loading, no per-collection count()) so it stays
    cheap enough to run on every `doctor` invocation.

    Catches fully-missing collections (chunks extracted, never embedded --
    e.g. an interrupted `populate_chromadb.py` run). It deliberately does
    NOT flag a collection just because it has few/zero *own* chunks: a
    branch-overlay collection legitimately has 0 own chunks when that
    branch is byte-identical to its base branch (all content is served
    `via` the base). Nor does it catch partially-incomplete collections
    (some but not all chunks embedded); both of those need the JSON chunk
    counts and are left to
    `python scripts/populate_chromadb.py --verify --client <client>`.
    """
    vectors_dir = mem / "vectors"
    if not vectors_dir.exists():
        return []
    ages = _sync_ages(mem)
    if not ages:
        return []
    expected = {key.replace("/", "_") for key, _ in ages}

    try:
        import chromadb
        db = chromadb.PersistentClient(path=str(vectors_dir))
        existing = {c.name if hasattr(c, "name") else str(c) for c in db.list_collections()}
    except Exception:
        return []

    return sorted(expected - existing)


def client_report(client: str) -> dict:
    """Collect health metrics + warnings for one client."""
    mem = PROJECT_ROOT / "memory" / client
    report = {"client": client, "warnings": [], "lines": []}
    if not mem.exists():
        report["warnings"].append(f"memory/{client} does not exist")
        return report
    lines, warnings = report["lines"], report["warnings"]

    # Disk
    total = _dir_size(mem)
    vectors = _dir_size(mem / "vectors") if (mem / "vectors").is_dir() else 0
    quarantine = sum(
        _dir_size(d) for d in mem.iterdir()
        if d.is_dir() and QUARANTINE_RE.match(d.name)
    )
    lines.append(f"disk: {_gb(total)} total | vectors {_gb(vectors)}"
                 + (f" | quarantine {_mb(quarantine)}" if quarantine else ""))

    # SQLite bloat
    for label, db in (("chroma.sqlite3", mem / "vectors" / "chroma.sqlite3"),
                      ("hti.sqlite", mem / "hti.sqlite")):
        stats = _sqlite_stats(db)
        if stats is None:
            continue
        lines.append(f"{label}: {_gb(stats['size'])} | "
                     f"freelist bloat {stats['bloat_pct']:.1f}% "
                     f"({_mb(stats['free_bytes'])} reclaimable)")
        if (stats["bloat_pct"] > BLOAT_WARN_PCT
                and stats["free_bytes"] > BLOAT_WARN_MIN_MB * 2**20):
            warnings.append(
                f"{label} bloat {stats['bloat_pct']:.0f}% "
                f"({_mb(stats['free_bytes'])}) — run `make gc APPLY=1`")

    # Populate lock
    populating = _populate_lock_live(mem)
    if populating:
        lines.append("populate: IN PROGRESS (lock held by live process)")

    # Orphans / stale artifacts (skip Chroma introspection mid-populate)
    if not populating:
        orphans, recent = find_orphan_segments(mem)
        orphan_bytes = sum(s for _, s in orphans)
        if orphans or recent:
            lines.append(f"orphan segments: {len(orphans)} "
                         f"({_mb(orphan_bytes)} reclaimable)"
                         + (f" + {len(recent)} too recent to touch" if recent else ""))
        if orphans:
            warnings.append(
                f"{len(orphans)} orphan segment dirs ({_mb(orphan_bytes)}) — "
                f"run `make gc APPLY=1`")
        stale_cols, staging = find_stale_collections(client, mem)
        if stale_cols or staging:
            names = ", ".join((stale_cols + staging)[:5])
            warnings.append(
                f"{len(stale_cols)} stale collections + {len(staging)} staging "
                f"leftovers ({names}) — run `make gc APPLY=1`")
        stale_files = find_stale_chunk_files(client, mem)
        if stale_files:
            warnings.append(
                f"{len(stale_files)} stale chunk/manifest files — run `make gc APPLY=1`")

    # Sync freshness
    ages = _sync_ages(mem)
    if ages:
        oldest_key, oldest_age = ages[0]
        fresh = sum(1 for _, a in ages if a <= SYNC_STALE_DAYS)
        lines.append(f"sync: {fresh}/{len(ages)} repo/branches fresh "
                     f"(<{SYNC_STALE_DAYS}d) | oldest: {oldest_key} "
                     f"({oldest_age:.1f}d ago)")
        stale = [(k, a) for k, a in ages if a > SYNC_STALE_DAYS]
        if stale:
            preview = ", ".join(f"{k} ({a:.0f}d)" for k, a in stale[:3])
            warnings.append(
                f"{len(stale)} repo/branches not synced in {SYNC_STALE_DAYS}d: "
                f"{preview}")
    else:
        lines.append("sync: no sync_state.json")

    # Embedding completeness (cheap existence check; skip mid-populate)
    if not populating:
        gaps = _embedding_gaps(client, mem)
        if gaps:
            preview = ", ".join(gaps[:5])
            warnings.append(
                f"{len(gaps)} synced repo/branch(es) have NO ChromaDB collection "
                f"at all (extracted but never embedded): {preview} — run "
                f"`python scripts/populate_chromadb.py --client {client} "
                f"--collections {' '.join(gaps[:5])}` to fill just these, or "
                f"`--verify` first for the full incomplete/missing picture")

    # BM25 FTS index
    fts = mem / "vectors" / "bm25_fts.sqlite3"
    if fts.exists():
        age_h = (time.time() - fts.stat().st_mtime) / 3600
        lines.append(f"bm25 fts: present ({_mb(fts.stat().st_size)}, "
                     f"refreshed {age_h:.0f}h ago)")
    elif (mem / "vectors").is_dir():
        warnings.append("BM25 FTS index missing — queries fall back to "
                        "in-RAM BM25 (run `python scripts/build_bm25_fts.py`)")

    # Embedding stamp
    stamp = _embedding_stamp(mem)
    if stamp:
        lines.append(f"embedding stamp: {stamp}")

    # Investigations
    inv_dir = mem / "investigations"
    if inv_dir.is_dir():
        inv_count = len(list(inv_dir.glob("*.json")))
        old = find_old_investigations(mem, INVESTIGATION_AGE_DAYS)
        archive = inv_dir / "archive.zip"
        line = f"investigations: {inv_count} live"
        if old:
            line += f" | {len(old)} older than {INVESTIGATION_AGE_DAYS}d (gc will archive)"
        if archive.exists():
            line += f" | archive {_mb(archive.stat().st_size)}"
        lines.append(line)

    return report


def nightly_task_status() -> dict:
    """Query the HiveMind-NightlySync scheduled task (Windows only)."""
    if os.name != "nt":
        return {"available": False, "reason": "not Windows"}
    ps = (
        "$t=Get-ScheduledTask -TaskName 'HiveMind-NightlySync' "
        "-TaskPath '\\HiveMind\\' -ErrorAction Stop;"
        "$i=Get-ScheduledTaskInfo -TaskName 'HiveMind-NightlySync' "
        "-TaskPath '\\HiveMind\\';"
        "@{State=$t.State.ToString();WakeToRun=$t.Settings.WakeToRun;"
        "LastRunTime=$i.LastRunTime.ToString('s');"
        "LastTaskResult=$i.LastTaskResult;"
        "NextRunTime=$i.NextRunTime.ToString('s')} | ConvertTo-Json"
    )
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps],
            capture_output=True, text=True, timeout=30,
        )
        if proc.returncode != 0:
            return {"available": False, "reason": "task not found"}
        data = json.loads(proc.stdout)
        data["available"] = True
        return data
    except (subprocess.SubprocessError, json.JSONDecodeError, OSError):
        return {"available": False, "reason": "query failed"}


def benchmark_status() -> str | None:
    """Latest TOTAL row from benchmarks/results.md, with report age."""
    results = PROJECT_ROOT / "benchmarks" / "results.md"
    if not results.exists():
        return None
    age_days = (time.time() - results.stat().st_mtime) / 86400
    try:
        for line in results.read_text(encoding="utf-8").splitlines():
            if "**TOTAL**" in line:
                cells = [c.strip(" *") for c in line.strip("| \n").split("|")]
                if len(cells) >= 4:
                    return (f"{cells[1]}/{cells[2]} ({cells[3]}) — "
                            f"report {age_days:.0f}d old")
    except OSError:
        pass
    return f"results.md present ({age_days:.0f}d old)"


def main():
    parser = argparse.ArgumentParser(description="HiveMind health dashboard")
    parser.add_argument("--client", help="Single client (default: all)")
    parser.add_argument("--strict", action="store_true",
                        help="Exit 1 when any warning is found")
    args = parser.parse_args()

    print("HiveMind Doctor")
    print("=" * 60)

    # Global context
    active_client = active_branch = "-"
    try:
        active_client = (PROJECT_ROOT / "memory" / "active_client.txt")\
            .read_text(encoding="utf-8").strip()
    except OSError:
        pass
    try:
        active_branch = (PROJECT_ROOT / "memory" / "active_branch.txt")\
            .read_text(encoding="utf-8").strip()
    except OSError:
        pass
    print(f"active client/branch: {active_client} / {active_branch}")

    try:
        from ingest.fast_embed import EMBEDDING_MODEL_NAME
        embed_model = EMBEDDING_MODEL_NAME
    except Exception:
        embed_model = "unknown"
    rerank_model = os.environ.get("HIVEMIND_RERANK_MODEL", "").strip()
    if not rerank_model:
        try:
            from tools.query_memory import DEFAULT_RERANK_MODEL
            rerank_model = f"{DEFAULT_RERANK_MODEL} (default)"
        except Exception:
            rerank_model = "unknown"
    print(f"embedding model: {embed_model}")
    print(f"rerank model: {rerank_model}")

    all_warnings = []

    # Nightly task
    task = nightly_task_status()
    if task.get("available"):
        line = (f"nightly task: {task.get('State')} | last run "
                f"{task.get('LastRunTime')} (result {task.get('LastTaskResult')}) "
                f"| next {task.get('NextRunTime')} | "
                f"WakeToRun={task.get('WakeToRun')}")
        print(line)
        if task.get("LastTaskResult") not in (0, 267009, 267011):
            # 267009 = currently running, 267011 = never run yet
            all_warnings.append(
                f"nightly task last result was {task.get('LastTaskResult')} "
                f"(nonzero) — check memory/sync_log.txt")
        if not task.get("WakeToRun"):
            all_warnings.append(
                "nightly task WakeToRun is OFF — run "
                "`make nightly-setup` (or scripts/fix_nightly_task.ps1 as admin)")
    else:
        all_warnings.append(
            f"nightly task not found ({task.get('reason')}) — run `make nightly-setup`")

    bench = benchmark_status()
    print(f"benchmark: {bench or 'no results.md — run `make benchmark-report`'}")
    print()

    clients = [args.client] if args.client else discover_clients()
    for client in clients:
        report = client_report(client)
        print(f"[{client}]")
        for line in report["lines"]:
            print(f"  {line}")
        for warn in report["warnings"]:
            print(f"  WARN: {warn}")
        all_warnings.extend(f"{client}: {w}" for w in report["warnings"])
        print()

    if all_warnings:
        print(f"{len(all_warnings)} warning(s) found.")
    else:
        print("All healthy.")
    if args.strict and all_warnings:
        sys.exit(1)


if __name__ == "__main__":
    main()
