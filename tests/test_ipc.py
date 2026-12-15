"""End-to-end tests for notifierd's IPC listeners, run without a radio."""

from __future__ import annotations

import json
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DAEMON = ROOT / "daemon" / "notifierd.py"


class DaemonProcess:
    """A dry-run daemon on ephemeral ports, with a private runtime dir."""

    def __init__(self, *extra: str, runtime_dir: Path | None = None) -> None:
        self.dir = runtime_dir or Path(tempfile.mkdtemp(prefix="notifierd-test-"))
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
                *extra,
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
        self.info = self._wait_discovery()

    def _wait_discovery(self, timeout: float = 20.0) -> dict:
        path = self.dir / "daemon.json"
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.proc.poll() is not None:
                raise AssertionError(f"daemon exited early: {self.proc.stderr.read()}")
            try:
                return json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                time.sleep(0.05)
        raise AssertionError("daemon did not write its discovery file")

    @property
    def port(self) -> int:
        return int(self.info["tcp_port"])

    @property
    def http_port(self) -> int:
        return int(self.info["http_port"])

    @property
    def udp_port(self) -> int:
        return int(self.info["udp_port"])

    def query(self, payload: dict, timeout: float = 3.0) -> dict:
        with socket.create_connection(("127.0.0.1", self.port), timeout=timeout) as sock:
            sock.settimeout(timeout)
            sock.sendall((json.dumps(payload) + "\n").encode())
            data = b""
            while b"\n" not in data:
                chunk = sock.recv(65536)
                if not chunk:
                    break
                data += chunk
        return json.loads(data.split(b"\n", 1)[0].decode())

    def status(self) -> dict:
        return self.query({"op": "status"})

    def close(self) -> None:
        if self.proc.poll() is None:
            try:
                self.query({"op": "shutdown"}, timeout=2.0)
                self.proc.wait(5)
            except (OSError, subprocess.TimeoutExpired, ValueError):
                pass
        if self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait(5)
        if self.proc.stderr is not None:
            self.proc.stderr.close()


class Session:
    """A persistent TCP producer: closing it must remove its sources."""

    def __init__(self, port: int) -> None:
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=3)
        self.sock.settimeout(3)
        self.buffer = b""

    def send(self, text: str) -> None:
        self.sock.sendall((text.rstrip("\n") + "\n").encode())

    def read(self) -> dict | None:
        while b"\n" not in self.buffer:
            chunk = self.sock.recv(65536)
            if not chunk:
                return None
            self.buffer += chunk
        line, _, self.buffer = self.buffer.partition(b"\n")
        return json.loads(line.decode())

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass

    def __enter__(self) -> "Session":
        return self

    def __exit__(self, *exc) -> None:
        self.close()


