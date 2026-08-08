"""Strict benchmark dataset loader.

Parses a YAML benchmark file into an immutable ``StrictDataset``,
validating structure and enforcing client consistency across all questions.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

import yaml

from benchmarks.strict.models import GoldQuestion, ValidationError

# Safe client identifier: starts with alnum, then alnum/underscore/dot/hyphen.
# Rejects ".", "..", trailing dot/space, and Windows reserved names.
_CLIENT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.\-]*$")

# Windows reserved device names (case-insensitive)
_WINDOWS_RESERVED = frozenset(
    ["CON", "PRN", "AUX", "NUL"]
    + [f"COM{i}" for i in range(1, 10)]
    + [f"LPT{i}" for i in range(1, 10)]
)


def _validate_client_id(client: str, path: str) -> None:
    """Validate that *client* is a safe identifier (no path traversal)."""
    if not client or not _CLIENT_ID_RE.fullmatch(client):
        raise ValidationError(
            f"{path}: invalid client identifier '{client}' "
            "(must match ^[A-Za-z0-9][A-Za-z0-9_.\\-]*$)"
        )
    if client in (".", ".."):
        raise ValidationError(f"{path}: '{client}' is not allowed")
    # Reject trailing dot or space (Windows filesystem issue)
    if client.endswith(".") or client.endswith(" "):
        raise ValidationError(
            f"{path}: client identifier '{client}' must not end with '.' or space"
        )
    # Reject Windows reserved device names (with or without extension)
    stem = client.split(".")[0].upper()
    if stem in _WINDOWS_RESERVED:
        raise ValidationError(
            f"{path}: client identifier '{client}' uses reserved device name '{stem}'"
        )


@dataclass(frozen=True, slots=True)
class StrictDataset:
    """Immutable container for a loaded benchmark dataset."""

    suite_version: str
    gold_revision: str
    client: str
    questions: tuple[GoldQuestion, ...]


def load_dataset(path: Path | str) -> StrictDataset:
    """Load and validate a strict benchmark YAML file.

    Args:
        path: Path to the YAML dataset file.

    Returns:
        A validated, immutable StrictDataset.

    Raises:
        FileNotFoundError: If the file does not exist.
        ValidationError: If the YAML structure or content is invalid.
    """
    path = Path(path)
    if not path.exists():
        raise FileNotFoundError(f"Dataset file not found: {path}")

    with open(path, "r", encoding="utf-8") as f:
        raw = yaml.safe_load(f)

    if not isinstance(raw, dict):
        raise ValidationError("root: must be a mapping")

    # Required root keys
    for key in ("suite_version", "gold_revision", "client", "questions"):
        if key not in raw:
            raise ValidationError(f"root.{key}: field is required")

    suite_version = raw["suite_version"]
    if not isinstance(suite_version, str):
        raise ValidationError("root.suite_version: must be a string")
    if not suite_version.strip():
        raise ValidationError("root.suite_version: must not be empty")

    gold_revision = raw["gold_revision"]
    if not isinstance(gold_revision, str):
        raise ValidationError("root.gold_revision: must be a string")
    if not gold_revision.strip():
        raise ValidationError("root.gold_revision: must not be empty")

    client = raw["client"]
    if not isinstance(client, str):
        raise ValidationError("root.client: must be a string")
    if not client.strip():
        raise ValidationError("root.client: must not be empty")
    _validate_client_id(client, "root.client")

    questions_raw = raw["questions"]
    if not isinstance(questions_raw, list):
        raise ValidationError("root.questions: must be a list")

    questions: list[GoldQuestion] = []
    seen_ids: set[str] = set()
    for i, q_data in enumerate(questions_raw):
        q_path = f"questions[{i}]"
        q = GoldQuestion.from_dict(q_data, q_path)
        if q.client != client:
            raise ValidationError(
                f"{q_path}.client: client mismatch — "
                f"question has '{q.client}' but dataset requires '{client}'"
            )
        if q.id in seen_ids:
            raise ValidationError(f"{q_path}.id: duplicate question ID '{q.id}'")
        seen_ids.add(q.id)
        questions.append(q)

    return StrictDataset(
        suite_version=suite_version,
        gold_revision=gold_revision,
        client=client,
        questions=tuple(questions),
    )
