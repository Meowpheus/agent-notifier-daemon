#!/usr/bin/env python3
"""Desktop control panel for the Agent Notifier.

These controls cover a single-file Tkinter GUI for ``notifierd``: live daemon
and device-link status, up to eight agent slots, agent→slot pinning,
theme-preset switching, per-agent colours, manual state buttons, and
start/stop/restart.  On Windows, minimizing or closing the window
hides it in the system tray (double-click restores, right-click offers
start/stop/restart/quit); the tray uses the Win32 shell API through ``ctypes``,
so there is still no third-party dependency.

    python tools\\notifier_gui.py              # open the window
    python tools\\notifier_gui.py --check      # print one status JSON and exit
    python tools\\notifier_gui.py --self-test  # build the window/tray, verify, close

The GUI is a client only: the daemon keeps owning the device connection.  Closing to the tray does
not stop the daemon; choose Quit from the tray menu (or Ctrl+Q) to end the GUI.
"""

from __future__ import annotations

import argparse
import json
import os
import queue
import subprocess
import sys
import threading
import time
import traceback
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "sdk" / "python") not in sys.path:
    sys.path.insert(0, str(ROOT / "sdk" / "python"))

from agent_notifier import (  # noqa: E402
    DEFAULT_HOST,
    Notifier,
    NotifierError,
    discover_http_port,
    discover_port,
    read_discovery,
    runtime_dir,
)

DAEMON = ROOT / "daemon" / "notifierd.py"

# -- palette -----------------------------------------------------------------

BG = "#0f141b"
PANEL = "#161d27"
CARD = "#1b2431"
BORDER = "#2b3748"
TEXT = "#e7edf6"
MUTED = "#8a99ad"
ACCENT = "#35c2e0"
GREEN = "#37d67a"
RED = "#ff5d5d"
AMBER = "#ffc857"

SLOT_STATES = ("busy", "done", "error", "auth", "ask", "idle", "off")
PRESETS = ("brand", "neon", "pastel", "contrast")

FONT = "Segoe UI"
FONT_MONO = "Consolas"
if sys.platform == "darwin":
    FONT = "SF Pro Text"
    FONT_MONO = "Menlo"
elif sys.platform.startswith("linux"):
    FONT = "DejaVu Sans"
    FONT_MONO = "DejaVu Sans Mono"


def human_uptime(ms: int | None) -> str:
    if not ms or ms < 0:
        return "—"
    seconds = int(ms // 1000)
    days, seconds = divmod(seconds, 86400)
    hours, seconds = divmod(seconds, 3600)
    minutes, seconds = divmod(seconds, 60)
    if days:
        return f"{days}d {hours:02d}:{minutes:02d}:{seconds:02d}"
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}"


def human_age(ms: int | None) -> str:
    if ms is None:
        return "—"
    if ms < 1000:
        return f"{int(ms)} ms"
    if ms < 60_000:
        return f"{ms / 1000:.1f} s"
    if ms < 3_600_000:
        return f"{ms / 60_000:.1f} min"
    return f"{ms / 3_600_000:.1f} h"


def tail_text(path: Path, lines: int = 160) -> str:
    try:
        content = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    return "\n".join(content[-lines:])


# ---------------------------------------------------------------------------
# Windows notification-area icon
# ---------------------------------------------------------------------------

