"""Unit tests for the multi-source aggregation policy (no radio, no sockets)."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from daemon.notifier_core import (  # noqa: E402
    DEFAULT_THEMES,
    MAX_SLOTS,
    MODES,
    StateBoard,
    parse_color,
    parse_line,
    parse_payload,
    rgb_to_hex,
    rgb_to_int,
)


class Clock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def state_event(state: str, source: str = "test", **extra):
    event = parse_payload({"op": "state", "state": state, "source": source, **extra})
    assert event["op"] == "state", event
    return event


class ParseTests(unittest.TestCase):
    def test_bare_word(self) -> None:
        event = parse_line(" busy \n", default_source="shell")
        self.assertEqual(event["state"], "busy")
        self.assertEqual(event["source"], "shell")

    def test_mode_alias_and_hold(self) -> None:
        event = parse_line('{"mode":"done","hold_ms":2500,"source":"x"}')
        self.assertEqual(event["state"], "done")
        self.assertEqual(event["hold_ms"], 2500)

    def test_cmd_state_alias(self) -> None:
        event = parse_line('{"cmd":"state","state":"auth","count":2}')
        self.assertEqual(event["op"], "state")
        self.assertEqual(event["count"], 2)

    def test_unknown_state(self) -> None:
        event = parse_line('{"state":"purple"}')
        self.assertEqual(event["op"], "invalid")

    def test_missing_state(self) -> None:
        self.assertEqual(parse_line('{"op":"state"}')["op"], "invalid")

    def test_ping_status(self) -> None:
        self.assertEqual(parse_line('{"cmd":"ping"}')["op"], "ping")
        self.assertEqual(parse_line('{"op":"status"}')["op"], "status")

    def test_release_message(self) -> None:
        event = parse_line('{"op":"release","source":"dsh:test","ack":true}')
        self.assertEqual(event["op"], "release")
        self.assertEqual(event["source"], "dsh:test")
        self.assertTrue(event["ack"])
        self.assertEqual(parse_line('{"cmd":"release"}')["op"], "release")

    def test_brightness_bounds(self) -> None:
        self.assertEqual(parse_line('{"op":"brightness","level":300}')["op"], "invalid")
        self.assertEqual(parse_line('{"op":"brightness","level":10}')["level"], 10)

    def test_blank_and_garbage(self) -> None:
        self.assertIsNone(parse_line("  \n"))
        self.assertIsNone(parse_line("hello"))
        self.assertEqual(parse_line("{nope")["op"], "invalid")

    def test_count_is_clamped(self) -> None:
        self.assertEqual(parse_line('{"state":"auth","count":-4}')["count"], 0)

    def test_source_fallbacks(self) -> None:
        self.assertEqual(parse_line('{"state":"busy"}', "fallback")["source"], "fallback")
        event = parse_line('{"state":"busy","agent":"claude"}', "fallback")
        self.assertEqual(event["source"], "fallback")
        self.assertEqual(event["agent"], "claude")
        event = parse_line('{"state":"busy","source":"s1"}')
        self.assertEqual(event["source"], "s1")
        self.assertEqual(event["agent"], "s1")

    def test_all_modes_round_trip(self) -> None:
        for mode in MODES:
            self.assertEqual(parse_line(mode)["state"], mode)


class AggregationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = Clock()
        self.board = StateBoard(default_hold_ms=5000, clock=self.clock)

    def apply(self, state: str, source: str = "test", **extra):
        return self.board.apply(state_event(state, source, **extra), owner=source)

    def test_idle_by_default(self) -> None:
        self.assertEqual(self.board.snapshot()["state"], "idle")

    def test_priority_order(self) -> None:
        self.apply("busy", "a")
        self.apply("done", "b")
        self.assertEqual(self.board.snapshot()["state"], "busy")
        self.apply("error", "c")
        self.assertEqual(self.board.snapshot()["state"], "busy")
        self.apply("ask", "d")
        self.assertEqual(self.board.snapshot()["state"], "ask")
        self.apply("auth", "e")
        self.assertEqual(self.board.snapshot()["state"], "auth")

    def test_attention_count_sums(self) -> None:
        self.apply("auth", "a", count=2)
        self.apply("auth", "b", count=3)
        snap = self.board.snapshot()
        self.assertEqual(snap["state"], "auth")
        self.assertEqual(snap["count"], 5)

    def test_attention_count_minimum_one_per_source(self) -> None:
        self.apply("ask", "a")
        self.apply("ask", "b")
        self.assertEqual(self.board.snapshot()["count"], 2)

    def test_owner_disconnect_removes_contribution(self) -> None:
        self.board.apply(state_event("auth", "cli"), owner=7)
        self.assertEqual(self.board.snapshot()["state"], "auth")
        self.assertTrue(self.board.drop_owner(7))
        self.assertEqual(self.board.snapshot()["state"], "idle")
        self.assertFalse(self.board.drop_owner(7))

    def test_takeover_rebinds_owner(self) -> None:
        self.board.apply(state_event("busy", "x"), owner=None)
        self.board.apply(state_event("busy", "x"), owner=3)
        self.assertTrue(self.board.sources["x"].owner == 3)
        self.assertTrue(self.board.drop_owner(3))
        self.assertNotIn("x", self.board.sources)

    def test_persist_detaches_owned_source(self) -> None:
        self.board.apply(state_event("busy", "x"), owner=3)
        self.assertEqual(self.board.sources["x"].owner, 3)
        self.board.apply(state_event("done", "x", persist=True), owner=3)
        self.assertIsNone(self.board.sources["x"].owner)
        self.board.drop_owner(3)
        self.assertIn("x", self.board.sources)
        self.assertEqual(self.board.snapshot()["state"], "done")

    def test_oneshot_done_expiry_removes_source(self) -> None:
        board = StateBoard(default_hold_ms=1000, clock=self.clock)
        board.apply(state_event("done", "cli", persist=True), owner=None)
        self.clock.advance(1.2)
        board.tick()
        self.assertNotIn("cli", board.sources)
        self.assertEqual(board.snapshot()["state"], "idle")

    def test_persist_idle_drops_source(self) -> None:
        board = StateBoard(default_hold_ms=1000, clock=self.clock)
        board.apply(state_event("busy", "cli", persist=True), owner=None)
        self.assertIn("cli", board.sources)
        self.assertTrue(board.drop_source("cli"))
        self.assertNotIn("cli", board.sources)

    def test_unknown_source_takes_auto_owner(self) -> None:
        self.apply("busy", "a")
        self.assertEqual(self.board.sources["a"].owner, "a")

    def test_done_holds_then_idles(self) -> None:
        self.apply("done", "a", hold_ms=5000)
        self.assertEqual(self.board.snapshot()["state"], "done")
        self.clock.advance(4.0)
        snap = self.board.snapshot()
        self.assertEqual(snap["state"], "done")
        self.assertAlmostEqual(snap["hold_ms"], 1000, delta=2)
        self.clock.advance(1.1)
        self.assertTrue(self.board.tick())
        self.assertEqual(self.board.snapshot()["state"], "idle")

    def test_duplicate_done_does_not_extend_hold(self) -> None:
        self.apply("done", "a", hold_ms=5000)
        self.clock.advance(3.0)
        # A producer that keeps re-sending its remaining hold must not refresh it.
        self.apply("done", "a", hold_ms=5000)
        self.clock.advance(2.2)
        self.assertTrue(self.board.tick())
        self.assertEqual(self.board.snapshot()["state"], "idle")

    def test_error_auto_resets(self) -> None:
        self.apply("error", "a", hold_ms=2000)
        self.assertEqual(self.board.snapshot()["state"], "error")
        self.clock.advance(1.0)
        self.assertEqual(self.board.snapshot()["state"], "error")
        self.clock.advance(1.1)
        self.board.tick()
        self.assertEqual(self.board.snapshot()["state"], "idle")

    def test_default_hold_used(self) -> None:
        self.apply("done", "a")
        self.assertAlmostEqual(self.board.snapshot()["hold_ms"], 5000, delta=2)

    def test_same_source_new_state_resets_hold(self) -> None:
        self.apply("done", "a", hold_ms=5000)
        self.clock.advance(4.0)
        self.apply("busy", "a")
        self.assertEqual(self.board.snapshot()["state"], "busy")
        self.apply("done", "a", hold_ms=5000)
        self.assertAlmostEqual(self.board.snapshot()["hold_ms"], 5000, delta=2)

    def test_error_beats_done(self) -> None:
        self.apply("done", "a", hold_ms=5000)
        self.apply("error", "b", hold_ms=5000)
        self.assertEqual(self.board.snapshot()["state"], "error")
        self.board.drop_owner("b")
        self.assertEqual(self.board.snapshot()["state"], "done")

    def test_off_latch_cancelled_by_state(self) -> None:
        self.apply("auth", "a")
        self.apply("off", "cli")
        self.assertEqual(self.board.snapshot()["state"], "off")
        self.apply("idle", "a")
        self.assertEqual(self.board.snapshot()["state"], "idle")

    def test_off_latch_cancelled_by_any_source(self) -> None:
        self.apply("off", "cli")
        self.apply("busy", "other")
        self.assertEqual(self.board.snapshot()["state"], "busy")

    def test_timed_off(self) -> None:
        self.apply("off", "cli", hold_ms=1000)
        self.assertEqual(self.board.snapshot()["state"], "off")
        self.clock.advance(1.2)
        self.board.tick()
        self.assertEqual(self.board.snapshot()["state"], "idle")

    def test_ttl_expiry(self) -> None:
        self.apply("busy", "udp", ttl_ms=1000)
        self.clock.advance(0.5)
        self.board.tick()
        self.assertEqual(self.board.snapshot()["state"], "busy")
        self.clock.advance(0.6)
        self.board.tick()
        self.assertEqual(self.board.snapshot()["state"], "idle")
        self.assertNotIn("udp", self.board.sources)

    def test_default_ttl(self) -> None:
        board = StateBoard(default_ttl_ms=500, clock=self.clock)
        board.apply(state_event("busy", "u"), owner=None)
        self.clock.advance(0.6)
        board.tick()
        self.assertNotIn("u", board.sources)

    def test_touch_keeps_source_alive(self) -> None:
        board = StateBoard(default_ttl_ms=500, clock=self.clock)
        board.apply(state_event("auth", "u"), owner=1)
        self.clock.advance(0.4)
        board.touch_owner(1)
        self.clock.advance(0.4)
        board.tick()
        self.assertIn("u", board.sources)

    def test_busy_is_not_expired_by_hold(self) -> None:
        self.apply("busy", "a", hold_ms=100)
        self.clock.advance(5)
        self.board.tick()
        self.assertEqual(self.board.snapshot()["state"], "busy")

    def test_board_line(self) -> None:
        self.apply("auth", "a", count=1)
        line = self.board.board_line()
        self.assertEqual(line["cmd"], "state")
        self.assertEqual(line["state"], "auth")
        self.assertEqual(line["count"], 1)
        self.assertIn("detail", line)

    def test_describe_sorted(self) -> None:
        self.apply("busy", "b")
        self.apply("auth", "a")
        rows = self.board.describe()
        self.assertEqual(rows[0]["source"], "a")
        self.assertEqual(rows[0]["state"], "auth")

    def test_revision_changes_only_on_visible_change(self) -> None:
        before = self.board.revision
        self.apply("busy", "a")
        self.assertGreater(self.board.revision, before)
        revision = self.board.revision
        self.apply("busy", "a")
        self.assertEqual(self.board.revision, revision)


class ColorTests(unittest.TestCase):
    def test_parse_color_formats(self) -> None:
        expected = (0, 190, 220)
        self.assertEqual(parse_color("#00BEDC"), expected)
        self.assertEqual(parse_color("00BEDC"), expected)
        self.assertEqual(parse_color(0x00BEDC), expected)
        self.assertEqual(parse_color([0, 190, 220]), expected)
        self.assertEqual(parse_color("0,190,220"), expected)

    def test_parse_color_rejects(self) -> None:
        for value in ("#XYZ", "", -1, True, [0, 0], 0x1000000):
            self.assertIsNone(parse_color(value), value)

    def test_rgb_int_round_trip(self) -> None:
        self.assertEqual(rgb_to_int((1, 2, 3)), 0x010203)
        self.assertEqual(rgb_to_hex((1, 2, 3)), "#010203")

    def test_theme_message(self) -> None:
        event = parse_line('{"op":"theme","agent":"cursor","color":"#112233"}')
        self.assertEqual(event["op"], "theme")
        self.assertEqual(event["agent"], "cursor")
        self.assertEqual(event["rgb"], (0x11, 0x22, 0x33))
        reset = parse_line('{"op":"theme","agent":"cursor","reset":true}')
        self.assertTrue(reset["reset"])

    def test_theme_requires_color(self) -> None:
        self.assertEqual(parse_line('{"op":"theme","agent":"x"}')["op"], "invalid")

    def test_theme_clear(self) -> None:
        event = parse_line('{"op":"theme","clear":true}')
        self.assertEqual(event["op"], "theme")
        self.assertTrue(event["clear"])

    def test_preset_messages(self) -> None:
        event = parse_line('{"op":"preset"}')
        self.assertEqual(event["op"], "preset")
        self.assertTrue(event["list"])
        event = parse_line('{"cmd":"preset","name":"Neon"}')
        self.assertEqual(event["op"], "preset")
        self.assertEqual(event["name"], "neon")
        self.assertFalse(event["list"])
        event = parse_line('{"op":"preset","list":true,"name":"brand"}')
        self.assertTrue(event["list"])


class SlotTests(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = Clock()
        self.board = StateBoard(slot_count=MAX_SLOTS, clock=self.clock)

    def apply(self, state: str, source: str, **extra):
        event = state_event(state, source, **extra)
        return self.board.apply(event, owner=source)

    def test_slots_assigned_in_arrival_order(self) -> None:
        for index in range(MAX_SLOTS):
            self.apply("busy", f"s{index}")
        self.assertEqual(self.board.slots, [f"s{i}" for i in range(MAX_SLOTS)])

    def test_extra_sources_stay_unmapped(self) -> None:
        for index in range(MAX_SLOTS + 1):
            self.apply("busy", f"s{index}")
        self.assertNotIn(f"s{MAX_SLOTS}", self.board.slots)
        rows = {row["source"]: row for row in self.board.describe()}
        self.assertIsNone(rows[f"s{MAX_SLOTS}"]["slot"])
        self.assertEqual(rows["s0"]["slot"], 0)

    def test_drop_frees_slot_and_maps_waiter(self) -> None:
        for index in range(MAX_SLOTS + 1):
            self.apply("busy", f"s{index}")
        self.board.drop_source("s0")
        self.assertIn(f"s{MAX_SLOTS}", self.board.slots)
        self.assertEqual(len([name for name in self.board.slots if name]), MAX_SLOTS)

    def test_slot_count_is_clamped(self) -> None:
        self.assertEqual(StateBoard(slot_count=99).slot_count, MAX_SLOTS)
        self.assertEqual(StateBoard(slot_count=0).slot_count, 1)

    def test_frame_modes_colors_and_counts(self) -> None:
        self.apply("busy", "a")
        self.apply("auth", "b", count=2)
        frame = self.board.frame_line({"b": (255, 0, 0)})
        self.assertEqual(frame["cmd"], "frame")
        self.assertEqual(frame["a"], [1, 1] + [0] * (MAX_SLOTS - 2))
        self.assertEqual(len(frame["m"]), MAX_SLOTS)
        self.assertEqual(frame["m"][:3], [2, 5, 0])
        self.assertEqual(frame["c"][0], rgb_to_int(DEFAULT_THEMES[0]))
        self.assertEqual(frame["c"][1], 0xFF0000)
        self.assertEqual(frame["c"][2], rgb_to_int(DEFAULT_THEMES[2]))
        self.assertEqual(frame["n"][:3], [0, 2, 0])
        self.assertEqual(frame["h"][:3], [0, 0, 0])

    def test_frame_uses_default_theme_per_slot(self) -> None:
        self.apply("idle", "a")
        frame = self.board.frame_line()
        self.assertEqual(frame["c"][0], rgb_to_int(DEFAULT_THEMES[0]))

    def test_frame_off_latch_blanks_every_slot(self) -> None:
        self.apply("auth", "a")
        self.apply("off", "cli")
        frame = self.board.frame_line({"a": (255, 0, 0)})
        self.assertEqual(frame["m"], [0] * MAX_SLOTS)
        self.assertEqual(frame["a"], [1] + [0] * (MAX_SLOTS - 1))  # occupancy survives the latch
        self.assertEqual(frame["c"][0], 0xFF0000)

    def test_frame_expires_done_to_idle(self) -> None:
        board = StateBoard(slot_count=2, clock=self.clock)
        board.apply(state_event("done", "a", hold_ms=1000), owner="a")
        self.assertEqual(board.frame_line()["m"][0], 3)
        self.clock.advance(1.2)
        self.assertEqual(board.frame_line()["m"][0], 1)
        self.assertEqual(board.frame_line()["h"][0], 0)

    def test_slot_snapshot_reports_agent_and_slot(self) -> None:
        self.apply("busy", "s0")
        event = state_event("auth", "s1")
        event["agent"] = "cursor"
        self.board.apply(event, owner="s1")
        rows = self.board.slot_snapshot()
        self.assertEqual(rows[0]["source"], "s0")
        self.assertEqual(rows[0]["number"], 1)
        self.assertEqual(rows[1]["agent"], "cursor")
        self.assertEqual(rows[1]["number"], 2)
        self.assertEqual(rows[1]["state"], "auth")
        self.assertEqual(rows[1]["color"], rgb_to_hex(DEFAULT_THEMES[1]))


if __name__ == "__main__":
    unittest.main()
