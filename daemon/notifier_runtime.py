"""Process lifecycle helpers for ``notifierd``.

The daemon itself only knows how to run in the foreground.  This module is the
small amount of platform glue needed to make it a *standalone* background
process instead:

* start it detached (``pythonw.exe`` on Windows, a new session elsewhere) with
  stdout/stderr in ``<runtime>/notifierd.out.log``;
* find/stop it through the discovery file, a TCP probe or the PID in
  ``daemon.json``;
* install/remove a login autostart entry (Windows Startup folder, macOS
  LaunchAgent or an XDG autostart ``.desktop`` file).

It deliberately uses blocking sockets and ``subprocess`` only: it is called from
the CLI before the asyncio loop exists, and every helper is unit-testable with a
temporary runtime directory (``tests/test_lifecycle.py``).
"""

from __future__ import annotations

import json
import os
import plistlib
import shlex
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Iterable

if __package__:
    from .notifier_core import SERVICE
else:  # loaded by notifierd.py with its own directory on sys.path
    from notifier_core import SERVICE

DETACHED_PROCESS = 0x00000008
CREATE_NEW_PROCESS_GROUP = 0x00000200
RUNTIME_DIR_NAME = "agent-notifier"
AUTOSTART_STEM = RUNTIME_DIR_NAME
OUT_LOG_MAX_BYTES = 512 * 1024
#: Written when the daemon shuts down on purpose; plugins must not "helpfully"
#: resurrect an instance the user just stopped.  `start`/`install` clear it.
STOP_MARKER_NAME = "daemon.stopped"


# ---------------------------------------------------------------------------
# paths
# ---------------------------------------------------------------------------


def dsh_home() -> Path:
    raw = os.environ.get("DSH_HOME") or os.environ.get("AGENT_NOTIFIER_HOME")
    return Path(raw) if raw else Path.home() / ".dsh"


def default_runtime_dir() -> Path:
    return dsh_home() / RUNTIME_DIR_NAME


def migrate_legacy_runtime(runtime_dir: Path | str) -> list[str]:
    """Copy user configuration from the pre-rename runtime directory, once.

    Only the theme and slot-map files are copied.  Discovery, state, logs and
    the stop marker belong to a specific process and must never be migrated.
    An explicit runtime directory is never touched by this helper.
    """
    runtime = Path(runtime_dir)
    legacy = dsh_home() / "esp32-notifier"
    try:
        if legacy.resolve() == runtime.resolve() or not legacy.is_dir():
            return []
    except OSError:
        return []
    copied: list[str] = []
    for name in ("themes.json", "slots.json"):
        source = legacy / name
        target = runtime / name
        if not source.is_file() or target.exists():
            continue
        try:
            runtime.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
        except OSError:
            continue
        copied.append(name)
    return copied


def stop_marker_path(runtime_dir: Path | str) -> Path:
    return Path(runtime_dir) / STOP_MARKER_NAME


def mark_stopped(runtime_dir: Path | str, reason: str = "shutdown") -> None:
    """Record an intentional shutdown so a plugin does not spawn it back."""
    try:
        atomic_write(
            stop_marker_path(runtime_dir),
            json.dumps({"stopped_at": time.time(), "reason": reason}) + "\n",
        )
    except OSError:
        pass


def clear_stopped(runtime_dir: Path | str) -> bool:
    """Clear the intentional-stop marker; returns True when one existed."""
    try:
        stop_marker_path(runtime_dir).unlink()
        return True
    except FileNotFoundError:
        return False
    except OSError:
        return False


def is_stopped(runtime_dir: Path | str) -> bool:
    try:
        return stop_marker_path(runtime_dir).is_file()
    except OSError:
        return False


def atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def read_discovery(path: Path | str) -> dict[str, Any] | None:
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def log_tail(path: Path | str, lines: int = 20) -> str:
    """The end of the detached process log, for start-failure messages."""
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    return "\n".join(text.splitlines()[-lines:])


# ---------------------------------------------------------------------------
# IPC probe
# ---------------------------------------------------------------------------


def ipc_request(
    host: str,
    port: int,
    payload: dict[str, Any],
    timeout: float = 2.5,
) -> dict[str, Any] | None:
    """Send one JSON line and read one JSON reply.  ``None`` when unreachable."""
    if not port:
        return None
    try:
        with socket.create_connection((host, int(port)), timeout=timeout) as sock:
            sock.settimeout(timeout)
            sock.sendall((json.dumps(payload) + "\n").encode("utf-8"))
            chunks: list[bytes] = []
            while b"\n" not in b"".join(chunks):
                chunk = sock.recv(65536)
                if not chunk:
                    break
                chunks.append(chunk)
    except OSError:
        return None
    raw = b"".join(chunks).split(b"\n", 1)[0]
    try:
        reply = json.loads(raw.decode("utf-8", "replace"))
    except ValueError:
        return None
    return reply if isinstance(reply, dict) else None