if os.name == "nt":
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    WM_NULL = 0x0000
    WM_DESTROY = 0x0002
    WM_CLOSE = 0x0010
    WM_LBUTTONUP = 0x0202
    WM_LBUTTONDBLCLK = 0x0203
    WM_RBUTTONUP = 0x0205
    WM_APP = 0x8000
    WM_TRAY = WM_APP + 21
    HWND_MESSAGE = -3

    NIM_ADD, NIM_MODIFY, NIM_DELETE = 0, 1, 2
    NIF_MESSAGE, NIF_ICON, NIF_TIP, NIF_INFO = 0x1, 0x2, 0x4, 0x10
    NIIF_INFO = 0x1
    MF_STRING, MF_SEPARATOR = 0x0, 0x800
    TPM_RETURNCMD, TPM_RIGHTBUTTON = 0x100, 0x2
    IMAGE_ICON, LR_LOADFROMFILE = 1, 0x10
    IDI_APPLICATION = 32512

    class GUID(ctypes.Structure):
        _fields_ = [
            ("Data1", wintypes.DWORD),
            ("Data2", wintypes.WORD),
            ("Data3", wintypes.WORD),
            ("Data4", ctypes.c_ubyte * 8),
        ]

    class NOTIFYICONDATAW(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("hWnd", wintypes.HWND),
            ("uID", wintypes.UINT),
            ("uFlags", wintypes.UINT),
            ("uCallbackMessage", wintypes.UINT),
            ("hIcon", wintypes.HICON),
            ("szTip", wintypes.WCHAR * 128),
            ("dwState", wintypes.DWORD),
            ("dwStateMask", wintypes.DWORD),
            ("szInfo", wintypes.WCHAR * 256),
            ("uVersion", wintypes.UINT),
            ("szInfoTitle", wintypes.WCHAR * 64),
            ("dwInfoFlags", wintypes.DWORD),
            ("guidItem", GUID),
            ("hBalloonIcon", wintypes.HICON),
        ]

    class NOTIFYICONIDENTIFIER(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("hWnd", wintypes.HWND),
            ("uID", wintypes.UINT),
            ("guidItem", GUID),
        ]

    WNDPROC = ctypes.WINFUNCTYPE(
        ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM
    )

    class WNDCLASSW(ctypes.Structure):
        _fields_ = [
            ("style", wintypes.UINT),
            ("lpfnWndProc", WNDPROC),
            ("cbClsExtra", ctypes.c_int),
            ("cbWndExtra", ctypes.c_int),
            ("hInstance", wintypes.HINSTANCE),
            ("hIcon", wintypes.HICON),
            ("hCursor", wintypes.HANDLE),
            ("hbrBackground", wintypes.HBRUSH),
            ("lpszMenuName", wintypes.LPCWSTR),
            ("lpszClassName", wintypes.LPCWSTR),
        ]

    user32.RegisterClassW.argtypes = [ctypes.POINTER(WNDCLASSW)]
    user32.RegisterClassW.restype = wintypes.ATOM
    user32.CreateWindowExW.argtypes = [
        wintypes.DWORD,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.HWND,
        wintypes.HMENU,
        wintypes.HINSTANCE,
        wintypes.LPVOID,
    ]
    user32.CreateWindowExW.restype = wintypes.HWND
    user32.DefWindowProcW.argtypes = [
        wintypes.HWND,
        wintypes.UINT,
        wintypes.WPARAM,
        wintypes.LPARAM,
    ]
    user32.DefWindowProcW.restype = ctypes.c_ssize_t
    user32.DestroyWindow.argtypes = [wintypes.HWND]
    user32.PostQuitMessage.argtypes = [ctypes.c_int]
    user32.GetMessageW.argtypes = [
        ctypes.POINTER(wintypes.MSG),
        wintypes.HWND,
        wintypes.UINT,
        wintypes.UINT,
    ]
    user32.GetMessageW.restype = wintypes.BOOL
    user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
    user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
    user32.CreatePopupMenu.restype = wintypes.HMENU
    user32.AppendMenuW.argtypes = [
        wintypes.HMENU,
        wintypes.UINT,
        ctypes.c_size_t,
        wintypes.LPCWSTR,
    ]
    user32.DestroyMenu.argtypes = [wintypes.HMENU]
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
    user32.TrackPopupMenu.argtypes = [
        wintypes.HMENU,
        wintypes.UINT,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.HWND,
        ctypes.POINTER(wintypes.RECT),
    ]
    user32.TrackPopupMenu.restype = wintypes.UINT
    user32.PostMessageW.argtypes = [
        wintypes.HWND,
        wintypes.UINT,
        wintypes.WPARAM,
        wintypes.LPARAM,
    ]
    user32.LoadImageW.argtypes = [
        wintypes.HINSTANCE,
        wintypes.LPCWSTR,
        wintypes.UINT,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.UINT,
    ]
    user32.LoadImageW.restype = wintypes.HANDLE
    user32.LoadIconW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR]
    user32.LoadIconW.restype = wintypes.HANDLE
    user32.DestroyIcon.argtypes = [wintypes.HICON]
    user32.SetMenuDefaultItem.argtypes = [wintypes.HMENU, wintypes.UINT, wintypes.UINT]
    shell32.Shell_NotifyIconW.argtypes = [
        wintypes.DWORD,
        ctypes.POINTER(NOTIFYICONDATAW),
    ]
    shell32.Shell_NotifyIconW.restype = wintypes.BOOL
    shell32.Shell_NotifyIconGetRect.argtypes = [
        ctypes.POINTER(NOTIFYICONIDENTIFIER),
        ctypes.POINTER(wintypes.RECT),
    ]
    shell32.Shell_NotifyIconGetRect.restype = ctypes.c_long
    kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
    kernel32.GetModuleHandleW.restype = wintypes.HMODULE

    class TrayIcon:
        """A dependency-free Windows notification-area icon.

        The icon lives on its own message-only window and pump thread; menu and
        double-click callbacks are plain Python callables that the GUI turns
        into queue messages.  Failures are non-fatal: the GUI keeps working and
        falls back to a normal taskbar window.
        """

        def __init__(
            self,
            tooltip: str,
            icon_path: Path | None,
            on_show: Callable[[], None],
            on_action: Callable[[str], None],
            on_quit: Callable[[], None],
        ) -> None:
            self.tooltip = tooltip
            self.icon_path = icon_path
            self.on_show = on_show
            self.on_action = on_action
            self.on_quit = on_quit
            self.ok = False
            self.error = ""
            self.added = False
            self.hwnd: Any = None
            self._hicon: Any = None
            self._owns_icon = False
            self._nid: NOTIFYICONDATAW | None = None
            self._thread: threading.Thread | None = None
            self._ready = threading.Event()
            self._stopping = False
            self._wndproc = WNDPROC(self._handle)

        # -- lifecycle -----------------------------------------------------

        def start(self, timeout: float = 4.0) -> bool:
            self._thread = threading.Thread(target=self._run, name="notifier-gui-tray", daemon=True)
            self._thread.start()
            if not self._ready.wait(timeout):
                self.error = "tray icon timed out"
                return False
            return self.ok

        def stop(self) -> None:
            self._stopping = True
            if self.hwnd:
                try:
                    user32.PostMessageW(self.hwnd, WM_CLOSE, 0, 0)
                except Exception:
                    pass
            if self._thread is not None and self._thread.is_alive():
                self._thread.join(3.0)
            self._remove_icon()

        def verify(self) -> bool:
            if not self.ok or not self.hwnd:
                return False
            ident = NOTIFYICONIDENTIFIER()
            ident.cbSize = ctypes.sizeof(NOTIFYICONIDENTIFIER)
            ident.hWnd = self.hwnd
            ident.uID = 1
            rect = wintypes.RECT()
            return shell32.Shell_NotifyIconGetRect(
                ctypes.byref(ident), ctypes.byref(rect)
            ) == 0

        # -- thread --------------------------------------------------------

        def _run(self) -> None:
            try:
                self._create_window()
                self._add_icon()
                self.ok = True
                self._ready.set()
                self._pump()
            except Exception as exc:  # noqa: BLE001 - tray is optional
                self.error = f"{type(exc).__name__}: {exc}"
                self.ok = False
                self._ready.set()
            finally:
                self._remove_icon()

        def _create_window(self) -> None:
            instance = kernel32.GetModuleHandleW(None)
            class_name = f"NotifierGuiTray_{os.getpid()}_{id(self)}"
            wc = WNDCLASSW()
            wc.lpfnWndProc = self._wndproc
            wc.hInstance = instance
            wc.lpszClassName = class_name
            if not user32.RegisterClassW(ctypes.byref(wc)):
                raise ctypes.WinError(ctypes.get_last_error())
            self.hwnd = user32.CreateWindowExW(
                0,
                class_name,
                self.tooltip,
                0,
                0,
                0,
                0,
                0,
                ctypes.c_void_p(HWND_MESSAGE),
                None,
                instance,
                None,
            )
            if not self.hwnd:
                raise ctypes.WinError(ctypes.get_last_error())

        def _load_icon(self) -> Any:
            handle = None
            if self.icon_path is not None:
                handle = user32.LoadImageW(
                    None,
                    str(self.icon_path),
                    IMAGE_ICON,
                    16,
                    16,
                    LR_LOADFROMFILE,
                )
            if not handle:
                handle = user32.LoadIconW(
                    None, ctypes.cast(ctypes.c_void_p(IDI_APPLICATION), wintypes.LPCWSTR)
                )
            if not handle:
                raise RuntimeError("no tray icon available")
            self._owns_icon = True
            self._hicon = handle
            return handle

        def _add_icon(self) -> None:
            nid = NOTIFYICONDATAW()
            nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
            nid.hWnd = self.hwnd
            nid.uID = 1
            nid.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP
            nid.uCallbackMessage = WM_TRAY
            nid.hIcon = self._load_icon()
            nid.szTip = self.tooltip[:127]
            if not shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(nid)):
                raise RuntimeError("Shell_NotifyIcon(NIM_ADD) failed")
            self._nid = nid
            self.added = True

        def _remove_icon(self) -> None:
            if self.added and self._nid is not None:
                try:
                    nid = NOTIFYICONDATAW()
                    nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
                    nid.hWnd = self.hwnd
                    nid.uID = 1
                    shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(nid))
                except Exception:
                    pass
                self.added = False
            if self._owns_icon and self._hicon:
                try:
                    user32.DestroyIcon(self._hicon)
                except Exception:
                    pass
                self._owns_icon = False

        def _pump(self) -> None:
            msg = wintypes.MSG()
            while True:
                result = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
                if result <= 0:
                    break
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))

        # -- window proc ---------------------------------------------------

        def _handle(self, hwnd: Any, message: int, wparam: Any, lparam: Any) -> int:
            if message == WM_TRAY:
                event = int(lparam) & 0xFFFF
                if event in (WM_LBUTTONUP, WM_LBUTTONDBLCLK):
                    self.on_show()
                elif event == WM_RBUTTONUP:
                    self._show_menu()
                return 0
            if message == WM_CLOSE:
                self._remove_icon()
                user32.DestroyWindow(hwnd)
                return 0
            if message == WM_DESTROY:
                user32.PostQuitMessage(0)
                return 0
            return user32.DefWindowProcW(hwnd, message, wparam, lparam)

        def _show_menu(self) -> None:
            menu = user32.CreatePopupMenu()
            if not menu:
                return
            command = 0
            try:
                user32.AppendMenuW(menu, MF_STRING, 1, "显示窗口")
                user32.AppendMenuW(menu, MF_SEPARATOR, 0, None)
                user32.AppendMenuW(menu, MF_STRING, 2, "启动守护进程")
                user32.AppendMenuW(menu, MF_STRING, 3, "停止守护进程")
                user32.AppendMenuW(menu, MF_STRING, 4, "重启守护进程")
                user32.AppendMenuW(menu, MF_SEPARATOR, 0, None)
                user32.AppendMenuW(menu, MF_STRING, 5, "退出")
                user32.SetMenuDefaultItem(menu, 1, 0)
                point = wintypes.POINT()
                user32.GetCursorPos(ctypes.byref(point))
                user32.SetForegroundWindow(self.hwnd)
                command = user32.TrackPopupMenu(
                    menu,
                    TPM_RETURNCMD | TPM_RIGHTBUTTON,
                    point.x,
                    point.y,
                    0,
                    self.hwnd,
                    None,
                )
                user32.PostMessageW(self.hwnd, WM_NULL, 0, 0)
            finally:
                user32.DestroyMenu(menu)
            if command == 1:
                self.on_show()
            elif command in (2, 3, 4):
                self.on_action({2: "start", 3: "stop", 4: "restart"}[command])
            elif command == 5:
                self.on_quit()

        def balloon(self, title: str, text: str) -> None:
            if not self.added:
                return
            nid = NOTIFYICONDATAW()
            nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
            nid.hWnd = self.hwnd
            nid.uID = 1
            nid.uFlags = NIF_INFO
            nid.szInfoTitle = title[:63]
            nid.szInfo = text[:255]
            nid.dwInfoFlags = NIIF_INFO
            shell32.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(nid))

