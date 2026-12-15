#!/usr/bin/env python3
"""Raw TCP producer: no SDK, no dependencies, ~30 lines.

Any language can do this.  The two rules that matter:

* while the socket is open, the state belongs to this connection;
* a state sent right before closing must carry ``persist: true`` (or a
  ``ttl_ms``) or it disappears with the socket.
"""

from __future__ import annotations

import json
import os
import socket
import time

HOST = "127.0.0.1"
PORT = int(os.environ.get("AGENT_NOTIFIER_PORT", "7521"))
# The port is also in ~/.dsh/agent-notifier/daemon.json (`tcp_port`) if changed.


def send(sock: socket.socket, **payload) -> None:
    sock.sendall((json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8"))


def main() -> int:
    with socket.create_connection((HOST, PORT), timeout=3) as sock:
        # Optional: give this agent an identity colour (persisted by the daemon).
        send(sock, op="theme", agent="example-raw", color="#00BEDC")
        send(sock, op="state", state="busy", source="example-raw",
             agent="example-raw", detail="raw tcp demo")
        print("busy for 3 s ...")
        time.sleep(3)
        # Closing the socket removes the source, so the final state is persisted.
        send(sock, op="state", state="done", source="example-raw",
             agent="example-raw", hold_ms=5000, persist=True)
    print("done (persisted for 5 s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
