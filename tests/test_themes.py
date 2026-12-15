"""Theme presets: agent aliases, colour combinations and persistence.

Pure unit tests: no daemon, no sockets, no radio.
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from daemon.notifier_core import DEFAULT_THEMES, parse_color, rgb_to_hex  # noqa: E402
from daemon.themes import (  # noqa: E402
    AGENTS,
    DEFAULT_PRESET,
    PRESET_NAMES,
    PRESETS,
    ThemeStore,
    canonical_agent,
    describe_presets,
)


class AgentAliasTest(unittest.TestCase):
    def test_exact_and_variant_names(self) -> None:
        cases = {
            "claude": "claude",
            "Claude Code": "claude",
            "claude-code": "claude",
            "claude-code:1a2b3c": "claude",
            "anthropic": "claude",
            "codex": "codex",
            "openai-codex": "codex",
            "gpt-5-codex": "codex",
            "gpt5": "codex",
            "gemini-cli": "gemini",
            "github-copilot": "copilot",
            "gh-copilot": "copilot",
            "cursor-agent": "cursor",
            "dsh": "dsh",
            "dsh:host:4242": "dsh",
            "deepseek-v4": "dsh",
            "qwen3-coder": "qwen",
            "kimi-k2": "kimi",
            "continue-dev": "continue",
        }
        for raw, expected in cases.items():
            self.assertEqual(canonical_agent(raw), expected, raw)

    def test_unknown_names_stay_unknown(self) -> None:
        for raw in ("", None, "  ", "my-build", "unknown-agent", "42", "claudette", "github-actions"):
            self.assertIsNone(canonical_agent(raw), raw)


class PresetTableTest(unittest.TestCase):
    def test_expected_combinations(self) -> None:
        self.assertEqual(PRESET_NAMES, ("brand", "neon", "pastel", "contrast"))
        self.assertEqual(DEFAULT_PRESET, "brand")

    def test_every_preset_covers_every_known_agent(self) -> None:
        for preset in PRESETS.values():
            colors = preset.as_dict()
            self.assertEqual(set(colors), set(AGENTS), preset.name)
            for agent, value in colors.items():
                self.assertIsNotNone(parse_color(value), f"{preset.name}/{agent}={value}")

    def test_each_preset_has_visibly_different_colours(self) -> None:
        for preset in PRESETS.values():
            values = [parse_color(value) for value in preset.palette_hex()]
            self.assertGreaterEqual(len(values), 4, preset.name)
            self.assertGreaterEqual(len(set(values)), 4, preset.name)
            # The first four canonical agents are the most likely group on a
            # 4-slot matrix; they must not collapse onto one colour.
            first_four = {preset.agent_color(agent) for agent in AGENTS[:4]}
            self.assertEqual(len(first_four), 4, preset.name)

    def test_brand_colours_are_agent_specific(self) -> None:
        brand = PRESETS["brand"]
        self.assertEqual(rgb_to_hex(brand.agent_color("claude")), "#D97757")
        self.assertEqual(rgb_to_hex(brand.agent_color("codex")), "#10A37F")
        self.assertEqual(rgb_to_hex(brand.agent_color("dsh")), "#00BEDC")
        self.assertEqual(rgb_to_hex(brand.agent_color("github-copilot")), "#A371F7")

    def test_unknown_agent_gets_the_palette_by_slot(self) -> None:
        neon = PRESETS["neon"]
        self.assertEqual(neon.agent_color("my-build"), None)
        self.assertEqual(rgb_to_hex(neon.slot_color(0)), "#00E5FF")
        self.assertEqual(rgb_to_hex(neon.slot_color(1)), "#2D9BFF")
        self.assertEqual(rgb_to_hex(neon.slot_color(16)), "#00E5FF")

    def test_describe_marks_the_active_preset(self) -> None:
        rows = describe_presets("neon")
        self.assertEqual([row["name"] for row in rows], list(PRESET_NAMES))
        self.assertEqual([row["active"] for row in rows], [False, True, False, False])
        self.assertIn("claude", rows[0]["agents"])


class ThemeStoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="themes-test-"))
        self.path = self.dir / "themes.json"
        self.logs: list[str] = []
        self.store = ThemeStore(self.path, self.logs.append)

    def tearDown(self) -> None:
        for child in self.dir.glob("*"):
            child.unlink(missing_ok=True)
        self.dir.rmdir()

    def test_default_preset_colours_known_agents(self) -> None:
        self.assertEqual(self.store.preset, "brand")
        self.assertEqual(rgb_to_hex(self.store.resolve("claude", 0)), "#D97757")
        self.assertEqual(rgb_to_hex(self.store.resolve("dsh", 1)), "#00BEDC")
        # Unknown agents fall back to the preset palette, then the slot defaults.
        self.assertEqual(rgb_to_hex(self.store.resolve("my-build", 2)), "#FF8C00")

    def test_explicit_override_wins_and_resets(self) -> None:
        self.store.set("claude", (1, 2, 3))
        self.assertEqual(self.store.resolve("claude", 0), (1, 2, 3))
        self.assertTrue(self.store.reset("claude"))
        self.assertEqual(rgb_to_hex(self.store.resolve("claude", 0)), "#D97757")

    def test_preset_switch_persists_version_two(self) -> None:
        self.assertTrue(self.store.set_preset("neon"))
        payload = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(payload["version"], 2)
        self.assertEqual(payload["preset"], "neon")
        reloaded = ThemeStore(self.path, self.logs.append)
        self.assertEqual(reloaded.preset, "neon")
        self.assertEqual(rgb_to_hex(reloaded.resolve("claude", 0)), "#00E5FF")
        self.assertTrue(reloaded.set_preset("none"))
        self.assertEqual(rgb_to_hex(reloaded.resolve("claude", 0)), rgb_to_hex(DEFAULT_THEMES[0]))

    def test_unknown_preset_is_rejected(self) -> None:
        self.assertFalse(self.store.set_preset("disco"))
        self.assertEqual(self.store.preset, "brand")

    def test_version_one_file_still_loads(self) -> None:
        self.path.write_text(
            json.dumps({"version": 1, "themes": {"cursor": "#FF00AA"}}),
            encoding="utf-8",
        )
        store = ThemeStore(self.path, self.logs.append)
        self.assertEqual(store.preset, "brand")
        self.assertEqual(store.resolve("cursor", 0), (0xFF, 0x00, 0xAA))

    def test_clear_drops_only_overrides(self) -> None:
        self.store.set("claude", (9, 9, 9))
        self.store.set("codex", (8, 8, 8))
        self.assertEqual(self.store.clear(), 2)
        self.assertEqual(self.store.as_dict(), {})
        self.assertEqual(rgb_to_hex(self.store.resolve("claude", 0)), "#D97757")

    def test_memory_only_store(self) -> None:
        store = ThemeStore(None, self.logs.append)
        self.assertTrue(store.set_preset("pastel"))
        store.set("goose", (4, 5, 6))
        self.assertEqual(store.resolve("goose", 0), (4, 5, 6))

    def test_describe_exposes_overrides_not_preset_entries(self) -> None:
        self.store.set("cursor", (0x11, 0x22, 0x33))
        info = self.store.describe()
        self.assertEqual(info["preset"], "brand")
        self.assertEqual(info["overrides"], {"cursor": "#112233"})
        self.assertIn("neon", info["presets"])


if __name__ == "__main__":
    unittest.main()
