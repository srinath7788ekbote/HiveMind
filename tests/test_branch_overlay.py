"""Tests for branch overlay storage (dedup of release-branch collections).

Write path:  scripts/populate_chromadb.py builds non-default collections
             as overlays holding only divergent-file chunks, with a
             sidecar manifest as the commit marker.
Read path:   tools/query_memory.py merges overlay + base for branch
             queries (file-level rule, shadow filtering, prefer-overlay).
Tooling:     rotate/reset delete manifests; sync appends shadowed files.

ChromaDB is fully mocked -- no real embedding model is loaded.
"""

import hashlib
import json
import os
import sys
import time
import types
from pathlib import Path

import pytest

import scripts.populate_chromadb as pc
from scripts.populate_chromadb import (
    _classify_overlay_membership,
    _client_dedup_branches,
    _stream_base_for_overlay,
    populate,
    verify,
)
from ingest.fast_embed import EMBEDDING_MODEL_NAME
from ingest.overlay_manifest import (
    append_shadowed_files,
    build_manifest,
    compute_fingerprint,
    delete_manifest,
    load_manifest,
    manifest_path,
    write_manifest,
)


# ---------------------------------------------------------------------------
# Fake ChromaDB (superset of the test_populate_delta fakes: adds
# delete_collection and query() so the read path can run against it)
# ---------------------------------------------------------------------------


def _fake_embedding(text: str) -> list[float]:
    h = int(hashlib.sha256(text.encode("utf-8")).hexdigest()[:8], 16)
    return [float(h % 1000), float(h % 97)]


class FakeCollection:
    def __init__(self, name):
        self.name = name
        self.store = {}  # id -> {"document", "metadata", "embedding", "inferred"}
        self.upsert_calls = []
        self.last_n_results = None

    def count(self):
        return len(self.store)

    def upsert(self, ids, documents=None, metadatas=None, embeddings=None):
        self.upsert_calls.append({"ids": list(ids), "embeddings": embeddings})
        for i, cid in enumerate(ids):
            if embeddings is not None:
                emb = embeddings[i]
                inferred = False
            else:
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

    def update(self, ids, metadatas=None, documents=None, embeddings=None):
        """Metadata-only update: never recomputes embeddings (no inferred flip)."""
        for i, cid in enumerate(ids):
            if cid not in self.store:
                continue
            rec = self.store[cid]
            if metadatas is not None:
                rec["metadata"] = metadatas[i]
            if documents is not None:
                rec["document"] = documents[i]
            if embeddings is not None:
                rec["embedding"] = embeddings[i]

    def query(self, query_embeddings=None, n_results=10, where=None):
        """Return every stored chunk (up to n_results), fixed distance."""
        self.last_n_results = n_results
        keys = list(self.store.keys())
        if where and "file_type" in where:
            keys = [k for k in keys
                    if self.store[k]["metadata"].get("file_type") == where["file_type"]]
        keys = keys[:n_results]
        return {
            "documents": [[self.store[k]["document"] for k in keys]],
            "metadatas": [[self.store[k]["metadata"] for k in keys]],
            "distances": [[0.1 for _ in keys]],
        }


class FakeDB:
    def __init__(self):
        self.collections = {}
        self.archive = {}  # last deleted collection per name (for assertions)

    def get_collection(self, name, embedding_function=None):
        if name not in self.collections:
            raise ValueError(f"Collection {name} does not exist")
        return self.collections[name]

    def get_or_create_collection(self, name, metadata=None, embedding_function=None):
        return self.collections.setdefault(name, FakeCollection(name))

    def delete_collection(self, name):
        if name not in self.collections:
            raise ValueError(f"Collection {name} does not exist")
        self.archive[name] = self.collections[name]
        del self.collections[name]

    def list_collections(self):
        return list(self.collections.values())


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


REPOS_YAML = """\
client_name: oc
dedup_branches: true
repos:
  - name: repoA
    path: "C:\\\\fake\\\\repoA"
    default_branch: develop
    branches:
      - develop
      - release_1
default_branch: develop
"""


def _chunk(cid, text, fp, repo="repoA", branch="develop", idx=0):
    return {
        "id": cid,
        "text": text,
        "metadata": {
            "file_path": fp,
            "repo": repo,
            "branch": branch,
            "chunk_index": idx,
            "file_type": "yaml",
        },
    }


def _write_chunks(vectors_dir: Path, collection_name: str, chunks: list[dict]):
    vectors_dir.mkdir(parents=True, exist_ok=True)
    (vectors_dir / f"{collection_name}.json").write_text(
        json.dumps(chunks), encoding="utf-8"
    )


BASE_CHUNKS = [
    _chunk("b1", "alpha content", "svc/f_shared.yaml", idx=0),
    _chunk("b2", "beta content", "svc/f_shared.yaml", idx=1),
    _chunk("b3", "gamma content", "svc/f_changed.yaml", idx=0),
    _chunk("b4", "delta content", "svc/f_changed.yaml", idx=1),
    _chunk("b5", "epsilon content", "svc/f_deleted.yaml", idx=0),
]

BRANCH_CHUNKS = [
    _chunk("r1", "alpha content", "svc/f_shared.yaml", branch="release_1", idx=0),
    _chunk("r2", "beta content", "svc/f_shared.yaml", branch="release_1", idx=1),
    _chunk("r3", "gamma content", "svc/f_changed.yaml", branch="release_1", idx=0),
    _chunk("r4", "delta content EDITED", "svc/f_changed.yaml", branch="release_1", idx=1),
    _chunk("r5", "zeta content", "svc/f_added.yaml", branch="release_1", idx=0),
]


