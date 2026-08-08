"""Tests for branch-delta embedding in scripts/populate_chromadb.py.

ChromaDB is fully mocked -- no real embedding model is loaded.
"""

import hashlib
import sys
import time
import types
from pathlib import Path

import pytest

from scripts.populate_chromadb import (
    _acquire_lock,
    _build_collection_info,
    _build_hash_id_map,
    _chunk_content_hash,
    _lock_path,
    _order_default_first,
    _release_lock,
    populate,
)
from ingest.fast_embed import EMBEDDING_MODEL_NAME


# ---------------------------------------------------------------------------
# Fake ChromaDB
# ---------------------------------------------------------------------------


def _fake_embedding(text: str) -> list[float]:
    """Deterministic pseudo-embedding derived from the text."""
    h = int(hashlib.sha256(text.encode("utf-8")).hexdigest()[:8], 16)
    return [float(h % 1000), float(h % 97)]


class FakeCollection:
    def __init__(self, name):
        self.name = name
        self.store = {}  # id -> {"document", "metadata", "embedding", "inferred"}
        self.upsert_calls = []

    def count(self):
        return len(self.store)

    def upsert(self, ids, documents=None, metadatas=None, embeddings=None):
        self.upsert_calls.append({"ids": list(ids), "embeddings": embeddings})
        for i, cid in enumerate(ids):
            if embeddings is not None:
                emb = embeddings[i]
                inferred = False
            else:
                # Simulate the embedding function running model inference
                emb = _fake_embedding(documents[i])
                inferred = True
            self.store[cid] = {
                "document": documents[i],
                "metadata": metadatas[i],
                "embedding": emb,
                "inferred": inferred,
            }

    def get(self, ids=None, limit=None, offset=0, include=None):
        include = include or []
        if ids is not None:
            keys = [k for k in ids if k in self.store]
        else:
            all_keys = list(self.store.keys())
            keys = all_keys[offset:offset + limit] if limit else all_keys[offset:]
        out = {"ids": keys}
        if "metadatas" in include:
            out["metadatas"] = [self.store[k]["metadata"] for k in keys]
        if "embeddings" in include:
            out["embeddings"] = [self.store[k]["embedding"] for k in keys]
        if "documents" in include:
            out["documents"] = [self.store[k]["document"] for k in keys]
        return out


class FakeDB:
    def __init__(self):
        self.collections = {}

    def get_collection(self, name):
        if name not in self.collections:
            raise ValueError(f"Collection {name} does not exist")
        return self.collections[name]

    def get_or_create_collection(self, name, metadata=None, embedding_function=None):
        return self.collections.setdefault(name, FakeCollection(name))

    def list_collections(self):
        return list(self.collections.values())


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


REPOS_YAML = """\
client_name: testclient
shared_branches:
  - main
  - release_1
repos:
  - name: repoA
    path: "C:\\\\fake\\\\repoA"
    default_branch: main
default_branch: main
"""


def _chunk(cid, text, repo, branch, idx=0):
    return {
        "id": cid,
        "text": text,
        "metadata": {
            "file_path": f"{repo}/file_{idx}.yaml",
            "repo": repo,
            "branch": branch,
            "chunk_index": idx,
        },
    }


def _write_chunks(vectors_dir: Path, collection_name: str, chunks: list[dict]):
    import json
    vectors_dir.mkdir(parents=True, exist_ok=True)
    (vectors_dir / f"{collection_name}.json").write_text(
        json.dumps(chunks), encoding="utf-8"
    )


@pytest.fixture
def project(tmp_path, monkeypatch):
    """Temp project tree with a testclient config, fake chromadb, no sleeps."""
    client_dir = tmp_path / "clients" / "testclient"
    client_dir.mkdir(parents=True)
    (client_dir / "repos.yaml").write_text(REPOS_YAML, encoding="utf-8")
    vectors_dir = tmp_path / "memory" / "testclient" / "vectors"
    vectors_dir.mkdir(parents=True)

    fake_db = FakeDB()
    fake_chromadb = types.ModuleType("chromadb")
    fake_chromadb.PersistentClient = lambda path: fake_db
    monkeypatch.setitem(sys.modules, "chromadb", fake_chromadb)

    import ingest.fast_embed as fast_embed
    monkeypatch.setattr(fast_embed, "get_chromadb_ef", lambda: None)

    import scripts.populate_chromadb as pc
    monkeypatch.setattr(pc, "_get_memory_percent", lambda: 10.0)
    monkeypatch.setattr(time, "sleep", lambda s: None)

    return {"root": tmp_path, "db": fake_db, "vectors": vectors_dir}


