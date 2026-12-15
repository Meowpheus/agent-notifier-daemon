"""Theme presets and the persisted per-agent colour store for ``notifierd``.

The device renders one visual slot per agent.
``notifier_core.DEFAULT_THEMES`` gives every *slot* a fallback colour, which is
fine for anonymous producers but
not for the agents people actually run: Claude Code should be orange, Codex
green, Gemini blue, and so on, without asking the user to run ``notify theme``
before the first light.

``PRESETS`` therefore holds a few complete agent → colour *combinations*:

* ``brand``    — brand-inspired colours for the common coding agents (default);
* ``neon``     — saturated neon hues, easiest to tell apart at 40/255;
* ``pastel``   — soft, low-glare colours for dark rooms;
* ``contrast`` — Okabe–Ito-style high contrast, distinguishable with CVD.

Resolution for one source, most specific first::

    explicit themes.json entry
      > active preset's colour for that agent
        > active preset's palette by slot (unknown agent)
          > DEFAULT_THEMES by slot
            > off

The module is pure standard library and knows nothing about asyncio or BLE, so
the interesting policy is unit-testable without a radio (``tests/test_themes.py``).
The wire protocol is documented in ``docs/ipc-protocol.md`` §3.2/§4.5.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping

if __package__:
    from .notifier_core import DEFAULT_THEMES, parse_color, rgb_to_hex
else:  # loaded by notifierd.py with its own directory on sys.path
    from notifier_core import DEFAULT_THEMES, parse_color, rgb_to_hex

#: Canonical agent keys.  Also the display order in docs/CLI listings.
AGENTS: tuple[str, ...] = (
    "claude",
    "codex",
    "gemini",
    "copilot",
    "cursor",
    "dsh",
    "aider",
    "cline",
    "windsurf",
    "continue",
    "amp",
    "openhands",
    "goose",
    "qwen",
    "kimi",
    "trae",
)

#: Lower-case spelling variants mapped onto the canonical keys above.  A long
#: name such as ``claude-code:1a2b`` is matched token by token, so the same
#: table also covers ``source``-style names when a producer forgets ``agent``.
ALIASES: dict[str, str] = {
    "claude": "claude",
    "claude-code": "claude",
    "claude-code-cli": "claude",
    "anthropic": "claude",
    "codex": "codex",
    "codex-cli": "codex",
    "openai": "codex",
    "openai-codex": "codex",
    "chatgpt": "codex",
    "gpt": "codex",
    "gpt-4": "codex",
    "gpt-5": "codex",
    "gpt4": "codex",
    "gpt5": "codex",
    "gemini": "gemini",
    "gemini-cli": "gemini",
    "google-gemini": "gemini",
    "bard": "gemini",
    "copilot": "copilot",
    "github-copilot": "copilot",
    "gh-copilot": "copilot",
    "github-copilot-cli": "copilot",
    "cursor": "cursor",
    "cursor-agent": "cursor",
    "cursor-cli": "cursor",
    "dsh": "dsh",
    "deepseek": "dsh",
    "deepseek-harness": "dsh",
    "deepseek-v4": "dsh",
    "aider": "aider",
    "cline": "cline",
    "claude-dev": "cline",
    "windsurf": "windsurf",
    "codeium": "windsurf",
    "continue": "continue",
    "continue-dev": "continue",
    "amp": "amp",
    "sourcegraph-amp": "amp",
    "openhands": "openhands",
    "open-hands": "openhands",
    "goose": "goose",
    "block-goose": "goose",
    "qwen": "qwen",
    "qwen-code": "qwen",
    "tongyi": "qwen",
    "kimi": "kimi",
    "moonshot": "kimi",
    "trae": "trae",
}

DEFAULT_PRESET = "brand"

#: Coprime with the palette length so consecutive canonical agents get far-apart
#: hues instead of a neighbouring shade (golden-angle-ish spread).
_PALETTE_STEP = 5

#: Non-alphanumeric runs become ``-`` so ``Claude Code``, ``claude_code`` and
#: ``claude-code`` all normalise to the same key.
_NON_ALNUM = re.compile(r"[^a-z0-9]+")


def _normalize(value: Any) -> str:
    return _NON_ALNUM.sub("-", str(value or "").strip().lower()).strip("-")


def canonical_agent(name: Any) -> str | None:
    """Map a free-form agent name to one of :data:`AGENTS`, or ``None``.

    Matching is intentionally forgiving because producers name their agents
    differently: exact alias, then any dash-separated token, then a token that
    starts with an alias (``qwen3`` → ``qwen``).  Unknown names are left alone
    so callers can fall back to the per-slot palette.
    """
    text = _normalize(name)
    if not text:
        return None
    direct = ALIASES.get(text)
    if direct is not None:
        return direct
    tokens = text.split("-")
    for token in tokens:
        direct = ALIASES.get(token)
        if direct is not None:
            return direct
    # Version suffixes: qwen3, gemini2, windsurf2 ...  A plain startswith would
    # turn "claudette" into claude; only digits/dots/dashes may follow.
    for alias in sorted(ALIASES, key=len, reverse=True):
        if len(alias) < 4:
            continue
        for token in tokens:
            suffix = token[len(alias):]
            if token.startswith(alias) and suffix and all(
                character.isdigit() or character in ".-" for character in suffix
            ):
                return ALIASES[alias]
    return None


@dataclass(frozen=True)
class ThemePreset:
    """One named agent → colour combination."""

    name: str
    title: str
    description: str
    palette: tuple[str, ...]
    colors: Mapping[str, str] = field(default_factory=dict)

    def agent_color(self, agent: Any) -> tuple[int, int, int] | None:
        """The preset colour for a *known* agent (``None`` when unknown)."""
        key = canonical_agent(agent)
        if key is None:
            return None
        if key in self.colors:
            return parse_color(self.colors[key])
        index = AGENTS.index(key)
        if not self.palette:
            return None
        position = (index * _PALETTE_STEP) % len(self.palette)
        return parse_color(self.palette[position])

    def slot_color(self, slot: int) -> tuple[int, int, int] | None:
        """Fallback colour for an agent the preset does not know."""
        if not self.palette:
            return None
        return parse_color(self.palette[max(0, int(slot)) % len(self.palette)])

    def as_dict(self) -> dict[str, str]:
        """Every known agent's colour, as ``#RRGGBB``, for listings."""
        colors: dict[str, str] = {}
        for agent in AGENTS:
            rgb = self.agent_color(agent)
            if rgb is not None:
                colors[agent] = rgb_to_hex(rgb)
        return colors

    def palette_hex(self) -> list[str]:
        return [
            rgb_to_hex(rgb)
            for rgb in (parse_color(value) for value in self.palette)
            if rgb is not None
        ]


