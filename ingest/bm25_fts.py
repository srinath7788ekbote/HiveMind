"""
Persisted BM25 keyword index backed by SQLite FTS5.

Replaces the in-RAM rank_bm25 path in tools/query_memory.py: instead of
loading every JSON vector file (can be >1 GB per client) into memory in
every process and rebuilding a BM25Plus index on first query, the token
index lives in memory/<client>/vectors/bm25_fts.sqlite3 and is queried
with SQLite's built-in bm25() ranking — zero resident RAM, no rebuild.

Index freshness is incremental: a meta table records the (mtime_ns, size)
signature of every source JSON file.  refresh_index() re-indexes only the
files whose signature changed and drops rows for deleted files, so the
per-query staleness check is a handful of stat() calls.

Concurrency: WAL mode + per-file IMMEDIATE transactions.  The query path
uses a short busy timeout and serves the current index state if another
process (nightly populate) holds the write lock — searches never block on
a rebuild.

The tokenizer mirrors query_memory._tokenize_bm25 exactly (compound names
are kept whole AND split, e.g. "tagging-service" -> tagging-service,
tagging, service) so ranking behavior matches the legacy in-RAM index.
"""

import json
import re
import sqlite3
from pathlib import Path

DB_FILENAME = "bm25_fts.sqlite3"

# Busy timeouts (ms): writers wait for each other; readers give up fast
# and serve the current index state instead of stalling a live query.
WRITE_BUSY_TIMEOUT_MS = 30_000
READ_BUSY_TIMEOUT_MS = 1_000

# Cap OR-expanded match tokens so pathological queries stay cheap.
MAX_QUERY_TOKENS = 48

_fts5_available: bool | None = None


def fts5_available() -> bool:
    """Return True if this Python's SQLite has the FTS5 extension compiled in."""
    global _fts5_available
    if _fts5_available is None:
        try:
            conn = sqlite3.connect(":memory:")
            conn.execute("CREATE VIRTUAL TABLE _probe USING fts5(x)")
            conn.close()
            _fts5_available = True
        except Exception:
            _fts5_available = False
    return _fts5_available


def _tokenize(text: str, file_path: str = "") -> list[str]:
    """Tokenize with infrastructure-aware compound splitting.

    Must stay identical to tools/query_memory._tokenize_bm25 so FTS5 and
    the legacy in-RAM fallback rank the same way.
    """
    combined = text + " " + file_path
    tokens = re.findall(r'[a-zA-Z0-9][a-zA-Z0-9_-]*', combined.lower())
    expanded = []
    for t in tokens:
        expanded.append(t)
        parts = re.split(r'[-_]', t)
        if len(parts) > 1:
            expanded.extend(p for p in parts if len(p) > 1)
    return expanded


def _db_path(vectors_dir: Path) -> Path:
    return Path(vectors_dir) / DB_FILENAME


def _connect(vectors_dir: Path, busy_timeout_ms: int) -> sqlite3.Connection:
    # isolation_level=None -> autocommit with MANUAL transactions, so the
    # explicit BEGIN IMMEDIATE below never fights the sqlite3 module's
    # implicit transaction management.
    conn = sqlite3.connect(str(_db_path(vectors_dir)),
                           timeout=busy_timeout_ms / 1000.0,
                           isolation_level=None)
    conn.execute(f"PRAGMA busy_timeout = {busy_timeout_ms}")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")
    return conn