@pytest.fixture
def project(tmp_path, monkeypatch):
    """Temp project with dedup-enabled client, fake chromadb, no sleeps."""
    client_dir = tmp_path / "clients" / "oc"
    client_dir.mkdir(parents=True)
    (client_dir / "repos.yaml").write_text(REPOS_YAML, encoding="utf-8")
    vectors_dir = tmp_path / "memory" / "oc" / "vectors"
    vectors_dir.mkdir(parents=True)

    fake_db = FakeDB()
    fake_chromadb = types.ModuleType("chromadb")
    fake_chromadb.PersistentClient = lambda path: fake_db
    monkeypatch.setitem(sys.modules, "chromadb", fake_chromadb)

    import ingest.fast_embed as fast_embed
    monkeypatch.setattr(fast_embed, "get_chromadb_ef", lambda: None)
    monkeypatch.setattr(fast_embed, "embed_texts",
                        lambda texts, **kw: [_fake_embedding(t) for t in texts])

    monkeypatch.setattr(pc, "_get_memory_percent", lambda: 10.0)
    monkeypatch.setattr(time, "sleep", lambda s: None)

    return {"root": tmp_path, "db": fake_db, "vectors": vectors_dir}


def _run_populate(project, **kwargs):
    defaults = dict(
        client="oc",
        batch_size=2,
        sleep_secs=0,
        max_mem_pct=100.0,
        project_root=project["root"],
    )
    defaults.update(kwargs)
    return populate(**defaults)


def _seed_standard(project):
    _write_chunks(project["vectors"], "repoA_develop", BASE_CHUNKS)
    _write_chunks(project["vectors"], "repoA_release_1", BRANCH_CHUNKS)


def _drift_base(project, cid, new_text, fp):
    """Simulate nightly base drift the way it really happens: the sync
    writes the changed chunk straight into the base collection AND the
    chunk JSON (populate's count-skip alone never rewrites in-place edits)."""
    base_json = project["vectors"] / "repoA_develop.json"
    chunks = json.loads(base_json.read_text(encoding="utf-8"))
    for c in chunks:
        if c["id"] == cid:
            c["text"] = new_text
    base_json.write_text(json.dumps(chunks), encoding="utf-8")

    base = project["db"].collections["repoA_develop"]
    meta = dict(base.store[cid]["metadata"])
    meta["content_hash"] = hashlib.sha256(new_text.encode()).hexdigest()
    base.upsert(ids=[cid], documents=[new_text], metadatas=[meta])


def _remove_chunk_jsons(project):
    """Drop the BM25 corpus so a query exercises only the ChromaDB merge."""
    for jf in project["vectors"].glob("*.json"):
        if not jf.name.endswith(".manifest.json"):
            jf.unlink()


@pytest.fixture
def qm(project, monkeypatch):
    """query_memory wired to the project's fake chromadb + cleared caches."""
    import tools.query_memory as qm_mod
    monkeypatch.setattr(qm_mod, "PROJECT_ROOT", project["root"])
    monkeypatch.setattr(qm_mod, "_get_flashrank_ranker", lambda: None)
    monkeypatch.setattr(qm_mod, "_chromadb_clients", {})
    monkeypatch.setattr(qm_mod, "_chromadb_collections", {})
    monkeypatch.setattr(qm_mod, "_overlay_manifest_cache", {})
    monkeypatch.setattr(qm_mod, "_bm25_cache", {})
    return qm_mod


# ---------------------------------------------------------------------------
# 1. Overlay membership classification (the four file states)
# ---------------------------------------------------------------------------


class TestOverlayMembership:

    def _base_file_hashes(self):
        hashes = {}
        for c in BASE_CHUNKS:
            fp = c["metadata"]["file_path"]
            hashes.setdefault(fp, []).append(
                hashlib.sha256(c["text"].encode()).hexdigest())
        return hashes

    def test_identical_file_not_in_overlay(self):
        overlay, shadowed, shared = _classify_overlay_membership(
            BRANCH_CHUNKS, self._base_file_hashes())
        overlay_files = {c["metadata"]["file_path"] for c in overlay}
        assert "svc/f_shared.yaml" not in overlay_files
        assert "svc/f_shared.yaml" not in shadowed
        assert shared == 1

    def test_changed_file_fully_shadowed_with_all_chunks(self):
        """Whole-file rule: a partially changed file moves ALL its chunks
        into the overlay, including the chunks identical to base."""
        overlay, shadowed, _ = _classify_overlay_membership(
            BRANCH_CHUNKS, self._base_file_hashes())
        changed = [c for c in overlay
                   if c["metadata"]["file_path"] == "svc/f_changed.yaml"]
        assert {c["id"] for c in changed} == {"r3", "r4"}
        assert "svc/f_changed.yaml" in shadowed

    def test_added_file_in_overlay_and_shadowed(self):
        overlay, shadowed, _ = _classify_overlay_membership(
            BRANCH_CHUNKS, self._base_file_hashes())
        assert any(c["id"] == "r5" for c in overlay)
        assert "svc/f_added.yaml" in shadowed

    def test_deleted_file_shadowed_but_not_in_overlay(self):
        overlay, shadowed, _ = _classify_overlay_membership(
            BRANCH_CHUNKS, self._base_file_hashes())
        assert "svc/f_deleted.yaml" in shadowed
        assert all(c["metadata"]["file_path"] != "svc/f_deleted.yaml"
                   for c in overlay)


# ---------------------------------------------------------------------------
# 2. Write path: overlay build, manifest, copy-vs-embed
# ---------------------------------------------------------------------------


