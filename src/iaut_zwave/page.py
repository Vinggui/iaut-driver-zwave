"""Hands Z-Wave JS UI's own page to IAUT, which relays it to signed-in administrators."""

from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path

LOG = logging.getLogger(__name__)
PAGE_SOCKET = "page.sock"
MAX_CONNECTIONS = 128


class PageRelay:
    """Copies bytes between IAUT's page socket and Z-Wave JS UI's trusted socket.

    The driver sits in between so that IAUT needs no access to the Z-Wave JS UI container.
    """

    def __init__(self, upstream: str, listen: Path) -> None:
        self.upstream, self.listen = upstream, listen
        self.server: asyncio.Server | None = None
        self.connections: set[asyncio.Task] = set()
        self.unavailable = False

    async def start(self) -> None:
        self.listen.unlink(missing_ok=True)  # left behind by an earlier run
        previous = os.umask(0o177)
        try:
            self.server = await asyncio.start_unix_server(self._serve, path=str(self.listen))
        finally:
            os.umask(previous)

    async def close(self) -> None:
        server, self.server = self.server, None  # from here _serve turns connections away
        if server is not None:
            server.close()
            self.listen.unlink(missing_ok=True)
        for task in tuple(self.connections):
            task.cancel()
        await asyncio.gather(*self.connections, return_exceptions=True)

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        self.connections.add(task)
        upstream = None
        copies: list[asyncio.Task] = []
        try:
            if self.server is None or len(self.connections) > MAX_CONNECTIONS:
                return
            try:
                from_ui, upstream = await asyncio.wait_for(asyncio.open_unix_connection(self.upstream), 5)
            except (OSError, asyncio.TimeoutError) as exc:
                if not self.unavailable:
                    LOG.warning("Z-Wave JS UI page is unavailable: %s", exc)
                self.unavailable = True
                return
            self.unavailable = False
            copies = [asyncio.create_task(_copy(reader, upstream)), asyncio.create_task(_copy(from_ui, writer))]
            await asyncio.wait(copies, return_when=asyncio.FIRST_COMPLETED)
        except asyncio.CancelledError:
            pass  # closing
        finally:
            for copy in copies:
                copy.cancel()
            await asyncio.gather(*copies, return_exceptions=True)
            for end in (upstream, writer):
                if end is not None:
                    end.close()  # sends what is still buffered first
            self.connections.discard(task)


async def _copy(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()
    except ConnectionError:
        pass
