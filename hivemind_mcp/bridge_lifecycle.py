"""Keep MCP client cancel scopes out of short-lived server request tasks."""

from __future__ import annotations

import asyncio
import logging
from abc import ABC, abstractmethod

logger = logging.getLogger(__name__)
CONNECT_TIMEOUT = 30


class BridgeLifecycle(ABC):
    """Own each persistent stdio/client context in one dedicated task."""

    def __init__(self) -> None:
        self._lifecycle_lock = asyncio.Lock()
        self._owner: asyncio.Task[None] | None = None
        self._ready: asyncio.Future[None] | None = None
        self._stop = asyncio.Event()

    async def connect(self) -> None:
        async with self._lifecycle_lock:
            if self._owner is None or self._owner.done():
                self._stop = asyncio.Event()
                self._ready = asyncio.get_running_loop().create_future()
                self._owner = asyncio.create_task(
                    self._run_connection(self._ready),
                    name=f"{type(self).__name__}-connection",
                )
            assert self._ready is not None
            try:
                await asyncio.wait_for(
                    asyncio.shield(self._ready), timeout=CONNECT_TIMEOUT
                )
            except (Exception, asyncio.CancelledError):
                await self._stop_owner(cancel=True)
                if self._ready.done() and not self._ready.cancelled():
                    self._ready.exception()
                raise

    async def disconnect(self) -> None:
        async with self._lifecycle_lock:
            await self._stop_owner()

    async def _stop_owner(self, *, cancel: bool = False) -> None:
        if self._owner is None:
            return
        self._stop.set()
        if cancel:
            self._owner.cancel()
        try:
            await asyncio.shield(self._owner)
        except asyncio.CancelledError:
            if not self._owner.cancelled():
                await asyncio.shield(self._owner)
                raise
        finally:
            self._owner = None

    async def _run_connection(self, ready: asyncio.Future[None]) -> None:
        try:
            await self._connect_owned()
            ready.set_result(None)
            await self._stop.wait()
        except asyncio.CancelledError:
            if not ready.done():
                ready.cancel()
            raise
        except Exception as exc:
            if not ready.done():
                ready.set_exception(exc)
            else:
                logger.exception("%s connection failed", type(self).__name__)
        finally:
            await self._disconnect_owned()

    @abstractmethod
    async def _connect_owned(self) -> None:
        """Open client contexts; called only by the connection owner."""

    @abstractmethod
    async def _disconnect_owned(self) -> None:
        """Close client contexts in the same task that opened them."""