class TestOverlayBuild:

    def test_overlay_stores_only_divergent_chunks(self, project):
        _seed_standard(project)
        _run_populate(project)

        release = project["db"].collections["repoA_release_1"]
        assert set(release.store.keys()) == {"r3", "r4", "r5"}
        # Base remains full
        assert project["db"].collections["repoA_develop"].count() == 5

    def test_manifest_sidecar_not_treated_as_collection(self, project):
        """The <repo>_<branch>.manifest.json sidecar must not be picked up by
        the *.json collection loader (no 'branch no longer in repos.yaml')."""
        from scripts.populate_chromadb import _load_json_files
        _seed_standard(project)
        _run_populate(project)
        assert manifest_path(project["vectors"], "repoA_release_1").exists()

        loaded = _load_json_files(project["vectors"])
        names = {n for n, _ in loaded}
        assert "repoA_release_1.manifest" not in names
        assert "repoA_release_1" in names  # the real chunk JSON still loads

    def test_manifest_written_with_shadow_and_stats(self, project):
        _seed_standard(project)
        _run_populate(project)

        manifest = load_manifest(project["vectors"], "repoA_release_1")
        assert manifest is not None
        assert manifest["mode"] == "overlay"
        assert manifest["base_collection"] == "repoA_develop"
        assert manifest["embedding_model"] == EMBEDDING_MODEL_NAME
        assert manifest["shadowed_files"] == [
            "svc/f_added.yaml", "svc/f_changed.yaml", "svc/f_deleted.yaml"]
        assert manifest["stats"] == {
            "overlay_chunks": 3, "shared_files": 1, "shadowed": 3}
        assert manifest["base_fingerprint"]

    def test_identical_chunks_of_changed_file_copied_not_embedded(self, project):
        _seed_standard(project)
        summary = _run_populate(project)

        # The staging collection (archived after the swap) shows which
        # chunks were copied vs run through the embedding function
        staging = project["db"].archive["repoA_release_1__staging"]
        # r3 text matches base b3 -> embedding copied, no inference
        assert staging.store["r3"]["inferred"] is False
        # r4 (changed) and r5 (new file) went through the embedding function
        assert staging.store["r4"]["inferred"] is True
        assert staging.store["r5"]["inferred"] is True
        assert summary["total_copied"] == 1
        # 5 base chunks + r4 + r5
        assert summary["total_embedded"] == 7

    def test_staging_collection_removed_after_success(self, project):
        _seed_standard(project)
        _run_populate(project)
        assert "repoA_release_1__staging" not in project["db"].collections

    def test_base_missing_falls_back_to_full_collection(self, project, capsys):
        _write_chunks(project["vectors"], "repoA_release_1", BRANCH_CHUNKS)
        summary = _run_populate(project)

        assert "falling back to full collection" in capsys.readouterr().out
        assert project["db"].collections["repoA_release_1"].count() == 5
        assert load_manifest(project["vectors"], "repoA_release_1") is None
        assert summary["collections_failed"] == 0

    def test_metadata_stamped_on_overlay_chunks(self, project):
        _seed_standard(project)
        _run_populate(project)
        for rec in project["db"].collections["repoA_release_1"].store.values():
            assert rec["metadata"]["content_hash"] == hashlib.sha256(
                rec["document"].encode("utf-8")).hexdigest()
            assert rec["metadata"]["embedding_model"] == EMBEDDING_MODEL_NAME


# ---------------------------------------------------------------------------
# 3. Write path: skip, rebuild on drift, convergence
# ---------------------------------------------------------------------------


class TestOverlayRefresh:

    def test_fresh_fingerprint_skips_rebuild(self, project):
        _seed_standard(project)
        _run_populate(project)
        release_before = project["db"].collections["repoA_release_1"]
        upserts_before = len(release_before.upsert_calls)

        summary2 = _run_populate(project)

        assert summary2["collections_skipped"] == 2  # base (count) + overlay (fingerprint)
        assert summary2["total_copied"] == 0
        # The skipped base contributes its existing count to the total;
        # nothing was actually written anywhere
        assert summary2["total_embedded"] == 5
        assert project["db"].collections["repoA_release_1"] is release_before
        assert len(release_before.upsert_calls) == upserts_before

    def test_stale_fingerprint_rebuilds_overlay(self, project):
        """Base drift: a file identical at build time diverges later --
        its branch chunks must enter the overlay on the next run."""
        _seed_standard(project)
        _run_populate(project)

        # develop moves ahead: f_shared.yaml changes in base only
        _drift_base(project, "b2", "beta content V2", "svc/f_shared.yaml")

        summary = _run_populate(project)

        release = project["db"].collections["repoA_release_1"]
        # Branch still holds the OLD f_shared.yaml -> now divergent
        assert {"r1", "r2"}.issubset(set(release.store.keys()))
        assert release.store["r2"]["document"] == "beta content"
        manifest = load_manifest(project["vectors"], "repoA_release_1")
        assert "svc/f_shared.yaml" in manifest["shadowed_files"]
        # Base was count-skipped (sync already wrote it) -- but the overlay
        # was NOT skipped: the stale fingerprint forced its rebuild
        assert summary["collections_skipped"] == 1

    def test_converged_file_leaves_overlay(self, project):
        _seed_standard(project)
        _run_populate(project)

        # Branch catches up: f_changed.yaml becomes identical to base
        converged = [
            BRANCH_CHUNKS[0], BRANCH_CHUNKS[1],
            _chunk("r3", "gamma content", "svc/f_changed.yaml", branch="release_1", idx=0),
            _chunk("r4", "delta content", "svc/f_changed.yaml", branch="release_1", idx=1),
            BRANCH_CHUNKS[4],
        ]
        _write_chunks(project["vectors"], "repoA_release_1", converged)
        _run_populate(project)

        release = project["db"].collections["repoA_release_1"]
        assert set(release.store.keys()) == {"r5"}
        manifest = load_manifest(project["vectors"], "repoA_release_1")
        assert "svc/f_changed.yaml" not in manifest["shadowed_files"]
        assert manifest["stats"]["overlay_chunks"] == 1

    def test_unchanged_divergent_chunks_copied_from_old_overlay(self, project):
        """A rebuild triggered by unrelated base drift must not re-embed
        divergent chunks that didn't change -- they copy from the old overlay."""
        _seed_standard(project)
        _run_populate(project)

        # Unrelated base change (new base-only file) forces a rebuild
        grown = BASE_CHUNKS + [_chunk("b6", "omega content", "svc/f_base_only.yaml")]
        _write_chunks(project["vectors"], "repoA_develop", grown)
        summary = _run_populate(project)

        release = project["db"].collections["repoA_release_1"]
        # r4/r5 were embedded in run 1; run 2 copies them from the old overlay
        assert release.store["r4"]["inferred"] is False
        assert release.store["r5"]["inferred"] is False
        # Only the new base chunk was embedded in run 2
        assert summary["total_embedded"] == 1
        # The base-only file is hidden from the branch (absent there)
        manifest = load_manifest(project["vectors"], "repoA_release_1")
        assert "svc/f_base_only.yaml" in manifest["shadowed_files"]


