#!/usr/bin/env python3
"""``notifierd`` — standalone Agent Notifier status-light daemon.

One process owns the Bluetooth LE link to the board and listens on local IPC for
any number of agents/plugins that want to drive it:

    any agent plugin ──┐
    shell hooks ───────┤   TCP/UDP/HTTP + JSON lines     ┌── BLE ──> status light
    Python/Node SDKs ──┴──────────────► notifierd ───────┘

Why a daemon instead of one bridge per plugin:

* the firmware accepts a single BLE central, so two plugins must not race for it;
* agents come and go, but the light should keep showing the surviving ones;
* the transport can be upgraded/reconnected without restarting every plugin.

The daemon aggregates every producer by priority
(``auth > ask > busy > error > done > idle``), expires ``done``/``error`` after
their hold time, and drops a producer's contribution when its connection closes
(or its TTL runs out for fire-and-forget senders).

Quick use::

    python daemon/notifierd.py                    # BLE + IPC on 127.0.0.1:7521
    python daemon/notifierd.py --dry-run          # no radio, log what would be sent
    python daemon/notifierd.py --status           # ask a running daemon
    python daemon/notifierd.py --stop             # shut a running daemon down

IPC details: ``docs/ipc-protocol.md``.  BLE wire format: ``docs/ble-protocol.md``.
"""

from __future__ import annotations

import argparse
import asyncio
import errno
import json
import os
import sys
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from notifier_ble import DEFAULT_DEVICE, BleLink  # noqa: E402
from notifier_core import (  # noqa: E402
    DEFAULT_HOLD_MS,
    DEFAULT_SLOTS,
    IPC_VERSION,
    MAX_LINE,
    MAX_SLOTS,
    SERVICE,
    VERSION,
    StateBoard,
    normalise_slot_map,
    parse_slot_map,
    parse_line,
    resolve_slot_count,
    rgb_to_hex,
)
from notifier_runtime import (  # noqa: E402
    atomic_write,
    autostart_installed,
    clear_stopped,
    daemon_status,
    default_runtime_dir,
    install_autostart,
    ipc_request,
    kill_pid,
    log_tail,
    mark_stopped,
    migrate_legacy_runtime,
    pid_alive,
    read_discovery as read_discovery_file,
    remove_autostart,
    spawn_daemon,
    wait_for_daemon,
    wait_until_gone,
    wait_until_pid_gone,
)
from themes import (  # noqa: E402
    DEFAULT_PRESET,
    PRESET_NAMES,
    ThemeStore,
    describe_presets,
    valid_preset,
)

#: Countdown/age fields tick on their own; they must not retrigger a push.
_SLOT_VOLATILE = ("hold_left_ms",)
_SOURCE_VOLATILE = ("hold_left_ms", "age_ms", "since_ms")


def _stable_rows(rows: list[dict[str, Any]], drop: tuple[str, ...]) -> list[dict[str, Any]]:
    """A copy of ``rows`` without the time-dependent fields.

    Change detection uses this so that a ``done``/``error`` hold counting down
    (or a source's ``age_ms`` growing) does not look like new information, while
    a real transition — a source appearing, a slot reflowing, a state flipping
    to ``idle`` when its hold ends — still does.
    """
    return [{key: value for key, value in row.items() if key not in drop} for row in rows]


DEFAULT_TCP_PORT = 7521
DEFAULT_HTTP_PORT = 7522
DEFAULT_HOST = "127.0.0.1"
LOG_MAX_BYTES = 512 * 1024
HTTP_MAX_BODY = 16 * 1024
HTTP_TIMEOUT = 5.0


# ---------------------------------------------------------------------------
# logging / paths
# ---------------------------------------------------------------------------


class Logger:
    """Console + rotating file logger.  Safe to call from any thread."""

    def __init__(self, path: Path | None, verbose: bool = False) -> None:
        self.path = path
        self.verbose = verbose
        self._lock = threading.Lock()
        if path is not None:
            path.parent.mkdir(parents=True, exist_ok=True)

    def __call__(self, message: str, verbose_only: bool = False) -> None:
        if verbose_only and not self.verbose:
            return
        stamp = time.strftime("%H:%M:%S")
        line = f"[{stamp}] {message}"
        with self._lock:
            try:
                print(line, file=sys.stderr, flush=True)
            except Exception:
                pass
            if self.path is None:
                return
            try:
                if self.path.exists() and self.path.stat().st_size > LOG_MAX_BYTES:
                    rotated = self.path.with_suffix(self.path.suffix + ".1")
                    try:
                        rotated.unlink()
                    except OSError:
                        pass
                    self.path.rename(rotated)
                with self.path.open("a", encoding="utf-8") as handle:
                    handle.write(f"{datetime.now(timezone.utc).isoformat()} {message}\n")
            except Exception:
                pass


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ---------------------------------------------------------------------------
# daemon
# ---------------------------------------------------------------------------


class AlreadyRunning(RuntimeError):
    pass


@dataclass
class Client:
    owner: int
    peer: str
    writer: Any
    subscribed: bool = False
    source: str = ""


def load_slot_map(path: Path | None, log: Callable[[str], None]) -> dict[str, int]:
    """Read ``slots.json``; a missing file simply means no pins."""
    if path is None:
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        log(f"cannot read slot map {path}: {exc}")
        return {}
    if isinstance(raw, dict) and isinstance(raw.get("map"), dict):
        raw = raw["map"]
    if not isinstance(raw, dict):
        log(f"slot map {path} must be a JSON object of agent -> slot")
        return {}
    return normalise_slot_map(raw)


def save_slot_map(path: Path | None, mapping: Mapping[str, int]) -> None:
    if path is None:
        return
    atomic_write(path, json.dumps(dict(mapping), indent=2, ensure_ascii=False) + "\n")


