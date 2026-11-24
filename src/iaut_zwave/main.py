"""Run the Z-Wave driver on IAUT's Unix socket."""

import asyncio
import logging
import os
import signal

import grpc

from iaut.driver.v1 import driver_pb2_grpc

from .driver import ZWaveDriver


async def serve() -> None:
    socket = os.environ.get("IAUT_DRIVER_SOCKET")
    if not socket or not os.path.isabs(socket):
        raise RuntimeError("IAUT_DRIVER_SOCKET must be an absolute Unix socket path")
    server = grpc.aio.server()
    driver = ZWaveDriver()
    driver_pb2_grpc.add_DriverServicer_to_server(driver, server)
    if server.add_insecure_port(f"unix:{socket}") == 0:
        raise RuntimeError("could not bind driver socket")
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, driver.stopped.set)
    await server.start()
    try:
        await driver.stopped.wait()
    finally:
        await server.stop(3)
        await driver.close()


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    try:
        asyncio.run(serve())
    except (OSError, RuntimeError) as exc:
        logging.error("Driver startup failed: %s", exc)
        raise SystemExit(1) from exc


if __name__ == "__main__":
    main()