import unittest
from types import SimpleNamespace

from iaut.driver.v1 import driver_pb2 as pb
from zwave_js_server.const import NodeStatus, SecurityClass
from zwave_js_server.model.value import Value

from iaut_zwave.mapping import door_lock_state, door_lock_target, lock_device, sensor_device, switch_device


def make_node(secure=True, security_class=SecurityClass.S2_ACCESS_CONTROL):
    node = SimpleNamespace(node_id=7, ready=True, is_controller_node=False, is_secure=secure,
                           highest_security_class=security_class, name="Front door", label=None, values={})
    for prop, value, writable in (("currentMode", 255, False), ("targetMode", 255, True)):
        item = Value(node, {"commandClass": 98, "property": prop, "endpoint": 0, "value": value,
                            "metadata": {"type": "number", "readable": True, "writeable": writable}})
        node.values[item.value_id] = item
    return node


class LockMappingTests(unittest.TestCase):
    def test_only_confirmed_modes_are_mapped_to_locked_or_unlocked(self):
        self.assertEqual(door_lock_state(255), "locked")
        self.assertEqual(door_lock_state(0), "unlocked")
        for value in (None, 1, 2, 3, 4, 5, 254, 253, True, "255"):
            with self.subTest(value=value):
                self.assertEqual(door_lock_state(value), "unknown")

    def test_explicit_lock_and_unlock_commands(self):
        self.assertEqual(door_lock_target("lock"), 255)
        self.assertEqual(door_lock_target("unlock"), 0)
        for command in ("", "toggle", "on", "off", "LOCK"):
            with self.subTest(command=command), self.assertRaises(ValueError):
                door_lock_target(command)

    def test_secure_lock_exposes_explicit_controls_and_no_secret_values(self):
        node = make_node()
        device = lock_device(0x12345678, node)
        self.assertEqual(device.id, "zwave-12345678-7")
        self.assertEqual(device.domain, "lock")
        self.assertEqual({io.id: io.value for io in device.inputs}["lock_state"], "locked")
        self.assertEqual({io.id for io in device.outputs}, {"lock", "unlock"})
        self.assertTrue(all(io.type == pb.IO.TYPE_BUTTON and io.ai_security_level == pb.IO.AI_SECURITY_LEVEL_HIGH
                            for io in device.outputs))

    def test_insecure_unverified_or_not_ready_lock_cannot_be_controlled(self):
        for node in (make_node(False, SecurityClass.NONE), make_node(True, SecurityClass.S2_UNAUTHENTICATED),
                     make_node(True, None)):
            with self.subTest(node=node):
                self.assertEqual(list(lock_device(1, node).outputs), [])
        node = make_node()
        node.ready = False
        self.assertIsNone(lock_device(1, node))

    def test_dead_lock_never_displays_a_confirmed_state_or_controls(self):
        node = make_node()
        node.status = NodeStatus.DEAD
        device = lock_device(1, node)
        self.assertEqual(device.inputs[0].value, "unknown")
        self.assertEqual(list(device.outputs), [])

    def test_binary_switch_exposes_only_known_safe_values(self):
        node = make_node()
        node.values.clear()
        for prop, value, writable in (("currentValue", False, False), ("targetValue", False, True)):
            item = Value(node, {"commandClass": 37, "property": prop, "endpoint": 0, "value": value,
                                "metadata": {"type": "boolean", "readable": True, "writeable": writable}})
            node.values[item.value_id] = item
        device = switch_device(1, node)
        self.assertEqual((device.domain, device.inputs[0].value), ("switch", "off"))
        self.assertEqual((device.outputs[0].id, device.outputs[0].ai_security_level),
                         ("switch", pb.IO.AI_SECURITY_LEVEL_MEDIUM))
        current = next(item for item in node.values.values() if item.property_ == "currentValue")
        current.update({"value": None})
        device = switch_device(1, node)
        self.assertEqual(device.inputs[0].value, "unknown")
        self.assertEqual(list(device.outputs), [])

    def test_sensor_mapping_excludes_secret_and_arbitrary_values(self):
        node = make_node()
        node.values.clear()
        for cc, prop, value, secret in ((49, "Air temperature", 22.5, False),
                                        (48, "motion", True, False), (99, "userCode", "1234", False),
                                        (49, "hidden", 2, True)):
            item = Value(node, {"commandClass": cc, "property": prop, "endpoint": 0, "value": value,
                                "metadata": {"type": "number", "readable": True, "writeable": False,
                                             "label": prop, "secret": secret}})
            node.values[item.value_id] = item
        device = sensor_device(1, node)
        self.assertEqual(device.domain, "sensor")
        self.assertEqual({item.value for item in device.inputs}, {"22.5", "on"})
        self.assertEqual(list(device.outputs), [])
        self.assertNotIn("1234", str(device))