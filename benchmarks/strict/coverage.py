"""Strict benchmark coverage analysis.

Compares a loaded ``StrictDataset`` against the client's configured
repos/branches to identify coverage gaps, unknown references, and
structural category requirements.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Mapping

from benchmarks.strict.loader import StrictDataset, _validate_client_id
from sync.config_loader import load_client_config

# Sentinel to distinguish "caller didn't pass expected_categories" from
# "caller explicitly passed None to disable category enforcement".
_SENTINEL = object()

# Default expected category distribution (must sum to 40).
DEFAULT_CATEGORY_COUNTS: Mapping[str, int] = MappingProxyType({
    "structural": 6,
    "lifecycle": 7,
    "branch": 12,
    "dependency": 6,
    "negative": 5,
    "adversarial": 4,
})
MIN_SET_QUESTIONS = 8
MIN_FALSE_PREMISE_QUESTIONS = 6
MIN_MULTI_SOURCE_QUESTIONS = 20
DEPENDENCY_TERMS = ("upstream", "downstream", "depend", "consumer", "caller", "impact")
NEGATIVE_TERMS = ("absent", "missing", "not present", "does not", "no ")
ADVERSARIAL_TERMS = ("ambiguous", "premise", "distinguish", "conflict", "identity", "false claim")
VERDICT_FACT_TERMS = MappingProxyType({
    "lifecycle": "lifecycle verdict",
    "branch": "branch verdict",
    "dependency": "dependency verdict",
    "negative": "negative verdict",
    "adversarial": "premise verdict",
})


@dataclass(frozen=True, slots=True)
class CoverageResult:
    """Immutable result of a coverage analysis."""

    configured: frozenset[tuple[str, str]]
    covered: frozenset[tuple[str, str]]
    missing: frozenset[tuple[str, str]]
    blocked: frozenset[tuple[str, str]]
    unknown: frozenset[tuple[str, str]]
    branch_question_counts: Mapping[str, int]
    category_counts: Mapping[str, int]
    errors: tuple[str, ...]
    matrix: tuple[Mapping[str, str | bool], ...]

    @property
    def valid(self) -> bool:
        """Result is valid only when no errors AND key sets are clean."""
        if self.errors:
            return False
        if self.missing:
            return False
        if self.unknown:
            return False
        # Blocked combos must not overlap with covered
        if self.blocked & self.covered:
            return False
        return True


def check_coverage(
    dataset: StrictDataset,
    *,
    project_root: Path | None = None,
    expected_count: int = 40,
    min_questions_per_branch: int = 2,
    expected_categories: Mapping[str, int] | None | object = _SENTINEL,
) -> CoverageResult:
    """Analyze coverage of a dataset against client configuration.

    Args:
        dataset: A loaded StrictDataset.
        project_root: Override project root for config resolution.
        expected_count: Required number of ACTIVE questions (default 40).
        expected_categories: Dict mapping category -> expected count.
            Default uses DEFAULT_CATEGORY_COUNTS. Pass explicit None to
            disable category enforcement.

    Returns:
        An immutable CoverageResult summarizing coverage status.
    """
    errors: list[str] = []

    # Resolve sentinel: default enforces DEFAULT_CATEGORY_COUNTS
    resolved_categories: Mapping[str, int] | None
    if expected_categories is _SENTINEL:
        resolved_categories = DEFAULT_CATEGORY_COUNTS
    else:
        resolved_categories = expected_categories  # type: ignore[assignment]

    # Validate client identifier before path construction
    _validate_client_id(dataset.client, "dataset.client")

    # Load client config to get configured (repo, branch) combos
    config = load_client_config(dataset.client, project_root=project_root)
    repos_list = config.get("repos", [])

    configured: set[tuple[str, str]] = set()
    configured_branches: set[str] = set()
    for repo in repos_list:
        name = repo.get("name", "")
        for branch in repo.get("branches", []):
            configured.add((name, branch))
            configured_branches.add(branch)

    # Separate ACTIVE vs BLOCKED questions
    active_questions = [q for q in dataset.questions if q.status == "ACTIVE"]
    blocked_questions = [q for q in dataset.questions if q.status == "BLOCKED"]

    # Validate expected_count
    if len(active_questions) != expected_count:
        errors.append(
            f"Expected {expected_count} active questions, got {len(active_questions)}"
        )

    # Compute covered combos from ACTIVE required_evidence only
    covered: set[tuple[str, str]] = set()
    unknown: set[tuple[str, str]] = set()
    # Track which branches appear in active questions (scope + evidence)
    branch_question_ids: dict[str, set[str]] = {}

    for q in active_questions:
        # Collect branches from scope and evidence for branch-min-2 check
        question_branches: set[str] = set()
        for b in q.scope.branches:
            question_branches.add(b)
        for ev in q.required_evidence:
            question_branches.add(ev.branch)

        for b in question_branches:
            branch_question_ids.setdefault(b, set()).add(q.id)

        # Coverage from evidence
        for ev in q.required_evidence:
            combo = (ev.repo, ev.branch)
            if combo in configured:
                covered.add(combo)
            else:
                unknown.add(combo)

        # Scope Cartesian product: derive all scope combos from repos x branches
        for repo in q.scope.repos:
            for branch in q.scope.branches:
                scope_combo = (repo, branch)
                if scope_combo not in configured:
                    unknown.add(scope_combo)

    # Blocked combos from BLOCKED questions' evidence
    blocked: set[tuple[str, str]] = set()
    for q in blocked_questions:
        for ev in q.required_evidence:
            combo = (ev.repo, ev.branch)
            if combo in configured:
                blocked.add(combo)
            else:
                unknown.add(combo)

        # Blocked scope Cartesian combos: configured ones → blocked, others → unknown
        for repo in q.scope.repos:
            for branch in q.scope.branches:
                scope_combo = (repo, branch)
                if scope_combo in configured:
                    blocked.add(scope_combo)
                else:
                    unknown.add(scope_combo)

    # Error if blocked combos overlap with covered
    overlap = blocked & covered
    if overlap:
        for combo in sorted(overlap):
            errors.append(
                f"Combo {combo!r} is both blocked and covered"
            )

    # Error if blocked combos reference unconfigured scopes
    unconfigured_blocked = blocked - configured
    for combo in sorted(unconfigured_blocked):
        errors.append(
            f"Blocked combo {combo!r} is not in configured repos"
        )

    # Missing = configured but not covered AND not blocked by active questions
    missing = configured - covered - blocked

    # Branch minimum 2 distinct active questions check
    branch_question_counts: dict[str, int] = {}
    for branch in sorted(configured_branches):
        count = len(branch_question_ids.get(branch, set()))
        branch_question_counts[branch] = count
        if count < min_questions_per_branch:
            errors.append(
                f"Branch '{branch}' appears in {count} active question(s), "
                f"requires at least {min_questions_per_branch}"
            )

    # Category counts (sorted for determinism)
    category_counts: dict[str, int] = {}
    for q in active_questions:
        category_counts[q.category] = category_counts.get(q.category, 0) + 1

    # Validate expected_categories if provided (resolved from default or explicit)
    if resolved_categories:
        for cat in sorted(resolved_categories.keys()):
            expected = resolved_categories[cat]
            actual = category_counts.get(cat, 0)
            if actual != expected:
                errors.append(
                    f"Category '{cat}': expected {expected}, got {actual}"
                )

    set_question_count = sum(bool(q.required_sets) for q in active_questions)
    if expected_count == 40 and set_question_count < MIN_SET_QUESTIONS:
        errors.append(
            f"Set questions: requires at least {MIN_SET_QUESTIONS}, got {set_question_count}"
        )

    false_premise_count = sum(bool(q.forbidden_claims) for q in active_questions)
    if expected_count == 40 and false_premise_count < MIN_FALSE_PREMISE_QUESTIONS:
        errors.append(
            "False-premise questions: requires at least "
            f"{MIN_FALSE_PREMISE_QUESTIONS}, got {false_premise_count}"
        )

    multi_source_count = 0
    cross_repo_lifecycle_count = 0
    branch_verdicts: set[str] = set()
    normalized_prompts: dict[str, str] = {}
    reasoning_evidence_sets: dict[tuple[tuple[str, str, str], ...], str] = {}
    for question in active_questions:
        evidence_files = {
            (evidence.repo, evidence.branch, evidence.file_path)
            for evidence in question.required_evidence
        }
        if len(evidence_files) != len(question.required_evidence):
            errors.append(f"Question '{question.id}' contains duplicate required evidence")
        evidence_paths = {
            (evidence.repo, evidence.file_path)
            for evidence in question.required_evidence
        }
        evidence_branches = {evidence.branch for evidence in question.required_evidence}
        if len(evidence_files) >= 2:
            multi_source_count += 1
        if question.category == "lifecycle" and len({evidence.repo for evidence in question.required_evidence}) >= 2:
            cross_repo_lifecycle_count += 1

        if question.category in {"lifecycle", "dependency", "negative", "adversarial"}:
            evidence_key = tuple(sorted(evidence_files))
            previous = reasoning_evidence_sets.get(evidence_key)
            if previous is not None:
                errors.append(
                    f"Reasoning question '{question.id}' reuses the evidence set from '{previous}'"
                )
            else:
                reasoning_evidence_sets[evidence_key] = question.id

        normalized_question = question.question.casefold()
        normalized_prompt = " ".join(normalized_question.split())
        if normalized_prompt in normalized_prompts:
            errors.append(
                f"Duplicate question '{question.id}' matches '{normalized_prompts[normalized_prompt]}'"
            )
        else:
            normalized_prompts[normalized_prompt] = question.id

        verdict_term = VERDICT_FACT_TERMS.get(question.category)
        if verdict_term and not any(
            verdict_term in fact.description.casefold()
            for fact in question.required_facts
        ):
            errors.append(
                f"{question.category.title()} question '{question.id}' requires a graded {verdict_term} fact"
            )
        if verdict_term and not any(fact.match == "exact" for fact in question.required_facts):
            errors.append(
                f"{question.category.title()} question '{question.id}' requires exact source witness facts"
            )
        if question.category == "branch":
            for fact in question.required_facts:
                if "branch verdict" in fact.description.casefold():
                    branch_verdicts.update(value.casefold() for value in fact.accepted_values)

        if question.category == "lifecycle" and len(evidence_paths) < 3:
            errors.append(
                f"Lifecycle question '{question.id}' requires at least 3 distinct evidence files"
            )
        elif question.category == "branch" and len(evidence_branches) < 2:
            errors.append(
                f"Branch question '{question.id}' requires evidence from at least 2 branches"
            )
        elif question.category == "dependency" and not any(
            term in normalized_question for term in DEPENDENCY_TERMS
        ):
            errors.append(
                f"Dependency question '{question.id}' must state dependency direction or impact"
            )
        elif question.category == "negative" and not any(
            term in normalized_question for term in NEGATIVE_TERMS
        ):
            errors.append(
                f"Negative question '{question.id}' must state an absence claim"
            )
        elif question.category == "adversarial" and not any(
            term in normalized_question for term in ADVERSARIAL_TERMS
        ):
            errors.append(
                f"Adversarial question '{question.id}' must state an ambiguity or false premise"
            )

    if expected_count == 40 and multi_source_count < MIN_MULTI_SOURCE_QUESTIONS:
        errors.append(
            "Multi-source questions: requires at least "
            f"{MIN_MULTI_SOURCE_QUESTIONS}, got {multi_source_count}"
        )
    if expected_count == 40 and cross_repo_lifecycle_count == 0:
        errors.append("Portfolio requires at least one cross-repository lifecycle question")
    if expected_count == 40:
        if not any("stable" in verdict for verdict in branch_verdicts):
            errors.append("Branch portfolio requires at least one stable verdict")
        if not any("divergent" in verdict for verdict in branch_verdicts):
            errors.append("Branch portfolio requires at least one divergent verdict")

    # Sort errors for determinism
    errors.sort()

    # Build matrix rows (sorted, immutable MappingProxyType per row)
    matrix: list[Mapping[str, str | bool]] = []
    for repo_name, branch in sorted(configured):
        row: dict[str, str | bool] = {
            "repo": repo_name,
            "branch": branch,
            "covered": (repo_name, branch) in covered,
            "blocked": (repo_name, branch) in blocked,
            "missing": (repo_name, branch) in missing,
        }
        matrix.append(MappingProxyType(row))

    # Deep-immutable mappings: copy into MappingProxyType
    frozen_branch_counts = MappingProxyType(dict(branch_question_counts))
    frozen_category_counts = MappingProxyType(dict(sorted(category_counts.items())))

    return CoverageResult(
        configured=frozenset(configured),
        covered=frozenset(covered),
        missing=frozenset(missing),
        blocked=frozenset(blocked),
        unknown=frozenset(unknown),
        branch_question_counts=frozen_branch_counts,
        category_counts=frozen_category_counts,
        errors=tuple(errors),
        matrix=tuple(matrix),
    )