else:

    class TrayIcon:  # type: ignore[no-redef]
        """No-op tray implementation for platforms without the Win32 shell."""

        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self.ok = False
            self.error = "system tray is Windows-only"
            self.added = False

        def start(self, timeout: float = 4.0) -> bool:
            return False

        def stop(self) -> None:
            pass

        def verify(self) -> bool:
            return False

        def balloon(self, title: str, text: str) -> None:
            pass



class Api:
    """Thin, defensive wrapper around the SDK for one-shot GUI actions."""

    def __init__(self, runtime: str | None, port: int | None) -> None:
        self.runtime = runtime
        self.port = port
        self.host = DEFAULT_HOST

    def _client(self, source: str = "gui", agent: str | None = None) -> Notifier:
        return Notifier(
            source,
            agent=agent,
            host=self.host,
            port=self.port,
            runtime=self.runtime,
            timeout=2.0,
            auto_spawn=False,
        )

    def status(self) -> dict[str, Any]:
        with self._client("gui:status") as client:
            return client.status()

    def read_device(self) -> dict[str, Any]:
        """Ask the device for a fresh `status` and return the daemon snapshot."""
        with self._client("gui:board") as client:
            client.board("status")
        # The device answers asynchronously; one poll interval is enough.
        time.sleep(0.25)
        return self.status()

    def read_board(self) -> dict[str, Any]:
        """Compatibility alias for older callers of :meth:`read_device`."""
        return self.read_device()

    def preset(self, name: str) -> dict[str, Any]:
        with self._client() as client:
            return client.preset(name)

    def clear_themes(self) -> dict[str, Any]:
        with self._client() as client:
            return client.clear_themes()

    def theme(self, agent: str, color: str) -> dict[str, Any]:
        with self._client() as client:
            return client.theme(color, agent=agent)

    def reset_theme(self, agent: str) -> dict[str, Any]:
        with self._client() as client:
            return client.reset_theme(agent=agent)

    def slot_map(self, mapping: dict[str, int]) -> dict[str, Any]:
        with self._client() as client:
            return client.set_slot_map(mapping)

    def state(self, state: str, agent: str) -> dict[str, Any] | None:
        source = f"gui:{agent or 'manual'}"
        with self._client(source, agent=agent or source) as client:
            return client.state(state, persist=True, detail="notifier-gui")

    def lifecycle(self, action: str, runtime: str, port: int | None) -> tuple[int, str]:
        command = [sys.executable, str(DAEMON), action, "--runtime-dir", runtime]
        if port:
            command += ["--port", str(port)]
        flags = 0
        if os.name == "nt":
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        try:
            result = subprocess.run(
                command,
                capture_output=True,
                text=True,
                timeout=60,
                creationflags=flags,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return 1, str(exc)
        output = "\n".join(
            part.strip() for part in (result.stdout, result.stderr) if part and part.strip()
        )
        return result.returncode, output


class SlotCard:
    """One agent slot as a compact card."""

    def __init__(self, parent: Any, index: int) -> None:
        import tkinter as tk

        self.index = index
        self.frame = tk.Frame(
            parent,
            bg=CARD,
            highlightbackground=BORDER,
            highlightthickness=1,
            padx=12,
            pady=10,
        )
        self.header = tk.Label(
            self.frame,
            text=f"SLOT {index + 1}",
            bg=CARD,
            fg=MUTED,
            font=(FONT, 9, "bold"),
            anchor="w",
        )
        self.header.pack(fill="x")
        self.swatch = tk.Canvas(
            self.frame,
            width=120,
            height=78,
            bg=CARD,
            highlightthickness=0,
        )
        self.swatch.pack(pady=(8, 6))
        self.agent = tk.Label(
            self.frame,
            text="—",
            bg=CARD,
            fg=TEXT,
            font=(FONT, 12, "bold"),
            anchor="w",
        )
        self.agent.pack(fill="x")
        self.detail = tk.Label(
            self.frame,
            text="no agent",
            bg=CARD,
            fg=MUTED,
            font=(FONT, 9),
            anchor="w",
            justify="left",
        )
        self.detail.pack(fill="x", pady=(2, 0))

    def update(self, row: dict[str, Any] | None, offline: bool) -> None:
        if offline or row is None:
            self.swatch.configure(bg=PANEL)
            self.agent.configure(text="—", fg=MUTED)
            self.detail.configure(text="daemon offline", fg=MUTED)
            return
        color = str(row.get("color") or "#000000")
        self.swatch.configure(bg=color)
        source = row.get("source")
        agent = row.get("agent")
        state = str(row.get("state") or "off")
        if not source:
            self.swatch.configure(bg=PANEL)
            self.agent.configure(text="empty", fg=MUTED)
            self.detail.configure(text=f"{state} · {color}", fg=MUTED)
            return
        self.agent.configure(text=str(agent or source), fg=TEXT)
        extra = f"{state} · {color}"
        if state in ("auth", "ask") and row.get("count"):
            extra = f"{state} ×{row['count']} · {color}"
        elif state in ("done", "error") and row.get("hold_left_ms"):
            extra = f"{state} · {row['hold_left_ms'] // 1000}s · {color}"
        self.detail.configure(text=extra, fg=TEXT if state in ("busy", "auth", "ask") else MUTED)


class SlotMapPanel:
    """Pin agent names to slots; applied live through the daemon's slotmap op."""

    def __init__(self, parent: Any, on_apply: Callable[[dict[str, int]], str | None]) -> None:
        import tkinter as tk
        from tkinter import ttk

        self.tk = tk
        self.on_apply = on_apply
        self.status: dict[str, Any] = {}
        self.dirty = False
        self.count = 0

        self.frame = tk.Frame(
            parent,
            bg=PANEL,
            highlightbackground=BORDER,
            highlightthickness=1,
            padx=12,
            pady=8,
        )
        head = tk.Frame(self.frame, bg=PANEL)
        head.pack(fill="x")
        tk.Label(
            head,
            text="SLOT MAP",
            bg=PANEL,
            fg=MUTED,
            font=(FONT, 9, "bold"),
        ).pack(side="left")
        tk.Label(
            head,
            text="pin agent → slot (empty = auto)",
            bg=PANEL,
            fg=MUTED,
            font=(FONT, 8),
        ).pack(side="left", padx=(10, 0))
        buttons = tk.Frame(head, bg=PANEL)
        buttons.pack(side="right")
        for text, command, accent in (
            ("Apply", self.apply, True),
            ("All auto", self.auto, False),
        ):
            tk.Button(
                buttons,
                text=text,
                command=command,
                bg=ACCENT if accent else CARD,
                fg="#06222a" if accent else TEXT,
                activebackground=BORDER,
                activeforeground=TEXT,
                relief="flat",
                bd=0,
                padx=8,
                pady=3,
                font=(FONT, 8),
                cursor="hand2",
            ).pack(side="left", padx=(6, 0))

        grid = tk.Frame(self.frame, bg=PANEL)
        grid.pack(fill="x", pady=(6, 2))
        self.cells: list[Any] = []
        self.vars: list[Any] = []
        self.boxes: list[Any] = []
        for index in range(8):
            cell = tk.Frame(grid, bg=PANEL)
            cell.grid(
                row=index // 4,
                column=index % 4,
                sticky="w",
                padx=(0, 18),
                pady=2,
            )
            tk.Label(
                cell,
                text=f"#{index + 1}",
                bg=PANEL,
                fg=MUTED,
                font=(FONT_MONO, 8),
            ).pack(side="left")
            variable = tk.StringVar()
            box = ttk.Combobox(
                cell,
                textvariable=variable,
                values=("(auto)",),
                width=14,
                font=(FONT, 8),
            )
            box.pack(side="left", padx=(5, 0))
            box.bind("<<ComboboxSelected>>", lambda _event: self._changed())
            box.bind("<KeyRelease>", lambda _event: self._changed())
            box.bind("<Return>", lambda _event: self.apply())
            self.cells.append(cell)
            self.vars.append(variable)
            self.boxes.append(box)
        self.note = tk.Label(
            self.frame,
            text="",
            bg=PANEL,
            fg=MUTED,
            font=(FONT, 8),
            anchor="w",
        )
        self.note.pack(fill="x", pady=(2, 0))
        self._set_count(4)

    def _set_count(self, count: Any) -> None:
        try:
            count = int(count)
        except (TypeError, ValueError):
            count = 4
        count = max(1, min(count, len(self.cells)))
        if count == self.count:
            return
        for index, cell in enumerate(self.cells):
            if index < count:
                cell.grid()
            else:
                cell.grid_remove()
                self.vars[index].set("")
        self.count = count

    def _changed(self) -> None:
        self.dirty = True
        self._update_note()

    def _update_note(self) -> None:
        mapping = self.status.get("slot_map") or {}
        pairs: list[tuple[int, str]] = []
        for agent, slot in mapping.items():
            try:
                number = int(slot)
            except (TypeError, ValueError):
                continue
            if 0 <= number < len(self.cells):
                pairs.append((number, str(agent)))
        current = ", ".join(f"{agent}→#{slot + 1}" for slot, agent in sorted(pairs)) or "all auto"
        conflicts = self.status.get("slot_conflicts") or []
        if self.dirty:
            text, colour = "unsaved changes — press Apply", AMBER
        elif conflicts:
            first = conflicts[0]
            preferred = first.get("preferred_slot")
            actual = first.get("slot")
            wanted = f"#{int(preferred) + 1}" if isinstance(preferred, int) else "?"
            got = f"#{int(actual) + 1}" if isinstance(actual, int) else "no slot"
            text = (
                f"conflict: {first.get('agent') or first.get('source')} wants "
                f"{wanted}, got {got} — current: {current}"
            )
            colour = AMBER
        else:
            text, colour = f"current: {current}", MUTED
        self.note.configure(text=text[:150], fg=colour)

    def update(self, status: dict[str, Any] | None) -> None:
        if status is None:
            self.note.configure(text="daemon offline", fg=MUTED)
            return
        self.status = status
        self._set_count(status.get("leds") or 4)
        mapping = status.get("slot_map") or {}
        known = set(mapping)
        themes = status.get("themes") or {}
        if isinstance(themes, dict):
            known.update(str(key) for key in themes)
        for row in status.get("sources") or []:
            agent = str(row.get("agent") or row.get("source") or "").strip()
            if agent:
                known.add(agent)
        values = ["(auto)"] + sorted(known)
        for box in self.boxes:
            box.configure(values=values)
        if not self.dirty:
            reverse: dict[int, str] = {}
            for agent, slot in mapping.items():
                try:
                    number = int(slot)
                except (TypeError, ValueError):
                    continue
                if 0 <= number < len(self.vars):
                    reverse.setdefault(number, str(agent))
            for index, variable in enumerate(self.vars):
                variable.set(reverse.get(index, "") if index < self.count else "")
        self._update_note()

    def apply(self) -> None:
        mapping: dict[str, int] = {}
        for index, variable in enumerate(self.vars[: self.count]):
            agent = variable.get().strip()
            if not agent or agent == "(auto)":
                continue
            if agent in mapping:
                self.note.configure(text=f"duplicate agent: {agent}", fg=RED)
                return
            mapping[agent] = index
        try:
            error = self.on_apply(mapping)
        except Exception as exc:  # noqa: BLE001 - shown in the panel
            error = str(exc)
        if error:
            self.note.configure(text=str(error)[:150], fg=RED)
            return
        self.dirty = False
        self.status = dict(self.status)
        self.status["slot_map"] = mapping
        self.status["slot_conflicts"] = []
        self._update_note()

    def auto(self) -> None:
        for variable in self.vars:
            variable.set("")
        self.dirty = True
        self.apply()


class DeviceView:
    """What the connected device itself reports for its slots.

    The cards above show the *daemon's* slot table.  This panel shows the
    device's own `status`: reported slot count, slot positions (`pos`),
    occupancy (`a`), modes (`m`) and colours (`c`), so a mismatch between host
    and device is visible instead of hidden.  The preview draws reported slot
    rectangles or, when there is no `pos`, a single row of slots.
    """

    CELL = 22
    MODES = ("off", "idle", "busy", "done", "ask", "auth", "error")

    def __init__(self, parent: Any, on_read: Callable[[], None]) -> None:
        import tkinter as tk

        self.tk = tk
        self.frame = tk.Frame(
            parent,
            bg=PANEL,
            highlightbackground=BORDER,
            highlightthickness=1,
            padx=12,
            pady=10,
        )
        head = tk.Frame(self.frame, bg=PANEL)
        head.pack(fill="x")
        tk.Label(
            head,
            text="DEVICE REPORT",
            bg=PANEL,
            fg=MUTED,
            font=(FONT, 9, "bold"),
        ).pack(side="left")
        self.profile = tk.Label(
            head,
            text="—",
            bg=PANEL,
            fg=MUTED,
            font=(FONT, 9),
        )
        self.profile.pack(side="left", padx=(10, 0))
        tk.Button(
            head,
            text="read device",
            command=on_read,
            bg=CARD,
            fg=TEXT,
            activebackground=BORDER,
            activeforeground=TEXT,
            relief="flat",
            bd=0,
            padx=8,
            pady=3,
            font=(FONT, 8),
            cursor="hand2",
        ).pack(side="right")

        body = tk.Frame(self.frame, bg=PANEL)
        body.pack(fill="x", pady=(8, 0))
        self.canvas = tk.Canvas(
            body,
            width=self.CELL * 8,
            height=self.CELL * 8,
            bg="#0b1016",
            highlightthickness=0,
        )
        self.canvas.pack(side="left")
        info = tk.Frame(body, bg=PANEL)
        info.pack(side="left", fill="both", expand=True, padx=(14, 0))

        self.summary = tk.Label(
            info,
            text="waiting for device status…",
            bg=PANEL,
            fg=TEXT,
            font=(FONT, 10, "bold"),
            anchor="w",
        )
        self.summary.pack(fill="x")
        self.sub = tk.Label(
            info,
            text="",
            bg=PANEL,
            fg=MUTED,
            font=(FONT, 9),
            anchor="w",
        )
        self.sub.pack(fill="x", pady=(2, 6))
        self.slot_labels = []
        for index in range(8):
            label = tk.Label(
                info,
                text=f"#{index + 1}  —",
                bg=PANEL,
                fg=MUTED,
                font=(FONT_MONO, 8),
                anchor="w",
            )
            if index < 4:
                label.pack(fill="x")
            self.slot_labels.append(label)
        self._label_count = 4
        self.note = tk.Label(
            info,
            text="",
            bg=PANEL,
            fg=AMBER,
            font=(FONT, 8),
            anchor="w",
        )
        self.note.pack(fill="x", pady=(5, 0))
        self._draw(None)

    # -- helpers -----------------------------------------------------------

    @staticmethod
    def _colour(value: Any) -> str:
        try:
            number = int(value)
        except (TypeError, ValueError):
            return "#334155"
        number &= 0xFFFFFF
        return f"#{number:06X}"

    def _set_label_count(self, count: Any) -> None:
        """Show only the slot labels the device actually reports."""
        try:
            count = int(count)
        except (TypeError, ValueError):
            return
        count = max(1, min(count, len(self.slot_labels)))
        if count == self._label_count:
            return
        for index, label in enumerate(self.slot_labels):
            if index < count:
                label.pack(fill="x", before=self.note)
            else:
                label.pack_forget()
        self._label_count = count

    def _draw(self, report: dict[str, Any] | None) -> None:
        cell = self.CELL
        self.canvas.delete("all")
        for y in range(8):
            for x in range(8):
                self.canvas.create_rectangle(
                    x * cell + 1,
                    y * cell + 1,
                    (x + 1) * cell - 1,
                    (y + 1) * cell - 1,
                    fill="#0b1016",
                    outline="#1b2532",
                )
        if not report:
            return
        actives = report.get("a") or []
        positions = report.get("pos") or []
        modes = report.get("m") or []
        colours = report.get("c") or []
        if not positions:
            self._draw_row(actives, modes, colours)
            return
        active_count = sum(1 for value in actives if value)
        # Reported positions are the top-left cells of each slot area.
        try:
            single_pixel = int(report.get("pixels")) == 1
        except (TypeError, ValueError):
            single_pixel = False
        size = 1 if single_pixel else (4 if active_count == 1 else 3)
        for index in range(min(4, len(actives))):
            if not actives[index] or index >= len(positions):
                continue
            try:
                x, y = int(positions[index][0]), int(positions[index][1])
            except (TypeError, ValueError, IndexError):
                continue
            if x < 0 or y < 0:
                continue
            mode = int(modes[index]) if index < len(modes) else 0
            colour = self._colour(colours[index] if index < len(colours) else 0)
            if mode == 3:  # done ignores the theme
                colour = "#00DC3C"
            elif mode == 6:  # error ignores the theme
                colour = "#FF1E1E"
            elif mode == 0:
                colour = "#111821"
            for dy in range(size):
                for dx in range(size):
                    px, py = x + dx, y + dy
                    if not (0 <= px < 8 and 0 <= py < 8):
                        continue
                    self.canvas.create_rectangle(
                        px * cell + 1,
                        py * cell + 1,
                        (px + 1) * cell - 1,
                        (py + 1) * cell - 1,
                        fill=colour,
                        outline="#0b1016",
                    )
            try:
                r = int(colour[1:3], 16)
                g = int(colour[3:5], 16)
                b = int(colour[5:7], 16)
                luma = 0.299 * r + 0.587 * g + 0.114 * b
            except (ValueError, IndexError):
                luma = 0
            self.canvas.create_text(
                x * cell + size * cell / 2,
                y * cell + size * cell / 2,
                text=str(index + 1),
                fill="#071018" if luma > 150 else "#f2f6fb",
                font=(FONT, 8, "bold"),
            )

    def _draw_row(self, actives: list[Any], modes: list[Any], colours: list[Any]) -> None:
        """Best-effort preview when the device does not report slot positions."""
        cell = self.CELL
        count = min(8, max(len(actives), len(modes), len(colours)))
        for index in range(8):
            active = bool(actives[index]) if index < len(actives) else False
            try:
                mode = int(modes[index]) if index < len(modes) else 0
            except (TypeError, ValueError):
                mode = 0
            colour = self._colour(colours[index] if index < len(colours) else 0)
            if mode == 3:  # done ignores the theme
                colour = "#00DC3C"
            elif mode == 6:  # error ignores the theme
                colour = "#FF1E1E"
            elif mode == 0 or not active or index >= count:
                colour = "#111821"
            x0 = index * cell + 1
            x1 = (index + 1) * cell - 1
            self.canvas.create_rectangle(
                x0, 1, x1, 8 * cell - 1, fill=colour, outline="#0b1016"
            )
            try:
                r = int(colour[1:3], 16)
                g = int(colour[3:5], 16)
                b = int(colour[5:7], 16)
                luma = 0.299 * r + 0.587 * g + 0.114 * b
            except (ValueError, IndexError):
                luma = 0
            self.canvas.create_text(
                (x0 + x1) / 2,
                4 * cell,
                text=str(index + 1),
                fill="#071018" if luma > 150 else "#f2f6fb",
                font=(FONT, 8, "bold"),
            )

    def update(self, status: dict[str, Any] | None) -> None:
        if status is None:
            self.profile.configure(text="daemon offline")
            self.summary.configure(text="waiting for daemon…", fg=MUTED)
            self.sub.configure(text="")
            for index, label in enumerate(self.slot_labels):
                label.configure(text=f"#{index + 1}  —", fg=MUTED)
            self.note.configure(text="")
            self._draw(None)
            return

        ble = status.get("ble") or {}
        report = ble.get("board_status") or {}
        hello = ble.get("hello") if isinstance(ble.get("hello"), dict) else {}
        connected = bool(ble.get("connected"))
        fw = str(ble.get("fw") or hello.get("fw") or "—")
        reported = report.get("slots") if report else None
        if reported is None:
            reported = ble.get("slots")
        if reported is None:
            reported = status.get("leds")
        pixels = report.get("pixels") if report else None
        if pixels is None:
            pixels = ble.get("pixels")
        self._set_label_count(reported if reported is not None else len(report.get("a") or []) or 4)
        self.profile.configure(
            text=f"fw {fw} · {reported if reported is not None else '?'} slots · "
            f"{pixels if pixels is not None else '?'} px"
        )
        if not report:
            self.summary.configure(
                text="no device status yet" if ble.get("connected") else "link offline",
                fg=AMBER if ble.get("connected") else MUTED,
            )
            reason = str(ble.get("error") or "").strip()
            self.sub.configure(text=reason[:120])
            for index, label in enumerate(self.slot_labels):
                label.configure(text=f"#{index + 1}  —", fg=MUTED)
            self.note.configure(text="click “read device” to query the device")
            self._draw(None)
            return

        actives = report.get("a") or []
        occupied = sum(1 for value in actives if value)
        modes = report.get("m") or []
        colours = report.get("c") or []
        positions = report.get("pos") or []
        self.summary.configure(
            text=f"{'' if connected else 'last report · '}reported "
            f"{reported if reported is not None else '?'} slots · "
            f"{occupied} occupied · brightness {report.get('brightness', '?')}",
            fg=TEXT if connected else MUTED,
        )
        self.sub.configure(
            text=f"device uptime {human_uptime(report.get('uptime_ms'))} · "
            f"effect {report.get('pat', 'none')} · "
            f"last rx {human_age(ble.get('last_rx_age_ms'))} ago"
            if ble.get("last_rx_age_ms") is not None
            else f"device uptime {human_uptime(report.get('uptime_ms'))} · "
            f"effect {report.get('pat', 'none')}",
            fg=MUTED,
        )
        for index, label in enumerate(self.slot_labels):
            active = bool(actives[index]) if index < len(actives) else False
            pos = positions[index] if index < len(positions) else None
            mode = int(modes[index]) if index < len(modes) else 0
            name = self.MODES[mode] if 0 <= mode < len(self.MODES) else "?"
            colour = self._colour(colours[index] if index < len(colours) else 0)
            where = f"({pos[0]},{pos[1]})" if pos and pos[0] >= 0 else "—"
            label.configure(
                text=f"#{index + 1}  {where:<8} {name:<5} {colour}  {'active' if active else 'unused'}",
                fg=TEXT if active else MUTED,
            )
        expected = status.get("leds")
        mismatch = bool(ble.get("slots_mismatch")) or (
            reported is not None and expected is not None and int(reported) != int(expected)
        )
        if not connected:
            self.note.configure(
                text=f"link offline — showing the last device report"
                + (f" ({ble.get('error')})" if ble.get("error") else ""),
                fg=RED,
            )
        elif mismatch:
            self.note.configure(
                text=f"mismatch: device reports {reported} slots, daemon drives {expected}",
                fg=AMBER,
            )
        elif str(report.get("pat") or "none") != "none":
            self.note.configure(
                text=f"effect override active: {report.get('pat')}", fg=AMBER
            )
        else:
            self.note.configure(text="host and device slot counts agree", fg=GREEN)
        self._draw(report)


class NotifierGui:
    def __init__(self, root: Any, args: argparse.Namespace) -> None:
        import tkinter as tk

        self.tk = tk
        self.root = root
        self.args = args
        self.runtime = runtime_dir(args.runtime_dir)
        self.port = args.port or discover_port(None, self.runtime)
        self.api = Api(args.runtime_dir, args.port)
        self.queue: "queue.Queue[tuple[str, Any]]" = queue.Queue()
        self.stop_event = threading.Event()
        self.busy = False
        self.last_status: dict[str, Any] | None = None
        self.preset_buttons: dict[str, Any] = {}
        self.tray: TrayIcon | None = None
        self.tray_state = "disabled"
        self._device_requested = False

        root.title("Agent Notifier — notifierd")
        root.configure(bg=BG)
        root.geometry("1180x1020")
        root.minsize(980, 820)
        root.protocol("WM_DELETE_WINDOW", self.request_close)

        self._build()
        self._setup_tray()
        root.bind("<Unmap>", self._on_unmap)
        self._log_tail()
        self._start_poller()

    # -- layout ------------------------------------------------------------

    def _build(self) -> None:
        tk = self.tk
        outer = tk.Frame(self.root, bg=BG, padx=18, pady=16)
        outer.pack(fill="both", expand=True)

        header = tk.Frame(outer, bg=BG)
        header.pack(fill="x")
        title = tk.Label(
            header,
            text="Agent Notifier",
            bg=BG,
            fg=TEXT,
            font=(FONT, 19, "bold"),
        )
        title.pack(side="left")
        self.dot = tk.Label(header, text="●", bg=BG, fg=MUTED, font=(FONT, 15))
        self.dot.pack(side="left", padx=(16, 4))
        self.headline = tk.Label(
            header,
            text="connecting…",
            bg=BG,
            fg=MUTED,
            font=(FONT, 10),
            anchor="w",
        )
        self.headline.pack(side="left")

        buttons = tk.Frame(header, bg=BG)
        buttons.pack(side="right")
        for label, action in (("Start", "start"), ("Stop", "stop"), ("Restart", "restart")):
            tk.Button(
                buttons,
                text=label,
                command=lambda a=action: self._lifecycle(a),
                bg=PANEL if action != "restart" else ACCENT,
                fg=TEXT if action != "restart" else "#06222a",
                activebackground=BORDER,
                activeforeground=TEXT,
                relief="flat",
                bd=0,
                padx=12,
                pady=5,
                font=(FONT, 9, "bold"),
                cursor="hand2",
            ).pack(side="left", padx=(6, 0))

        meta = tk.Frame(outer, bg=BG)
        meta.pack(fill="x", pady=(10, 12))
        self.meta_version = self._meta_label(meta, "daemon")
        self.meta_pid = self._meta_label(meta, "pid")
        self.meta_uptime = self._meta_label(meta, "uptime")
        self.meta_ble = self._meta_label(meta, "LINK")
        self.meta_endpoint = self._meta_label(meta, "IPC")
        self.meta_endpoint.configure(fg=MUTED)

        slots = tk.Frame(outer, bg=BG)
        slots.pack(fill="x")
        self.cards: list[SlotCard] = []
        self._card_count = 0
        for index in range(8):
            row, column = divmod(index, 4)
            card = SlotCard(slots, index)
            card.frame.grid(
                row=row,
                column=column,
                sticky="nsew",
                padx=(0 if column == 0 else 8, 0),
                pady=(0 if row == 0 else 8, 0),
            )
            self.cards.append(card)
        for column in range(4):
            slots.grid_columnconfigure(column, weight=1, uniform="slot")
        self._set_card_count(4)

        self.slot_map_panel = SlotMapPanel(outer, self._apply_slot_map)
        self.slot_map_panel.frame.pack(fill="x", pady=(12, 0))

        self.device_view = DeviceView(outer, self._read_device)
        self.device_view.frame.pack(fill="x", pady=(14, 0))

        controls = tk.Frame(outer, bg=BG)
        controls.pack(fill="x", pady=(14, 0))

        preset_box = tk.Frame(
            controls,
            bg=PANEL,
            highlightbackground=BORDER,
            highlightthickness=1,
            padx=12,
            pady=10,
        )
        preset_box.pack(side="left", fill="both", expand=True, padx=(0, 8))
        tk.Label(
            preset_box,
            text="THEME PRESET",
            bg=PANEL,
            fg=MUTED,
            font=(FONT, 9, "bold"),
        ).pack(anchor="w")
        preset_row = tk.Frame(preset_box, bg=PANEL)
        preset_row.pack(fill="x", pady=(7, 4))
        for name in PRESETS:
            button = tk.Button(
                preset_row,
                text=name,
                command=lambda n=name: self._command(f"preset {n}", lambda: self.api.preset(n)),
                bg=CARD,
                fg=TEXT,
                activebackground=BORDER,
                activeforeground=TEXT,
                relief="flat",
                bd=0,
                padx=10,
                pady=5,
                font=(FONT, 9),
                cursor="hand2",
            )
            button.pack(side="left", padx=(0, 6))
            self.preset_buttons[name] = button
        row2 = tk.Frame(preset_box, bg=PANEL)
        row2.pack(fill="x")
        for label, command in (
            ("none", lambda: self.api.preset("none")),
            ("clear overrides", lambda: self.api.clear_themes()),
        ):
            tk.Button(
                row2,
                text=label,
                command=lambda text=label, c=command: self._command(text, c),
                bg=PANEL,
                fg=MUTED,
                activebackground=BORDER,
                activeforeground=TEXT,
                relief="flat",
                bd=0,
                padx=4,
                pady=2,
                font=(FONT, 8),
                cursor="hand2",
            ).pack(side="left", padx=(0, 10))

        agent_box = tk.Frame(
            controls,
            bg=PANEL,
            highlightbackground=BORDER,
            highlightthickness=1,
            padx=12,
            pady=10,
        )
        agent_box.pack(side="left", fill="both", padx=(0, 8))
        tk.Label(
            agent_box,
            text="AGENT COLOUR",
            bg=PANEL,
            fg=MUTED,
            font=(FONT, 9, "bold"),
        ).grid(row=0, column=0, columnspan=3, sticky="w")
        self.agent_entry = tk.Entry(
            agent_box,
            width=14,
            bg=CARD,
            fg=TEXT,
            insertbackground=TEXT,
            relief="flat",
            font=(FONT, 10),
        )
        self.agent_entry.insert(0, "claude")
        self.agent_entry.grid(row=1, column=0, sticky="w", pady=(6, 0))
        self.color_canvas = tk.Canvas(
            agent_box,
            width=36,
            height=26,
            bg="#D97757",
            highlightbackground=BORDER,
            highlightthickness=1,
            cursor="hand2",
        )
        self.color_canvas.grid(row=1, column=1, padx=6, pady=(6, 0))
        self.color_canvas.bind("<Button-1>", lambda _event: self._pick_colour())
        tk.Button(
            agent_box,
            text="set",
            command=self._set_colour,
            bg=CARD,
            fg=TEXT,
            activebackground=BORDER,
            activeforeground=TEXT,
            relief="flat",
            bd=0,
            padx=10,
            pady=4,
            font=(FONT, 9),
            cursor="hand2",
        ).grid(row=1, column=2, pady=(6, 0))
        tk.Button(
            agent_box,
            text="reset",
            command=lambda: self._command(
                "reset colour",
                lambda: self.api.reset_theme(self._agent()),
            ),
            bg=PANEL,
            fg=MUTED,
            activebackground=BORDER,
            activeforeground=TEXT,
            relief="flat",
            bd=0,
            padx=6,
            pady=2,
            font=(FONT, 8),
            cursor="hand2",
        ).grid(row=2, column=0, sticky="w", pady=(4, 0))

        state_box = tk.Frame(
            controls,
            bg=PANEL,
            highlightbackground=BORDER,
            highlightthickness=1,
            padx=12,
            pady=10,
        )
        state_box.pack(side="left", fill="both", expand=True)
        tk.Label(
            state_box,
            text="MANUAL STATE",
            bg=PANEL,
            fg=MUTED,
            font=(FONT, 9, "bold"),
        ).pack(anchor="w")
        state_row = tk.Frame(state_box, bg=PANEL)
        state_row.pack(fill="x", pady=(7, 0))
        for state in SLOT_STATES:
            tk.Button(
                state_row,
                text=state,
                command=lambda s=state: self._command(
                    f"state {s}",
                    lambda: self.api.state(s, self._agent()),
                ),
                bg=CARD,
                fg=TEXT if state != "off" else MUTED,
                activebackground=BORDER,
                activeforeground=TEXT,
                relief="flat",
                bd=0,
                padx=8,
                pady=4,
                font=(FONT, 8),
                cursor="hand2",
            ).pack(side="left", padx=(0, 5))

        status_bar = tk.Frame(outer, bg=BG)
        status_bar.pack(fill="x", pady=(12, 6))
        self.message = tk.Label(
            status_bar,
            text="",
            bg=BG,
            fg=MUTED,
            font=(FONT, 9),
            anchor="w",
        )
        self.message.pack(side="left", fill="x", expand=True)
        tk.Button(
            status_bar,
            text="refresh log",
            command=self._log_tail,
            bg=BG,
            fg=MUTED,
            activebackground=BORDER,
            activeforeground=TEXT,
            relief="flat",
            bd=0,
            font=(FONT, 8),
            cursor="hand2",
        ).pack(side="right")

        log_box = tk.Frame(outer, bg=BG)
        log_box.pack(fill="both", expand=True)
        self.log = tk.Text(
            log_box,
            height=7,
            bg="#0b1016",
            fg="#b9c6d8",
            insertbackground=TEXT,
            relief="flat",
            bd=0,
            padx=10,
            pady=8,
            font=(FONT_MONO, 8),
            wrap="word",
        )
        self.log.pack(side="left", fill="both", expand=True)
        scroll = tk.Scrollbar(log_box, command=self.log.yview, bg=PANEL, troughcolor=BG)
        scroll.pack(side="right", fill="y")
        self.log.configure(yscrollcommand=scroll.set, state="disabled")

        footer = tk.Label(
            outer,
            text=f"runtime {self.runtime}   ·   tcp {self.port}   ·   http {discover_http_port(self.runtime)}",
            bg=BG,
            fg="#5f6d80",
            font=(FONT, 8),
            anchor="w",
        )
        footer.pack(fill="x", pady=(6, 0))

    def _meta_label(self, parent: Any, label: str) -> Any:
        tk = self.tk
        frame = tk.Frame(parent, bg=BG)
        frame.pack(side="left", padx=(0, 18))
        tk.Label(
            frame,
            text=label.upper(),
            bg=BG,
            fg="#5f6d80",
            font=(FONT, 7, "bold"),
        ).pack(anchor="w")
        value = tk.Label(
            frame,
            text="—",
            bg=BG,
            fg=TEXT,
            font=(FONT, 10, "bold"),
        )
        value.pack(anchor="w")
        return value

    # -- polling / queue ---------------------------------------------------

    def _start_poller(self) -> None:
        threading.Thread(target=self._poll_loop, name="notifier-gui-poll", daemon=True).start()
        self.root.after(120, self._drain)

    def _poll_loop(self) -> None:
        client: Notifier | None = None
        while not self.stop_event.is_set():
            try:
                if client is None:
                    client = Notifier(
                        "gui:poll",
                        host=DEFAULT_HOST,
                        port=self.args.port,
                        runtime=str(self.runtime),
                        timeout=1.5,
                        auto_spawn=False,
                    )
                self.queue.put(("status", client.status()))
            except (NotifierError, OSError, ValueError) as exc:
                if client is not None:
                    try:
                        client.close()
                    except Exception:
                        pass
                    client = None
                self.queue.put(("offline", str(exc)))
            self.stop_event.wait(1.0)
        if client is not None:
            try:
                client.close()
            except Exception:
                pass

    def _drain(self) -> None:
        try:
            while True:
                kind, payload = self.queue.get_nowait()
                if kind == "status":
                    self._apply_status(payload)
                elif kind == "offline":
                    self._apply_offline(str(payload))
                elif kind == "message":
                    text, error = payload
                    self.message.configure(text=text, fg=RED if error else MUTED)
                elif kind == "show":
                    self.show_window()
                elif kind == "tray_action":
                    self._lifecycle(str(payload))
                elif kind == "quit":
                    self.quit_app()
                    return
                elif kind == "refresh":
                    pass
        except queue.Empty:
            pass
        if not self.stop_event.is_set():
            self.root.after(120, self._drain)

    # -- status rendering --------------------------------------------------

    def _apply_slot_map(self, mapping: dict[str, int]) -> str | None:
        try:
            reply = self.api.slot_map(mapping)
        except NotifierError as exc:
            return str(exc)
        if not reply.get("ok"):
            return str(reply.get("error") or "daemon rejected the slot map")
        self.message.configure(text="slot map applied", fg=GREEN)
        return None

    def _set_card_count(self, count: Any) -> None:
        """Show only the slot cards the daemon is actually driving."""
        try:
            count = int(count)
        except (TypeError, ValueError):
            return
        count = max(1, min(count, len(self.cards)))
        if count == self._card_count:
            return
        for index, card in enumerate(self.cards):
            if index < count:
                card.frame.grid()
            else:
                card.frame.grid_remove()
        self._card_count = count

    def _apply_status(self, status: dict[str, Any]) -> None:
        self.last_status = status
        self.dot.configure(fg=GREEN)
        self.headline.configure(text="daemon online", fg=GREEN)
        self.meta_version.configure(text=str(status.get("version") or "—"))
        self.meta_pid.configure(text=str(status.get("pid") or "—"))
        self.meta_uptime.configure(text=human_uptime(status.get("uptime_ms")))
        ble = status.get("ble") or {}
        if ble.get("connected"):
            self.meta_ble.configure(text="connected", fg=GREEN)
        else:
            self.meta_ble.configure(
                text=str(ble.get("error") or "offline")[:22], fg=AMBER
            )
        endpoints = status.get("ipc_endpoints") or {}
        self.meta_endpoint.configure(
            text=f"{endpoints.get('tcp', '—')} / {endpoints.get('http', '—')}",
            fg=MUTED,
        )
        slots = status.get("slots") or []
        self._set_card_count(status.get("leds") or len(slots) or 4)
        for index, card in enumerate(self.cards):
            card.update(slots[index] if index < len(slots) else None, offline=False)
        self.slot_map_panel.update(status)
        self.device_view.update(status)
        ble = status.get("ble") or {}
        if ble.get("connected"):
            if not self._device_requested:
                self._device_requested = True
                self.root.after(250, self._request_device_quiet)
        else:
            self._device_requested = False
        active = str(status.get("preset") or "")
        for name, button in self.preset_buttons.items():
            button.configure(
                text=f"● {name}" if name == active else name,
                fg=ACCENT if name == active else TEXT,
                bg=CARD,
            )

    def _apply_offline(self, reason: str) -> None:
        self.last_status = None
        self.dot.configure(fg=RED)
        self.headline.configure(text="daemon offline", fg=RED)
        for label in (
            self.meta_version,
            self.meta_pid,
            self.meta_uptime,
            self.meta_ble,
            self.meta_endpoint,
        ):
            label.configure(text="—", fg=MUTED)
        for card in self.cards:
            card.update(None, offline=True)
        self.slot_map_panel.update(None)
        self.device_view.update(None)
        self._device_requested = False
        for name, button in self.preset_buttons.items():
            button.configure(text=name, fg=TEXT, bg=CARD)
        if reason and not self.busy:
            self.message.configure(text=reason[:160], fg=MUTED)

    # -- actions -----------------------------------------------------------

    def _agent(self) -> str:
        return self.agent_entry.get().strip() or "manual"

    def _command(self, label: str, action: Callable[[], Any]) -> None:
        if self.busy:
            return
        self.busy = True
        self.message.configure(text=f"{label}…", fg=MUTED)

        def work() -> None:
            error = False
            text = ""
            try:
                result = action()
                if isinstance(result, dict) and result.get("ok") is False:
                    error = True
                    text = f"{label}: {result.get('error') or 'failed'}"
                else:
                    text = f"{label}: ok"
            except Exception as exc:  # noqa: BLE001 - surface every failure in the bar
                error = True
                text = f"{label}: {exc}"
            finally:
                self.busy = False
            self.queue.put(("message", (text, error)))

        threading.Thread(target=work, name="notifier-gui-action", daemon=True).start()

    def _pick_colour(self) -> None:
        from tkinter import colorchooser

        rgb, value = colorchooser.askcolor(color=str(self.color_canvas["bg"]), parent=self.root)
        if value:
            self.color_canvas.configure(bg=value)

    def _set_colour(self) -> None:
        color = str(self.color_canvas["bg"])
        self._command(
            f"colour {self._agent()}",
            lambda: self.api.theme(self._agent(), color),
        )

    def _lifecycle(self, action: str) -> None:
        if self.busy:
            return
        if action in ("stop", "restart"):
            from tkinter import messagebox

            if not messagebox.askyesno(
                "Agent Notifier",
                f"{action} notifierd?",
                parent=self.root,
            ):
                return
        self.busy = True
        self.message.configure(text=f"{action}…", fg=MUTED)

        def work() -> None:
            code, output = self.api.lifecycle(action, str(self.runtime), self.port)
            text = output.splitlines()[-1] if output else f"{action} exited {code}"
            self.busy = False
            self.queue.put(("message", (text, code != 0)))

        threading.Thread(target=work, name="notifier-gui-lifecycle", daemon=True).start()

    def _log_tail(self) -> None:
        text = tail_text(self.runtime / "notifierd.log")
        if not text:
            text = "(notifierd.log is empty or not created yet)"
        self.log.configure(state="normal")
        self.log.delete("1.0", "end")
        self.log.insert("end", text)
        self.log.see("end")
        self.log.configure(state="disabled")

    # -- device report -----------------------------------------------------

    def _read_device(self) -> None:
        """Manual `read device`: query the device, then render its fresh status."""
        if self.busy:
            return
        self.busy = True
        self.message.configure(text="read device…", fg=MUTED)

        def work() -> None:
            error = False
            try:
                status = self.api.read_device()
                self.queue.put(("status", status))
                text = "read device: ok"
            except Exception as exc:  # noqa: BLE001
                error = True
                text = f"read device: {exc}"
            finally:
                self.busy = False
            self.queue.put(("message", (text, error)))

        threading.Thread(target=work, name="notifier-gui-device", daemon=True).start()

    def _request_device_quiet(self) -> None:
        """One automatic device-status read per connection, no UI spam."""
        if self.stop_event.is_set():
            return

        def work() -> None:
            try:
                self.queue.put(("status", self.api.read_device()))
            except Exception:  # noqa: BLE001 - the poller already shows offline
                pass

        threading.Thread(target=work, name="notifier-gui-device-auto", daemon=True).start()

    # -- tray --------------------------------------------------------------

    def _setup_tray(self) -> None:
        if not getattr(self.args, "tray", True) or os.name != "nt":
            self.tray_state = "disabled"
            return
        icon = ROOT / "tools" / "notifier_gui.ico"
        tray = TrayIcon(
            "Agent Notifier",
            icon if icon.exists() else None,
            lambda: self.queue.put(("show", None)),
            lambda action: self.queue.put(("tray_action", action)),
            lambda: self.queue.put(("quit", None)),
        )
        try:
            if tray.start():
                self.tray = tray
                self.tray_state = "ok"
                return
        except Exception:  # noqa: BLE001 - tray is a convenience, never fatal
            pass
        self.tray_state = tray.error or "unavailable"

    def _on_unmap(self, event: Any) -> None:
        if (
            self.tray is not None
            and event.widget is self.root
            and self.root.state() == "iconic"
        ):
            self.root.after(20, self.hide_to_tray)

    def hide_to_tray(self) -> None:
        if self.tray is None:
            self.root.iconify()
            return
        self.root.withdraw()
        self.tray.balloon(
            "Agent Notifier",
            "仍在后台运行；双击托盘图标恢复窗口，右键可停止或退出。",
        )

    def show_window(self) -> None:
        self.root.deiconify()
        self.root.state("normal")
        self.root.lift()
        self.root.attributes("-topmost", True)
        self.root.after(150, lambda: self.root.attributes("-topmost", False))
        try:
            self.root.focus_force()
        except Exception:
            pass

    def request_close(self) -> None:
        if self.tray is not None:
            self.hide_to_tray()
        else:
            self.quit_app()

    def quit_app(self) -> None:
        if self.stop_event.is_set():
            return
        self.stop_event.set()
        if self.tray is not None:
            self.tray.stop()
            self.tray = None
        self.root.destroy()

    def close(self) -> None:
        """Compatibility alias used by older scripts/tests."""
        self.quit_app()


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="notifier-gui",
        description="Desktop control panel for the Agent Notifier and notifierd.",
    )
    parser.add_argument("--runtime-dir", default=None, help="daemon runtime directory")
    parser.add_argument("--port", type=int, default=None, help="daemon TCP port (default: discovery)")
    parser.add_argument("--no-tray", action="store_false", dest="tray", help="disable the system tray icon")
    parser.add_argument("--check", action="store_true", help="print the status JSON and exit")
    parser.add_argument("--self-test", action="store_true", help="build the window, verify, and exit")
    parser.set_defaults(tray=True)
    return parser


