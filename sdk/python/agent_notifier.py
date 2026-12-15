"""Python client for ``notifierd`` — the Agent Notifier status light.

Any agent or plugin can drive the light with a persistent TCP connection and a
few newline-delimited JSON objects.  This module wraps that in a tiny library and
a CLI so a shell hook is one line::

    python tools/notify.py busy --source my-agent
    python tools/notify.py done --source my-agent
    python tools/notify.py status
    python tools/notify.py presets
    python tools/notify.py theme --preset neon

Library use::

    from agent_notifier import Notifier

    with Notifier("my-agent") as light:
        light.busy()
        try:
            run_turn()
        except Exception:
            light.error()
            raise
        else:
            light.done()

Closing the connection removes this producer's state, so a crashed agent cannot
leave the light stuck.  The daemon must be running; ``spawn_daemon()`` starts a
detached one (and is what the DSH plugin does in JavaScript).

Wire protocol: ``docs/ipc-protocol.md``.
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Iterator

SERVICE = "agent-notifier"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 7521
MODES = ("idle", "busy", "done", "ask", "auth", "error", "off")
SDK_VERSION = "4.2.0"


class NotifierError(RuntimeError):
    """Base error for client failures."""


class NotifierUnavailable(NotifierError):
    """The daemon is not listening (not running, or the wrong port)."""


# ---------------------------------------------------------------------------
# discovery
# ---------------------------------------------------------------------------


def dsh_home() -> Path:
    raw = os.environ.get("DSH_HOME") or os.environ.get("AGENT_NOTIFIER_HOME")
    return Path(raw) if raw else Path.home() / ".dsh"


def runtime_dir(explicit: str | os.PathLike[str] | None = None) -> Path:
    if explicit:
        return Path(explicit)
    env = os.environ.get("AGENT_NOTIFIER_RUNTIME_DIR")
    if env:
        return Path(env)
    return dsh_home() / "agent-notifier"


def daemon_script() -> Path:
    return Path(__file__).resolve().parents[2] / "daemon" / "notifierd.py"


def read_discovery(runtime: str | os.PathLike[str] | None = None) -> dict[str, Any] | None:
    try:
        return json.loads((runtime_dir(runtime) / "daemon.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _env_int(*names: str) -> int | None:
    for name in names:
        raw = os.environ.get(name)
        if raw:
            try:
                return int(raw)
            except ValueError:
                pass
    return None


def discover_port(
    explicit: int | None = None, runtime: str | os.PathLike[str] | None = None
) -> int:
    if explicit:
        return int(explicit)
    env = _env_int("AGENT_NOTIFIER_PORT")
    if env:
        return env
    info = read_discovery(runtime)
    if info and isinstance(info.get("tcp_port"), int) and info["tcp_port"] > 0:
        return int(info["tcp_port"])
    return DEFAULT_PORT


def discover_udp_port(
    explicit: int | None = None, runtime: str | os.PathLike[str] | None = None
) -> int:
    if explicit:
        return int(explicit)
    info = read_discovery(runtime)
    if info and isinstance(info.get("udp_port"), int) and info["udp_port"] > 0:
        return int(info["udp_port"])
    return discover_port(None, runtime)


def discover_http_port(runtime: str | os.PathLike[str] | None = None) -> int:
    info = read_discovery(runtime)
    if info and isinstance(info.get("http_port"), int):
        return int(info["http_port"])
    return 7522


def is_reachable(host: str = DEFAULT_HOST, port: int = DEFAULT_PORT, timeout: float = 0.3) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def spawn_daemon(
    *,
    python: str | None = None,
    args: list[str] | None = None,
    runtime: str | os.PathLike[str] | None = None,
    port: int | None = None,
    host: str = DEFAULT_HOST,
    wait: float = 15.0,
) -> bool:
    """Start a detached notifierd if one is not already listening.

    Returns True when a daemon is reachable afterwards.  The child is detached
    on purpose: it must outlive the plugin that started it, and a second spawn
    attempt just exits because the TCP port is already bound.
    """
    chosen_port = discover_port(port, runtime)
    if is_reachable(host, chosen_port):
        return True

    script = daemon_script()
    if not script.exists():
        return False
    command = [python or os.environ.get("AGENT_NOTIFIER_PYTHON") or sys.executable, str(script)]
    if port:
        command += ["--port", str(port)]
    if runtime:
        command += ["--runtime-dir", str(runtime)]
    command += list(args or [])

    popen_kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }
    if os.name == "nt":
        popen_kwargs["creationflags"] = 0x00000008 | 0x00000200  # DETACHED_PROCESS | NEW_PROCESS_GROUP
    else:
        popen_kwargs["start_new_session"] = True
    try:
        subprocess.Popen(command, **popen_kwargs)
    except OSError:
        return False

    deadline = time.monotonic() + wait
    target_port = discover_port(port, runtime)
    while time.monotonic() < deadline:
        if is_reachable(host, target_port):
            return True
        time.sleep(0.15)
    return False


# ---------------------------------------------------------------------------
# client
# ---------------------------------------------------------------------------


class Notifier:
    """A persistent IPC producer.  Closing removes every state it owns."""

    def __init__(
        self,
        source: str = "agent",
        *,
        agent: str | None = None,
        host: str = DEFAULT_HOST,
        port: int | None = None,
        runtime: str | os.PathLike[str] | None = None,
        timeout: float = 2.0,
        auto_spawn: bool = False,
    ) -> None:
        self.source = (source or "agent")[:80]
        self.agent = (agent or self.source)[:80]
        self.host = host
        self.runtime = runtime
        self.port = discover_port(port, runtime)
        self.timeout = timeout
        self.auto_spawn = auto_spawn
        self._sock: socket.socket | None = None
        self._buffer = b""

    # -- connection --------------------------------------------------------

    def _ensure(self) -> socket.socket:
        if self._sock is not None:
            return self._sock
        try:
            self._sock = self._open()
        except OSError:
            if self.auto_spawn and spawn_daemon(runtime=self.runtime, port=self.port):
                self._sock = self._open()
            else:
                raise NotifierUnavailable(
                    f"notifierd is not listening on {self.host}:{self.port}"
                ) from None
        self._send_text(
            json.dumps(
                {"op": "register", "source": self.source, "client": f"python-sdk/{SDK_VERSION}"}
            )
        )
        return self._sock

    def _open(self) -> socket.socket:
        sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
        sock.settimeout(self.timeout)
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        return sock

    def _reset(self) -> None:
        sock, self._sock = self._sock, None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
        self._buffer = b""

    def close(self) -> None:
        self._reset()

    def __enter__(self) -> "Notifier":
        self._ensure()
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    # -- sending -----------------------------------------------------------

    def _send_text(self, text: str) -> None:
        sock = self._sock
        if sock is None:
            raise NotifierUnavailable("not connected")
        sock.sendall((text.rstrip("\n") + "\n").encode("utf-8"))

    def _recv(self, deadline: float | None = None) -> dict[str, Any]:
        sock = self._sock
        if sock is None:
            raise NotifierUnavailable("not connected")
        limit = time.monotonic() + (deadline if deadline is not None else self.timeout)
        while b"\n" not in self._buffer:
            remaining = limit - time.monotonic()
            if remaining <= 0:
                raise NotifierError("timed out waiting for the daemon")
            sock.settimeout(remaining)
            chunk = sock.recv(65536)
            if not chunk:
                self._reset()
                raise NotifierUnavailable("daemon closed the connection")
            self._buffer += chunk
        line, _, self._buffer = self._buffer.partition(b"\n")
        try:
            payload = json.loads(line.decode("utf-8", "replace"))
        except ValueError as exc:
            raise NotifierError(f"bad reply from daemon: {line!r}") from exc
        return payload

    def _request(self, payload: dict[str, Any], *payloads: dict[str, Any]) -> dict[str, Any]:
        """Send one or more messages and read the reply to the last one."""
        for attempt in (0, 1):
            try:
                self._ensure()
                for item in (payload, *payloads):
                    self._send_text(json.dumps(item, separators=(",", ":")))
                return self._recv()
            except (NotifierUnavailable, OSError):
                self._reset()
                if attempt:
                    raise
        raise NotifierUnavailable("unreachable")  # pragma: no cover

    # -- state -------------------------------------------------------------

    def state(
        self,
        state: str,
        *,
        count: int = 0,
        hold_ms: int | None = None,
        ttl_ms: int | None = None,
        detail: str = "",
        ack: bool = False,
        persist: bool = False,
    ) -> dict[str, Any] | None:
        """Publish a state.

        ``persist=True`` detaches the state from this socket so it survives a
        one-shot process (that is what the CLI uses).  Persistent connections
        should leave it False: closing then removes the state automatically.
        """
        if state not in MODES:
            raise ValueError(f"state must be one of {', '.join(MODES)}")
        payload: dict[str, Any] = {
            "op": "state",
            "state": state,
            "source": self.source,
            "agent": self.agent,
            "count": max(0, int(count)),
        }
        if hold_ms is not None:
            payload["hold_ms"] = max(0, int(hold_ms))
        if ttl_ms is not None:
            payload["ttl_ms"] = max(0, int(ttl_ms))
        if detail:
            payload["detail"] = detail
        if persist:
            payload["persist"] = True
        if ack:
            payload["ack"] = True
            return self._request(payload)
        for attempt in (0, 1):
            try:
                self._ensure()
                self._send_text(json.dumps(payload, separators=(",", ":")))
                return None
            except (NotifierUnavailable, OSError):
                self._reset()
                if attempt:
                    raise
        return None

    def idle(self, **kwargs: Any) -> dict[str, Any] | None:
        return self.state("idle", **kwargs)

    def busy(self, **kwargs: Any) -> dict[str, Any] | None:
        return self.state("busy", **kwargs)

    def done(self, **kwargs: Any) -> dict[str, Any] | None:
        return self.state("done", **kwargs)

    def error(self, **kwargs: Any) -> dict[str, Any] | None:
        return self.state("error", **kwargs)

    def ask(self, **kwargs: Any) -> dict[str, Any] | None:
        return self.state("ask", **kwargs)

    def auth(self, **kwargs: Any) -> dict[str, Any] | None:
        return self.state("auth", **kwargs)

    def off(self, **kwargs: Any) -> dict[str, Any] | None:
        return self.state("off", **kwargs)

    # -- queries -----------------------------------------------------------

    def status(self) -> dict[str, Any]:
        return self._request({"op": "status"})

    def ping(self) -> dict[str, Any]:
        return self._request({"op": "ping"})

    def brightness(self, level: int) -> dict[str, Any]:
        return self._request({"op": "brightness", "level": max(0, min(255, int(level)))})

    def color(self, r: int, g: int, b: int) -> dict[str, Any]:
        return self._request({"op": "color", "r": r, "g": g, "b": b})

    def board(self, command: str = "status") -> dict[str, Any]:
        return self._request({"op": "board", "command": command})

    def theme(self, color: str | int, *, agent: str | None = None) -> dict[str, Any]:
        """Set (or update) one agent's identity colour, e.g. ``"#00FF88"``."""
        return self._request(
            {"op": "theme", "agent": agent or self.agent, "color": color}
        )

    def reset_theme(self, *, agent: str | None = None) -> dict[str, Any]:
        return self._request({"op": "theme", "agent": agent or self.agent, "reset": True})

    def clear_themes(self) -> dict[str, Any]:
        """Drop every explicit override; the active preset shows through again."""
        return self._request({"op": "theme", "clear": True})

    def set_slot_map(self, mapping: dict[str, int]) -> dict[str, Any]:
        """Pin agent names to zero-based slots, e.g. ``{"dsh": 0, "claude": 1}``."""
        return self._request(
            {"op": "slotmap", "map": {str(key): int(value) for key, value in mapping.items()}}
        )

    def set_slot(self, agent: str, slot: int | None) -> dict[str, Any]:
        """Pin one agent (or clear it with ``slot=None``)."""
        return self._request({"op": "slotmap", "agent": agent, "slot": slot})

    def clear_slot_map(self) -> dict[str, Any]:
        return self._request({"op": "slotmap", "clear": True})

    def preset(self, name: str | None = None) -> dict[str, Any]:
        """List the built-in colour combinations, or switch to ``name``.

        ``name=None`` lists them; ``"none"`` disables preset colours and falls
        back to the per-slot defaults.
        """
        if name is None:
            return self._request({"op": "preset"})
        return self._request({"op": "preset", "name": name})

    def presets(self) -> dict[str, Any]:
        return self._request({"op": "preset"})

    def subscribe(self) -> Iterator[dict[str, Any]]:
        """Yield daemon events (state changes, BLE link changes) until closed."""
        self._ensure()
        self._send_text(json.dumps({"op": "subscribe"}))
        self._recv()  # subscription ack
        while True:
            yield self._recv(deadline=3600)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _send_udp(host: str, port: int, text: str, timeout: float = 2.0) -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.settimeout(timeout)
        sock.sendto((text.rstrip("\n") + "\n").encode("utf-8"), (host, port))