def daemon_status(
    discovery_path: Path | str,
    host: str,
    port: int | None,
    timeout: float = 1.5,
) -> dict[str, Any] | None:
    """Ask the daemon for `status`, preferring the discovery file's endpoint."""
    info = read_discovery(discovery_path)
    if info:
        reply = ipc_request(
            str(info.get("host") or host),
            int(info.get("tcp_port") or 0),
            {"op": "status"},
            timeout,
        )
        if reply and reply.get("service") == SERVICE:
            return reply
    if port:
        reply = ipc_request(host, int(port), {"op": "status"}, timeout)
        if reply and reply.get("service") == SERVICE:
            return reply
    return None


def wait_for_daemon(
    discovery_path: Path | str,
    host: str,
    port: int | None,
    timeout: float = 25.0,
    process: subprocess.Popen[Any] | None = None,
) -> dict[str, Any] | None:
    """Poll until IPC answers, or until the spawned child has exited."""
    deadline = time.monotonic() + max(0.1, timeout)
    while time.monotonic() < deadline:
        status = daemon_status(discovery_path, host, port, timeout=0.5)
        if status is not None:
            return status
        if process is not None and process.poll() is not None:
            # The child is gone (port race, bad arguments, import error); one
            # last check catches the case where it wrote discovery and exited.
            return daemon_status(discovery_path, host, port, timeout=0.5)
        time.sleep(0.1)
    return None


# ---------------------------------------------------------------------------
# PIDs
# ---------------------------------------------------------------------------


def pid_alive(pid: int | None) -> bool:
    """True while ``pid`` is a live process.

    ``os.kill(pid, 0)`` is *not* safe on Windows (it terminates the process), so
    Windows uses ``OpenProcess`` + ``GetExitCodeProcess`` instead.
    """
    if not pid or int(pid) <= 0:
        return False
    pid = int(pid)
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            kernel32.OpenProcess.restype = wintypes.HANDLE
            kernel32.GetExitCodeProcess.argtypes = [
                wintypes.HANDLE,
                ctypes.POINTER(wintypes.DWORD),
            ]
            kernel32.GetExitCodeProcess.restype = wintypes.BOOL
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            handle = kernel32.OpenProcess(0x1000, False, pid)  # QUERY_LIMITED_INFORMATION
            if not handle:
                return False
            try:
                code = wintypes.DWORD()
                ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
                return bool(ok) and code.value == 259  # STILL_ACTIVE
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def kill_pid(pid: int | None) -> bool:
    """Best-effort hard kill, used only when ``stop --force`` is asked for."""
    if not pid:
        return False
    pid = int(pid)
    try:
        if os.name == "nt":
            result = subprocess.run(
                ["taskkill", "/PID", str(pid), "/F"],
                capture_output=True,
                text=True,
                timeout=10,
            )
            return result.returncode == 0
        import signal

        os.kill(pid, signal.SIGTERM)
        return True
    except (OSError, subprocess.SubprocessError):
        return False


def wait_until_pid_gone(pid: int | None, timeout: float = 10.0) -> bool:
    """Wait only for the process to exit (it may be replaced on the same port).

    The TCP endpoint is deliberately *not* part of this check: the DSH plugin
    may reconnect and spawn a replacement daemon the moment the old socket
    closes, and a fresh listener on the same port is not a failed stop.
    """
    if not pid:
        return True
    deadline = time.monotonic() + max(0.1, timeout)
    while time.monotonic() < deadline:
        if not pid_alive(pid):
            return True
        time.sleep(0.1)
    return not pid_alive(pid)


def wait_until_gone(
    pid: int | None,
    discovery_path: Path | str,
    host: str,
    port: int | None,
    timeout: float = 10.0,
) -> bool:
    """Wait for the process *and* its IPC endpoint to disappear."""
    deadline = time.monotonic() + max(0.1, timeout)
    while time.monotonic() < deadline:
        alive = pid_alive(pid)
        reachable = daemon_status(discovery_path, host, port, timeout=0.3) is not None
        if not alive and not reachable:
            return True
        time.sleep(0.1)
    return not pid_alive(pid) and daemon_status(discovery_path, host, port, timeout=0.3) is None


# ---------------------------------------------------------------------------
# detached spawn
# ---------------------------------------------------------------------------


def interpreter(hidden: bool = True) -> str:
    """``pythonw.exe`` when it exists, so a login start shows no console."""
    executable = Path(sys.executable)
    if hidden and os.name == "nt":
        windowless = executable.with_name("pythonw.exe")
        if windowless.exists():
            return str(windowless)
    return str(executable)


def _rotate_log(path: Path) -> None:
    try:
        if path.exists() and path.stat().st_size > OUT_LOG_MAX_BYTES:
            rotated = path.with_suffix(path.suffix + ".1")
            try:
                rotated.unlink()
            except OSError:
                pass
            path.rename(rotated)
    except OSError:
        pass