class IpcTest(unittest.TestCase):
    def start(self, *extra: str, **kwargs) -> DaemonProcess:
        daemon = DaemonProcess(*extra, **kwargs)
        self.addCleanup(daemon.close)
        return daemon

    def wait_for(self, predicate, timeout: float = 3.0) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if predicate():
                return True
            time.sleep(0.05)
        return False

    # -- TCP ---------------------------------------------------------------

    def read_event(self, watcher: Session, predicate=None, timeout: float = 5.0) -> dict:
        """Read pushed events until one matches ``predicate``."""
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                event = watcher.read()
            except (socket.timeout, TimeoutError):
                continue
            if event is None:
                self.fail("subscriber connection closed")
            if predicate is None or predicate(event):
                return event
        self.fail("expected event never arrived")

    def drain_events(self, watcher: Session, seconds: float = 1.2) -> list[dict]:
        """Collect everything the daemon pushes in the next ``seconds``."""
        events: list[dict] = []
        watcher.sock.settimeout(0.2)
        deadline = time.time() + seconds
        while time.time() < deadline:
            try:
                event = watcher.read()
            except (socket.timeout, TimeoutError):
                continue
            if event is None:
                break
            events.append(event)
        return events

    def test_state_over_persistent_tcp(self) -> None:
        daemon = self.start()
        with Session(daemon.port) as session:
            session.send('{"op":"state","state":"busy","source":"tcp-test"}')
            self.assertTrue(
                self.wait_for(lambda: daemon.status()["state"]["state"] == "busy")
            )
            sources = daemon.status()["sources"]
            self.assertEqual(sources[0]["source"], "tcp-test")
        self.assertTrue(self.wait_for(lambda: daemon.status()["state"]["state"] == "idle"))

    def test_ack_reply(self) -> None:
        daemon = self.start()
        with Session(daemon.port) as session:
            session.send('{"op":"state","state":"done","source":"ack","hold_ms":4000,"ack":true}')
            reply = session.read()
            self.assertTrue(reply["ok"])
            self.assertEqual(reply["state"], "done")
            status = daemon.status()
            self.assertEqual(status["state"]["state"], "done")
            self.assertGreater(status["state"]["hold_ms"], 3000)

    def test_release_frees_the_slot_without_closing_the_connection(self) -> None:
        daemon = self.start()
        with Session(daemon.port) as owner, Session(daemon.port) as other:
            owner.send(
                '{"op":"state","state":"busy","source":"dsh:release-test",'
                '"agent":"dsh","ack":true}'
            )
            self.assertEqual(
                owner.read(),
                {"ok": True, "state": "busy", "source": "dsh:release-test"},
            )
            self.assertEqual(daemon.status()["slots"][0]["source"], "dsh:release-test")

            # Another connection must not be able to release someone else's slot.
            other.send('{"op":"release","source":"dsh:release-test","ack":true}')
            denied = other.read()
            self.assertFalse(denied["ok"])
            self.assertIn("another connection", denied["error"])
            self.assertEqual(daemon.status()["slots"][0]["source"], "dsh:release-test")

            owner.send('{"op":"release","source":"dsh:release-test","ack":true}')
            self.assertEqual(
                owner.read(),
                {"ok": True, "released": True, "source": "dsh:release-test"},
            )
            status = daemon.status()
            self.assertEqual(status["sources"], [])
            self.assertEqual(status["state"]["state"], "idle")
            self.assertIsNone(status["slots"][0]["source"])

            # Releasing twice is harmless, and the same connection can claim a
            # slot again with its next state.
            owner.send('{"op":"release","source":"dsh:release-test","ack":true}')
            self.assertEqual(
                owner.read(),
                {"ok": True, "released": False, "source": "dsh:release-test"},
            )
            owner.send(
                '{"op":"state","state":"busy","source":"dsh:release-test",'
                '"agent":"dsh","ack":true}'
            )
            self.assertTrue(owner.read()["ok"])
            status = daemon.status()
            self.assertEqual(status["slots"][0]["source"], "dsh:release-test")
            self.assertTrue(status["sources"][0]["owned"])

    def test_bare_word_on_tcp(self) -> None:
        daemon = self.start()
        with Session(daemon.port) as session:
            session.send("auth")
            self.assertTrue(self.wait_for(lambda: daemon.status()["state"]["state"] == "auth"))
            self.assertTrue(daemon.status()["sources"][0]["source"].startswith("tcp:"))

    def test_priority_between_two_connections(self) -> None:
        daemon = self.start()
        with Session(daemon.port) as busy, Session(daemon.port) as ask:
            busy.send('{"state":"busy","source":"busy-1"}')
            ask.send('{"state":"ask","source":"ask-1","count":2}')
            self.assertTrue(self.wait_for(lambda: daemon.status()["state"]["state"] == "ask"))
            self.assertEqual(daemon.status()["state"]["count"], 2)
            ask.close()
            self.assertTrue(self.wait_for(lambda: daemon.status()["state"]["state"] == "busy"))

    def test_done_expires(self) -> None:
        daemon = self.start("--default-hold-ms", "300")
        with Session(daemon.port) as session:
            session.send('{"state":"done","source":"done-test"}')
            self.assertTrue(self.wait_for(lambda: daemon.status()["state"]["state"] == "done"))
            time.sleep(0.5)
            self.assertTrue(self.wait_for(lambda: daemon.status()["state"]["state"] == "idle"))

    def test_off_latch_and_cancel(self) -> None:
        daemon = self.start()
        with Session(daemon.port) as session:
            session.send('{"state":"off","source":"boss"}')
            self.assertTrue(self.wait_for(lambda: daemon.status()["state"]["state"] == "off"))
            session.send('{"state":"busy","source":"boss"}')
            self.assertTrue(self.wait_for(lambda: daemon.status()["state"]["state"] == "busy"))

    def test_ping_keeps_source(self) -> None:
        daemon = self.start("--source-ttl", "30")
        with Session(daemon.port) as session:
            session.send('{"state":"busy","source":"pinger"}')
            session.send('{"op":"ping"}')
            reply = session.read()
            self.assertTrue(reply["pong"])
            self.assertTrue(self.wait_for(lambda: daemon.status()["state"]["state"] == "busy"))

    def test_subscribe_receives_events(self) -> None:
        daemon = self.start()
        with Session(daemon.port) as watcher, Session(daemon.port) as producer:
            watcher.send('{"op":"subscribe"}')
            self.assertEqual(watcher.read()["event"], "subscribed")
            producer.send('{"state":"error","source":"err","hold_ms":1000}')
            event = watcher.read()
            self.assertEqual(event["event"], "state")
            self.assertEqual(event["state"], "error")
            self.assertIn("sources", event)

    def test_subscribe_pushes_unmapped_source(self) -> None:
        """A fifth source has no slot, so the frame is identical — still pushed."""
        daemon = self.start()
        with Session(daemon.port) as watcher, Session(daemon.port) as producer:
            watcher.send('{"op":"subscribe"}')
            self.assertEqual(watcher.read()["event"], "subscribed")
            for index in range(4):
                producer.send(json.dumps({"state": "busy", "source": f"s{index}"}))
            full = self.read_event(watcher, lambda e: len(e.get("sources", [])) == 4)
            producer.send(json.dumps({"state": "busy", "source": "overflow"}))
            event = self.read_event(watcher, lambda e: len(e.get("sources", [])) == 5)
            # Same occupancy mask/modes: only the source list changed.
            self.assertEqual(event["modes"], full["modes"])
            self.assertEqual(event["slots"], full["slots"])
            self.assertEqual([row["slot"] for row in event["sources"]].count(None), 1)

    def test_hold_countdown_does_not_repush(self) -> None:
        """The done/error countdown ticks `hold_left_ms`; that is not news."""
        daemon = self.start()
        with Session(daemon.port) as watcher, Session(daemon.port) as producer:
            watcher.send('{"op":"subscribe"}')
            self.assertEqual(watcher.read()["event"], "subscribed")
            producer.send(json.dumps({"state": "done", "source": "slow", "hold_ms": 6000}))
            event = self.read_event(watcher, lambda e: e.get("state") == "done")
            self.assertGreater(event["slots"][0]["hold_left_ms"], 0)
            repeats = [e for e in self.drain_events(watcher) if e.get("event") == "state"]
            self.assertEqual(repeats, [])

    # -- HTTP / UDP --------------------------------------------------------

    def test_http_post_and_get(self) -> None:
        daemon = self.start()
        body = json.dumps({"state": "ask", "source": "http-test", "ttl_ms": 400}).encode()
        request = urllib.request.Request(
            f"http://127.0.0.1:{daemon.http_port}/state", data=body, method="POST"
        )
        with urllib.request.urlopen(request, timeout=3) as response:
            reply = json.loads(response.read())
        self.assertTrue(reply["ok"])
        with urllib.request.urlopen(f"http://127.0.0.1:{daemon.http_port}/status", timeout=3) as response:
            status = json.loads(response.read())
        self.assertEqual(status["state"]["state"], "ask")
        time.sleep(0.6)
        self.assertTrue(self.wait_for(lambda: daemon.status()["state"]["state"] == "idle"))

    def test_http_health(self) -> None:
        daemon = self.start()
        with urllib.request.urlopen(f"http://127.0.0.1:{daemon.http_port}/health", timeout=3) as response:
            self.assertEqual(response.status, 200)
            self.assertTrue(json.loads(response.read())["ok"])

    def test_persist_survives_disconnect(self) -> None:
        daemon = self.start()
        with Session(daemon.port) as session:
            session.send('{"state":"busy","source":"hook","persist":true,"ack":true}')
            self.assertTrue(session.read()["ok"])
        time.sleep(0.2)
        status = daemon.status()
        self.assertEqual(status["state"]["state"], "busy")
        self.assertEqual(status["sources"][0]["source"], "hook")
        with Session(daemon.port) as session:
            session.send('{"state":"idle","source":"hook","persist":true}')
        self.assertTrue(self.wait_for(lambda: daemon.status()["state"]["state"] == "idle"))

    def test_persist_idle_removes_source(self) -> None:
        daemon = self.start()
        with Session(daemon.port) as session:
            session.send('{"state":"busy","source":"oneshot","persist":true,"ack":true}')
            self.assertTrue(session.read()["ok"])
            self.assertTrue(
                self.wait_for(
                    lambda: [row["source"] for row in daemon.status()["sources"]] == ["oneshot"]
                )
            )
            session.send('{"state":"idle","source":"oneshot","persist":true,"ack":true}')
            self.assertTrue(session.read()["ok"])
            self.assertTrue(self.wait_for(lambda: daemon.status()["sources"] == []))

    def test_theme_sets_slot_color_and_persists(self) -> None:
        daemon = self.start()
        with Session(daemon.port) as session:
            session.send('{"op":"theme","agent":"cursor","color":"#00FF88","ack":true}')
            reply = session.read()
            self.assertTrue(reply["ok"])
            self.assertEqual(reply["color"], "#00FF88")
        with Session(daemon.port) as session:
            session.send('{"state":"busy","source":"cursor-1","agent":"cursor"}')
            self.assertTrue(
                self.wait_for(
                    lambda: [
                        row["color"]
                        for row in daemon.status()["slots"]
                        if row["source"] == "cursor-1"
                    ]
                    == ["#00FF88"]
                )
            )
        status = daemon.status()
        self.assertEqual(status["themes"]["cursor"], "#00FF88")
        saved = json.loads((daemon.dir / "themes.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["themes"]["cursor"], "#00FF88")

    def test_theme_reset(self) -> None:
        daemon = self.start()
        cli = Path(__file__).resolve().parents[1] / "tools" / "notify.py"
        result = subprocess.run(
            [sys.executable, str(cli), "theme", "--agent", "cursor", "--color", "#112233",
             "--port", str(daemon.port)],
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(self.wait_for(lambda: daemon.status()["themes"].get("cursor") == "#112233"))
        result = subprocess.run(
            [sys.executable, str(cli), "theme", "--agent", "cursor", "--reset",
             "--port", str(daemon.port)],
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(self.wait_for(lambda: "cursor" not in daemon.status()["themes"]))

    def test_theme_survives_daemon_restart(self) -> None:
        first = self.start()
        with Session(first.port) as session:
            session.send('{"op":"theme","agent":"cursor","color":"#00FF88","ack":true}')
            self.assertTrue(session.read()["ok"])
        first.query({"op": "shutdown"})
        self.assertIsNotNone(first.proc.wait(10))
        second = self.start(runtime_dir=first.dir)
        self.assertEqual(second.status()["themes"].get("cursor"), "#00FF88")

    # -- theme presets -----------------------------------------------------

    def test_preset_colours_known_agents_by_default(self) -> None:
        daemon = self.start()
        with Session(daemon.port) as session:
            session.send('{"state":"busy","source":"c1","agent":"claude"}')
            self.assertTrue(
                self.wait_for(
                    lambda: daemon.status()["slots"][0]["color"] == "#D97757"
                )
            )
            session.send('{"state":"busy","source":"c2","agent":"codex"}')
            self.assertTrue(
                self.wait_for(
                    lambda: daemon.status()["slots"][1]["color"] == "#10A37F"
                )
            )

    def test_preset_switch_and_list(self) -> None:
        daemon = self.start()
        with Session(daemon.port) as session:
            session.send('{"state":"busy","source":"c1","agent":"claude"}')
            self.assertTrue(
                self.wait_for(lambda: daemon.status()["slots"][0]["color"] == "#D97757")
            )
            session.send('{"op":"preset","name":"neon","ack":true}')
            reply = session.read()
            self.assertTrue(reply["ok"])
            self.assertEqual(reply["preset"], "neon")
            self.assertTrue(
                self.wait_for(lambda: daemon.status()["slots"][0]["color"] == "#00E5FF")
            )
            self.assertEqual(daemon.status()["preset"], "neon")

            session.send('{"op":"preset","list":true}')
            listing = session.read()
            self.assertTrue(listing["ok"])
            self.assertEqual(listing["current"], "neon")
            self.assertEqual(len(listing["presets"]), 4)
            self.assertEqual(listing["presets"][0]["name"], "brand")

            session.send('{"op":"preset","name":"disco","ack":true}')
            bad = session.read()
            self.assertFalse(bad["ok"])
            self.assertIn("unknown preset", bad["error"])

    def test_explicit_theme_beats_preset_until_cleared(self) -> None:
        daemon = self.start()
        with Session(daemon.port) as session:
            session.send('{"state":"busy","source":"c1","agent":"claude"}')
            session.send('{"op":"theme","agent":"claude","color":"#112233","ack":true}')
            self.assertTrue(session.read()["ok"])
            self.assertTrue(
                self.wait_for(lambda: daemon.status()["slots"][0]["color"] == "#112233")
            )
            session.send('{"op":"preset","name":"pastel","ack":true}')
            self.assertTrue(session.read()["ok"])
            self.assertEqual(daemon.status()["slots"][0]["color"], "#112233")
            session.send('{"op":"theme","clear":true,"ack":true}')
            cleared = session.read()
            self.assertTrue(cleared["ok"])
            self.assertEqual(cleared["cleared"], 1)
            self.assertTrue(
                self.wait_for(lambda: daemon.status()["slots"][0]["color"] == "#F4A28C")
            )

    def test_preset_via_notify_cli(self) -> None:
        daemon = self.start()
        cli = Path(__file__).resolve().parents[1] / "tools" / "notify.py"
        result = subprocess.run(
            [sys.executable, str(cli), "theme", "--preset", "contrast",
             "--port", str(daemon.port)],
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(daemon.status()["preset"], "contrast")
        result = subprocess.run(
            [sys.executable, str(cli), "presets", "--port", str(daemon.port)],
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["current"], "contrast")
        self.assertEqual(len(payload["presets"]), 4)

    def test_preset_survives_daemon_restart(self) -> None:
        first = self.start()
        with Session(first.port) as session:
            session.send('{"op":"preset","name":"pastel","ack":true}')
            self.assertTrue(session.read()["ok"])
        first.query({"op": "shutdown"})
        self.assertIsNotNone(first.proc.wait(10))
        second = self.start(runtime_dir=first.dir)
        self.assertEqual(second.status()["preset"], "pastel")

    def test_no_preset_falls_back_to_slot_colours(self) -> None:
        daemon = self.start("--no-preset")
        with Session(daemon.port) as session:
            session.send('{"state":"busy","source":"c1","agent":"claude"}')
            self.assertTrue(
                self.wait_for(
                    lambda: daemon.status()["slots"][0]["color"] == "#00BEDC"
                )
            )
        self.assertEqual(daemon.status()["preset"], "")

    def test_five_sources_fill_four_slots(self) -> None:
        daemon = self.start()
        with Session(daemon.port) as session:
            for index in range(5):
                session.send(json.dumps({"state": "busy", "source": f"s{index}"}))
            self.assertTrue(self.wait_for(lambda: len(daemon.status()["sources"]) == 5))
            slots = daemon.status()["slots"]
            self.assertEqual(len(slots), 4)
            self.assertEqual(sum(1 for row in slots if row["source"] is None), 0)
            unmapped = [row for row in daemon.status()["sources"] if row["slot"] is None]
            self.assertEqual(len(unmapped), 1)
            self.assertEqual(unmapped[0]["source"], "s4")

    def test_cli_one_shot(self) -> None:
        daemon = self.start()
        cli = Path(__file__).resolve().parents[1] / "tools" / "notify.py"
        result = subprocess.run(
            [sys.executable, str(cli), "busy", "--source", "cli-test", "--port", str(daemon.port)],
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(self.wait_for(lambda: daemon.status()["state"]["state"] == "busy"))
        self.assertEqual(daemon.status()["sources"][0]["source"], "cli-test")
        result = subprocess.run(
            [sys.executable, str(cli), "off", "--port", str(daemon.port)],
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(self.wait_for(lambda: daemon.status()["state"]["state"] == "off"))

    def test_http_rejects_bad_body(self) -> None:
        daemon = self.start()
        request = urllib.request.Request(
            f"http://127.0.0.1:{daemon.http_port}/state",
            data=b'{"state":"not-a-mode"}',
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=3) as response:
            self.assertFalse(json.loads(response.read())["ok"])

    def test_udp_fire_and_forget(self) -> None:
        daemon = self.start("--udp-ttl", "0.5")
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.sendto(b'{"state":"busy","source":"udp-test"}', ("127.0.0.1", daemon.udp_port))
        self.assertTrue(self.wait_for(lambda: daemon.status()["state"]["state"] == "busy"))
        time.sleep(0.7)
        self.assertTrue(self.wait_for(lambda: daemon.status()["state"]["state"] == "idle"))

    # -- CLI / lifecycle ---------------------------------------------------

    def test_cli_status_reads_discovery_file(self) -> None:
        daemon = self.start()
        result = subprocess.run(
            [
                sys.executable,
                str(DAEMON),
                "--status",
                "--runtime-dir",
                str(daemon.dir),
            ],
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["service"], "agent-notifier")
        self.assertEqual(payload["ipc_endpoints"]["tcp"], daemon.port)

    def test_second_instance_exits_cleanly(self) -> None:
        daemon = self.start()
        result = subprocess.run(
            [
                sys.executable,
                str(DAEMON),
                "--dry-run",
                "--port",
                str(daemon.port),
                "--http-port",
                "0",
                "--no-log-file",
                "--runtime-dir",
                str(daemon.dir),
            ],
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("already running", result.stderr)

    def test_shutdown_removes_discovery_file(self) -> None:
        daemon = DaemonProcess()
        self.addCleanup(daemon.close)
        daemon.query({"op": "shutdown"})
        self.assertIsNotNone(daemon.proc.wait(10))
        self.assertFalse((daemon.dir / "daemon.json").exists())

    def test_shutdown_with_live_client(self) -> None:
        # Regression: Server.wait_closed() also waits for open connections, so a
        # long-lived producer must not keep shutdown blocked.
        daemon = DaemonProcess()
        self.addCleanup(daemon.close)
        session = Session(daemon.port)
        self.addCleanup(session.close)
        session.send('{"state":"busy","source":"live"}')
        time.sleep(0.2)
        daemon.query({"op": "shutdown"})
        self.assertIsNotNone(daemon.proc.wait(10))
        self.assertFalse((daemon.dir / "daemon.json").exists())


if __name__ == "__main__":
    unittest.main()
