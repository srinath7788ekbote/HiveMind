"""
Build/refresh the persisted BM25 FTS5 index for one or all clients.

The index (memory/<client>/vectors/bm25_fts.sqlite3) normally refreshes
automatically -- incrementally at the end of every populate_chromadb run
and lazily on the first query that finds it stale.  This script exists
to warm it manually (e.g. right after enabling the feature, so the
long-running MCP server never pays the first-build cost on a live query).

Usage:
    python scripts/build_bm25_fts.py                  # all clients
    python scripts/build_bm25_fts.py --client dfin    # one client
"""

import argparse
import sys
import time
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from ingest.bm25_fts import fts5_available, refresh_index  # noqa: E402
from scripts.populate_chromadb import discover_clients  # noqa: E402


def main():
    parser = argparse.ArgumentParser(
        description="Build/refresh the persisted BM25 FTS5 index."
    )
    parser.add_argument("--client", default=None,
                        help="Client name (default: all discovered clients)")
    args = parser.parse_args()

    if not fts5_available():
        print("ERROR: this Python's SQLite lacks the FTS5 extension -- "
              "query_memory will keep using the in-RAM BM25 fallback.")
        sys.exit(1)

    clients = [args.client] if args.client else discover_clients(PROJECT_ROOT)
    if not clients:
        print("No clients found in clients/ directory.")
        sys.exit(0)

    for client in clients:
        vectors_dir = PROJECT_ROOT / "memory" / client / "vectors"
        if not vectors_dir.is_dir():
            print(f"  {client}: no vectors directory -- skipping")
            continue
        print(f"  {client}: refreshing BM25 FTS index...")
        start = time.time()
        ok = refresh_index(vectors_dir, blocking=True, verbose=True)
        elapsed = time.time() - start
        status = "OK" if ok else "FAILED"
        print(f"  {client}: {status} ({elapsed:.1f}s) -- "
              f"{vectors_dir / 'bm25_fts.sqlite3'}")


if __name__ == "__main__":
    main()