def spawn_daemon(
    script: Path | str,
    argv: Iterable[str],
    runtime_dir: Path | str,
    *,
    hidden: bool = True,
) -> tuple[subprocess.Popen[bytes], Path]:
    """Start ``script run <argv>`` detached; returns the process and its log.

    stdout and stderr both go to ``<runtime>/notifierd.out.log`` so a crash on
    login can still be diagnosed after the console window is long gone.
    """
    runtime = Path(runtime_dir)
    runtime.mkdir(parents=True, exist_ok=True)
    out_log = runtime / "notifierd.out.log"
    _rotate_log(out_log)
    command = [interpreter(hidden), str(script), "run", *list(argv)]
    kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stderr": subprocess.STDOUT,
        "close_fds": True,
    }
    if os.name == "nt":
        kwargs["creationflags"] = DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True
    with out_log.open("ab", buffering=0) as handle:
        kwargs["stdout"] = handle
        process = subprocess.Popen(command, **kwargs)
    return process, out_log


# ---------------------------------------------------------------------------
# login autostart
# ---------------------------------------------------------------------------


def startup_dir(override: str | os.PathLike[str] | None = None) -> Path:
    """Where the per-user login autostart entry belongs."""
    if override:
        return Path(override)
    env = os.environ.get("AGENT_NOTIFIER_STARTUP_DIR")
    if env:
        return Path(env)
    if os.name == "nt":
        appdata = os.environ.get("APPDATA")
        base = Path(appdata) if appdata else Path.home() / "AppData" / "Roaming"
        return base / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "LaunchAgents"
    config = os.environ.get("XDG_CONFIG_HOME")
    return (Path(config) if config else Path.home() / ".config") / "autostart"


def autostart_path(override: str | os.PathLike[str] | None = None) -> Path:
    directory = startup_dir(override)
    if os.name == "nt":
        return directory / f"{AUTOSTART_STEM}.vbs"
    if sys.platform == "darwin":
        return directory / f"{AUTOSTART_STEM}.plist"
    return directory / f"{AUTOSTART_STEM}.desktop"


def autostart_installed(override: str | os.PathLike[str] | None = None) -> bool:
    try:
        return autostart_path(override).is_file()
    except OSError:
        return False


def autostart_command(script: Path | str, argv: Iterable[str]) -> list[str]:
    """The process command line baked into the autostart entry."""
    return [interpreter(hidden=True), str(script), "run", *list(argv)]


def install_autostart(
    script: Path | str,
    argv: Iterable[str],
    override: str | os.PathLike[str] | None = None,
) -> Path:
    """Write the login entry and return its path.

    Windows uses a one-line ``.vbs`` in the Startup folder (``pythonw.exe``, so
    no console flash and no elevation), macOS a LaunchAgent plist, and other
    Unixes an XDG autostart ``.desktop`` file.
    """
    command = autostart_command(script, argv)
    path = autostart_path(override)
    path.parent.mkdir(parents=True, exist_ok=True)

    if os.name == "nt":
        cmdline = subprocess.list2cmdline(command)
        # Inside a VBS string literal a quote is written as "".
        escaped = cmdline.replace('"', '""')
        content = (
            "' Agent Notifier - starts notifierd at logon.\n"
            "' Generated by: python daemon\\notifierd.py install\n"
            "Set shell = CreateObject(\"WScript.Shell\")\n"
            f'shell.Run "{escaped}", 0, False\n'
        )
        path.write_text(content, encoding="utf-8")
        return path

    if sys.platform == "darwin":
        payload = {
            "Label": "local.agent-notifier",
            "ProgramArguments": command,
            "RunAtLoad": True,
            "KeepAlive": False,
            "ProcessType": "Background",
        }
        with path.open("wb") as handle:
            plistlib.dump(payload, handle)
        return path

    desktop = (
        "[Desktop Entry]\n"
        "Type=Application\n"
        "Name=Agent Notifier\n"
        "Comment=Standalone notifierd daemon for agent status notifications\n"
        f"Exec={shlex.join(command)}\n"
        "Terminal=false\n"
        "NoDisplay=true\n"
        "X-GNOME-Autostart-enabled=true\n"
    )
    path.write_text(desktop, encoding="utf-8")
    return path


def remove_autostart(override: str | os.PathLike[str] | None = None) -> Path | None:
    """Delete the login entry; returns the removed path, or ``None``."""
    path = autostart_path(override)
    try:
        path.unlink()
    except FileNotFoundError:
        return None
    except OSError:
        raise
    return path


__all__ = [
    "autostart_command",
    "autostart_installed",
    "autostart_path",
    "atomic_write",
    "clear_stopped",
    "daemon_status",
    "default_runtime_dir",
    "dsh_home",
    "install_autostart",
    "interpreter",
    "ipc_request",
    "is_stopped",
    "kill_pid",
    "log_tail",
    "mark_stopped",
    "migrate_legacy_runtime",
    "pid_alive",
    "read_discovery",
    "remove_autostart",
    "spawn_daemon",
    "startup_dir",
    "stop_marker_path",
    "wait_for_daemon",
    "wait_until_gone",
    "wait_until_pid_gone",
]
