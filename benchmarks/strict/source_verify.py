"""Read-only source verification for StrictDataset / GoldQuestion.

Verifies that recorded source_snapshot SHAs and required_evidence files
are accessible in configured repo paths without performing any checkout.
Uses git plumbing commands (rev-parse, cat-file, show) only.

Branch policy: a fetched ``origin/<branch>`` ref is authoritative when it
exists; otherwise the local branch ref is used. Fingerprints cover UTF-8
source text with CRLF/CR normalized to LF, not raw Git blob bytes.

Status per question:
- VALID: all checks pass (branch exists, commit is tip, files present,
  line ranges valid, fingerprints match)
- STALE: commit missing, tip drift, file missing, line out of range,
  or fingerprint mismatch
- BLOCKED: repo path not configured, or branch does not exist in repo
"""

from __future__ import annotations

import hashlib
import subprocess
from dataclasses import dataclass
from typing import Mapping


GIT_TIMEOUT_SECONDS = 30


class GitExecutionError(RuntimeError):
    """Raised when Git cannot safely answer a source-verification query."""


# ---------------------------------------------------------------------------
# Result models (frozen/immutable)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class QuestionStatus:
    """Verification status for a single gold question."""

    question_id: str
    status: str  # "VALID" | "STALE" | "BLOCKED"
    reason: str
    refresh_available: bool = False


@dataclass(frozen=True, slots=True)
class SourceVerificationResult:
    """Immutable aggregate result of verifying an entire dataset."""

    statuses: tuple[QuestionStatus, ...]
    valid_count: int
    stale_count: int
    blocked_count: int


# ---------------------------------------------------------------------------
# Internal git helpers (no shell, Windows-safe)
# ---------------------------------------------------------------------------


