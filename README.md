# IAUT Z-Wave driver

An IAUT v1 driver connecting to a Z-Wave JS server using the same Python client
used by Home Assistant. The radio is managed by Z-Wave JS, not directly by this
driver, so any controller supported by Z-Wave JS can be used. Zigbee and Thread
adapters are not Z-Wave controllers.

This is an initial implementation, tested with Z-Wave JS UI and a simulated
controller, lock, switch and sensor, **not with physical hardware**. Check that
your devices use Z-Wave, match your controller's frequency region, and are
listed in the Z-Wave JS device database before pairing.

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
export ZWAVE_UI_SESSION_SECRET=REPLACE_WITH_YOUR_PRIVATE_PERSISTENT_SECRET
docker compose up -d
```

Generate a strong session secret once (for example with `openssl rand -hex 32`),
store it privately, and reuse it across starts. Do not commit or share it.
Compose uses Linux host networking, avoiding Docker bridge port forwarding on
WSL mirrored networking. The UI listens on `127.0.0.1:8091` by default; protect
it with its own authentication. To allow LAN access, set `HOST` to `0.0.0.0`
in Compose and configure appropriate firewall rules. The unauthenticated Z-Wave JS WebSocket is
explicitly bound to `127.0.0.1:3000` by the read-only `zwave-network.json`;
startup refuses to run if that file is missing or does not specify loopback.
Only trusted administrators should have access to the UI and its settings.
The host and port are managed by the external file; don't change or remove them
through the UI or its API, including when restarting the gateway.
With host networking, any other listeners enabled in the UI can also be exposed
directly on the host. Do not expose port 3000 to the Internet or an untrusted
network: anyone who can reach it can control devices, including locks.

Access the UI at `http://127.0.0.1:8091` on the host. A browser on another
device needs the UI to listen on a LAN-reachable address. WSL's host network is its Linux network
namespace; Windows or LAN access still depends on WSL networking and firewalls.
If IAUT runs in Docker Compose, run this driver as the host-networked sidecar
described below; it reaches the loopback-only server without exposing it.

To migrate an existing Compose installation, stop the temporary proxy, recreate
the service with `docker compose up -d`, and set the IAUT driver URL back to
`ws://127.0.0.1:3000` under **Drivers → Configure**. Recreating the service
briefly interrupts Z-Wave; do not use `docker compose down -v`, which deletes
the sensitive Z-Wave data volume. Keep the same session secret and serial-device
settings. The container follows the adapter when it is unplugged, reattached or
missing at startup. On WSL, USB pass-through itself must be re-established after
a restart, for example with `usbipd attach` in a Windows sign-in script.

In Z-Wave JS UI:

1. Select `/dev/zwave` as the serial port, and choose the correct RF region for
   the adapter and devices. A USB extension cable can reduce interference.
