"""
HiveMind MCP Server
====================
Model Context Protocol server that exposes all HiveMind Python tools
as native MCP tools for GitHub Copilot and Claude Agent.

The tool definitions live in hivemind_mcp/tools/ grouped by domain:

    tools/common.py    shared constants + helpers
    tools/core.py      HiveMind KB tools (23)
    tools/hawkeye.py   Hawkeye bridge tools (25, live Harness data)
    tools/sherlock.py  Sherlock bridge tools (24, live New Relic data)

Each module exposes a TOOLS list; this file registers every function on
the FastMCP instance via a loop and re-exports them at module level so
``from hivemind_mcp.hivemind_server import hivemind_query_memory`` keeps
working for tests and callers.

All tool wrappers are async and run the underlying synchronous Python
tools via ``asyncio.to_thread`` so that one slow tool never blocks
another.  Each tool call has a configurable per-tool timeout (default
60 s) — if a tool exceeds the timeout its ``asyncio.Task`` is cancelled
and a friendly error message is returned instead of hanging forever.

Usage:
    python hivemind_mcp/hivemind_server.py          # Run as stdio MCP server
    python hivemind_mcp/hivemind_server.py --test   # Validate all imports and exit
"""

import argparse
import sys
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path

# Ensure project root is on sys.path so tools/ can be imported
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from mcp.server.fastmcp import FastMCP

# ---------------------------------------------------------------------------
# ChromaDB availability check (printed once at import time)
# ---------------------------------------------------------------------------
try:
    import chromadb  # noqa: F401
    CHROMADB_AVAILABLE = True
except ImportError:
    CHROMADB_AVAILABLE = False
    print("⚠️  WARNING: ChromaDB not available. Using JSON fallback (slower).", file=sys.stderr)
    print("   Fix: Use Python 3.14 or earlier and run: pip install chromadb", file=sys.stderr)
    print(f"   Current Python: {sys.version}", file=sys.stderr)

# ---------------------------------------------------------------------------
# Shared helpers re-exported for backward compatibility (tests and older
# callers import these from hivemind_server). The canonical home is
# hivemind_mcp/tools/common.py — patch ACTIVE_* there, not here.
# ---------------------------------------------------------------------------
from hivemind_mcp.tools.common import (  # noqa: F401
    ACTIVE_BRANCH_FILE,
    ACTIVE_CLIENT_FILE,
    TOOL_TIMEOUT_SECS,
    _format_result,
    _run_with_timeout,
)

# ---------------------------------------------------------------------------
# Create the MCP server
# ---------------------------------------------------------------------------
@asynccontextmanager
async def _bridge_lifespan(server: FastMCP) -> AsyncIterator[dict[str, object]]:
    from hivemind_mcp.atlas_bridge import get_atlas_bridge
    from hivemind_mcp.hawkeye_bridge import get_bridge
    from hivemind_mcp.sherlock_bridge import get_sherlock_bridge

    async with AsyncExitStack() as stack:
        for bridge in (get_bridge(), get_sherlock_bridge(), get_atlas_bridge()):
            stack.push_async_callback(bridge.disconnect)
        yield {}


mcp_server = FastMCP(
    name="hivemind",
    lifespan=_bridge_lifespan,
    instructions=(
        "HiveMind SRE Knowledge Base. Use these tools to query indexed "
        "infrastructure knowledge including Terraform, Harness pipelines, "
        "Helm charts, secrets, and service dependencies. Always call "
        "get_active_client first to determine the current client context."
    ),
)

# ---------------------------------------------------------------------------
# Register all tool modules on the server
# ---------------------------------------------------------------------------
from hivemind_mcp.tools import core as _core
from hivemind_mcp.tools import hawkeye as _hawkeye
from hivemind_mcp.tools import sherlock as _sherlock
from hivemind_mcp.tools import atlas as _atlas

