"""Offline release selection, staging and overlay publication."""

import json
from pathlib import Path
import shutil
import subprocess
import sys
from types import SimpleNamespace
from typing import Iterator
from uuid import uuid4

import pytest

from ingest import fast_embed
from ingest.embed_chunks import _compute_chunk_id
from ingest.overlay_manifest import load_manifest
from ingest.release_delta import release_delta
from scripts import populate_chromadb as pop


def test_local_tree_diff(monkeypatch: pytest.MonkeyPatch) -> None:
    def diff(args: list[str], **kwargs: object) -> SimpleNamespace:
        assert "--no-renames" in args and "-z" in args
        assert args[-3:] == ["before^{tree}", "after^{tree}", "--"]
        return SimpleNamespace(stdout=b"old name\0new name\0src\\changed\nfile\0")

    monkeypatch.setattr(subprocess, "run", diff)
    assert release_delta(Path("."), "before", "after") == [
        "new name", "old name", "src/changed\nfile",
    ]
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: SimpleNamespace(stdout=b""))
    assert release_delta(Path("."), "before", "after") == []
    assert release_delta(Path("."), "--bad", "after") is None

    def unavailable(*args: object, **kwargs: object) -> None:
        raise subprocess.CalledProcessError(128, "git")

    monkeypatch.setattr(subprocess, "run", unavailable)
    assert release_delta(Path("."), "before", "missing") is None


def _chunk(path: str, branch: str, text: str) -> dict:
    return {
        "id": _compute_chunk_id(path, 0, branch), "text": text,
        "metadata": {"file_path": path, "chunk_index": 0, "branch": branch},
    }


class _Collection:
    def __init__(self) -> None:
        self.rows: dict[str, tuple[str, dict]] = {}

    def count(self) -> int:
        return len(self.rows)

    def get(self, limit: int = 100, offset: int = 0, **kwargs: object) -> dict:
        ids = list(self.rows)[offset:offset + limit]
        return {
            "ids": ids, "metadatas": [self.rows[i][1] for i in ids],
            "documents": [self.rows[i][0] for i in ids], "embeddings": [[1.] for _ in ids],
        }

    def upsert(self, ids: list[str], documents: list[str], metadatas: list[dict],
               **kwargs: object) -> None:
        self.rows.update(zip(ids, zip(documents, metadatas)))


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[Path, dict[str, _Collection]]]:
    root = Path.cwd() / f".release-test-{uuid4().hex}"
    vectors = root / "memory" / "sample" / "vectors"
    vectors.mkdir(parents=True)
    cols = {"demo_base": _Collection()}
    db = SimpleNamespace(
        get_collection=cols.__getitem__, delete_collection=cols.pop,
        get_or_create_collection=lambda name, **kw: cols.setdefault(name, _Collection()),
    )
    monkeypatch.setitem(sys.modules, "chromadb", SimpleNamespace(PersistentClient=lambda **kw: db))
    monkeypatch.setattr(pop, "active_stamp", lambda: "sample-model")
    monkeypatch.setattr(pop, "use_client_model", lambda *a: "sample")
    monkeypatch.setattr(pop, "_client_contextual", lambda *a: False)
    monkeypatch.setattr(pop, "_client_dedup_branches", lambda *a: True)
    monkeypatch.setattr(pop, "_wait_for_memory", lambda *a: None)
    monkeypatch.setattr(pop, "_build_collection_info", lambda *a: {
        "demo_new": {"branch": "new", "is_default": False, "default_collection": "demo_base"},
    })
    monkeypatch.setattr(fast_embed, "get_chromadb_ef", lambda: None)
    monkeypatch.setitem(sys.modules, "ingest.bm25_fts", SimpleNamespace(refresh_index=lambda *a, **kw: None))
    chunks = [_chunk("keep", "base", "shared"), _chunk("remove", "base", "gone")]
    (vectors / "demo_base.json").write_text(json.dumps(chunks), encoding="utf-8")
    for c in chunks:
        cols["demo_base"].rows[c["id"]] = c["text"], pop._stamped_metadata(c)
    try:
        yield vectors, cols
    finally:
        shutil.rmtree(root)


def _publish(vectors: Path, paths: list[str], staged: list[dict], token: str) -> dict:
    (vectors / "demo_new.delta").write_text(json.dumps(staged), encoding="utf-8")
    return pop.populate(
        "sample", 10, 0, 100, collections=["demo_new"], project_root=vectors.parents[2],
        delta_files_by_collection={"demo_new": (paths, token)},
    )


def test_identical_and_changed_release(store: tuple[Path, dict]) -> None:
    vectors, cols = store
    token = pop.prepare_release("sample", "demo_base", vectors.parents[2])
    assert token
    result = _publish(vectors, [], [], token)
    assert result["collections_done"] == 1 and result["total_embedded"] == 0
    assert cols["demo_new"].count() == 0
    assert load_manifest(vectors, "demo_new")["shadowed_files"] == []
    final = vectors / "demo_new.json"
    assert json.loads(final.read_bytes()) == [
        _chunk("keep", "new", "shared"), _chunk("remove", "new", "gone"),
    ]
    for text in ("first", "second"):
        added = _chunk("added", "new", text)
        result = _publish(vectors, ["remove", "added"], [added], token)
        assert result["total_embedded"] == 1
        assert cols["demo_new"].rows[added["id"]][0] == text
        assert json.loads(final.read_bytes()) == [_chunk("keep", "new", "shared"), added]
        assert load_manifest(vectors, "demo_new")["shadowed_files"] == ["added", "remove"]


@pytest.mark.parametrize("drift", ["missing", "model", "hash", "snapshot"])
def test_unusable_base_fails_closed(store: tuple[Path, dict], drift: str) -> None:
    vectors, cols = store
    root = vectors.parents[2]
    token = pop.prepare_release("sample", "demo_base", root)
    assert token
    if drift == "missing":
        del cols["demo_base"]
    elif drift == "snapshot":
        (vectors / "demo_base.json").write_text("[]", encoding="utf-8")
    else:
        last = list(cols["demo_base"].rows.values())[-1][1]
        last["embedding_model" if drift == "model" else "content_hash"] = "bad"
    assert pop.prepare_release("sample", "demo_base", root) is None
    assert _publish(vectors, [], [], token)["collections_failed"] == 1
    assert not (vectors / "demo_new.json").exists()
    assert "demo_new" not in cols
    assert [name for name, _ in pop._load_json_files(vectors)] == ["demo_base"]
