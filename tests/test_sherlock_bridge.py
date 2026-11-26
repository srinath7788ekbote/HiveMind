"""Regression coverage for Sherlock's package and legacy entrypoints."""

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from hivemind_mcp.sherlock_bridge import SherlockBridge, sherlock_available


class TestSherlockEntrypoint(unittest.IsolatedAsyncioTestCase):
    async def _check_layout(self, module: bool, legacy: bool) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            if module:
                entrypoint = root / "sherlock" / "main.py"
                entrypoint.parent.mkdir(parents=True)
                entrypoint.touch()
            if legacy:
                (root / "main.py").touch()

            session = AsyncMock()
            session.list_tools.return_value = SimpleNamespace(tools=[])
            session_cm = AsyncMock()
            session_cm.__aenter__.return_value = session
            stdio_cm = AsyncMock()
            stdio_cm.__aenter__.return_value = (object(), object())
            with (
                patch("hivemind_mcp.sherlock_bridge.SHERLOCK_ROOT", root),
                patch("hivemind_mcp.sherlock_bridge.stdio_client", return_value=stdio_cm) as stdio,
                patch("hivemind_mcp.sherlock_bridge.ClientSession", return_value=session_cm),
            ):
                self.assertEqual(await sherlock_available(), module or legacy)
                bridge = SherlockBridge()
                if not module and not legacy:
                    with self.assertRaisesRegex(FileNotFoundError, "entrypoint not found"):
                        await bridge.connect()
                    stdio.assert_not_called()
                    return
                try:
                    await bridge.connect()
                    expected = ["-m", "sherlock.main"] if module else [str(root / "main.py")]
                    parameters = stdio.call_args.args[0]
                    self.assertEqual(parameters.args, expected)
                    self.assertEqual(parameters.cwd, str(root))
                    session.initialize.assert_awaited_once()
                    session.list_tools.assert_awaited_once()
                finally:
                    await bridge.disconnect()

    async def test_package_entrypoint(self) -> None:
        await self._check_layout(module=True, legacy=False)

    async def test_legacy_entrypoint(self) -> None:
        await self._check_layout(module=False, legacy=True)

    async def test_package_preferred_when_both_exist(self) -> None:
        await self._check_layout(module=True, legacy=True)

    async def test_missing_entrypoint_fails_before_startup(self) -> None:
        await self._check_layout(module=False, legacy=False)
