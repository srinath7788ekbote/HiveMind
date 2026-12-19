"""
Populate ChromaDB from existing JSON vector files.

Reads pre-chunked JSON files from memory/<client>/vectors/ and upserts
them into ChromaDB collections with rate limiting to prevent memory
pressure and CPU overload.

Supports multi-client operation: when no --client flag is given it
discovers all clients from the clients/ directory.

BM25 search continues working from the JSON files during population --
no downtime.  Once ChromaDB collections are populated, query_memory.py
automatically uses them as the primary search path.

Branch-delta embedding (default behavior): for each repo, the resolved
default-branch collection is fully embedded first.  Every other branch
collection then matches its chunks by content hash against the default
collection and copies embeddings for identical chunks instead of
re-embedding them -- only genuinely new/changed chunks go through the
embedding model.  Use --no-delta to force full embedding everywhere.

Branch overlay dedup (opt-in via `dedup_branches: true` in repos.yaml,
or --dedup-branches / --no-dedup-branches): non-default branch
collections store ONLY chunks from files that diverge from the
default-branch collection.  A sidecar manifest
(<collection>.manifest.json) marks the collection as an overlay;
query_memory.py transparently merges overlay + base at read time.
JSON chunk files and BM25 are unaffected (they stay full per branch).

Contextual embedding prefixes (opt-in via `contextual_embeddings: true`
in repos.yaml, or --contextual / --no-contextual): each chunk is embedded
as "<templated situating context>\n\n<chunk text>" (Anthropic Contextual
Retrieval, LLM-free -- context comes from structural chunk metadata).
Stored documents stay the plain chunk text.  The model stamp gains a
+ctx1 suffix, so enabling the flag triggers a one-time full re-embed and
delta/overlay never mix contextual with plain embeddings.

After each populate the persisted BM25 FTS index (bm25_fts.sqlite3) is
refreshed incrementally so query-time keyword search never loads the
JSON files into RAM.

Usage:
    python scripts/populate_chromadb.py                     # all clients
    python scripts/populate_chromadb.py --client acme        # one client
    python scripts/populate_chromadb.py --verify             # check all
    python scripts/populate_chromadb.py --client acme --verify
    python scripts/populate_chromadb.py --dry-run            # estimate only
    python scripts/populate_chromadb.py --batch-size 200 --sleep 10
    python scripts/populate_chromadb.py --no-delta           # full embedding
"""

import argparse
import hashlib
import json
import os
import signal
import sys
import time
from pathlib import Path

# ---------------------------------------------------------------------------
# Configuration defaults (overridable via CLI flags)
# ---------------------------------------------------------------------------
BATCH_SIZE = 500               # chunks per ChromaDB upsert batch
SLEEP_BETWEEN_BATCHES = 5      # seconds to sleep between batches
MAX_MEMORY_PERCENT = 80        # pause if RAM exceeds this %
MEMORY_PAUSE_SECS = 30         # how long to pause when RAM is high
HASH_PAGE_SIZE = 2000          # source chunks per page when building hash map
DEFAULT_EMBED_BATCH_SECS = 2.0  # fallback per-batch embed time for estimates
ReleaseSelection = tuple[list[str], str]  # Git paths and verified base snapshot

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from ingest.fast_embed import MINILM_STAMP, active_stamp, use_client_model  # noqa: E402

# ---------------------------------------------------------------------------
# Client discovery (shared pattern)
# ---------------------------------------------------------------------------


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


# ---------------------------------------------------------------------------
# Graceful shutdown
# ---------------------------------------------------------------------------
_shutdown_requested = False


def _signal_handler(sig, frame):
    global _shutdown_requested
    _shutdown_requested = True
    print("\n[!] Interrupt received -- finishing current batch before stopping...")


signal.signal(signal.SIGINT, _signal_handler)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _get_memory_percent() -> float:
    """Return current RAM usage percentage via psutil."""
    import psutil
    return psutil.virtual_memory().percent


def _wait_for_memory(max_pct: float, pause_secs: int) -> None:
    """Block until RAM drops below *max_pct*, sleeping *pause_secs* each loop."""
    while _get_memory_percent() > max_pct:
        pct = _get_memory_percent()
        print(f"  Memory: {pct:.0f}% -- PAUSING {pause_secs}s to let RAM recover...")
        time.sleep(pause_secs)
    pct = _get_memory_percent()
    print(f"  Memory: {pct:.0f}% -- OK")


def _get_valid_collections(client: str, project_root: Path | None = None) -> set[str] | None:
    """Return set of valid '{repo}_{branch}' collection names from repos.yaml.

    Returns None if config cannot be loaded (skip filtering in that case).
    """
    root = project_root or PROJECT_ROOT
    config_path = root / "clients" / client / "repos.yaml"
    if not config_path.exists():
        return None

    content = config_path.read_text(encoding="utf-8")
    try:
        import yaml
        config = yaml.safe_load(content) or {}
    except ImportError:
        return None

    from sync.config_loader import resolve_repo_branches
    shared = config.get("shared_branches")
    valid = set()
    for repo in config.get("repos", []):
        repo_name = repo.get("name", "")
        if not repo_name:
            continue
        branches = repo.get("branches")
        if not branches:
            branches = resolve_repo_branches(repo, shared)
        for branch in branches:
            valid.add(f"{repo_name}_{branch}")
    return valid if valid else None


def _load_json_files(vectors_dir: Path, valid_collections: set[str] | None = None) -> list[tuple[str, list[dict]]]:
    """Load *.json vector files, returning (collection_name, chunks) pairs.

    If valid_collections is provided, skip files not in the set.
    """
    results = []
    for jf in sorted(vectors_dir.glob("*.json")):
        # Overlay manifest sidecars live alongside the chunk JSONs; they are
        # not collections -- skip them so they don't get mistaken for a stale
        # branch or parsed as chunks.
        if jf.name.endswith(".manifest.json"):
            continue
        try:
            collection_name = jf.stem  # filename without .json
            if valid_collections is not None and collection_name not in valid_collections:
                print(f"  Skipping {jf.name} -- branch no longer in repos.yaml")
                continue
            with open(jf, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, list):
                continue
            results.append((collection_name, data))
        except (json.JSONDecodeError, OSError) as exc:
            print(f"  WARNING: skipping {jf.name} -- {exc}")
    return results


def _estimate_time(total_chunks: int, batch_size: int, sleep_secs: int) -> str:
    """Return a human-readable estimated time string."""
    num_batches = (total_chunks + batch_size - 1) // batch_size
    # Rough estimate: ~2s per batch for ONNX embedding + sleep overhead
    embedding_time = num_batches * 2
    sleep_time = num_batches * sleep_secs
    total_secs = embedding_time + sleep_time
    hours, remainder = divmod(total_secs, 3600)
    minutes, _ = divmod(remainder, 60)
    if hours > 0:
        return f"{int(hours)} hours {int(minutes)} minutes"
    return f"{int(minutes)} minutes"


def _is_db_locked(vectors_dir: Path) -> bool:
    """Check if the ChromaDB sqlite file is locked by another process."""
    db_file = vectors_dir / "chroma.sqlite3"
    if not db_file.exists():
        return False
    try:
        import sqlite3
        conn = sqlite3.connect(str(db_file), timeout=1)
        conn.execute("SELECT 1")
        conn.close()
        return False
    except Exception:
        return True


# ---------------------------------------------------------------------------
# Concurrency guard -- per-client lockfile
# ---------------------------------------------------------------------------


def _lock_path(client: str, project_root: Path | None = None) -> Path:
    root = project_root or PROJECT_ROOT
    return root / "memory" / client / "populate_chromadb.lock"


