"""Atlas Bridge — MCP-to-MCP subprocess integration.

Spawns Atlas as a child MCP server (stdio transport) and proxies tool
calls from HiveMind.  The subprocess is started lazily on the first tool
call and kept alive for the lifetime of the HiveMind server.  If the
subprocess dies it is automatically restarted on the next call.

Architecture:
    HiveMind MCP Server (parent)
        -> AtlasBridge (this module)
            -> Atlas MCP Server (child process, stdio: `atlas mcp`)

Atlas keeps its own store and credentials; HiveMind holds none of them.
Atlas is launched as a module — ``python -m atlas.cli mcp`` — from its
project root, using its own venv so its dependencies resolve.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
from pathlib import Path
from typing import Any

from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

from hivemind_mcp.bridge_lifecycle import BridgeLifecycle

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

# Atlas project root — configurable via env var, else derived as a sibling of
# HiveMind from this file's own resolved location. Deriving from __file__ rather
# than ~/Documents is deliberate: OneDrive's Known-Folder-Move redirects
# ~/Documents to "~/OneDrive - <tenant>/Documents", so a home-relative default
# resolves to a path that does not exist. This file already lives at the real
# location, so its parents give the real sibling directory.
_DEFAULT_ATLAS_ROOT = Path(__file__).resolve().parents[2] / "Atlas"
ATLAS_ROOT = Path(os.environ.get("ATLAS_ROOT", str(_DEFAULT_ATLAS_ROOT)))

# Atlas Python interpreter — prefer its own venv if present.
_ATLAS_VENV_PYTHON = ATLAS_ROOT / ".venv" / "Scripts" / "python.exe"
if not _ATLAS_VENV_PYTHON.exists():
    # Linux/macOS fallback
    _ATLAS_VENV_PYTHON = ATLAS_ROOT / ".venv" / "bin" / "python"

ATLAS_PYTHON = str(_ATLAS_VENV_PYTHON) if _ATLAS_VENV_PYTHON.exists() else sys.executable

# Atlas is launched as a module (it has no root-level main.py).
ATLAS_LAUNCH_ARGS = ["-m", "atlas.cli", "mcp"]

# Timeout for individual tool calls through the bridge (seconds). Atlas
# projects its graph on first query, which can take longer than a Sherlock
# API call, so the budget is a little more generous.
BRIDGE_TOOL_TIMEOUT = 180


class AtlasBridge(BridgeLifecycle):
    """Manages a persistent MCP client connection to the Atlas subprocess."""

    def __init__(self) -> None:
        super().__init__()
        self._session: ClientSession | None = None
        self._cm_stdio: Any = None  # context-manager for stdio_client
        self._cm_session: Any = None  # context-manager for ClientSession
        self._lock = asyncio.Lock()
        self._tools: dict[str, dict[str, Any]] = {}
        self._connected = False

    # ------------------------------------------------------------------
    # Connection lifecycle
    # ------------------------------------------------------------------

    async def _connect_owned(self) -> None:
        """Start the Atlas subprocess and establish an MCP session.

        Idempotent — if already connected, this is a no-op.
        """
        if self._connected and self._session is not None:
            return

        async with self._lock:
            # Double-check after acquiring lock
            if self._connected and self._session is not None:
                return

            if not ATLAS_ROOT.exists():
                raise FileNotFoundError(
                    f"Atlas project not found at {ATLAS_ROOT}. "
                    f"Set ATLAS_ROOT env var to the correct path."
                )

            # Sanity-check the atlas package is importable from this root.
            if not (ATLAS_ROOT / "src" / "atlas").exists():
                raise FileNotFoundError(
                    f"Atlas package not found under {ATLAS_ROOT / 'src' / 'atlas'}."
                )

            logger.info(
                "Starting Atlas subprocess: %s %s (cwd=%s)",
                ATLAS_PYTHON, " ".join(ATLAS_LAUNCH_ARGS), ATLAS_ROOT,
            )

            server_params = StdioServerParameters(
                command=ATLAS_PYTHON,
                args=ATLAS_LAUNCH_ARGS,
                cwd=str(ATLAS_ROOT),
            )

            # Enter the stdio_client context manager
            self._cm_stdio = stdio_client(server_params)
            read_stream, write_stream = await self._cm_stdio.__aenter__()

            # Enter the ClientSession context manager
            self._cm_session = ClientSession(read_stream, write_stream)
            self._session = await self._cm_session.__aenter__()

            # Initialize the MCP session (protocol handshake)
            await self._session.initialize()

            # Discover available tools
            tools_result = await self._session.list_tools()
            self._tools = {}
            for tool in tools_result.tools:
                self._tools[tool.name] = {
                    "name": tool.name,
                    "description": tool.description or "",
                    "schema": tool.inputSchema if hasattr(tool, "inputSchema") else {},
                }

            self._connected = True
            tool_names = sorted(self._tools.keys())
            logger.info(
                "Atlas connected — %d tools available: %s",
                len(tool_names),
                ", ".join(tool_names),
            )

    async def _disconnect_owned(self) -> None:
        """Shut down the Atlas subprocess gracefully."""
        async with self._lock:
            if self._cm_session is not None:
                try:
                    await self._cm_session.__aexit__(None, None, None)
                except Exception:
                    logger.debug("Error closing Atlas session", exc_info=True)
                self._cm_session = None

            if self._cm_stdio is not None:
                try:
                    await self._cm_stdio.__aexit__(None, None, None)
                except Exception:
                    logger.debug("Error closing Atlas stdio", exc_info=True)
                self._cm_stdio = None

            self._session = None
            self._connected = False
            self._tools = {}
            logger.info("Atlas disconnected")

    async def _ensure_connected(self) -> ClientSession:
        """Ensure we have a live connection, reconnecting if needed."""
        if not self._connected or self._session is None:
            # Clean up any stale state
            if self._connected:
                await self.disconnect()
            await self.connect()

        assert self._session is not None
        return self._session

    # ------------------------------------------------------------------
    # Tool discovery
    # ------------------------------------------------------------------

    async def list_tools(self) -> list[dict[str, Any]]:
        """Return the list of tools available on the Atlas server."""
        await self._ensure_connected()
        return list(self._tools.values())

    # ------------------------------------------------------------------
    # Tool invocation
    # ------------------------------------------------------------------

    async def call_tool(
        self,
        tool_name: str,
        arguments: dict[str, Any] | None = None,
    ) -> str:
        """Call an Atlas tool by name and return the text result.

        On connection failure, attempts one automatic reconnect before
        raising the error.
        """
        session = await self._ensure_connected()

        try:
            result = await asyncio.wait_for(
                session.call_tool(tool_name, arguments or {}),
                timeout=BRIDGE_TOOL_TIMEOUT,
            )
        except (ConnectionError, BrokenPipeError, EOFError, OSError) as exc:
            logger.warning("Atlas connection lost (%s), reconnecting…", exc)
            await self.disconnect()
            session = await self._ensure_connected()
            result = await asyncio.wait_for(
                session.call_tool(tool_name, arguments or {}),
                timeout=BRIDGE_TOOL_TIMEOUT,
            )
        except asyncio.TimeoutError:
            return json.dumps({
                "error": (
                    f"Atlas tool '{tool_name}' timed out after "
                    f"{BRIDGE_TOOL_TIMEOUT}s."
                )
            })

        # Extract text from the MCP result
        if hasattr(result, "content") and result.content:
            parts = []
            for block in result.content:
                if hasattr(block, "text"):
                    parts.append(block.text)
                else:
                    parts.append(str(block))
            return "\n".join(parts)

        return str(result)


# ---------------------------------------------------------------------------
# Module-level singleton
# ---------------------------------------------------------------------------

_bridge: AtlasBridge | None = None


def get_atlas_bridge() -> AtlasBridge:
    """Return the module-level AtlasBridge singleton."""
    global _bridge  # noqa: PLW0603
    if _bridge is None:
        _bridge = AtlasBridge()
    return _bridge


async def atlas_available() -> bool:
    """Check whether Atlas is available (project exists on disk)."""
    return ATLAS_ROOT.exists() and (ATLAS_ROOT / "src" / "atlas").exists()
