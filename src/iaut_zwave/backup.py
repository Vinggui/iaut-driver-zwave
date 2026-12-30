"""Back up a Z-Wave JS UI installation: security keys, settings, device data and controller memory.

Z-Wave JS UI owns the keys and settings, so they are read through its authenticated
API. The files contain the network's security keys in plain text: keep them private.
"""

import argparse
import asyncio
import io
import json
import logging
import os
import sys
import zipfile
from pathlib import Path
from urllib.parse import urlsplit

import aiohttp

LOG = logging.getLogger(__name__)
STORE_FILE = "zwave-js-ui-store.zip"
NVM_FILE = "controller-nvm.bin"
NVM_INFO_FILE = "controller-nvm.json"
MAX_STORE_BYTES = 64 * 1024 * 1024
# Without this, Z-Wave JS UI answers API requests with its web page.
HEADERS = {"Accept": "application/json"}


class BackupError(Exception):
    """A backup problem whose message is safe to show."""


def write_private(path: Path, data: bytes) -> None:
    temporary = path.with_name(path.name + ".new")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "wb") as file:
        file.write(data)
    os.replace(temporary, path)


def check_store(data: bytes) -> None:
    """Refuse an archive that would not bring the network's security keys back."""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            if archive.testzip() is not None:
                raise BackupError("the Z-Wave JS UI backup is damaged")
            keys = json.loads(archive.read("settings.json")).get("zwave", {}).get("securityKeys", {})
    except (zipfile.BadZipFile, KeyError, ValueError, AttributeError) as exc:
        raise BackupError("Z-Wave JS UI did not return a usable backup") from exc
    if not isinstance(keys, dict) or not any(keys.values()):
        raise BackupError("the Z-Wave JS UI backup contains no security keys")


class PortalClient:
    """Minimal client for the Z-Wave JS UI backup API."""

    def __init__(self, url: str, username: str, password: str) -> None:
        parsed = urlsplit(url)
        loopback = parsed.hostname in ("127.0.0.1", "::1", "localhost")
        if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username is not None:
            raise ValueError("ZWAVE_UI_URL must be an http or https URL without credentials")
        if parsed.scheme == "http" and not loopback:
            raise ValueError("ZWAVE_UI_URL may use http only on localhost")
        self.url, self.username, self.password = url.rstrip("/"), username, password

    @classmethod
    def from_environment(cls) -> "PortalClient | None":
        password = os.environ.get("ZWAVE_UI_PASSWORD", "")
        if not password:
            return None
        return cls(os.environ.get("ZWAVE_UI_URL") or "http://127.0.0.1:8091",
                   os.environ.get("ZWAVE_UI_USERNAME") or "admin", password)

    async def _login(self, session: aiohttp.ClientSession) -> dict[str, str]:
        async with session.get(self.url + "/api/auth-enabled") as response:
            if (await response.json()).get("data") is False:
                return {}
        async with session.post(self.url + "/api/authenticate",
                                json={"username": self.username, "password": self.password}) as response:
            body = await response.json()
        if body.get("success") is not True:
            raise BackupError("Z-Wave JS UI rejected the backup login")
        return {"Authorization": "Bearer " + body["user"]["token"]}

    async def download(self) -> bytes:
        try:
            async with aiohttp.ClientSession(headers=HEADERS, timeout=aiohttp.ClientTimeout(total=20)) as session:
                headers = await self._login(session)
                async with session.get(self.url + "/api/store/backup", headers=headers) as response:
                    response.raise_for_status()
                    data = bytearray()
                    async for chunk in response.content.iter_chunked(65536):
                        data += chunk
                        if len(data) > MAX_STORE_BYTES:
                            raise BackupError("the Z-Wave JS UI backup is too large")
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError, KeyError) as exc:
            raise BackupError("could not reach the Z-Wave JS UI backup API") from exc
        check_store(bytes(data))
        return bytes(data)

    async def upload(self, data: bytes) -> None:
        check_store(data)
        form = aiohttp.FormData()
        form.add_field("restore", "true")
        form.add_field("upload", data, filename="restore.zip", content_type="application/zip")
        try:
            async with aiohttp.ClientSession(headers=HEADERS, timeout=aiohttp.ClientTimeout(total=60)) as session:
                headers = await self._login(session)
                async with session.post(self.url + "/api/store/upload", headers=headers, data=form) as response:
                    body = await response.json()
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError, KeyError) as exc:
            raise BackupError("could not reach the Z-Wave JS UI restore API") from exc
        if body.get("success") is not True:
            raise BackupError("Z-Wave JS UI refused the restore")


class NetworkBackup:
    """Keeps the latest copy in the driver's data directory, so that a backup still
    succeeds when Z-Wave JS UI stops before IAUT does."""

    def __init__(self, directory: Path, portal: PortalClient) -> None:
        self.directory, self.portal = directory, portal

    def _prepare(self) -> None:
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)

    async def refresh_store(self) -> None:
        data = await self.portal.download()
        self._prepare()
        write_private(self.directory / STORE_FILE, data)

    def nvm_is_current(self, home_id: int, nodes: list[int]) -> bool:
        try:
            info = json.loads((self.directory / NVM_INFO_FILE).read_text())
            return (self.directory / NVM_FILE).is_file() and info == {"home_id": home_id, "nodes": nodes}
        except (OSError, ValueError):
            return False

    def save_nvm(self, home_id: int, nodes: list[int], data: bytes) -> None:
        self._prepare()
        write_private(self.directory / NVM_FILE, data)
        write_private(self.directory / NVM_INFO_FILE, json.dumps({"home_id": home_id, "nodes": nodes}).encode())

    async def export(self, target: Path) -> None:
        try:
            await self.refresh_store()
        except BackupError as exc:
            if not (self.directory / STORE_FILE).is_file():
                raise
            LOG.warning("Using the last saved Z-Wave backup: %s", exc)
        for name in (STORE_FILE, NVM_FILE, NVM_INFO_FILE):
            source = self.directory / name
            if source.is_file():
                write_private(target / name, source.read_bytes())


def restore_main() -> None:
    parser = argparse.ArgumentParser(
        description="Restore Z-Wave security keys, settings and device data into Z-Wave JS UI. "
                    "This overwrites the current ones. Set ZWAVE_UI_PASSWORD if it requires a login.")
    parser.add_argument("backup", type=Path, help=f"{STORE_FILE}, or - to read it from standard input")
    parser.add_argument("--yes", action="store_true", help="confirm overwriting the current network settings")
    options = parser.parse_args()
    try:
        data = sys.stdin.buffer.read(MAX_STORE_BYTES + 1) if str(options.backup) == "-" else options.backup.read_bytes()
        check_store(data)
        if not options.yes:
            raise BackupError("this overwrites the current keys and settings; run again with --yes to continue")
        portal = PortalClient(os.environ.get("ZWAVE_UI_URL") or "http://127.0.0.1:8091",
                              os.environ.get("ZWAVE_UI_USERNAME") or "admin", os.environ.get("ZWAVE_UI_PASSWORD", ""))
        asyncio.run(portal.upload(data))
    except (BackupError, OSError, ValueError) as exc:
        raise SystemExit(f"Restore failed: {exc}") from exc
    print("Restored. Restart Z-Wave JS UI now so that it loads the restored keys and settings.")
