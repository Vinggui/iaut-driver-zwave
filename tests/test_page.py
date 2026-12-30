import asyncio
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from iaut.driver.v1 import driver_pb2 as pb
from iaut_zwave.driver import ZWaveDriver
from iaut_zwave.page import PageRelay


class PageTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.ui, self.page = Path(self.temp.name, "ui.sock"), Path(self.temp.name, "page.sock")

    async def start_ui(self, body=b"x" * 300_000):
        async def serve(reader, writer):
            request = await reader.readuntil(b"\n")
            writer.write(request + body)
            writer.close()
        server = await asyncio.start_unix_server(serve, path=str(self.ui))
        self.addCleanup(server.close)

    async def ask(self):
        reader, writer = await asyncio.open_unix_connection(str(self.page))
        writer.write(b"hello\n")
        try:
            return await asyncio.wait_for(reader.read(), 5)
        except ConnectionError:
            return b""
        finally:
            writer.close()

    async def test_relays_and_recovers(self):
        self.page.touch()  # stale file from an earlier run
        relay = PageRelay(str(self.ui), self.page)
        await relay.start()
        self.assertEqual(stat.S_IMODE(os.stat(self.page).st_mode), 0o600)
        self.assertEqual(await self.ask(), b"")  # Z-Wave JS UI not running yet
        await self.start_ui()
        self.assertEqual(await self.ask(), b"hello\n" + b"x" * 300_000)
        idle_reader, idle = await asyncio.open_unix_connection(str(self.page))
        await asyncio.sleep(0)
        await asyncio.wait_for(relay.close(), 5)
        self.assertEqual(await asyncio.wait_for(idle_reader.read(), 5), b"")
        idle.close()
        self.assertFalse(self.page.exists())

    async def configured(self, environment):
        driver = ZWaveDriver()
        with patch.dict(os.environ, environment, clear=True), patch.object(driver, "_connection_loop", AsyncMock()):
            result = await driver.Init(pb.InitRequest(kernel_api_version="v1", data_dir=self.temp.name,
                                                      database_path=str(Path(self.temp.name, "db"))), None)
            self.assertTrue(result.ok, result.error)
        self.addAsyncCleanup(driver.close)
        return await driver.GetConfiguration(pb.GetConfigurationRequest(), None)

    async def test_page_is_offered_only_when_set_up(self):
        self.assertFalse((await self.configured({})).relayed_page)
        self.assertFalse(self.page.exists())
        self.assertTrue((await self.configured({"ZWAVE_UI_SOCKET": str(self.ui)})).relayed_page)
        self.assertTrue(self.page.is_socket())
