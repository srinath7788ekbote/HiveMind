"""Synthetic branch crawls; never run git, load client configs or embed vectors."""

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Barrier, Event
from unittest.mock import Mock

import pytest

from ingest import crawl_repos as crawler


@pytest.fixture
def memory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    repos = []
    for name in ("alpha", "beta"):
        repo = tmp_path / name
        repo.mkdir()
        (repo / "keep.tf").touch()
        repos.append({"name": name, "path": str(repo), "branches": ["main"]})
    monkeypatch.setattr(crawler, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(crawler, "_load_config", lambda _: {"repos": repos})
    monkeypatch.setattr(crawler, "get_current_branch", Mock(return_value="main"))
    monkeypatch.setattr(crawler, "get_head_hash", Mock(return_value="abc"))
    monkeypatch.setattr(crawler, "has_uncommitted_changes", Mock(return_value=False))
    monkeypatch.setattr(crawler, "checkout_branch", Mock(return_value=True))
    monkeypatch.setattr(crawler, "embed_repo", Mock(return_value={}))
    monkeypatch.setattr(crawler, "extract_relationships", Mock(return_value=[]))
    monkeypatch.setattr(crawler, "build_profile", Mock())
    return tmp_path / "memory" / "fixture"


def _crawl(repo: str = "alpha", **kwargs: object) -> dict:
    return crawler.crawl("fixture", "unused", repo_name_filter=repo, **kwargs)


def _edge(name: str, branch: str = "main") -> dict:
    return {"source": name, "target": "target", "repo": "alpha", "branch": branch,
            "file": name, "edge_type": "uses"}


def test_deletion_only_keeps_unaffected_files_and_branches(
    memory: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    memory.mkdir(parents=True)
    entities = memory / "entities.json"
    graph = memory / "graph.sqlite"
    rows = [_edge("keep.tf"), _edge(r"src\gone.tf"), _edge(r"src\gone.tf", "release")]
    entities.write_text(json.dumps(rows), encoding="utf-8")
    crawler.save_to_graph_db(rows, str(graph))
    monkeypatch.setattr(crawler, "classify_directory", Mock(side_effect=AssertionError))

    result = _crawl(changed_files=["src/gone.tf"])

    assert result["total_files"] == 0
    crawler.extract_relationships.assert_not_called()
    assert crawler.embed_repo.call_args.kwargs["changed_files"] == ["src/gone.tf"]
    assert json.loads(entities.read_text(encoding="utf-8")) == [rows[0], rows[2]]
    with closing(sqlite3.connect(graph)) as db:
        assert db.execute("SELECT file, json_extract(metadata, '$.branch') FROM edges ORDER BY id").fetchall() == [
            ("keep.tf", "main"), (r"src\gone.tf", "release"),
        ]


def test_empty_change_list_does_not_rebuild_indexes(memory: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(crawler, "classify_directory", Mock(side_effect=AssertionError))
    _crawl(changed_files=[])
    assert crawler.embed_repo.call_args.kwargs["changed_files"] == []
    crawler.extract_relationships.assert_not_called()
    assert not list(memory.iterdir())


def test_changed_file_replaces_prior_edges_without_rescanning(memory: Path) -> None:
    memory.mkdir(parents=True)
    graph = memory / "graph.sqlite"
    crawler.save_to_graph_db([_edge("keep.tf"), _edge("other.tf")], str(graph))
    crawler.extract_relationships.return_value = [{**_edge("keep.tf"), "target": "updated"}]

    _crawl(changed_files=["keep.tf"])

    files = crawler.extract_relationships.call_args.kwargs["file_classifications"]
    assert [row["relative_path"] for row in files] == ["keep.tf"]
    assert crawler.embed_repo.call_args.kwargs["changed_files"] == ["keep.tf"]
    with closing(sqlite3.connect(graph)) as db:
        assert db.execute("SELECT file, target FROM edges ORDER BY file").fetchall() == [
            ("keep.tf", "updated"), ("other.tf", "target"),
        ]


def test_empty_vector_delta_still_builds_complete_release_graph(memory: Path) -> None:
    crawler.extract_relationships.return_value = [_edge("keep.tf")]
    result = _crawl(branches=["release"], chunks_only=True, embed_changed_files=[],
                    replace_snapshot=True, stage_delta=True)
    assert result["total_edges"] == result["total_entities"] == 1
    crawler.extract_relationships.assert_called_once_with(str(memory.parents[1] / "alpha"))
    args = crawler.embed_repo.call_args.kwargs
    assert args["changed_files"] == []
    assert args["replace_snapshot"] and args["stage_delta"] and args["skip_embed"]
    assert json.loads((memory / "entities.json").read_text(encoding="utf-8"))[0]["file"] == "keep.tf"


@pytest.mark.parametrize("dirty", [True, False])
def test_skipped_checkouts_never_seed_state(memory: Path, dirty: bool) -> None:
    crawler.has_uncommitted_changes.return_value = dirty
    crawler.checkout_branch.return_value = False
    result = crawler.crawl("fixture", "unused", branches=["main", "release"])
    assert result["skipped_branches"] == ["alpha/release", "beta/release"]
    assert set(json.loads((memory / "sync_state.json").read_text(encoding="utf-8"))) == {
        "alpha/main", "beta/main",
    }
    assert set(json.loads((memory / "branch_index.json").read_text(encoding="utf-8"))) == {
        "alpha:main", "beta:main",
    }


def test_independent_repositories_overlap_and_merge_shared_indexes(memory: Path) -> None:
    overlap = Barrier(2, timeout=5)

    def embed(**kwargs: object) -> dict:
        overlap.wait()
        return {}

    crawler.embed_repo.side_effect = embed
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(_crawl, ("alpha", "beta")))
    assert not any(result["skipped_branches"] for result in results)
    assert set(json.loads((memory / "branch_index.json").read_text(encoding="utf-8"))) == {
        "alpha:main", "beta:main",
    }
    rows = json.loads((memory / "entities.json").read_text(encoding="utf-8"))
    assert {row["repo"] for row in rows} == {"alpha", "beta"}


def test_same_repo_restores_before_next_checkout_even_on_failure(memory: Path) -> None:
    entered, resume, second_started = Event(), Event(), Event()

    def embed(branch: str, **kwargs: object) -> dict:
        if branch == "one":
            entered.set()
            assert resume.wait(5)
            raise RuntimeError("failed")
        return {}

    def second() -> dict:
        second_started.set()
        return _crawl(branches=["two"])

    crawler.embed_repo.side_effect = embed
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(_crawl, branches=["one"])
        assert entered.wait(5)
        next_call = pool.submit(second)
        assert second_started.wait(5)
        resume.set()
        with pytest.raises(RuntimeError, match="failed"):
            first.result()
        assert next_call.result()["skipped_branches"] == []
    assert [c.args[1] for c in crawler.checkout_branch.call_args_list] == ["one", "main", "two", "main"]
