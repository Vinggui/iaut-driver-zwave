#!/usr/bin/env python3
"""IAUT protocol checker harness with an in-memory Z-Wave switch."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

from zwave_js_server.const import SetValueStatus
from zwave_js_server.event import EventBase
from zwave_js_server.model.value import SetValueResult, Value

from iaut_zwave import driver, main
from test_driver import FakeNode


class FakeController(EventBase):
    def __init__(self):
        super().__init__()
        self.home_id = 0x12345678
        node = FakeNode()
        node.values.clear()
        for prop, value, writable in (("currentValue", False, False), ("targetValue", False, True)):
            item = Value(node, {"commandClass": 37, "property": prop, "endpoint": 0, "value": value,
                                "metadata": {"type": "boolean", "readable": True, "writeable": writable}})
            node.values[item.value_id] = item

        async def change(target, value, **kwargs):
            current = next(item for item in node.values.values() if item.property_ == "currentValue")
            current.update({"value": value})
            node.emit("value updated")
            return SetValueResult({"status": SetValueStatus.SUCCESS})

        node.async_set_value = AsyncMock(side_effect=change)
        self.nodes = {node.node_id: node}


class FakeClient:
    def __init__(self, url, session):
        self.connected = False
        self.driver = None
        self.closed = asyncio.Event()

    async def connect(self):
        self.connected = True

    async def listen(self, ready):
        self.driver = SimpleNamespace(controller=FakeController())
        ready.set()
        await self.closed.wait()

    async def disconnect(self):
        self.connected = False
        self.closed.set()


driver.Client = FakeClient
main.main()