class Daemon:
    def __init__(self, args: argparse.Namespace, log: Logger) -> None:
        self.args = args
        self.log = log
        self.led_count = max(1, min(int(getattr(args, "leds", DEFAULT_SLOTS)), MAX_SLOTS))
        #: An explicit `--leds N` pins the slot count; otherwise the board wins.
        self.leds_explicit = bool(getattr(args, "leds_explicit", False))
        self.slots_path = Path(args.slots_file) if getattr(args, "slots_file", "") else None
        slot_map = load_slot_map(self.slots_path, self.log)
        cli_map = getattr(args, "slot_map_parsed", None)
        if isinstance(cli_map, dict) and cli_map:
            slot_map.update(cli_map)
        self.themes = ThemeStore(
            Path(args.themes_file) if getattr(args, "themes_file", "") else None,
            log,
            preset=getattr(args, "preset", None),
        )
        self.board = StateBoard(
            default_hold_ms=args.default_hold_ms,
            default_ttl_ms=max(0, int(getattr(args, "source_ttl", 0.0) * 1000)),
            slot_count=self.led_count,
            slot_map=slot_map,
        )
        self.stop_event = asyncio.Event()
        self.started = time.monotonic()
        self.last_activity = self.started
        self.last_client_at = self.started

        self.clients: dict[int, Client] = {}
        self._next_owner = 1
        self._desired_key: str | None = None
        self._last_frame: dict[str, Any] | None = None
        self._last_slots: list[dict[str, Any]] | None = None
        self._last_sources: list[dict[str, Any]] | None = None
        self._last_write = 0.0
        self._last_ble_connected: bool | None = None
        self._loop: asyncio.AbstractEventLoop | None = None

        self.tcp_server: asyncio.AbstractServer | None = None
        self.http_server: asyncio.AbstractServer | None = None
        self.udp_transport: asyncio.DatagramTransport | None = None
        self.tcp_port = int(args.port)
        self.udp_port: int | None = None
        self.http_port: int | None = None

        self.ble = BleLink(
            device=args.device,
            scan_timeout=args.scan_timeout,
            connect_timeout=args.connect_timeout,
            refresh=args.refresh,
            link_timeout=args.link_timeout,
            reconnect_min=args.reconnect_min,
            reconnect_max=args.reconnect_max,
            dry_run=args.dry_run,
            log=log,
            on_line=self._on_board_line,
            expected_slots=self.led_count,
        )

        self.state_path = Path(args.state_file)
        self.discovery_path = Path(args.discovery_file)
        self._runtime_dir = self.state_path.parent

    # -- boot --------------------------------------------------------------

    async def run(self) -> int:
        try:
            await self._start_tcp()
        except AlreadyRunning:
            return 0
        except OSError as exc:
            self.log(f"cannot listen on {self.args.host}:{self.args.port}: {exc}")
            return 2

        await self._start_udp()
        await self._start_http()
        # We are the live instance now: allow clients to start us again after a
        # previous explicit stop (the plugin checks the stop marker).
        clear_stopped(self._runtime_dir)
        self._write_discovery()
        self._write_state()
        self.log(
            f"{SERVICE} {VERSION} listening: tcp={self.tcp_port} "
            f"udp={self.udp_port or 'off'} http={self.http_port or 'off'} "
            f"leds={self.led_count} preset={self.themes.preset or 'none'} "
            f"themes={self.themes.path or 'memory'}"
        )
        if self.args.dry_run:
            self.log("BLE is in dry-run mode (no radio)")

        tasks: list[asyncio.Task[Any]] = [asyncio.create_task(self._ticker(), name="ticker")]
        if self.args.simulate:
            tasks.append(asyncio.create_task(self._simulate(), name="simulate"))
        if self.args.watch:
            tasks.append(asyncio.create_task(self._watch_loop(Path(self.args.watch)), name="watch"))
        if not self.args.no_ble:
            tasks.append(asyncio.create_task(self.ble.run(), name="ble"))
        if self.args.stdio:
            self._start_stdin()

        try:
            await self.stop_event.wait()
        finally:
            await self._shutdown(tasks)
        return 0

    async def _start_tcp(self) -> None:
        try:
            self.tcp_server = await asyncio.start_server(
                self._handle_tcp, self.args.host, self.args.port
            )
        except OSError as exc:
            in_use = exc.errno in (
                errno.EADDRINUSE,
                getattr(errno, "WSAEADDRINUSE", 10048),
                98,
            )
            if not in_use:
                raise
            if self.args.port == 0:
                raise
            info = await self._probe_daemon(self.args.port)
            if info is not None and info.get("service") == SERVICE:
                self.log(
                    f"daemon already running on {self.args.host}:{self.args.port} "
                    f"(pid {info.get('pid')}); this instance will exit"
                )
                raise AlreadyRunning from exc
            raise
        assert self.tcp_server.sockets
        self.tcp_port = int(self.tcp_server.sockets[0].getsockname()[1])

    async def _start_udp(self) -> None:
        if self.args.no_udp:
            return
        port = self.args.udp_port
        if port is None:
            port = self.tcp_port
        daemon = self

        class Protocol(asyncio.DatagramProtocol):
            def datagram_received(self, data: bytes, addr: Any) -> None:
                daemon._on_datagram(data, addr)

        try:
            transport, _protocol = await asyncio.get_running_loop().create_datagram_endpoint(
                Protocol, local_addr=(self.args.host, port)
            )
        except OSError as exc:
            self.log(f"UDP listener disabled ({exc})")
            return
        self.udp_transport = transport  # type: ignore[assignment]
        sock = transport.get_extra_info("socket")
        self.udp_port = int(sock.getsockname()[1]) if sock is not None else port

    async def _start_http(self) -> None:
        if self.args.no_http:
            return
        try:
            self.http_server = await asyncio.start_server(
                self._handle_http, self.args.host, self.args.http_port
            )
        except OSError as exc:
            self.log(f"HTTP listener disabled ({exc})")
            return
        assert self.http_server.sockets
        self.http_port = int(self.http_server.sockets[0].getsockname()[1])

    # -- discovery / state -------------------------------------------------

    def discovery_payload(self) -> dict[str, Any]:
        return {
            "service": SERVICE,
            "version": VERSION,
            "ipc": IPC_VERSION,
            "pid": os.getpid(),
            "host": self.args.host,
            "tcp_port": self.tcp_port,
            "udp_port": self.udp_port,
            "http_port": self.http_port,
            "device": self.args.device,
            "leds": self.led_count,
            "ble": not self.args.no_ble,
            "dry_run": self.args.dry_run,
            "preset": self.themes.preset,
            "autostart": autostart_installed(getattr(self.args, "startup_dir", None)),
            "started_at": now_iso(),
            "runtime_dir": str(self._runtime_dir),
            "state_file": str(self.state_path),
            "themes_file": str(self.themes.path) if self.themes.path else "",
            "slots_file": str(self.slots_path) if self.slots_path else "",
        }

    def _write_discovery(self) -> None:
        try:
            atomic_write(
                self.discovery_path,
                json.dumps(self.discovery_payload(), indent=2, ensure_ascii=False) + "\n",
            )
        except OSError as exc:
            self.log(f"cannot write discovery file {self.discovery_path}: {exc}")

    def status(self) -> dict[str, Any]:
        snap = self.board.snapshot()
        theme_map = self._theme_map()
        now = time.monotonic()
        return {
            "service": SERVICE,
            "version": VERSION,
            "ipc": IPC_VERSION,
            "pid": os.getpid(),
            "uptime_ms": int((now - self.started) * 1000),
            "state": snap,
            "leds": self.led_count,
            "slots": self.board.slot_snapshot(theme_map),
            "themes": self.themes.as_dict(),
            "theme": self.themes.describe(),
            "preset": self.themes.preset,
            "presets": list(PRESET_NAMES),
            "slot_map": dict(self.board.slot_map),
            "slot_conflicts": self.board.slot_conflicts(),
            "slots_file": str(self.slots_path) if self.slots_path else "",
            "autostart": autostart_installed(getattr(self.args, "startup_dir", None)),
            "sources": self.board.describe(),
            "off": self.board.off,
            "clients": len(self.clients),
            "ipc_endpoints": {
                "tcp": self.tcp_port,
                "udp": self.udp_port,
                "http": self.http_port,
                "host": self.args.host,
            },
            "ble": self.ble.status(),
            "dry_run": self.args.dry_run,
            "state_file": str(self.state_path),
            "last_change_age_ms": int((now - self.last_activity) * 1000),
        }

    def _write_state(self) -> None:
        self._last_write = time.monotonic()
        try:
            atomic_write(
                self.state_path,
                json.dumps(self.status(), indent=2, ensure_ascii=False) + "\n",
            )
        except OSError as exc:
            self.log(f"cannot write state file {self.state_path}: {exc}")

    def _save_slot_map(self) -> None:
        try:
            save_slot_map(self.slots_path, self.board.slot_map)
        except OSError as exc:
            self.log(f"cannot write slot map {self.slots_path}: {exc}")

    # -- board identity ----------------------------------------------------

    def _on_board_line(self, payload: dict[str, Any]) -> None:
        """Called by the BLE link for every line the board sends."""
        if "hello" in payload:
            self._adopt_board_slots()

    def _adopt_board_slots(self) -> None:
        """Resize the daemon to the slot count the firmware just reported.

        The firmware owns the layout, so its `hello.slots` is the truth: a
        daemon started with the default `--leds` follows a 2-slot build, and a
        4-slot daemon talking to 8-slot ring firmware caps at 4.  Passing
        `--leds N` explicitly pins N instead (that is how you show only two of
        four blocks on purpose); the mismatch stays visible in `status.ble`.
        """
        slots = self.ble.board_slots
        if slots is None:
            return
        wanted = resolve_slot_count(slots, self.args.leds, self.leds_explicit)
        if wanted == self.led_count:
            if slots != wanted:
                if self.leds_explicit:
                    self.log(f"board reports {slots} slot(s); keeping --leds {self.led_count}")
                else:
                    self.log(f"board reports {slots} slot(s); capped at {self.led_count}")
            return
        capped = f" (capped at {MAX_SLOTS})" if slots > MAX_SLOTS else ""
        self.log(f"board reports {slots} slot(s); driving {wanted}{capped}")
        self.led_count = wanted
        self.board.set_slot_count(wanted)
        self.ble.expected_slots = wanted
        self._write_discovery()
        self._sync("(board slots)")

    # -- aggregation -------------------------------------------------------

    def _theme_map(self) -> dict[str, tuple[int, int, int]]:
        """Resolve one colour per live agent: override > preset > slot default.

        Every source is included, not just ones with an explicit override: the
        active preset (``brand`` by default) is what gives Claude Code its clay
        orange and Codex its green before the user ever runs ``notify theme``.
        Unknown agents fall back to the preset palette by slot, which is what
        ``StateBoard`` would do with ``DEFAULT_THEMES`` anyway.
        """
        themes: dict[str, tuple[int, int, int]] = {}
        for source in self.board.sources.values():
            key = source.agent or source.name
            slot = self.board.slot_of(source.name)
            themes[key] = self.themes.resolve(key, slot if slot is not None else 0)
        return themes

    def _sync(self, reason: str = "") -> None:
        """Recompute the view; push it when *anything* clients can see changed.

        The board only needs ``frame`` (occupancy mask, modes, colours, holds),
        but subscribers also watch slot assignment and the source list, and those
        can change without the frame changing: a fifth source appears (no slot),
        or two sources swap the same slot so ``m`` stays identical.  Change
        detection therefore keys on frame + stable slot rows + stable source
        rows, and the event carries all three.
        """
        theme_map = self._theme_map()
        frame = self.board.frame_line(theme_map)
        slots = self.board.slot_snapshot(theme_map)
        sources = self.board.describe()
        slots_stable = _stable_rows(slots, _SLOT_VOLATILE)
        sources_stable = _stable_rows(sources, _SOURCE_VOLATILE)
        key = json.dumps(
            {"frame": frame, "slots": slots_stable, "sources": sources_stable},
            sort_keys=True,
        )
        if key == self._desired_key:
            return
        self._desired_key = key
        self.last_activity = time.monotonic()
        self.ble.set_desired(frame)
        if frame != self._last_frame:
            self.log(f"frame {frame['m']} {reason}".rstrip())
        elif slots_stable != self._last_slots:
            self.log(f"slots {[row['source'] for row in slots_stable]} {reason}".rstrip())
        elif sources_stable != self._last_sources:
            self.log(f"sources {[row['source'] for row in sources_stable]} {reason}".rstrip())
        self._last_frame = frame
        self._last_slots = slots_stable
        self._last_sources = sources_stable
        self._write_state()
        snap = self.board.snapshot()
        self._broadcast(
            {
                "event": "state",
                "state": snap["state"],
                "count": snap["count"],
                "modes": frame["m"],
                "slots": slots,
                "sources": sources,
            }
        )

    def _broadcast(self, payload: dict[str, Any]) -> None:
        if not self.clients:
            return
        data = (json.dumps(payload, separators=(",", ":"), ensure_ascii=False) + "\n").encode()
        for client in list(self.clients.values()):
            if not client.subscribed:
                continue
            try:
                client.writer.write(data)
            except Exception:
                pass

    def _dispatch(
        self,
        text: str,
        owner: Any,
        via: str,
        default_source: str | None = None,
    ) -> dict[str, Any] | None:
        """Apply one IPC message.  Returns a reply object when one is expected."""
        default = default_source or f"{via}"
        event = parse_line(text, default_source=default)
        self.last_activity = time.monotonic()
        if event is None:
            return None
        op = event.get("op")

        if op == "state":
            if via == "udp" and event.get("ttl_ms") is None:
                event["ttl_ms"] = self.args.udp_ttl_ms
            # One-shot senders (CLI, shell hooks, HTTP) ask for `persist`: their
            # state must outlive the socket, or it would vanish the moment the
            # process exits.  Persistent connections are owned by their socket.
            state_owner = None if event.get("persist") else owner
            existing = self.board.sources.get(event["source"])
            if existing is not None and state_owner is not None and existing.owner != state_owner:
                self.log(
                    f"source {event['source']!r} moved from {existing.owner!r} to {state_owner!r}"
                )
                existing.owner = state_owner
            result = self.board.apply(event, owner=state_owner)
            if result.get("ok"):
                if event.get("persist") and event["state"] == "idle":
                    # A one-shot producer saying "I have nothing to show" is done;
                    # drop the row instead of accumulating idle entries forever.
                    self.board.drop_source(event["source"])
                self._sync(f"({event['source']})")
            if event.get("ack"):
                return result
            return None

        if op == "release":
            name = event["source"]
            existing = self.board.sources.get(name)
            if existing is not None and existing.owner is not None and existing.owner != owner:
                return {"ok": False, "error": "source belongs to another connection"}
            released = self.board.drop_source(name)
            if released:
                self._sync(f"({name} released)")
            if event.get("ack"):
                return {"ok": True, "released": released, "source": name}
            return None

        if op == "slotmap":
            if event.get("replace"):
                changed = self.board.set_slot_map(event.get("map") or {})
            elif event.get("clear_all"):
                changed = self.board.set_slot_map({})
            else:
                requested = dict(self.board.slot_map)
                agent = event.get("agent") or ""
                if event.get("clear"):
                    requested.pop(agent, None)
                else:
                    requested[agent] = int(event["slot"])
                changed = self.board.set_slot_map(requested)
            if changed:
                self._save_slot_map()
                self.log(f"slot map {self.board.slot_map}")
                self._sync("(slot map)")
            return {
                "ok": True,
                "changed": changed,
                "slot_map": dict(self.board.slot_map),
                "conflicts": self.board.slot_conflicts(),
            }

        if op == "theme":
            agent = event["agent"]
            if event.get("clear"):
                removed = self.themes.clear()
                self.log(f"theme overrides cleared ({removed})")
                self._sync("(theme clear)")
                return {"ok": True, "cleared": removed, "overrides": self.themes.as_dict()}
            if event.get("reset"):
                removed = self.themes.reset(agent)
                self.log(f"theme {agent!r} reset (changed={removed})")
                self._sync(f"(theme {agent})")
                return {"ok": True, "agent": agent, "reset": True, "changed": removed}
            rgb = event["rgb"]
            self.themes.set(agent, rgb)
            self.log(f"theme {agent!r} -> {rgb_to_hex(rgb)}")
            self._sync(f"(theme {agent})")
            return {
                "ok": True,
                "agent": agent,
                "color": rgb_to_hex(rgb),
                "persisted": self.themes.path is not None,
            }

        if op == "preset":
            if event.get("list") or not event.get("name"):
                return {
                    "ok": True,
                    "current": self.themes.preset,
                    "presets": describe_presets(self.themes.preset),
                }
            name = event["name"]
            if not self.themes.set_preset(name):
                return {
                    "ok": False,
                    "error": f"unknown preset {name!r}",
                    "presets": list(PRESET_NAMES),
                }
            self._sync(f"(preset {self.themes.preset or 'none'})")
            self.log(f"theme preset -> {self.themes.preset or 'none'}")
            return {
                "ok": True,
                "preset": self.themes.preset,
                "presets": list(PRESET_NAMES),
                "colors": self.themes.preset_info().as_dict()
                if self.themes.preset_info()
                else {},
                "overrides": self.themes.as_dict(),
            }

        if op == "register":
            client = self.clients.get(owner) if isinstance(owner, int) else None
            if client is not None:
                client.source = event["source"]
            if event.get("ack"):
                return {"ok": True, "registered": event["source"]}
            return None

        if op == "ping":
            self.board.touch_owner(owner)
            return {
                "pong": True,
                "t": int((time.monotonic() - self.started) * 1000),
                "state": self.board.snapshot()["state"],
            }

        if op == "status":
            self.board.touch_owner(owner)
            return {"ok": True, **self.status()}

        if op == "subscribe":
            client = self.clients.get(owner) if isinstance(owner, int) else None
            if client is not None:
                client.subscribed = True
            return {"ok": True, "event": "subscribed", "state": self.board.snapshot()}

        if op in ("brightness", "color", "board"):
            if op == "board":
                inner = event["command"]
                payload = dict(inner) if isinstance(inner, dict) else {"cmd": inner}
            else:
                payload = {"cmd": op}
            if op == "brightness":
                payload["level"] = event["level"]
            elif op == "color":
                payload.update(r=event["r"], g=event["g"], b=event["b"])
            queued = self.ble.send_command(payload)
            if not queued:
                return {"ok": False, "error": "board not connected"}
            return {"ok": True, "queued": payload}

        if op == "shutdown":
            self.log(f"shutdown requested over {via}")
            self.stop_event.set()
            return {"ok": True, "shutdown": True}

        if op == "bye":
            writer = self.clients[owner].writer if isinstance(owner, int) and owner in self.clients else None
            if writer is not None:
                try:
                    writer.close()
                except Exception:
                    pass
            return {"ok": True}

        if op == "invalid":
            return {"ok": False, "error": event.get("reason", "invalid message")}

        return {"ok": False, "error": f"unknown op {event.get('cmd') or ''}".strip()}

    # -- TCP ---------------------------------------------------------------

    async def _handle_tcp(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        owner = self._next_owner
        self._next_owner += 1
        peer = writer.get_extra_info("peername")
        peer_text = f"{peer[0]}:{peer[1]}" if isinstance(peer, tuple) else str(peer)
        client = Client(owner=owner, peer=peer_text, writer=writer)
        self.clients[owner] = client
        self.last_client_at = time.monotonic()
        self.log(f"ipc client connected {peer_text} (#{owner})")
        try:
            while not self.stop_event.is_set():
                try:
                    raw = await reader.readline()
                except (asyncio.LimitOverrunError, ValueError):
                    self.log(f"oversized line from {peer_text}; closing")
                    break
                if not raw:
                    break
                if len(raw) > MAX_LINE:
                    continue
                reply = self._dispatch(
                    raw.decode("utf-8", "replace"), owner, "tcp", default_source=f"tcp:{owner}"
                )
                if reply is not None:
                    try:
                        writer.write(
                            (json.dumps(reply, separators=(",", ":"), ensure_ascii=False) + "\n").encode()
                        )
                        await writer.drain()
                    except (ConnectionError, OSError):
                        break
        except (ConnectionError, OSError):
            pass
        finally:
            self.clients.pop(owner, None)
            if self.board.drop_owner(owner):
                self._sync(f"(#{owner} disconnected)")
            try:
                writer.close()
            except Exception:
                pass
            self.log(f"ipc client disconnected {peer_text} (#{owner})")

    # -- UDP ---------------------------------------------------------------

    def _on_datagram(self, data: bytes, addr: Any) -> None:
        try:
            text = data.decode("utf-8", "replace")
        except Exception:
            return
        for line in text.splitlines():
            if line.strip():
                self._dispatch(line, owner=None, via="udp", default_source="udp")

    # -- HTTP --------------------------------------------------------------

    async def _handle_http(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            try:
                header = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), HTTP_TIMEOUT)
            except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, asyncio.TimeoutError):
                return
            lines = header.decode("latin-1").split("\r\n")
            parts = lines[0].split(" ")
            if len(parts) < 2:
                await self._http_reply(writer, 400, {"ok": False, "error": "bad request"})
                return
            method = parts[0].upper()
            target = parts[1]
            headers: dict[str, str] = {}
            for line in lines[1:]:
                if ":" in line:
                    key, value = line.split(":", 1)
                    headers[key.strip().lower()] = value.strip()
            try:
                length = int(headers.get("content-length") or 0)
            except ValueError:
                length = 0
            if length > HTTP_MAX_BODY:
                await self._http_reply(writer, 413, {"ok": False, "error": "body too large"})
                return
            body = await reader.readexactly(length) if length else b""
            path = target.split("?", 1)[0]

            if method == "OPTIONS":
                await self._http_reply(writer, 204, None)
                return
            if method == "GET" and path in ("/status", "/state", "/"):
                await self._http_reply(writer, 200, self.status())
                return
            if method == "GET" and path == "/health":
                await self._http_reply(writer, 200, {"ok": True, "service": SERVICE})
                return
            if method == "POST" and path in ("/state", "/notify", "/"):
                reply = self._dispatch(
                    body.decode("utf-8", "replace"), owner=None, via="http", default_source="http"
                )
                await self._http_reply(writer, 200, reply or {"ok": True})
                return
            await self._http_reply(writer, 404, {"ok": False, "error": "not found"})
        except (ConnectionError, OSError, asyncio.IncompleteReadError):
            pass
        finally:
            try:
                writer.close()
            except Exception:
                pass

    async def _http_reply(self, writer: asyncio.StreamWriter, code: int, payload: Any) -> None:
        reasons = {200: "OK", 204: "No Content", 400: "Bad Request", 404: "Not Found", 413: "Payload Too Large"}
        body = b"" if payload is None else json.dumps(payload, ensure_ascii=False).encode()
        head = [
            f"HTTP/1.1 {code} {reasons.get(code, 'OK')}",
            "Content-Type: application/json; charset=utf-8",
            f"Content-Length: {len(body)}",
            "Connection: close",
            "Access-Control-Allow-Origin: *",
            "Access-Control-Allow-Methods: GET, POST, OPTIONS",
            "Access-Control-Allow-Headers: Content-Type",
            "",
            "",
        ]
        try:
            writer.write("\r\n".join(head).encode() + body)
            await writer.drain()
        except (ConnectionError, OSError):
            pass

    # -- optional inputs ---------------------------------------------------

    def _start_stdin(self) -> None:
        self._loop = asyncio.get_running_loop()
        thread = threading.Thread(target=self._stdin_loop, name="stdin", daemon=True)
        thread.start()

    def _stdin_loop(self) -> None:
        loop = self._loop
        for raw in sys.stdin:
            line = raw.strip()
            if not line:
                continue
            loop.call_soon_threadsafe(self._from_thread, line)
        loop.call_soon_threadsafe(self._stdin_closed)

    def _from_thread(self, line: str) -> None:
        self._dispatch(line, owner="stdin", via="stdin", default_source="stdin")

    def _stdin_closed(self) -> None:
        self.log("stdin closed")
        if self.board.drop_owner("stdin"):
            self._sync("(stdin closed)")
        if not self.args.serve:
            self.stop_event.set()

    async def _watch_loop(self, path: Path) -> None:
        last_mtime = 0.0
        last_change = time.monotonic()
        while not self.stop_event.is_set():
            try:
                stat = path.stat()
            except OSError:
                stat = None
            if stat is not None and stat.st_mtime_ns != last_mtime:
                last_mtime = stat.st_mtime_ns
                try:
                    payload = path.read_text(encoding="utf-8")
                except OSError as exc:
                    self.log(f"state file unreadable: {exc}")
                else:
                    self._dispatch(payload, owner="watch", via="watch", default_source="watch")
                    last_change = time.monotonic()
            if self.args.stale_after and time.monotonic() - last_change > self.args.stale_after:
                if self.board.drop_owner("watch"):
                    self._sync("(watch stale)")
                last_change = time.monotonic()
            await asyncio.sleep(0.1)

    async def _simulate(self) -> None:
        # Give the BLE task a chance to connect first, otherwise the early states
        # of the demo would only exist in the aggregate and never reach the LED.
        if not (self.args.dry_run or self.args.no_ble):
            deadline = time.monotonic() + 25.0
            while (
                not self.ble.connected
                and not self.stop_event.is_set()
                and time.monotonic() < deadline
            ):
                await asyncio.sleep(0.2)
        names = [f"simulate-{index}" for index in range(self.led_count)]

        async def phase(states: list[str], duration: float, note: str) -> bool:
            if self.stop_event.is_set():
                return False
            self.log(f"simulate {note}")
            # Start each phase from a clean slate so a previous phase's hold or
            # colour cannot leak into the next one.
            self.board.drop_owner("simulate")
            for index, state in enumerate(states):
                hold = int(duration * 1000) if state in ("done", "error") else 0
                event = {
                    "op": "state",
                    "state": state,
                    "source": names[index],
                    "agent": names[index],
                    "count": 1 if state in ("auth", "ask") else 0,
                    "hold_ms": hold,
                    "ttl_ms": None,
                    "detail": "simulate",
                    "ack": False,
                }
                self.board.apply(event, owner="simulate")
            self._sync("(simulate)")
            await asyncio.sleep(duration)
            return True

        count = self.led_count
        # Walk the four canonical layouts first: the phase boundaries are the
        # easiest way to eyeball that slot tiles reflow as agents arrive.
        layouts = (
            (1, "1 slot: 4x4 in the centre"),
            (2, "2 slots: top-left + bottom-right"),
            (3, "3 slots: one above, two below"),
            (4, "4 slots: 2x2 grid"),
        )
        for slots, note in layouts:
            if slots > count:
                continue
            if not await phase(["busy"] * slots, 2.5, note):
                return

        if count > 4:
            if not await phase(["busy"] * count, 2.5, f"{count} slots: all pixels"):
                return

        pattern = ["idle"] * count
        cycle = ("auth", "ask", "error", "done")
        for index in range(count):
            pattern[index] = cycle[index % len(cycle)]

        if not await phase(pattern, 4.0, "auth / ask / error(red) / done / idle slots"):
            return
        if not await phase(["done"] * count, 3.0, "all done (theme pulses)"):
            return
        if not await phase(["off"] * count, 2.0, "all off"):
            return

        self.board.drop_owner("simulate")
        self._sync("(simulate done)")
        self.log("simulation finished")
        if not self.args.serve:
            self.stop_event.set()

    # -- background tick ---------------------------------------------------

    async def _ticker(self) -> None:
        while not self.stop_event.is_set():
            if self.board.tick():
                self._sync("(expired)")
            now = time.monotonic()
            if now - self._last_write >= 5.0:
                self._write_state()
            connected = self.ble.connected
            if connected != self._last_ble_connected:
                self._last_ble_connected = connected
                self._broadcast({"event": "ble", "connected": connected, "error": self.ble.error})
                self._write_state()
            if self.args.idle_exit > 0 and not self.clients:
                idle_for = now - max(self.last_activity, self.last_client_at)
                if idle_for >= self.args.idle_exit:
                    self.log(f"no IPC activity for {self.args.idle_exit:g}s; exiting")
                    self.stop_event.set()
                    return
            try:
                await asyncio.wait_for(self.stop_event.wait(), self.args.tick)
            except (asyncio.TimeoutError, TimeoutError):
                pass

    # -- shutdown ----------------------------------------------------------

    async def _shutdown(self, tasks: list[asyncio.Task[Any]]) -> None:
        self.log("shutting down")
        # An intentional stop must stick: the DSH plugin (or another client)
        # must not immediately spawn a replacement daemon.  `start`/`install`
        # clear this marker after the new instance binds.
        mark_stopped(self._runtime_dir, "shutdown")
        # Dark instead of leaving every slot breathing: the daemon is going away.
        self.ble.set_desired({"cmd": "clear"})
        await asyncio.sleep(0.4)
        self.ble.request_stop()
        for task in tasks:
            if task.done():
                continue
            try:
                await asyncio.wait_for(asyncio.shield(task), 3.0)
            except (asyncio.TimeoutError, TimeoutError):
                task.cancel()
            except Exception:
                pass
        for server in (self.tcp_server, self.http_server):
            if server is not None:
                server.close()
        for client in list(self.clients.values()):
            try:
                client.writer.close()
            except Exception:
                pass
        self.clients.clear()
        # `Server.wait_closed()` also waits for live connections on 3.12+, so the
        # client writers above must be closed first or this would deadlock.
        for server in (self.tcp_server, self.http_server):
            if server is not None:
                try:
                    await asyncio.wait_for(server.wait_closed(), 2.0)
                except Exception:
                    pass
        if self.udp_transport is not None:
            try:
                self.udp_transport.close()
            except Exception:
                pass
        try:
            self.discovery_path.unlink()
        except OSError:
            pass
        self._write_state()
        self.log("stopped")

    # -- helpers -----------------------------------------------------------

    async def _probe_daemon(self, port: int) -> dict[str, Any] | None:
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(self.args.host, port), 1.5
            )
        except (OSError, asyncio.TimeoutError):
            return None
        try:
            writer.write(b'{"op":"status"}\n')
            await writer.drain()
            line = await asyncio.wait_for(reader.readline(), 1.5)
            return json.loads(line.decode("utf-8", "replace"))
        except (OSError, ValueError, asyncio.TimeoutError):
            return None
        finally:
            try:
                writer.close()
            except Exception:
                pass


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