def run_gui(args: argparse.Namespace) -> int:
    try:
        import tkinter as tk
    except ImportError:
        print("tkinter is not available in this Python", file=sys.stderr)
        return 2
    try:
        root = tk.Tk()
    except tk.TclError as exc:
        print(f"cannot open a display: {exc}", file=sys.stderr)
        return 2
    app = NotifierGui(root, args)
    root.bind("<Control-q>", lambda _event: app.quit_app())
    if args.self_test:
        summary: dict[str, Any] = {}

        def finish() -> None:
            status = app.last_status
            if status:
                slots = status.get("slots") or []
                summary["result"] = (
                    f"daemon {status.get('version')} pid {status.get('pid')} "
                    f"preset={status.get('preset')} slots={len(slots)} "
                    f"ble={bool((status.get('ble') or {}).get('connected'))}"
                )
                report = (status.get("ble") or {}).get("board_status") or {}
                if report:
                    actives = report.get("a") or []
                    positions = report.get("pos") or []
                    summary["device"] = (
                        f"slots={report.get('slots')} "
                        f"occupied={sum(1 for value in actives if value)} "
                        f"pos={[tuple(p) for p in positions]}"
                    )
                else:
                    summary["device"] = "no device status yet"
            else:
                summary["result"] = "daemon offline; window built"
                summary["device"] = "—"
            summary["tray"] = app.tray_state
            if app.tray is not None:
                summary["tray_rect"] = app.tray.verify()
            app.quit_app()

        root.after(1200, finish)
        root.mainloop()
        print(f"self-test: {summary.get('result', 'window built')}")
        print(f"device: {summary.get('device', '—')}")
        print(f"tray: {summary.get('tray', 'unknown')} rect={summary.get('tray_rect', False)}")
        return 0
    root.mainloop()
    return 0


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.check:
        api = Api(args.runtime_dir, args.port)
        try:
            status = api.status()
        except (NotifierError, OSError, ValueError) as exc:
            print(f"notifierd is not reachable: {exc}", file=sys.stderr)
            return 1
        print(json.dumps(status, indent=2, ensure_ascii=False))
        return 0
    try:
        return run_gui(args)
    except KeyboardInterrupt:
        return 130
    except Exception:  # noqa: BLE001 - a GUI crash should be visible in the console
        traceback.print_exc()
        return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
