"""
Unit tests — cross-branch content dedup in tools/query_memory.py

An all-branch query fans out over every branch collection, so a file that
is unchanged across branches returns once per branch with distinct chunk
ids. These tests lock in that such exact-content duplicates collapse to a
single representative (freeing top-k slots for other files), while genuinely
distinct chunks of the same file are preserved.
"""

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from tools.query_memory import _dedup_by_content, query_memory


def _r(repo, fp, text, branch="main", rel=90.0):
    return {
        "repo": repo, "file_path": fp, "text": text, "branch": branch,
        "relevance_pct": rel,
        "source_citation": f"[Source: {fp} | repo: {repo} | branch: {branch}]",
    }


class TestDedupByContent(unittest.TestCase):

    def test_collapses_identical_cross_branch(self):
        results = [
            _r("repoA", "f.yaml", "same body", branch="main"),
            _r("repoA", "f.yaml", "same body", branch="release_26_8"),
            _r("repoA", "f.yaml", "same body", branch="release_26_9"),
        ]
        out = _dedup_by_content(results)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["branch"], "main")  # first/best kept
        self.assertEqual(
            set(out[0]["also_in_branches"]), {"release_26_8", "release_26_9"}
        )

    def test_keeps_distinct_chunks_of_same_file(self):
        results = [
            _r("repoA", "f.yaml", "chunk one text"),
            _r("repoA", "f.yaml", "chunk two text"),
        ]
        out = _dedup_by_content(results)
        self.assertEqual(len(out), 2)

    def test_keeps_same_text_in_different_files(self):
        results = [
            _r("repoA", "a.yaml", "identical"),
            _r("repoA", "b.yaml", "identical"),
        ]
        self.assertEqual(len(_dedup_by_content(results)), 2)

    def test_respects_distinct_limit(self):
        results = [
            _r("repoA", f"f{i}.yaml", f"body {i}") for i in range(10)
        ]
        out = _dedup_by_content(results, limit=3)
        self.assertEqual(len(out), 3)

    def test_limit_counts_distinct_not_raw(self):
        # 6 raw rows, 2 distinct files, each duplicated 3x across branches
        results = []
        for fp in ("a.yaml", "b.yaml"):
            for br in ("main", "r1", "r2"):
                results.append(_r("repoA", fp, f"body {fp}", branch=br))
        out = _dedup_by_content(results, limit=5)
        self.assertEqual(len(out), 2)  # only 2 distinct, limit not reached

    def test_first_occurrence_is_representative(self):
        results = [
            _r("repoA", "f.yaml", "b", branch="release", rel=99.0),
            _r("repoA", "f.yaml", "b", branch="main", rel=10.0),
        ]
        out = _dedup_by_content(results)
        self.assertEqual(out[0]["branch"], "release")  # input order preserved

    def test_empty(self):
        self.assertEqual(_dedup_by_content([]), [])


class _TempVectors:
    def __enter__(self):
        self.root = Path(tempfile.mkdtemp(prefix="hivemind_dedup_"))
        self.vectors = self.root / "memory" / "dc" / "vectors"
        self.vectors.mkdir(parents=True)
        return self

    def write(self, name, chunks):
        with open(self.vectors / name, "w", encoding="utf-8") as f:
            json.dump(chunks, f)

    def __exit__(self, *exc):
        shutil.rmtree(str(self.root), ignore_errors=True)


class TestCrossBranchQueryIntegration(unittest.TestCase):
    """End-to-end: an unchanged file across branches must not monopolise top-k."""

    def test_unchanged_file_does_not_crowd_out_others(self):
        import tools.query_memory as qm

        with _TempVectors() as tv:
            # Same "readme" text repeated across 5 branches (identical content),
            # plus one distinct target chunk that mentions the query terms.
            readme = "deploy audit service general notes and overview here"
            for i, br in enumerate(("main", "r1", "r2", "r3", "r4")):
                tv.write(f"repo_{br}.json", [{
                    "id": f"readme:{br}:0",
                    "text": readme,
                    "metadata": {"file_path": "docs/README.md", "repo": "repo",
                                 "branch": br, "chunk_index": 0,
                                 "file_type": "markdown"},
                }])
            tv.write("repo_target.json", [{
                "id": "target:main:0",
                "text": "audit service deploy replica configuration details",
                "metadata": {"file_path": "audit/config.yaml", "repo": "repo",
                             "branch": "main", "chunk_index": 0,
                             "file_type": "yaml"},
            }])

            qm._bm25_cache.clear()
            with patch.object(qm, "PROJECT_ROOT", tv.root):
                results = query_memory("dc", "audit service deploy", top_k=5)
            qm._bm25_cache.clear()

            files = [r["file_path"] for r in results]
            # The README collapses to a single entry despite 5 branch copies
            self.assertEqual(files.count("docs/README.md"), 1)
            # ...so the distinct target file has room to appear
            self.assertIn("audit/config.yaml", files)


if __name__ == "__main__":
    unittest.main()