#: First positional word selects a lifecycle action; anything else (or no word)
#: runs the daemon in the foreground, which keeps the pre-4.2 invocation valid.
COMMANDS = ("run", "start", "stop", "restart", "status", "install", "uninstall", "help")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="notifierd",
        description="Agent Notifier daemon: status aggregation, device link and local IPC listener.",
    )
    parser.add_argument("--version", action="version", version=f"{SERVICE} {VERSION}")
    parser.add_argument("--device", "-d", default=os.environ.get("AGENT_NOTIFIER_DEVICE", DEFAULT_DEVICE),
                        help=f"BLE advertised name or MAC (default: {DEFAULT_DEVICE})")
    parser.add_argument("--host", default=DEFAULT_HOST, help="IPC bind address (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=None,
                        help=f"TCP JSON-lines port (default {DEFAULT_TCP_PORT}; 0 = ephemeral)")
    parser.add_argument("--udp-port", type=int, default=None,
                        help="UDP port (default: same number as --port)")
    parser.add_argument("--no-udp", action="store_true", help="disable the UDP listener")
    parser.add_argument("--http-port", type=int, default=DEFAULT_HTTP_PORT,
                        help=f"HTTP port (default {DEFAULT_HTTP_PORT}; 0 = ephemeral)")
    parser.add_argument("--no-http", action="store_true", help="disable the HTTP listener")

    parser.add_argument("--scan-timeout", type=float, default=6.0, help="seconds to scan for the board")
    parser.add_argument("--connect-timeout", type=float, default=20.0, help="seconds to connect")
    parser.add_argument("--refresh", type=float, default=5.0, help="resend the state this often")
    parser.add_argument("--link-timeout", type=float, default=25.0, help="reconnect after this silence")
    parser.add_argument("--reconnect-min", type=float, default=0.5, help="first reconnect delay")
    parser.add_argument("--reconnect-max", type=float, default=5.0, help="longest reconnect delay")
    parser.add_argument("--default-hold-ms", type=int, default=DEFAULT_HOLD_MS,
                        help="done/error hold when a message omits hold_ms")

    parser.add_argument("--dry-run", action="store_true", help="do not touch the radio; log frame lines")
    parser.add_argument("--no-ble", action="store_true", help="disable BLE entirely (IPC-only testing)")
    parser.add_argument("--stdio", action="store_true", help="also read JSON lines from stdin")
    parser.add_argument("--watch", metavar="PATH", help="also poll a JSON state file")
    parser.add_argument("--stale-after", type=float, default=30.0, help="--watch: drop the file source after this")
    parser.add_argument("--simulate", action="store_true", help="play one demo cycle of every state")
    parser.add_argument("--serve", action="store_true", help="keep running after --simulate/--stdio end")

    parser.add_argument("--runtime-dir", help="where state/discovery/log live (default: $DSH_HOME/agent-notifier)")
    parser.add_argument("--state-file", help="state mirror path (default: <runtime-dir>/state.json)")
    parser.add_argument("--discovery-file", help="discovery file (default: <runtime-dir>/daemon.json)")
    parser.add_argument("--themes-file", help="per-agent colour store (default: <runtime-dir>/themes.json)")
    parser.add_argument("--no-theme-store", action="store_true", help="keep themes in memory only")
    parser.add_argument("--leds", type=int, default=None,
                        help=f"pin the number of agent slots (1-{MAX_SLOTS}); "
                             "default: follow the device's `hello.slots`")
    parser.add_argument("--slot-map", metavar="AGENT=SLOT,...", default=None,
                        help="pin agents to zero-based slots, e.g. `dsh=0,claude=1`")
    parser.add_argument("--slots-file",
                        help="agent -> slot JSON (default: <runtime-dir>/slots.json)")
    parser.add_argument("--log-file", help="log path (default: <runtime-dir>/notifierd.log)")
    parser.add_argument("--no-log-file", action="store_true", help="do not write a log file")
    parser.add_argument("--verbose", "-v", action="store_true", help="log more (dry-run etc.)")

    parser.add_argument("--tick", type=float, default=0.5, help="aggregation tick in seconds")
    parser.add_argument("--source-ttl", type=float, default=0.0,
                        help="drop a silent TCP source after this many seconds (0 = never)")
    parser.add_argument("--udp-ttl", type=float, default=60.0,
                        help="how long a UDP-only state sticks (default 60 s; 0 = forever)")
    parser.add_argument("--idle-exit", type=float, default=0.0,
                        help="exit after this many seconds without IPC clients/activity (0 = never)")

    parser.add_argument("--preset", default=None, metavar="NAME",
                        help=f"initial agent colour preset (default: {DEFAULT_PRESET}); "
                             f"one of {', '.join(PRESET_NAMES)}, or `none`")
    parser.add_argument("--no-preset", action="store_true",
                        help="do not map known agents to preset colours; use slot defaults")

    parser.add_argument("--status", action="store_true", help="print a running daemon's status and exit")
    parser.add_argument("--stop", action="store_true", help="ask a running daemon to shut down")

    # Lifecycle-only options (used by `start`, `stop`, `install`, ...).
    parser.add_argument("--startup-dir", help="override the login-autostart directory")
    parser.add_argument("--no-start", action="store_true",
                        help="for `install`: write the login entry but do not start now")
    parser.add_argument("--force", action="store_true",
                        help="for `stop`: kill the process when shutdown times out")
    parser.add_argument("--start-timeout", type=float, default=25.0,
                        help="for `start`: seconds to wait for IPC to come up")
    parser.add_argument("--stop-timeout", type=float, default=12.0,
                        help="for `stop`: seconds to wait for a clean exit")
    return parser


