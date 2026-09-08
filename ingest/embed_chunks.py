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
from typing import Optional


# Default chunk settings
DEFAULT_CHUNK_SIZE = 500  # characters
DEFAULT_CHUNK_OVERLAP = 50  # characters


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
    except (UnicodeDecodeError, OSError):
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


def _write_json_chunks(mem: Path, collection_name: str, all_chunks: list[dict]):
    """Write chunks to JSON file for fallback search."""
    json_store = mem / "vectors" / f"{collection_name}.json"
    json_store.parent.mkdir(parents=True, exist_ok=True)

    existing = {}
    if json_store.exists():
        try:
            with open(json_store, 'r', encoding='utf-8') as f:
                existing_list = json.load(f)
                existing = {c["id"]: c for c in existing_list}
        except (json.JSONDecodeError, OSError):
            existing = {}

    for chunk in all_chunks:
        existing[chunk["id"]] = chunk

    with open(json_store, 'w', encoding='utf-8') as f:
        json.dump(list(existing.values()), f, indent=1)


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
    if not raw:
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
) -> dict:
    """
    Embed all relevant files from a repository into ChromaDB.

    Incremental: skips files whose mtime hasn't changed since last run.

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

    Returns:
        dict with keys: chunk_count, file_count, collection_name, skipped_files
    """
    if os.environ.get("HIVEMIND_SCRUB_SECRETS", "").lower() in ("0", "false", "no"):
        scrub_secrets = False

    repo = Path(repo_path)
    mem = Path(memory_dir)
    mem.mkdir(parents=True, exist_ok=True)

    if file_extensions is None:
        file_extensions = {'.tf', '.yaml', '.yml', '.md', '.json', '.hcl', '.tfvars'}

    if collection_name is None:
        collection_name = repo.name

    # Skip binary/irrelevant extensions
    skip_extensions = {
        '.jar', '.class', '.png', '.jpg', '.gif', '.zip', '.tar',
        '.gz', '.exe', '.dll', '.bin', '.pyc', '.lock',
    }

    # Load mtime checkpoint for incremental embedding
    embed_state = _load_embed_state(mem, collection_name)

    all_chunks = []
    file_count = 0
    skipped_files = 0

    for file_path in repo.rglob("*"):
        if not file_path.is_file():
            continue
        if file_path.suffix.lower() in skip_extensions:
            continue
        if file_path.suffix.lower() not in file_extensions:
            continue
        # Skip .git directory
        if '.git' in file_path.parts:
            continue

        # Incremental: skip files whose mtime hasn't changed
        try:
            rel_path = _normalize_path_key(str(file_path.relative_to(repo)))
        except ValueError:
            rel_path = _normalize_path_key(str(file_path))

        current_mtime = int(file_path.stat().st_mtime)
        prev_mtime = embed_state.get(rel_path)
        if prev_mtime is not None and prev_mtime >= current_mtime:
            skipped_files += 1
            continue

        chunks = _file_to_chunks(str(file_path), str(repo), branch, chunk_size,
                                 scrub_secrets=scrub_secrets)
        if chunks:
            all_chunks.extend(chunks)
            file_count += 1
            # Record mtime for this file (will be persisted at end)
            embed_state[rel_path] = current_mtime
            if verbose and file_count % 50 == 0:
                print(f"             {file_count} files chunked ({len(all_chunks)} chunks)...", flush=True)

    if verbose:
        if skipped_files:
            print(f"             {skipped_files} unchanged files skipped", flush=True)
        print(f"             {file_count} files -> {len(all_chunks)} chunks to embed", flush=True)

    if not all_chunks:
        # Still save state so skipped files stay cached
        _save_embed_state(mem, collection_name, embed_state)
        return {"chunk_count": 0, "file_count": 0, "collection_name": collection_name,
                "skipped_files": skipped_files}

    if skip_embed:
        # Chunks-only mode: JSON + state, no ChromaDB / model work
        _write_json_chunks(mem, collection_name, all_chunks)
        _save_embed_state(mem, collection_name, embed_state)
        return {
            "chunk_count": len(all_chunks),
            "file_count": file_count,
            "skipped_files": skipped_files,
            "collection_name": collection_name,
            "skip_embed": True,
        }

    # Try to use ChromaDB for vector storage
    try:
        import chromadb
        from ingest.fast_embed import embed_texts, get_chromadb_ef, use_client_model, active_stamp

        # Route to THIS client's embedding model (repos.yaml embedding_model)
        # before embedding, so an incremental sync writes vectors in the same
        # space/dimension the collection was built with.  Without this, a client
        # on a non-default model (e.g. Gemma, 768-dim) would get 384-dim MiniLM
        # vectors written into it -- a hard dimension-mismatch failure.
        client_name = mem.name
        use_client_model(client_name)

        # Match populate's contextual setting so incremental chunks embed in the
        # same space and carry the same stamp as the client's full re-embed.
        contextual = _client_contextual(client_name)
        stamp = active_stamp() + ("+ctx1" if contextual else "")

        def _embed_text(chunk):
            if not contextual:
                return chunk["text"]
            try:
                from ingest.context_prefix import build_embed_text
                return build_embed_text(chunk)
            except Exception:
                return chunk["text"]

        ef = get_chromadb_ef()
        client = chromadb.PersistentClient(path=str(mem / "vectors"))

        all_texts = [_embed_text(c) for c in all_chunks]

        # Pre-compute all embeddings (runs in seconds, not minutes)
        if verbose:
            print(f"             Computing embeddings for {len(all_texts)} chunks ({stamp})...", flush=True)
        all_embeddings = embed_texts(all_texts, verbose=verbose)

        collection = client.get_or_create_collection(
            name=collection_name,
            metadata={"hnsw:space": "cosine"},
            embedding_function=ef,
        )

        # Upsert with pre-computed embeddings.  Stamp each chunk with the model
        # so query routing and populate's delta see the right embedding space.
        batch_size = 500
        total_batches = (len(all_chunks) + batch_size - 1) // batch_size
        for batch_num, i in enumerate(range(0, len(all_chunks), batch_size), 1):
            batch = all_chunks[i:i + batch_size]
            batch_embeds = all_embeddings[i:i + batch_size]
            metas = []
            for c in batch:
                m = dict(c.get("metadata") or {})
                m["embedding_model"] = stamp
                metas.append(m)
            collection.upsert(
                ids=[c["id"] for c in batch],
                documents=[c["text"] for c in batch],
                metadatas=metas,
                embeddings=batch_embeds,
            )
            if verbose:
                print(f"             Upserted batch {batch_num}/{total_batches} ({min(i + batch_size, len(all_chunks))}/{len(all_chunks)} chunks)", flush=True)

        # Also write JSON for fallback / non-ChromaDB queries
        _write_json_chunks(mem, collection_name, all_chunks)

    except ImportError:
        # Fallback: store as JSON for basic search
        _write_json_chunks(mem, collection_name, all_chunks)

    # Persist mtime state so next run skips unchanged files
    _save_embed_state(mem, collection_name, embed_state)

    return {
        "chunk_count": len(all_chunks),
        "file_count": file_count,
        "skipped_files": skipped_files,
        "collection_name": collection_name,
    }
