"""BLE transport for the notifier daemon.

The device firmware exposes the Nordic UART Service and renders one state at a
time; this module is the only piece of the system that owns the radio link:

* finds the device by advertised name (or MAC), reconnects with backoff,
* writes one flat JSON object per line to the RX characteristic,
* reassembles newline-framed notifications from TX,
* resends the current state periodically so a device that rebooted recovers,
* keeps a small status snapshot for ``daemon.json`` / the IPC ``status`` op.

It is transport-only: the aggregation policy lives in ``notifier_core`` and the
JSON shape is documented in ``docs/ble-protocol.md``.  ``--dry-run`` replaces the
radio with a log line, which is how the IPC tests run without hardware.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from typing import Any, Callable

SERVICE_UUID = "6e400001-b5a3-f393-e0a9-e50e24dcca9e"
RX_UUID = "6e400002-b5a3-f393-e0a9-e50e24dcca9e"
TX_UUID = "6e400003-b5a3-f393-e0a9-e50e24dcca9e"

DEFAULT_DEVICE = "AgentNotifier"
MAC_LIKE = re.compile(r"^[0-9a-f]{2}([:-][0-9a-f]{2}){5}$", re.IGNORECASE)
RX_BUFFER_MAX = 8192
COMMAND_QUEUE_MAX = 32


class Link:
    """One live BLE connection: notification reassembly and writes."""

    def __init__(self, client: Any, on_line: Callable[[dict[str, Any]], None]) -> None:
        self.client = client
        self.on_line = on_line
        self.rx = bytearray()
        self.hello: dict[str, Any] | None = None
        self.last_rx = time.monotonic()
        self.mtu: int | None = None

    async def subscribe(self) -> None:
        await self.client.start_notify(TX_UUID, self._on_notify)

    async def write(self, payload: dict[str, Any], timeout: float = 5.0) -> None:
        data = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
        await asyncio.wait_for(
            self.client.write_gatt_char(RX_UUID, data, response=True), timeout
        )

    def _on_notify(self, _characteristic: Any, data: bytearray) -> None:
        self.last_rx = time.monotonic()
        self.rx.extend(data)
        while True:
            at = self.rx.find(b"\n")
            if at < 0:
                break
            raw = bytes(self.rx[:at])
            del self.rx[: at + 1]
            line = raw.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            try:
                payload = json.loads(line)
            except ValueError:
                continue
            if isinstance(payload, dict):
                if "hello" in payload:
                    self.hello = payload
                self.on_line(payload)
        if len(self.rx) > RX_BUFFER_MAX:
            self.rx.clear()


class BleLink:
    """Reconnecting BLE writer with a status snapshot."""

    def __init__(
        self,
        *,
        device: str = DEFAULT_DEVICE,
        scan_timeout: float = 6.0,
        connect_timeout: float = 20.0,
        refresh: float = 5.0,
        link_timeout: float = 25.0,
        reconnect_min: float = 0.5,
        reconnect_max: float = 5.0,
        dry_run: bool = False,
        log: Callable[[str], None] = print,
        on_line: Callable[[dict[str, Any]], None] | None = None,
        expected_slots: int | None = None,
    ) -> None:
        self.device = (device or "").strip()
        #: Slot count the daemon drives; compared with the board's `hello`.
        self.expected_slots = int(expected_slots) if expected_slots else None
        self.scan_timeout = scan_timeout
        self.connect_timeout = connect_timeout
        self.refresh = max(0.2, refresh)
        self.link_timeout = link_timeout
        self.reconnect_min = max(0.05, reconnect_min)
        self.reconnect_max = max(self.reconnect_min, reconnect_max)
        self.dry_run = dry_run
        self.log = log
        self.on_line = on_line

        self.desired: dict[str, Any] | None = None
        self._desired_key: str | None = None
        self._last_sent_at = 0.0
        self.last_sent: dict[str, Any] | None = None
        self.last_ack: dict[str, Any] | None = None
        self.board_status: dict[str, Any] | None = None
        self.last_pong: dict[str, Any] | None = None
        self.last_rx_at = 0.0
        self.hello: dict[str, Any] | None = None
        self.address = ""
        self.name = ""
        self.mtu: int | None = None
        self.error = ""
        self.connected = False
        self.enabled = False

        self._wake = asyncio.Event()
        self._commands: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=COMMAND_QUEUE_MAX)
        self._stop = asyncio.Event()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._link: Link | None = None

    # -- public API --------------------------------------------------------

    def set_desired(self, line: dict[str, Any] | None) -> None:
        """Hand the aggregate state to the writer (no-op when unchanged)."""
        self.desired = line
        self._wake.set()

    def send_command(self, payload: dict[str, Any]) -> bool:
        """Queue a one-shot command (brightness/color/status/ping)."""
        if self.dry_run:
            self.log(f"dry-run board <- {json.dumps(payload, separators=(',', ':'))}")
            return True
        if not self.connected:
            return False
        try:
            self._commands.put_nowait(payload)
        except asyncio.QueueFull:
            return False
        self._wake.set()
        return True

    def request_stop(self) -> None:
        self._stop.set()
        self._wake.set()

    async def run(self) -> None:
        self._loop = asyncio.get_running_loop()
        self.enabled = True
        if self.dry_run:
            await self._run_dry()
            return
        try:
            from bleak import BleakClient, BleakScanner  # noqa: F401  (probe only)
        except ImportError:
            self.error = "bleak is required: python -m pip install bleak"
            self.log(self.error)
            return

        backoff = self.reconnect_min
        while not self._stop.is_set():
            if not self.connected:
                if await self._connect():
                    backoff = self.reconnect_min
                else:
                    await self._sleep(backoff)
                    backoff = min(backoff * 2, self.reconnect_max)
                    continue
            await self._pump()
        await self._disconnect()
        self.enabled = False

    # -- board identity ----------------------------------------------------

    @property
    def board_slots(self) -> int | None:
        """Agent slots the board says it has (`hello.slots`, else legacy `leds`)."""
        hello = self.hello or {}
        for key in ("slots", "leds"):
            value = hello.get(key)
            if value is None:
                continue
            try:
                return int(value)
            except (TypeError, ValueError):
                continue
        return None

    @property
    def slots_mismatch(self) -> bool:
        """True when `--leds` disagrees with the firmware's slot count."""
        slots = self.board_slots
        return self.expected_slots is not None and slots is not None and slots != self.expected_slots

    @property
    def profile(self) -> str | None:
        """`family-slots` token reported by the device firmware."""
        family = (self.hello or {}).get("family")
        slots = self.board_slots
        if not family or not slots:
            return None
        return f"{family}-{slots}slot"

    def status(self) -> dict[str, Any]:
        now = time.monotonic()
        hello = self.hello or {}
        return {
            "enabled": self.enabled,
            "dry_run": self.dry_run,
            "connected": self.connected,
            "device": self.device or DEFAULT_DEVICE,
            "name": self.name,
            "address": self.address,
            "mtu": self.mtu,
            "fw": hello.get("fw"),
            "board": hello.get("board"),
            "family": hello.get("family"),
            "profile": self.profile,
            "slots": self.board_slots,
            "slots_mismatch": self.slots_mismatch,
            "expected_slots": self.expected_slots,
            "board_gpio": hello.get("gpio"),
            "leds": hello.get("leds"),
            "pixels": hello.get("pixels"),
            "error": self.error,
            "desired": self.desired,
            "last_sent": self.last_sent,
            "last_sent_age_ms": int((now - self._last_sent_at) * 1000) if self._last_sent_at else None,
            "last_rx_age_ms": int((now - self.last_rx_at) * 1000) if self.last_rx_at else None,
            "last_ack": self.last_ack,
            "board_status": self.board_status,
            "last_pong": self.last_pong,
        }

    # -- dry run -----------------------------------------------------------

    async def _run_dry(self) -> None:
        self.log("BLE dry-run: frame lines are logged instead of sent")
        while not self._stop.is_set():
            await self._wait(self._wake, 1.0)
            self._wake.clear()
            if self._stop.is_set():
                break
            if self.desired is None:
                continue
            key = json.dumps(self.desired, sort_keys=True)
            if key == self._desired_key:
                continue
            self._desired_key = key
            self.last_sent = dict(self.desired)
            self._last_sent_at = time.monotonic()
            self.log(f"dry-run board <- {json.dumps(self.desired, separators=(',', ':'))}")

    # -- connection --------------------------------------------------------

    async def _scan(self) -> Any:
        from bleak import BleakScanner

        wanted = self.device
        self.log(f"scanning for {wanted or 'any notifier'} ({self.scan_timeout:g}s)")
        found = await BleakScanner.discover(timeout=self.scan_timeout, return_adv=True)
        candidates: list[tuple[int, int, Any]] = []
        for device, adv in found.values():
            names = {name.lower() for name in (device.name, adv.local_name) if name}
            services = {service.lower() for service in (adv.service_uuids or [])}
            if wanted and MAC_LIKE.match(wanted):
                rank = 2 if device.address.lower() == wanted.lower() else -1
            elif wanted:
                rank = 2 if wanted.lower() in names else -1
            else:
                rank = 2 if SERVICE_UUID in services else (
                    1 if any(name.startswith(DEFAULT_DEVICE.lower()) for name in names) else -1
                )
            if rank < 0:
                continue
            candidates.append((rank, adv.rssi or -127, device))
        if not candidates:
            return None
        candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
        device = candidates[0][2]
        self.log(f"found {device.name or '(unnamed)'} [{device.address}] rssi={candidates[0][1]}")
        return device

    async def _connect(self) -> bool:
        from bleak import BleakClient

        try:
            device = await self._scan()
        except Exception as exc:  # radio off, adapter missing, permission denied
            self.error = f"scan failed: {exc}"
            self.log(self.error)
            return False
        if device is None:
            self.error = "board not in range"
            self.log(self.error)
            return False

        options = {
            "disconnected_callback": self._on_disconnect,
            "timeout": self.connect_timeout,
        }
        try:
            client = BleakClient(device, winrt={"use_cached_services": False}, **options)
        except TypeError:
            client = BleakClient(device, **options)

        self.log(f"connecting to {device.name or device.address} [{device.address}]")
        try:
            await asyncio.wait_for(client.connect(), self.connect_timeout)
            link = Link(client, self._on_board_line)
            await asyncio.wait_for(link.subscribe(), 10)
        except Exception as exc:
            self.error = f"connect failed: {exc}"
            self.log(self.error)
            try:
                await client.disconnect()
            except Exception:
                pass
            return False

        link.mtu = getattr(client, "mtu_size", None)
        self._link = link
        self.connected = True
        self.error = ""
        self.name = device.name or ""
        self.address = device.address
        self.mtu = link.mtu
        # Always resend after a reconnect: the board may have rebooted.
        self._desired_key = None
        self.last_rx_at = time.monotonic()
        self.log(f"connected (mtu={self.mtu})")
        return True

    async def _disconnect(self) -> None:
        link, self._link = self._link, None
        self.connected = False
        self._desired_key = None
        if link is not None:
            try:
                await asyncio.wait_for(link.client.disconnect(), 5)
            except Exception:
                pass
        self.log("disconnected")

    def _on_disconnect(self, _client: Any) -> None:
        # Called from the backend's thread; hop back onto the event loop.
        if self._loop is not None:
            self._loop.call_soon_threadsafe(self._mark_disconnected)

    def _mark_disconnected(self) -> None:
        if self.connected:
            self.log("link dropped")
        self.connected = False
        self._desired_key = None

    # -- board traffic -----------------------------------------------------

    def _on_board_line(self, payload: dict[str, Any]) -> None:
        self.last_rx_at = time.monotonic()
        if "hello" in payload:
            self.hello = payload
            self.log(
                f"board: fw={payload.get('fw')} name={payload.get('name')} "
                f"board={payload.get('board')} family={payload.get('family')} "
                f"gpio={payload.get('gpio')} pixels={payload.get('pixels')} "
                f"slots={self.board_slots} boot=0x{int(payload.get('boot', 0) or 0):08x}"
            )
        elif "ack" in payload:
            self.last_ack = payload
            if not payload.get("ok", False):
                self.log(f"board rejected {payload.get('ack')}: {payload.get('detail')}")
        elif "status" in payload:
            self.board_status = payload.get("status") if isinstance(payload.get("status"), dict) else None
        elif "pong" in payload:
            self.last_pong = payload
        if self.on_line is not None:
            self.on_line(payload)

    async def _send(self, payload: dict[str, Any]) -> bool:
        link = self._link
        if link is None or not self.connected:
            return False
        try:
            await link.write(payload)
        except Exception as exc:
            self.log(f"write failed: {exc}")
            self._mark_disconnected()
            await self._disconnect()
            return False
        self._last_sent_at = time.monotonic()
        self.last_sent = dict(payload)
        self._desired_key = json.dumps(payload, sort_keys=True)
        return True

    async def _pump(self) -> None:
        """Feed the board while the link is up; returns when it drops."""
        while self.connected and not self._stop.is_set():
            while not self._commands.empty():
                command = self._commands.get_nowait()
                if not await self._send(command):
                    return
            payload = self.desired
            if payload is not None:
                key = json.dumps(payload, sort_keys=True)
                fresh = key != self._desired_key
                due = time.monotonic() - self._last_sent_at >= self.refresh
                if fresh or due:
                    if not await self._send(payload):
                        return
            link = self._link
            if link is not None and time.monotonic() - link.last_rx > self.link_timeout:
                self.log("board went quiet; reconnecting")
                await self._disconnect()
                return
            await self._wait(self._wake, 0.25)
            self._wake.clear()

    # -- helpers -----------------------------------------------------------

    async def _wait(self, event: asyncio.Event, timeout: float) -> None:
        try:
            await asyncio.wait_for(event.wait(), timeout)
        except (asyncio.TimeoutError, TimeoutError):
            pass

    async def _sleep(self, seconds: float) -> None:
        try:
            await asyncio.wait_for(self._stop.wait(), seconds)
        except (asyncio.TimeoutError, TimeoutError):
            pass
