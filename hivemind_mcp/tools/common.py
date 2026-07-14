"""
Shared constants and helpers for the HiveMind MCP tool modules.

This module is the canonical home of the active-client/branch file paths
(tests patch ``common.ACTIVE_CLIENT_FILE`` / ``common.ACTIVE_BRANCH_FILE``)
and of the two helpers every tool wrapper uses: ``_format_result`` and
``_run_with_timeout``.
"""

import asyncio
import json
import sys
from pathlib import Path

# Ensure project root is on sys.path so tools/ and scripts/ can be
# imported (matters when hivemind_server.py is launched as a script).
PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

# ---------------------------------------------------------------------------
# Memory file paths
# ---------------------------------------------------------------------------
ACTIVE_CLIENT_FILE = PROJECT_ROOT / "memory" / "active_client.txt"
ACTIVE_BRANCH_FILE = PROJECT_ROOT / "memory" / "active_branch.txt"

# ---------------------------------------------------------------------------
# Per-tool timeout (seconds).  Any tool exceeding this limit will return a
# timeout error rather than blocking the server indefinitely.
# ---------------------------------------------------------------------------
TOOL_TIMEOUT_SECS = 60


def _format_result(result) -> str:
    """Convert a tool result to a readable string for the MCP client."""
    if isinstance(result, str):
        return result
    try:
        return json.dumps(result, indent=2, default=str)
    except (TypeError, ValueError):
        return str(result)


async def _run_with_timeout(func, *args, timeout: int = TOOL_TIMEOUT_SECS, **kwargs):
    """
    Execute *func* in a thread-pool thread with an asyncio timeout.

    If the function completes before *timeout* seconds its return value is
    passed through.  On timeout, a human-readable error dict is returned
    so the caller never sees an unhandled exception.
    """
    try:
        return await asyncio.wait_for(
            asyncio.to_thread(func, *args, **kwargs),
            timeout=timeout,
        )
    except asyncio.TimeoutError:
        return {
            "error": (
                f"Tool timed out after {timeout}s. "
                "Try a more specific query or narrower branch filter."
            )
        }