def _run_populate(project, **kwargs):
    defaults = dict(
        client="testclient",
        batch_size=2,
        sleep_secs=0,
        max_mem_pct=100.0,
        project_root=project["root"],
    )
    defaults.update(kwargs)
    return populate(**defaults)


# ---------------------------------------------------------------------------
# 1. Collection info + ordering (resolve_default_branch integration)
# ---------------------------------------------------------------------------


class TestCollectionInfoAndOrdering:

    def test_per_repo_default_branch_honored(self, tmp_path):
        """A repo with default_branch develop maps its branches to settings_develop."""
        client_dir = tmp_path / "clients" / "c1"
        client_dir.mkdir(parents=True)
        (client_dir / "repos.yaml").write_text(
            "client_name: c1\n"
            "shared_branches:\n"
            "  - main\n"
            "  - release_1\n"
            "repos:\n"
            "  - name: settings\n"
            "    default_branch: develop\n"
            "default_branch: main\n",
            encoding="utf-8",
        )
        info = _build_collection_info("c1", tmp_path)
        assert info["settings_develop"]["is_default"] is True
        assert info["settings_release_1"]["is_default"] is False
        assert info["settings_release_1"]["default_collection"] == "settings_develop"

    def test_default_collection_ordered_first(self, tmp_path):
        """Default-branch collection sorts first even when alphabetically later."""
        client_dir = tmp_path / "clients" / "c2"
        client_dir.mkdir(parents=True)
        (client_dir / "repos.yaml").write_text(
            "client_name: c2\n"
            "repos:\n"
            "  - name: repoA\n"
            "    default_branch: main\n"
            "    branches:\n"
            "      - main\n"
            "      - aaa\n"
            "default_branch: main\n",
            encoding="utf-8",
        )
        info = _build_collection_info("c2", tmp_path)
        ordered = _order_default_first(
            [("repoA_aaa", []), ("repoA_main", [])], info
        )
        assert [name for name, _ in ordered] == ["repoA_main", "repoA_aaa"]

    def test_unknown_collections_sort_last(self):
        ordered = _order_default_first(
            [("zzz_unknown", []), ("repoA_main", [])],
            {"repoA_main": {"is_default": True, "default_collection": "repoA_main",
                            "repo": "repoA", "branch": "main"}},
        )
        assert ordered[0][0] == "repoA_main"

    def test_missing_config_returns_empty(self, tmp_path):
        assert _build_collection_info("nope", tmp_path) == {}


# ---------------------------------------------------------------------------
# 2. Content hashing + hash map
# ---------------------------------------------------------------------------


class TestHashing:

    def test_content_hash_is_sha256_of_text(self):
        assert _chunk_content_hash("hello") == hashlib.sha256(b"hello").hexdigest()

    def test_hash_map_streams_pages_and_first_wins(self):
        col = FakeCollection("src")
        for i in range(5):
            h = "dup" if i < 2 else f"h{i}"
            col.store[f"id{i}"] = {
                "document": f"t{i}", "metadata": {"content_hash": h},
                "embedding": [0.0], "inferred": False,
            }
        hash_map = _build_hash_id_map(col, page_size=2)
        assert hash_map["dup"] == "id0"
        assert set(hash_map) == {"dup", "h2", "h3", "h4"}

    def test_hash_map_skips_chunks_without_hash(self):
        col = FakeCollection("src")
        col.store["a"] = {"document": "x", "metadata": {}, "embedding": [0.0],
                          "inferred": False}
        assert _build_hash_id_map(col, page_size=2) == {}


# ---------------------------------------------------------------------------
# 3. Delta populate: hits copy, misses embed
# ---------------------------------------------------------------------------