_BRAND_COLORS = {
    "claude": "#D97757",      # Anthropic clay
    "codex": "#10A37F",       # OpenAI green
    "gemini": "#4285F4",      # Google blue
    "copilot": "#A371F7",     # GitHub purple
    "cursor": "#F472B6",      # pink (its UI is black/white; pink stays visible)
    "dsh": "#00BEDC",         # the project's own teal
    "aider": "#FFC857",       # amber
    "cline": "#7BD88F",       # soft green
    "windsurf": "#E879F9",    # fuchsia
    "continue": "#818CF8",    # indigo
    "amp": "#FB7185",         # rose
    "openhands": "#FBBF24",   # yellow
    "goose": "#A3E635",       # lime
    "qwen": "#C084FC",        # lavender
    "kimi": "#38BDF8",        # sky
    "trae": "#FB923C",        # orange
}

_PRESETS: tuple[ThemePreset, ...] = (
    ThemePreset(
        name="brand",
        title="Brand-inspired agent colours",
        description="One recognisable colour per common coding agent.",
        palette=("#00BEDC", "#00DC78", "#FF8C00", "#3C78FF"),
        colors=_BRAND_COLORS,
    ),
    ThemePreset(
        name="neon",
        title="High-saturation neon",
        description="Bright, far-apart hues: the easiest combination at 40/255.",
        palette=(
            "#00E5FF",  # cyan
            "#2D9BFF",  # azure
            "#4D7CFF",  # blue
            "#7C4DFF",  # violet
            "#B24DFF",  # purple
            "#FF2D95",  # magenta
            "#FF4D6D",  # rose
            "#FF5C00",  # orange
            "#FF8C00",  # dark orange
            "#FFB000",  # amber
            "#FFD400",  # yellow
            "#D4FF00",  # yellow-green
            "#B6FF00",  # lime
            "#5CFF00",  # green
            "#00FF9C",  # spring green
            "#00FFD0",  # aqua
        ),
    ),
    ThemePreset(
        name="pastel",
        title="Soft pastel",
        description="Low-glare colours for a dark room; still hue-separated.",
        palette=(
            "#F4A28C",  # coral
            "#F5C28C",  # peach
            "#F5D76E",  # yellow
            "#D6E58A",  # chartreuse
            "#8FE3B8",  # mint
            "#7FE0D4",  # aqua
            "#9CC5FF",  # sky
            "#A9B4FF",  # periwinkle
            "#C4B5FD",  # lavender
            "#E0B0FF",  # orchid
            "#F5A3C7",  # pink
            "#F3A6A6",  # rose
            "#D9B8A0",  # tan
            "#BFD8C2",  # sage
            "#A8D8E8",  # powder blue
            "#E8D5F0",  # lilac
        ),
    ),
    ThemePreset(
        name="contrast",
        title="High contrast (CVD-friendly)",
        description="Okabe–Ito-style palette; stays distinguishable with colour blindness.",
        palette=(
            "#F0E442",  # yellow
            "#56B4E9",  # sky blue
            "#009E73",  # bluish green
            "#E69F00",  # orange
            "#CC79A7",  # reddish purple
            "#0072B2",  # blue
            "#D55E00",  # vermillion
            "#F5F5F5",  # white
            "#8CD17D",  # light green
            "#B6992D",  # olive
            "#499894",  # teal
            "#86BCB6",  # pale teal
            "#E15759",  # red
            "#59A14F",  # dark green
            "#9C755F",  # brown
            "#BAB0AC",  # warm grey
        ),
    ),
)