2. Set up unique S0 and all S2 network security keys for a **new** network, or
   restore your existing keys for an existing network. Keep secure backups of
   the keys and controller NVM. The Docker volume contains sensitive data; do
   not delete it as a routine cleanup. See [Backup and restore](#backup-and-restore).
3. Enable **WS Server** under **Home Assistant** settings. The default local
   endpoint is `ws://127.0.0.1:3000`.
4. Include each device using the Z-Wave JS UI inclusion workflow and the
   device's own instructions. For S2, verify the device's DSK/PIN and grant the
   appropriate requested security class. An existing pairing may need exclusion
   before joining a different controller. Never share DSKs or network keys.
5. Wait for the interview to finish and verify the node's security in Z-Wave JS
   UI. Inclusion, exclusion, SmartStart, key management and controller backup
   remain in Z-Wave JS UI; this driver does not perform them.

For detailed setup and adapter guidance, see the [Z-Wave JS UI documentation](https://zwave-js.github.io/zwave-js-ui/)
and [Home Assistant Z-Wave guide](https://www.home-assistant.io/integrations/zwave_js/).

## Install beside a Docker Compose IAUT

Use this when IAUT itself runs in Compose. The driver runs in its own container
with host networking, so it can reach `ws://127.0.0.1:3000`, and talks to IAUT
over a private shared Unix socket. From the IAUT directory, build the image:

```sh
docker compose -f compose.yaml -f ../iaut-driver-zwave/compose.iaut.yaml -f ../iaut-driver-zwave/compose.iaut-build.yaml build zwave
```

Set `IAUT_ZWAVE_SOURCE` if this repository is not the sibling shown above. Add
this entry to the `drivers` array of the selected IAUT config:

```json
{ "id": "zwave", "runtime": "external", "socket": "/run/iaut-zwave/driver.sock", "enabled": true, "source": "local", "config": {"server_url": "ws://127.0.0.1:3000"} }
```

Copy `compose.iaut.yaml` to IAUT's `compose.override.yaml` if it does not exist;
otherwise merge the two without overwriting existing entries, such as another
driver's volumes. Then start IAUT with `up -d --wait`. The driver keeps retrying
until the Z-Wave JS server is reachable. The `zwave-driver-data` volume holds the
saved server URL and, if enabled, the latest network backup with its keys. Keep
the shared sockets private: they are unauthenticated.

## Install in a native IAUT

Requires Python 3.12 or newer and [uv](https://docs.astral.sh/uv/getting-started/installation/)
on the IAUT host:

```sh
uv sync --locked
```

This installs the driver into its own `.venv` using `uv.lock`. If the driver is
already running, stop IAUT before syncing its existing environment. `uv sync`
may remove packages not in the lockfile; preserve the old environment first if
you need to roll back. This does not change the separate Z-Wave JS container.

Add this entry to the existing `drivers` array in the IAUT configuration,
adjusting the absolute executable path:

```json
{
  "id": "zwave",
  "cmd": "/absolute/path/to/iaut-driver-zwave/.venv/bin/iaut-driver-zwave",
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

### Z-Wave JS UI inside IAUT

**Drivers → Configure → Open driver page** opens Z-Wave JS UI in its own window,
at home or through IAUT's remote connection. Only IAUT administrators can open
it, with their IAUT sign-in: the page can control locks and shows the security
keys. Display preferences, such as the dark theme, last until the window closes.

This needs a socket shared by both containers, which the included Compose files
set up: Z-Wave JS UI listens on it without its own sign-in (`TRUSTED_API_LISTEN`),
and `ZWAVE_UI_SOCKET` tells the driver where it is. Start the Z-Wave JS UI Compose
project first; it creates the `iaut-zwave-ui` volume. If your Z-Wave JS UI runs
differently, create that volume with `docker volume create iaut-zwave-ui`, mount it
and set the same variable there, with 10001 as the process group. Only the driver
should have access to the volume. Without `ZWAVE_UI_SOCKET` the button is not shown.

Without this socket, for a loopback Z-Wave JS server URL on a local IAUT
connection, **Drivers → Configure → Open driver portal** links
to port 8091 on the IAUT host. This is a direct HTTP link, not an IAUT proxy:
the portal needs its own authentication and the browser must be able to reach
it. Do not expose the UI to the LAN without securing it; never expose the
unauthenticated Z-Wave JS WebSocket to the LAN.

## Backup and restore

Give the driver a Z-Wave JS UI login and IAUT's own backups include the Z-Wave
network. Set these in the driver's environment (for Compose, in IAUT's private
environment file): `ZWAVE_UI_PASSWORD`, plus `ZWAVE_UI_USERNAME` (default `admin`)
and `ZWAVE_UI_URL` (default `http://127.0.0.1:8091`) if they differ. Without a
password the driver does not offer backups.

Each IAUT backup then has a `zwave` directory containing:

- `zwave-js-ui-store.zip`: security keys, settings, UI users and device data.
- `controller-nvm.bin`: a copy of the controller's memory, needed only to replace
  a broken controller. Reading it briefly turns the radio off, so it is refreshed
  only when devices are added or removed.

The driver also saves a copy after connecting, when devices change, and daily, and
uses it if Z-Wave JS UI is already stopped. **These files contain the security keys
in plain text.** Keep backups private and store a copy on another machine.

To restore into a new or damaged Z-Wave JS UI that uses the same controller, start
it, then run this in the driver's environment. It overwrites the current keys and
settings; a login is needed only if the new installation already requires one:

```sh
docker compose exec -T zwave /opt/zwave/.venv/bin/iaut-zwave-restore - --yes < zwave-js-ui-store.zip
```

Restart Z-Wave JS UI afterwards. The restored UI login replaces the current one. To
move to a replacement controller, also restore `controller-nvm.bin` with the NVM
restore in Z-Wave JS UI; this step has not been tested with this driver.

## Development

```sh
uv sync --locked --extra dev
.venv/bin/python -m unittest discover -s tests -v
PATH="$PWD/.venv/bin:$PATH" /path/to/iaut/bin/iaut-driver-check \
  -driver "$PWD/tests/fake_driver.py" -device zwave-12345678-7 -io switch -value on
```

The checker command uses the included in-memory simulator. **Do not run the
checker against a real lock or switch**: it sends a real command and does not
restore the previous state. The protocol bindings are a snapshot of IAUT's v1
driver protocol; regenerate them when updating the contract.

## License

[Apache 2.0](LICENSE), like IAUT.
