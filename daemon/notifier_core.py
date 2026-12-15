"""Protocol constants and multi-source state aggregation for ``notifierd``.

This module is deliberately pure standard library and free of asyncio/BLE so the
interesting rules can be unit tested without a radio or a board:

* which agent state wins when several producers disagree
  (``auth > ask > busy > error > done > idle``),
* how long ``done``/``error`` stay visible,
* how a producer disappears (connection closed, TTL expired, explicit drop),
* the global ``off`` latch used for manual "turn the light off" commands.

The daemon, the firmware and the DSH plugin all speak the same flat JSON shape;
see ``docs/ipc-protocol.md``.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from typing import Any, Callable, Mapping

SERVICE = "agent-notifier"
VERSION = "4.2.0"
IPC_VERSION = 1

#: Largest slot count any supported device reports.  The actual count follows
#: `hello.slots`, so a device with fewer slots still uses only that many.
MAX_SLOTS = 8

#: Slots used before a device has reported its own count (or in `--dry-run`).
DEFAULT_SLOTS = 4


def resolve_slot_count(
    board_slots: int | None,
    requested: int | None = DEFAULT_SLOTS,
    explicit: bool = False,
) -> int:
    """Decide how many slots to drive.

    The board wins by default: `hello.slots` is what the firmware can actually
    render, so a 2-slot build should not be fed 4-element arrays.  An explicit
    `--leds N` wins over the board — that is the documented way to show fewer
    blocks than the hardware has.  Everything is clamped to ``1..MAX_SLOTS``
    (currently 8: four matrix tiles or eight strip pixels).

    ``board_slots=None`` means the device has not said (no link, or a firmware
    older than 4.1 whose `hello` has no `slots`); ``requested`` is used then
    and defaults to ``DEFAULT_SLOTS``, not to the 8-slot ceiling.
    """
    if explicit:
        return max(1, min(int(requested or 1), MAX_SLOTS))
    if board_slots:
        return max(1, min(int(board_slots), MAX_SLOTS))
    return max(1, min(int(requested or DEFAULT_SLOTS), MAX_SLOTS))


def normalise_slot_map(raw: Any) -> dict[str, int]:
    """Keep valid ``agent -> slot`` pairs from JSON or a CLI mapping.

    Keys are agent names (or exact source names); values are zero-based slot
    indexes. Invalid entries are ignored so one typo cannot stop the daemon.
    """
    if not isinstance(raw, Mapping):
        return {}
    result: dict[str, int] = {}
    for key, value in raw.items():
        name = str(key).strip()[:80]
        if not name or isinstance(value, bool):
            continue
        try:
            slot = int(value)
        except (TypeError, ValueError):
            continue
        if 0 <= slot < MAX_SLOTS:
            result[name] = slot
    return result


def parse_slot_map(text: str) -> dict[str, int]:
    """Parse ``"dsh=0,claude=2"`` for ``--slot-map``."""
    result: dict[str, int] = {}
    for part in (text or "").replace(";", ",").split(","):
        part = part.strip()
        if not part:
            continue
        if "=" not in part:
            raise ValueError(f"slot map entry needs agent=slot: {part!r}")
        name, value = part.split("=", 1)
        name = name.strip()[:80]
        try:
            slot = int(value.strip(), 10)
        except ValueError as exc:
            raise ValueError(f"slot for {name!r} is not a number: {value!r}") from exc
        if not name or not 0 <= slot < MAX_SLOTS:
            raise ValueError(f"invalid slot map entry: {part!r}")
        result[name] = slot
    return result


# Order matters: used for validation and docs.
MODES = ("idle", "busy", "done", "ask", "auth", "error", "off")
MODES_SET = frozenset(MODES)

#: Wire numbers used by the firmware's `frame` command (see notifier_config.h).
MODE_NUM = {"off": 0, "idle": 1, "busy": 2, "done": 3, "ask": 4, "auth": 5, "error": 6}

#: Last-resort identity colours, by slot.  The daemon normally resolves colours
#: through a preset (``daemon/themes.py``); these are used when no preset is
#: active or the producer has no slot yet.  Keep in sync with the firmware's
#: DEFAULT_THEMES (which paints a slot before the first frame arrives).
DEFAULT_THEMES = (
    (0, 190, 220),
    (0, 220, 120),
    (255, 140, 0),
    (60, 120, 255),
    (255, 80, 160),
    (220, 220, 0),
    (0, 200, 160),
    (150, 200, 60),
)

#: Modes that expire back to ``idle`` on their own.  ``auth``/``ask``/``busy``
#: stay until the producer says otherwise (a user can take minutes to answer).
HOLD_STATES = frozenset({"done", "error"})

#: Aggregate precedence.  Lower number wins.
PRIORITY = {"auth": 0, "ask": 1, "busy": 2, "error": 3, "done": 4, "idle": 5}

DEFAULT_HOLD_MS = 15_000
MAX_DETAIL = 160
MAX_LINE = 64 * 1024


# ---------------------------------------------------------------------------
# message decoding
# ---------------------------------------------------------------------------


def _as_int(value: Any, default: int | None = None, minimum: int | None = None) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    number = int(value)
    if minimum is not None and number < minimum:
        number = minimum
    return number


def _as_str(value: Any, limit: int = MAX_DETAIL) -> str:
    if not isinstance(value, str):
        return ""
    return value[:limit]


def _source(payload: dict[str, Any], default: str) -> str:
    for key in ("source", "id"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()[:80]
    return default[:80]


def _agent(payload: dict[str, Any], default: str) -> str:
    """Logical agent name (theme key), falling back to the source name."""
    value = payload.get("agent")
    if isinstance(value, str) and value.strip():
        return value.strip()[:80]
    return _source(payload, default)


def parse_color(value: Any) -> tuple[int, int, int] | None:
    """Decode ``#RRGGBB``, ``RRGGBB``, a 0xRRGGBB integer, or ``[r, g, b]``."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        if 0 <= value <= 0xFFFFFF:
            return ((value >> 16) & 0xFF, (value >> 8) & 0xFF, value & 0xFF)
        return None
    if isinstance(value, (list, tuple)) and len(value) == 3:
        try:
            channels = tuple(int(channel) for channel in value)
        except (TypeError, ValueError):
            return None
        if all(0 <= channel <= 255 for channel in channels):
            return channels  # type: ignore[return-value]
        return None
    if isinstance(value, str):
        text = value.strip().lstrip("#")
        if len(text) == 6:
            try:
                number = int(text, 16)
            except ValueError:
                return None
            return ((number >> 16) & 0xFF, (number >> 8) & 0xFF, number & 0xFF)
        if "," in text:
            parts = [part.strip() for part in text.split(",")]
            return parse_color(parts)
    return None