def _init_schema(conn: sqlite3.Connection) -> None:
    # tokens is the only indexed column; everything else is payload so a
    # search never has to touch the source JSON files.  tokenchars keeps
    # hyphens/underscores inside tokens — the tokenizer above already did
    # the compound expansion, FTS5 must not re-split its output.
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS fts_meta (
            source_json TEXT PRIMARY KEY,
            mtime_ns    INTEGER NOT NULL,
            size        INTEGER NOT NULL,
            chunk_count INTEGER NOT NULL
        );
        CREATE VIRTUAL TABLE IF NOT EXISTS chunks USING fts5(
            tokens,
            text        UNINDEXED,
            file_path   UNINDEXED,
            repo        UNINDEXED,
            branch      UNINDEXED,
            chunk_index UNINDEXED,
            file_type   UNINDEXED,
            line_start  UNINDEXED,
            source_json UNINDEXED,
            tokenize = "unicode61 tokenchars '_-'"
        );
    """)


def _source_signatures(vectors_dir: Path) -> dict[str, tuple[int, int]]:
    """Return {json filename: (mtime_ns, size)} for all chunk JSON files."""
    sigs: dict[str, tuple[int, int]] = {}
    for jf in sorted(Path(vectors_dir).glob("*.json")):
        # Overlay manifest sidecars are dicts, not chunk lists — skip
        if jf.name.endswith(".manifest.json"):
            continue
        try:
            st = jf.stat()
        except OSError:
            continue
        sigs[jf.name] = (st.st_mtime_ns, st.st_size)
    return sigs


def _load_chunks(json_path: Path) -> list[dict]:
    try:
        with open(json_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except (json.JSONDecodeError, OSError):
        return []


def _index_one_file(conn: sqlite3.Connection, vectors_dir: Path,
                    name: str, sig: tuple[int, int]) -> int:
    """Re-index a single source JSON inside one IMMEDIATE transaction.

    Re-checks the file's meta row after taking the write lock so two
    concurrent refreshers don't both re-index the same file.  Returns the
    number of chunks indexed (0 when already current or file unreadable).
    """
    chunks = _load_chunks(Path(vectors_dir) / name)
    rows = []
    for c in chunks:
        text = c.get("text", "")
        meta = c.get("metadata") or {}
        fp = meta.get("file_path", "")
        ls = meta.get("line_start")
        rows.append((
            " ".join(_tokenize(text, fp)),
            text,
            fp,
            meta.get("repo", ""),
            meta.get("branch", "default"),
            int(meta.get("chunk_index", 0) or 0),
            meta.get("file_type", "unknown"),
            int(ls) if ls is not None else None,
            name,
        ))

    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute(
            "SELECT mtime_ns, size FROM fts_meta WHERE source_json = ?",
            (name,),
        ).fetchone()
        if row is not None and (row[0], row[1]) == sig:
            conn.execute("COMMIT")  # another process already did this file
            return 0
        conn.execute("DELETE FROM chunks WHERE source_json = ?", (name,))
        conn.executemany(
            "INSERT INTO chunks (tokens, text, file_path, repo, branch, "
            "chunk_index, file_type, line_start, source_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            rows,
        )
        conn.execute(
            "INSERT INTO fts_meta (source_json, mtime_ns, size, chunk_count) "
            "VALUES (?, ?, ?, ?) ON CONFLICT(source_json) DO UPDATE SET "
            "mtime_ns = excluded.mtime_ns, size = excluded.size, "
            "chunk_count = excluded.chunk_count",
            (name, sig[0], sig[1], len(rows)),
        )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return len(rows)


def refresh_index(vectors_dir: Path, blocking: bool = True,
                  verbose: bool = False) -> bool:
    """Bring the FTS index in sync with the JSON vector files.

    Only files whose (mtime_ns, size) signature changed are re-indexed;
    rows for deleted files are dropped.  With blocking=False (the query
    path) a held write lock makes this a no-op instead of a stall.

    Returns True if the index is usable (exists with current schema),
    False if FTS5 is unavailable or the refresh could not run at all.
    """
    vectors_dir = Path(vectors_dir)
    if not fts5_available() or not vectors_dir.is_dir():
        return False

    timeout = WRITE_BUSY_TIMEOUT_MS if blocking else READ_BUSY_TIMEOUT_MS
    try:
        conn = _connect(vectors_dir, timeout)
    except sqlite3.Error:
        return False
    try:
        _init_schema(conn)
        current = _source_signatures(vectors_dir)
        known = {
            r[0]: (r[1], r[2])
            for r in conn.execute("SELECT source_json, mtime_ns, size FROM fts_meta")
        }

        stale = [n for n, sig in current.items() if known.get(n) != sig]
        removed = [n for n in known if n not in current]

        for name in stale:
            count = _index_one_file(conn, vectors_dir, name, current[name])
            if verbose and count:
                print(f"    BM25 FTS: indexed {count:,} chunks from {name}")
        if removed:
            conn.execute("BEGIN IMMEDIATE")
            try:
                for name in removed:
                    conn.execute("DELETE FROM chunks WHERE source_json = ?", (name,))
                    conn.execute("DELETE FROM fts_meta WHERE source_json = ?", (name,))
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
            if verbose:
                print(f"    BM25 FTS: dropped rows for {len(removed)} deleted file(s)")
        return True
    except sqlite3.OperationalError:
        # Locked by another refresher (non-blocking path) — index still usable
        return _db_path(vectors_dir).exists()
    except Exception:
        return False
    finally:
        conn.close()


def _build_match_query(query: str) -> str | None:
    """Build an FTS5 MATCH expression: OR of all (deduped) query tokens.

    Tokens are double-quoted so hyphens/underscores aren't parsed as FTS5
    operators.  BM25 is bag-of-words, so OR semantics match the legacy
    rank_bm25 scoring.
    """
    tokens = list(dict.fromkeys(_tokenize(query)))[:MAX_QUERY_TOKENS]
    if not tokens:
        return None
    return " OR ".join(f'"{t}"' for t in tokens)


def search_fts(
    vectors_dir: Path,
    query: str,
    branch: str | None = None,
    filter_type: str | None = None,
    limit: int = 20,
) -> list[dict] | None:
    """BM25 search over the persisted FTS index.

    Returns result dicts shaped exactly like query_memory's legacy BM25
    results (text, file_path, repo, branch, relevance, relevance_pct,
    chunk_index, file_type, line_start, source_citation).

    Returns None when the FTS index is unusable (no FTS5 support, missing
    vectors dir, refresh never succeeded) — the caller should fall back to
    the in-RAM index.  Returns [] for a query with no token matches.
    """
    vectors_dir = Path(vectors_dir)
    if not fts5_available() or not vectors_dir.is_dir():
        return None

    first_build = not _db_path(vectors_dir).exists()
    if not refresh_index(vectors_dir, blocking=first_build):
        return None

    match_expr = _build_match_query(query)
    if match_expr is None:
        return []

    sql = (
        "SELECT text, file_path, repo, branch, chunk_index, file_type, "
        "line_start, bm25(chunks) AS score FROM chunks WHERE chunks MATCH ?"
    )
    params: list = [match_expr]
    if branch:
        sql += " AND branch = ?"
        params.append(branch)
    if filter_type:
        sql += " AND file_type = ?"
        params.append(filter_type)
    sql += " ORDER BY score LIMIT ?"
    params.append(limit)

    try:
        conn = _connect(vectors_dir, READ_BUSY_TIMEOUT_MS)
    except sqlite3.Error:
        return None
    try:
        rows = conn.execute(sql, params).fetchall()
    except sqlite3.Error:
        return None
    finally:
        conn.close()

    if not rows:
        return []

    # FTS5 bm25() is negative (more negative = better).  Normalize to the
    # top hit like the legacy path normalized against max_score.
    best = -rows[0][7]
    results = []
    for text, fp, rp, br, ci, ft, ls, score in rows:
        pos = -score
        rel_pct = round((pos / best) * 100, 1) if best > 0 else 0
        results.append({
            "text": text,
            "file_path": fp,
            "repo": rp,
            "branch": br,
            "relevance": round(rel_pct / 100, 4),
            "relevance_pct": rel_pct,
            "chunk_index": ci,
            "file_type": ft,
            "line_start": ls,
            "source_citation": f"[Source: {fp} | repo: {rp} | branch: {br} | relevance: {rel_pct}%]",
        })
    return results