# ---------------------------------------------------------------------------
# 4. Write path: crash safety + flag plumbing
# ---------------------------------------------------------------------------


class TestCrashAndFlags:

    def test_crash_during_swap_leaves_no_manifest(self, project, monkeypatch):
        """Manifest is the commit marker: a failure between collection swap
        and manifest write must leave NO manifest (collection then treated
        as a plain partial collection -- today's interrupted-populate mode)."""
        _seed_standard(project)
        _run_populate(project)
        assert load_manifest(project["vectors"], "repoA_release_1") is not None

        # Force a rebuild, then blow up the staging->final copy
        _write_chunks(project["vectors"], "repoA_develop",
                      BASE_CHUNKS + [_chunk("b6", "omega", "svc/f_new.yaml")])

        def _boom(source, target, batch_size):
            raise RuntimeError("disk full")
        monkeypatch.setattr(pc, "_copy_collection_records", _boom)

        summary = _run_populate(project)

        assert summary["collections_failed"] == 1
        assert load_manifest(project["vectors"], "repoA_release_1") is None

    def test_flag_off_no_manifest_full_collection(self, project):
        _seed_standard(project)
        _run_populate(project, dedup_branches=False)

        assert load_manifest(project["vectors"], "repoA_release_1") is None
        assert project["db"].collections["repoA_release_1"].count() == 5

    def test_cli_override_beats_yaml_flag(self, project):
        """repos.yaml says dedup_branches: true; explicit False wins."""
        _seed_standard(project)
        _run_populate(project, dedup_branches=False)
        assert load_manifest(project["vectors"], "repoA_release_1") is None

    def test_cli_enables_without_yaml_flag(self, project):
        no_flag = REPOS_YAML.replace("dedup_branches: true\n", "")
        (project["root"] / "clients" / "oc" / "repos.yaml").write_text(
            no_flag, encoding="utf-8")
        _seed_standard(project)

        assert _client_dedup_branches("oc", project["root"]) is False
        _run_populate(project, dedup_branches=True)
        assert load_manifest(project["vectors"], "repoA_release_1") is not None

    def test_yaml_flag_read_by_default(self, project):
        assert _client_dedup_branches("oc", project["root"]) is True
        _seed_standard(project)
        _run_populate(project)  # dedup_branches=None -> reads yaml
        assert load_manifest(project["vectors"], "repoA_release_1") is not None

    def test_collections_filter_scopes_populate(self, project):
        """populate(collections=[...]) only touches the named collections --
        used by sync to embed just a newly-added branch."""
        _seed_standard(project)
        # First build develop only (base), so the overlay has a base to use
        _run_populate(project, collections=["repoA_develop"])
        assert "repoA_develop" in project["db"].collections
        assert "repoA_release_1" not in project["db"].collections

        # Now build only the release overlay
        _run_populate(project, collections=["repoA_release_1"])
        assert "repoA_release_1" in project["db"].collections
        assert load_manifest(project["vectors"], "repoA_release_1") is not None

    def test_no_delta_disables_overlay(self, project):
        _seed_standard(project)
        _run_populate(project, delta=False)
        assert load_manifest(project["vectors"], "repoA_release_1") is None
        assert project["db"].collections["repoA_release_1"].count() == 5

    def test_rollback_flag_off_rebuilds_full_and_drops_manifest(self, project):
        """One-command rollback: overlay exists, flag turned off, next
        populate rebuilds the full collection and removes the manifest."""
        _seed_standard(project)
        _run_populate(project)
        assert project["db"].collections["repoA_release_1"].count() == 3

        _run_populate(project, dedup_branches=False)

        assert project["db"].collections["repoA_release_1"].count() == 5
        assert load_manifest(project["vectors"], "repoA_release_1") is None


# ---------------------------------------------------------------------------
# 5. Verify mode
# ---------------------------------------------------------------------------