def rgb_to_int(rgb: tuple[int, int, int]) -> int:
    return ((rgb[0] & 0xFF) << 16) | ((rgb[1] & 0xFF) << 8) | (rgb[2] & 0xFF)


def rgb_to_hex(rgb: tuple[int, int, int]) -> str:
    return f"#{rgb[0]:02X}{rgb[1]:02X}{rgb[2]:02X}"


def parse_line(text: str, default_source: str = "anonymous") -> dict[str, Any] | None:
    """Decode one IPC line.

    Accepts a JSON object or a bare mode word (``busy``) so a shell one-liner
    can drive the light without a JSON encoder.  Returns ``None`` for blank or
    unusable input.
    """
    text = (text or "").strip()
    if not text:
        return None

    if text[0] in "{[":
        try:
            payload = json.loads(text)
        except ValueError:
            return {"op": "invalid", "reason": "invalid json"}
        if not isinstance(payload, dict):
            return {"op": "invalid", "reason": "not a json object"}
        return parse_payload(payload, default_source)

    low = text.lower()
    if low in MODES_SET:
        return {
            "op": "state",
            "state": low,
            "source": default_source[:80],
            "count": 0,
            "hold_ms": None,
            "ttl_ms": None,
            "detail": "",
            "ack": False,
        }
    return None


