"""Synthetic checks for nightly stage boundaries; no checkout or model needed."""

import json
from threading import Barrier
from unittest.mock import Mock

import pytest

from scripts import sync_kb as sync


@pytest.fixture
def job(tmp_path, monkeypatch):
    repo = tmp_path / "sample"
    repo.mkdir()
    config = tmp_path / "clients" / "example" / "repos.yaml"
    config.parent.mkdir(parents=True)
    config.write_text(json.dumps({"repos": [
        {"name": "sample", "path": str(repo), "branches": ["main"]},
    ]}), encoding="utf-8")
    monkeypatch.setattr(sync, "_git_head_commit", lambda *_: "abc")
    monkeypatch.setattr(sync, "_git_changed_files", lambda *_: ["app.yaml"])
    return lambda **options: sync.sync_client(
        "example", project_root=tmp_path, auto_yes=True, skip_hti=True, **options
    )


@pytest.mark.parametrize("failure", [{"skipped_lock": True}, {"collections_failed": 1}])
def test_incomplete_population_retries_after_json_exists(job, tmp_path, monkeypatch, failure):
    from ingest import crawl_repos
    from scripts import populate_chromadb

    vectors = tmp_path / "memory" / "example" / "vectors"
    vectors.mkdir(parents=True)

    def chunk(**kwargs):
        assert kwargs["chunks_only"]
        (vectors / "sample_main.json").write_text("[]", encoding="utf-8")
        return {}

    monkeypatch.setattr(crawl_repos, "crawl", chunk)
    populate = Mock(side_effect=[failure, {"collections_done": 1}])
    monkeypatch.setattr(populate_chromadb, "populate", populate)
    assert job()["errors"] == 1
    state = sync._load_state("example", tmp_path)["sample/main"]
    assert state.get("pending_population") and "commit" not in state
    assert job()["synced"] == 1
    assert job()["skipped"] == 1
    assert populate.call_count == 2
    state = sync._load_state("example", tmp_path)["sample/main"]
    assert state["commit"] == "abc" and not state.get("pending_population")


def test_prepare_failure_does_not_mark_indexed(job, tmp_path, monkeypatch):
    monkeypatch.setattr(sync, "_git_fetch", lambda *_: False)
    assert job(fetch_only=True)["errors"] == 1
    assert not sync._state_path("example", tmp_path).exists()


def test_parallel_workers_check_their_own_revision(job, tmp_path, monkeypatch):
    from ingest import crawl_repos

    config = tmp_path / "clients" / "example" / "repos.yaml"
    data = json.loads(config.read_bytes())
    heads = {"main": "base", "release": "tip", "moving": "before"}
    data["repos"][0]["branches"] = list(heads)
    config.write_text(json.dumps(data), encoding="utf-8")
    vectors = tmp_path / "memory" / "example" / "vectors"
    vectors.mkdir(parents=True)
    for branch in heads:
        (vectors / f"sample_{branch}.json").write_text("[]", encoding="utf-8")
    barrier = Barrier(3, timeout=10)

    def crawl(*, branches, **kwargs):
        if branches == ["moving"]:
            heads["moving"] = "after"
        barrier.wait()
        return {}

    monkeypatch.setattr(sync, "_git_head_commit", lambda _, branch: heads[branch])
    monkeypatch.setattr(crawl_repos, "crawl", crawl)
    result = job(max_workers=3)
    assert result["synced"] == 2 and result["errors"] == 1
    state = sync._load_state("example", tmp_path)
    assert {k: v["commit"] for k, v in state.items()} == {
        "sample/main": "base", "sample/release": "tip",
    }


@pytest.mark.parametrize("paths", [[], ["changed.yaml"], None])
def test_release_sync_uses_only_verified_base_delta(tmp_path, monkeypatch, paths):
    from ingest import crawl_repos, release_delta
    from scripts import populate_chromadb

    repo = tmp_path / "sample"
    repo.mkdir()
    config = tmp_path / "clients" / "example" / "repos.yaml"
    config.parent.mkdir(parents=True)
    config.write_text(json.dumps({"dedup_branches": True, "repos": [{
        "name": "sample", "path": str(repo), "default_branch": "develop",
        "branches": ["develop", "release"],
    }]}), encoding="utf-8")
    sync._save_state("example", {"sample/develop": {"commit": "base"}}, tmp_path)
    monkeypatch.setattr(sync, "_git_head_commit", lambda _, b: "base" if b == "develop" else "tip")
    monkeypatch.setattr(sync, "_git_changed_files", lambda *_: ["shared.yaml", "changed.yaml"])
    diff = Mock(return_value=paths)
    monkeypatch.setattr(release_delta, "release_delta", diff)
    monkeypatch.setattr(populate_chromadb, "prepare_release", lambda *_: "verified")
    crawl = Mock(return_value={"skipped_branches": []})
    monkeypatch.setattr(crawl_repos, "crawl", crawl)
    populate = Mock(return_value={"collections_done": 1})
    monkeypatch.setattr(populate_chromadb, "populate", populate)
    result = sync.sync_client("example", project_root=tmp_path, auto_yes=True, skip_hti=True)
    assert result["synced"] == 1 and result["skipped"] == 1
    diff.assert_called_once_with(repo, "base", "tip")
    assert crawl.call_args.kwargs["embed_changed_files"] == paths
    assert crawl.call_args.kwargs["stage_delta"] is (paths is not None)
    expected = None if paths is None else {"sample_release": (paths, "verified")}
    assert populate.call_args.kwargs["delta_files_by_collection"] == expected