def _print_json(payload: Any) -> None:
    print(json.dumps(payload, indent=2, ensure_ascii=False))


def _notifier(args: argparse.Namespace) -> Notifier:
    return Notifier(
        args.source,
        agent=args.agent,
        host=args.host,
        port=args.port,
        runtime=args.runtime_dir,
        timeout=args.timeout,
        auto_spawn=args.start_daemon,
    )


def _cmd_state(args: argparse.Namespace) -> int:
    notifier = _notifier(args)
    try:
        if args.udp:
            payload: dict[str, Any] = {
                "state": args.command,
                "source": args.source,
                "agent": args.agent or args.source,
            }
            if args.count:
                payload["count"] = args.count
            if args.hold_ms is not None:
                payload["hold_ms"] = args.hold_ms
            if args.ttl_ms is not None:
                payload["ttl_ms"] = args.ttl_ms
            port = discover_udp_port(args.port, args.runtime_dir)
            _send_udp(args.host, port, json.dumps(payload))
            if not args.quiet:
                print(f"sent {args.command} to udp://{args.host}:{port}")
            return 0
        reply = notifier.state(
            args.command,
            count=args.count,
            hold_ms=args.hold_ms,
            ttl_ms=args.ttl_ms,
            detail=args.detail,
            ack=True,
            persist=True,
        )
        if not args.quiet:
            _print_json(reply)
        return 0
    finally:
        notifier.close()


