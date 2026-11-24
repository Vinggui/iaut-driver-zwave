"""Conservative Z-Wave door-lock state and command mapping."""

import hashlib
import math

from iaut.driver.v1 import driver_pb2 as pb
from zwave_js_server.const import CommandClass, NodeStatus, SecurityClass
from zwave_js_server.model.node import Node
from zwave_js_server.model.value import Value

SAFE_LOCK_SECURITY = {SecurityClass.S0_LEGACY, SecurityClass.S2_AUTHENTICATED, SecurityClass.S2_ACCESS_CONTROL}


def node_value(node: Node, command_class: int, property_name: str) -> Value | None:
    matches = [value for value in node.values.values()
               if value.command_class == command_class and value.property_ == property_name
               and value.endpoint in (None, 0) and value.property_key is None and not value.metadata.secret]
    return matches[0] if len(matches) == 1 else None


def secure_lock(node: Node) -> bool:
    try:
        return node.is_secure is True and node.highest_security_class in SAFE_LOCK_SECURITY
    except ValueError:
        return False


def door_lock_state(value: object) -> str:
    if type(value) is int and value == 255:
        return "locked"
    if type(value) is int and value == 0:
        return "unlocked"
    return "unknown"


def door_lock_target(command: str) -> int:
    if command == "lock":
        return 255
    if command == "unlock":
        return 0
    raise ValueError("unknown lock command")


def lock_device(home_id: int, node: Node) -> pb.Device | None:
    if not node.ready or node.is_controller_node:
        return None
    state = node_value(node, CommandClass.DOOR_LOCK, "currentMode")
    if state is None:
        return None
    dead = getattr(node, "status", None) == NodeStatus.DEAD
    target = node_value(node, CommandClass.DOOR_LOCK, "targetMode")
    inputs = [pb.IO(id="lock_state", name="Lock state", type=pb.IO.TYPE_TEXT,
                    value="unknown" if dead else door_lock_state(state.value)),
              pb.IO(id="security", name="Z-Wave security", type=pb.IO.TYPE_TEXT,
                    value="secure" if secure_lock(node) else "unverified or insecure")]
    battery = node_value(node, CommandClass.BATTERY, "level")
    if battery is not None and type(battery.value) is int and 0 <= battery.value <= 100:
        inputs.append(pb.IO(id="battery", name="Battery (%)", type=pb.IO.TYPE_INT, value=str(battery.value)))
    outputs = []
    if not dead and target is not None and target.metadata.writeable is True and secure_lock(node):
        for action in ("lock", "unlock"):
            outputs.append(pb.IO(id=action, name=action.title(), type=pb.IO.TYPE_BUTTON,
                                 ai_security_level=pb.IO.AI_SECURITY_LEVEL_HIGH))
    return pb.Device(id=f"zwave-{home_id:08x}-{node.node_id}", name=node.name or node.label or f"Z-Wave lock {node.node_id}",
                     domain="lock", icon="lock", inputs=inputs, outputs=outputs)


def switch_device(home_id: int, node: Node) -> pb.Device | None:
    if not node.ready or node.is_controller_node:
        return None
    if any(value.command_class in (CommandClass.DOOR_LOCK, CommandClass.LOCK) for value in node.values.values()):
        return None
    current = node_value(node, CommandClass.SWITCH_BINARY, "currentValue")
    if current is None:
        return None
    target = node_value(node, CommandClass.SWITCH_BINARY, "targetValue")
    known = type(current.value) is bool and getattr(node, "status", None) != NodeStatus.DEAD
    state = ("on" if current.value else "off") if known else "unknown"
    inputs = [pb.IO(id="switch", name="Power", type=pb.IO.TYPE_TOGGLE if known else pb.IO.TYPE_TEXT, value=state)]
    outputs = []
    if known and target is not None and target.metadata.type == "boolean" and target.metadata.writeable is True:
        outputs.append(pb.IO(id="switch", name="Power", type=pb.IO.TYPE_TOGGLE, value=state,
                             ai_security_level=pb.IO.AI_SECURITY_LEVEL_MEDIUM))
    return pb.Device(id=f"zwave-{home_id:08x}-{node.node_id}", name=node.name or node.label or f"Z-Wave switch {node.node_id}",
                     domain="switch", icon="toggle_on", inputs=inputs, outputs=outputs)


def sensor_device(home_id: int, node: Node) -> pb.Device | None:
    if not node.ready or node.is_controller_node:
        return None
    if any(value.command_class in (CommandClass.DOOR_LOCK, CommandClass.LOCK) for value in node.values.values()):
        return None
    inputs = []
    for value in node.values.values():
        if (value.command_class not in (CommandClass.SENSOR_BINARY, CommandClass.SENSOR_MULTILEVEL, CommandClass.BATTERY)
                or value.metadata.secret or value.metadata.readable is not True):
            continue
        data = value.value
        if type(data) is bool:
            display, io_type = ("on" if data else "off"), pb.IO.TYPE_TOGGLE
        elif type(data) is int:
            if value.command_class == CommandClass.BATTERY and not 0 <= data <= 100:
                continue
            display, io_type = str(data), pb.IO.TYPE_INT
        elif type(data) is float and math.isfinite(data):
            display, io_type = str(data), pb.IO.TYPE_DOUBLE
        else:
            continue
        label = value.metadata.label or value.property_name or str(value.property_)
        if value.metadata.unit:
            label += " (" + value.metadata.unit + ")"
        key = hashlib.sha256(value.value_id.encode()).hexdigest()[:16]
        inputs.append(pb.IO(id="sensor-" + key, name=label[:128], type=io_type, value=display))
    if not inputs:
        return None
    return pb.Device(id=f"zwave-{home_id:08x}-{node.node_id}", name=node.name or node.label or f"Z-Wave sensor {node.node_id}",
                     domain="sensor", icon="sensors", inputs=inputs)