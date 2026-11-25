import asyncio
import tempfile
import unittest
from pathlib import Path

import grpc
from aiohttp import web
from aiohttp.test_utils import TestServer
from google.protobuf.struct_pb2 import Struct

from iaut.driver.v1 import driver_pb2 as pb
from iaut.driver.v1 import driver_pb2_grpc as rpc
from iaut_zwave.driver import ZWaveDriver, validate_server_url


class IntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_client_websocket_and_grpc(self):
        sockets = []
        commands = []

        async def handler(request):
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            sockets.append(ws)
            await ws.send_json({"driverVersion": "15.0.0", "serverVersion": "3.0.0", "homeId": 0x12345678,
                                "minSchemaVersion": 52, "maxSchemaVersion": 52})
            async for message in ws:
                data = message.json()
                command = data["command"]
                commands.append(data)
                result = {}
                if command == "driver.get_log_config":
                    result = {"config": {"enabled": False}}
                elif command == "start_listening":
                    values = []
                    for prop in ("currentMode", "targetMode"):
                        values.append({"commandClass": 98, "commandClassName": "Door Lock", "property": prop,
                                       "propertyName": prop, "endpoint": 0, "value": 255, "ccVersion": 4,
                                       "metadata": {"type": "number", "readable": True, "writeable": prop == "targetMode"}})
                    result = {"state": {"driver": {"ready": True}, "controller": {"homeId": 0x12345678}, "nodes": [{
                        "nodeId": 7, "index": 7, "ready": True, "isControllerNode": False,
                        "isSecure": True, "highestSecurityClass": 2, "status": 4, "name": "Front door",
                        "values": values, "endpoints": [{"nodeId": 7, "index": 0, "commandClasses": []}],
                    }]}}
                elif command == "node.set_value":
                    result = {"result": {"status": 254}}
                elif command == "endpoint.is_cc_secure":
                    result = {"secure": True}
                await ws.send_json({"type": "result", "messageId": data["messageId"], "success": True, "result": result})
            return ws

        app = web.Application()
        app.router.add_get("/", handler)
        zwave = TestServer(app, host="127.0.0.1")
        await zwave.start_server()
        self.addAsyncCleanup(zwave.close)
        with tempfile.TemporaryDirectory() as directory:
            grpc_server = grpc.aio.server()
            driver = ZWaveDriver()
            rpc.add_DriverServicer_to_server(driver, grpc_server)
            socket = str(Path(directory) / "driver.sock")
            self.assertNotEqual(grpc_server.add_insecure_port(f"unix:{socket}"), 0)
            await grpc_server.start()
            try:
                async with grpc.aio.insecure_channel(f"unix:{socket}") as channel:
                    client = rpc.DriverStub(channel)
                    url = str(zwave.make_url("/")).replace("http:", "ws:", 1)
                    init = await client.Init(pb.InitRequest(kernel_api_version="v1", config={"server_url": url},
                                                           database_path=str(Path(directory) / "driver.sqlite3")))
                    self.assertTrue(init.ok, init.error)
                    stream = client.Subscribe(pb.SubscribeRequest())
                    added = await asyncio.wait_for(stream.read(), 5)
                    self.assertEqual(added.kind, pb.Event.KIND_DEVICE_ADDED)
                    self.assertEqual(added.device.inputs[0].value, "locked")
                    result = await client.Command(pb.CommandRequest(command_id="cmd", device_id=added.device.id,
                                                                    io_id="unlock", value="press"), timeout=5)
                    self.assertEqual(result.status, pb.CommandResponse.STATUS_ACCEPTED, result.error)
                    write = next(item for item in commands if item["command"] == "node.set_value")
                    self.assertEqual(write["value"], 0)
                    self.assertEqual(write["valueId"], {"commandClass": 98, "endpoint": 0, "property": "targetMode"})
                    found = await client.Discover(pb.DiscoverRequest())
                    self.assertEqual(found.devices[0].inputs[0].value, "locked")
                    await sockets[-1].send_json({"type": "event", "event": {"source": "node", "nodeId": 7,
                        "event": "value updated", "args": {"commandClass": 98, "property": "currentMode",
                                                               "endpoint": 0, "newValue": 0}}})
                    event = await asyncio.wait_for(stream.read(), 5)
                    while event.kind == pb.Event.KIND_STATE and (event.io_id, event.value) != ("lock_state", "unlocked"):
                        event = await asyncio.wait_for(stream.read(), 5)
                    self.assertEqual((event.kind, event.io_id, event.value), (pb.Event.KIND_STATE, "lock_state", "unlocked"))
                    node = {"nodeId": 8, "index": 8, "ready": True, "isControllerNode": False,
                            "isSecure": True, "highestSecurityClass": 2, "status": 4, "name": "Back door",
                            "values": [{"commandClass": 98, "property": "currentMode", "endpoint": 0, "value": 0,
                                        "metadata": {"type": "number", "readable": True, "writeable": False}}],
                            "endpoints": [{"nodeId": 8, "index": 0, "commandClasses": []}]}
                    await sockets[-1].send_json({"type": "event", "event": {"source": "controller", "event": "node added",
                                                                                 "node": node, "result": {"lowSecurity": False}}})
                    added_later = await asyncio.wait_for(stream.read(), 5)
                    self.assertEqual((added_later.kind, added_later.device.id), (pb.Event.KIND_DEVICE_ADDED, "zwave-12345678-8"))
                    await sockets[-1].send_json({"type": "event", "event": {"source": "controller", "event": "node removed",
                                                                                 "node": {"nodeId": 8}, "reason": 0}})
                    removed_later = await asyncio.wait_for(stream.read(), 5)
                    self.assertEqual((removed_later.kind, removed_later.device_id), (pb.Event.KIND_DEVICE_REMOVED, "zwave-12345678-8"))
                    await sockets[-1].close()
                    removed = await asyncio.wait_for(stream.read(), 5)
                    self.assertEqual(removed.kind, pb.Event.KIND_DEVICE_REMOVED)
                    result = await client.Command(pb.CommandRequest(device_id=added.device.id, io_id="unlock", value="press"))
                    self.assertEqual(result.status, pb.CommandResponse.STATUS_FAILED)
                    driver.reconnect.set()
                    added_again = await asyncio.wait_for(stream.read(), 5)
                    self.assertEqual((added_again.kind, added_again.device.id), (pb.Event.KIND_DEVICE_ADDED, added.device.id))
                    stream.cancel()
                    self.assertTrue((await client.Shutdown(pb.ShutdownRequest())).ok)
            finally:
                await grpc_server.stop(0)
                await driver.close()

    async def test_url_configuration_is_safe_and_persistent(self):
        for value in ("http://localhost:3000", "ws://192.0.2.1:3000", "ws://user:secret@localhost:3000",
                      "ws://localhost:3000/?token=secret", "ws://localhost:0"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                validate_server_url(value)
        self.assertEqual(validate_server_url("ws://127.0.0.1:3000"), "ws://127.0.0.1:3000")
        self.assertEqual(validate_server_url("wss://zwave.example.test:3000"), "wss://zwave.example.test:3000")
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / "driver.sqlite3")
            driver = ZWaveDriver()
            self.assertTrue((await driver.Init(pb.InitRequest(kernel_api_version="v1", database_path=path), None)).ok)
            self.assertEqual((await driver.GetConfiguration(pb.GetConfigurationRequest(), None)).local_portal_port, 8091)
            driver.server_url = "wss://zwave.example.test:3000"
            self.assertEqual((await driver.GetConfiguration(pb.GetConfigurationRequest(), None)).local_portal_port, 0)
            values = Struct()
            values.update({"server_url": "ws://localhost:3001"})
            self.assertTrue((await driver.ApplyConfiguration(pb.ApplyConfigurationRequest(values=values), None)).ok)
            await driver.close()
            restarted = ZWaveDriver()
            try:
                self.assertTrue((await restarted.Init(pb.InitRequest(kernel_api_version="v1", database_path=path), None)).ok)
                self.assertEqual(restarted.server_url, "ws://localhost:3001")
            finally:
                await restarted.close()