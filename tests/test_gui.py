"""GUI client tests that do not open a window.

The Tk window itself is exercised by ``python tools/notifier_gui.py --self-test``
(which builds the real widgets and closes); these tests cover the data/action
layer against a dry-run daemon so CI needs no display.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DAEMON = ROOT / "daemon" / "notifierd.py"
GUI = ROOT / "tools" / "notifier_gui.py"
for entry in (ROOT, ROOT / "tools"):
    if str(entry) not in sys.path:
        sys.path.insert(0, str(entry))

from notifier_gui import Api, TrayIcon  # noqa: E402


class GuiApiTest(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="notifierd-gui-"))
        self.proc = subprocess.Popen(
            [
                sys.executable,
                str(DAEMON),
                "--dry-run",
                "--port",
                "0",
                "--http-port",
                "0",
                "--no-log-file",
                "--runtime-dir",
                str(self.dir),
                "--tick",
                "0.1",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self.timeout = 20.0
        self.info = self._wait_discovery()

    def _wait_discovery(self) -> dict:
        path = self.dir / "daemon.json"
        deadline = time.time() + self.timeout
        while time.time() < deadline:
            if self.proc.poll() is not None:
                self.fail("daemon exited during startup")
            try:
                return json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                time.sleep(0.05)
        self.fail("daemon did not write daemon.json")

    def tearDown(self) -> None:
        try:
            with socket.create_connection(("127.0.0.1", int(self.info["tcp_port"])), timeout=2) as sock:
                sock.sendall(b'{"op":"shutdown"}\n')
                sock.recv(4096)
        except OSError:
            pass
        try:
            self.proc.wait(5)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(5)

    def test_check_mode_prints_status(self) -> None:
        result = subprocess.run(
            [
                sys.executable,
                str(GUI),
                "--check",
                "--runtime-dir",
                str(self.dir),
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        status = json.loads(result.stdout)
        self.assertEqual(status["service"], "agent-notifier")
        self.assertEqual(len(status["slots"]), 4)

    def test_api_wraps_presets_themes_and_states(self) -> None:
        api = Api(str(self.dir), None)
        # Dry-run has no board reply, but asking for one must not raise and the
        # returned snapshot still has the daemon fields.
        self.assertEqual(api.read_device()["service"], "agent-notifier")
        self.assertTrue(api.preset("neon")["ok"])
        self.assertEqual(api.status()["preset"], "neon")

        api.state("busy", "claude")
        deadline = time.time() + 5
        slots: list[dict] = []
        while time.time() < deadline:
            slots = api.status()["slots"]
            if slots[0]["agent"] == "claude":
                break
            time.sleep(0.05)
        self.assertEqual(slots[0]["agent"], "claude")
        # claude's brand colour (#D97757) was replaced by the neon preset.
        self.assertEqual(slots[0]["color"], "#00E5FF")

        api.theme("claude", "#112233")
        self.assertEqual(api.status()["themes"]["claude"], "#112233")
        api.reset_theme("claude")
        self.assertNotIn("claude", api.status()["themes"])

        api.clear_themes()
        self.assertEqual(api.status()["themes"], {})

        api.slot_map({"claude": 2})
        self.assertEqual(api.status()["slot_map"], {"claude": 2})
        api.slot_map({})
        self.assertEqual(api.status()["slot_map"], {})


class TrayTest(unittest.TestCase):
    @unittest.skipUnless(os.name == "nt", "Win32 notification area")
    def test_tray_icon_starts_and_removes(self) -> None:
        icon = ROOT / "tools" / "notifier_gui.ico"
        tray = TrayIcon(
            "notifier-gui-test",
            icon if icon.exists() else None,
            lambda: None,
            lambda action: None,
            lambda: None,
        )
        try:
            if not tray.start():
                self.skipTest(f"tray unavailable: {tray.error}")
            self.assertTrue(tray.verify(), "tray icon is not visible to the shell")
        finally:
            tray.stop()


if __name__ == "__main__":
    unittest.main()