PRESETS: dict[str, ThemePreset] = {preset.name: preset for preset in _PRESETS}

#: Stable order for CLI listings and docs.
PRESET_NAMES: tuple[str, ...] = tuple(preset.name for preset in _PRESETS)


#: Spellings that mean "do not apply a preset".
DISABLED = ("", "none", "off")


def get_preset(name: Any) -> ThemePreset | None:
    """Look up a preset; ``none``/``off``/empty mean "disabled"."""
    text = _normalize(name)
    if text in DISABLED:
        return None
    if text == "default":
        return PRESETS.get(DEFAULT_PRESET)
    return PRESETS.get(text)


def valid_preset(name: Any) -> bool:
    """True for a real preset name or one of the ``none``/``off`` aliases."""
    text = _normalize(name)
    return text in DISABLED or text == "default" or text in PRESETS


def describe_presets(active: str | None = None) -> list[dict[str, Any]]:
    """JSON-friendly listing used by the IPC ``preset`` op and the CLI."""
    rows: list[dict[str, Any]] = []
    for preset in _PRESETS:
        rows.append(
            {
                "name": preset.name,
                "title": preset.title,
                "description": preset.description,
                "active": preset.name == active,
                "palette": preset.palette_hex(),
                "agents": preset.as_dict(),
            }
        )
    return rows


