import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from iaut.driver.v1 import driver_pb2 as pb
from zwave_js_server.const import SecurityClass, SetValueStatus
from zwave_js_server.model.value import SetValueResult, Value

from iaut_zwave.driver import ZWaveDriver


class FakeNode:
    def __init__(self):
        self.node_id = 7
        self.ready = True
        self.is_controller_node = False
        self.is_secure = True
        self.highest_security_class = SecurityClass.S2_ACCESS_CONTROL
        self.name = "Front door"
        self.label = None
        self.values = {}
        self.listeners = {}
        self.async_is_cc_secure = AsyncMock(return_value=True)
        self.async_set_value = AsyncMock(return_value=SetValueResult({"status": SetValueStatus.SUCCESS}))
        for prop, value, writable in (("currentMode", 255, False), ("targetMode", 255, True)):
            item = Value(self, {"commandClass": 98, "property": prop, "endpoint": 0, "value": value,
                                "metadata": {"type": "number", "readable": True, "writeable": writable}})
            self.values[item.value_id] = item

    def on(self, name, callback):
        self.listeners.setdefault(name, []).append(callback)
        return lambda: self.listeners[name].remove(callback)

    def emit(self, name):
        for callback in list(self.listeners.get(name, [])):
            callback({"node": self})


class DriverTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.driver = ZWaveDriver()
        self.node = FakeNode()
        self.controller = SimpleNamespace(home_id=0x12345678, nodes={7: self.node})
        self.driver.client = SimpleNamespace(connected=True, driver=SimpleNamespace(controller=self.controller))
        self.driver._attach_node(self.node)
        self.key = "zwave-12345678-7"

    async def test_explicit_lock_command_never_assumes_state(self):
        result = await self.driver.Command(pb.CommandRequest(command_id="cmd", device_id=self.key,
                                                              io_id="unlock", value="press"), None)
        self.assertEqual(result.status, pb.CommandResponse.STATUS_ACCEPTED)
        self.node.async_set_value.assert_awaited_once()
        self.assertEqual(self.node.async_set_value.await_args.args[1], 0)
        self.assertEqual(self.driver.records[self.key].message.inputs[0].value, "locked")
        current = next(value for value in self.node.values.values() if value.property_ == "currentMode")
        current.update({"value": 0})
        self.node.emit("value updated")
        self.assertEqual(self.driver.records[self.key].message.inputs[0].value, "unlocked")

    async def test_lock_rejects_unverified_security_and_failure_status(self):
        self.node.is_secure = False
        result = await self.driver.Command(pb.CommandRequest(device_id=self.key, io_id="unlock", value="press"), None)
        self.assertEqual(result.status, pb.CommandResponse.STATUS_FAILED)
        self.node.async_set_value.assert_not_awaited()
        self.node.is_secure = True
        self.node.async_is_cc_secure.return_value = False
        result = await self.driver.Command(pb.CommandRequest(device_id=self.key, io_id="unlock", value="press"), None)
        self.assertEqual(result.status, pb.CommandResponse.STATUS_FAILED)
        self.node.async_set_value.assert_not_awaited()
        self.node.async_is_cc_secure.return_value = True
        self.node.async_set_value.return_value = SetValueResult({"status": SetValueStatus.FAIL})
        result = await self.driver.Command(pb.CommandRequest(device_id=self.key, io_id="unlock", value="press"), None)
        self.assertEqual(result.status, pb.CommandResponse.STATUS_FAILED)

    async def test_events_follow_actual_state_and_removal(self):
        stream = self.driver.Subscribe(pb.SubscribeRequest(), None)
        added = await asyncio.wait_for(anext(stream), 1)
        self.assertEqual(added.kind, pb.Event.KIND_DEVICE_ADDED)
        self.assertEqual(added.device.inputs[0].value, "locked")
        snapshots = [await asyncio.wait_for(anext(stream), 1) for _ in range(2)]
        self.assertEqual({item.io_id for item in snapshots}, {"lock_state", "security"})
        current = next(value for value in self.node.values.values() if value.property_ == "currentMode")
        current.update({"value": 0})
        self.node.emit("value updated")
        event = await asyncio.wait_for(anext(stream), 1)
        self.assertEqual((event.kind, event.io_id, event.value), (pb.Event.KIND_STATE, "lock_state", "unlocked"))
        self.controller.nodes.pop(7)
        self.driver._remove_node(self.node)
        event = await asyncio.wait_for(anext(stream), 1)
        self.assertEqual((event.kind, event.device_id), (pb.Event.KIND_DEVICE_REMOVED, self.key))
        await stream.aclose()

    async def test_reinterview_withholds_device_until_ready(self):
        self.node.ready = False
        self.node.emit("interview started")
        self.assertNotIn(self.key, self.driver.records)
        result = await self.driver.Command(pb.CommandRequest(device_id=self.key, io_id="unlock", value="press"), None)
        self.assertEqual(result.status, pb.CommandResponse.STATUS_FAILED)
        self.node.ready = True
        self.node.emit("ready")
        self.assertIn(self.key, self.driver.records)

    async def test_binary_switch_command_and_reported_state(self):
        self.node.values.clear()
        for prop, value, writable in (("currentValue", False, False), ("targetValue", False, True)):
            item = Value(self.node, {"commandClass": 37, "property": prop, "endpoint": 0, "value": value,
                                    "metadata": {"type": "boolean", "readable": True, "writeable": writable}})
            self.node.values[item.value_id] = item
        self.node.emit("value updated")
        stream = self.driver.Subscribe(pb.SubscribeRequest(), None)
        await asyncio.wait_for(anext(stream), 1)
        await asyncio.wait_for(anext(stream), 1)
        result = await self.driver.Command(pb.CommandRequest(device_id=self.key, io_id="switch", value="on"), None)
        self.assertEqual(result.status, pb.CommandResponse.STATUS_ACCEPTED)
        self.assertIs(self.node.async_set_value.await_args.args[1], True)
        self.assertEqual(self.driver.records[self.key].message.inputs[0].value, "off")
        current = next(value for value in self.node.values.values() if value.property_ == "currentValue")
        current.update({"value": True})
        self.node.emit("value updated")
        self.assertEqual(self.driver.records[self.key].message.inputs[0].value, "on")
        changed = await asyncio.wait_for(anext(stream), 1)
        self.assertEqual((changed.kind, changed.io_id, changed.value), (pb.Event.KIND_STATE, "switch", "on"))
        await stream.aclose()

    async def test_changed_capability_cannot_use_stale_control(self):
        self.node.values.clear()
        for prop, value, writable in (("currentValue", False, False), ("targetValue", False, True)):
            item = Value(self.node, {"commandClass": 37, "property": prop, "endpoint": 0, "value": value,
                                    "metadata": {"type": "boolean", "readable": True, "writeable": writable}})
            self.node.values[item.value_id] = item
        self.node.emit("value updated")
        marker = Value(self.node, {"commandClass": 98, "property": "currentMode", "endpoint": 0, "value": 255,
                                   "metadata": {"type": "number", "readable": True, "writeable": False}})
        self.node.values[marker.value_id] = marker
        result = await self.driver.Command(pb.CommandRequest(device_id=self.key, io_id="switch", value="on"), None)
        self.assertEqual(result.status, pb.CommandResponse.STATUS_FAILED)
        self.node.async_set_value.assert_not_awaited()

    async def test_lock_target_removed_during_security_check(self):
        async def security_check(command_class):
            target = next(value for value in self.node.values.values() if value.property_ == "targetMode")
            del self.node.values[target.value_id]
            return True

        self.node.async_is_cc_secure.side_effect = security_check
        result = await self.driver.Command(pb.CommandRequest(device_id=self.key, io_id="unlock", value="press"), None)
        self.assertEqual(result.status, pb.CommandResponse.STATUS_FAILED)
        self.node.async_set_value.assert_not_awaited()

    async def test_repeated_connection_failures_are_logged_once(self):
        attempts = 0

        class DownClient:
            def __init__(self, url, session):
                pass

            async def connect(self):
                nonlocal attempts
                attempts += 1
                driver.reconnect.set()  # skip the retry delay
                if attempts == 3:
                    driver.closing = True
                raise ConnectionError

            async def disconnect(self):
                pass

        driver = ZWaveDriver()
        driver.client_factory = DownClient
        with self.assertLogs("iaut_zwave.driver", "WARNING") as logs:
            await asyncio.wait_for(driver._connection_loop(), 5)
        self.assertEqual(attempts, 3)
        self.assertEqual(len(logs.output), 1)
