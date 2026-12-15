"""Slot count: the board's `hello.slots` decides, unless `--leds` pins one."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from daemon.notifier_core import (  # noqa: E402
    DEFAULT_SLOTS,
    MAX_SLOTS,
    StateBoard,
    normalise_slot_map,
    parse_payload,
    parse_slot_map,
    resolve_slot_count,
)
from daemon.notifierd import Daemon, prepare_args  # noqa: E402


class Recording:
    """Callable logger that keeps the lines instead of printing them."""

    def __init__(self) -> None:
        self.lines: list[str] = []

    def __call__(self, message: str) -> None:
        self.lines.append(message)


class Clock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now


def state_event(state: str, source: str, **extra):
    event = parse_payload({"op": "state", "state": state, "source": source, **extra})
    assert event["op"] == "state", event
    return event


class ResolveTest(unittest.TestCase):
    def test_board_wins_over_the_default(self) -> None:
        self.assertEqual(resolve_slot_count(2), 2)
        self.assertEqual(resolve_slot_count(1), 1)
        self.assertEqual(resolve_slot_count(8), 8)

    def test_explicit_leds_wins_over_the_board(self) -> None:
        self.assertEqual(resolve_slot_count(4, 2, True), 2)
        self.assertEqual(resolve_slot_count(8, 2, True), 2)

    def test_capped_to_max_slots(self) -> None:
        self.assertEqual(resolve_slot_count(99), MAX_SLOTS)
        self.assertEqual(resolve_slot_count(99, MAX_SLOTS, True), MAX_SLOTS)

    def test_unknown_board_falls_back_to_requested(self) -> None:
        self.assertEqual(resolve_slot_count(None), DEFAULT_SLOTS)
        self.assertEqual(resolve_slot_count(None, 2), 2)
        self.assertEqual(resolve_slot_count(None, 0, True), 1)


class SlotMapTest(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = Clock()

    def make(self, mapping: dict[str, int], slots: int = 4) -> StateBoard:
        return StateBoard(slot_count=slots, clock=self.clock, slot_map=mapping)

    @staticmethod
    def apply(board: StateBoard, state: str, source: str, agent: str | None = None) -> None:
        board.apply(state_event(state, source, agent=agent or source), owner=source)

    def test_pinned_agent_gets_its_slot(self) -> None:
        board = self.make({"beta": 2})
        self.apply(board, "busy", "alpha")
        self.apply(board, "busy", "beta")
        self.assertEqual(board.slots[0], "alpha")
        self.assertIsNone(board.slots[1])
        self.assertEqual(board.slots[2], "beta")

    def test_unmapped_sources_fill_the_remaining_slots(self) -> None:
        board = self.make({"beta": 2})
        for source in ("alpha", "beta", "gamma"):
            self.apply(board, "busy", source)
        self.assertEqual(board.slots, ["alpha", "gamma", "beta", None])

    def test_setting_a_map_moves_a_live_source(self) -> None:
        board = self.make({})
        self.apply(board, "busy", "alpha")
        self.apply(board, "busy", "beta")
        self.assertTrue(board.set_slot_map({"beta": 0}))
        self.assertEqual(board.slots[:2], ["beta", "alpha"])

    def test_two_pins_for_one_slot_first_wins(self) -> None:
        board = self.make({"alpha": 1, "beta": 1})
        self.apply(board, "busy", "alpha")
        self.apply(board, "busy", "beta")
        self.assertEqual(board.slots[1], "alpha")
        self.assertEqual(board.slots[0], "beta")
        conflicts = board.slot_conflicts()
        self.assertEqual(conflicts[0]["agent"], "beta")
        self.assertEqual(conflicts[0]["preferred_slot"], 1)
        self.assertEqual(conflicts[0]["slot"], 0)

    def test_out_of_range_pin_is_ignored(self) -> None:
        board = self.make({"alpha": 9})
        self.apply(board, "busy", "alpha")
        self.assertEqual(board.slots[0], "alpha")
        self.assertIsNone(board.describe()[0]["preferred_slot"])

    def test_parse_slot_map(self) -> None:
        self.assertEqual(parse_slot_map("dsh=0, claude=2"), {"dsh": 0, "claude": 2})
        with self.assertRaises(ValueError):
            parse_slot_map("dsh")
        with self.assertRaises(ValueError):
            parse_slot_map("dsh=99")

    def test_normalise_slot_map_drops_junk(self) -> None:
        self.assertEqual(
            normalise_slot_map({"a": 1, "b": "2", "bad": -1, "flag": True}),
            {"a": 1, "b": 2},
        )

    def test_slotmap_message(self) -> None:
        event = parse_payload({"op": "slotmap", "map": {"claude": 3}})
        self.assertEqual(event["op"], "slotmap")
        self.assertTrue(event["replace"])
        self.assertEqual(event["map"], {"claude": 3})
        event = parse_payload({"op": "slotmap", "agent": "dsh", "slot": 2})
        self.assertEqual(event["agent"], "dsh")
        self.assertEqual(event["slot"], 2)


class BoardResizeTest(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = Clock()
        self.board = StateBoard(clock=self.clock)

    def apply(self, state: str, source: str) -> None:
        self.board.apply(state_event(state, source), owner=source)

    def test_shrink_keeps_the_earliest_sources(self) -> None:
        for index in range(4):
            self.apply("busy", f"s{index}")
        self.assertTrue(self.board.set_slot_count(2))
        self.assertEqual(self.board.slot_count, 2)
        self.assertEqual([row["source"] for row in self.board.slot_snapshot()], ["s0", "s1"])
        unmapped = [row for row in self.board.describe() if row["slot"] is None]
        self.assertEqual([row["source"] for row in unmapped], ["s2", "s3"])
        # The frame the board would get is two elements long, not four.
        self.assertEqual(len(self.board.frame_line()["a"]), 2)

    def test_grow_reseats_the_waiting_sources(self) -> None:
        for index in range(4):
            self.apply("busy", f"s{index}")
        self.board.set_slot_count(2)
        self.board.set_slot_count(4)
        self.assertEqual(len(self.board.slot_snapshot()), 4)
        self.assertEqual([row["slot"] for row in self.board.describe()], [0, 1, 2, 3])

    def test_same_count_is_a_no_op(self) -> None:
        self.assertFalse(self.board.set_slot_count(self.board.slot_count))
        self.assertTrue(self.board.set_slot_count(1))
        self.assertFalse(self.board.set_slot_count(1))

    def test_count_is_clamped(self) -> None:
        self.board.set_slot_count(99)
        self.assertEqual(self.board.slot_count, MAX_SLOTS)
        self.board.set_slot_count(0)
        self.assertEqual(self.board.slot_count, 1)


class DaemonAdoptionTest(unittest.TestCase):
    def start(self, *extra: str) -> Daemon:
        runtime = Path(tempfile.mkdtemp(prefix="notifierd-slots-"))
        args = prepare_args(
            ["--dry-run", "--no-ble", "--port", "0", "--http-port", "0",
             "--no-log-file", "--runtime-dir", str(runtime), *extra]
        )
        self.recorder = Recording()
        return Daemon(args, self.recorder)

    def announce(self, daemon: Daemon, **hello) -> None:
        daemon.ble.hello = {"hello": 1, **hello}
        daemon._adopt_board_slots()

    def test_follows_the_board_by_default(self) -> None:
        daemon = self.start()
        self.assertEqual(daemon.led_count, DEFAULT_SLOTS)
        self.announce(daemon, family="matrix", slots=2, leds=2)
        self.assertEqual(daemon.led_count, 2)
        self.assertEqual(daemon.board.slot_count, 2)
        self.assertEqual(daemon.ble.expected_slots, 2)
        self.assertEqual(len(daemon.status()["slots"]), 2)
        discovery = json.loads(daemon.discovery_path.read_text(encoding="utf-8"))
        self.assertEqual(discovery["leds"], 2)
        self.assertTrue(any("driving 2" in line for line in self.recorder.lines))

    def test_follows_an_eight_slot_board(self) -> None:
        daemon = self.start()
        self.announce(daemon, family="sk6812", board="sk6812rgbw8", slots=8, leds=8)
        self.assertEqual(daemon.led_count, 8)
        self.assertEqual(daemon.board.slot_count, 8)
        self.assertEqual(daemon.ble.expected_slots, 8)
        self.assertEqual(len(daemon.status()["slots"]), 8)
        self.assertTrue(any("driving 8" in line for line in self.recorder.lines))

    def test_caps_a_board_above_the_ceiling(self) -> None:
        daemon = self.start()
        self.announce(daemon, family="strip", board="strip16", slots=16, leds=16)
        self.assertEqual(daemon.led_count, MAX_SLOTS)
        self.assertEqual(daemon.ble.expected_slots, MAX_SLOTS)
        self.assertTrue(any(f"capped at {MAX_SLOTS}" in line for line in self.recorder.lines))

    def test_explicit_leds_pins_the_count(self) -> None:
        daemon = self.start("--leds", "3")
        self.announce(daemon, family="matrix", slots=4, leds=4)
        self.assertEqual(daemon.led_count, 3)
        self.assertEqual(len(daemon.status()["slots"]), 3)
        self.assertTrue(any("keeping --leds 3" in line for line in self.recorder.lines))

    def test_legacy_hello_falls_back_to_leds(self) -> None:
        """4.0 firmware has no `slots`; its `leds` still means slots here."""
        daemon = self.start()
        self.announce(daemon, fw="agent-notifier/4.0.0", leds=2)
        self.assertEqual(daemon.led_count, 2)
        self.assertEqual(daemon.ble.expected_slots, 2)

    def test_slot_map_cli_and_runtime_update(self) -> None:
        daemon = self.start("--slot-map", "claude=2")
        self.assertEqual(daemon.board.slot_map, {"claude": 2})
        reply = daemon._dispatch(
            '{"op":"slotmap","map":{"dsh":1}}', owner=99, via="tcp"
        )
        self.assertTrue(reply["ok"])
        self.assertEqual(daemon.board.slot_map, {"dsh": 1})
        self.assertEqual(json.loads(daemon.slots_path.read_text(encoding="utf-8")), {"dsh": 1})
        self.assertEqual(daemon.status()["slot_map"], {"dsh": 1})


if __name__ == "__main__":
    unittest.main()
