"""ESP32-C3 SuperMini single-WS2812 variant tests.

The C3 firmware advertises one 1x1 slot on GPIO8.  These tests pin the build
defaults and the host rule that turns a one-slot device into a summary lamp:
without a pinned source, the highest-priority live source gets the LED.
"""

from __future__ import annotations

import sys
import tempfile
import unittest
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from daemon.notifier_ble import BleLink  # noqa: E402
from daemon.notifier_core import StateBoard, parse_payload  # noqa: E402
from daemon.notifierd import Daemon, prepare_args  # noqa: E402


class Clock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now


def state_event(state: str, source: str, **extra):
    event = parse_payload({"op": "state", "state": state, "source": source, **extra})
    assert event["op"] == "state", event
    return event


class SingleSlotSummaryTest(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = Clock()
        self.board = StateBoard(slot_count=1, clock=self.clock)

    def apply(self, state: str, source: str, **extra) -> None:
        self.board.apply(state_event(state, source, **extra), owner="test-peer")

    def test_highest_priority_source_gets_the_only_slot(self) -> None:
        self.apply("idle", "alpha")
        self.assertEqual(self.board.slots, ["alpha"])
        self.assertIsNone(self.board.slot_of("beta"))
        self.apply("busy", "beta")
        self.assertEqual(self.board.slots, ["beta"])
        self.apply("auth", "gamma", count=1)
        self.assertEqual(self.board.slots, ["gamma"])
        self.assertEqual(self.board.frame_line()["m"], [5])

    def test_tie_keeps_the_earlier_source(self) -> None:
        self.apply("busy", "alpha")
        self.apply("busy", "beta")
        self.assertEqual(self.board.slots, ["alpha"])
        self.apply("idle", "alpha")
        self.assertEqual(self.board.slots, ["beta"])

    def test_hold_expiry_hands_the_lamp_back(self) -> None:
        self.apply("idle", "alpha")
        self.apply("done", "beta", hold_ms=1000)
        self.assertEqual(self.board.slots, ["beta"])
        self.clock.now += 2.0
        self.assertTrue(self.board.tick())
        self.assertEqual(self.board.slots, ["alpha"])
        self.assertEqual(self.board.frame_line()["m"], [1])

    def test_pinned_source_still_wins_the_only_slot(self) -> None:
        board = StateBoard(
            slot_count=1, clock=self.clock, slot_map={"alpha": 0, "beta": 0}
        )
        board.apply(state_event("idle", "alpha"), owner="test-peer")
        board.apply(state_event("auth", "beta", count=1), owner="test-peer")
        self.assertEqual(board.slots, ["alpha"])
        self.assertEqual(board.frame_line()["m"], [1])
        self.assertEqual(len(board.slot_conflicts()), 1)

    def test_one_slot_frame_uses_the_selected_sources_theme(self) -> None:
        self.apply("busy", "alpha", agent="claude")
        self.apply("busy", "beta", agent="codex")
        # Both are busy, so the earlier source keeps the LED; its theme is used.
        frame = self.board.frame_line(
            {"claude": (0x11, 0x22, 0x33), "codex": (0xAA, 0xBB, 0xCC)}
        )
        self.assertEqual(frame["cmd"], "frame")
        for key in ("a", "m", "c", "h", "n"):
            self.assertEqual(len(frame[key]), 1, key)
        self.assertEqual(frame["a"], [1])
        self.assertEqual(frame["m"], [2])
        self.assertEqual(frame["c"], [0x112233])


class C3IdentityTest(unittest.TestCase):
    def test_c3_hello_is_identified_as_one_single_pixel_slot(self) -> None:
        logs: list[str] = []
        link = BleLink(dry_run=True, expected_slots=4, log=logs.append)
        link._on_board_line(
            {
                "hello": 1,
                "fw": "agent-notifier/4.2.0-c3",
                "name": "AgentNotifier",
                "board": "esp32c3-supermini",
                "family": "single",
                "gpio": 8,
                "pixels": 1,
                "slots": 1,
                "leds": 1,
                "layout": "1x1",
                "max_brightness": 40,
            }
        )
        status = link.status()
        self.assertEqual(status["board"], "esp32c3-supermini")
        self.assertEqual(status["family"], "single")
        self.assertEqual(status["profile"], "single-1slot")
        self.assertEqual(status["board_gpio"], 8)
        self.assertEqual(status["pixels"], 1)
        self.assertEqual(status["slots"], 1)
        self.assertTrue(status["slots_mismatch"])


class C3DaemonAdoptionTest(unittest.TestCase):
    def test_daemon_follows_c3_hello_from_four_slots_to_one(self) -> None:
        runtime = Path(tempfile.gettempdir()) / f"notifierd-c3-{uuid.uuid4().hex}"
        runtime.mkdir()
        self.addCleanup(self._remove_tree, runtime)
        args = prepare_args(
            [
                "--dry-run",
                "--no-ble",
                "--port",
                "0",
                "--http-port",
                "0",
                "--no-log-file",
                "--runtime-dir",
                str(runtime),
            ]
        )
        logs: list[str] = []
        daemon = Daemon(args, logs.append)
        self.assertEqual(daemon.led_count, 4)
        daemon.ble.hello = {
            "hello": 1,
            "fw": "agent-notifier/4.2.0-c3",
            "board": "esp32c3-supermini",
            "family": "single",
            "gpio": 8,
            "pixels": 1,
            "slots": 1,
            "leds": 1,
            "layout": "1x1",
        }
        daemon._adopt_board_slots()
        self.assertEqual(daemon.led_count, 1)
        self.assertEqual(daemon.board.slot_count, 1)
        self.assertEqual(daemon.ble.expected_slots, 1)
        self.assertEqual(len(daemon.status()["slots"]), 1)
        self.assertTrue(any("driving 1" in line for line in logs))

        # Two live agents: the higher-priority one gets the single-element frame.
        daemon.board.apply(state_event("idle", "alpha"), owner="test-peer")
        daemon.board.apply(
            state_event("auth", "beta", count=1), owner="test-peer"
        )
        daemon._sync("c3 test")
        self.assertEqual(daemon.ble.desired["m"], [5])
        self.assertEqual(len(daemon.ble.desired["a"]), 1)
        self.assertEqual(daemon.status()["slots"][0]["agent"], "beta")

    @staticmethod
    def _remove_tree(path: Path) -> None:
        for child in sorted(path.rglob("*"), reverse=True):
            try:
                child.unlink() if child.is_file() else child.rmdir()
            except OSError:
                pass
        try:
            path.rmdir()
        except OSError:
            pass


if __name__ == "__main__":
    unittest.main()
