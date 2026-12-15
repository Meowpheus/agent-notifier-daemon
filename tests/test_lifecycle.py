"""Standalone daemon lifecycle: detached start/stop, autostart entries.

Everything runs with ``--dry-run`` on ephemeral ports and a throw-away runtime
directory, so no BLE adapter and no board are needed.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
DAEMON = ROOT / "daemon" / "notifierd.py"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from daemon import notifierd  # noqa: E402
from daemon.notifier_runtime import wait_until_pid_gone  # noqa: E402


class LifecycleTest(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="notifierd-life-"))
        self.startup = self.dir / "startup"

    def tearDown(self) -> None:
        # Best effort: never leak a detached daemon from a failing test.
        self.run_cli("stop", "--runtime-dir", str(self.dir), "--stop-timeout", "5")
        for child in sorted(self.dir.rglob("*"), reverse=True):
            try:
                if child.is_file():
                    child.unlink()
                elif child.is_dir():
                    child.rmdir()
            except OSError:
                pass
        try:
            self.dir.rmdir()
        except OSError:
            pass

    def run_cli(self, *args: str, timeout: float = 40.0) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(DAEMON), *args],
            capture_output=True,
            text=True,
            timeout=timeout,
        )

    def start(self) -> subprocess.CompletedProcess[str]:
        return self.run_cli(
            "start",
            "--dry-run",
            "--port",
            "0",
            "--http-port",
            "0",
            "--no-log-file",
            "--runtime-dir",
            str(self.dir),
            "--start-timeout",
            "20",
        )

    def discovery(self) -> dict:
        return json.loads((self.dir / "daemon.json").read_text(encoding="utf-8"))

    def test_start_status_stop_round_trip(self) -> None:
        result = self.start()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("started", result.stdout)
        info = self.discovery()
        pid = int(info["pid"])
        self.assertTrue(pid > 0)

        status = self.run_cli("status", "--runtime-dir", str(self.dir))
        self.assertEqual(status.returncode, 0, status.stderr)
        payload = json.loads(status.stdout)
        self.assertEqual(payload["service"], "agent-notifier")
        self.assertEqual(payload["pid"], pid)
        self.assertEqual(payload["preset"], "brand")

        stopped = self.run_cli("stop", "--runtime-dir", str(self.dir))
        self.assertEqual(stopped.returncode, 0, stopped.stderr)
        self.assertIn("stopped", stopped.stdout)
        self.assertFalse((self.dir / "daemon.json").exists())

    def test_start_is_idempotent(self) -> None:
        self.assertEqual(self.start().returncode, 0)
        again = self.start()
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertIn("already running", again.stdout)

    def test_restart_replaces_the_process(self) -> None:
        self.assertEqual(self.start().returncode, 0)
        first = int(self.discovery()["pid"])
        result = self.run_cli(
            "restart",
            "--dry-run",
            "--port",
            "0",
            "--http-port",
            "0",
            "--no-log-file",
            "--runtime-dir",
            str(self.dir),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        second = int(self.discovery()["pid"])
        self.assertNotEqual(first, second)

    def test_stop_writes_a_marker_and_start_clears_it(self) -> None:
        marker = self.dir / "daemon.stopped"
        self.assertEqual(self.start().returncode, 0)
        self.assertFalse(marker.exists())
        self.assertEqual(self.run_cli("stop", "--runtime-dir", str(self.dir)).returncode, 0)
        self.assertTrue(marker.exists())
        self.assertEqual(self.start().returncode, 0)
        self.assertFalse(marker.exists())

    def test_stop_when_not_running_is_clean(self) -> None:
        result = self.run_cli("stop", "--runtime-dir", str(self.dir))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("not running", result.stdout)

    def test_stop_cleans_a_stale_discovery_file(self) -> None:
        (self.dir / "daemon.json").write_text(
            json.dumps({"service": "agent-notifier", "pid": 999999, "tcp_port": 1}),
            encoding="utf-8",
        )
        result = self.run_cli("stop", "--runtime-dir", str(self.dir))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("not running", result.stdout)
        self.assertFalse((self.dir / "daemon.json").exists())

    def test_install_writes_and_removes_the_login_entry(self) -> None:
        result = self.run_cli(
            "install",
            "--no-start",
            "--runtime-dir",
            str(self.dir),
            "--startup-dir",
            str(self.startup),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        entries = list(self.startup.iterdir())
        self.assertEqual(len(entries), 1, entries)
        entry = entries[0]
        text = entry.read_text(encoding="utf-8")
        self.assertIn("notifierd.py", text)
        self.assertIn("run", text)
        if os.name == "nt":
            self.assertEqual(entry.suffix, ".vbs")
            self.assertIn("WScript.Shell", text)
        else:
            self.assertIn("Exec=", text)

        removed = self.run_cli(
            "uninstall", "--runtime-dir", str(self.dir), "--startup-dir", str(self.startup)
        )
        self.assertEqual(removed.returncode, 0, removed.stderr)
        self.assertFalse(entry.exists())

        second = self.run_cli(
            "uninstall", "--runtime-dir", str(self.dir), "--startup-dir", str(self.startup)
        )
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertIn("not installed", second.stdout)

    def test_install_starts_the_daemon(self) -> None:
        result = self.run_cli(
            "install",
            "--dry-run",
            "--port",
            "0",
            "--http-port",
            "0",
            "--no-log-file",
            "--runtime-dir",
            str(self.dir),
            "--startup-dir",
            str(self.startup),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.dir / "daemon.json").exists())
        self.assertEqual(len(list(self.startup.iterdir())), 1)
        status = self.run_cli("status", "--runtime-dir", str(self.dir))
        self.assertEqual(status.returncode, 0, status.stderr)
        payload = json.loads(status.stdout)
        self.assertTrue(payload["autostart"])

    def test_relative_runtime_dir_survives_install(self) -> None:
        relative = os.path.relpath(self.dir, Path.cwd())
        result = self.run_cli(
            "install",
            "--no-start",
            "--runtime-dir",
            relative,
            "--startup-dir",
            str(self.startup),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        entry = next(iter(self.startup.iterdir()))
        text = entry.read_text(encoding="utf-8")
        self.assertNotIn(f"--runtime-dir {relative}", text)
        if os.name == "nt":
            self.assertRegex(text, r"--runtime-dir [\"']?[A-Za-z]:\\")
            self.assertRegex(text, r"--startup-dir [\"']?[A-Za-z]:\\")
        else:
            self.assertIn("--runtime-dir /", text)
            self.assertIn("--startup-dir /", text)

    def test_start_uses_the_detached_log(self) -> None:
        self.assertEqual(self.start().returncode, 0)
        # `spawn_daemon` always redirects the detached child's stdio here, even
        # with --no-log-file: it is where a login-start crash would show up.
        deadline = time.time() + 5
        log = self.dir / "notifierd.out.log"
        while time.time() < deadline and not log.exists():
            time.sleep(0.05)
        self.assertTrue(log.exists())


class StopRaceTest(unittest.TestCase):
    """A plugin may spawn a replacement while the old instance shuts down."""

    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="notifierd-race-"))

    def tearDown(self) -> None:
        for child in sorted(self.dir.rglob("*"), reverse=True):
            try:
                child.unlink() if child.is_file() else child.rmdir()
            except OSError:
                pass
        try:
            self.dir.rmdir()
        except OSError:
            pass

    def test_stop_accepts_a_replacement_on_the_same_port(self) -> None:
        args = notifierd.prepare_args(
            ["--runtime-dir", str(self.dir), "--stop-timeout", "1", "--no-log-file"]
        )
        first = {
            "service": "agent-notifier",
            "pid": 111,
            "ipc_endpoints": {"tcp": 7521},
        }
        second = {
            "service": "agent-notifier",
            "pid": 222,
            "ipc_endpoints": {"tcp": 7521},
        }
        with mock.patch.object(
            notifierd,
            "read_discovery",
            return_value={"service": "agent-notifier", "pid": 111, "tcp_port": 7521},
        ), mock.patch.object(
            notifierd, "running_status", side_effect=[first, second]
        ), mock.patch.object(
            notifierd, "ipc_request", return_value=None
        ) as ipc, mock.patch.object(
            notifierd, "wait_until_pid_gone", return_value=True
        ), mock.patch.object(
            notifierd, "mark_stopped"
        ) as marker:
            with mock.patch("builtins.print") as output:
                code = notifierd.cmd_stop(args)
        self.assertEqual(code, 0)
        marker.assert_called_once()
        ipc.assert_called_once()
        text = " ".join(str(call.args[0]) for call in output.call_args_list if call.args)
        self.assertIn("another instance", text)

    def test_wait_until_pid_gone_only_tracks_the_process(self) -> None:
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        try:
            self.assertFalse(wait_until_pid_gone(proc.pid, 0.3))
            proc.terminate()
            proc.wait(5)
            self.assertTrue(wait_until_pid_gone(proc.pid, 5.0))
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(5)


if __name__ == "__main__":
    unittest.main()