class TestDeltaPopulate:

    def _seed_jsons(self, project):
        _write_chunks(project["vectors"], "repoA_main", [
            _chunk("m1", "alpha content", "repoA", "main", 0),
            _chunk("m2", "beta content", "repoA", "main", 1),
            _chunk("m3", "gamma content", "repoA", "main", 2),
        ])
        _write_chunks(project["vectors"], "repoA_release_1", [
            _chunk("r1", "alpha content", "repoA", "release_1", 0),
            _chunk("r2", "beta content", "repoA", "release_1", 1),
            _chunk("r3", "NEW release-only content", "repoA", "release_1", 2),
        ])

    def test_hits_copy_embeddings_misses_embed(self, project):
        self._seed_jsons(project)
        summary = _run_populate(project)

        assert summary["total_copied"] == 2
        # 3 from main (full) + 1 release miss
        assert summary["total_embedded"] == 4

        release = project["db"].collections["repoA_release_1"]
        main = project["db"].collections["repoA_main"]

        # Hits: embedding copied verbatim from source, no model inference
        assert release.store["r1"]["inferred"] is False
        assert release.store["r1"]["embedding"] == main.store["m1"]["embedding"]
        assert release.store["r2"]["embedding"] == main.store["m2"]["embedding"]
        # Miss: went through the (fake) embedding function
        assert release.store["r3"]["inferred"] is True

    def test_metadata_stamped_on_both_paths(self, project):
        self._seed_jsons(project)
        _run_populate(project)

        for col_name in ("repoA_main", "repoA_release_1"):
            for rec in project["db"].collections[col_name].store.values():
                meta = rec["metadata"]
                assert meta["content_hash"] == hashlib.sha256(
                    rec["document"].encode("utf-8")).hexdigest()
                assert meta["embedding_model"] == EMBEDDING_MODEL_NAME

    def test_model_stamp_mismatch_forces_reembed_of_stale_source(self, project, capsys):
        """A fully-populated collection stamped with a DIFFERENT model is no
        longer skipped: its embeddings live in another embedding space, so
        populate re-embeds it, and downstream branches may then delta-copy
        from the freshly re-embedded source."""
        self._seed_jsons(project)
        # Pre-populate the source collection with an OLD model stamp
        main = project["db"].get_or_create_collection("repoA_main")
        for cid, text in (("m1", "alpha content"), ("m2", "beta content"),
                          ("m3", "gamma content")):
            main.store[cid] = {
                "document": text,
                "metadata": {"content_hash": _chunk_content_hash(text),
                             "embedding_model": "old-model-v0"},
                "embedding": _fake_embedding(text),
                "inferred": True,
            }

        summary = _run_populate(project)
        out = capsys.readouterr().out

        # The stale stamp is detected both by the resumability check and by
        # the self-delta source check, forcing a full re-embed of main
        assert "model stamp mismatch" in out
        assert "re-embedding" in out
        main = project["db"].collections["repoA_main"]
        for rec in main.store.values():
            assert rec["metadata"]["embedding_model"] == EMBEDDING_MODEL_NAME

        # release_1 then copies its shared chunks from the RE-EMBEDDED main
        # (current stamp), so the copies are in the current embedding space
        assert summary["total_copied"] == 2
        assert summary["total_embedded"] == 4  # 3 main re-embed + 1 release miss
        release = project["db"].collections["repoA_release_1"]
        assert release.store["r1"]["embedding"] == main.store["m1"]["embedding"]
        assert release.store["r3"]["inferred"] is True

    def test_no_delta_flag_forces_full_embedding(self, project):
        self._seed_jsons(project)
        summary = _run_populate(project, delta=False)

        assert summary["total_copied"] == 0
        assert summary["total_embedded"] == 6
        release = project["db"].collections["repoA_release_1"]
        assert all(rec["inferred"] for rec in release.store.values())

    def test_missing_source_collection_falls_back(self, project, capsys):
        # Only the release JSON exists -- no main collection to copy from
        _write_chunks(project["vectors"], "repoA_release_1", [
            _chunk("r1", "alpha content", "repoA", "release_1", 0),
        ])
        summary = _run_populate(project)
        out = capsys.readouterr().out

        assert "not found -- full embedding" in out
        assert summary["total_copied"] == 0
        assert summary["total_embedded"] == 1

    def test_idempotent_rerun_skips_populated_collections(self, project):
        self._seed_jsons(project)
        _run_populate(project)
        sizes = {n: c.count() for n, c in project["db"].collections.items()}

        summary2 = _run_populate(project)

        assert summary2["collections_skipped"] == 2
        assert summary2["total_copied"] == 0
        assert {n: c.count() for n, c in project["db"].collections.items()} == sizes

    def test_default_branch_processed_before_release(self, project):
        """Delta hits on release prove the default collection was built first,
        even though JSON files load in alphabetical order."""
        # 'aaa' sorts before 'main' alphabetically
        client_dir = project["root"] / "clients" / "testclient"
        (client_dir / "repos.yaml").write_text(
            "client_name: testclient\n"
            "repos:\n"
            "  - name: repoA\n"
            "    default_branch: main\n"
            "    branches:\n"
            "      - main\n"
            "      - aaa\n"
            "default_branch: main\n",
            encoding="utf-8",
        )
        _write_chunks(project["vectors"], "repoA_aaa", [
            _chunk("a1", "shared content", "repoA", "aaa", 0),
        ])
        _write_chunks(project["vectors"], "repoA_main", [
            _chunk("m1", "shared content", "repoA", "main", 0),
        ])
        summary = _run_populate(project)
        assert summary["total_copied"] == 1