def _git_run(repo_path: str, *args: str) -> subprocess.CompletedProcess[str]:
    """Run a git command in repo_path, no shell."""
    try:
        return subprocess.run(
            ["git", "-C", repo_path, *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=GIT_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise GitExecutionError(str(exc)) from exc


def _ensure_repository(repo_path: str) -> None:
    result = _git_run(repo_path, "rev-parse", "--git-dir")
    if result.returncode != 0:
        detail = result.stderr.strip() or "not a Git repository"
        raise GitExecutionError(detail)


def _resolve_ref(repo_path: str, ref: str) -> str | None:
    result = _git_run(repo_path, "rev-parse", "--verify", ref)
    return result.stdout.strip() if result.returncode == 0 else None


def _get_branch_tip(repo_path: str, branch: str) -> str | None:
    """Get a branch tip, preferring the fetched origin ref when present."""
    remote_tip = _resolve_ref(repo_path, f"refs/remotes/origin/{branch}")
    local_tip = _resolve_ref(repo_path, f"refs/heads/{branch}")
    return remote_tip or local_tip


def _commit_exists(repo_path: str, sha: str) -> bool:
    """Verify recorded SHA commit exists via git cat-file -e."""
    result = _git_run(repo_path, "cat-file", "-e", f"{sha}^{{commit}}")
    return result.returncode == 0


def _get_file_content(repo_path: str, sha: str, file_path: str) -> str | None:
    """Retrieve file content at a specific commit via git show."""
    result = _git_run(repo_path, "show", f"{sha}:{file_path}")
    if result.returncode != 0:
        return None
    return result.stdout


def _compute_fingerprint(content: str, line_start: int | None, line_end: int | None) -> str:
    """Compute SHA256 fingerprint.

    If line_start/line_end specified: fingerprint of selected lines text
    (1-indexed, inclusive, joined with newlines, trailing newline preserved).
    Otherwise: fingerprint of whole file with normalized line endings.

    Normalization: replace \\r\\n and \\r with \\n for whole-file mode.
    For line selection: lines are already split on \\n boundaries after
    normalization.
    """
    normalized = content.replace("\r\n", "\n").replace("\r", "\n")
    if line_start is not None and line_end is not None:
        lines = normalized.splitlines(keepends=True)
        text = "".join(lines[line_start - 1 : line_end])
    else:
        text = normalized
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Core verification logic
# ---------------------------------------------------------------------------


def _verify_question(
    question,  # GoldQuestion
    repo_paths: Mapping[str, str],
) -> QuestionStatus:
    """Verify a single GoldQuestion against configured repo paths."""
    qid = question.id

    # If model already marks question as BLOCKED, keep it BLOCKED
    # but check if branches are now available (refresh opportunity)
    if question.status == "BLOCKED":
        refresh = _check_refresh_available(question, repo_paths)
        return QuestionStatus(
            question_id=qid,
            status="BLOCKED",
            reason=question.blocked_reason or "model-marked BLOCKED",
            refresh_available=refresh,
        )

    # Phase 1: Check all scope repos have configured paths
    for repo in question.scope.repos:
        if repo not in repo_paths:
            return QuestionStatus(
                question_id=qid,
                status="BLOCKED",
                reason=f"repo '{repo}' not in configured repo_paths",
            )
        try:
            _ensure_repository(repo_paths[repo])
        except GitExecutionError as exc:
            return QuestionStatus(
                question_id=qid,
                status="BLOCKED",
                reason=f"git error for repo '{repo}': {exc}",
            )

    # Phase 2: For each repo/branch in source_snapshot, verify branch exists
    for repo in question.scope.repos:
        rpath = repo_paths[repo]
        for branch in question.scope.branches:
            if _get_branch_tip(rpath, branch) is None:
                return QuestionStatus(
                    question_id=qid,
                    status="BLOCKED",
                    reason=f"branch '{branch}' not found in repo '{repo}'",
                )

    # Phase 3: For each repo/branch, verify commit exists and is tip
    for repo in question.scope.repos:
        rpath = repo_paths[repo]
        branch_map = question.source_snapshot.get(repo, {})
        for branch, recorded_sha in branch_map.items():
            if not _commit_exists(rpath, recorded_sha):
                return QuestionStatus(
                    question_id=qid,
                    status="STALE",
                    reason=f"commit {recorded_sha[:8]} not found in repo '{repo}'",
                )
            # Active questions require SHA is branch tip
            if question.status == "ACTIVE":
                tip = _get_branch_tip(rpath, branch)
                if tip is None:
                    return QuestionStatus(
                        question_id=qid,
                        status="BLOCKED",
                        reason=f"branch '{branch}' could not be resolved in repo '{repo}'",
                    )
                if tip.lower() != recorded_sha.lower():
                    return QuestionStatus(
                        question_id=qid,
                        status="STALE",
                        reason=f"tip drift: branch '{branch}' in repo '{repo}' "
                               f"is at {tip[:8]}, recorded {recorded_sha[:8]}",
                    )

    # Phase 4: Verify each required_evidence file
    evidence_texts: list[str] = []
    for ev in question.required_evidence:
        rpath = repo_paths[ev.repo]
        sha = question.source_snapshot[ev.repo][ev.branch]

        # Retrieve file content
        content = _get_file_content(rpath, sha, ev.file_path)
        if content is None:
            return QuestionStatus(
                question_id=qid,
                status="STALE",
                reason=f"file '{ev.file_path}' not found at commit {sha[:8]} "
                       f"in repo '{ev.repo}'",
            )

        if ev.inherited_from is not None:
            inherited_sha = question.source_snapshot.get(ev.repo, {}).get(ev.inherited_from)
            if inherited_sha is None:
                return QuestionStatus(
                    question_id=qid,
                    status="STALE",
                    reason=f"inherited branch '{ev.inherited_from}' has no recorded snapshot "
                           f"for repo '{ev.repo}'",
                )
            inherited_content = _get_file_content(rpath, inherited_sha, ev.file_path)
            if inherited_content != content:
                return QuestionStatus(
                    question_id=qid,
                    status="STALE",
                    reason=f"inherited evidence '{ev.file_path}' differs between "
                           f"'{ev.branch}' and '{ev.inherited_from}'",
                )

        # Validate line range if specified
        if ev.line_start is not None and ev.line_end is not None:
            normalized = content.replace("\r\n", "\n").replace("\r", "\n")
            line_count = len(normalized.splitlines())
            if ev.line_end > line_count:
                return QuestionStatus(
                    question_id=qid,
                    status="STALE",
                    reason=f"line range {ev.line_start}-{ev.line_end} exceeds "
                           f"file length ({line_count} lines) in '{ev.file_path}'",
                )
            lines = normalized.splitlines(keepends=True)
            evidence_texts.append("".join(lines[ev.line_start - 1 : ev.line_end]))
        else:
            evidence_texts.append(content.replace("\r\n", "\n").replace("\r", "\n"))

        # Validate fingerprint if specified
        if ev.fingerprint is not None:
            computed = _compute_fingerprint(content, ev.line_start, ev.line_end)
            if computed != ev.fingerprint.lower():
                return QuestionStatus(
                    question_id=qid,
                    status="STALE",
                    reason=f"fingerprint mismatch for '{ev.file_path}': "
                           f"expected {ev.fingerprint[:8]}..., got {computed[:8]}...",
                )

    evidence_corpus = "\n".join(evidence_texts)
    for fact in question.required_facts:
        fact_corpus = evidence_corpus
        if question.category == "branch" and fact.id.startswith("branch-"):
            branch = fact.id.removeprefix("branch-")
            fact_corpus = "\n".join(
                text
                for evidence, text in zip(question.required_evidence, evidence_texts, strict=True)
                if evidence.branch == branch
            )
        if fact.match == "exact" and not any(value in fact_corpus for value in fact.accepted_values):
            return QuestionStatus(
                question_id=qid,
                status="STALE",
                reason=f"required fact '{fact.id}' is absent from required evidence",
            )

    if question.category != "negative":
        for required_set in question.required_sets:
            missing_members = [member for member in required_set.members if member not in evidence_corpus]
            if missing_members:
                return QuestionStatus(
                    question_id=qid,
                    status="STALE",
                    reason=f"required set '{required_set.id}' members are absent from required evidence: "
                           f"{missing_members}",
                )

    return QuestionStatus(question_id=qid, status="VALID", reason="all checks passed")


def _check_refresh_available(question, repo_paths: Mapping[str, str]) -> bool:
    """Check if a model-BLOCKED question's branches are now available."""
    for repo in question.scope.repos:
        if repo not in repo_paths:
            return False
        rpath = repo_paths[repo]
        try:
            _ensure_repository(rpath)
        except GitExecutionError:
            return False
        for branch in question.scope.branches:
            if _get_branch_tip(rpath, branch) is None:
                return False
    return True


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def verify_dataset(
    dataset,  # StrictDataset
    repo_paths: Mapping[str, str],
) -> SourceVerificationResult:
    """Verify all questions in a StrictDataset against configured repo paths.

    Args:
        dataset: A StrictDataset containing gold questions to verify.
        repo_paths: Mapping of repo name -> local filesystem path to the
            git repository clone. Obtained from sync.config_loader repo configs.

    Returns:
        An immutable SourceVerificationResult with per-question statuses
        and aggregate counts.
    """
    statuses: list[QuestionStatus] = []
    for question in dataset.questions:
        try:
            status = _verify_question(question, repo_paths)
        except GitExecutionError as exc:
            status = QuestionStatus(
                question_id=question.id,
                status="BLOCKED",
                reason=f"git error during source verification: {exc}",
            )
        statuses.append(status)

    valid = sum(1 for s in statuses if s.status == "VALID")
    stale = sum(1 for s in statuses if s.status == "STALE")
    blocked = sum(1 for s in statuses if s.status == "BLOCKED")

    return SourceVerificationResult(
        statuses=tuple(statuses),
        valid_count=valid,
        stale_count=stale,
        blocked_count=blocked,
    )