class TestVerify:

    def test_verify_reports_overlay(self, project, capsys):
        _seed_standard(project)
        _run_populate(project)
        capsys.readouterr()

        summary = verify("oc", project["root"])
        out = capsys.readouterr().out

        assert "[OK] OVERLAY" in out
        assert "3 own +" in out and "via repoA_develop" in out
        assert summary["stale_overlays"] == 0

    def test_verify_flags_stale_fingerprint(self, project, capsys):
        _seed_standard(project)
        _run_populate(project)
        # Mutate the base collection directly (drift without repopulate)
        base = project["db"].collections["repoA_develop"]
        base.store["b1"]["metadata"]["content_hash"] = "drifted"
        capsys.readouterr()

        summary = verify("oc", project["root"])
        out = capsys.readouterr().out

        assert "[!] STALE" in out
        assert summary["stale_overlays"] == 1


# ---------------------------------------------------------------------------
# 6. Read path: overlay + base merge
# ---------------------------------------------------------------------------


def _populated(project):
    _seed_standard(project)
    _run_populate(project)


class TestOverlayRead:

    def test_branch_query_merges_overlay_and_base(self, project, qm):
        _populated(project)
        results = qm.query_memory("oc", "alpha content", branch="release_1", top_k=20)

        by_file = {}
        for r in results:
            by_file.setdefault(r["file_path"], []).append(r)
        # Shared file served (from base), divergent + added files from overlay
        assert "svc/f_shared.yaml" in by_file
        assert "svc/f_changed.yaml" in by_file
        assert "svc/f_added.yaml" in by_file

    def test_shadowed_base_version_does_not_leak(self, project, qm):
        _populated(project)
        results = qm.query_memory("oc", "delta content", branch="release_1", top_k=20)

        changed = [r for r in results if r["file_path"] == "svc/f_changed.yaml"]
        assert changed
        # Only the branch's version appears -- never base's "delta content"
        texts = {r["text"] for r in changed}
        assert "delta content" not in texts
        assert any("EDITED" in t or t == "gamma content" for t in texts)

    def test_deleted_file_hidden_from_branch_query(self, project, qm):
        _populated(project)
        results = qm.query_memory("oc", "epsilon content", branch="release_1", top_k=20)
        assert all(r["file_path"] != "svc/f_deleted.yaml" for r in results)

    def test_inherited_from_and_shared_citation(self, project, qm):
        _populated(project)
        # Chroma-only: RRF fuses by file path, so a BM25 hit from the
        # branch's (full) JSON can mask the inherited annotation we are
        # asserting on here
        _remove_chunk_jsons(project)
        results = qm.query_memory("oc", "alpha content", branch="release_1", top_k=20)

        shared = [r for r in results if r["file_path"] == "svc/f_shared.yaml"]
        assert shared
        for r in shared:
            assert r["branch"] == "release_1"
            assert r["inherited_from"] == "develop"
            assert "branch: release_1 (shared with develop)" in r["source_citation"]

    def test_overlay_hits_keep_plain_citation(self, project, qm):
        _populated(project)
        results = qm.query_memory("oc", "zeta content", branch="release_1", top_k=20)
        added = [r for r in results if r["file_path"] == "svc/f_added.yaml"]
        assert added
        for r in added:
            assert "inherited_from" not in r
            assert "(shared with" not in r["source_citation"]

    def test_all_branch_query_unchanged_no_inheritance(self, project, qm):
        _populated(project)
        results = qm.query_memory("oc", "alpha content", branch=None, top_k=20)
        assert results
        assert all("inherited_from" not in r for r in results)
        assert all("(shared with" not in r["source_citation"] for r in results)

    def test_base_query_uses_result_buffer_when_shadowed(self, project, qm):
        _populated(project)
        qm.query_memory("oc", "alpha content", branch="release_1", top_k=5)
        base = project["db"].collections["repoA_develop"]
        # max(top_k, 20) + 10 buffer because the shadow set is non-empty
        assert base.last_n_results == 30

    def test_no_buffer_when_shadow_set_empty(self, project, qm):
        _populated(project)
        manifest = load_manifest(project["vectors"], "repoA_release_1")
        manifest["shadowed_files"] = []
        write_manifest(project["vectors"], "repoA_release_1", manifest)

        qm.query_memory("oc", "alpha content", branch="release_1", top_k=5)
        assert project["db"].collections["repoA_develop"].last_n_results == 20

    def test_prefer_overlay_dedupe_without_manifest_entry(self, project, qm):
        """Self-healing rule: a file present in BOTH overlay and base hits
        (e.g. incremental sync gap, file not yet in shadowed_files) is
        served from the overlay; the base hit is dropped."""
        _populated(project)
        # Simulate the gap: f_changed.yaml removed from shadowed_files
        manifest = load_manifest(project["vectors"], "repoA_release_1")
        manifest["shadowed_files"] = ["svc/f_added.yaml", "svc/f_deleted.yaml"]
        write_manifest(project["vectors"], "repoA_release_1", manifest)

        results = qm.query_memory("oc", "delta content", branch="release_1", top_k=20)
        changed = [r for r in results if r["file_path"] == "svc/f_changed.yaml"]
        assert changed
        assert all("inherited_from" not in r for r in changed)
        assert all(r["text"] != "delta content" for r in changed)

    def test_manifest_mtime_refresh_picked_up(self, project, qm):
        """The long-running MCP server must notice manifest rewrites."""
        _populated(project)
        r1 = qm.query_memory("oc", "epsilon content", branch="release_1", top_k=20)
        assert all(r["file_path"] != "svc/f_deleted.yaml" for r in r1)

        # f_deleted.yaml restored on the branch (unshadowed by a rebuild)
        manifest = load_manifest(project["vectors"], "repoA_release_1")
        manifest["shadowed_files"] = ["svc/f_added.yaml", "svc/f_changed.yaml"]
        write_manifest(project["vectors"], "repoA_release_1", manifest)
        mpath = manifest_path(project["vectors"], "repoA_release_1")
        os.utime(mpath, (time.time() + 5, time.time() + 5))

        r2 = qm.query_memory("oc", "epsilon content", branch="release_1", top_k=20)
        assert any(r["file_path"] == "svc/f_deleted.yaml" for r in r2)

    def test_rebuilt_overlay_collection_refreshed_in_cache(self, project, qm):
        """A populate swap recreates the collection; the cached Collection
        object must be re-fetched when the manifest mtime changes."""
        _populated(project)
        qm.query_memory("oc", "zeta content", branch="release_1", top_k=20)  # warm cache

        # Simulate a populate swap: new collection object, new manifest mtime
        db = project["db"]
        db.delete_collection("repoA_release_1")
        new_col = db.get_or_create_collection("repoA_release_1")
        new_col.upsert(ids=["n1"], documents=["freshly swapped content"],
                       metadatas=[{"file_path": "svc/f_added.yaml", "repo": "repoA",
                                   "branch": "release_1", "chunk_index": 0,
                                   "file_type": "yaml"}])
        manifest = load_manifest(project["vectors"], "repoA_release_1")
        write_manifest(project["vectors"], "repoA_release_1", manifest)
        mpath = manifest_path(project["vectors"], "repoA_release_1")
        os.utime(mpath, (time.time() + 5, time.time() + 5))

        results = qm.query_memory("oc", "freshly swapped", branch="release_1", top_k=20)
        assert any(r["text"] == "freshly swapped content" for r in results)

    def test_staging_collections_never_queried(self, project, qm):
        _populated(project)
        staging = project["db"].get_or_create_collection("repoA_release_1__staging")
        staging.upsert(ids=["s1"], documents=["STAGING LEAK"],
                       metadatas=[{"file_path": "x.yaml", "repo": "repoA",
                                   "branch": "release_1", "chunk_index": 0,
                                   "file_type": "yaml"}])

        results = qm.query_memory("oc", "staging leak", branch="release_1", top_k=20)
        assert all(r["text"] != "STAGING LEAK" for r in results)

    def test_mixed_client_full_and_overlay_repos(self, project, qm):
        """A client can have one overlay repo and one plain full repo."""
        _populated(project)
        # repoB_release_1: plain full collection, no manifest
        full = project["db"].get_or_create_collection("repoB_release_1")
        full.upsert(ids=["f1"], documents=["theta content"],
                    metadatas=[{"file_path": "other/file.yaml", "repo": "repoB",
                                "branch": "release_1", "chunk_index": 0,
                                "file_type": "yaml"}])

        results = qm.query_memory("oc", "theta content", branch="release_1", top_k=20)
        repob = [r for r in results if r["repo"] == "repoB"]
        assert repob
        assert all("inherited_from" not in r for r in repob)

    def test_bm25_loader_skips_manifest_sidecar(self, project, qm):
        """BM25's *.json scan must ignore manifest sidecars (dicts, not chunks)."""
        _seed_standard(project)
        write_manifest(project["vectors"], "repoA_release_1", build_manifest(
            base_collection="repoA_develop",
            embedding_model=EMBEDDING_MODEL_NAME, base_fingerprint="x",
            shadowed_files=["svc/f_changed.yaml"], overlay_chunks=3, shared_files=1,
        ))
        bm25, all_chunks = qm._get_bm25_index(project["vectors"])
        # every loaded record is a real chunk dict (has an id), never a manifest
        assert all(isinstance(c, dict) and "id" in c for c in all_chunks)

    def test_bm25_results_unchanged_by_manifest(self, project, qm, monkeypatch):
        """The keyword half of the pipeline is untouched: with ChromaDB
        unavailable, results are identical with and without a manifest."""
        _seed_standard(project)
        monkeypatch.setitem(sys.modules, "chromadb", None)  # import -> ImportError

        without = qm.query_memory("oc", "delta content", branch="release_1", top_k=10)

        write_manifest(project["vectors"], "repoA_release_1", build_manifest(
            base_collection="repoA_develop",
            embedding_model=EMBEDDING_MODEL_NAME,
            base_fingerprint="abc",
            shadowed_files=["svc/f_changed.yaml"],
            overlay_chunks=3, shared_files=1,
        ))
        with_manifest = qm.query_memory("oc", "delta content", branch="release_1", top_k=10)

        assert without == with_manifest


