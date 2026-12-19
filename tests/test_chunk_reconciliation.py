"""Exercise incremental writes without a persistent database or model."""

import hashlib
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from ingest import embed_chunks as chunks
from ingest.context_prefix import build_embed_text


class Collection:
    def __init__(self) -> None:
        self.rows: dict[str, dict] = {}
        self.embedded: list[str] = []

    def get(self, where: dict, include: list[str]) -> dict:
        assert chunks._CHROMA_LOCK.locked()
        paths = where["file_path"]["$in"]
        ids = [i for i, m in self.rows.items() if m["file_path"] in paths]
        return {"ids": ids, "metadatas": [self.rows[i] for i in ids]}

    def upsert(self, ids: list[str], metadatas: list[dict], documents: list[str],
               embeddings: list[list[float]]) -> None:
        assert len(documents) == len(embeddings) == len(ids)
        self.update(ids, metadatas)

    def update(self, ids: list[str], metadatas: list[dict]) -> None:
        assert chunks._CHROMA_LOCK.locked()
        self.rows.update(zip(ids, metadatas, strict=True))

    def delete(self, ids: list[str]) -> None:
        assert chunks._CHROMA_LOCK.locked()
        for cid in ids:
            del self.rows[cid]

    def embed(self, texts: list[str], verbose: bool) -> list[list[float]]:
        assert not chunks._CHROMA_LOCK.locked()
        self.embedded.extend(texts)
        return [[0.5] for _ in texts]


@pytest.fixture
def db(monkeypatch: pytest.MonkeyPatch) -> Collection:
    collection = Collection()
    client = SimpleNamespace(get_or_create_collection=Mock(return_value=collection))
    monkeypatch.setitem(sys.modules, "chromadb", SimpleNamespace(PersistentClient=Mock(return_value=client)))
    monkeypatch.setitem(sys.modules, "ingest.fast_embed", SimpleNamespace(
        active_stamp=lambda: "test-model", use_client_model=Mock(),
        get_chromadb_ef=Mock(), embed_texts=collection.embed,
    ))
    monkeypatch.setattr(chunks, "_client_contextual", lambda _: False)
    return collection


def test_selective_reconciliation(tmp_path: Path, db: Collection) -> None:
    repo, mem = tmp_path / "repo", tmp_path / "mem"
    (repo / "sub").mkdir(parents=True)
    source = repo / "sub" / "sample.md"
    source.write_text("a" * 820)
    (repo / "other.md").write_text("other")
    chunks.embed_repo(str(repo), str(mem))
    store = mem / "vectors" / "repo.json"
    assert len(db.rows) == 3
    db.embedded.clear()

    source.write_text("a" * 500)
    os.utime(source, (100, 100))
    (repo / "other.md").unlink()
    chunks.embed_repo(str(repo), str(mem), changed_files=[r"sub\sample.md", "sub/sample.md"])
    assert db.embedded == []
    assert len(db.rows) == 2
    assert all(m["total_chunks"] == 1 for m in db.rows.values())
    assert {c["text"] for c in json.loads(store.read_text())} == {"other", "a" * 500}

    source.unlink()
    chunks.embed_repo(str(repo), str(mem), changed_files=["sub/sample.md"])
    assert db.embedded == []
    assert [m["file_path"] for m in db.rows.values()] == ["other.md"]
    assert [c["text"] for c in json.loads(store.read_text())] == ["other"]
    assert set(chunks._load_embed_state(mem, "repo")) == {"other.md"}

    chunks.embed_repo(str(repo), str(mem))
    assert db.rows == {}
    assert json.loads(store.read_text()) == []


def test_context_hash_and_timestamp_changes(tmp_path: Path, db: Collection,
                                            monkeypatch: pytest.MonkeyPatch) -> None:
    repo, mem = tmp_path / "repo", tmp_path / "mem"
    repo.mkdir()
    source = repo / "sample.md"
    source.write_text("plain")
    monkeypatch.setattr(chunks, "_client_contextual", lambda _: True)
    chunks.embed_repo(str(repo), str(mem))
    chunk, = json.loads((mem / "vectors" / "repo.json").read_text())
    assert chunk["text"] == "plain"
    embedded = build_embed_text(chunk)
    assert db.embedded == [embedded]
    meta = db.rows[chunk["id"]]
    assert meta["content_hash"] == hashlib.sha256(embedded.encode()).hexdigest()
    assert meta["embedding_model"] == "test-model+ctx1"

    future = int(source.stat().st_mtime) + 100
    os.utime(source, (future, future))
    chunks.embed_repo(str(repo), str(mem))
    assert db.embedded == [embedded]
    assert chunks._load_embed_state(mem, "repo")["sample.md"] == future

    source.write_text("edited")
    chunks.embed_repo(str(repo), str(mem), changed_files=["sample.md"])
    assert len(db.embedded) == 2
    assert db.embedded[-1].endswith("edited")
    monkeypatch.setattr(chunks, "_client_contextual", lambda _: False)
    chunks.embed_repo(str(repo), str(mem), changed_files=["sample.md"])
    assert db.embedded[-1] == "edited"
    assert db.rows[chunk["id"]]["embedding_model"] == "test-model"


def test_only_edit_affected_chunk_then_empty_file(tmp_path: Path, db: Collection) -> None:
    repo, mem = tmp_path / "repo", tmp_path / "mem"
    repo.mkdir()
    source = repo / "sample.md"
    source.write_text("a" * 600)
    chunks.embed_repo(str(repo), str(mem))
    db.embedded.clear()
    source.write_text("a" * 599 + "b")
    chunks.embed_repo(str(repo), str(mem), changed_files=["sample.md"])
    assert db.embedded == ["a" * 149 + "b"]
    source.write_text("")
    chunks.embed_repo(str(repo), str(mem), changed_files=["sample.md"])
    assert not db.rows
    assert json.loads((mem / "vectors" / "repo.json").read_text()) == []


@pytest.mark.parametrize("stage_delta", [True, False])
def test_chunks_only_snapshot(tmp_path: Path, stage_delta: bool) -> None:
    repo, mem = tmp_path / "repo", tmp_path / "mem"
    repo.mkdir()
    source = repo / "sample.md"
    source.write_text("old")
    (repo / "other.md").write_text("other")
    chunks.embed_repo(str(repo), str(mem), skip_embed=True)
    store = mem / "vectors" / "repo.json"
    prior = store.read_bytes()
    checkpoint = chunks._load_embed_state(mem, "repo")
    source.write_text("new")
    os.utime(source, (100, 100))
    target = store.with_suffix(".delta") if stage_delta else store
    for files, expected in [(["sample.md"], ["new"]), ([], [])]:
        chunks.embed_repo(str(repo), str(mem), skip_embed=True, changed_files=files,
                          replace_snapshot=True, stage_delta=stage_delta)
        assert [c["text"] for c in json.loads(target.read_text())] == expected
        if stage_delta:
            assert store.read_bytes() == prior
            assert chunks._load_embed_state(mem, "repo") == checkpoint
        else:
            assert list(chunks._load_embed_state(mem, "repo")) == files


def test_empty_selection_and_outside_paths(tmp_path: Path) -> None:
    mem = tmp_path / "mem"
    result = chunks.embed_repo(str(tmp_path), str(mem), changed_files=[])
    assert result["chunk_count"] == 0
    with pytest.raises(ValueError):
        chunks.embed_repo(str(tmp_path), str(mem), changed_files=["../outside.md"])
    assert not mem.exists()
