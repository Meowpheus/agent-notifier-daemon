"""The daemon host-facing layer keeps hardware-agnostic naming.

The firmware and its protocol may legitimately talk about LEDs, pins and device
layouts.  The daemon, SDK and desktop GUI are the generic host layer, so their
display text and identity must not leak a particular board or chip.  (The DSH
plugin's copy of this test lives in the agent-notifier-dsh repository.)
"""

from __future__ import annotations

import json
import re
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from daemon import notifier_runtime  # noqa: E402
from sdk.python import agent_notifier  # noqa: E402

HARDWARE_WORDING = re.compile(
    r"esp32|esp-idf|espressif|waveshare|ws2812|sk6812|gpio|matrix|8x8|8×8|3x3|3×3",
    re.IGNORECASE,
)


class GenericNamingTest(unittest.TestCase):
    def test_gui_copy_is_generic(self) -> None:
        source = (ROOT / "tools" / "notifier_gui.py").read_text(encoding="utf-8")
        self.assertNotRegex(source, HARDWARE_WORDING)
        for expected in (
            'root.title("Agent Notifier — notifierd")',
            'text="Agent Notifier"',
            'text="DEVICE REPORT"',
            'text="read device"',
        ):
            self.assertIn(expected, source)

    def test_host_components_share_the_generic_service_id(self) -> None:
        from daemon import notifier_core

        self.assertEqual(notifier_core.SERVICE, "agent-notifier")
        self.assertEqual(agent_notifier.SERVICE, notifier_core.SERVICE)
        self.assertEqual(notifier_runtime.AUTOSTART_STEM, "agent-notifier")


class LegacyRuntimeMigrationTest(unittest.TestCase):
    def test_only_user_configuration_is_copied_once(self) -> None:
        # Use an ordinary mkdir rather than mkdtemp: sandboxed test runners
        # restrict nested directory creation below OS-created temp dirs.
        home = Path(tempfile.gettempdir()) / f"agent-notifier-home-{uuid.uuid4().hex}"
        home.mkdir()
        self.addCleanup(self._remove_tree, home)
        legacy = home / "esp32-notifier"
        legacy.mkdir()
        (legacy / "themes.json").write_text('{"version":2,"preset":"neon","themes":{}}', "utf-8")
        (legacy / "slots.json").write_text('{"dsh": 1}', "utf-8")
        for transient in ("daemon.json", "state.json", "daemon.stopped", "notifierd.log"):
            (legacy / transient).write_text("not migrated", "utf-8")

        with mock.patch.object(notifier_runtime, "dsh_home", return_value=home):
            target = notifier_runtime.default_runtime_dir()
            self.assertEqual(target, home / "agent-notifier")
            copied = notifier_runtime.migrate_legacy_runtime(target)
            self.assertEqual(sorted(copied), ["slots.json", "themes.json"])
            self.assertEqual(
                (target / "themes.json").read_text(encoding="utf-8"),
                (legacy / "themes.json").read_text(encoding="utf-8"),
            )
            for transient in ("daemon.json", "state.json", "daemon.stopped", "notifierd.log"):
                self.assertFalse((target / transient).exists())

            # A later edit in the new directory is never overwritten by a retry.
            (target / "themes.json").write_text('{"version":2,"preset":"pastel"}', "utf-8")
            self.assertEqual(notifier_runtime.migrate_legacy_runtime(target), [])
            self.assertIn("pastel", (target / "themes.json").read_text(encoding="utf-8"))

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