# ---------------------------------------------------------------------------
# 4. Self-delta: existing collections only embed new chunks
# ---------------------------------------------------------------------------


class TestSelfDelta:

    def _stamped_record(self, text):
        return {
            "document": text,
            "metadata": {"content_hash": hashlib.sha256(text.encode()).hexdigest(),
                         "embedding_model": EMBEDDING_MODEL_NAME},
            "embedding": _fake_embedding(text),
            "inferred": False,
        }

    def test_grown_default_collection_embeds_only_new_chunks(self, project):
        """A default collection whose JSON grew must NOT re-embed everything."""
        _write_chunks(project["vectors"], "repoA_main", [
            _chunk("m1", "alpha content", "repoA", "main", 0),
            _chunk("m2", "beta content", "repoA", "main", 1),
            _chunk("m3", "BRAND NEW content", "repoA", "main", 2),
        ])
        main = project["db"].get_or_create_collection("repoA_main")
        main.store["m1"] = self._stamped_record("alpha content")
        main.store["m2"] = self._stamped_record("beta content")

        summary = _run_populate(project)

        assert summary["total_present"] == 2
        assert summary["total_embedded"] == 1
        # The already-present chunks were never rewritten
        upserted_ids = [i for call in main.upsert_calls for i in call["ids"]]
        assert "m1" not in upserted_ids
        assert "m2" not in upserted_ids
        assert "m3" in upserted_ids

    def test_self_delta_changed_chunk_same_id_is_reembedded(self, project):
        """Same chunk id with different content (file edited) must re-embed."""
        _write_chunks(project["vectors"], "repoA_main", [
            _chunk("m1", "alpha content EDITED", "repoA", "main", 0),
            _chunk("m2", "beta content", "repoA", "main", 1),
        ])
        main = project["db"].get_or_create_collection("repoA_main")
        main.store["m1"] = self._stamped_record("alpha content")

        summary = _run_populate(project)

        assert summary["total_embedded"] == 2  # edited m1 + new m2
        assert main.store["m1"]["document"] == "alpha content EDITED"
        assert main.store["m1"]["inferred"] is True

    def test_self_delta_unstamped_collection_falls_back(self, project, capsys):
        """Legacy collections without model stamps fall back to full embed."""
        _write_chunks(project["vectors"], "repoA_main", [
            _chunk("m1", "alpha content", "repoA", "main", 0),
            _chunk("m2", "beta content", "repoA", "main", 1),
            _chunk("m3", "gamma content", "repoA", "main", 2),
        ])
        main = project["db"].get_or_create_collection("repoA_main")
        main.store["m1"] = {
            "document": "alpha content", "metadata": {},
            "embedding": _fake_embedding("alpha content"), "inferred": True,
        }

        summary = _run_populate(project)

        assert "model stamp mismatch" in capsys.readouterr().out
        assert summary["total_present"] == 0
        assert summary["total_embedded"] == 3

    def test_new_collection_still_fully_embedded(self, project):
        """Self-delta on an empty/new collection falls back to full embed."""
        _write_chunks(project["vectors"], "repoA_main", [
            _chunk("m1", "alpha content", "repoA", "main", 0),
        ])
        summary = _run_populate(project)
        assert summary["total_embedded"] == 1
        assert summary["total_present"] == 0
        assert summary["total_copied"] == 0