class ThemeStore:
    """Explicit per-agent overrides plus the active preset, on disk.

    ``themes.json`` is version 2::

        {"version": 2, "preset": "brand", "themes": {"cursor": "#FF00AA"}}

    Version 1 files (no ``preset``) still load; they simply use the default
    preset until the user switches it.  Explicit entries always win over the
    preset, so a hand-picked colour survives preset changes.
    """

    def __init__(
        self,
        path: Path | None,
        log: Callable[..., Any] = print,
        preset: str | None = None,
    ) -> None:
        self.path = Path(path) if path else None
        self.log = log
        self.preset = DEFAULT_PRESET
        self.colors: dict[str, tuple[int, int, int]] = {}
        self._load()
        if preset is not None:
            self.set_preset(preset)

    # -- persistence -------------------------------------------------------

    def _load(self) -> None:
        if self.path is None:
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(raw, dict):
            return
        stored = raw.get("preset")
        if isinstance(stored, str):
            text = stored.strip().lower()
            if text in DISABLED:
                self.preset = ""
            elif text == "default":
                self.preset = DEFAULT_PRESET
            elif text in PRESETS:
                self.preset = text
        themes = raw.get("themes")
        if not isinstance(themes, dict):
            return
        for agent, value in themes.items():
            rgb = parse_color(value)
            if rgb is None:
                continue
            self.colors[str(agent)[:80]] = rgb

    def _save(self) -> None:
        if self.path is None:
            return
        payload = {
            "version": 2,
            "preset": self.preset,
            "themes": {agent: rgb_to_hex(rgb) for agent, rgb in sorted(self.colors.items())},
        }
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_name(self.path.name + ".tmp")
            tmp.write_text(
                json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
            tmp.replace(self.path)
        except OSError as exc:
            self.log(f"cannot write themes file {self.path}: {exc}")

    # -- explicit overrides ------------------------------------------------

    def get(self, agent: str) -> tuple[int, int, int] | None:
        return self.colors.get(agent)

    def set(self, agent: str, rgb: tuple[int, int, int]) -> bool:
        changed = self.colors.get(agent) != rgb
        self.colors[agent[:80]] = rgb
        if changed:
            self._save()
        return changed

    def reset(self, agent: str) -> bool:
        changed = self.colors.pop(agent[:80], None) is not None
        if changed:
            self._save()
        return changed

    def clear(self) -> int:
        """Drop every explicit override; returns how many were removed."""
        removed = len(self.colors)
        if removed:
            self.colors.clear()
            self._save()
        return removed

    def as_dict(self) -> dict[str, str]:
        return {agent: rgb_to_hex(rgb) for agent, rgb in sorted(self.colors.items())}

    # -- presets -----------------------------------------------------------

    def set_preset(self, name: str | None) -> bool:
        """Select (or disable, with ``none``) the active preset.

        Returns ``False`` for an unknown name so the IPC layer can report it.
        An explicit ``--preset``/``theme --preset`` is persisted immediately;
        the daemon's default is not written to disk until the user changes it.
        """
        text = _normalize(name)
        if text == "default":
            text = DEFAULT_PRESET
        elif text in DISABLED:
            text = ""
        elif text not in PRESETS:
            return False
        changed = text != self.preset
        self.preset = text
        if changed:
            self._save()
        return True

    def preset_info(self) -> ThemePreset | None:
        return PRESETS.get(self.preset)

    def resolve(self, agent: str, slot: int = 0) -> tuple[int, int, int]:
        """The colour one agent slot should use, in priority order."""
        slot = max(0, int(slot or 0))
        explicit = self.colors.get(agent)
        if explicit is not None:
            return explicit
        preset = self.preset_info()
        if preset is not None:
            rgb = preset.agent_color(agent)
            if rgb is not None:
                return rgb
            rgb = preset.slot_color(slot)
            if rgb is not None:
                return rgb
        return DEFAULT_THEMES[max(0, int(slot)) % len(DEFAULT_THEMES)]

    def describe(self) -> dict[str, Any]:
        """Status view: active preset plus every explicit override."""
        preset = self.preset_info()
        return {
            "preset": self.preset,
            "presets": list(PRESET_NAMES),
            "preset_title": preset.title if preset else "",
            "overrides": self.as_dict(),
        }


__all__ = [
    "AGENTS",
    "ALIASES",
    "DEFAULT_PRESET",
    "PRESETS",
    "PRESET_NAMES",
    "ThemePreset",
    "ThemeStore",
    "canonical_agent",
    "describe_presets",
    "get_preset",
    "valid_preset",
]