def resolve_paths(args: argparse.Namespace) -> None:
    # A login autostart entry runs in a different working directory, so a
    # relative --runtime-dir/--state-file must be made absolute here; otherwise
    # the daemon would write to the wrong place after the next reboot.
    explicit_runtime = bool(args.runtime_dir)
    runtime = (
        Path(args.runtime_dir) if explicit_runtime else default_runtime_dir()
    ).expanduser()
    runtime = runtime.resolve()
    if not explicit_runtime:
        migrate_legacy_runtime(runtime)
    runtime.mkdir(parents=True, exist_ok=True)
    args.runtime_dir = str(runtime)
    if args.state_file:
        args.state_file = str(Path(args.state_file).expanduser().resolve())
    if args.discovery_file:
        args.discovery_file = str(Path(args.discovery_file).expanduser().resolve())
    if args.themes_file:
        args.themes_file = str(Path(args.themes_file).expanduser().resolve())
    if args.slots_file:
        args.slots_file = str(Path(args.slots_file).expanduser().resolve())
    if args.log_file:
        args.log_file = str(Path(args.log_file).expanduser().resolve())
    args.state_file = args.state_file or str(runtime / "state.json")
    args.discovery_file = args.discovery_file or str(runtime / "daemon.json")
    if args.no_theme_store:
        args.themes_file = ""
    elif not args.themes_file:
        args.themes_file = str(runtime / "themes.json")
    args.slots_file = args.slots_file or str(runtime / "slots.json")
    if args.no_log_file:
        args.log_file = ""
    elif not args.log_file:
        args.log_file = str(runtime / "notifierd.log")


