#!/usr/bin/env python3
"""Claude Code lifecycle hook -> notifierd status light.

Claude Code pipes a JSON payload into every hook, and that payload carries a
``session_id``. This script takes the first 8 characters of it and appends
them to the source name, so each live Claude Code session claims its own
slot on the board while all sessions share one logical agent (``claude``,
one theme colour for all of them).

Hook wiring in ``~/.claude/settings.json`` (``async`` so the light never
delays a tool call):

    "Stop": [{ "hooks": [{
        "type": "command", "async": true, "timeout": 10,
        "command": "python \"C:/path/to/agent-notifier/examples/claude_code_hook.py\" done"
    }] }]

Actions (map the hook events like this):

    start   SessionStart      sync the theme colour, then idle
    busy    UserPromptSubmit  turn running; PostToolUse repeats it, which
            / PermissionDenied  also renews the TTL and clears ask/auth
    ask     PreToolUse (matcher "AskUserQuestion")
    auth    PermissionRequest waiting for a permission decision
    done    Stop              turn ended normally
    error   StopFailure       turn ended on a failure
    end     SessionEnd        idle, slot released after a short grace

Every state carries a TTL so a crashed session cannot hold its slot hostage;
a session that idles past the TTL gives the slot back and re-claims one on
the next turn. The exit code is always 0: the light must not break the
session reporting into it.

The theme colour lives in ``COLOR`` below -- one place, not in settings.json.
Leave it empty to use the daemon's ``brand`` preset (claude = #D97757) and let
``notify.py theme --preset`` change the whole board; set a hex value only when
this hook should force one colour.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "sdk" / "python"))

from agent_notifier import main as notify_main  # noqa: E402

AGENT = "claude"
SOURCE_PREFIX = "claude-code"
#: Empty = use the daemon preset; set e.g. "#FF5F00" to force a colour.
COLOR = ""

# Auto-expire safety, in ms. 30 min refreshes on every hook firing during a
# live turn; `end` frees the slot almost right away.
TTL_MS = {
    "start": "1800000",
    "busy": "1800000",
    "ask": "1800000",
    "auth": "1800000",
    "done": "1800000",
    "error": "1800000",
    "end": "120000",
}


def session_source() -> str:
    """`claude-code:<session_id prefix>`, or '' when the payload has no id.

    Never fall back to a pid: every hook would invent a different one and
    leak ghost slots nobody owns. Payloads without a session id are stray
    calls -- drop them silently.
    """
    session_id = ""
    if not sys.stdin.isatty():
        try:
            payload = json.loads(sys.stdin.read() or "{}")
            session_id = str(payload.get("session_id") or "")
        except (ValueError, OSError):
            session_id = ""
    short = session_id.replace("-", "")[:8]
    return f"{SOURCE_PREFIX}:{short}" if short else ""


def send(*args: str) -> None:
    try:
        notify_main([*args, "--quiet", "--best-effort"])
    except Exception:  # noqa: BLE001 - the light must never break the session
        pass


def run(action: str) -> None:
    source = session_source()
    if action == "start" and COLOR:
        send("theme", "--agent", AGENT, "--color", COLOR)  # no source needed
    if not source:
        return
    common = ["--source", source, "--agent", AGENT, "--ttl-ms", TTL_MS[action]]
    if action == "start":
        send("idle", *common)
        return
    if action == "end":
        send("idle", *common)
        return
    extra = ["--count", "1"] if action in ("ask", "auth") else []
    send(action, *common, *extra)


if __name__ == "__main__":
    run(sys.argv[1] if len(sys.argv) > 1 else "busy")
    raise SystemExit(0)