# ---------------------------------------------------------------------------
# 7. Tooling: rotate / reset / sync manifest handling
# ---------------------------------------------------------------------------


def _write_dummy_manifest(vectors_dir: Path, collection_name: str):
    write_manifest(vectors_dir, collection_name, build_manifest(
        base_collection="repoA_develop",
        embedding_model=EMBEDDING_MODEL_NAME,
        base_fingerprint="fp",
        shadowed_files=["a.yaml"],
        overlay_chunks=1, shared_files=1,
    ))


class TestTooling:

    def test_rotate_cleanup_deletes_manifest(self, project):
        from scripts.rotate_branches import cleanup_branch
        _write_dummy_manifest(project["vectors"], "repoA_release_1")

        summary = cleanup_branch("oc", "release_1", [{"name": "repoA"}],
                                 project_root=project["root"])

        assert summary["manifest_files"] == 1
        assert not manifest_path(project["vectors"], "repoA_release_1").exists()

    def test_rotate_dry_run_keeps_manifest(self, project):
        from scripts.rotate_branches import cleanup_branch
        _write_dummy_manifest(project["vectors"], "repoA_release_1")

        summary = cleanup_branch("oc", "release_1", [{"name": "repoA"}],
                                 dry_run=True, project_root=project["root"])

        assert summary["manifest_files"] == 1
        assert manifest_path(project["vectors"], "repoA_release_1").exists()

    def test_reset_collection_deletes_manifest(self, project):
        from scripts.reset_branch_collections import reset_collection
        _write_dummy_manifest(project["vectors"], "repoA_release_1")

        deleted = reset_collection("oc", "repoA_release_1", project["root"], db=None)

        assert deleted["manifest"] is True
        assert not manifest_path(project["vectors"], "repoA_release_1").exists()

    def test_sync_appends_shadowed_files(self, project):
        from scripts.sync_kb import _append_overlay_shadows
        _write_dummy_manifest(project["vectors"], "repoA_release_1")

        ok = _append_overlay_shadows(
            "oc", "repoA", "release_1",
            ["svc\\changed.yaml", "svc/deleted.yaml"],
            project_root=project["root"])

        assert ok is True
        manifest = load_manifest(project["vectors"], "repoA_release_1")
        # Backslashes normalized, originals kept, stats updated
        assert manifest["shadowed_files"] == [
            "a.yaml", "svc/changed.yaml", "svc/deleted.yaml"]
        assert manifest["stats"]["shadowed"] == 3

    def test_sync_append_noop_without_manifest(self, project):
        from scripts.sync_kb import _append_overlay_shadows
        ok = _append_overlay_shadows("oc", "repoA", "release_1", ["x.yaml"],
                                     project_root=project["root"])
        assert ok is False
        assert load_manifest(project["vectors"], "repoA_release_1") is None

    def test_append_already_shadowed_is_noop(self, project):
        _write_dummy_manifest(project["vectors"], "repoA_release_1")
        before = manifest_path(project["vectors"], "repoA_release_1").read_text(
            encoding="utf-8")
        assert append_shadowed_files(
            project["vectors"], "repoA_release_1", ["a.yaml"]) is False
        after = manifest_path(project["vectors"], "repoA_release_1").read_text(
            encoding="utf-8")
        assert before == after