def parse_payload(payload: dict[str, Any], default_source: str = "anonymous") -> dict[str, Any]:
    """Normalise one decoded JSON object into an op understood by the daemon."""
    if not isinstance(payload, dict):
        return {"op": "invalid", "reason": "not a json object"}

    op = payload.get("op")
    cmd = payload.get("cmd")
    if op is None and isinstance(cmd, str):
        op = {
            "state": "state",
            "set": "state",
            "ping": "ping",
            "status": "status",
            "brightness": "brightness",
            "color": "color",
            "theme": "theme",
            "slotmap": "slotmap",
            "slots": "slotmap",
            "slot": "slotmap",
            "release": "release",
            "preset": "preset",
            "subscribe": "subscribe",
            "register": "register",
            "shutdown": "shutdown",
            "stop": "shutdown",
            "bye": "bye",
        }.get(cmd.strip().lower(), "unknown")
    if op is None:
        op = "state" if ("state" in payload or "mode" in payload) else "unknown"

    op = str(op).strip().lower()

    if op in ("state", "off"):
        mode = payload.get("state", payload.get("mode", "off" if op == "off" else None))
        if not isinstance(mode, str):
            return {"op": "invalid", "reason": "missing state"}
        mode = mode.strip().lower()
        if mode not in MODES_SET:
            return {"op": "invalid", "reason": f"unknown state {mode!r}"}
        source = _source(payload, default_source)
        return {
            "op": "state",
            "state": mode,
            "source": source,
            "agent": _agent(payload, source),
            "count": _as_int(payload.get("count"), 0, 0) or 0,
            "hold_ms": _as_int(payload.get("hold_ms"), None, 0),
            "ttl_ms": _as_int(payload.get("ttl_ms"), None, 0),
            "detail": _as_str(payload.get("detail")),
            "ack": bool(payload.get("ack") or payload.get("reply")),
            "persist": bool(payload.get("persist") or payload.get("detach")),
        }

    if op == "release":
        # Drop one source (and therefore its slot) without closing the
        # producer's connection.  The connection can send a fresh state later
        # to claim a slot again.
        return {
            "op": "release",
            "source": _source(payload, default_source),
            "ack": bool(payload.get("ack") or payload.get("reply")),
        }

    if op in ("slotmap", "slot-map", "slots"):
        raw = payload.get("map", payload.get("mapping"))
        if isinstance(raw, dict):
            return {
                "op": "slotmap",
                "replace": True,
                "map": normalise_slot_map(raw),
                "ack": True,
            }
        if payload.get("clear") is True:
            return {"op": "slotmap", "clear_all": True, "ack": True}
        agent = _agent(payload, default_source)
        slot = _as_int(payload.get("slot"), None)
        if slot is None:
            return {"op": "slotmap", "agent": agent, "clear": True, "ack": True}
        if not 0 <= slot < MAX_SLOTS:
            return {"op": "invalid", "reason": "slot must be 0..7"}
        return {"op": "slotmap", "agent": agent, "slot": slot, "ack": True}

    if op == "theme":
        agent = _agent(payload, default_source)
        if payload.get("clear") is True:
            return {"op": "theme", "agent": agent, "clear": True, "reset": False, "ack": True}
        if payload.get("reset") is True:
            return {"op": "theme", "agent": agent, "reset": True, "ack": True}
        rgb = parse_color(payload.get("color", payload.get("hex")))
        if rgb is None:
            return {"op": "invalid", "reason": "theme needs color #RRGGBB"}
        return {"op": "theme", "agent": agent, "rgb": rgb, "reset": False, "ack": True}

    if op == "preset":
        # `{"op":"preset"}` / `{"op":"preset","list":true}` list the built-in
        # agent colour combinations; a name switches the active one.  Names are
        # validated by the daemon because notifier_core stays dependency-free.
        raw = payload.get("name", payload.get("preset"))
        name = raw.strip().lower()[:40] if isinstance(raw, str) else ""
        return {
            "op": "preset",
            "name": name,
            "list": bool(payload.get("list")) or not name,
            "ack": True,
        }

    if op == "register":
        return {
            "op": "register",
            "source": _source(payload, default_source),
            "client": _as_str(payload.get("client"), 60),
            "ack": bool(payload.get("ack") or payload.get("reply")),
        }

    if op == "brightness":
        level = _as_int(payload.get("level"), None)
        if level is None or not 0 <= level <= 255:
            return {"op": "invalid", "reason": "level must be 0..255"}
        return {"op": "brightness", "level": level, "ack": True}

    if op == "color":
        return {
            "op": "color",
            "r": min(255, max(0, _as_int(payload.get("r"), 0) or 0)),
            "g": min(255, max(0, _as_int(payload.get("g"), 0) or 0)),
            "b": min(255, max(0, _as_int(payload.get("b"), 0) or 0)),
            "ack": True,
        }

    if op == "board":
        inner = payload.get("command", payload.get("what", payload.get("sub")))
        if isinstance(inner, dict):
            # Bring-up helper: {"op":"board","command":{"cmd":"pattern","name":"corners"}}
            cmd = _as_str(inner.get("cmd"), 16).strip().lower()
            if cmd == "pattern":
                name = _as_str(inner.get("name"), 16).strip().lower()
                if name not in {"corners", "blocks", "scan", "slots",
                                "red", "green", "blue", "rgb", "cyan",
                                "dot", "dot2", "idle", "off"}:
                    return {"op": "invalid", "reason": "pattern name"}
                return {"op": "board", "command": {"cmd": "pattern", "name": name}, "ack": True}
            if cmd in ("ping", "status"):
                return {"op": "board", "command": cmd, "ack": True}
            return {"op": "invalid", "reason": "board command"}
        if not isinstance(inner, str):
            return {"op": "invalid", "reason": "board needs command=ping|status|pattern"}
        return {"op": "board", "command": inner.strip().lower(), "ack": True}

    if op in ("ping", "status", "subscribe", "shutdown", "bye"):
        return {"op": op, "source": _source(payload, default_source), "ack": True}

    return {"op": "unknown", "cmd": _as_str(cmd, 20), "ack": True}