def read_discovery(args: argparse.Namespace) -> dict[str, Any] | None:
    return read_discovery_file(args.discovery_file)


def client_port(args: argparse.Namespace) -> int:
    """The port a client should dial: explicit > discovery > configured default."""
    explicit = getattr(args, "port_explicit", None)
    if explicit:
        return int(explicit)
    info = read_discovery(args)
    if info and isinstance(info.get("tcp_port"), int) and info["tcp_port"] > 0:
        return int(info["tcp_port"])
    return int(args.port)


def probe_port(args: argparse.Namespace) -> int | None:
    """The fallback port to probe when no discovery file exists."""
    if getattr(args, "runtime_explicit", False) and not getattr(args, "port_explicit", None):
        return None
    return args.port or None


def running_status(args: argparse.Namespace) -> dict[str, Any] | None:
    # With an explicit --runtime-dir and no explicit --port, stay inside that
    # runtime: probing the default 7521 could hit an unrelated daemon.
    return daemon_status(args.discovery_file, args.host, probe_port(args))


def cmd_status(args: argparse.Namespace) -> int:
    status = running_status(args)
    if status is None:
        print(
            f"notifierd is not reachable on {args.host}:{client_port(args)}",
            file=sys.stderr,
        )
        return 1
    print(json.dumps(status, indent=2, ensure_ascii=False))
    return 0


