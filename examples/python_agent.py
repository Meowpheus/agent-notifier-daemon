#!/usr/bin/env python3
"""Minimal Python producer using the SDK's persistent-connection style.

    python examples/python_agent.py            # busy -> done
    python examples/python_agent.py --fail     # busy -> error

The `with` block owns a TCP connection to notifierd.  Leaving it removes this
producer's state, which is why there is no "cleanup" state to get wrong.
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "sdk" / "python"))

from agent_notifier import Notifier  # noqa: E402


def main(argv: list[str]) -> int:
    source = "example-python"
    agent = "example"
    failing = "--fail" in argv
    try:
        with Notifier(source, agent=agent, auto_spawn=True) as light:
            light.busy(detail="example: working")
            light.theme("#00FF88")
            status = light.status()
            print(f"slots: {[(row['slot'], row['agent'], row['state']) for row in status['slots']]}")
            print("busy for 3 s ...")
            time.sleep(3)
            if failing:
                light.error(detail="example: something broke")
                print("error (red; auto-resets to idle after the hold time)")
            else:
                light.done()
                print("done (theme pulses; auto-resets to idle after the hold time)")
            time.sleep(2)
        return 0
    except Exception as exc:  # noqa: BLE001 - example wants to explain the failure
        print(f"notifier unavailable: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
