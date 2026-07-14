"""
MCP tool modules for the HiveMind server.

Not to be confused with the top-level ``tools/`` package (the underlying
Python implementations). These modules hold the async MCP wrappers,
grouped by domain, and are registered on the FastMCP instance by a loop
in hivemind_mcp/hivemind_server.py:

  common.py    shared constants + helpers (_format_result, _run_with_timeout)
  core.py      HiveMind KB tools (wrap tools/*.py)
  hawkeye.py   Hawkeye bridge tools (live Harness pipeline data)
  sherlock.py  Sherlock bridge tools (live New Relic observability)

Each module exposes a TOOLS list; adding a tool = define the async
function + append it to that list.
"""