def cmd_stop(args: argparse.Namespace) -> int:
    info = read_discovery(args)
    live = running_status(args)
    port = client_port(args)
    if info is None and live is None:
        print("notifierd is not running")
        return 0
    pid = int(info["pid"]) if info and isinstance(info.get("pid"), int) else None
    if live is not None and isinstance(live.get("pid"), int):
        # The discovery file can be stale while a newer daemon already owns the
        # port; stop the one that actually answered.
        if pid is None or not pid_alive(pid):
            pid = int(live["pid"])
    if info is not None and not pid_alive(pid) and live is None:
        # A crash left its discovery file behind; clean it up instead of
        # pretending we just stopped a live daemon.
        try:
            Path(args.discovery_file).unlink()
        except OSError:
            pass
        print("notifierd is not running (removed a stale discovery file)")
        return 0

    # Mark before asking it to exit: a plugin reconnecting during shutdown must
    # see the marker and refrain from spawning a replacement.  This also covers
    # old daemon builds that predate the marker write in _shutdown().
    mark_stopped(args.runtime_dir, "stop")
    ipc_request(args.host, port, {"op": "shutdown"}, timeout=3.0)

    if pid:
        exited = wait_until_pid_gone(pid, args.stop_timeout)
    else:
        exited = wait_until_gone(None, args.discovery_file, args.host, port, args.stop_timeout)
    if exited:
        other = running_status(args)
        if other is not None and int(other.get("pid") or 0) != int(pid or 0):
            print(
                f"notifierd stopped (pid {pid}); another instance "
                f"(pid {other.get('pid')}) is already running"
            )
        else:
            print(f"notifierd stopped{f' (pid {pid})' if pid else ''}")
        return 0

    if args.force and pid:
        kill_pid(pid)
        if wait_until_pid_gone(pid, 5.0):
            print(f"notifierd killed (pid {pid})")
            return 0
    print(
        f"notifierd did not stop within {args.stop_timeout:g}s"
        + (f" (pid {pid})" if pid else ""),
        file=sys.stderr,
    )
    return 1