def _cmd_raw(args: argparse.Namespace) -> int:
    if not args.value:
        print("raw needs a JSON line or a mode word", file=sys.stderr)
        return 2
    if args.udp:
        _send_udp(args.host, discover_udp_port(None, args.runtime_dir), args.value)
        return 0
    notifier = _notifier(args)
    try:
        notifier._ensure()
        notifier._send_text(args.value)
        return 0
    finally:
        notifier.close()


def _cmd_status(args: argparse.Namespace) -> int:
    notifier = _notifier(args)
    try:
        _print_json(notifier.status())
        return 0
    except NotifierError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    finally:
        notifier.close()


def _cmd_ping(args: argparse.Namespace) -> int:
    notifier = _notifier(args)
    try:
        _print_json(notifier.ping())
        return 0
    except NotifierError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    finally:
        notifier.close()


def _cmd_theme(args: argparse.Namespace) -> int:
    notifier = _notifier(args)
    try:
        if args.list_presets or (
            not args.reset and not args.color and not args.preset_name and not args.clear
        ):
            _print_json(notifier.presets())
            return 0
        payloads: list[dict[str, Any]] = []
        agent = args.agent or notifier.agent
        if args.clear:
            payloads.append({"op": "theme", "clear": True})
        if args.reset:
            payloads.append({"op": "theme", "agent": agent, "reset": True})
        if args.preset_name:
            payloads.append({"op": "preset", "name": args.preset_name})
        if args.color:
            payloads.append({"op": "theme", "agent": agent, "color": args.color})
        reply = notifier._request(payloads[0], *payloads[1:])
        if not args.quiet:
            _print_json(reply)
        return 0 if reply.get("ok", True) else 1
    finally:
        notifier.close()