# ---------------------------------------------------------------------------
# 5. Resilience: transient source errors and broken collections
# ---------------------------------------------------------------------------


class FlakySourceCollection(FakeCollection):
    """Raises on get-by-ids (the embeddings copy read) N times, then works."""

    def __init__(self, name, fail_times):
        super().__init__(name)
        self.fail_times = fail_times

    def get(self, ids=None, **kwargs):
        if ids is not None and self.fail_times > 0:
            self.fail_times -= 1
            raise RuntimeError("Error creating hnsw segment reader: Nothing found on disk")
        return super().get(ids=ids, **kwargs)


class BrokenUpsertCollection(FakeCollection):
    def upsert(self, *args, **kwargs):
        raise RuntimeError("disk full")


class TestResilience:

    def _seed_source(self, project, cls=FakeCollection, **cls_kwargs):
        col = cls("repoA_main", **cls_kwargs)
        for cid, text in (("m1", "alpha content"), ("m2", "beta content"),
                          ("m3", "gamma content")):
            col.store[cid] = {
                "document": text,
                "metadata": {"content_hash": _chunk_content_hash(text),
                             "embedding_model": EMBEDDING_MODEL_NAME},
                "embedding": _fake_embedding(text),
                "inferred": False,
            }
        project["db"].collections["repoA_main"] = col
        _write_chunks(project["vectors"], "repoA_main", [
            _chunk("m1", "alpha content", "repoA", "main", 0),
            _chunk("m2", "beta content", "repoA", "main", 1),
            _chunk("m3", "gamma content", "repoA", "main", 2),
        ])
        _write_chunks(project["vectors"], "repoA_release_1", [
            _chunk("r1", "alpha content", "repoA", "release_1", 0),
            _chunk("r2", "beta content", "repoA", "release_1", 1),
        ])
        return col

    def test_transient_source_error_retried(self, project, capsys):
        """One failed source read is retried and the copy still succeeds."""
        self._seed_source(project, FlakySourceCollection, fail_times=1)

        summary = _run_populate(project)
        out = capsys.readouterr().out

        assert "retrying in 5s" in out
        assert summary["total_copied"] == 2
        release = project["db"].collections["repoA_release_1"]
        assert all(not rec["inferred"] for rec in release.store.values())

    def test_persistent_source_error_embeds_instead(self, project, capsys):
        """If the source keeps failing, hit chunks are embedded, not lost."""
        self._seed_source(project, FlakySourceCollection, fail_times=99)

        summary = _run_populate(project)
        out = capsys.readouterr().out

        assert "embedding these" in out
        assert summary["total_copied"] == 0
        release = project["db"].collections["repoA_release_1"]
        assert release.count() == 2
        assert all(rec["inferred"] for rec in release.store.values())

    def test_broken_collection_does_not_abort_run(self, project, capsys):
        """A collection that fails to write is skipped; the run continues."""
        project["db"].collections["repoA_main"] = BrokenUpsertCollection("repoA_main")
        _write_chunks(project["vectors"], "repoA_main", [
            _chunk("m1", "alpha content", "repoA", "main", 0),
        ])
        _write_chunks(project["vectors"], "repoA_release_1", [
            _chunk("r1", "release content", "repoA", "release_1", 0),
        ])

        summary = _run_populate(project)
        out = capsys.readouterr().out

        assert "ERROR: repoA_main failed" in out
        assert summary["collections_failed"] == 1
        # The release collection was still processed
        assert project["db"].collections["repoA_release_1"].count() == 1


# ---------------------------------------------------------------------------
# 6. Lockfile behavior
# ---------------------------------------------------------------------------