def _child_argv(original: list[str], args: argparse.Namespace) -> list[str]:
    """The daemon options to bake into a detached child.

    Lifecycle-only flags are dropped (a detached daemon must not inherit
    ``--status``/``--stop``/``--no-start``); the resolved runtime directory is
    pinned so a login start writes to the same files no matter what
    ``DSH_HOME`` looks like in the new session.
    """
    drop_bare = {"--status", "--stop", "--force", "--no-start", "--help", "-h", "--version"}
    drop_value = {
        "--stop-timeout",
        "--start-timeout",
        "--runtime-dir",
        "--startup-dir",
        "--state-file",
        "--discovery-file",
        "--themes-file",
        "--slots-file",
        "--log-file",
    }
    out: list[str] = []
    index = 0
    while index < len(original):
        item = original[index]
        key = item.split("=", 1)[0]
        if key in drop_bare:
            index += 1
            continue
        if key in drop_value:
            index += 1 if "=" in item else 2
            continue
        out.append(item)
        index += 1
    # Pin resolved absolute paths: the login autostart entry runs elsewhere.
    out += ["--runtime-dir", args.runtime_dir]
    if getattr(args, "startup_dir", None):
        out += ["--startup-dir", args.startup_dir]
    for flag, value in (
        ("--state-file", args.state_file),
        ("--discovery-file", args.discovery_file),
        ("--themes-file", args.themes_file),
        ("--slots-file", getattr(args, "slots_file", "")),
        ("--log-file", args.log_file),
    ):
        if value:
            out += [flag, value]
    return out