# ---------------------------------------------------------------------------
# 8. Manifest helpers
# ---------------------------------------------------------------------------


class TestManifestHelpers:

    def test_load_rejects_non_overlay_json(self, tmp_path):
        manifest_path(tmp_path, "c").write_text('{"mode": "other"}', encoding="utf-8")
        assert load_manifest(tmp_path, "c") is None

    def test_load_rejects_corrupt_json(self, tmp_path):
        manifest_path(tmp_path, "c").write_text("{not json", encoding="utf-8")
        assert load_manifest(tmp_path, "c") is None

    def test_write_is_atomic_no_tmp_left(self, tmp_path):
        write_manifest(tmp_path, "c", {"mode": "overlay", "x": 1})
        assert load_manifest(tmp_path, "c") == {"mode": "overlay", "x": 1}
        assert not list(tmp_path.glob("*.tmp"))

    def test_delete_manifest(self, tmp_path):
        write_manifest(tmp_path, "c", {"mode": "overlay"})
        assert delete_manifest(tmp_path, "c") is True
        assert delete_manifest(tmp_path, "c") is False

    def test_fingerprint_order_independent(self):
        assert compute_fingerprint(["b", "a"]) == compute_fingerprint(["a", "b"])
        assert compute_fingerprint(["a"]) != compute_fingerprint(["a", "b"])

    def test_stream_base_collects_files_and_fingerprint(self):
        col = FakeCollection("base")
        for cid, text, fp in (("b1", "alpha", "f1.yaml"), ("b2", "beta", "f1.yaml"),
                              ("b3", "gamma", "f2.yaml")):
            col.store[cid] = {
                "document": text,
                "metadata": {
                    "content_hash": hashlib.sha256(text.encode()).hexdigest(),
                    "file_path": fp,
                },
                "embedding": [0.0], "inferred": False,
            }
        hash_map, file_hashes, fingerprint = _stream_base_for_overlay(col, page_size=2)
        assert len(hash_map) == 3
        assert set(file_hashes) == {"f1.yaml", "f2.yaml"}
        assert len(file_hashes["f1.yaml"]) == 2
        assert fingerprint == compute_fingerprint(
            hashlib.sha256(t.encode()).hexdigest() for t in ("alpha", "beta", "gamma"))


# ---------------------------------------------------------------------------
# 8b. Restamp: stamp legacy collections in place (no re-embedding)
# ---------------------------------------------------------------------------


