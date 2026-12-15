"""The board's `hello` is what tells 8-slot ring firmware from 4-slot matrix.

No radio and no sockets: the tests feed `hello` lines straight into the BLE
layer's line handler and read the status snapshot back.
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from daemon.notifier_ble import BleLink  # noqa: E402


class BoardIdentityTest(unittest.TestCase):
    def make(self, expected_slots: int = 4) -> tuple[BleLink, list[str]]:
        logs: list[str] = []
        link = BleLink(dry_run=True, expected_slots=expected_slots, log=logs.append)
        return link, logs

    def feed(self, link: BleLink, **hello) -> None:
        link._on_board_line({"hello": 1, **hello})

    def test_matrix_hello_reports_profile(self) -> None:
        link, logs = self.make()
        self.feed(
            link,
            fw="agent-notifier/4.1.0",
            board="matrix8x8",
            family="matrix",
            slots=4,
            leds=4,
            pixels=64,
            gpio=14,
        )
        status = link.status()
        self.assertEqual(status["family"], "matrix")
        self.assertEqual(status["slots"], 4)
        self.assertEqual(status["profile"], "matrix-4slot")
        self.assertFalse(status["slots_mismatch"])
        self.assertIn("family=matrix", "\n".join(logs))
        self.assertIn("slots=4", "\n".join(logs))

    def test_legacy_hello_falls_back_to_leds(self) -> None:
        """4.0 firmware has no `slots`/`family`; `leds` still means slots here."""
        link, _ = self.make()
        self.feed(link, fw="agent-notifier/4.0.0", leds=4)
        status = link.status()
        self.assertEqual(status["slots"], 4)
        self.assertIsNone(status["profile"])
        self.assertFalse(status["slots_mismatch"])

    def test_ring_firmware_is_flagged_for_a_four_slot_daemon(self) -> None:
        link, _ = self.make()
        self.feed(link, fw="agent-notifier/4.1.0", board="ring8", family="ring", slots=8, leds=8)
        status = link.status()
        self.assertEqual(status["profile"], "ring-8slot")
        self.assertTrue(status["slots_mismatch"])
        self.assertEqual(status["expected_slots"], 4)

    def test_no_hello_means_unknown(self) -> None:
        link, _ = self.make()
        status = link.status()
        self.assertIsNone(status["slots"])
        self.assertIsNone(status["profile"])
        self.assertFalse(status["slots_mismatch"])


if __name__ == "__main__":
    unittest.main()
