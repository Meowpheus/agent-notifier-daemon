#!/usr/bin/env python3
"""Deprecated compatibility shim: old ``notifier_bridge.py`` interface → IPC.

Version 2.x of this project spawned this script as a BLE bridge and fed it state
lines on stdin.  Since 3.0 the BLE link belongs to ``daemon/notifierd.py`` and
this file only forwards the old interface to that daemon, so plugins or sessions
that still spawn ``bridge/notifier_bridge.py --stdio`` keep working.

New integrations should talk to the daemon directly (``docs/ipc-protocol.md``) or
use ``sdk/python/agent_notifier.py``.  This shim is deliberately small and will
be removed in a future major version.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "sdk" / "python"))

from agent_notifier import (  # noqa: E402
    MODES,
    Notifier,
    discover_port,
    is_reachable,
    spawn_daemon,
)

SIMULATION = [
    ("idle", 2.0, "idle: dim white breathing"),
    ("busy", 3.0, "busy: cyan travelling pulse"),
    ("done", 3.0, "done: green pulses"),
    ("ask", 3.0, "ask: amber/violet, waiting for an answer"),
    ("auth", 3.0, "auth: violet flashes, approval needed"),
    ("error", 3.0, "error: red blinks"),
    ("idle", 2.0, "idle again"),
    ("off", 2.0, "off"),
]


def log(message: str) -> None:
    sys.stderr.write(f"[{time.strftime('%H:%M:%S')}] {message}\n")
    sys.stderr.flush()


def ensure_daemon(port: int, device: str) -> int:
    if is_reachable(port=port):
        return port
    args = ["--device", device] if device else []
    log("notifierd is not running; starting one")
    if not spawn_daemon(python=sys.executable, args=args, port=port if port != 7521 else None):
        log("could not start notifierd; is python/bleak installed?")
    return discover_port(port if port != 7521 else None)


def forward_line(notifier: Notifier, line: str, persist: bool = False) -> None:
    line = line.strip()
    if not line:
        return
    try:
        payload = json.loads(line)
    except ValueError:
        if line.lower() in MODES:
            notifier.state(line.lower(), persist=persist)
        else:
            log(f"ignoring non-JSON stdin line: {line[:80]}")
        return
    if not isinstance(payload, dict):
        return
    mode = payload.get("mode", payload.get("state"))
    if not isinstance(mode, str) or mode.lower() not in MODES:
        log(f"ignoring unknown mode: {mode!r}")
        return
    hold = payload.get("hold_ms")
    count = payload.get("count", 0)
    notifier.state(
        mode.lower(),
        count=int(count) if isinstance(count, (int, float)) else 0,
        hold_ms=int(hold) if isinstance(hold, (int, float)) else None,
        persist=persist,
    )


def run_stdio(notifier: Notifier) -> None:
    for raw in sys.stdin:
        forward_line(notifier, raw)
    log("stdin closed")


def run_watch(notifier: Notifier, path: Path) -> None:
    last = 0.0
    while True:
        try:
            stat = path.stat()
        except OSError:
            stat = None
        if stat is not None and stat.st_mtime_ns != last:
            last = stat.st_mtime_ns
            try:
                forward_line(notifier, path.read_text(encoding="utf-8"), persist=True)
            except OSError as exc:
                log(f"state file unreadable: {exc}")
        time.sleep(0.1)


def run_simulation(notifier: Notifier) -> None:
    for mode, duration, note in SIMULATION:
        log(f"simulate {note}")
        notifier.state(mode, count=1, hold_ms=int(duration * 1000), persist=True)
        time.sleep(duration)
    notifier.state("idle", persist=True)
    log("simulation finished")


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Deprecated 2.x BLE bridge shim; forwards to the notifierd IPC daemon."
    )
    parser.add_argument("--device", default=os.environ.get("AGENT_NOTIFIER_DEVICE", ""),
                        help="passed to a daemon this shim has to start")
    parser.add_argument("--stdio", action="store_true", help="read JSON state lines on stdin")
    parser.add_argument("--watch", metavar="PATH", help="poll a JSON state file")
    parser.add_argument("--simulate", action="store_true", help="play the demo cycle")
    parser.add_argument("--ipc-port", type=int, default=None, help="daemon TCP port override")
    parser.add_argument("--source", default="", help="producer name")
    # 2.x flags, accepted so old plugin configs do not crash the child.
    parser.add_argument("--port", default=None, help=argparse.SUPPRESS)
    parser.add_argument("--baud", default=None, help=argparse.SUPPRESS)
    parser.add_argument("--scan-timeout", default=None, help=argparse.SUPPRESS)
    parser.add_argument("--connect-timeout", default=None, help=argparse.SUPPRESS)
    parser.add_argument("--refresh", default=None, help=argparse.SUPPRESS)
    parser.add_argument("--stale-after", default=None, help=argparse.SUPPRESS)
    parser.add_argument("--link-timeout", default=None, help=argparse.SUPPRESS)
    parser.add_argument("--reconnect-min", default=None, help=argparse.SUPPRESS)
    parser.add_argument("--reconnect-max", default=None, help=argparse.SUPPRESS)
    parser.add_argument("--default-hold-ms", default=None, help=argparse.SUPPRESS)
    return parser.parse_args(argv)


def main(argv: list[str]) -> int:
    args = parse_args(argv)
    if not (args.stdio or args.watch or args.simulate):
        sys.stderr.write("nothing to do: pass --stdio, --watch or --simulate\n")
        return 2
    if args.port or args.baud:
        log(f"ignoring --port/--baud ({args.port or args.baud}): this shim talks IPC, not serial")
    log("bridge/notifier_bridge.py is deprecated; it now forwards to notifierd")

    port = discover_port(args.ipc_port)
    port = ensure_daemon(port, args.device)
    notifier = Notifier(
        args.source or f"legacy:{os.getpid()}",
        port=port,
        auto_spawn=args.ipc_port is None,
    )
    try:
        notifier._ensure()  # fail early and clearly if the daemon is unreachable
        if args.simulate:
            run_simulation(notifier)
            return 0
        if args.watch:
            run_watch(notifier, Path(args.watch))
            return 0
        run_stdio(notifier)
        return 0
    except KeyboardInterrupt:
        return 130
    except OSError as exc:
        log(f"cannot reach notifierd: {exc}")
        return 1
    finally:
        notifier.close()


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