class TestRestamp:

    def _legacy_base(self, project):
        """A develop collection with NO content_hash and NO embedding_model."""
        base = project["db"].get_or_create_collection("repoA_develop")
        for c in BASE_CHUNKS:
            base.store[c["id"]] = {
                "document": c["text"],
                "metadata": {"file_path": c["metadata"]["file_path"],
                             "repo": "repoA", "branch": "develop"},
                "embedding": _fake_embedding(c["text"]),
                "inferred": False,
            }
        return base

    def test_restamp_adds_hash_and_model_without_reembedding(self, project):
        from scripts.populate_chromadb import restamp
        base = self._legacy_base(project)
        orig = {cid: rec["embedding"] for cid, rec in base.store.items()}

        result = restamp("oc", ["repoA_develop"], project["root"])

        assert result["restamped"] == ["repoA_develop"]
        for cid, rec in base.store.items():
            assert rec["metadata"]["embedding_model"] == EMBEDDING_MODEL_NAME
            assert rec["metadata"]["content_hash"] == hashlib.sha256(
                rec["document"].encode()).hexdigest()
            assert rec["embedding"] == orig[cid]   # embeddings untouched
            assert rec["inferred"] is False        # never re-embedded

    def test_restamp_is_idempotent(self, project):
        from scripts.populate_chromadb import restamp
        self._legacy_base(project)
        restamp("oc", ["repoA_develop"], project["root"])
        again = restamp("oc", ["repoA_develop"], project["root"])
        assert again["restamped"] == []
        assert "repoA_develop" in again["skipped"]

    def test_restamp_refuses_different_model(self, project, capsys):
        from scripts.populate_chromadb import restamp
        base = project["db"].get_or_create_collection("repoA_develop")
        base.store["b1"] = {
            "document": "x",
            "metadata": {"embedding_model": "old-model-v0", "content_hash": "h"},
            "embedding": [0.0], "inferred": False,
        }
        result = restamp("oc", ["repoA_develop"], project["root"])
        assert result["restamped"] == []
        assert "DIFFERENT model" in capsys.readouterr().out

    def test_restamp_preserves_existing_content_hash(self, project):
        from scripts.populate_chromadb import restamp
        base = project["db"].get_or_create_collection("repoA_develop")
        base.store["b1"] = {
            "document": "alpha content",
            "metadata": {"file_path": "svc/f.yaml", "content_hash": "PRESET"},
            "embedding": [0.0], "inferred": False,
        }
        restamp("oc", ["repoA_develop"], project["root"])
        assert base.store["b1"]["metadata"]["content_hash"] == "PRESET"
        assert base.store["b1"]["metadata"]["embedding_model"] == EMBEDDING_MODEL_NAME

    def test_overlay_builds_after_restamping_legacy_base(self, project):
        """The whole point: a legacy base can't overlay until restamped."""
        from scripts.populate_chromadb import restamp
        self._legacy_base(project)
        _write_chunks(project["vectors"], "repoA_release_1", BRANCH_CHUNKS)

        restamp("oc", ["repoA_develop"], project["root"])
        _run_populate(project)  # dedup on via config

        assert load_manifest(project["vectors"], "repoA_release_1") is not None
        release = project["db"].collections["repoA_release_1"]
        # only divergent chunks stored -> proves overlay (not full) was built
        assert set(release.store.keys()) == {"r3", "r4", "r5"}


# ---------------------------------------------------------------------------
# 8c. Swap-copy resilience (transient ChromaDB errors reading fresh staging)
# ---------------------------------------------------------------------------


class TestSwapCopyResilience:

    class _FlakyReadCollection(FakeCollection):
        """Paged get() fails fail_times, then works -- mimics an uncompacted
        staging collection throwing 'hnsw segment reader: Nothing found'."""

        def __init__(self, name, fail_times):
            super().__init__(name)
            self.fail_times = fail_times

        def get(self, ids=None, **kwargs):
            if ids is None and self.fail_times > 0:
                self.fail_times -= 1
                raise RuntimeError(
                    "Error executing plan: Internal error: Error finding id")
            return super().get(ids=ids, **kwargs)

    def test_transient_staging_read_is_retried(self, monkeypatch):
        from scripts.populate_chromadb import _copy_collection_records
        monkeypatch.setattr(time, "sleep", lambda s: None)

        src = self._FlakyReadCollection("repoA_release_1__staging", fail_times=1)
        src.upsert(ids=["a", "b"], documents=["x", "y"],
                   metadatas=[{"file_path": "f"}, {"file_path": "f"}],
                   embeddings=[[0.1], [0.2]])
        dst = FakeCollection("repoA_release_1")

        copied = _copy_collection_records(src, dst, batch_size=10)

        assert copied == 2
        assert set(dst.store.keys()) == {"a", "b"}

    def test_persistent_staging_error_raises_to_outer_handler(self, monkeypatch):
        """If the staging read never recovers, it raises -> the populate loop
        logs the collection as failed and leaves no manifest (rerun heals)."""
        from scripts.populate_chromadb import _copy_collection_records
        monkeypatch.setattr(time, "sleep", lambda s: None)

        src = self._FlakyReadCollection("s__staging", fail_times=99)
        src.upsert(ids=["a"], documents=["x"], metadatas=[{}], embeddings=[[0.1]])

        with pytest.raises(Exception):
            _copy_collection_records(src, FakeCollection("s"), batch_size=10)


# ---------------------------------------------------------------------------
# 9. Integration: end-to-end base drift
# ---------------------------------------------------------------------------


class TestBaseDriftIntegration:

    def test_branch_query_survives_base_drift(self, project, qm):
        """Build overlay, mutate base, repopulate -- the branch query must
        still return the branch's (old) version of the drifted file."""
        _seed_standard(project)
        _run_populate(project)

        # Sanity: f_shared.yaml served for the branch before drift
        results = qm.query_memory("oc", "beta content", branch="release_1", top_k=20)
        shared = [r for r in results if r["file_path"] == "svc/f_shared.yaml"]
        assert shared

        # develop moves ahead on f_shared.yaml; the branch does not
        _drift_base(project, "b2", "beta content V2 NEWER", "svc/f_shared.yaml")
        _run_populate(project)
        # BM25's process-lifetime cache predates the drift (pre-existing
        # behavior, untouched by overlays) -- clear it like a fresh process
        qm._bm25_cache.clear()

        results = qm.query_memory("oc", "beta content", branch="release_1", top_k=20)
        shared = [r for r in results if r["file_path"] == "svc/f_shared.yaml"]
        assert shared
        texts = {r["text"] for r in shared}
        # The branch's version, never the drifted base version
        assert "beta content V2 NEWER" not in texts
        assert "beta content" in texts
        assert all("inherited_from" not in r for r in shared)

        # The default branch itself sees the new content
        develop = qm.query_memory("oc", "beta content", branch="develop", top_k=20)
        assert any(r["text"] == "beta content V2 NEWER" for r in develop)
