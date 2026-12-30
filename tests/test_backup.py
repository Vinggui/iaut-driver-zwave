import io
import json
import os
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiohttp import web
from aiohttp.test_utils import TestServer

from iaut.driver.v1 import driver_pb2 as pb
from iaut_zwave.backup import (NVM_FILE, STORE_FILE, BackupError, NetworkBackup, PortalClient, check_store)
from iaut_zwave.driver import ZWaveDriver


def store_zip(keys={"S2_AccessControl": "00" * 16}):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("settings.json", json.dumps({"zwave": {"securityKeys": keys}}))
    return buffer.getvalue()


class BackupTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.uploads, self.password = [], "test-password"

        async def login(request):
            ok = (await request.json()) == {"username": "admin", "password": self.password}
            return web.json_response({"success": ok, "user": {"token": "t"}} if ok else {"success": False})

        def allowed(request):
            return request.headers.get("Authorization") == "Bearer t"

        async def download(request):
            return web.Response(body=store_zip()) if allowed(request) else web.json_response({"success": False})

        async def upload(request):
            form = await request.post()
            if allowed(request) and form["restore"] == "true":
                self.uploads.append(form["upload"].file.read())
            return web.json_response({"success": allowed(request)})

        @web.middleware
        async def web_page_fallback(request, handler):
            if request.headers.get("Accept") != "application/json":
                return web.Response(text="<!DOCTYPE html>", content_type="text/html")
            return await handler(request)

        async def enabled(request):
            return web.json_response({"success": True, "data": True})

        app = web.Application(middlewares=[web_page_fallback])
        app.router.add_get("/api/auth-enabled", enabled)
        app.router.add_post("/api/authenticate", login)
        app.router.add_get("/api/store/backup", download)
        app.router.add_post("/api/store/upload", upload)
        self.server = TestServer(app, host="127.0.0.1")
        await self.server.start_server()
        self.addAsyncCleanup(self.server.close)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.target = self.root / "target"
        self.target.mkdir()
        self.portal = PortalClient(str(self.server.make_url("/")), "admin", self.password)

    async def test_backup_survives_a_stopped_portal_and_can_be_restored(self):
        backup = NetworkBackup(self.root / "saved", self.portal)
        backup.save_nvm(1, [1], b"memory")
        await backup.export(self.target)
        saved = (self.target / STORE_FILE).read_bytes()
        self.assertEqual((self.target / NVM_FILE).read_bytes(), b"memory")
        self.assertEqual((self.target / STORE_FILE).stat().st_mode & 0o777, 0o600)
        await self.portal.upload(saved)
        self.assertEqual(self.uploads, [saved])
        await self.server.close()
        second = self.root / "second"
        second.mkdir()
        await backup.export(second)
        self.assertEqual((second / STORE_FILE).read_bytes(), saved)

    async def test_failed_login_and_missing_keys_are_errors(self):
        self.portal.password = "wrong"
        with self.assertRaisesRegex(BackupError, "rejected"):
            await NetworkBackup(self.root / "saved", self.portal).export(self.target)
        for data in (b"", b"not a zip", store_zip({}), store_zip({"S0_Legacy": ""})):
            with self.subTest(data=data[:10]), self.assertRaises(BackupError):
                check_store(data)
        for url in ("http://192.0.2.1:8091", "ftp://localhost", "http://user:pass@localhost"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                PortalClient(url, "admin", "x")

    async def test_controller_memory_is_read_only_when_devices_change(self):
        driver = ZWaveDriver()
        driver.backup = NetworkBackup(self.root / "saved", self.portal)
        controller = SimpleNamespace(home_id=1, nodes={1: None}, async_backup_nvm_raw=AsyncMock(return_value=b"m"))
        driver.client = SimpleNamespace(connected=True, driver=SimpleNamespace(controller=controller))
        await driver._refresh_backup()
        await driver._refresh_backup()
        self.assertEqual(controller.async_backup_nvm_raw.await_count, 1)
        controller.nodes[2] = None
        await driver._refresh_backup()
        self.assertEqual(controller.async_backup_nvm_raw.await_count, 2)

    async def test_backup_is_advertised_only_with_a_login(self):
        for password, expected in (("", False), ("x", True)):
            with self.subTest(password=password), patch.dict(os.environ, {"ZWAVE_UI_PASSWORD": password}):
                driver = ZWaveDriver()
                try:
                    init = await driver.Init(pb.InitRequest(kernel_api_version="v1", data_dir=str(self.root)), None)
                    self.assertEqual(pb.CAPABILITY_BACKUP in init.manifest.capabilities, expected)
                    if not expected:
                        result = await driver.PrepareBackup(pb.PrepareBackupRequest(target_dir=str(self.target)), None)
                        self.assertFalse(result.ok)
                finally:
                    await driver.close()


if __name__ == "__main__":
    unittest.main()
