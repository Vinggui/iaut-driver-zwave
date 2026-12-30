"""IAUT driver for a Z-Wave JS server."""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import os
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

import aiohttp
import grpc
from google.protobuf.struct_pb2 import Value as StructValue
from zwave_js_server.client import Client
from zwave_js_server.const import CommandClass, NodeStatus, SetValueStatus
from zwave_js_server.model.node import Node

from iaut.driver.v1 import driver_pb2 as pb
from iaut.driver.v1 import driver_pb2_grpc as rpc

from .backup import BackupError, NetworkBackup, PortalClient
from .mapping import door_lock_target, lock_device, node_value, secure_lock, sensor_device, switch_device
from .page import PAGE_SOCKET, PageRelay

LOG = logging.getLogger(__name__)
BACKUP_INTERVAL = 24 * 60 * 60
BACKUP_SETTLE = 120  # let an inclusion and its interview finish first


def is_loopback_host(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host.lower() == "localhost"


def validate_server_url(value: str) -> str:
    if not value or len(value) > 2048:
        raise ValueError("a Z-Wave JS server URL is required")
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError as exc:
        raise ValueError("invalid Z-Wave JS server URL") from exc
    if (parsed.scheme not in ("ws", "wss") or not parsed.hostname or parsed.username is not None
            or parsed.password is not None or parsed.query or parsed.fragment or port == 0):
        raise ValueError("use a ws or wss URL without credentials, query, or fragment")
    if parsed.scheme == "ws":
        if not is_loopback_host(parsed.hostname):
            raise ValueError("unencrypted WebSocket connections are allowed only on localhost")
    return value


@dataclass
class Record:
    node: Node
    message: pb.Device


class ZWaveDriver(rpc.DriverServicer):
    def __init__(self) -> None:
        self.client = None
        self.records: dict[str, Record] = {}
        self.listeners: dict[int, tuple[Node, list]] = {}
        self.subscribers: set[asyncio.Queue] = set()
        self.pending: set[str] = set()
        self.stopped = asyncio.Event()
        self.reconnect = asyncio.Event()
        self.initial_ready = asyncio.Event()
        self.server_url = "ws://127.0.0.1:3000"
        self.database: sqlite3.Connection | None = None
        self.task: asyncio.Task | None = None
        self.controller_listeners: list = []
        self.client_factory = Client
        self.initialized = False
        self.closing = False
        self.backup: NetworkBackup | None = None
        self.backup_task: asyncio.Task | None = None
        self.backup_due = asyncio.Event()
        self.page: PageRelay | None = None

    async def Init(self, request: pb.InitRequest, context: grpc.aio.ServicerContext) -> pb.InitResponse:
        if self.initialized:
            return pb.InitResponse(ok=False, error="driver already initialized")
        if request.kernel_api_version != "v1":
            return pb.InitResponse(ok=False, error="unsupported kernel API version")
        if set(request.config) - {"server_url"}:
            return pb.InitResponse(ok=False, error="unknown configuration key")
        database = None
        try:
            url = request.config.get("server_url", self.server_url)
            if request.database_path:
                database = sqlite3.connect(request.database_path)
                database.execute("CREATE TABLE IF NOT EXISTS zwave_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
                database.commit()
                saved = database.execute("SELECT value FROM zwave_settings WHERE key = 'server_url'").fetchone()
                if saved is not None:
                    url = saved[0]
            self.server_url = validate_server_url(url)
            portal = PortalClient.from_environment()
            if portal is not None and request.data_dir:
                self.backup = NetworkBackup(Path(request.data_dir) / "backup", portal)
        except (ValueError, sqlite3.Error) as exc:
            if database is not None:
                database.close()
            return pb.InitResponse(ok=False, error=str(exc) if isinstance(exc, ValueError) else "could not load driver configuration")
        ui_socket = os.environ.get("ZWAVE_UI_SOCKET", "")
        if ui_socket and request.data_dir:
            page = PageRelay(ui_socket, Path(request.data_dir) / PAGE_SOCKET)
            try:
                await page.start()
                self.page = page
            except OSError as exc:  # devices matter more than the page
                LOG.warning("could not offer the Z-Wave JS UI page: %s", exc)
        self.database = database
        self.initialized = True
        self.task = asyncio.create_task(self._connection_loop())
        capabilities = [pb.CAPABILITY_DISCOVERY]
        if self.backup is not None:
            capabilities.append(pb.CAPABILITY_BACKUP)
            self.backup_task = asyncio.create_task(self._backup_loop())
        return pb.InitResponse(ok=True, manifest=pb.Manifest(
            name="Z-Wave JS", version="0.1.0", api_version="v1", publisher="IAUT",
            permissions=[pb.PERMISSION_NETWORK], capabilities=capabilities,
            configuration_mode=pb.Configuration.MODE_FORM if database is not None else pb.Configuration.MODE_NONE,
        ))

    async def Health(self, request: pb.HealthRequest, context: grpc.aio.ServicerContext) -> pb.HealthResponse:
        if not self.initialized:
            return pb.HealthResponse(status=pb.HealthResponse.STATUS_STARTING)
        if self.task is not None and self.task.done() and not self.closing:
            return pb.HealthResponse(status=pb.HealthResponse.STATUS_FAILING, detail="Z-Wave connection task stopped")
        connected = self.client is not None and self.client.connected and self.client.driver is not None
        return pb.HealthResponse(status=pb.HealthResponse.STATUS_READY,
                                 detail="connected" if connected else "waiting for Z-Wave JS server")

    async def Discover(self, request: pb.DiscoverRequest, context: grpc.aio.ServicerContext) -> pb.DiscoverResponse:
        if self.initialized and not self.initial_ready.is_set():
            try:
                await asyncio.wait_for(self.initial_ready.wait(), 5)
            except asyncio.TimeoutError:
                pass
        return pb.DiscoverResponse(devices=[record.message for record in self.records.values()])

    async def GetConfiguration(self, request: pb.GetConfigurationRequest, context: grpc.aio.ServicerContext) -> pb.Configuration:
        if self.database is None:
            await context.abort(grpc.StatusCode.FAILED_PRECONDITION, "configuration is unavailable")
        portal_port = 8091 if is_loopback_host(urlsplit(self.server_url).hostname or "") else 0
        return pb.Configuration(mode=pb.Configuration.MODE_FORM, title="Z-Wave JS connection", local_portal_port=portal_port,
                                relayed_page=self.page is not None, fields=[
            pb.ConfigurationField(key="server_url", label="Z-Wave JS WebSocket URL", type=pb.ConfigurationField.TYPE_TEXT,
                                  description="Use localhost for ws://; remote connections require wss://.",
                                  required=True, value=StructValue(string_value=self.server_url)),
        ])

    async def ApplyConfiguration(self, request: pb.ApplyConfigurationRequest, context: grpc.aio.ServicerContext) -> pb.ApplyConfigurationResponse:
        if self.database is None or self.closing:
            return pb.ApplyConfigurationResponse(ok=False, error="configuration is unavailable")
        fields = request.values.fields
        if set(fields) != {"server_url"} or fields["server_url"].WhichOneof("kind") != "string_value":
            return pb.ApplyConfigurationResponse(ok=False, error="invalid configuration field")
        try:
            url = validate_server_url(fields["server_url"].string_value)
            with self.database:
                self.database.execute("INSERT INTO zwave_settings (key, value) VALUES ('server_url', ?) "
                                      "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (url,))
        except ValueError as exc:
            return pb.ApplyConfigurationResponse(ok=False, error=str(exc))
        except sqlite3.Error:
            return pb.ApplyConfigurationResponse(ok=False, error="could not save driver configuration")
        if self.server_url != url:
            self.server_url = url
            self.reconnect.set()
        return pb.ApplyConfigurationResponse(ok=True)

    def _attach_controller(self) -> None:
        if self.client is None or self.client.driver is None:
            return
        controller = self.client.driver.controller
        self.controller_listeners = [
            controller.on("node added", lambda event: self._attach_node(event["node"])),
            controller.on("node removed", lambda event: self._remove_node(event["node"])),
            controller.on("node added", lambda event: self.backup_due.set()),
            controller.on("node removed", lambda event: self.backup_due.set()),
        ]
        self.backup_due.set()
        for node in controller.nodes.values():
            self._attach_node(node)

    def _clear_controller(self) -> None:
        for unsubscribe in self.controller_listeners:
            unsubscribe()
        self.controller_listeners.clear()
        for node, _ in list(self.listeners.values()):
            self._remove_node(node)

    async def _connection_loop(self) -> None:
        last_failure = None
        while not self.closing:
            self.reconnect.clear()
            listen_task = None
            ready_task = None
            reconnect_task = None
            async with aiohttp.ClientSession() as session:
                client = self.client_factory(self.server_url, session)
                try:
                    await asyncio.wait_for(client.connect(), 10)
                    ready = asyncio.Event()
                    listen_task = asyncio.create_task(client.listen(ready))
                    ready_task = asyncio.create_task(ready.wait())
                    reconnect_task = asyncio.create_task(self.reconnect.wait())
                    done, _ = await asyncio.wait((listen_task, ready_task, reconnect_task), timeout=15,
                                                 return_when=asyncio.FIRST_COMPLETED)
                    if ready_task in done and ready.is_set() and not self.reconnect.is_set() and client.connected:
                        self.client = client
                        last_failure = None
                        self._attach_controller()
                        self.initial_ready.set()
                        await asyncio.wait((listen_task, reconnect_task), return_when=asyncio.FIRST_COMPLETED)
                    if listen_task.done():
                        await listen_task
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    failure = type(exc).__name__
                    if failure != last_failure:  # retried every few seconds; do not flood the log
                        LOG.warning("Z-Wave server connection failed (%s); retrying", failure)
                    last_failure = failure
                finally:
                    self._clear_controller()
                    self.client = None
                    for task in (ready_task, reconnect_task, listen_task):
                        if task is not None and not task.done():
                            task.cancel()
                    await asyncio.gather(*(task for task in (ready_task, reconnect_task, listen_task) if task is not None),
                                         return_exceptions=True)
                    try:
                        await asyncio.wait_for(client.disconnect(), 3)
                    except Exception:
                        pass
            if not self.closing and not self.reconnect.is_set():
                try:
                    await asyncio.wait_for(self.reconnect.wait(), 3)
                except asyncio.TimeoutError:
                    pass

    async def _backup_loop(self) -> None:
        """Refresh the saved copy after connecting, when devices change, and daily."""
        while True:
            try:
                await asyncio.wait_for(self.backup_due.wait(), BACKUP_INTERVAL)
            except asyncio.TimeoutError:
                pass
            while self.backup_due.is_set():
                self.backup_due.clear()
                await asyncio.sleep(BACKUP_SETTLE)
            await self._refresh_backup()

    async def _refresh_backup(self) -> None:
        try:
            await self.backup.refresh_store()
        except (BackupError, OSError) as exc:
            LOG.warning("Z-Wave backup not refreshed: %s", exc)
        if self.client is None or not self.client.connected or self.client.driver is None:
            return
        controller = self.client.driver.controller
        nodes = sorted(controller.nodes)
        # Reading the controller memory briefly turns the radio off: only do it when needed.
        if not isinstance(controller.home_id, int) or self.backup.nvm_is_current(controller.home_id, nodes):
            return
        try:
            data = await asyncio.wait_for(controller.async_backup_nvm_raw(), 180)
            self.backup.save_nvm(controller.home_id, nodes, data)
            LOG.info("Saved a copy of the Z-Wave controller memory")
        except Exception as exc:
            LOG.warning("Z-Wave controller memory not saved (%s)", type(exc).__name__)

    async def PrepareBackup(self, request: pb.PrepareBackupRequest, context: grpc.aio.ServicerContext) -> pb.PrepareBackupResponse:
        if self.backup is None:
            return pb.PrepareBackupResponse(ok=False, error="Z-Wave JS UI login for backups is not configured")
        try:
            await self.backup.export(Path(request.target_dir))
        except BackupError as exc:
            return pb.PrepareBackupResponse(ok=False, error=str(exc))
        except OSError:
            return pb.PrepareBackupResponse(ok=False, error="could not write the Z-Wave backup")
        return pb.PrepareBackupResponse(ok=True)

    async def Shutdown(self, request: pb.ShutdownRequest, context: grpc.aio.ServicerContext) -> pb.ShutdownResponse:
        await self.close()
        self.stopped.set()
        return pb.ShutdownResponse(ok=True)

    async def close(self) -> None:
        if self.closing:
            return
        self.closing = True
        for task in (self.backup_task, self.task):
            if task is not None:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        if self.page is not None:
            await self.page.close()
            self.page = None
        self._clear_controller()
        if self.database is not None:
            self.database.close()
            self.database = None

    def _emit(self, event: pb.Event) -> None:
        for queue in tuple(self.subscribers):
            if queue.qsize() >= 1024:
                self.subscribers.discard(queue)
                queue.put_nowait(None)
            else:
                queue.put_nowait(event)

    def _attach_node(self, node: Node) -> None:
        previous = self.listeners.get(node.node_id)
        if previous is not None and previous[0] is not node:
            self._remove_node(previous[0])
            previous = None
        if previous is None:
            callbacks = [node.on(name, lambda event, node=node: self._sync_node(node)) for name in (
                "ready", "interview started", "interview failed", "interview completed",
                "value added", "value updated", "value removed", "metadata updated",
                "dead", "alive", "wake up", "sleep",
            )]
            self.listeners[node.node_id] = (node, callbacks)
        self._sync_node(node)

    def _sync_node(self, node: Node) -> None:
        if self.client is None or self.client.driver is None:
            return
        home_id = self.client.driver.controller.home_id
        if not isinstance(home_id, int) or not 1 <= home_id <= 0xffffffff:
            return
        key = f"zwave-{home_id:08x}-{node.node_id}"
        previous = self.records.get(key)
        message = lock_device(home_id, node)
        if message is None:
            message = switch_device(home_id, node)
        if message is None:
            message = sensor_device(home_id, node)
        if message is None:
            if previous is not None:
                del self.records[key]
                self._emit(pb.Event(kind=pb.Event.KIND_DEVICE_REMOVED, device_id=key))
            return
        self.records[key] = Record(node, message)
        old_schema = pb.Device()
        new_schema = pb.Device()
        if previous is not None:
            old_schema.CopyFrom(previous.message)
            new_schema.CopyFrom(message)
            for item in (*old_schema.inputs, *old_schema.outputs, *new_schema.inputs, *new_schema.outputs):
                item.ClearField("value")
        if previous is None or old_schema != new_schema:
            self._emit(pb.Event(kind=pb.Event.KIND_DEVICE_ADDED, device=message))
            return
        old_values = {item.id: item.value for item in previous.message.inputs}
        for item in message.inputs:
            if old_values.get(item.id) != item.value:
                self._emit(pb.Event(kind=pb.Event.KIND_STATE, device_id=key, io_id=item.id,
                                    value=item.value, unix_ms=int(time.time() * 1000)))

    def _remove_node(self, node: Node) -> None:
        listeners = self.listeners.get(node.node_id)
        if listeners is not None and listeners[0] is node:
            for unsubscribe in listeners[1]:
                unsubscribe()
            del self.listeners[node.node_id]
        for key, record in list(self.records.items()):
            if record.node is node:
                del self.records[key]
                self._emit(pb.Event(kind=pb.Event.KIND_DEVICE_REMOVED, device_id=key))

    async def Command(self, request: pb.CommandRequest, context: grpc.aio.ServicerContext) -> pb.CommandResponse:
        def failed(message: str) -> pb.CommandResponse:
            return pb.CommandResponse(command_id=request.command_id, status=pb.CommandResponse.STATUS_FAILED, error=message)

        if self.closing or self.client is None or not self.client.connected or self.client.driver is None:
            return failed("Z-Wave server is unavailable")
        record = self.records.get(request.device_id)
        if record is None or not any(output.id == request.io_id for output in record.message.outputs):
            return failed("unknown device or unavailable control")
        node = record.node
        controller = self.client.driver.controller
        if controller.nodes.get(node.node_id) is not node or not node.ready or getattr(node, "status", None) == NodeStatus.DEAD:
            return failed("device is unavailable")
        home_id = controller.home_id
        if not isinstance(home_id, int) or not 1 <= home_id <= 0xffffffff:
            return failed("Z-Wave network identity is unavailable")
        live = lock_device(home_id, node)
        if live is None:
            live = switch_device(home_id, node)
        if (live is None or live.id != request.device_id or live.domain != record.message.domain
                or not any(output.id == request.io_id for output in live.outputs)):
            return failed("device control is no longer available")
        if record.message.domain == "lock" and request.io_id in ("lock", "unlock") and request.value == "press":
            if not secure_lock(node):
                return failed("lock is not securely included")
            target = node_value(node, CommandClass.DOOR_LOCK, "targetMode")
            value = door_lock_target(request.io_id)
        elif record.message.domain == "switch" and request.io_id == "switch" and request.value in ("on", "off"):
            target = node_value(node, CommandClass.SWITCH_BINARY, "targetValue")
            value = request.value == "on"
        else:
            return failed("unknown command")
        if target is None or target.metadata.writeable is not True:
            return failed("device control is unavailable")
        if request.device_id in self.pending:
            return failed("another command for this device is in progress")
        self.pending.add(request.device_id)
        try:
            if record.message.domain == "lock":
                cc_secure = await asyncio.wait_for(node.async_is_cc_secure(CommandClass.DOOR_LOCK), timeout=3)
                if cc_secure is not True:
                    return failed("door-lock command class is not secure")
                if (self.client is None or not self.client.connected or self.client.driver is None
                        or self.client.driver.controller is not controller or controller.nodes.get(node.node_id) is not node
                    or controller.home_id != home_id or not node.ready or not secure_lock(node)
                    or node_value(node, CommandClass.DOOR_LOCK, "targetMode") is not target
                    or target.metadata.writeable is not True):
                    return failed("lock is unavailable or not securely included")
            result = await asyncio.wait_for(node.async_set_value(target, value,
                                                                 wait_for_result=True), timeout=10)
            if result is None or result.status not in (SetValueStatus.SUCCESS, SetValueStatus.SUCCESS_UNSUPERVISED,
                                                        SetValueStatus.WORKING):
                return failed("Z-Wave device did not accept the command")
            return pb.CommandResponse(command_id=request.command_id, status=pb.CommandResponse.STATUS_ACCEPTED)
        except Exception as exc:
            LOG.warning("Z-Wave command failed (%s)", type(exc).__name__)
            return failed("Z-Wave command failed; check the device state before retrying")
        finally:
            self.pending.discard(request.device_id)

    async def Subscribe(self, request: pb.SubscribeRequest, context: grpc.aio.ServicerContext):
        queue: asyncio.Queue = asyncio.Queue()
        self.subscribers.add(queue)
        for record in self.records.values():
            queue.put_nowait(pb.Event(kind=pb.Event.KIND_DEVICE_ADDED, device=record.message))
            for item in record.message.inputs:
                queue.put_nowait(pb.Event(kind=pb.Event.KIND_STATE, device_id=record.message.id,
                                         io_id=item.id, value=item.value))
        try:
            while True:
                event = await queue.get()
                if event is None:
                    await context.abort(grpc.StatusCode.RESOURCE_EXHAUSTED, "subscriber is too slow")
                yield event
        finally:
            self.subscribers.discard(queue)