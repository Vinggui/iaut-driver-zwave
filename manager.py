"""Restart the driver process inside its container."""

import os
import signal
import stat
import subprocess
import sys
import time


def main():
    socket = os.environ.get("IAUT_DRIVER_SOCKET", "")
    if not os.path.isabs(socket):
        raise SystemExit("IAUT_DRIVER_SOCKET must be an absolute path")
    stopping = False
    child = None

    def stop(signum, frame):
        nonlocal stopping
        stopping = True
        if child is not None and child.poll() is None:
            child.terminate()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    while not stopping:
        try:
            mode = os.lstat(socket).st_mode
        except FileNotFoundError:
            pass
        else:
            if not stat.S_ISSOCK(mode):
                raise RuntimeError("driver socket path exists and is not a socket")
            os.unlink(socket)
        child = subprocess.Popen(sys.argv[1:])
        while True:
            try:
                code = child.wait(timeout=20 if stopping else 0.2)
                break
            except subprocess.TimeoutExpired:
                if stopping:
                    child.kill()
                    child.wait()
                    break
        if not stopping:
            print(f"Driver exited with status {code}; restarting", file=sys.stderr, flush=True)
            time.sleep(1)


if __name__ == "__main__":
    if len(sys.argv) < 2:
        raise SystemExit("driver command required")
    main()
