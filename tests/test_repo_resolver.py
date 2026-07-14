"""
Tests for sync/repo_resolver.py — shared repo resolution, path
containment, and git ref validation.

Validates:
    - ensure_within_repo: allows repo-relative paths, rejects traversal,
      absolute, rooted, drive-relative, and empty paths
    - validate_ref: allows normal branch names, rejects option injection
      and malformed refnames
    - find_repo_path: exact match, fuzzy auto-resolve (read mode),
      exact-only enforcement (write mode), error suggestions
"""

import sys
import tempfile
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from sync.repo_resolver import (
    ensure_within_repo,
    find_repo_path,
    validate_ref,
    PathTraversalError,
    InvalidRefError,
)


# ---------------------------------------------------------------------------
# Path containment
# ---------------------------------------------------------------------------

class TestEnsureWithinRepo(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.repo = Path(self._tmp.name) / "repo"
        (self.repo / "sub").mkdir(parents=True)
        (self.repo / "sub" / "file.yaml").write_text("x: 1", encoding="utf-8")

    def test_allows_simple_relative_path(self):
        resolved = ensure_within_repo(str(self.repo), "sub/file.yaml")
        self.assertEqual(resolved, (self.repo / "sub" / "file.yaml").resolve())

    def test_allows_nonexistent_relative_path(self):
        # write_file targets may not exist yet
        resolved = ensure_within_repo(str(self.repo), "new/dir/file.txt")
        self.assertTrue(str(resolved).startswith(str(self.repo.resolve())))

    def test_allows_internal_dotdot_that_stays_inside(self):
        resolved = ensure_within_repo(str(self.repo), "sub/../sub/file.yaml")
        self.assertEqual(resolved, (self.repo / "sub" / "file.yaml").resolve())

    def test_rejects_parent_traversal(self):
        with self.assertRaises(PathTraversalError):
            ensure_within_repo(str(self.repo), "../outside.txt")

    def test_rejects_deep_traversal(self):
        with self.assertRaises(PathTraversalError):
            ensure_within_repo(str(self.repo), "sub/../../../../etc/passwd")

    def test_rejects_absolute_path(self):
        outside = str(Path(self._tmp.name) / "outside.txt")
        with self.assertRaises(PathTraversalError):
            ensure_within_repo(str(self.repo), outside)

    def test_rejects_rooted_path(self):
        # "/x" is rooted on both platforms; on Windows a join would jump
        # to the drive root, escaping the repo
        with self.assertRaises(PathTraversalError):
            ensure_within_repo(str(self.repo), "/etc/passwd")

    @unittest.skipUnless(sys.platform == "win32", "drive-relative is Windows-only")
    def test_rejects_drive_relative_path(self):
        with self.assertRaises(PathTraversalError):
            ensure_within_repo(str(self.repo), "C:evil.txt")

    def test_rejects_empty_path(self):
        with self.assertRaises(PathTraversalError):
            ensure_within_repo(str(self.repo), "")

    def test_rejects_whitespace_path(self):
        with self.assertRaises(PathTraversalError):
            ensure_within_repo(str(self.repo), "   ")


# ---------------------------------------------------------------------------
# Ref validation
# ---------------------------------------------------------------------------

class TestValidateRef(unittest.TestCase):
    def test_allows_common_branch_names(self):
        for ref in ("main", "master", "develop", "release_26_9",
                    "feat/add-parsers", "fix/deploy-timeout-2",
                    "hotfix/x.y", "release/26.9"):
            self.assertEqual(validate_ref(ref), ref)

    def test_rejects_option_injection(self):
        for ref in ("-b", "--force", "-d", "--delete"):
            with self.assertRaises(InvalidRefError):
                validate_ref(ref)

    def test_rejects_revision_operators(self):
        for ref in ("a..b", "a...b", "HEAD@{1}", "main@{upstream}"):
            with self.assertRaises(InvalidRefError):
                validate_ref(ref)

    def test_rejects_forbidden_characters(self):
        for ref in ("a b", "a\tb", "a~1", "a^2", "a:b", "a?b", "a*b",
                    "a[b", "a\\b", "a\nb"):
            with self.assertRaises(InvalidRefError):
                validate_ref(ref)

    def test_rejects_malformed(self):
        for ref in ("", "  ", ".hidden", "/leading", "trailing/",
                    "branch.lock", "branch."):
            with self.assertRaises(InvalidRefError):
                validate_ref(ref)


# ---------------------------------------------------------------------------
# Repo resolution
# ---------------------------------------------------------------------------

class TestFindRepoPath(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        client_dir = self.root / "clients" / "testclient"
        client_dir.mkdir(parents=True)
        (client_dir / "repos.yaml").write_text(
            "repos:\n"
            "  - name: alpha-pipelines\n"
            "    path: C:/repos/alpha-pipelines\n"
            "    type: cicd\n"
            "    platform: harness\n"
            "  - name: alpha-terraform\n"
            "    path: C:/repos/alpha-terraform\n"
            "    type: infrastructure\n"
            "    platform: terraform\n"
            "  - name: beta\n"
            "    path: C:/repos/beta\n",
            encoding="utf-8",
        )

    def test_exact_match_resolves(self):
        path = find_repo_path("testclient", "beta", project_root=self.root)
        self.assertEqual(path, "C:/repos/beta")

    def test_exact_match_resolves_in_strict_mode(self):
        path = find_repo_path("testclient", "alpha-terraform",
                              project_root=self.root, allow_fuzzy=False)
        self.assertEqual(path, "C:/repos/alpha-terraform")

    def test_single_fuzzy_match_resolves_in_read_mode(self):
        path = find_repo_path("testclient", "pipelines",
                              project_root=self.root, allow_fuzzy=True)
        self.assertEqual(path, "C:/repos/alpha-pipelines")

    def test_fuzzy_match_rejected_in_write_mode(self):
        with self.assertRaises(ValueError) as ctx:
            find_repo_path("testclient", "pipelines",
                           project_root=self.root, allow_fuzzy=False)
        self.assertIn("exact name required", str(ctx.exception))
        self.assertIn("alpha-pipelines", str(ctx.exception))  # suggestion

    def test_ambiguous_fuzzy_with_type_hint_resolves_in_read_mode(self):
        path = find_repo_path("testclient", "alpha",
                              project_root=self.root, allow_fuzzy=True,
                              file_path="layer_1/main.tf")
        self.assertEqual(path, "C:/repos/alpha-terraform")

    def test_unknown_repo_raises_with_available_list(self):
        with self.assertRaises(ValueError) as ctx:
            find_repo_path("testclient", "zzz-not-there",
                           project_root=self.root)
        self.assertIn("beta", str(ctx.exception))

    def test_missing_client_raises_file_not_found(self):
        with self.assertRaises(FileNotFoundError):
            find_repo_path("ghost", "beta", project_root=self.root)


if __name__ == "__main__":
    unittest.main()
