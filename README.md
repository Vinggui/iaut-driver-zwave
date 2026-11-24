# IAUT Z-Wave driver

An IAUT v1 driver connecting to a Z-Wave JS server using the same Python client
used by Home Assistant. The radio is managed by Z-Wave JS, not directly by this
driver. The SONOFF Z-Wave 800 Dongle Plus (Dongle-PZG23) is a Z-Wave USB
controller; it is not a Zigbee or Thread adapter.

This is an initial implementation, tested against simulated Z-Wave JS and gRPC
servers, **not with the physical dongle or a Schlage lock**. Schlage's Z-Wave
models may work; Wi-Fi-only Schlage models do not use Z-Wave. Check the exact
model, frequency region, and Z-Wave JS device database before pairing.

## Supported devices

- Root-endpoint Door Lock CC: reported lock state, battery when available, and
  separate Lock and Unlock buttons. AI security defaults to High. Controls are
  withheld unless inclusion is S0 Legacy, S2 Authenticated, or S2 Access
  Control; the Door Lock command class is also checked for security before each
  command. S2 Access Control is recommended when supported.
- Root-endpoint Binary Switch CC: on/off control, with Medium AI security.
- Read-only Battery, Binary Sensor, and Multilevel Sensor values on sensor-only
  nodes. PIN codes, user credentials, arbitrary configuration and notification
  values are not exposed.

The driver does not yet support multilevel switches, non-root endpoints,
thermostats, access-code management, or all Z-Wave device classes. Only fully
interviewed nodes are published. Unknown, partial, or dead lock states are shown
as `unknown`; no optimistic lock-state updates are made. A command marked
accepted means it was sent, not that the lock moved. Verify the physical state.
Devices reported by IAUT still require administrator approval.

## Secure Z-Wave JS setup

Install and run Z-Wave JS UI or a compatible Z-Wave JS server on the machine
with the USB adapter. This driver requires server schema 52; older versions are
not compatible. If the adapter is already in use, back up its NVM and existing
network security keys before changing anything. Do not reset the adapter or
regenerate keys for an existing network: doing so can disconnect secure devices.
Only one Z-Wave JS instance may own the serial adapter at a time.

An optional Docker Compose file is included for a new server. Plug in the
adapter, identify its stable `/dev/serial/by-id/...` path, then set the variables
in your own terminal and start it:

```sh
export ZWAVE_SERIAL_DEVICE=/dev/serial/by-id/REPLACE_WITH_YOUR_ADAPTER
export ZWAVE_UI_SESSION_SECRET="$(openssl rand -hex 32)"
docker compose up -d
```

Keep the session secret private. The Compose file binds the web UI and the
unauthenticated Z-Wave JS WebSocket only to the local machine. Access the UI at
`http://127.0.0.1:8091` locally, or use SSH port forwarding from another
machine. Do not expose port 3000 to the Internet or an untrusted network: anyone
who can reach the WebSocket can control devices, including locks. Protect the
UI with its own authentication as well. If IAUT runs inside a container, its
loopback interface is separate; arrange a protected TLS connection instead.

In Z-Wave JS UI:

1. Select `/dev/zwave` as the serial port, and choose the correct RF region for
   the adapter and lock. Use the supplied USB extension cable to reduce interference.
2. Set up unique S0 and all S2 network security keys for a **new** network, or
   restore your existing keys for an existing network. Keep secure backups of
   the keys and controller NVM. The Docker volume contains sensitive data; do
   not delete it as a routine cleanup. IAUT backups do not include it.
3. Enable **WS Server** under **Home Assistant** settings. The default local
   endpoint is `ws://127.0.0.1:3000`.
4. Include the Schlage lock using the Z-Wave JS UI inclusion workflow and the
   lock's own instructions. For S2, verify the device's DSK/PIN and grant the
   appropriate requested security class. An existing pairing may need exclusion
   before joining a different controller. Never share DSKs or network keys.
5. Wait for the interview to finish and verify the node's security in Z-Wave JS
   UI. Inclusion, exclusion, SmartStart, key management and controller backup
   remain in Z-Wave JS UI; this driver does not perform them.

For detailed setup and adapter guidance, see the [Z-Wave JS UI documentation](https://zwave-js.github.io/zwave-js-ui/)
and [Home Assistant Z-Wave guide](https://www.home-assistant.io/integrations/zwave_js/).

## Install in IAUT

Requires Python 3.12 or newer on the IAUT host:

```sh
python3 -m venv .venv
.venv/bin/python -m pip install .
```

Add this entry to the existing `drivers` array in the IAUT configuration,
adjusting the absolute executable path:

```json
{
  "id": "zwave",
  "cmd": "/home/gladosvm/iaut-driver-zwave/.venv/bin/iaut-driver-zwave",
  "enabled": true,
  "source": "local",
  "config": {"server_url": "ws://127.0.0.1:3000"}
}
```

Restart IAUT. An administrator can change the server URL under **Drivers →
Configure**; the saved value overrides the boot-time value. `ws://` is allowed
only for loopback addresses. Remote endpoints require `wss://` and appropriate
network access controls; TLS alone does not add authentication. The Z-Wave JS
server must be reachable directly by this driver, not through an IAUT browser.

## Development

```sh
.venv/bin/python -m pip install -e '.[dev]'
.venv/bin/python -m unittest discover -s tests -v
PATH="$PWD/.venv/bin:$PATH" /path/to/iaut/bin/iaut-driver-check \
  -driver "$PWD/tests/fake_driver.py" -device zwave-12345678-7 -io switch -value on
```

The checker command uses the included in-memory simulator. **Do not run the
checker against a real lock or switch**: it sends a real command and does not
restore the previous state. The protocol bindings are a snapshot of IAUT's v1
driver protocol; regenerate them when updating the contract.