class TestLockfile:

    def test_acquire_and_release(self, tmp_path):
        assert _acquire_lock("c1", tmp_path) is True
        lock = _lock_path("c1", tmp_path)
        assert lock.exists()
        _release_lock("c1", tmp_path)
        assert not lock.exists()

    def test_held_lock_blocks(self, tmp_path, monkeypatch):
        lock = _lock_path("c1", tmp_path)
        lock.parent.mkdir(parents=True, exist_ok=True)
        lock.write_text("999999", encoding="utf-8")
        monkeypatch.setattr("psutil.pid_exists", lambda pid: True)
        assert _acquire_lock("c1", tmp_path) is False

    def test_stale_lock_taken_over(self, tmp_path, monkeypatch):
        import os
        lock = _lock_path("c1", tmp_path)
        lock.parent.mkdir(parents=True, exist_ok=True)
        lock.write_text("999999", encoding="utf-8")
        monkeypatch.setattr("psutil.pid_exists", lambda pid: False)
        assert _acquire_lock("c1", tmp_path) is True
        assert lock.read_text(encoding="utf-8") == str(os.getpid())

    def test_release_does_not_remove_foreign_lock(self, tmp_path):
        lock = _lock_path("c1", tmp_path)
        lock.parent.mkdir(parents=True, exist_ok=True)
        lock.write_text("999999", encoding="utf-8")
        _release_lock("c1", tmp_path)
        assert lock.exists()

    def test_populate_skips_when_lock_held(self, project, monkeypatch, capsys):
        _write_chunks(project["vectors"], "repoA_main", [
            _chunk("m1", "alpha content", "repoA", "main", 0),
        ])
        lock = _lock_path("testclient", project["root"])
        lock.write_text("999999", encoding="utf-8")
        monkeypatch.setattr("psutil.pid_exists", lambda pid: True)

        summary = _run_populate(project)

        assert summary.get("skipped_lock") is True
        assert summary["total_embedded"] == 0
        assert "holds the lock" in capsys.readouterr().out

    def test_populate_releases_lock_on_completion(self, project):
        _write_chunks(project["vectors"], "repoA_main", [
            _chunk("m1", "alpha content", "repoA", "main", 0),
        ])
        _run_populate(project)
        assert not _lock_path("testclient", project["root"]).exists()


class TestCLICollectionsFlag:
    """--collections must scope a normal populate run, not just --restamp.

    Regression coverage: the CLI's ``populate()``/``run_all_populate()``
    already accepted a ``collections`` kwarg to target a repair run at
    specific '{repo}_{branch}' collections, but ``main()`` only forwarded
    ``args.collections`` on the ``--restamp`` path -- a plain
    ``--collections X Y`` run silently processed the entire client corpus
    instead of just X and Y.
    """

    def test_collections_forwarded_on_normal_run(self, monkeypatch):
        import sys
        from unittest.mock import patch
        from scripts.populate_chromadb import main

        argv = [
            "populate_chromadb.py",
            "--client", "testclient",
            "--collections", "repoA_release_26_10", "repoB_release_26_10",
            "--dry-run",
        ]
        monkeypatch.setattr(sys, "argv", argv)

        with patch("scripts.populate_chromadb.run_all_populate") as mock_run:
            main()

        assert mock_run.call_count == 1
        assert mock_run.call_args.kwargs["collections"] == [
            "repoA_release_26_10", "repoB_release_26_10",
        ]

    def test_collections_still_forwarded_on_restamp(self, monkeypatch):
        import sys
        from unittest.mock import patch
        from scripts.populate_chromadb import main

        argv = [
            "populate_chromadb.py",
            "--client", "testclient",
            "--collections", "repoA_release_26_10",
            "--restamp",
        ]
        monkeypatch.setattr(sys, "argv", argv)

        with patch("scripts.populate_chromadb.restamp") as mock_restamp:
            main()

        assert mock_restamp.call_count == 1
        assert mock_restamp.call_args.args[1] == ["repoA_release_26_10"]

    def test_no_collections_flag_means_none_forwarded(self, monkeypatch):
        import sys
        from unittest.mock import patch
        from scripts.populate_chromadb import main

        argv = ["populate_chromadb.py", "--client", "testclient", "--dry-run"]
        monkeypatch.setattr(sys, "argv", argv)

        with patch("scripts.populate_chromadb.run_all_populate") as mock_run:
            main()

        assert mock_run.call_args.kwargs["collections"] is None
