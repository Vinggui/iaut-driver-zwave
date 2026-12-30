import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest


MANAGER = Path(__file__).resolve().parents[1] / "manager.py"


class ManagerTests(unittest.TestCase):
    def test_restarts_driver_and_stops_cleanly(self):
        with tempfile.TemporaryDirectory() as directory:
            marker = Path(directory) / "starts"
            env = dict(os.environ, IAUT_DRIVER_SOCKET=str(Path(directory) / "driver.sock"))
            code = "import pathlib,sys; p=pathlib.Path(sys.argv[1]); p.open('a').write('x')"
            process = subprocess.Popen([sys.executable, str(MANAGER), sys.executable, "-c", code, str(marker)], env=env)
            try:
                deadline = time.monotonic() + 6
                while time.monotonic() < deadline:
                    if marker.exists() and marker.read_text() == "xx":
                        break
                    time.sleep(0.05)
                self.assertEqual(marker.read_text(), "xx")
            finally:
                process.terminate()
                process.wait(timeout=5)
            self.assertEqual(process.returncode, 0)

    def test_refuses_to_delete_non_socket(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "driver.sock"
            path.write_text("keep")
            env = dict(os.environ, IAUT_DRIVER_SOCKET=str(path))
            result = subprocess.run([sys.executable, str(MANAGER), sys.executable, "-c", "pass"],
                                    env=env, capture_output=True, text=True, timeout=5)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(path.read_text(), "keep")


if __name__ == "__main__":
    unittest.main()