def _cmd_presets(args: argparse.Namespace) -> int:
    notifier = _notifier(args)
    try:
        reply = notifier.presets()
        if not args.quiet:
            _print_json(reply)
        return 0 if reply.get("ok", True) else 1
    except NotifierError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    finally:
        notifier.close()


def _cmd_watch(args: argparse.Namespace) -> int:
    notifier = _notifier(args)
    try:
        print("watching notifierd events (Ctrl+C to stop)", file=sys.stderr)
        for event in notifier.subscribe():
            print(json.dumps(event, ensure_ascii=False), flush=True)
    except KeyboardInterrupt:
        return 0
    except NotifierError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    finally:
        notifier.close()


def _cmd_stdin(args: argparse.Namespace) -> int:
    """Forward every stdin line verbatim, keeping one connection alive."""
    notifier = Notifier(
        args.source,
        host=args.host,
        port=args.port,
        runtime=args.runtime_dir,
        timeout=args.timeout,
        auto_spawn=args.start_daemon,
    )
    try:
        notifier._ensure()
        for raw in sys.stdin:
            line = raw.strip()
            if line:
                notifier._send_text(line)
        return 0
    finally:
        notifier.close()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="notify",
        description="Drive the Agent Notifier status light through notifierd.",
    )
    parser.add_argument(
        "command",
        nargs="?",
        default="status",
        choices=[*MODES, "status", "ping", "watch", "raw", "theme", "presets"],
        help="a state (idle/busy/done/ask/auth/error/off), theme, presets, status, ping, watch or raw",
    )
    parser.add_argument("value", nargs="?", help="payload for `raw`")
    parser.add_argument("--source", "-s", default=os.environ.get("AGENT_NOTIFIER_SOURCE", "cli"),
                        help="producer name shown in the daemon's status")
    parser.add_argument("--agent", "-a", default=None,
                        help="logical agent name (theme key); defaults to --source")
    parser.add_argument("--color", default=None, help="theme colour for `theme`, e.g. '#00FF88'")
    parser.add_argument("--preset", dest="preset_name", default=None, metavar="NAME",
                        help="`theme`: switch to a built-in agent colour combination "
                             "(brand/neon/pastel/contrast, or none)")
    parser.add_argument("--reset", action="store_true", help="for `theme`: forget the saved colour")
    parser.add_argument("--clear", action="store_true",
                        help="for `theme`: drop every saved colour override")
    parser.add_argument("--list", dest="list_presets", action="store_true",
                        help="for `theme`: list the built-in combinations")
    parser.add_argument("--count", type=int, default=0, help="pending items for auth/ask")
    parser.add_argument("--hold-ms", type=int, default=None, help="done/error hold in ms")
    parser.add_argument("--ttl-ms", type=int, default=None, help="auto-expire after this many ms")
    parser.add_argument("--detail", default="", help="free-form detail for logs/status")
    parser.add_argument("--host", default=DEFAULT_HOST)
    parser.add_argument("--port", type=int, default=None, help="daemon TCP port (default: discover)")
    parser.add_argument("--runtime-dir", default=None, help="override the state/discovery directory")
    parser.add_argument("--timeout", type=float, default=2.0)
    parser.add_argument("--udp", action="store_true", help="fire and forget over UDP")
    parser.add_argument("--stdin", action="store_true", help="forward stdin lines to the daemon")
    parser.add_argument("--start-daemon", action="store_true", help="start notifierd if it is not running")
    parser.add_argument("--best-effort", action="store_true", help="exit 0 even when the daemon is down")
    parser.add_argument("--quiet", "-q", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.stdin:
        command = _cmd_stdin
    elif args.command == "status":
        command = _cmd_status
    elif args.command == "ping":
        command = _cmd_ping
    elif args.command == "watch":
        command = _cmd_watch
    elif args.command == "raw":
        command = _cmd_raw
    elif args.command == "theme":
        command = _cmd_theme
    elif args.command == "presets":
        command = _cmd_presets
    else:
        command = _cmd_state
    try:
        return command(args)
    except NotifierError as exc:
        if args.best_effort:
            print(f"notifier unavailable (ignored): {exc}", file=sys.stderr)
            return 0
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
