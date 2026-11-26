"""Persistent MCP contexts must not outlive their owning request task."""

import asyncio
import unittest
from unittest.mock import AsyncMock, patch

import anyio

from hivemind_mcp.bridge_lifecycle import BridgeLifecycle


class ScopedBridge(BridgeLifecycle):
    def __init__(self) -> None:
        super().__init__()
        self.opened_by = None
        self.closed_by = None
        self.opens = 0
        self.closes = 0
        self.scope = None
        self.started = asyncio.Event()
        self.fail = False
        self.hang = False

    async def _connect_owned(self) -> None:
        self.opens += 1
        self.opened_by = asyncio.current_task()
        self.scope = anyio.CancelScope()
        self.scope.__enter__()
        self.started.set()
        if self.fail:
            raise OSError("handshake failed")
        if self.hang:
            await asyncio.Event().wait()

    async def _disconnect_owned(self) -> None:
        self.closes += 1
        self.closed_by = asyncio.current_task()
        if self.scope is not None:
            self.scope.__exit__(None, None, None)
            self.scope = None


class TestBridgeLifecycle(unittest.IsolatedAsyncioTestCase):
    async def test_context_owned_outside_request_task(self) -> None:
        bridge = ScopedBridge()

        async def request() -> None:
            with anyio.CancelScope():
                await bridge.connect()

        task = asyncio.create_task(request())
        await task
        self.assertIsNot(bridge.opened_by, task)
        await asyncio.create_task(bridge.disconnect())
        self.assertIs(bridge.opened_by, bridge.closed_by)
        self.assertEqual(bridge.closes, 1)

    async def test_concurrent_requests_share_connection(self) -> None:
        bridge = ScopedBridge()
        try:
            await asyncio.gather(*(bridge.connect() for _ in range(5)))
            self.assertEqual(bridge.opens, 1)
        finally:
            await bridge.disconnect()

    async def test_initialization_failure_cleans_up_and_can_retry(self) -> None:
        bridge = ScopedBridge()
        bridge.fail = True
        with self.assertRaisesRegex(OSError, "handshake failed"):
            await bridge.connect()
        self.assertEqual(bridge.closes, 1)
        self.assertIs(bridge.opened_by, bridge.closed_by)
        bridge.fail = False
        try:
            await bridge.connect()
            self.assertEqual(bridge.opens, 2)
        finally:
            await bridge.disconnect()

    async def test_initialization_timeout_cleans_up(self) -> None:
        bridge = ScopedBridge()
        bridge.hang = True
        with patch("hivemind_mcp.bridge_lifecycle.CONNECT_TIMEOUT", 0.01):
            with self.assertRaises(TimeoutError):
                await bridge.connect()
        self.assertEqual(bridge.closes, 1)
        self.assertIs(bridge.opened_by, bridge.closed_by)

    async def test_cancelled_initialization_cleans_up(self) -> None:
        bridge = ScopedBridge()
        bridge.hang = True
        task = asyncio.create_task(bridge.connect())
        await bridge.started.wait()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(bridge.closes, 1)
        self.assertIs(bridge.opened_by, bridge.closed_by)

    async def test_disconnect_is_idempotent_and_allows_reconnect(self) -> None:
        bridge = ScopedBridge()
        await bridge.disconnect()
        await bridge.connect()
        await bridge.disconnect()
        await bridge.disconnect()
        self.assertEqual(bridge.closes, 1)
        await bridge.connect()
        await bridge.disconnect()
        self.assertEqual(bridge.opens, 2)
        self.assertEqual(bridge.closes, 2)

    async def test_connection_can_outlive_cancelled_request(self) -> None:
        bridge = ScopedBridge()
        connected = asyncio.Event()

        async def request() -> None:
            with anyio.CancelScope():
                await bridge.connect()
                connected.set()
                await asyncio.Event().wait()

        task = asyncio.create_task(request())
        await connected.wait()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        try:
            await bridge.connect()
            self.assertEqual(bridge.opens, 1)
        finally:
            await bridge.disconnect()

    async def test_cancelled_disconnect_finishes_cleanup_then_propagates(self) -> None:
        bridge = ScopedBridge()
        cleanup_started = asyncio.Event()
        finish_cleanup = asyncio.Event()
        close = bridge._disconnect_owned

        async def delayed_close() -> None:
            cleanup_started.set()
            await finish_cleanup.wait()
            await close()

        with patch.object(bridge, "_disconnect_owned", side_effect=delayed_close):
            await bridge.connect()
            task = asyncio.create_task(bridge.disconnect())
            await cleanup_started.wait()
            task.cancel()
            finish_cleanup.set()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertEqual(bridge.closes, 1)
        self.assertIs(bridge.opened_by, bridge.closed_by)

    async def test_server_shutdown_closes_all_bridges_after_one_error(self) -> None:
        from hivemind_mcp.hivemind_server import _bridge_lifespan, mcp_server

        hawkeye = AsyncMock()
        sherlock = AsyncMock()
        atlas = AsyncMock()
        atlas.disconnect.side_effect = OSError("shutdown failed")
        with (
            patch("hivemind_mcp.hawkeye_bridge.get_bridge", return_value=hawkeye),
            patch("hivemind_mcp.sherlock_bridge.get_sherlock_bridge", return_value=sherlock),
            patch("hivemind_mcp.atlas_bridge.get_atlas_bridge", return_value=atlas),
        ):
            with self.assertRaisesRegex(OSError, "shutdown failed"):
                async with _bridge_lifespan(mcp_server):
                    pass
        for bridge in (hawkeye, sherlock, atlas):
            bridge.disconnect.assert_awaited_once()
