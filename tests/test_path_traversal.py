"""
End-to-end path-traversal / containment tests for the file tools
(read_file, write_file, propose_edit) and the query_memory scaffolding
guard.

These are the regression tests for the S1/S2/S3/S6 hardening: a
malicious file_path or branch must never read or write outside the repo,
and querying a nonexistent client must not create a junk memory dir.
"""

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))


class _RepoFixture(unittest.TestCase):
    """Temp project root with one client + one repo on disk."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

        self.repo = self.root / "repos" / "myrepo"
        (self.repo / "sub").mkdir(parents=True)
        (self.repo / "sub" / "ok.yaml").write_text("a: 1", encoding="utf-8")

        # A secret file OUTSIDE the repo that traversal might target
        self.secret = self.root / "secret.txt"
        self.secret.write_text("TOP SECRET", encoding="utf-8")

        client_dir = self.root / "clients" / "c1"
        client_dir.mkdir(parents=True)
        (client_dir / "repos.yaml").write_text(
            f"repos:\n  - name: myrepo\n    path: {self.repo.as_posix()}\n",
            encoding="utf-8",
        )


class TestReadFileContainment(_RepoFixture):
    def test_reads_valid_path(self):
        import tools.read_file as rf
        with patch.object(rf, "PROJECT_ROOT", self.root), \
             patch.object(rf, "query_memory", return_value=[]):
            result = rf.read_file("c1", "myrepo", "sub/ok.yaml")
        self.assertIn("a: 1", result["content"])

    def test_traversal_is_blocked(self):
        import tools.read_file as rf
        with patch.object(rf, "PROJECT_ROOT", self.root), \
             patch.object(rf, "query_memory", return_value=[]):
            result = rf.read_file("c1", "myrepo", "../../secret.txt")
        self.assertNotIn("TOP SECRET", result.get("content", ""))
        self.assertIn("rejected", result.get("note", "").lower())

    def test_absolute_path_is_blocked(self):
        import tools.read_file as rf
        with patch.object(rf, "PROJECT_ROOT", self.root), \
             patch.object(rf, "query_memory", return_value=[]):
            result = rf.read_file("c1", "myrepo", str(self.secret))
        self.assertNotIn("TOP SECRET", result.get("content", ""))

    def test_rooted_path_is_blocked(self):
        import tools.read_file as rf
        with patch.object(rf, "PROJECT_ROOT", self.root), \
             patch.object(rf, "query_memory", return_value=[]):
            result = rf.read_file("c1", "myrepo", "/etc/passwd")
        self.assertEqual(result.get("content", ""), "")
        self.assertIn("rejected", result.get("note", "").lower())

    def test_option_like_branch_is_blocked(self):
        import tools.read_file as rf
        with patch.object(rf, "PROJECT_ROOT", self.root), \
             patch.object(rf, "query_memory", return_value=[]):
            result = rf.read_file("c1", "myrepo", "sub/ok.yaml",
                                  branch="--output=/tmp/pwn")
        self.assertIn("branch rejected", result.get("note", "").lower())


class TestWriteFileContainment(_RepoFixture):
    def _fake_git(self, repo_path, args, **kw):
        # rev-parse --verify must "fail" so no counter suffix loop; all
        # other git calls succeed without touching a real repo.
        if args[:1] == ["rev-parse"]:
            return 1, "", "not found"
        return 0, "", ""

    def test_writes_valid_path(self):
        import tools.write_file as wf
        with patch.object(wf, "PROJECT_ROOT", self.root), \
             patch.object(wf, "run_git", side_effect=self._fake_git):
            result = wf.write_file("c1", "myrepo", "main",
                                   "sub/new.yaml", "hello: world")
        written = self.repo / "sub" / "new.yaml"
        self.assertTrue(written.exists())
        self.assertEqual(result["file_written"], "sub/new.yaml")

    def test_traversal_write_is_blocked(self):
        import tools.write_file as wf
        from sync.repo_resolver import PathTraversalError
        target = self.root / "pwned.txt"
        with patch.object(wf, "PROJECT_ROOT", self.root), \
             patch.object(wf, "run_git", side_effect=self._fake_git):
            with self.assertRaises(PathTraversalError):
                wf.write_file("c1", "myrepo", "main",
                              "../../pwned.txt", "owned")
        self.assertFalse(target.exists())

    def test_option_injection_branch_is_blocked(self):
        import tools.write_file as wf
        from sync.repo_resolver import InvalidRefError
        with patch.object(wf, "PROJECT_ROOT", self.root), \
             patch.object(wf, "run_git", side_effect=self._fake_git):
            with self.assertRaises(InvalidRefError):
                wf.write_file("c1", "myrepo", "--force",
                              "sub/new.yaml", "x")

    def test_fuzzy_repo_name_rejected_for_write(self):
        import tools.write_file as wf
        with patch.object(wf, "PROJECT_ROOT", self.root), \
             patch.object(wf, "run_git", side_effect=self._fake_git):
            with self.assertRaises(ValueError):
                # "repo" is a substring of "myrepo" — must NOT auto-resolve
                wf.write_file("c1", "repo", "main", "sub/new.yaml", "x")


class TestProposeEditContainment(_RepoFixture):
    def test_traversal_apply_is_blocked(self):
        import tools.propose_edit as pe
        target = self.root / "pwned2.txt"
        with patch.object(pe, "PROJECT_ROOT", self.root), \
             patch.object(pe, "hm_read_file",
                          return_value={"content": "", "source": "none"}):
            result = pe.propose_edit(
                client="c1", repo="myrepo", file_path="../../pwned2.txt",
                branch="feat/x", description="d",
                proposed_changes="owned", auto_apply=True,
            )
        self.assertFalse(target.exists())
        self.assertEqual(result["action"], "blocked")


class TestQueryMemoryNoScaffolding(unittest.TestCase):
    def test_query_nonexistent_client_creates_no_dir(self):
        import tools.query_memory as qm
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            with patch.object(qm, "PROJECT_ROOT", root):
                qm._bm25_cache.clear()
                qm._chromadb_clients.clear()
                qm._chromadb_collections.clear()
                results = qm.query_memory("ghost_client_xyz", "anything")
            self.assertEqual(results, [])
            # The key assertion: no memory/<client>/vectors scaffolded
            self.assertFalse((root / "memory" / "ghost_client_xyz").exists())
        qm._bm25_cache.clear()
        qm._chromadb_clients.clear()
        qm._chromadb_collections.clear()


if __name__ == "__main__":
    unittest.main()