def _clear_stale_discovery(args: argparse.Namespace) -> None:
    info = read_discovery(args)
    if info is None:
        return
    pid = info.get("pid")
    if isinstance(pid, int) and pid_alive(pid):
        return
    try:
        Path(args.discovery_file).unlink()
    except OSError:
        pass


def cmd_start(args: argparse.Namespace, original: list[str]) -> int:
    status = running_status(args)
    if status is not None:
        # A live instance wins over a stale stop marker (e.g. it was started by
        # an older build that did not clear it).
        clear_stopped(args.runtime_dir)
        endpoints = status.get("ipc_endpoints") or {}
        print(
            f"notifierd already running (pid {status.get('pid')}, "
            f"tcp {endpoints.get('tcp')}); nothing to do"
        )
        return 0
    _clear_stale_discovery(args)
    runtime = Path(args.runtime_dir)
    child = _child_argv(original, args)
    process, out_log = spawn_daemon(
        Path(__file__).resolve(), child, runtime, hidden=True
    )
    status = wait_for_daemon(
        args.discovery_file, args.host, probe_port(args), args.start_timeout, process
    )
    if status is None:
        # A concurrent start may have won the port; treat that as success too.
        status = running_status(args)
    if status is None:
        print("notifierd did not come up", file=sys.stderr)
        tail = log_tail(out_log)
        if tail:
            print(tail, file=sys.stderr)
        try:
            process.wait(timeout=1)
        except Exception:
            pass
        return 1
    endpoints = status.get("ipc_endpoints") or {}
    print(
        f"notifierd started (pid {status.get('pid')}, "
        f"tcp {endpoints.get('tcp')}, http {endpoints.get('http') or 'off'})"
    )
    return 0


def cmd_restart(args: argparse.Namespace, original: list[str]) -> int:
    code = cmd_stop(args)
    if code:
        return code
    return cmd_start(args, original)


def cmd_install(args: argparse.Namespace, original: list[str]) -> int:
    path = install_autostart(
        Path(__file__).resolve(),
        _child_argv(original, args),
        args.startup_dir,
    )
    print(f"autostart installed: {path}")
    if args.no_start:
        return 0
    return cmd_start(args, original)


def cmd_uninstall(args: argparse.Namespace) -> int:
    try:
        path = remove_autostart(args.startup_dir)
    except OSError as exc:
        print(f"cannot remove the autostart entry: {exc}", file=sys.stderr)
        return 1
    print(f"autostart removed: {path}" if path else "autostart was not installed")
    return 0


LIFECYCLE_HELP = """\
lifecycle commands (the daemon runs fine without any of them):
  python daemon\\notifierd.py                 # foreground, Ctrl+C to stop
  python daemon\\notifierd.py start           # detached background daemon
  python daemon\\notifierd.py stop            # ask it to shut down
  python daemon\\notifierd.py restart         # stop + start
  python daemon\\notifierd.py status          # JSON status (same as --status)
  python daemon\\notifierd.py install         # start now + every login
  python daemon\\notifierd.py install --no-start
  python daemon\\notifierd.py uninstall       # remove the login entry

The daemon owns the BLE link and survives the terminal/DSH that started it.
Log: <runtime-dir>\\notifierd.log, detached stdout: notifierd.out.log.
"""


def prepare_args(argv: list[str]) -> argparse.Namespace:
    """Parse argv and fill in the defaults `main()` and the tests both need."""
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.preset is not None and not valid_preset(args.preset):
        parser.error(f"--preset must be one of {', '.join(PRESET_NAMES)} (or none)")
    if args.no_preset:
        args.preset = ""
    args.port_explicit = args.port
    args.runtime_explicit = bool(args.runtime_dir)
    if args.port is None:
        args.port = DEFAULT_TCP_PORT
    args.leds_explicit = args.leds is not None
    if args.leds is None:
        args.leds = DEFAULT_SLOTS
    try:
        args.slot_map_parsed = parse_slot_map(args.slot_map) if args.slot_map else {}
    except ValueError as exc:
        parser.error(str(exc))
    if args.tick <= 0:
        args.tick = 0.5
    args.udp_ttl_ms = max(0, int(args.udp_ttl * 1000))
    if args.startup_dir:
        args.startup_dir = str(Path(args.startup_dir).expanduser().resolve())
    resolve_paths(args)
    return args


def main(argv: list[str]) -> int:
    argv = list(argv)
    command = "run"
    if argv and argv[0] in COMMANDS:
        command = argv.pop(0)
    if command == "help":
        print(build_parser().format_help())
        print(LIFECYCLE_HELP)
        return 0
    original = list(argv)
    args = prepare_args(argv)

    # Legacy flags keep working: `--status` and `--stop` are the pre-4.2 spelling.
    if args.status:
        command = "status"
    elif args.stop:
        command = "stop"

    if command == "status":
        return cmd_status(args)
    if command == "stop":
        return cmd_stop(args)
    if command == "start":
        return cmd_start(args, original)
    if command == "restart":
        return cmd_restart(args, original)
    if command == "install":
        return cmd_install(args, original)
    if command == "uninstall":
        return cmd_uninstall(args)

    log_path = Path(args.log_file) if args.log_file else None
    log = Logger(log_path, verbose=args.verbose)
    daemon = Daemon(args, log)
    try:
        return asyncio.run(daemon.run())
    except KeyboardInterrupt:
        log("interrupted")
        return 130


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