def _acquire_lock(client: str, project_root: Path | None = None) -> bool:
    """Acquire the per-client populate lock. Returns False if held by a live process.

    The lockfile contains the owning PID.  A lockfile whose PID no longer
    exists is considered stale and is taken over.
    """
    lock = _lock_path(client, project_root)
    lock.parent.mkdir(parents=True, exist_ok=True)
    pid = os.getpid()
    try:
        fd = os.open(str(lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.write(fd, str(pid).encode())
        os.close(fd)
        return True
    except FileExistsError:
        existing = None
        try:
            existing = int(lock.read_text(encoding="utf-8").strip())
        except (ValueError, OSError):
            pass
        if existing is not None and existing != pid:
            import psutil
            if psutil.pid_exists(existing):
                return False
        # Stale (dead PID or unreadable) -- take over
        try:
            lock.write_text(str(pid), encoding="utf-8")
            return True
        except OSError:
            return False


def _release_lock(client: str, project_root: Path | None = None) -> None:
    """Release the per-client populate lock if owned by this process."""
    lock = _lock_path(client, project_root)
    try:
        if lock.exists() and lock.read_text(encoding="utf-8").strip() == str(os.getpid()):
            lock.unlink()
    except OSError:
        pass


# ---------------------------------------------------------------------------
# Branch-delta embedding helpers
# ---------------------------------------------------------------------------


def _chunk_content_hash(text: str) -> str:
    """SHA256 over chunk text only -- the content-only match key for delta copies."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _effective_model_name(contextual: bool) -> str:
    """Model stamp for this run.  Contextual mode gets its own suffix so
    delta/overlay never copy embeddings between contextual and plain
    collections -- enabling the flag forces a clean re-embed instead of
    silently mixing embedding spaces."""
    return active_stamp() + ("+ctx1" if contextual else "")


def _embed_text_for_chunk(chunk: dict, contextual: bool) -> str:
    """Text that actually goes through the embedding model.

    Plain mode: the chunk text as stored.  Contextual mode: a templated
    situating prefix (from structural metadata, no LLM) + chunk text.
    The stored document is ALWAYS the plain chunk text either way.
    """
    if not contextual:
        return chunk["text"]
    from ingest.context_prefix import build_embed_text
    return build_embed_text(chunk)


def _chunk_match_hash(chunk: dict, contextual: bool) -> str:
    """Delta/overlay match key: hash of what the model embedded."""
    return _chunk_content_hash(_embed_text_for_chunk(chunk, contextual))


def _stamped_metadata(chunk: dict, content_hash: str | None = None,
                      contextual: bool = False) -> dict:
    """Return chunk metadata with content_hash and embedding_model stamps added."""
    meta = dict(chunk.get("metadata") or {})
    meta["content_hash"] = content_hash or _chunk_match_hash(chunk, contextual)
    meta["embedding_model"] = _effective_model_name(contextual)
    return meta


def _build_collection_info(client: str, project_root: Path | None = None) -> dict[str, dict]:
    """Map '{repo}_{branch}' collection names to repo/branch/default-branch info.

    Uses sync.config_loader so per-repo default_branch overrides are honored
    (no hardcoded 'main').  Returns {} if the client config cannot be loaded.
    """
    root = project_root or PROJECT_ROOT
    try:
        from sync.config_loader import load_client_config, resolve_default_branch
        config = load_client_config(client, root)
    except Exception:
        return {}

    global_default = config.get("default_branch", "main")
    info: dict[str, dict] = {}
    for repo in config.get("repos", []):
        repo_name = repo.get("name", "")
        if not repo_name:
            continue
        branches = repo.get("branches") or []
        default = resolve_default_branch(repo, global_default)
        for branch in branches:
            info[f"{repo_name}_{branch}"] = {
                "repo": repo_name,
                "branch": branch,
                "is_default": branch == default,
                "default_collection": f"{repo_name}_{default}",
            }
    return info


def _order_default_first(
    json_files: list[tuple[str, list[dict]]],
    col_info: dict[str, dict],
) -> list[tuple[str, list[dict]]]:
    """Order collections so every repo's default-branch collection comes first.

    Default collections must be populated before other branches can copy
    embeddings from them.  Collections not found in col_info sort last.
    """
    def sort_key(pair: tuple[str, list[dict]]):
        name, _ = pair
        meta = col_info.get(name)
        is_default = bool(meta and meta["is_default"])
        return (0 if is_default else 1, name)

    return sorted(json_files, key=sort_key)


def _get_collection_model_stamp(collection) -> str | None:
    """Return the embedding_model stamp from the collection's metadata, if any."""
    try:
        sample = collection.get(limit=1, include=["metadatas"])
        metas = sample.get("metadatas") or []
        if metas and metas[0]:
            return metas[0].get("embedding_model")
    except Exception:
        pass
    return None


def _build_hash_id_map(collection, page_size: int = HASH_PAGE_SIZE) -> dict[str, str]:
    """Build {content_hash: chunk_id} from a source collection's metadata.

    Streams metadata in pages so large collections (30k+ chunks) never
    require loading all records -- and never touches embeddings here.
    """
    hash_map: dict[str, str] = {}
    offset = 0
    while True:
        page = collection.get(limit=page_size, offset=offset, include=["metadatas"])
        ids = page.get("ids") or []
        if len(ids) == 0:
            break
        metas = page.get("metadatas") or []
        for cid, meta in zip(ids, metas):
            h = (meta or {}).get("content_hash")
            if h and h not in hash_map:
                hash_map[h] = cid
        if len(ids) < page_size:
            break
        offset += len(ids)
    return hash_map


def _copy_embeddings(
    source_col,
    target_col,
    hits: list[tuple[dict, str, str]],
    batch_size: int,
    max_mem_pct: float,
    contextual: bool = False,
) -> tuple[int, list[dict]]:
    """Copy embeddings from source to target for hit chunks, batched.

    hits is a list of (chunk, content_hash, source_id).  Embeddings are
    fetched from the source in batches via collection.get(include=
    ["embeddings"]) -- never all at once.  Returns (copied_count,
    leftover_chunks) where leftovers are hits whose source id vanished
    and must be embedded instead.
    """
    copied = 0
    leftover: list[dict] = []
    num_batches = (len(hits) + batch_size - 1) // batch_size

    for batch_idx in range(num_batches):
        if _shutdown_requested:
            break
        batch = hits[batch_idx * batch_size:(batch_idx + 1) * batch_size]

        _wait_for_memory(max_mem_pct, MEMORY_PAUSE_SECS)

        source_ids = list({sid for _, _, sid in batch})
        result = None
        for attempt in (1, 2):
            try:
                result = source_col.get(ids=source_ids, include=["embeddings"])
                break
            except Exception as exc:
                # Transient ChromaDB internal errors (e.g. "hnsw segment
                # reader: Nothing found on disk" on small, not-yet-compacted
                # collections) must not kill a multi-hour run
                if attempt == 1:
                    print(f"    WARNING: source read failed ({str(exc)[:80]}) "
                          f"-- retrying in 5s")
                    time.sleep(5)
                else:
                    print(f"    WARNING: source read failed again -- "
                          f"embedding these {len(batch)} chunks instead")
        if result is None:
            leftover.extend(chunk for chunk, _, _ in batch)
            continue
        result_ids = result.get("ids") or []
        result_embs = result.get("embeddings")
        if result_embs is None:
            result_embs = []

        emb_by_id = {}
        for rid, emb in zip(result_ids, result_embs):
            emb_by_id[rid] = emb.tolist() if hasattr(emb, "tolist") else list(emb)

        ids, documents, metadatas, embeddings = [], [], [], []
        for chunk, content_hash, sid in batch:
            emb = emb_by_id.get(sid)
            if emb is None:
                leftover.append(chunk)
                continue
            ids.append(chunk["id"])
            documents.append(chunk["text"])
            metadatas.append(_stamped_metadata(chunk, content_hash, contextual))
            embeddings.append(emb)

        if ids:
            target_col.upsert(
                ids=ids,
                documents=documents,
                metadatas=metadatas,
                embeddings=embeddings,
            )
            copied += len(ids)

        print(f"    Copy batch {batch_idx + 1}/{num_batches}: "
              f"{copied:,} embeddings copied so far")

    return copied, leftover


def _embed_chunk_batches(
    collection,
    chunks: list[dict],
    batch_size: int,
    sleep_secs: int,
    max_mem_pct: float,
    contextual: bool = False,
) -> tuple[int, list[float]]:
    """Embed chunks through ChromaDB's embedding function, batched + rate limited.

    In contextual mode the embedding input is prefix+text (computed
    explicitly via embed_texts) while the stored document stays the plain
    chunk text -- queries then match against context-enriched vectors but
    agents still receive the verbatim chunk.

    Returns (embedded_count, per_batch_elapsed_times).
    """
    embedded = 0
    batch_times: list[float] = []
    chunk_count = len(chunks)
    num_batches = (chunk_count + batch_size - 1) // batch_size

    for batch_idx in range(num_batches):
        if _shutdown_requested:
            break

        start_i = batch_idx * batch_size
        end_i = min(start_i + batch_size, chunk_count)
        batch = chunks[start_i:end_i]

        # --- Memory check before each batch ---
        _wait_for_memory(max_mem_pct, MEMORY_PAUSE_SECS)

        batch_start = time.time()

        if contextual:
            from ingest.fast_embed import embed_texts
            embeddings = embed_texts(
                [_embed_text_for_chunk(c, True) for c in batch]
            )
            collection.upsert(
                ids=[c["id"] for c in batch],
                documents=[c["text"] for c in batch],
                metadatas=[_stamped_metadata(c, contextual=True) for c in batch],
                embeddings=embeddings,
            )
        else:
            # Let ChromaDB embed via the ONNX function (same as query time)
            collection.upsert(
                ids=[c["id"] for c in batch],
                documents=[c["text"] for c in batch],
                metadatas=[_stamped_metadata(c) for c in batch],
            )

        batch_elapsed = time.time() - batch_start
        batch_times.append(batch_elapsed)
        print(f"    Batch {batch_idx + 1}/{num_batches}: "
              f"chunks {start_i + 1}-{end_i} embedded ({batch_elapsed:.1f}s)")

        embedded += len(batch)

        # --- Rate limit sleep (skip after last batch of collection) ---
        if batch_idx < num_batches - 1 and not _shutdown_requested:
            time.sleep(sleep_secs)

    return embedded, batch_times


def _populate_collection_delta(
    db,
    collection,
    chunks: list[dict],
    source_name: str,
    batch_size: int,
    sleep_secs: int,
    max_mem_pct: float,
    contextual: bool = False,
) -> dict | None:
    """Populate a non-default branch collection by copying embeddings from source.

    Returns a stats dict, or None when delta cannot be used (missing/empty
    source, model stamp mismatch) -- the caller then falls back to full
    embedding.
    """
    try:
        source = db.get_collection(source_name)
    except Exception:
        print(f"    Delta: source collection '{source_name}' not found -- full embedding")
        return None

    if source.count() == 0:
        print(f"    Delta: source collection '{source_name}' is empty -- full embedding")
        return None

    stamp = _get_collection_model_stamp(source)
    model_name = _effective_model_name(contextual)
    if stamp != model_name:
        print(f"    WARNING: embedding model stamp mismatch on '{source_name}' "
              f"(source={stamp!r}, current={model_name!r}) "
              f"-- falling back to full embedding")
        return None

    hash_map = _build_hash_id_map(source)
    if not hash_map:
        print(f"    Delta: no content hashes in '{source_name}' -- full embedding")
        return None

    hits: list[tuple[dict, str, str]] = []
    misses: list[dict] = []
    already_present = 0
    for chunk in chunks:
        content_hash = _chunk_match_hash(chunk, contextual)
        source_id = hash_map.get(content_hash)
        if source_id == chunk["id"]:
            # Same id + same content already in this collection (self-delta /
            # resumed run) -- nothing to write at all
            already_present += 1
        elif source_id:
            hits.append((chunk, content_hash, source_id))
        else:
            misses.append(chunk)
    del hash_map

    print(f"    Delta vs '{source_name}': {already_present:,} already present, "
          f"{len(hits):,} hash hits, {len(misses):,} misses to embed")

    copied, leftover = _copy_embeddings(
        source, collection, hits, batch_size, max_mem_pct, contextual,
    )
    misses.extend(leftover)

    embedded, batch_times = _embed_chunk_batches(
        collection, misses, batch_size, sleep_secs, max_mem_pct, contextual,
    )

    return {
        "copied": copied,
        "embedded": embedded,
        "already_present": already_present,
        "batch_times": batch_times,
        "source": source_name,
    }


# ---------------------------------------------------------------------------
# Branch overlay storage (dedup_branches) helpers
# ---------------------------------------------------------------------------


def _client_dedup_branches(client: str, project_root: Path | None = None) -> bool:
    """Read the per-client dedup_branches opt-in from repos.yaml (default OFF)."""
    root = project_root or PROJECT_ROOT
    try:
        from sync.config_loader import load_client_config
        return bool(load_client_config(client, root).get("dedup_branches", False))
    except Exception:
        return False


def _client_contextual(client: str, project_root: Path | None = None) -> bool:
    """Read the per-client contextual_embeddings opt-in from repos.yaml (default OFF).

    Enabling it changes the embedding-model stamp (+ctx1), so the next
    populate run fully re-embeds every collection of that client -- plan
    for an overnight run before flipping the flag.
    """
    root = project_root or PROJECT_ROOT
    try:
        from sync.config_loader import load_client_config
        return bool(load_client_config(client, root).get("contextual_embeddings", False))
    except Exception:
        return False


def _stream_base_for_overlay(
    collection, page_size: int = HASH_PAGE_SIZE,
    *, expected: dict[str, tuple[str, str, str]] | None = None,
) -> tuple[dict[str, str], dict[str, list[str]], str]:
    """Stream base metadata once -> (hash_id_map, per-file hash lists, fingerprint).

    Extends the _build_hash_id_map pass: the same metadata pages also
    yield each file's chunk hash list (for divergence classification)
    and the base fingerprint (for the cheap "nothing changed" skip).
    Never touches embeddings.
    """
    from ingest.overlay_manifest import compute_fingerprint

    hash_map: dict[str, str] = {}
    file_hashes: dict[str, list[str]] = {}
    all_hashes: list[str] = []
    offset = 0
    while True:
        page = collection.get(limit=page_size, offset=offset, include=["metadatas"])
        ids = page.get("ids") or []
        if len(ids) == 0:
            break
        metas = page.get("metadatas") or []
        for cid, meta in zip(ids, metas):
            meta = meta or {}
            h = meta.get("content_hash")
            if expected is not None and expected.pop(cid, None) != (
                meta.get("file_path"), h, meta.get("embedding_model"),
            ):
                raise ValueError("base records no longer match the chunk snapshot and model")
            if not h:
                continue
            if h not in hash_map:
                hash_map[h] = cid
            all_hashes.append(h)
            fp = meta.get("file_path")
            if fp:
                file_hashes.setdefault(fp, []).append(h)
        if len(ids) < page_size:
            break
        offset += len(ids)
    if expected:
        raise ValueError("incomplete base collection")
    return hash_map, file_hashes, compute_fingerprint(all_hashes)


def _release_snapshot(
    vectors_dir: Path, base_name: str, contextual: bool,
) -> tuple[str, list[dict], dict[str, tuple[str, str, str]]]:
    """Pin the full JSON and verify every metadata record, including contextual hashes."""
    from ingest.overlay_manifest import manifest_path

    if manifest_path(vectors_dir, base_name).exists():
        raise ValueError("cannot inherit from another overlay")
    raw = (vectors_dir / f"{base_name}.json").read_bytes()
    model = _effective_model_name(contextual)
    token = hashlib.sha256(f"{base_name}\0{model}\0".encode())
    token.update(raw)
    chunks = json.loads(raw)
    if not isinstance(chunks, list) or not chunks:
        raise ValueError("missing base chunks")
    expected = {}
    for chunk in chunks:
        meta = chunk["metadata"]
        path = meta["file_path"]
        if not path or not isinstance(meta["chunk_index"], int) or chunk["id"] in expected:
            raise ValueError("invalid base chunk identity")
        expected[chunk["id"]] = (path, _chunk_match_hash(chunk, contextual), model)
    return token.hexdigest(), chunks, expected


def prepare_release(client: str, base_collection: str, project_root: Path) -> str | None:
    """Return a snapshot token only when a sparse crawl can safely inherit the base."""
    vectors_dir = project_root / "memory" / client / "vectors"
    try:
        if not _client_dedup_branches(client, project_root):
            return None
        use_client_model(client, project_root)
        token, chunks, expected = _release_snapshot(
            vectors_dir, base_collection, _client_contextual(client, project_root),
        )
        import chromadb
        base = chromadb.PersistentClient(path=str(vectors_dir)).get_collection(base_collection)
        if base.count() != len(chunks):
            return None
        _stream_base_for_overlay(base, expected=expected)
        return token
    except Exception as exc:
        print(f"  Overlay base {base_collection} unavailable ({type(exc).__name__}); full crawl")
        return None


def _inherit_chunks(
    base_chunks: list[dict], staged: list[dict], changed: list[str], branch: str,
) -> list[dict]:
    """Re-key inherited chunks for branch-local BM25, omitting removals and replacements."""
    from ingest.embed_chunks import _compute_chunk_id

    paths = {p.replace("\\", "/") for p in changed}
    if not isinstance(staged, list) or any(
        c["metadata"]["file_path"] not in paths or c["metadata"]["branch"] != branch
        for c in staged
    ):
        raise ValueError("unexpected staged release chunks")
    inherited = []
    for chunk in base_chunks:
        meta = chunk["metadata"]
        path = meta["file_path"]
        if path not in paths:
            inherited.append({
                **chunk, "id": _compute_chunk_id(path, meta["chunk_index"], branch),
                "metadata": {**meta, "branch": branch},
            })
    return inherited + staged


def _classify_overlay_membership(
    chunks: list[dict],
    base_file_hashes: dict[str, list[str]],
    contextual: bool = False,
) -> tuple[list[dict], list[str], int]:
    """Apply the file-level overlay rule to the branch's chunks.

    Returns (overlay_chunks, shadowed_files, shared_file_count):
      - identical file  -> not in overlay, served from base
      - changed file    -> ALL of the file's branch chunks in overlay, shadowed
      - added on branch -> all chunks in overlay, shadowed
      - deleted on branch (in base, absent from branch JSON) -> shadowed only
    """
    branch_files: dict[str, list[dict]] = {}
    for chunk in chunks:
        fp = (chunk.get("metadata") or {}).get("file_path", "")
        branch_files.setdefault(fp, []).append(chunk)

    overlay_chunks: list[dict] = []
    shadowed_files: list[str] = []
    shared_files = 0
    for fp, file_chunks in branch_files.items():
        branch_hashes = sorted(_chunk_match_hash(c, contextual) for c in file_chunks)
        base_hashes = base_file_hashes.get(fp)
        if base_hashes is not None and sorted(base_hashes) == branch_hashes:
            shared_files += 1
        else:
            shadowed_files.append(fp)
            overlay_chunks.extend(file_chunks)

    for fp in base_file_hashes:
        if fp not in branch_files:
            shadowed_files.append(fp)

    return overlay_chunks, shadowed_files, shared_files


def _copy_collection_records(source, target, batch_size: int) -> int:
    """Copy every record (incl. embeddings) from source to target, paged.

    Reads from a freshly-written staging collection, which can throw
    transient ChromaDB internal errors ("hnsw segment reader: Nothing
    found on disk", "Error finding id") before its segments are compacted.
    Each page read is retried so the staging->final swap doesn't abort the
    whole collection on a transient hiccup (same resilience as the embedding
    copy path).
    """
    copied = 0
    offset = 0
    while True:
        page = None
        for attempt in (1, 2, 3):
            try:
                page = source.get(
                    limit=batch_size, offset=offset,
                    include=["metadatas", "documents", "embeddings"],
                )
                break
            except Exception as exc:
                if attempt < 3:
                    print(f"    WARNING: staging read failed ({str(exc)[:80]}) "
                          f"-- retrying in 5s")
                    time.sleep(5)
                else:
                    raise
        ids = page.get("ids") or []
        if len(ids) == 0:
            break
        embs = page.get("embeddings")
        if embs is None:
            embs = []
        embeddings = [e.tolist() if hasattr(e, "tolist") else list(e) for e in embs]
        target.upsert(
            ids=ids,
            documents=page.get("documents"),
            metadatas=page.get("metadatas"),
            embeddings=embeddings,
        )
        copied += len(ids)
        if len(ids) < batch_size:
            break
        offset += len(ids)
    return copied


def _populate_collection_overlay(
    db,
    ef,
    col_name: str,
    chunks: list[dict],
    base_name: str,
    vectors_dir: Path,
    batch_size: int,
    sleep_secs: int,
    max_mem_pct: float,
    contextual: bool = False,
    selection: ReleaseSelection | None = None,
    branch: str = "",
) -> dict | None:
    """Build a non-default collection as an overlay of its base collection.

    Only chunks from divergent files are stored; the manifest records
    what the base must hide for branch queries.  Returns a stats dict,
    or None when the base is unusable (missing/empty/model mismatch) --
    the caller then falls back to the plain delta/full path.
    """
    from ingest.overlay_manifest import (
        build_manifest, delete_manifest, load_manifest, write_manifest,
    )

    try:
        base = db.get_collection(base_name)
    except Exception:
        print(f"    Overlay: base collection '{base_name}' not found -- "
              f"falling back to full collection")
        return None
    if base.count() == 0:
        print(f"    Overlay: base collection '{base_name}' is empty -- "
              f"falling back to full collection")
        return None
    stamp = _get_collection_model_stamp(base)
    model_name = _effective_model_name(contextual)
    if stamp != model_name:
        print(f"    WARNING: embedding model stamp mismatch on '{base_name}' "
              f"(base={stamp!r}, current={model_name!r}) "
              f"-- falling back to full collection")
        return None

    # Recompute overlay membership on EVERY run -- this is what makes
    # base drift safe (a file identical at build time may diverge later).
    expected = None
    if selection is not None:
        paths, original_token = selection
        token, base_chunks, expected = _release_snapshot(vectors_dir, base_name, contextual)
        if token != original_token or base.count() != len(base_chunks):
            raise ValueError("base changed after release selection; retry sync")
        staged = json.loads((vectors_dir / f"{col_name}.delta").read_bytes())
        chunks = _inherit_chunks(base_chunks, staged, paths, branch)
        del base_chunks
    hash_map, base_file_hashes, fingerprint = _stream_base_for_overlay(base, expected=expected)
    if not hash_map:
        print(f"    Overlay: no content hashes in '{base_name}' -- "
              f"falling back to full collection")
        return None

    overlay_chunks, shadowed_files, shared_files = _classify_overlay_membership(
        chunks, base_file_hashes, contextual,
    )
    overlay_fingerprint = hashlib.sha256(
        json.dumps(overlay_chunks, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()

    def publish_snapshot() -> None:
        if selection is None:
            return
        tmp = vectors_dir / f"{col_name}.json.tmp"
        with tmp.open("w", encoding="utf-8") as stream:
            json.dump(chunks, stream, indent=1)
        tmp.replace(vectors_dir / f"{col_name}.json")
        (vectors_dir / f"{col_name}.delta").unlink(missing_ok=True)

    old_col = None
    old_count = 0
    try:
        old_col = db.get_collection(col_name)
        old_count = old_col.count()
    except Exception:
        pass

    # Cheap skip: base unchanged + existing overlay matches what we computed
    manifest = load_manifest(vectors_dir, col_name)
    if (
        manifest is not None
        and old_col is not None
        and manifest.get("base_collection") == base_name
        and manifest.get("overlay_fingerprint") == overlay_fingerprint
        and manifest.get("base_fingerprint") == fingerprint
        and manifest.get("embedding_model") == model_name
        and set(manifest.get("shadowed_files") or []) == set(shadowed_files)
        and (manifest.get("stats") or {}).get("overlay_chunks") == len(overlay_chunks)
        and old_count == len(overlay_chunks)
    ):
        publish_snapshot()
        print(f"  Skipping {col_name} -- overlay up to date "
              f"({old_count:,} own chunks, base fingerprint unchanged)")
        return {"skipped": True, "copied": 0, "embedded": 0, "batch_times": [],
                "overlay_chunks": old_count, "source": base_name}

    print(f"    Overlay vs '{base_name}': {len(overlay_chunks):,} divergent chunks "
          f"across {len(shadowed_files)} shadowed files, "
          f"{shared_files:,} files shared with base")

    # Build the overlay in a staging collection so a crash never leaves
    # the live collection half-written.
    staging_name = f"{col_name}__staging"
    try:
        db.delete_collection(staging_name)
    except Exception:
        pass
    staging = db.get_or_create_collection(
        name=staging_name,
        metadata={"hnsw:space": "cosine"},
        embedding_function=ef,
    )

    hits: list[tuple[dict, str, str]] = []
    misses: list[dict] = []
    for chunk in overlay_chunks:
        content_hash = _chunk_match_hash(chunk, contextual)
        source_id = hash_map.get(content_hash)
        if source_id:
            hits.append((chunk, content_hash, source_id))
        else:
            misses.append(chunk)
    del hash_map

    # Secondary copy source: the existing overlay collection -- divergent
    # chunks unchanged since the last build don't need re-embedding.
    old_hits: list[tuple[dict, str, str]] = []
    if misses and old_col is not None and old_count > 0 \
            and _get_collection_model_stamp(old_col) == model_name:
        old_map = _build_hash_id_map(old_col)
        still_missing = []
        for chunk in misses:
            content_hash = _chunk_match_hash(chunk, contextual)
            source_id = old_map.get(content_hash)
            if source_id:
                old_hits.append((chunk, content_hash, source_id))
            else:
                still_missing.append(chunk)
        misses = still_missing
        del old_map

    copied, leftover = _copy_embeddings(
        base, staging, hits, batch_size, max_mem_pct, contextual,
    )
    misses.extend(leftover)
    if old_hits and not _shutdown_requested:
        copied_old, leftover_old = _copy_embeddings(
            old_col, staging, old_hits, batch_size, max_mem_pct, contextual,
        )
        copied += copied_old
        misses.extend(leftover_old)
    elif old_hits:
        misses.extend(chunk for chunk, _, _ in old_hits)

    embedded, batch_times = _embed_chunk_batches(
        staging, misses, batch_size, sleep_secs, max_mem_pct, contextual,
    )

    if _shutdown_requested and staging.count() < len(overlay_chunks):
        # Interrupted mid-build: leave the live collection + manifest
        # untouched, drop the partial staging, rerun rebuilds
        try:
            db.delete_collection(staging_name)
        except Exception:
            pass
        print(f"    Overlay build of {col_name} interrupted -- "
              f"existing collection left untouched")
        return {"interrupted": True, "copied": copied, "embedded": embedded,
                "batch_times": batch_times, "overlay_chunks": len(overlay_chunks),
                "source": base_name}

    # Swap: manifest off first (read path degrades to plain-collection
    # semantics), then rebuild the live collection from staging, then
    # atomically write the new manifest as the commit marker.
    delete_manifest(vectors_dir, col_name)
    try:
        db.delete_collection(col_name)
    except Exception:
        pass
    final = db.get_or_create_collection(
        name=col_name,
        metadata={"hnsw:space": "cosine"},
        embedding_function=ef,
    )
    _copy_collection_records(staging, final, batch_size)

    manifest = build_manifest(
        base_collection=base_name,
        embedding_model=model_name,
        base_fingerprint=fingerprint,
        shadowed_files=shadowed_files,
        overlay_chunks=len(overlay_chunks),
        shared_files=shared_files,
    )
    manifest["overlay_fingerprint"] = overlay_fingerprint
    write_manifest(vectors_dir, col_name, manifest)
    publish_snapshot()

    try:
        db.delete_collection(staging_name)
    except Exception:
        pass

    return {
        "copied": copied,
        "embedded": embedded,
        "batch_times": batch_times,
        "overlay_chunks": len(overlay_chunks),
        "shadowed": len(shadowed_files),
        "shared_files": shared_files,
        "source": base_name,
    }


# ---------------------------------------------------------------------------
# Restamp mode -- add embedding_model + content_hash in place (no re-embedding)
# ---------------------------------------------------------------------------


def _restamp_collection(collection, page_size: int = HASH_PAGE_SIZE) -> dict:
    """Write content_hash + embedding_model onto existing records in place.

    Legacy collections embedded before stamping carry neither field, so the
    branch-delta/overlay path can't use them as a copy source and falls back
    to a full re-embed.  This pages through the collection, derives
    content_hash from each stored document, and updates metadata via
    collection.update (metadata only) -- embeddings are NEVER recomputed.

    Returns {"updated": n, "hashed": k}.
    """
    updated = 0
    hashed = 0
    offset = 0
    while True:
        page = collection.get(limit=page_size, offset=offset,
                              include=["documents", "metadatas"])
        ids = page.get("ids") or []
        if not ids:
            break
        docs = page.get("documents") or []
        metas = page.get("metadatas") or []
        new_metas = []
        for doc, meta in zip(docs, metas):
            m = dict(meta or {})
            if not m.get("content_hash"):
                m["content_hash"] = _chunk_content_hash(doc or "")
                hashed += 1
            m["embedding_model"] = MINILM_STAMP
            new_metas.append(m)
        # update() touches metadata only -- no documents/embeddings passed,
        # so the embedding function is never invoked
        collection.update(ids=ids, metadatas=new_metas)
        updated += len(ids)
        if len(ids) < page_size:
            break
        offset += len(ids)
    return {"updated": updated, "hashed": hashed}


def restamp(client: str, collections: list[str] | None = None,
            project_root: Path | None = None) -> dict:
    """Restamp legacy (unstamped) collections in place so delta/overlay can use them.

    Only collections whose stamp is missing (None) are restamped -- those were
    embedded with the historical MiniLM model before stamping existed.  A collection
    stamped with a DIFFERENT model is left alone (its embeddings are from
    another model; restamping would be a lie -- re-embed it instead).
    Already-current collections are skipped.
    """
    root = project_root or PROJECT_ROOT
    vectors_dir = root / "memory" / client / "vectors"
    if not vectors_dir.exists():
        print(f"  No vectors directory found at {vectors_dir}")
        return {"client": client, "restamped": [], "skipped": []}

    if not _acquire_lock(client, root):
        print(f"  [!] {client} -- another populate/restamp run holds the lock, skipping")
        return {"client": client, "restamped": [], "skipped": [], "skipped_lock": True}

    try:
        import chromadb
        db = chromadb.PersistentClient(path=str(vectors_dir))
        existing = {
            (c.name if hasattr(c, "name") else str(c)): c
            for c in db.list_collections()
        }
        targets = collections or sorted(existing)
        restamped, skipped = [], []
        for name in targets:
            if name not in existing:
                print(f"  {name}: not found -- skipping")
                skipped.append(name)
                continue
            col = db.get_collection(name)
            stamp = _get_collection_model_stamp(col)
            if stamp == MINILM_STAMP:
                print(f"  {name}: already stamped -- skipping")
                skipped.append(name)
                continue
            if stamp is not None:
                print(f"  {name}: stamped with a DIFFERENT model ({stamp!r}) -- "
                      f"NOT restamping (re-embed this one instead)")
                skipped.append(name)
                continue
            stats = _restamp_collection(col)
            print(f"  {name}: restamped {stats['updated']:,} records in place "
                  f"({stats['hashed']:,} content_hash added, no re-embedding)")
            restamped.append(name)
        print(f"\n  Restamp complete: {len(restamped)} collection(s) restamped, "
              f"{len(skipped)} skipped.")
        return {"client": client, "restamped": restamped, "skipped": skipped}
    finally:
        _release_lock(client, root)


# ---------------------------------------------------------------------------
# Verify mode -- single client
# ---------------------------------------------------------------------------


def verify(client: str, project_root: Path | None = None, quiet: bool = False) -> dict:
    """Check collection status without embedding anything. Returns summary dict.

    quiet: suppress the per-collection table and prose (still returns the
    same summary dict, now including `missing`/`incomplete` counts) -- used
    by scripts/doctor.py to fold embedding-completeness into its health
    check without dumping every collection's row into the dashboard.
    """
    def _p(*args, **kwargs):
        if not quiet:
            print(*args, **kwargs)

    root = project_root or PROJECT_ROOT
    vectors_dir = root / "memory" / client / "vectors"
    if not vectors_dir.exists():
        _p(f"  No vectors directory found at {vectors_dir}")
        return {"client": client, "total_json": 0, "total_chroma": 0, "collections": 0,
                "missing": 0, "incomplete": 0, "stale_overlays": 0}

    valid = _get_valid_collections(client, root)
    json_files = _load_json_files(vectors_dir, valid)
    if not json_files:
        _p("  No JSON vector files found.")
        return {"client": client, "total_json": 0, "total_chroma": 0, "collections": 0,
                "missing": 0, "incomplete": 0, "stale_overlays": 0}

    import chromadb
    from ingest.overlay_manifest import load_manifest

    db = chromadb.PersistentClient(path=str(vectors_dir))
    existing_collections = {
        (c.name if hasattr(c, "name") else str(c)): c
        for c in db.list_collections()
    }

    _p(f"\n{'Collection':<55} {'JSON chunks':>12} {'ChromaDB':>10} {'Status':>12}")
    _p("-" * 95)

    total_json = 0
    total_chroma = 0
    missing = 0
    incomplete = 0
    stale = 0
    overlay_notes: list[str] = []
    base_fingerprints: dict[str, str] = {}  # base collection -> live fingerprint

    for col_name, chunks in json_files:
        json_count = len(chunks)
        total_json += json_count
        manifest = load_manifest(vectors_dir, col_name)

        if col_name in existing_collections:
            col = db.get_collection(col_name)
            chroma_count = col.count()
            total_chroma += chroma_count
            if manifest is not None:
                # Overlay collection: own chunks live here, the rest is
                # served from the base.  Compare base fingerprints to
                # detect drift since the overlay was built.
                base_name = manifest.get("base_collection", "")
                via_base = max(json_count - chroma_count, 0)
                expected_own = (manifest.get("stats") or {}).get("overlay_chunks")
                if base_name not in base_fingerprints:
                    try:
                        _, _, fp = _stream_base_for_overlay(db.get_collection(base_name))
                        base_fingerprints[base_name] = fp
                    except Exception:
                        base_fingerprints[base_name] = "<unreadable>"
                if base_fingerprints[base_name] != manifest.get("base_fingerprint"):
                    status = "[!] STALE"
                    stale += 1
                elif expected_own is not None and chroma_count != expected_own:
                    status = "[!] INCOMPLETE"
                    incomplete += 1
                else:
                    status = "[OK] OVERLAY"
                overlay_notes.append(
                    f"{col_name}: overlay ({chroma_count:,} own + "
                    f"{via_base:,} via {base_name})")
            elif chroma_count >= json_count:
                status = "[OK] OK"
            else:
                status = "[!] INCOMPLETE"
                incomplete += 1
        else:
            chroma_count = 0
            status = "[X] MISSING"
            missing += 1

        _p(f"  {col_name:<53} {json_count:>12,} {chroma_count:>10,} {status:>12}")

    _p("-" * 95)
    _p(f"  {'TOTAL':<53} {total_json:>12,} {total_chroma:>10,}")
    _p(f"\n  Collections: {len(json_files)} total, "
       f"{len(json_files) - missing - incomplete - stale} complete, "
       f"{incomplete} incomplete, {missing} missing"
       + (f", {stale} stale overlay(s)" if stale else ""))
    for note in overlay_notes:
        _p(f"  {note}")

    if missing == 0 and incomplete == 0 and stale == 0:
        _p("\n  All collections are fully populated. [OK]")
    else:
        _p(f"\n  Run without --verify to populate {missing + incomplete + stale} collection(s).")

    return {
        "client": client,
        "total_json": total_json,
        "total_chroma": total_chroma,
        "collections": len(json_files),
        "missing": missing,
        "incomplete": incomplete,
        "stale_overlays": stale,
    }


# ---------------------------------------------------------------------------
# Populate -- single client
# ---------------------------------------------------------------------------


def populate(
    client: str,
    batch_size: int,
    sleep_secs: int,
    max_mem_pct: float,
    dry_run: bool = False,
    delta: bool = True,
    dedup_branches: bool | None = None,
    collections: list[str] | None = None,
    project_root: Path | None = None,
    contextual: bool | None = None,
    delta_files_by_collection: dict[str, ReleaseSelection] | None = None,
) -> dict:
    """Load JSON vector files into ChromaDB with rate limiting. Returns summary dict.

    dedup_branches: True/False forces overlay mode on/off (CLI override);
    None reads the per-client `dedup_branches` flag from repos.yaml.
    collections: when given, only these '{repo}_{branch}' collections are
    processed (the rest are left untouched) -- used by sync to embed just the
    newly-added branches without re-checking every existing collection.
    contextual: True/False forces contextual embedding prefixes on/off (CLI
    override); None reads the per-client `contextual_embeddings` flag from
    repos.yaml.  Switching modes changes the model stamp and triggers a full
    re-embed on the affected collections.
    delta_files_by_collection: staged .delta snapshots keyed by collection,
    each paired with Git paths and the token returned by prepare_release.
    """
    root = project_root or PROJECT_ROOT
    vectors_dir = root / "memory" / client / "vectors"
    if not vectors_dir.exists():
        print(f"  No vectors directory found at {vectors_dir}")
        return {"client": client, "total_embedded": 0, "collections_done": 0}

    if dedup_branches is None:
        dedup_branches = _client_dedup_branches(client, root)
    if contextual is None:
        contextual = _client_contextual(client, root)

    # Select this client's embedding model (repos.yaml embedding_model, default
    # minilm).  All stamping and embedding below now uses it, so a multi-client
    # run embeds each client with its own model without any global env.
    active_key = use_client_model(client, root)
    print(f"  Embedding model: {active_key} (stamp {active_stamp()})")

    # Concurrency guard: one populate run per client at a time
    if not _acquire_lock(client, root):
        print(f"  [!] {client} -- another populate_chromadb.py run holds the lock "
              f"({_lock_path(client, root)}), skipping")
        return {"client": client, "total_embedded": 0, "collections_done": 0, "skipped_lock": True}

    try:
        summary = _populate_locked(
            client, vectors_dir, batch_size, sleep_secs, max_mem_pct,
            dry_run, delta, dedup_branches, collections, root, contextual,
            delta_files_by_collection,
        )
    finally:
        _release_lock(client, root)

    # Keep the persisted BM25 FTS index in sync with the JSON chunk files
    # so the first MCP query after a sync never pays the build cost.  The
    # index has its own locking; failure here must never fail populate.
    if not dry_run and not summary.get("skipped_lock"):
        try:
            from ingest.bm25_fts import refresh_index
            print("  Refreshing BM25 FTS index...")
            refresh_index(vectors_dir, blocking=True, verbose=True)
        except Exception as exc:
            print(f"  WARNING: BM25 FTS refresh failed ({str(exc)[:80]}) -- "
                  f"query_memory will refresh it lazily")

    return summary


def _populate_locked(
    client: str,
    vectors_dir: Path,
    batch_size: int,
    sleep_secs: int,
    max_mem_pct: float,
    dry_run: bool,
    delta: bool,
    dedup_branches: bool,
    collections: list[str] | None,
    root: Path,
    contextual: bool = False,
    delta_files_by_collection: dict[str, ReleaseSelection] | None = None,
) -> dict:
    """populate() body, executed while holding the per-client lockfile."""
    # Check for DB lock before starting
    if _is_db_locked(vectors_dir):
        print(f"  [!] {client} -- ChromaDB locked by another process, skipping")
        return {"client": client, "total_embedded": 0, "collections_done": 0, "skipped_lock": True}

    valid = _get_valid_collections(client, root)
    selections = delta_files_by_collection or {}
    if collections is not None:
        wanted = set(collections)
        valid = wanted if valid is None else wanted & valid
        selections = {k: v for k, v in selections.items() if k in wanted}
    json_files = _load_json_files(vectors_dir, valid)
    if selections:
        json_files = [(n, c) for n, c in json_files if n not in selections]
        json_files.extend((name, []) for name in selections)
    if not json_files:
        print("  No JSON vector files found.")
        return {"client": client, "total_embedded": 0, "collections_done": 0}

    # Resolve repo/branch/default-branch info and order default collections
    # first so other branches can copy embeddings from them.
    col_info = _build_collection_info(client, root)
    json_files = _order_default_first(json_files, col_info)

    total_chunks = sum(len(chunks) for _, chunks in json_files)
    est = _estimate_time(total_chunks, batch_size, sleep_secs)

    print(f"\n  Total chunks: {total_chunks:,}")
    print(f"  Estimated time: {est} (batch size {batch_size}, {sleep_secs}s sleep)")
    if delta:
        print("  Branch-delta embedding: ON (use --no-delta to disable)")
    if dedup_branches and delta:
        print("  Branch overlay dedup: ON -- non-default collections store only divergent chunks")
    if contextual:
        print(f"  Contextual embedding prefixes: ON -- chunks embed with a "
              f"templated situating context (stamp {_effective_model_name(True)})")
    print("  Tip: Run overnight. BM25 search continues working during population.\n")

    if dry_run:
        return {"client": client, "total_embedded": 0, "collections_done": 0, "dry_run": True}

    import chromadb
    from ingest.fast_embed import get_chromadb_ef

    db = chromadb.PersistentClient(path=str(vectors_dir))
    ef = get_chromadb_ef()

    overall_start = time.time()
    total_embedded = 0
    total_copied = 0
    total_present = 0
    collections_done = 0
    collections_skipped = 0
    collections_failed = 0
    all_embed_batch_times: list[float] = []

    from ingest.overlay_manifest import delete_manifest

    for col_name, chunks in json_files:
        if _shutdown_requested:
            break

        chunk_count = len(chunks)
        info = col_info.get(col_name)

        # --- Overlay mode: non-default collections store only their
        #     divergent chunks; the count-based skip below doesn't apply
        #     (the overlay path has its own fingerprint-based skip). ---
        overlay_eligible = (
            delta and dedup_branches and info and not info["is_default"]
            and info["default_collection"] != col_name
        )
        selection = selections.get(col_name)
        if selection is not None and not overlay_eligible:
            print(f"  ERROR: {col_name} no longer eligible for release overlay")
            collections_failed += 1
            continue
        if overlay_eligible:
            print(f"  Processing collection: {col_name} "
                  f"({chunk_count:,} chunks, overlay mode)")
            col_start = time.time()
            try:
                overlay_stats = _populate_collection_overlay(
                    db, ef, col_name, chunks, info["default_collection"],
                    vectors_dir, batch_size, sleep_secs, max_mem_pct,
                    contextual, selection, info["branch"],
                )
                if selection is not None and overlay_stats is None:
                    raise ValueError("base unavailable after release selection; retry sync")
            except Exception as exc:
                print(f"  ERROR: {col_name} failed ({type(exc).__name__}: "
                      f"{str(exc)[:120]}) -- continuing with next collection\n")
                collections_failed += 1
                continue
            if overlay_stats is not None:
                total_copied += overlay_stats["copied"]
                total_embedded += overlay_stats["embedded"]
                all_embed_batch_times.extend(overlay_stats["batch_times"])
                if overlay_stats.get("skipped"):
                    collections_skipped += 1
                elif not overlay_stats.get("interrupted"):
                    collections_done += 1
                    col_elapsed = time.time() - col_start
                    print(f"  Collection complete: {col_name} -- overlay with "
                          f"{overlay_stats['overlay_chunks']:,} own chunks "
                          f"({overlay_stats.get('shadowed', 0)} shadowed files, "
                          f"{overlay_stats.get('shared_files', 0):,} shared via "
                          f"{overlay_stats['source']}) ({col_elapsed:.1f}s)\n")
                continue
            # Base unusable -- fall through to the plain delta/full path

        # --- Plain path: this collection is (or becomes) a full copy.
        #     Any overlay manifest left behind must not survive, otherwise
        #     the read path would treat the full collection as an overlay.
        delete_manifest(vectors_dir, col_name)

        # --- Resumability: skip collections already fully populated ---
        # A full collection only counts as done when its embedding-model
        # stamp matches this run's mode; a legacy unstamped collection is
        # accepted only under the historical default (no custom model, no
        # contextual prefixes) so flipping either setting re-embeds it.
        try:
            existing_col = db.get_collection(col_name)
            existing_count = existing_col.count()
            if existing_count >= chunk_count:
                stamp = _get_collection_model_stamp(existing_col)
                model_name = _effective_model_name(contextual)
                stamp_ok = (stamp == model_name) or (
                    stamp is None and model_name == "onnx-all-MiniLM-L6-v2"
                )
                if stamp_ok:
                    print(f"  Skipping {col_name} -- already populated ({existing_count:,} chunks)")
                    collections_skipped += 1
                    total_embedded += existing_count
                    continue
                print(f"  {col_name}: populated but stamped {stamp!r} != "
                      f"{model_name!r} -- re-embedding")
        except Exception:
            pass  # collection doesn't exist yet

        print(f"  Processing collection: {col_name} ({chunk_count:,} chunks)")
        col_start = time.time()

        collection = db.get_or_create_collection(
            name=col_name,
            metadata={"hnsw:space": "cosine"},
            embedding_function=ef,
        )

        # --- Delta path: non-default branches copy embeddings from the
        #     repo's default-branch collection where content hashes match.
        #     Default (and unknown) collections delta against THEMSELVES so
        #     a grown JSON only embeds new chunks instead of everything. ---
        try:
            delta_stats = None
            if delta:
                if info and not info["is_default"] and info["default_collection"] != col_name:
                    source_name = info["default_collection"]
                else:
                    source_name = col_name
                delta_stats = _populate_collection_delta(
                    db, collection, chunks, source_name,
                    batch_size, sleep_secs, max_mem_pct, contextual,
                )

            if delta_stats is None:
                embedded, batch_times = _embed_chunk_batches(
                    collection, chunks, batch_size, sleep_secs, max_mem_pct,
                    contextual,
                )
                copied = 0
                present = 0
            else:
                copied = delta_stats["copied"]
                embedded = delta_stats["embedded"]
                present = delta_stats.get("already_present", 0)
                batch_times = delta_stats["batch_times"]
        except Exception as exc:
            # One broken collection must not abort the whole run -- log it,
            # move on, and let a re-run resume this collection
            print(f"  ERROR: {col_name} failed ({type(exc).__name__}: "
                  f"{str(exc)[:120]}) -- continuing with next collection\n")
            collections_failed += 1
            continue

        all_embed_batch_times.extend(batch_times)
        total_embedded += embedded
        total_copied += copied
        total_present += present

        col_elapsed = time.time() - col_start
        collections_done += 1

        if copied or present:
            avg_batch = (
                sum(all_embed_batch_times) / len(all_embed_batch_times)
                if all_embed_batch_times else DEFAULT_EMBED_BATCH_SECS
            )
            avoided = copied + present
            saved_secs = ((avoided + batch_size - 1) // batch_size) * (avg_batch + sleep_secs)
            saved_m, saved_s = divmod(int(saved_secs), 60)
            parts = []
            if copied:
                parts.append(f"copied {copied:,} chunks from {delta_stats['source']}")
            if present:
                parts.append(f"{present:,} already present")
            print(f"  Collection complete: {col_name} -- {', '.join(parts)}, "
                  f"embedded {embedded:,} new chunks, "
                  f"{copied + present + embedded:,} total, saved ~{saved_m}m {saved_s}s "
                  f"({col_elapsed:.1f}s)\n")
        else:
            print(f"  Collection complete: {col_name} ({col_elapsed:.1f}s)\n")

    # --- Summary ---
    overall_elapsed = time.time() - overall_start
    hours, remainder = divmod(overall_elapsed, 3600)
    minutes, secs = divmod(remainder, 60)

    return {
        "client": client,
        "total_embedded": total_embedded,
        "total_copied": total_copied,
        "total_present": total_present,
        "collections_done": collections_done,
        "collections_skipped": collections_skipped,
        "collections_failed": collections_failed,
        "elapsed": overall_elapsed,
        "elapsed_str": f"{int(hours)}h {int(minutes)}m {int(secs)}s",
        "interrupted": _shutdown_requested,
    }


# ---------------------------------------------------------------------------
# Multi-client orchestration
# ---------------------------------------------------------------------------


def run_all_verify(clients: list[str], project_root: Path | None = None):
    """Verify ChromaDB status for all given clients."""
    multi = len(clients) > 1
    if multi:
        print("=" * 60)
        print("HIVEMIND CHROMADB VERIFICATION -- ALL CLIENTS")
        print("=" * 60)
        print(f"Discovered clients: {', '.join(clients)}")

    summaries = []
    for client in clients:
        if multi:
            print(f"\n-- CLIENT: {client} " + "-" * (46 - len(client)))
        summary = verify(client, project_root)
        summaries.append(summary)

    if multi:
        print("\n" + "=" * 60)
        total_json = sum(s["total_json"] for s in summaries)
        total_chroma = sum(s["total_chroma"] for s in summaries)
        total_cols = sum(s["collections"] for s in summaries)
        for s in summaries:
            print(f"  {s['client']:<12} {s['total_chroma']:,} chunks across {s['collections']} collections")
        print(f"  {'Total':<12} {total_chroma:,} / {total_json:,} chunks, {total_cols} collections")
        print("=" * 60)


def run_all_populate(
    clients: list[str],
    batch_size: int,
    sleep_secs: int,
    max_mem_pct: float,
    dry_run: bool = False,
    delta: bool = True,
    dedup_branches: bool | None = None,
    collections: list[str] | None = None,
    project_root: Path | None = None,
    contextual: bool | None = None,
):
    """Populate ChromaDB for all given clients.

    collections: when given, only these '{repo}_{branch}' collections are
    processed for each client (the rest are left untouched) -- lets a
    targeted repair run avoid rescanning the whole corpus.
    """
    multi = len(clients) > 1
    if multi:
        print("=" * 60)
        print("HIVEMIND CHROMADB POPULATION -- ALL CLIENTS")
        print("=" * 60)
        print(f"Discovered clients: {', '.join(clients)}")

    summaries = []
    total_start = time.time()

    for client in clients:
        if _shutdown_requested:
            break
        if multi:
            print(f"\n-- CLIENT: {client} " + "-" * (46 - len(client)))
        summary = populate(
            client=client,
            batch_size=batch_size,
            sleep_secs=sleep_secs,
            max_mem_pct=max_mem_pct,
            dry_run=dry_run,
            delta=delta,
            dedup_branches=dedup_branches,
            collections=collections,
            project_root=project_root,
            contextual=contextual,
        )
        summaries.append(summary)

    total_elapsed = time.time() - total_start

    if multi:
        hours, remainder = divmod(total_elapsed, 3600)
        minutes, secs = divmod(remainder, 60)
        print("\n" + "=" * 60)
        if _shutdown_requested:
            print("INTERRUPTED -- run again to continue")
        else:
            print("POPULATION COMPLETE -- ALL CLIENTS")
        print("=" * 60)
        total_embedded = sum(s["total_embedded"] for s in summaries)
        total_copied = sum(s.get("total_copied", 0) for s in summaries)
        total_cols = sum(s["collections_done"] for s in summaries)
        for s in summaries:
            print(f"  {s['client']:<12} {s['total_embedded']:,} chunks embedded, "
                  f"{s.get('total_copied', 0):,} copied, "
                  f"{s['collections_done']} collections")
        print(f"  {'Total':<12} {total_embedded:,} embedded, {total_copied:,} copied, "
              f"{total_cols} collections, "
              f"{int(hours)}h {int(minutes)}m {int(secs)}s")
        print("=" * 60)
    elif summaries:
        s = summaries[0]
        if not dry_run:
            print("=" * 60)
            if s.get("interrupted"):
                print("Interrupted -- run again to continue from next collection")
            else:
                print("Population complete!")
            print(f"  Collections processed: {s['collections_done']}")
            print(f"  Collections skipped (already done): {s.get('collections_skipped', 0)}")
            if s.get("collections_failed"):
                print(f"  Collections FAILED (re-run to retry): {s['collections_failed']}")
            print(f"  Total chunks embedded: {s['total_embedded']:,}")
            print(f"  Total chunks copied (delta): {s.get('total_copied', 0):,}")
            print(f"  Total chunks already present (delta): {s.get('total_present', 0):,}")
            print(f"  Total time: {s.get('elapsed_str', 'n/a')}")
            print("=" * 60)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main():
    parser = argparse.ArgumentParser(
        description="Populate ChromaDB from existing JSON vector files with rate limiting."
    )
    parser.add_argument("--client", default=None,
                        help="Client name (default: all discovered clients)")
    parser.add_argument("--batch-size", type=int, default=BATCH_SIZE,
                        help="Chunks per batch (default: %(default)s)")
    parser.add_argument("--sleep", type=int, default=SLEEP_BETWEEN_BATCHES,
                        help="Seconds to sleep between batches (default: %(default)s)")
    parser.add_argument("--max-memory", type=float, default=MAX_MEMORY_PERCENT,
                        help="Pause if RAM exceeds this %% (default: %(default)s)")
    parser.add_argument("--verify", action="store_true",
                        help="Check collection status without embedding")
    parser.add_argument("--restamp", action="store_true",
                        help="Write embedding_model + content_hash onto existing "
                             "collections IN PLACE (no re-embedding) so legacy "
                             "collections can be used as delta/overlay sources")
    parser.add_argument("--collections", nargs="+", default=None,
                        help="Limit to these '{repo}_{branch}' collection names "
                             "(applies to --restamp and to a normal populate run; "
                             "default: all collections for the client)")
    parser.add_argument("--dry-run", action="store_true",
                        help="Show estimated time and exit without embedding")
    parser.add_argument("--no-delta", action="store_true",
                        help="Disable branch-delta embedding copy; fully embed every collection")
    parser.add_argument("--dedup-branches", dest="dedup_branches", action="store_true",
                        help="Force branch overlay storage ON (overrides repos.yaml dedup_branches)")
    parser.add_argument("--no-dedup-branches", dest="dedup_branches", action="store_false",
                        help="Force branch overlay storage OFF (overrides repos.yaml dedup_branches)")
    parser.set_defaults(dedup_branches=None)
    parser.add_argument("--contextual", dest="contextual", action="store_true",
                        help="Force contextual embedding prefixes ON (overrides repos.yaml "
                             "contextual_embeddings; changes the model stamp -> full re-embed)")
    parser.add_argument("--no-contextual", dest="contextual", action="store_false",
                        help="Force contextual embedding prefixes OFF (overrides repos.yaml "
                             "contextual_embeddings)")
    parser.set_defaults(contextual=None)

    args = parser.parse_args()

    # Determine client list
    if args.client:
        clients = [args.client]
    else:
        clients = discover_clients(PROJECT_ROOT)
        if not clients:
            print("No clients found in clients/ directory.")
            print("Run: make add-client  (or create clients/<name>/repos.yaml)")
            sys.exit(0)

    if args.restamp:
        multi = len(clients) > 1
        for client in clients:
            if multi:
                print(f"\n-- CLIENT: {client} " + "-" * (46 - len(client)))
            restamp(client, args.collections, PROJECT_ROOT)
    elif args.verify:
        run_all_verify(clients, PROJECT_ROOT)
    else:
        run_all_populate(
            clients=clients,
            batch_size=args.batch_size,
            sleep_secs=args.sleep,
            max_mem_pct=args.max_memory,
            dry_run=args.dry_run,
            delta=not args.no_delta,
            dedup_branches=args.dedup_branches,
            collections=args.collections,
            project_root=PROJECT_ROOT,
            contextual=args.contextual,
        )


if __name__ == "__main__":
    main()