TOOL_REGISTRY = {}
for _fn in (*_core.TOOLS, *_hawkeye.TOOLS, *_sherlock.TOOLS, *_atlas.TOOLS):
    mcp_server.tool()(_fn)
    TOOL_REGISTRY[_fn.__name__] = _fn

# Re-export every tool function at module level (backward compatibility:
# `from hivemind_mcp.hivemind_server import hivemind_query_memory`).
globals().update(TOOL_REGISTRY)


# Expected tool counts
_HIVEMIND_TOOL_COUNT = 23
_HAWKEYE_TOOL_COUNT = 25
_SHERLOCK_TOOL_COUNT = 24
_ATLAS_TOOL_COUNT = 10
_TOTAL_TOOL_COUNT = (
    _HIVEMIND_TOOL_COUNT + _HAWKEYE_TOOL_COUNT + _SHERLOCK_TOOL_COUNT + _ATLAS_TOOL_COUNT
)


def run_self_test() -> bool:
    """Validate all tool imports and registrations.

    Returns True if all tools are healthy, False otherwise.
    Prints status for each tool.
    """
    print("HiveMind MCP Server — Self Test")
    print("=" * 50)

    all_ok = True
    hivemind_tools = sorted(
        k for k in TOOL_REGISTRY
        if not k.startswith("hivemind_hawkeye_")
        and not k.startswith("hivemind_sherlock_")
        and not k.startswith("hivemind_atlas_")
    )
    hawkeye_tools = sorted(k for k in TOOL_REGISTRY if k.startswith("hivemind_hawkeye_"))
    sherlock_tools = sorted(k for k in TOOL_REGISTRY if k.startswith("hivemind_sherlock_"))
    atlas_tools = sorted(k for k in TOOL_REGISTRY if k.startswith("hivemind_atlas_"))

    print(f"\n  HiveMind core tools ({len(hivemind_tools)}/{_HIVEMIND_TOOL_COUNT}):")
    for name in hivemind_tools:
        fn = TOOL_REGISTRY[name]
        if callable(fn):
            print(f"    [OK] {name}")
        else:
            print(f"    [FAIL] {name} — not callable")
            all_ok = False

    print(f"\n  Hawkeye bridge tools ({len(hawkeye_tools)}/{_HAWKEYE_TOOL_COUNT}):")
    for name in hawkeye_tools:
        fn = TOOL_REGISTRY[name]
        if callable(fn):
            print(f"    [OK] {name}")
        else:
            print(f"    [FAIL] {name} — not callable")
            all_ok = False

    print(f"\n  Sherlock bridge tools ({len(sherlock_tools)}/{_SHERLOCK_TOOL_COUNT}):")
    for name in sherlock_tools:
        fn = TOOL_REGISTRY[name]
        if callable(fn):
            print(f"    [OK] {name}")
        else:
            print(f"    [FAIL] {name} — not callable")
            all_ok = False

    print(f"\n  Atlas bridge tools ({len(atlas_tools)}/{_ATLAS_TOOL_COUNT}):")
    for name in atlas_tools:
        fn = TOOL_REGISTRY[name]
        if callable(fn):
            print(f"    [OK] {name}")
        else:
            print(f"    [FAIL] {name} — not callable")
            all_ok = False

    registered_count = len(TOOL_REGISTRY)
    print()
    print(f"Tools registered: {registered_count}/{_TOTAL_TOOL_COUNT}")

    if registered_count == _TOTAL_TOOL_COUNT and all_ok:
        print("All tools healthy.")
        return True
    else:
        print("SOME TOOLS FAILED.")
        return False


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
def main():
    parser = argparse.ArgumentParser(description="HiveMind MCP Server")
    parser.add_argument(
        "--test",
        action="store_true",
        help="Run self-test and exit (validates all tool imports)",
    )
    args = parser.parse_args()

    if args.test:
        success = run_self_test()
        sys.exit(0 if success else 1)

    # Run as stdio MCP server
    mcp_server.run(transport="stdio")


if __name__ == "__main__":
    main()