# ---------------------------------------------------------------------------
# aggregation
# ---------------------------------------------------------------------------


@dataclass
class Source:
    """What one producer currently wants the light to show."""

    name: str
    agent: str = ""
    state: str = "idle"
    count: int = 0
    detail: str = ""
    hold_ms: int = 0
    deadline: float = 0.0  # monotonic expiry for done/error; 0 = none
    since: float = 0.0  # monotonic time this state was entered
    seen: float = 0.0  # monotonic time of the last message of any kind
    ttl_ms: int = 0  # 0 = stick until dropped
    owner: Any = None  # connection id, "stdin", "simulate", or None

    def remaining_ms(self, now: float) -> int:
        if not self.deadline:
            return 0
        return max(0, int((self.deadline - now) * 1000))

    def expired(self, now: float) -> bool:
        return self.state in HOLD_STATES and (not self.deadline or now >= self.deadline)


class StateBoard:
    """Folds every producer's wish into the single state the board renders."""

    def __init__(
        self,
        default_hold_ms: int = DEFAULT_HOLD_MS,
        default_ttl_ms: int = 0,
        clock: Callable[[], float] = time.monotonic,
        slot_count: int = DEFAULT_SLOTS,
        slot_map: Mapping[str, int] | None = None,
    ) -> None:
        self.default_hold_ms = max(0, int(default_hold_ms))
        self.default_ttl_ms = max(0, int(default_ttl_ms))
        self.clock = clock
        self.sources: dict[str, Source] = {}
        self.slot_count = max(1, min(int(slot_count), MAX_SLOTS))
        self.slots: list[str | None] = [None] * self.slot_count
        self.slot_map: dict[str, int] = normalise_slot_map(slot_map or {})
        self.off = False
        self.off_until = 0.0
        self.revision = 0

    # -- slots -------------------------------------------------------------

    def slot_of(self, source: str) -> int | None:
        try:
            return self.slots.index(source)
        except ValueError:
            return None

    def _free_slot(self, name: str) -> None:
        for index, occupant in enumerate(self.slots):
            if occupant == name:
                self.slots[index] = None

    def _preferred_slot(self, source: Source) -> int | None:
        """Pinned slot for this source, matching its agent first and then its source name."""
        for key in (source.agent, source.name):
            slot = self.slot_map.get(key)
            if slot is not None and 0 <= slot < self.slot_count:
                return slot
        return None

    def _display_state(self, source: Source, now: float) -> str:
        """State a slot would render now, including an expired done/error hold."""
        if source.state in HOLD_STATES and source.expired(now):
            return "idle"
        return source.state

    def _assign_slots(self) -> None:
        """Honour pinned agents, then fill the remaining slots by arrival order.

        A pin wins over an unmapped source that happens to sit there.  If two
        agents pin the same slot, the earlier source keeps it and the later one
        falls back to the next free slot; `slot_conflicts()` exposes that state.

        A one-slot board (the single-pixel ESP32-C3 build) is a summary lamp:
        without a pin its only slot goes to the highest-priority live source
        instead of whoever arrived first.  A pinned source still keeps slot 0;
        every other live source remains in `sources` and waits its turn.
        """
        live = set(self.sources)
        for index, occupant in enumerate(self.slots):
            if occupant is not None and occupant not in live:
                self.slots[index] = None

        if self.slot_count == 1:
            pinned = next(
                (
                    name
                    for name, source in self.sources.items()
                    if self._preferred_slot(source) == 0
                ),
                None,
            )
            if pinned is not None:
                self.slots = [pinned]
                return
            if not self.sources:
                self.slots = [None]
                return
            now = self.clock()
            # dict iteration preserves source arrival order, so equal-priority
            # sources keep the lamp until the earlier one changes state/leaves.
            self.slots = [
                min(
                    self.sources,
                    key=lambda name: PRIORITY.get(
                        self._display_state(self.sources[name], now), 9
                    ),
                )
            ]
            return

        layout: list[str | None] = [None] * self.slot_count
        placed: set[str] = set()
        for name, source in self.sources.items():
            slot = self._preferred_slot(source)
            if slot is not None and layout[slot] is None:
                layout[slot] = name
                placed.add(name)
        for name in self.sources:
            if name in placed:
                continue
            try:
                free = layout.index(None)
            except ValueError:
                break  # more sources than pixels; extras stay in the aggregate
            layout[free] = name
            placed.add(name)
        self.slots = layout

    def set_slot_map(self, mapping: Mapping[str, int] | None) -> bool:
        """Replace the agent/source -> slot map and immediately re-seat sources."""
        cleaned = normalise_slot_map(mapping or {})
        if cleaned == self.slot_map:
            return False
        self.slot_map = cleaned
        self._assign_slots()
        self.revision += 1
        return True

    def slot_conflicts(self) -> list[dict[str, Any]]:
        """Sources whose pinned slot is taken by an earlier pin."""
        conflicts: list[dict[str, Any]] = []
        for name, source in self.sources.items():
            preferred = self._preferred_slot(source)
            actual = self.slot_of(name)
            if preferred is not None and actual != preferred:
                conflicts.append(
                    {
                        "source": name,
                        "agent": source.agent,
                        "preferred_slot": preferred,
                        "slot": actual,
                    }
                )
        return conflicts

    def set_slot_count(self, count: int) -> bool:
        """Resize the slot table to ``count`` (clamped to ``1..MAX_SLOTS``).

        Used when the board reports a different slot count than the daemon
        assumed.  Occupants of the surviving slots keep their place; sources
        that lose a slot stay in ``sources`` (they keep the aggregate summary
        and are re-seated if the table grows again).  Returns True on change.
        """
        new = max(1, min(int(count), MAX_SLOTS))
        if new == self.slot_count:
            return False
        self.slots = self.slots[:new] + [None] * max(0, new - len(self.slots))
        self.slot_count = new
        self._assign_slots()
        self.revision += 1
        return True

    # -- producers ---------------------------------------------------------

    def apply(self, event: dict[str, Any], owner: Any = None) -> dict[str, Any]:
        """Apply a decoded state message.  Returns a small ack dict."""
        if event.get("op") != "state":
            return {"ok": False, "error": "not a state message"}
        mode = event.get("state")
        if mode not in MODES_SET:
            return {"ok": False, "error": "unknown state"}

        now = self.clock()
        if mode == "off":
            hold = event.get("hold_ms") or 0
            self.off = True
            self.off_until = now + hold / 1000.0 if hold > 0 else 0.0
            self.revision += 1
            return {"ok": True, "state": "off"}

        # Any real state cancels the manual "off" latch: the light is wanted
        # again.  (A new `off` simply sets it again.)
        self.off = False
        self.off_until = 0.0

        name = event.get("source") or "anonymous"
        source = self.sources.get(name)
        if source is None:
            source = Source(name=name, owner=owner)
            self.sources[name] = source
        elif event.get("persist"):
            # An owned connection can hand its state over to "persist" right
            # before it closes; the value must then survive the socket.
            source.owner = None
        elif source.owner is None and owner is not None:
            # A state first seen over UDP/HTTP is later claimed by a connection;
            # that way the connection's close cleans it up.
            source.owner = owner

        source.agent = (event.get("agent") or source.agent or name)[:80]
        source.seen = now
        source.count = max(0, int(event.get("count") or 0))
        source.detail = event.get("detail") or ""
        ttl = event.get("ttl_ms")
        source.ttl_ms = max(0, int(ttl)) if ttl is not None else self.default_ttl_ms

        if source.state != mode:
            source.state = mode
            source.since = now
            self.revision += 1
            if mode in HOLD_STATES:
                hold = event.get("hold_ms")
                if hold is None:
                    hold = self.default_hold_ms
                source.hold_ms = max(0, int(hold))
                source.deadline = now + hold / 1000.0 if hold > 0 else 0.0
            else:
                source.hold_ms = 0
                source.deadline = 0.0

        self._assign_slots()
        return {"ok": True, "state": source.state, "source": name}

    def touch_owner(self, owner: Any) -> None:
        """A ping/keepalive: refresh liveness without touching the shown state."""
        now = self.clock()
        for source in self.sources.values():
            if source.owner == owner:
                source.seen = now

    def drop_source(self, name: str) -> bool:
        if self.sources.pop(name, None) is None:
            return False
        self._free_slot(name)
        self._assign_slots()
        self.revision += 1
        return True

    def drop_owner(self, owner: Any) -> bool:
        if owner is None:
            return False
        gone = [name for name, source in self.sources.items() if source.owner == owner]
        for name in gone:
            del self.sources[name]
            self._free_slot(name)
        if gone:
            self._assign_slots()
            self.revision += 1
        return bool(gone)

    # -- lifecycle ---------------------------------------------------------

    def tick(self) -> bool:
        """Expire holds/TTLs.  Returns True when the visible result may change."""
        now = self.clock()
        changed = False
        for name, source in list(self.sources.items()):
            if source.expired(now):
                if source.owner is None and not source.ttl_ms:
                    # A one-shot credential (CLI/HTTP) has nothing left to say
                    # after its done/error hold; do not leave an idle row behind.
                    del self.sources[name]
                    self._free_slot(name)
                    changed = True
                    continue
                source.state = "idle"
                source.count = 0
                source.detail = ""
                source.hold_ms = 0
                source.deadline = 0.0
                source.since = now
                changed = True
            if source.ttl_ms and (now - source.seen) * 1000.0 > source.ttl_ms:
                del self.sources[name]
                self._free_slot(name)
                changed = True
        if changed:
            self._assign_slots()
        if self.off and self.off_until and now >= self.off_until:
            self.off = False
            self.off_until = 0.0
            changed = True
        if changed:
            self.revision += 1
        return changed

    # -- views -------------------------------------------------------------

    def snapshot(self) -> dict[str, Any]:
        """The single state to render, in board-protocol field names."""
        now = self.clock()
        if self.off:
            return {"state": "off", "count": 0, "hold_ms": 0, "detail": ""}

        groups: dict[str, list[Source]] = {mode: [] for mode in PRIORITY}
        for source in self.sources.values():
            if source.state not in groups or source.state == "off":
                continue
            if source.state in HOLD_STATES and source.expired(now):
                continue
            groups[source.state].append(source)

        for mode in ("auth", "ask", "busy", "error", "done"):
            items = groups[mode]
            if not items:
                continue
            count = 0
            detail = ""
            hold = 0
            if mode in ("auth", "ask"):
                count = max(sum(source.count for source in items), len(items))
                names = ", ".join(source.name for source in items)
                detail = (f"{count} pending ({names})")[:120]
            elif mode in HOLD_STATES:
                hold = max(source.remaining_ms(now) for source in items)
            return {"state": mode, "count": count, "hold_ms": hold, "detail": detail}

        return {"state": "idle", "count": 0, "hold_ms": 0, "detail": ""}

    def describe(self) -> list[dict[str, Any]]:
        """Per-source view for `/status` and the state mirror file."""
        now = self.clock()
        slot_of = {name: index for index, name in enumerate(self.slots) if name is not None}
        rows: list[dict[str, Any]] = []
        for source in self.sources.values():
            state = source.state
            if state in HOLD_STATES and source.expired(now):
                state = "idle"
            rows.append(
                {
                    "source": source.name,
                    "agent": source.agent or source.name,
                    "slot": slot_of.get(source.name),
                    "preferred_slot": self._preferred_slot(source),
                    "state": state,
                    "count": source.count,
                    "age_ms": int((now - source.seen) * 1000),
                    "since_ms": int((now - source.since) * 1000),
                    "hold_left_ms": source.remaining_ms(now) if state in HOLD_STATES else 0,
                    "ttl_ms": source.ttl_ms,
                    "owned": source.owner is not None,
                }
            )
        rows.sort(key=lambda row: (PRIORITY.get(row["state"], 9), row["source"]))
        return rows

    def slot_snapshot(self, themes: dict[str, tuple[int, int, int]] | None = None) -> list[dict[str, Any]]:
        """One row per pixel: the source mapped to it, its effective state and colour."""
        themes = themes or {}
        now = self.clock()
        rows: list[dict[str, Any]] = []
        for index in range(self.slot_count):
            name = self.slots[index]
            source = self.sources.get(name) if name is not None else None
            theme = None
            if source is not None:
                theme = themes.get(source.agent or source.name) or themes.get(source.name)
            elif name is not None:
                theme = themes.get(name)
            if theme is None:
                theme = DEFAULT_THEMES[index % len(DEFAULT_THEMES)]
            row: dict[str, Any] = {
                "slot": index,
                "number": index + 1,
                "source": name,
                "agent": (source.agent or source.name) if source else None,
                "color": rgb_to_hex(theme),
                "state": "off",
                "hold_left_ms": 0,
                "count": 0,
            }
            if source is not None and not self.off:
                state = source.state
                if state in HOLD_STATES and source.expired(now):
                    state = "idle"
                row["state"] = state
                row["count"] = source.count if state in ("auth", "ask") else 0
                row["hold_left_ms"] = source.remaining_ms(now) if state in HOLD_STATES else 0
            rows.append(row)
        return rows

    def frame_line(self, themes: dict[str, tuple[int, int, int]] | None = None) -> dict[str, Any]:
        """The firmware `frame` command: modes, colours, holds and counts.

        ``a`` (active) is the occupancy mask the firmware uses for layout, so a
        slot stays reserved even while a global ``off`` blanks it.  Clients that
        predate ``a`` are handled by the firmware's ``m != off`` fallback.
        """
        themes = themes or {}
        now = self.clock()
        actives: list[int] = []
        modes: list[int] = []
        colors: list[int] = []
        holds: list[int] = []
        counts: list[int] = []
        for index in range(self.slot_count):
            name = self.slots[index]
            source = self.sources.get(name) if name is not None else None
            actives.append(1 if name is not None else 0)
            explicit = None
            if source is not None:
                explicit = themes.get(source.agent or source.name) or themes.get(source.name)
            theme = explicit or DEFAULT_THEMES[index % len(DEFAULT_THEMES)]
            colors.append(rgb_to_int(theme))
            if self.off or source is None:
                modes.append(0)
                holds.append(0)
                counts.append(0)
                continue
            state = source.state
            if state in HOLD_STATES and source.expired(now):
                state = "idle"
            modes.append(MODE_NUM.get(state, MODE_NUM["idle"]))
            holds.append(source.remaining_ms(now) if state in HOLD_STATES else 0)
            counts.append(source.count if state in ("auth", "ask") else 0)
        return {"cmd": "frame", "a": actives, "m": modes, "c": colors,
                "h": holds, "n": counts}

    def board_line(self) -> dict[str, Any]:
        """The exact object written to the board's RX characteristic."""
        snap = self.snapshot()
        line: dict[str, Any] = {
            "cmd": "state",
            "state": snap["state"],
            "count": snap["count"],
            "hold_ms": snap["hold_ms"],
        }
        if snap.get("detail"):
            line["detail"] = snap["detail"][:120]
        return line
