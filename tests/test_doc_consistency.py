"""
test_doc_consistency.py — Drift guards for instruction sprawl.

The rules live canonically in .github/copilot-instructions.md; the other
docs summarize them. These tests mechanically pin the parts that have
historically drifted:

  1. Tool counts stated in CLAUDE.md / README / USAGE_GUIDE /
     copilot-instructions match the actual server registry.
  2. Every core tool name enumerated in CLAUDE.md exists in the registry
     (and vice versa — no tool ships undocumented).
  3. The shared "Evidence Discipline" block is byte-identical across all
     agent files (drift in one copy fails the build).
  4. copilot-instructions.md declares itself the canonical source.
"""

import re
import sys
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from hivemind_mcp.hivemind_server import (
    _ATLAS_TOOL_COUNT,
    _HAWKEYE_TOOL_COUNT,
    _HIVEMIND_TOOL_COUNT,
    _SHERLOCK_TOOL_COUNT,
    _TOTAL_TOOL_COUNT,
    TOOL_REGISTRY,
)

CLAUDE_MD = PROJECT_ROOT / "CLAUDE.md"
README = PROJECT_ROOT / "README.md"
USAGE_GUIDE = PROJECT_ROOT / "USAGE_GUIDE.md"
COPILOT = PROJECT_ROOT / ".github" / "copilot-instructions.md"
AGENTS_DIR = PROJECT_ROOT / ".github" / "agents"

DISCIPLINE_MARKER = "## Evidence Discipline (applies to every finding)"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


class TestToolCounts(unittest.TestCase):
    """Stated tool counts must match the live registry."""

    def test_registry_matches_declared_counts(self):
        self.assertEqual(len(TOOL_REGISTRY), _TOTAL_TOOL_COUNT)
        core = [n for n in TOOL_REGISTRY
                if not n.startswith(
                    ("hivemind_hawkeye_", "hivemind_sherlock_", "hivemind_atlas_")
                )]
        hawkeye = [n for n in TOOL_REGISTRY if n.startswith("hivemind_hawkeye_")]
        sherlock = [n for n in TOOL_REGISTRY if n.startswith("hivemind_sherlock_")]
        atlas = [n for n in TOOL_REGISTRY if n.startswith("hivemind_atlas_")]
        self.assertEqual(len(core), _HIVEMIND_TOOL_COUNT)
        self.assertEqual(len(hawkeye), _HAWKEYE_TOOL_COUNT)
        self.assertEqual(len(sherlock), _SHERLOCK_TOOL_COUNT)
        self.assertEqual(len(atlas), _ATLAS_TOOL_COUNT)

    def test_claude_md_counts(self):
        content = _read(CLAUDE_MD)
        self.assertIn(f"({_TOTAL_TOOL_COUNT} total)", content,
                      "CLAUDE.md header total drifted from the registry")
        self.assertIn(
            f"{_TOTAL_TOOL_COUNT} tools: {_HIVEMIND_TOOL_COUNT} HiveMind "
            f"+ {_HAWKEYE_TOOL_COUNT} Hawkeye + {_SHERLOCK_TOOL_COUNT} Sherlock",
            content,
            "CLAUDE.md MCP Tools section counts drifted from the registry")

    def test_readme_counts(self):
        content = _read(README)
        self.assertIn(f"{_HIVEMIND_TOOL_COUNT} MCP tools", content,
                      "README tool count drifted from the registry")

    def test_usage_guide_counts(self):
        content = _read(USAGE_GUIDE)
        self.assertIn(f"All {_HIVEMIND_TOOL_COUNT} MCP Tools Reference", content,
                      "USAGE_GUIDE reference header drifted from the registry")

    def test_copilot_instructions_bridge_counts(self):
        content = _read(COPILOT)
        self.assertIn(f"Hawkeye Pipeline Observability Tools ({_HAWKEYE_TOOL_COUNT})",
                      content,
                      "copilot-instructions Hawkeye section count drifted")


class TestCoreToolEnumeration(unittest.TestCase):
    """CLAUDE.md's core tool list must match the registry exactly."""

    def _claude_md_core_names(self) -> set:
        content = _read(CLAUDE_MD)
        m = re.search(r"\*\*HiveMind core tools \(\d+\):\*\*(.+?)\n", content)
        self.assertIsNotNone(m, "CLAUDE.md core tool enumeration not found")
        return set(re.findall(r"`(hivemind_\w+)`", m.group(1)))

    def test_all_listed_tools_exist(self):
        registry_core = {
            n for n in TOOL_REGISTRY
            if not n.startswith(
                ("hivemind_hawkeye_", "hivemind_sherlock_", "hivemind_atlas_")
            )
        }
        listed = self._claude_md_core_names()
        self.assertEqual(
            listed, registry_core,
            "CLAUDE.md core tool list drifted from the registry "
            f"(missing from doc: {sorted(registry_core - listed)}; "
            f"stale in doc: {sorted(listed - registry_core)})")


class TestSharedDisciplineBlock(unittest.TestCase):
    """The Evidence Discipline block must stay identical across agents."""

    def _block(self, path: Path) -> str:
        content = _read(path)
        self.assertIn(DISCIPLINE_MARKER, content,
                      f"{path.name}: missing Evidence Discipline block")
        block = content.split(DISCIPLINE_MARKER, 1)[1]
        # Block runs to the next H2 heading or EOF; normalize whitespace
        block = re.split(r"\n## ", block, 1)[0]
        return re.sub(r"\s+", " ", block).strip()

    def test_block_identical_across_agents(self):
        agent_files = sorted(AGENTS_DIR.glob("*.agent.md"))
        self.assertGreaterEqual(len(agent_files), 7)
        blocks = {f.name: self._block(f) for f in agent_files}
        reference_name, reference = next(iter(blocks.items()))
        for name, block in blocks.items():
            self.assertEqual(
                block, reference,
                f"Evidence Discipline block in {name} drifted from "
                f"{reference_name} — keep the shared block identical "
                f"(edit all copies together)")

    def test_block_references_real_tools(self):
        """Tool names inside the block must exist in the registry."""
        sample = _read(AGENTS_DIR / "hivemind-investigator.agent.md")
        block = sample.split(DISCIPLINE_MARKER, 1)[1]
        for short_name in re.findall(r"`(\w+)`", block):
            if short_name in ("high", "medium", "low", "read_file",
                              "hti_fetch_nodes", "retrieval_quality",
                              "primary_source", "vector_fallback"):
                continue
            if f"hivemind_{short_name}" in TOOL_REGISTRY:
                continue
            if short_name in TOOL_REGISTRY:
                continue
            self.fail(f"Evidence Discipline references unknown tool: {short_name}")


class TestCanonicalSourceDeclared(unittest.TestCase):
    def test_copilot_instructions_declares_canonical(self):
        self.assertIn("CANONICAL SOURCE", _read(COPILOT))

    def test_claude_md_points_at_canonical(self):
        self.assertIn("copilot-instructions.md", _read(CLAUDE_MD))


if __name__ == "__main__":
    unittest.main()
