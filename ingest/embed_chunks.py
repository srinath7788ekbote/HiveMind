"""
Embed Chunks

Splits files into chunks and stores them in a ChromaDB vector store
for semantic search. Uses sentence-transformers for local embeddings.

No API calls — all embedding happens locally.
"""

import hashlib
import json
import os
import sys
import time
from pathlib import Path
from threading import Lock
from typing import Optional


# Default chunk settings
DEFAULT_CHUNK_SIZE = 500  # characters
DEFAULT_CHUNK_OVERLAP = 50  # characters
_CHROMA_LOCK = Lock()
_BATCH_SIZE = 500


def _chunk_text(text: str, chunk_size: int = DEFAULT_CHUNK_SIZE, overlap: int = DEFAULT_CHUNK_OVERLAP) -> list[str]:
    """
    Split text into overlapping chunks.

    Args:
        text: The text to split.
        chunk_size: Maximum characters per chunk.
        overlap: Number of overlapping characters between chunks.

    Returns:
        List of text chunks.
    """
    if not text or not text.strip():
        return []

    # Try to split on natural boundaries (newlines, then spaces)
    chunks = []
    start = 0
    text_len = len(text)

    while start < text_len:
        end = start + chunk_size

        if end >= text_len:
            chunk = text[start:].strip()
            if chunk:
                chunks.append(chunk)
            break

        # Try to find a natural break point (newline or space)
        break_point = end
        newline_pos = text.rfind('\n', start + chunk_size // 2, end)
        if newline_pos > start:
            break_point = newline_pos + 1
        else:
            space_pos = text.rfind(' ', start + chunk_size // 2, end)
            if space_pos > start:
                break_point = space_pos + 1

        chunk = text[start:break_point].strip()
        if chunk:
            chunks.append(chunk)

        start = break_point - overlap
        if start < 0:
            start = 0
        # Avoid infinite loop
        if start >= break_point:
            start = break_point

    return chunks


def _compute_chunk_id(file_path: str, chunk_index: int, branch: str = "default") -> str:
    """Compute a stable ID for a chunk."""
    raw = f"{file_path}:{branch}:{chunk_index}"
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def _file_to_chunks(
    file_path: str,
    repo_root: str,
    branch: str = "default",
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    overlap: int = DEFAULT_CHUNK_OVERLAP,
    scrub_secrets: bool = True,
) -> list[dict]:
    """
    Read a file and split it into chunks with metadata.

    Tries structure-aware chunking first for YAML/HCL/Helm files.
    Falls back to fixed-size chunking for all other files or on failure.

    When scrub_secrets is True (default), secret VALUES (private keys,
    cloud tokens, plaintext passwords) are redacted from the file text
    BEFORE chunking so they never enter the knowledge base.  Key names
    and secret *references* (${VAR}, Key Vault URIs, secretRef names)
    are preserved — see ingest/secret_scrubber.py.

    Returns list of dicts with:
        id, text, metadata (file_path, repo, branch, chunk_index, file_type)
    """
    p = Path(file_path)
    if not p.exists() or not p.is_file():
        return []

    try:
        text = p.read_text(encoding='utf-8')
    except UnicodeDecodeError:
        return []

    if not text.strip():
        return []

    if scrub_secrets:
        from ingest.secret_scrubber import scrub_text
        text, _ = scrub_text(text)

    repo_name = Path(repo_root).name

    try:
        rel_path = _normalize_path_key(str(p.relative_to(repo_root)))
    except ValueError:
        rel_path = _normalize_path_key(str(p))

    # Try structural chunking first for supported file types
    try:
        from ingest.chunkers.structural_chunker import chunk_structured_file
        structural_chunks = chunk_structured_file(
            content=text,
            file_path=str(p),
            max_chunk_chars=3000,
        )
    except Exception:
        structural_chunks = None

    if structural_chunks:
        results = []
        for i, chunk in enumerate(structural_chunks):
            chunk_id = _compute_chunk_id(rel_path, i, branch)
            # Merge standard metadata with structural metadata
            meta = {
                "file_path": rel_path,
                "repo": repo_name,
                "branch": branch,
                "chunk_index": i,
                "file_type": chunk["metadata"].get("chunk_type", "unknown"),
                "total_chunks": len(structural_chunks),
            }
            # Carry over structural metadata fields
            for key in ("chunk_type", "stage_name", "stage_index",
                        "block_type", "block_name", "section_key",
                        "chunking_strategy", "line_start"):
                if key in chunk["metadata"]:
                    meta[key] = chunk["metadata"][key]
            results.append({
                "id": chunk_id,
                "text": chunk["text"],
                "metadata": meta,
            })
        return results

    # Fall back to existing fixed-size chunking for all other files
    chunks = _chunk_text(text, chunk_size, overlap)

    # Classify file type from extension/path
    suffix = p.suffix.lower()
    file_type = "unknown"
    if suffix == '.tf':
        file_type = "terraform"
    elif suffix in ('.yaml', '.yml'):
        if 'pipeline' in p.name.lower():
            file_type = "pipeline"
        elif 'chart' in p.name.lower():
            file_type = "helm_chart"
        elif 'values' in p.name.lower():
            file_type = "helm_values"
        elif 'templates' in str(p):
            file_type = "template"
        else:
            file_type = "yaml"
    elif suffix == '.md':
        file_type = "markdown"

    results = []
    for i, chunk_text in enumerate(chunks):
        chunk_id = _compute_chunk_id(rel_path, i, branch)
        results.append({
            "id": chunk_id,
            "text": chunk_text,
            "metadata": {
                "file_path": rel_path,
                "repo": repo_name,
                "branch": branch,
                "chunk_index": i,
                "file_type": file_type,
                "total_chunks": len(chunks),
            },
        })
    return results


def _write_json_chunks(json_store: Path, all_chunks: list[dict], touched: set[str] | None) -> None:
    """Replace affected files, including any obsolete trailing chunks."""
    json_store.parent.mkdir(parents=True, exist_ok=True)
    if touched is not None and json_store.exists():
        with json_store.open(encoding="utf-8") as f:
            prior = json.load(f)
        kept = [c for c in prior
                if _normalize_path_key(c["metadata"]["file_path"]) not in touched]
        all_chunks = kept + all_chunks

    pending = json_store.with_name(json_store.name + ".pending")
    with pending.open("w", encoding="utf-8") as f:
        json.dump(all_chunks, f, indent=1)
    pending.replace(json_store)


def _reconcile_chroma(mem: Path, name: str, touched: set[str],
                      chunks: list[dict], verbose: bool) -> None:
    """Compare against persisted vectors, not JSON (which may be chunks-only)."""
    try:
        import chromadb
        from ingest.fast_embed import active_stamp, embed_texts, get_chromadb_ef, use_client_model
    except ImportError:
        return

    from ingest.context_prefix import build_embed_text

    use_client_model(mem.name)
    contextual = _client_contextual(mem.name)
    stamp = active_stamp() + ("+ctx1" if contextual else "")
    paths = sorted(touched)
    existing = {}
    with _CHROMA_LOCK:
        client = chromadb.PersistentClient(path=str(mem / "vectors"))
        collection = client.get_or_create_collection(
            name=name, metadata={"hnsw:space": "cosine"}, embedding_function=get_chromadb_ef(),
        )
        for i in range(0, len(paths), _BATCH_SIZE):
            rows = collection.get(
                where={"file_path": {"$in": paths[i:i + _BATCH_SIZE]}}, include=["metadatas"],
            )
            existing.update(zip(rows["ids"], rows["metadatas"]))

    texts, changed, updates = [], [], []
    for chunk in chunks:
        text = build_embed_text(chunk) if contextual else chunk["text"]
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
        meta = dict(chunk["metadata"], content_hash=digest, embedding_model=stamp)
        old = existing.pop(chunk["id"], None) or {}
        if old.get("embedding_model") != stamp or old.get("content_hash") != digest:
            texts.append(text)
            changed.append((chunk, meta))
        elif old != meta:
            updates.append((chunk["id"], meta))

    # Only Chroma access is serialized; different repositories can embed concurrently.
    embeddings = embed_texts(texts, verbose=verbose) if texts else []
    obsolete = list(existing)
    with _CHROMA_LOCK:
        for i in range(0, len(changed), _BATCH_SIZE):
            batch = changed[i:i + _BATCH_SIZE]
            collection.upsert(
                ids=[c["id"] for c, _ in batch],
                documents=[c["text"] for c, _ in batch],
                metadatas=[meta for _, meta in batch],
                embeddings=embeddings[i:i + _BATCH_SIZE],
            )
        for i in range(0, len(updates), _BATCH_SIZE):
            batch = updates[i:i + _BATCH_SIZE]
            collection.update(ids=[cid for cid, _ in batch], metadatas=[m for _, m in batch])
        for i in range(0, len(obsolete), _BATCH_SIZE):
            collection.delete(ids=obsolete[i:i + _BATCH_SIZE])


def _normalize_path_key(path: str) -> str:
    """Normalize a file path key to forward slashes for consistent state lookups."""
    return path.replace("\\", "/")


def _embed_state_path(mem: Path, collection_name: str) -> Path:
    """Return the path to the embed state checkpoint file."""
    return mem / f"embed_state_{collection_name}.json"


def _load_embed_state(mem: Path, collection_name: str) -> dict:
    """Load the mtime checkpoint for a collection. {rel_path: mtime_epoch}.

    All keys are normalized to forward slashes on load so that lookups
    from embed_repo (which also normalizes) always match, regardless of
    how the state was originally saved.
    """
    raw: dict = {}
    state_file = _embed_state_path(mem, collection_name)
    if state_file.exists():
        try:
            raw = json.loads(state_file.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            pass
    else:
        # Fall back to legacy location (vectors/.name.state.json)
        legacy = mem / "vectors" / f".{collection_name}.state.json"
        if legacy.exists():
            try:
                raw = json.loads(legacy.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                pass
    # Normalize all keys to forward slashes
    return {_normalize_path_key(k): v for k, v in raw.items()}


def _save_embed_state(mem: Path, collection_name: str, state: dict):
    """Persist the mtime checkpoint for a collection.

    Keys are normalized to forward slashes before writing.
    """
    normalized = {_normalize_path_key(k): v for k, v in state.items()}
    state_file = _embed_state_path(mem, collection_name)
    state_file.parent.mkdir(parents=True, exist_ok=True)
    state_file.write_text(json.dumps(normalized, indent=1), encoding="utf-8")


def bootstrap_embed_state(client_name: str, branch: str = "main") -> dict:
    """
    Creates embed state checkpoint from currently indexed ChromaDB data.
    This seeds the baseline so future syncs only embed changed files.

    Called once after a full-sync to establish the mtime checkpoint.
    After this, make sync only re-embeds files whose mtime changed.

    Returns:
        dict mapping collection_name to file_count.
    """
    mem = Path(__file__).resolve().parent.parent / "memory" / client_name
    vectors_dir = mem / "vectors"
    if not vectors_dir.exists():
        return {}

    try:
        import chromadb
    except ImportError:
        print("  ERROR: chromadb not installed", file=sys.stderr)
        return {}

    client = chromadb.PersistentClient(path=str(vectors_dir))
    summary = {}

    for col in client.list_collections():
        name = col.name
        # Only process collections matching this branch (or all if branch="*")
        if branch != "*" and not name.endswith(f"_{branch}"):
            continue

        results = col.get(include=["metadatas"])
        metadatas = results.get("metadatas", [])
        if not metadatas:
            continue

        # Build {file_path: mtime} from metadata; use chunk_index==0 to
        # deduplicate (one entry per file, not per chunk).
        state: dict[str, int] = {}
        for meta in metadatas:
            fp = meta.get("file_path", "")
            if not fp:
                continue
            fp = _normalize_path_key(fp)
            if fp not in state:
                # No mtime stored in ChromaDB metadata — use current epoch as
                # the baseline.  This means the *next* sync will skip these
                # files unless they are modified after this bootstrap point.
                state[fp] = int(time.time())

        _save_embed_state(mem, name, state)
        summary[name] = len(state)

    return summary


def _client_contextual(client_name: str) -> bool:
    """Read a client's contextual_embeddings flag from repos.yaml (default False)."""
    try:
        import yaml
        from pathlib import Path
        root = Path(__file__).resolve().parent.parent
        with open(root / "clients" / client_name / "repos.yaml", encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
        return bool(data.get("contextual_embeddings", False))
    except Exception:
        return False


def embed_repo(
    repo_path: str,
    memory_dir: str,
    branch: str = "default",
    collection_name: Optional[str] = None,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    file_extensions: Optional[set] = None,
    verbose: bool = False,
    skip_embed: bool = False,
    scrub_secrets: bool = True,
    changed_files: list[str] | None = None,
    replace_snapshot: bool = False,
    stage_delta: bool = False,
) -> dict:
    """
    Embed all relevant files from a repository into ChromaDB.

    Without an explicit file list, use the collection's mtime checkpoint.

    Args:
        repo_path: Absolute path to the repo.
        memory_dir: Directory for the ChromaDB persistent storage.
        branch: Branch being indexed.
        collection_name: ChromaDB collection name. Defaults to repo name.
        chunk_size: Characters per chunk.
        file_extensions: Set of file extensions to include. Defaults to common ones.
        skip_embed: When True, write JSON chunk files and embed state only --
            no ChromaDB writes, no embedding model. Use this to regenerate
            chunk JSONs cheaply and let populate_chromadb.py (branch-delta)
            handle the embedding.
        scrub_secrets: Redact secret values from chunk text before indexing
            (default True). Per-client opt-out via ``scrub_secrets: false``
            in repos.yaml; global opt-out via HIVEMIND_SCRUB_SECRETS=0.
        changed_files: Repo-relative paths to reconcile, including deleted files.
            An explicit list bypasses mtimes and avoids a repository walk.
        replace_snapshot: In chunks-only mode, replace the entire JSON snapshot
            and checkpoint with the selected files, even for an empty list.
        stage_delta: Write a chunks-only snapshot to .delta for overlay hydration
            without changing the published JSON or checkpoint.

    Returns:
        dict with keys: chunk_count, file_count, collection_name, skipped_files
    """
    if os.environ.get("HIVEMIND_SCRUB_SECRETS", "").lower() in ("0", "false", "no"):
        scrub_secrets = False

    repo = Path(repo_path)
    mem = Path(memory_dir)

    if file_extensions is None:
        file_extensions = {'.tf', '.yaml', '.yml', '.md', '.json', '.hcl', '.tfvars'}

    if collection_name is None:
        collection_name = repo.name
    if stage_delta and not skip_embed:
        raise ValueError("stage_delta requires skip_embed=True")
    snapshot = skip_embed and (replace_snapshot or stage_delta)
    if changed_files == [] and not snapshot:
        return {"chunk_count": 0, "file_count": 0, "collection_name": collection_name,
                "skipped_files": 0}
    if not repo.is_dir():
        raise NotADirectoryError(repo)

    # Skip binary/irrelevant extensions
    skip_extensions = {
        '.jar', '.class', '.png', '.jpg', '.gif', '.zip', '.tar',
        '.gz', '.exe', '.dll', '.bin', '.pyc', '.lock',
    }

    embed_state = {} if snapshot else _load_embed_state(mem, collection_name)
    touched: set[str] = set()
    unseen: set[str] = set()
    root = repo.resolve()
    if changed_files is None:
        candidates = repo.rglob("*")
        unseen = {path for path in embed_state if Path(path).suffix.lower() in file_extensions}
    else:
        paths = [Path(_normalize_path_key(path)) for path in dict.fromkeys(changed_files)]
        if any(p.anchor or ".." in p.parts for p in paths):
            raise ValueError("changed_files must contain repository-relative paths")
        candidates = (repo / path for path in paths)

    all_chunks = []
    file_count = 0
    skipped_files = 0

    for file_path in candidates:
        if file_path.suffix.lower() in skip_extensions:
            continue
        if file_path.suffix.lower() not in file_extensions:
            continue
        # Skip .git directory
        if '.git' in file_path.parts:
            continue

        rel_path = file_path.relative_to(repo).as_posix()
        unseen.discard(rel_path)
        if rel_path in touched:
            continue
        if not file_path.is_file():
            if changed_files is not None or rel_path in embed_state:
                touched.add(rel_path)
            continue

        current_mtime = int(file_path.stat().st_mtime)
        prev_mtime = embed_state.get(rel_path)
        if changed_files is None and prev_mtime is not None and prev_mtime >= current_mtime:
            skipped_files += 1
            continue

        touched.add(rel_path)
        if not file_path.resolve().is_relative_to(root):
            continue
        chunks = _file_to_chunks(str(file_path), str(repo), branch, chunk_size,
                                 scrub_secrets=scrub_secrets)
        if chunks:
            all_chunks.extend(chunks)
            file_count += 1
            embed_state[rel_path] = current_mtime
            if verbose and file_count % 50 == 0:
                print(f"             {file_count} files chunked ({len(all_chunks)} chunks)...", flush=True)

    if verbose:
        if skipped_files:
            print(f"             {skipped_files} unchanged files skipped", flush=True)
        print(f"             {file_count} files -> {len(all_chunks)} chunks to embed", flush=True)

    touched.update(unseen)
    for path in touched.difference(c["metadata"]["file_path"] for c in all_chunks):
        embed_state.pop(path, None)
    if touched and not skip_embed:
        _reconcile_chroma(mem, collection_name, touched, all_chunks, verbose)
    if touched or snapshot:
        suffix = "delta" if stage_delta else "json"
        _write_json_chunks(mem / "vectors" / f"{collection_name}.{suffix}", all_chunks,
                           None if snapshot else touched)

    # Persist mtime state so next run skips unchanged files
    if not stage_delta:
        _save_embed_state(mem, collection_name, embed_state)

    return {
        "chunk_count": len(all_chunks),
        "file_count": file_count,
        "skipped_files": skipped_files,
        "collection_name": collection_name,
        **({"skip_embed": True} if skip_embed else {}),
    }
