#!/usr/bin/env python3
"""`notify` command-line wrapper around the Python SDK.

    python tools/notify.py busy --source my-agent
    python tools/notify.py done --source my-agent
    python tools/notify.py status
    python tools/notify.py presets
    python tools/notify.py theme --preset neon
    python tools/notify.py watch

The implementation lives in ``sdk/python/agent_notifier.py`` so other agents can
copy that one file or import it as a library.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "sdk" / "python"))

from agent_notifier import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
