"""Runtime that owns the raw-TCP listener the tracker dials into.

This is the part of the old standalone bridge that has to be a *server*: it runs
an ``asyncio.start_server`` inside Home Assistant's event loop, decodes the Vega
binary and Wialon IPS streams, keeps the latest telemetry snapshot, and (only
when explicitly enabled) sends direct commands back to the vehicle.
"""
from __future__ import annotations

import asyncio
from datetime import datetime
import json
import logging
import os
import re
import secrets
import struct
import time
from typing import Any, Callable

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from . import climate_profile, command_queue, combine, combine_mirror, protocol, hv_profile, profile_backup, sensor_pull
from .raw_capture import RawCapture
from .const import DEFAULT_IMEI, DOWNLINK_EVENT, ONLINE_TIMEOUT, SENSOR_KEY_MAP
from .hv_battery import HvBatteryTelemetry, INPUTS as HV_INPUTS

_LOGGER = logging.getLogger(__name__)


# Sensors whose raw polarity is opposite the HA device_class meaning.
# central_lock: raw 1 == locked; HA binary_sensor LOCK uses on=unlocked.
_INVERT_BOOL = {"central_lock"}


def demux_protocol(prefix: bytes) -> str:
    """Classify an inbound connection by its first bytes.

    Wialon Combine starts 0x24 0x24; TLS 0x16; Wialon IPS '#'; everything else is
    treated as the native Vega binary protocol (whose frames begin with a length
    byte). Combine is checked first because a Vega frame may also begin with 0x24.
    """
    if prefix[:2] == b"\x24\x24":
        return "combine"
    if prefix[:1] == b"\x16":
        return "tls"
    if prefix[:1] == b"#":
        return "wialon"
    return "vega"


class CommandError(HomeAssistantError):
    """Raised when a command cannot be dispatched to the vehicle."""


class VegaSession:
    """One authenticated Vega-binary connection and its pending request map."""

    def __init__(self, writer: asyncio.StreamWriter) -> None:
        self.writer = writer
        self.peer = writer.get_extra_info("peername")
        self.authenticated = False
        self.connected_at = time.time()
        self.last_seen = time.time()
        self.req_counter = 1000
        self.pending_requests: dict[int, asyncio.Future] = {}
        self.retried_pin = False
        self.timeouts = 0  # sensor queries the tracker left unanswered
        self.auth_ok = asyncio.Event()
        self.downlink_cb = None  # optional: called with every frame sent to the tracker

    def get_next_req_id(self) -> int:
        self.req_counter = (self.req_counter + 1) & 0x7FFFFFFF
        return self.req_counter

    async def send_raw(self, data: bytes) -> None:
        if self.downlink_cb is not None:
            self.downlink_cb(data)
        self.writer.write(data)
        await self.writer.drain()

    async def _request(self, frame: bytes, req_id: int, timeout: float = 6.0) -> dict:
        loop = asyncio.get_event_loop()
        future: asyncio.Future = loop.create_future()
        self.pending_requests[req_id] = future
        await self.send_raw(frame)
        try:
            return await asyncio.wait_for(future, timeout=timeout)
        finally:
            self.pending_requests.pop(req_id, None)

    async def query_sensor(self, sensor_id: int, sub_id: int = 0, timeout: float = 6.0) -> dict | None:
        req_id = self.get_next_req_id()
        frame = protocol.build_query_sensor_frame(req_id, sensor_id, sub_id)
        try:
            res = await self._request(frame, req_id, timeout=timeout)
        except asyncio.TimeoutError:
            self.timeouts += 1
            return None
        return res.get("sensor")

    async def set_setting(self, setting_id: int, sub_id: int, val: bytes, timeout: float = 6.0) -> dict:
        req_id = self.get_next_req_id()
        frame = protocol.build_set_setting_frame(req_id, setting_id, sub_id, val)
        t0 = time.time()
        try:
            res = await self._request(frame, req_id, timeout=timeout)
        except asyncio.TimeoutError:
            return {"success": False, "error": "timeout", "elapsed_ms": round((time.time() - t0) * 1000, 1)}
        # The tracker answers a write with <req> <status> <length>: 01 00 on success, 04 00 on
        # refusal. The length byte is zero either way, so only the status tells them apart.
        status = res.get("subcmd", -1)
        return {
            "success": status == protocol.COMMAND_STATUS_OK,
            "setting_id": setting_id,
            "sub_id": sub_id,
            "result_code": status,
            "elapsed_ms": round((time.time() - t0) * 1000, 1),
        }

    async def run_can_script(self, slot: int, timeout: float = 6.0) -> dict:
        """Start the CAN script of a slot (COMMAND 0x43). The tracker answers <req> 01 00."""
        req_id = self.get_next_req_id()
        try:
            res = await self._request(protocol.build_run_can_script_frame(req_id, slot), req_id, timeout=timeout)
        except asyncio.TimeoutError:
            return {"success": False, "error": "timeout"}
        return {"success": res.get("subcmd") == 0x01 and res.get("result_code") == 0,
                "slot": slot, "result_code": res.get("result_code")}


class InjectionSession:
    """Injects queries/commands into a cloud-authenticated relayed session.

    In proxy mode the tracker is already authenticated by the OEM cloud, so HA can
    write frames straight into the tracker side of the relay (no PIN needed) and
    match the replies by request id as they pass by in the tracker->cloud pipe.
    A lock serialises writes to the shared tracker writer.
    """

    def __init__(self, writer: asyncio.StreamWriter, lock: asyncio.Lock) -> None:
        self.writer = writer
        self.lock = lock
        self.authenticated = True  # piggybacks the cloud's auth on this session
        self.authenticated_event = asyncio.Event()
        self.last_seen = time.time()
        self.req_counter = 0x50000000
        self.pending_requests: dict[int, asyncio.Future] = {}
        self.timeouts = 0  # sensor queries the tracker left unanswered
        self.downlink_cb = None  # optional: called with every frame injected to the tracker

    def get_next_req_id(self) -> int:
        self.req_counter = 0x50000000 | ((self.req_counter + 1) & 0x0FFFFFFF)
        return self.req_counter

    async def _request(self, frame: bytes, req_id: int, timeout: float = 6.0) -> dict:
        loop = asyncio.get_event_loop()
        future: asyncio.Future = loop.create_future()
        self.pending_requests[req_id] = future
        if self.downlink_cb is not None:
            self.downlink_cb(frame)
        async with self.lock:
            self.writer.write(frame)
            await self.writer.drain()
        try:
            return await asyncio.wait_for(future, timeout=timeout)
        finally:
            self.pending_requests.pop(req_id, None)

    async def query_sensor(self, sensor_id: int, sub_id: int = 0, timeout: float = 6.0) -> dict | None:
        req_id = self.get_next_req_id()
        frame = protocol.build_query_sensor_frame(req_id, sensor_id, sub_id)
        try:
            res = await self._request(frame, req_id, timeout=timeout)
        except asyncio.TimeoutError:
            self.timeouts += 1
            return None
        return res.get("sensor")

    async def set_setting(self, setting_id: int, sub_id: int, val: bytes, timeout: float = 6.0) -> dict:
        req_id = self.get_next_req_id()
        frame = protocol.build_set_setting_frame(req_id, setting_id, sub_id, val)
        _LOGGER.debug("Vega[inject] set_setting %s/%s=%s req_id=0x%X TX=%s", setting_id, sub_id, val.hex(), req_id, frame.hex())
        try:
            res = await self._request(frame, req_id, timeout=timeout)
        except asyncio.TimeoutError:
            return {"success": False, "error": "timeout"}
        data = res.get("data", b"")
        status = res.get("subcmd", -1)  # 01 = written, 04 = refused; see VegaSession.set_setting
        _LOGGER.debug(
            "Vega[inject] set_setting %s/%s REPLY subcmd=0x%02X result_code=%s data=%s",
            setting_id, sub_id, res.get("subcmd", -1), res.get("result_code"), data.hex(),
        )
        return {"success": status == protocol.COMMAND_STATUS_OK, "setting_id": setting_id, "sub_id": sub_id, "result_code": status}

    async def run_can_script(self, slot: int, timeout: float = 6.0) -> dict:
        """Start the CAN script of a slot (COMMAND 0x43). The tracker answers <req> 01 00."""
        req_id = self.get_next_req_id()
        try:
            res = await self._request(protocol.build_run_can_script_frame(req_id, slot), req_id, timeout=timeout)
        except asyncio.TimeoutError:
            return {"success": False, "error": "timeout"}
        return {"success": res.get("subcmd") == 0x01 and res.get("result_code") == 0,
                "slot": slot, "result_code": res.get("result_code")}


# --- firmware / file-transfer capture ------------------------------------
# Frames that carry files/firmware over the Vega binary channel. GET_DEV_INF
# (0x0A/0x0B) is deliberately NOT here: it is routine device-info polling, tens
# of thousands of frames. These only ever appear on the proxy relay path, so
# capture is inherently proxy-only.
#
# The internal payload layout of these frames is NOT reverse-engineered (neither
# the JADX audit nor the official rev11 doc describe per-chunk offset/name
# headers), so we never try to be clever: every payload is recorded losslessly
# as hex in a .jsonl, and the raw payload bytes are also concatenated best-effort
# into a .payloads.bin. The .jsonl is the source of truth; the .bin may contain
# small per-chunk headers we cannot strip.
FIRMWARE_CMDS = {0x03, 0x04, 0x08, 0x09, 0x13, 0x14}
_FW_CMD_NAMES = {
    0x03: "FILE_CHUNK", 0x04: "FILE_CHUNK_ANS",
    0x08: "GET_FILE", 0x09: "GET_FILE_ANS",
    0x13: "FILE_WHOLLY", 0x14: "FILE_WHOLLY_ANS",
}
_FW_IDLE_FINALIZE_SEC = 20.0  # a transfer is "done" after this quiet gap

# Wialon Combine does not pause the Vega Binary poll. It used to, on the
# assumption that the push carries the whole sensor set; a tracker sends over
# Combine only what its transmit settings select (four sensors in one reported
# setup), and everything else went stale. What the push did deliver is instead
# remembered per sensor (_sensor_seen), so the "missing" poll mode skips exactly
# those and no value is fed from two decode paths at once.

# How the OEM cloud keeps a Vega Binary session up: an empty device-info
# request every 15 s. Without it a tracker drops the connection and reconnects
# every minute or two.
KEEPALIVE_SEC = 15.0
# The tracker replays stored records after an outage. Only a record this fresh
# may change the current state; older ones are acknowledged and left alone.
RECORD_FRESH_SEC = 120.0
SENSOR_HDOP = 106
# In the "missing" poll mode a sensor is asked for only if neither a tracker
# record nor Wialon Combine carried it this recently. Trackers send a sensor every 200 s plus on change.
RECORD_COVER_SEC = 300.0
# The tracker is connected yet silent: no record and no poll answer this long.
# With queries going unanswered the shorter limit applies.
DATA_SILENCE_SEC = 300.0
POLL_SILENCE_SEC = 60.0
# A direct session that stops sending bytes keeps two descriptors until the
# kernel TCP timeout (15-58 min observed). During an outage the tracker
# reconnects every few seconds, so silent sessions must be reaped before they
# pile up and exhaust the process fd limit.
HANDSHAKE_TIMEOUT_SEC = 60.0
IDLE_TIMEOUT_SEC = DATA_SILENCE_SEC
REAP_INTERVAL_SEC = 30.0
POLL_MODE_MISSING, POLL_MODE_ALL, POLL_MODE_OFF = "missing", "all", "off"

# A poll cycle stops after this many unanswered queries in a row: the session is
# stalled, and finishing the cycle would spend minutes on a dead connection.
POLL_SILENT_LIMIT = 3
# A queued command step: wait this long for the answer, this many sends per session.
QUEUE_REPLY_SEC = 5.0
QUEUE_TRIES = 3
# How long a button press waits for a queued command before it returns as queued.
QUEUE_WAIT_SEC = 20.0
# Longest wait for the listener to close when the integration stops.
STOP_TIMEOUT_SEC = 5.0

# Upstream (Evolute cloud) resilience for the proxy path. When the upstream is
# unreachable we must not spin: each tracker reconnect would otherwise pile up
# an 8 s-hanging open_connection. After a failure we back off for
# UPSTREAM_BACKOFF_SEC and skip the connect attempt; meanwhile, if direct
# control is on we serve the tracker locally (telemetry + commands keep working,
# only the cloud relay pauses), else we hold the connection UPSTREAM_THROTTLE_SEC
# before closing so the tracker's reconnects are spaced, not a storm.
UPSTREAM_BACKOFF_SEC = 20.0
UPSTREAM_THROTTLE_SEC = 5.0


class _FileCapture:
    """Captures Vega file/firmware frames to disk and notifies via Home Assistant.

    Called from the event loop for every FIRMWARE_CMDS frame seen on the relay.
    A "transfer" is a burst of such frames; it is finalized after a quiet gap,
    which computes size + sha256 (off-loop) and raises a completion notification.
    """

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self._dir = hass.config.path("vega_filecap")
        self._active = False
        self._base: str | None = None
        self._jsonl = None
        self._binf = None
        self._frames = 0
        self._bytes = 0
        self._kinds: set[str] = set()
        self._first_ts: str | None = None
        self._imei = "unknown"
        self._seq = 0  # disambiguates transfers that start within the same second
        self._finalize_handle = None  # asyncio.TimerHandle

    def feed(self, direction: str, cmd: int, payload: bytes, imei: str) -> None:
        now = time.time()
        if not self._active:
            self._imei = imei or "unknown"
            self._start(now)
            if not self._active:
                return
        name = _FW_CMD_NAMES.get(cmd, f"0x{cmd:02X}")
        try:
            self._jsonl.write(json.dumps(
                {"ts": now, "dir": direction, "cmd": cmd, "cmd_name": name,
                 "len": len(payload), "hex": payload.hex()},
                ensure_ascii=False) + "\n")
            self._jsonl.flush()
            self._binf.write(payload)
            self._binf.flush()
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Vega filecap: write failed: %s", err)
        self._frames += 1
        self._bytes += len(payload)
        self._kinds.add(name)
        if self._finalize_handle is not None:
            self._finalize_handle.cancel()
        self._finalize_handle = self.hass.loop.call_later(_FW_IDLE_FINALIZE_SEC, self._finalize)

    def _start(self, now: float) -> None:
        try:
            os.makedirs(self._dir, exist_ok=True)
        except Exception:  # noqa: BLE001
            pass
        self._first_ts = time.strftime("%Y%m%d-%H%M%S", time.localtime(now))
        self._seq += 1
        self._base = os.path.join(
            self._dir, f"vega_file_{self._imei}_{self._first_ts}_{self._seq:03d}")
        try:
            self._jsonl = open(self._base + ".jsonl", "a", encoding="utf-8")
            self._binf = open(self._base + ".payloads.bin", "ab")
        except Exception as err:  # noqa: BLE001
            _LOGGER.error("Vega filecap: cannot open capture files: %s", err)
            self._jsonl = self._binf = None
            return
        self._active = True
        self._frames = 0
        self._bytes = 0
        self._kinds = set()
        _LOGGER.warning(
            "Vega: FILE/FIRMWARE transfer with cloud STARTED; capturing to %s.*", self._base)
        self._notify(
            "vega_filecap_" + self._imei,
            "Vega: файловый обмен (возможно прошивка)",
            "Начался файловый обмен трекера Vega с облаком — идёт захват.\n"
            f"Файлы: `{self._base}.jsonl` и `.payloads.bin`.",
        )

    def _finalize(self) -> None:
        self._finalize_handle = None
        if not self._active:
            return
        self._active = False
        jf, bf = self._jsonl, self._binf
        self._jsonl = self._binf = None
        for f in (jf, bf):
            try:
                if f:
                    f.close()
            except Exception:  # noqa: BLE001
                pass
        self.hass.async_create_task(self._finalize_async(
            self._base, self._imei, self._frames, self._bytes,
            sorted(self._kinds), self._first_ts))

    async def _finalize_async(self, base, imei, frames, nbytes, kinds, first_ts) -> None:
        size, digest = await self.hass.async_add_executor_job(self._digest, f"{base}.payloads.bin")
        _LOGGER.warning(
            "Vega: FILE/FIRMWARE transfer CAPTURED: %d frames, %d payload bytes, "
            "bin=%d B sha256=%s kinds=%s files=%s.*",
            frames, nbytes, size, digest, ",".join(kinds), base)
        self._notify(
            "vega_filecap_" + imei,
            "Vega: файловый обмен завершён",
            "Файловый обмен трекера Vega с облаком завершён.\n"
            f"Кадры: {', '.join(kinds)}\n"
            f"Кадров: {frames}, payload: {nbytes} Б, bin: {size} Б\n"
            f"sha256: `{digest}`\n"
            f"Начало: {first_ts}\n"
            f"Файлы: `{base}.jsonl`, `{base}.payloads.bin`\n"
            "⚠️ bin — best-effort конкатенация payload'ов (layout файловых кадров не вскрыт); "
            "для точной сборки — jsonl.",
        )

    @staticmethod
    def _digest(binpath: str):
        import hashlib
        h = hashlib.sha256()
        size = 0
        try:
            with open(binpath, "rb") as f:
                for blk in iter(lambda: f.read(65536), b""):
                    h.update(blk)
                    size += len(blk)
            return size, h.hexdigest()
        except Exception:  # noqa: BLE001
            return size, ""

    def _notify(self, nid: str, title: str, message: str) -> None:
        try:
            from homeassistant.components import persistent_notification
            persistent_notification.async_create(
                self.hass, message, title=title, notification_id=nid)
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Vega filecap: notify failed: %s", err)


class VegaRuntime:
    """Owns the listener, the telemetry snapshot and the command path."""

    def __init__(
        self,
        hass: HomeAssistant,
        imei: str,
        port: int,
        pin: str,
        pin2: str,
        poll_interval: int,
        proxy_mode: bool = False,
        direct_control: bool = False,
        upstream: tuple[str, int] | None = None,
        combine_upstream: tuple[str, int] | None = None,
        poll_mode: str = POLL_MODE_MISSING,
        learned_pin: str | None = None,
        learned_imei: str = "",
        persist_cb: Callable[[dict], None] | None = None,
        log_downlink: bool = False,
        command_queue: bool = False,
    ) -> None:
        self.hass = hass
        self.imei = imei
        self.port = port
        self.pin = pin
        self.pin2 = pin2
        self.poll_interval = poll_interval
        # Two independent switches:
        #   proxy_mode     -> relay Vega connections to the cloud + learn PIN/IMEI
        #   direct_control -> terminate locally and allow commands (SET_SETTING)
        self.proxy_mode = proxy_mode
        self.direct_control = direct_control
        self.upstream = upstream
        # Optional second server for a copy of the Wialon Combine stream; None = off.
        self.combine_upstream = combine_upstream
        self._combine_copy = combine_mirror.MirrorState(on_change=self._publish)
        self.learned_pin = learned_pin
        self.learned_imei = learned_imei or ""
        self._persist_cb = persist_cb

        self._server: asyncio.AbstractServer | None = None
        self._poll_task: asyncio.Task | None = None
        self._reaper_task: asyncio.Task | None = None
        self._update_cb: Callable[[dict], None] | None = None

        self._vega_sessions: dict[Any, VegaSession] = {}
        self._wialon_last_seen: float = 0.0
        self._combine_last_seen: float = 0.0
        self._last_data: float = 0.0  # last time telemetry values actually arrived
        self._record_time: int = 0  # time of the newest tracker record applied
        self.poll_mode = poll_mode
        self._sensor_seen: dict[int, float] = {}  # sensor id -> when a record or Combine last carried it
        self._last_answer: float = 0.0  # last record or poll answer of any kind
        self._polled_count: int | None = None  # sensors asked for in the last cycle
        self._poll_ok: bool | None = None  # None until a poll cycle has run
        self._writers: set = set()  # every open listener connection, for stop()
        self._upstream_fail_at: float = 0.0  # proxy upstream backoff clock
        # Outcome of the latest connect to the proxy upstream: None until tried.
        self._upstream_ok: bool | None = None
        self.log_downlink = log_downlink
        self.command_queue = command_queue  # keep climate starts across reconnects (command_queue.py)
        self._wialon_imei: str = learned_imei or ""

        self._sensors: dict[str, Any] = {}  # state_key -> value
        self._hv_battery = HvBatteryTelemetry()
        self._hv_expiry: asyncio.TimerHandle | None = None
        self._hv_plan: dict | None = None
        self.hv_setup: dict = {"phase": "idle", "message": "Настройки ВВБ ещё не проверены"}
        # Climate form gate: unlocked only after the CAN matrix check passes.
        self.climate_profile: dict = {"verified": False, "verified_on": climate_profile.VERIFIED_ON}
        self.climate_check: dict = {"phase": "idle", "message": ""}
        self._position: dict[str, Any] = {}  # latitude/longitude/... from Wialon
        self._last_remote_state: Any = None
        self._inject_session: InjectionSession | None = None  # active proxy injection
        self._can_scripts: list[dict] = []  # decoded Setting 5502 slots
        self._slot_names: dict[int, str] = {}  # slot index -> name (for button labels)
        self._scripts_lock = asyncio.Lock()
        self._direct_lock = asyncio.Lock()   # one direct start of a climate script at a time
        self._scenarios: list[dict] = []
        self._scenario_read_at: str | None = None
        self._profile_read: dict = {}  # progress and outcome of the last full profile read
        self._tracker_info: dict = {}  # CAN profile name and MCU firmware as last read
        # Scenarios the buttons resolve their command numbers from: the last complete, verified state.
        # Read when direct control is first switched on and by "Прочитать из трекера"; kept across restarts.
        self._command_scenarios: list[dict] = []
        self._scenario_write_pending = False
        self._filecap = _FileCapture(hass)  # firmware/file-transfer catcher (proxy path)
        self._sensor_silent: dict[int, float] = {}  # sensor id -> when a poll query went unanswered
        # Direct mode: the command waiting for the tracker across reconnects (command_queue.py).
        self._queued: command_queue.QueuedCommand | None = None
        self._queue_task: asyncio.Task | None = None
        self._queue_result: asyncio.Future | None = None
        self._queue_expiry: asyncio.TimerHandle | None = None
        self._first_asked: dict[int, float] = {}  # sensor id -> when it went in a first packet

    @property
    def _auth_pin(self) -> str:
        """PIN HA presents to the tracker in direct mode: learned one wins."""
        return self.learned_pin or self.pin

    # --- lifecycle -----------------------------------------------------------

    def set_update_callback(self, cb: Callable[[dict], None]) -> None:
        self._update_cb = cb

    async def start(self) -> None:
        self.load_scripts()  # restore slot names/scripts from disk for labels
        self._load_queued()
        self._server = await asyncio.start_server(self._tracked_connection, "0.0.0.0", self.port)
        self._poll_task = self.hass.async_create_background_task(
            self._poll_loop(), name=f"vega_poll_{self.imei}"
        )
        self._reaper_task = self.hass.async_create_background_task(
            self._reap_idle_sessions(), name="vega_idle_reaper"
        )
        _LOGGER.info(
            "Vega listener bound on 0.0.0.0:%s (proxy_mode=%s direct_control=%s)",
            self.port, self.proxy_mode, self.direct_control,
        )

    async def stop(self) -> None:
        relay = self._inject_session
        if relay is not None and hasattr(relay, "channel"):
            relay.writer.close()
        if self._hv_expiry:
            self._hv_expiry.cancel()
            self._hv_expiry = None
        if self._queue_task:
            self._queue_task.cancel()  # the plan stays on disk for the next start
        if self._queue_expiry:
            self._queue_expiry.cancel()
        if self._poll_task:
            self._poll_task.cancel()
            try:
                await self._poll_task
            except asyncio.CancelledError:
                pass
            self._poll_task = None
        if self._reaper_task:
            self._reaper_task.cancel()
            try:
                await self._reaper_task
            except asyncio.CancelledError:
                pass
            self._reaper_task = None
        if self._server:
            self._server.close()
            # Server.wait_closed() waits for every open connection, and a tracker
            # on a stalled link never closes its own: drop them all first.
            for writer in list(self._writers):
                try:
                    transport = getattr(writer, "transport", None)
                    if transport is not None:
                        transport.abort()
                    else:
                        writer.close()
                except Exception:  # noqa: BLE001
                    pass
            self._writers.clear()
            try:
                await asyncio.wait_for(self._server.wait_closed(), STOP_TIMEOUT_SEC)
            except Exception:  # noqa: BLE001
                pass
            self._server = None

    async def _reap_idle_sessions(self) -> None:
        """Close direct sessions that stopped sending bytes."""
        while self._server is not None:
            await asyncio.sleep(REAP_INTERVAL_SEC)
            self._reap_once()

    def _reap_once(self) -> int:
        """Close silent direct sessions once; returns how many were closed."""
        now = time.time()
        closed = 0
        for session in list(self._vega_sessions.values()):
            timeout = IDLE_TIMEOUT_SEC if session.authenticated else HANDSHAKE_TIMEOUT_SEC
            if now - session.last_seen <= timeout:
                continue
            _LOGGER.warning(
                "Vega: closing %s session from %s after %ss without data",
                "idle" if session.authenticated else "unauthenticated",
                session.peer, timeout,
            )
            try:
                transport = getattr(session.writer, "transport", None)
                if transport is not None:
                    transport.abort()
                else:
                    session.writer.close()
                closed += 1
            except Exception:  # noqa: BLE001
                pass
        return closed

    # --- snapshot ------------------------------------------------------------

    def _active_vega_session(self) -> VegaSession | None:
        now = time.time()
        latest: VegaSession | None = None
        for s in list(self._vega_sessions.values()):
            if s.authenticated and (now - s.last_seen) < 120:
                if latest is None or s.last_seen > latest.last_seen:
                    latest = s
        return latest

    def snapshot(self) -> dict:
        now = time.time()
        last_vega = max((s.last_seen for s in self._vega_sessions.values()), default=0.0)
        if self._inject_session:
            last_vega = max(last_vega, self._inject_session.last_seen)
        last_seen = max(last_vega, self._wialon_last_seen, self._combine_last_seen)
        is_online = (now - last_seen) < ONLINE_TIMEOUT if last_seen else False

        data: dict[str, Any] = {}
        data.update(self._sensors)
        data.update(self._position)
        data["is_online"] = is_online
        data.update(self._hv_battery.snapshot(now, is_online))
        speed = data.get("speed")
        data["is_moving"] = bool(is_online and isinstance(speed, (int, float)) and speed > 0)
        # last_online is the last time telemetry values arrived. Bare traffic
        # (authorization, keep-alives, the tracker's own frames) keeps is_online
        # true but does not move it: a tracker can be connected and send no data.
        if self._last_data:
            data["last_online"] = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(self._last_data))
        if self._poll_ok is not None:
            data["poll_problem"] = not self._poll_ok
        plan = self._queued
        data["queued_command_active"] = plan is not None and not plan.done
        data["queued_command"] = (f"{plan.title} ({plan.idx + 1}/{len(plan.steps)})"
                                  if data["queued_command_active"] else "нет")
        if self._polled_count is not None:
            data["polled_sensors"] = self._polled_count
        # Present only in proxy mode, once a connect to the upstream was tried.
        if self.proxy_mode and self._upstream_ok is not None:
            data["upstream_ok"] = self._upstream_ok
        # Present only while a copy server is set and delivery has been tried.
        if self.combine_upstream is not None and self._combine_copy.alive is not None:
            data["combine_copy_ok"] = self._combine_copy.alive
        # onboarding diagnostics
        data["learned_imei"] = self.imei if (self.imei and self.imei != DEFAULT_IMEI) else (self._wialon_imei or self.learned_imei or self.imei)
        data["pin_learned"] = bool(self.learned_pin)
        if self.proxy_mode and self.direct_control:
            data["mode"] = "proxy+direct"
        elif self.direct_control:
            data["mode"] = "direct"
        elif self.proxy_mode:
            data["mode"] = "proxy"
        else:
            data["mode"] = "idle"
        return data

    def _publish(self) -> None:
        if self._update_cb is None:
            return
        # An entity-update error (e.g. a bad value for one sensor) must never
        # propagate up and tear down the tracker connection.
        try:
            self._update_cb(self.snapshot())
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Vega: publish/update error ignored (session kept): %s", err)

    def _schedule_hv_expiry(self) -> None:
        if self._hv_expiry:
            self._hv_expiry.cancel()
            self._hv_expiry = None
        now = time.time()
        deadline = self._hv_battery.next_expiry(now)
        if deadline is not None:
            self._hv_expiry = asyncio.get_running_loop().call_later(
                max(0.01, deadline - now), self._expire_hv
            )

    def _expire_hv(self) -> None:
        self._hv_expiry = None
        self._publish()
        self._schedule_hv_expiry()

    def _ingest_sensor(self, sensor: dict, *, observed: float | None = None,
                       source: str = "vega") -> None:
        self._last_data = time.time()
        name = sensor.get("name")
        if name in HV_INPUTS:
            now = time.time()
            stamp = now if source == "vega" else observed
            if self._hv_battery.update(name, sensor.get("value"), now=now,
                                       observed=stamp, source=source):
                self._schedule_hv_expiry()
            return
        key = SENSOR_KEY_MAP.get(name)
        if key is not None:
            value = sensor.get("value")
            # Polarity fix: raw central_lock 1 == locked, but HA LOCK uses
            # on=unlocked, so invert.
            if name in _INVERT_BOOL and isinstance(value, bool):
                value = not value
            self._sensors[key] = value

    # --- connection demux ----------------------------------------------------

    async def _tracked_connection(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """Listener entry point: remember the connection so stop() can drop it."""
        self._writers.add(writer)
        try:
            await self._handle_connection(reader, writer)
        except asyncio.CancelledError:
            self._abort_writer(writer)
            raise
        except Exception:
            # A reset during the demux reads escapes _handle_connection. Without
            # this the writer is discarded from _writers but its socket is never
            # closed: stop() cannot find it.
            _LOGGER.warning(
                "Vega: unhandled connection error from %s; aborting socket",
                writer.get_extra_info("peername"), exc_info=True,
            )
            self._abort_writer(writer)
        finally:
            self._writers.discard(writer)

    @staticmethod
    def _abort_writer(writer: asyncio.StreamWriter) -> None:
        """Release a socket immediately, without awaiting the event loop."""
        transport = getattr(writer, "transport", None)
        if transport is not None:
            try:
                transport.abort()
                return
            except Exception:  # noqa: BLE001
                pass
        try:
            writer.close()
        except Exception:  # noqa: BLE001
            pass

    def _poll_targets(self, session) -> list[int]:
        """Sensors this cycle asks for, by the owner's poll mode."""
        if self.poll_mode == POLL_MODE_OFF:
            return []
        every = list(protocol.SENSOR_DEFS)
        # The first cycle on a connection is always complete: an unchanged
        # sensor would otherwise stay empty until the tracker's next period.
        first = not getattr(session, "polled_once", False)
        try:
            session.polled_once = True
        except AttributeError:
            pass
        if self.poll_mode == POLL_MODE_ALL or first:
            return every
        cutoff = time.time() - RECORD_COVER_SEC
        return [sid for sid in every if self._sensor_seen.get(sid, 0.0) < cutoff]

    async def _poll_sensors(self, session) -> bool:
        """Run one sensor poll cycle on `session`; True if anything changed.

        A refusal (the tracker has no such sensor) is still an answer. Only
        unanswered queries count as silence, and POLL_SILENT_LIMIT of them in a
        row end the cycle early.
        """
        changed = False
        replied = 0
        silent = 0
        targets = self._poll_targets(session)
        # A sensor left unanswered goes to the end of the queue: POLL_SILENT_LIMIT of them
        # at the head would end every cycle before the others are asked.
        targets.sort(key=lambda sid: self._sensor_silent.get(sid, 0.0))
        for sid in targets:
            before = getattr(session, "timeouts", 0)
            try:
                sensor = await session.query_sensor(sid, 0)
            except asyncio.CancelledError:
                raise
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("Vega poll: sensor %s query failed: %s", sid, err)
                sensor = None
                silent += 1
                self._sensor_silent[sid] = time.time()
            else:
                if getattr(session, "timeouts", 0) != before:
                    silent += 1
                    self._sensor_silent[sid] = time.time()
                else:
                    silent = 0
                    replied += 1
                    self._sensor_silent.pop(sid, None)
            if sensor is not None:
                self._ingest_sensor(sensor)
                changed = True
            if silent >= POLL_SILENT_LIMIT:
                break
        if self._polled_count != len(targets):
            self._polled_count = len(targets)
            changed = True
        self._note_data_flow(asked=len(targets), replied=replied)
        return changed

    def _note_data_flow(self, *, asked: int, replied: int) -> None:
        """Decide whether a connected tracker is actually talking.

        Evidence is a poll answer or a record of its own. Unanswered queries
        are a problem after POLL_SILENCE_SEC without either; with nothing asked
        (poll off, or everything covered by records) after DATA_SILENCE_SEC.
        """
        now = time.time()
        if replied:
            self._last_answer = now
            self._note_poll(True)
            return
        if not self._last_answer:
            self._last_answer = now if not asked else now - POLL_SILENCE_SEC - 1
        if now - self._last_answer > (POLL_SILENCE_SEC if asked else DATA_SILENCE_SEC):
            self._note_poll(False)

    def _note_upstream(self, ok: bool) -> None:
        """Record the outcome of a connect to the proxy upstream."""
        if ok is not self._upstream_ok:
            self._upstream_ok = ok
            self._publish()

    def _note_poll(self, ok: bool | None) -> None:
        """Record whether the tracker answers the poll; log each transition once."""
        if ok == self._poll_ok:
            return
        previous, self._poll_ok = self._poll_ok, ok
        if ok is False:
            _LOGGER.warning(
                "Vega: the tracker is connected but sends no records and does not answer "
                "the sensor poll; sensor values are not being updated")
        elif ok and previous is False:
            _LOGGER.info("Vega: the tracker sends data again")
        self._publish()

    async def _handle_connection(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        peer = writer.get_extra_info("peername")
        try:
            initial = await asyncio.wait_for(reader.read(1), timeout=1.5)
        except asyncio.TimeoutError:
            initial = b""
        # Wialon Combine opens with 0x24 0x24, but a Vega binary frame can also
        # start with 0x24 (payload length 36), so read the second byte to tell
        # them apart before classifying.
        if initial[:1] == b"\x24":
            try:
                initial += await asyncio.wait_for(reader.read(1), timeout=1.5)
            except asyncio.TimeoutError:
                pass

        if initial == b"V":
            try:
                initial += await asyncio.wait_for(reader.readexactly(4), 5)
            except (asyncio.TimeoutError, asyncio.IncompleteReadError):
                writer.close()
                return
            if initial == b"VHR1\n":
                from .cloud_relay import handle
                await handle(self, reader, writer, initial)
                return

        kind = demux_protocol(initial)
        if kind == "tls":
            # A TLS ClientHello: this integration does not terminate TLS, drop it.
            _LOGGER.debug("Vega: dropping TLS connection from %s (not supported)", peer)
            writer.close()
            return
        if kind == "combine":
            await self._handle_combine(reader, writer, initial)
        elif kind == "wialon":
            await self._handle_wialon(reader, writer, initial)
        elif self.proxy_mode:
            # Relay this Vega connection to the cloud (keeps the OEM cloud/app
            # online) and learn PIN/IMEI. If direct_control is also on, HA injects
            # its own queries/commands into the same (cloud-authenticated) session
            # in parallel — the cloud relay keeps running.
            await self._handle_vega_proxy(reader, writer, initial)
        else:
            # No proxy: terminate locally (direct-only tracker). Commands need
            # direct_control and the (learned) PIN.
            await self._handle_vega(reader, writer, initial)

    async def _handle_combine(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, initial: bytes) -> None:
        """Wialon Combine (0x24 0x24) server: decode telemetry, send accept-ACKs.

        The tracker's S1 slot speaks Wialon Combine. We frame the stream, decode
        login / data / keep-alive, push position + sensors into the snapshot, and
        answer every login/data/keep-alive with a 5-byte accept-ACK (40 40 00 seq)
        so the tracker advances instead of retransmitting. The only bytes we ever
        send back are that ACK — Combine is a telemetry-only channel here.
        """
        peer = writer.get_extra_info("peername")
        _LOGGER.info("Vega Combine session from %s", peer)
        stream = combine.Stream()
        if initial:
            stream.write(initial)
        # HA answers the tracker itself; the copy to the owner's server (if one
        # is set) is best-effort and can never hold this connection up.
        mirror = combine_mirror.CombineMirror(lambda: self.combine_upstream, self._combine_copy)

        async def _drain_frames() -> None:
            for pkt, raw in stream.raw_frames():
                mirror.feed(pkt.get("type"), raw)
                await self._combine_packet(writer, pkt)

        try:
            await _drain_frames()  # frames already carried in `initial`
            while True:
                chunk = await reader.read(4096)
                if not chunk:
                    break
                self._combine_last_seen = time.time()
                stream.write(chunk)
                await _drain_frames()
                self._publish()
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Vega Combine: connection error from %s: %s", peer, err)
        finally:
            await mirror.close()
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:  # noqa: BLE001
                pass

    async def _combine_packet(self, writer: asyncio.StreamWriter, pkt: dict) -> None:
        """ACK one decoded Combine packet and ingest its telemetry."""
        ptype = pkt.get("type")
        # Accept login / data / keep-alive (NOT the tracker's own ack frame).
        if ptype in ("login", "data", "keepalive"):
            try:
                writer.write(combine.encode_ack(pkt["seq"]))
                await writer.drain()
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("Vega Combine: ACK write failed: %s", err)
        if ptype == "login":
            imei = (pkt.get("login") or {}).get("id")
            if imei and imei != DEFAULT_IMEI:
                self._wialon_imei = imei
                self._learn(imei=imei)
            return
        if ptype != "data":
            return
        for msg in pkt.get("messages", []):
            try:
                observed = datetime.fromisoformat(msg["time"].replace("Z", "+00:00")).timestamp()
            except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
                observed = None
            for rec in msg.get("records", []):
                pos = rec.get("position")
                if pos:
                    self._ingest_combine_position(pos)
                for p in rec.get("params", []) or []:
                    self._ingest_combine_param(p, observed=observed)

    def _ingest_records(self, parsed: dict) -> bool:
        """Apply the tracker's own records to the state; True if anything was used.

        A record carries a track point and the sensors the tracker attaches to
        it. Replayed history (older than RECORD_FRESH_SEC, or older than a
        record already applied) must not overwrite the current state.
        """
        used = False
        now = time.time()
        # Even a replayed record shows the tracker is talking.
        self._last_answer = now
        if self._poll_ok is False:
            self._note_poll(True)
        for rec in parsed.get("records", []):
            stamp = rec["time"]
            # A stamp from the future (tracker clock not set) must not block
            # every later record, so it is skipped like a stale one.
            if stamp < self._record_time or not -RECORD_FRESH_SEC <= now - stamp <= RECORD_FRESH_SEC:
                continue
            self._record_time = stamp
            used = True
            self._last_data = now
            lat, lon = rec["lat"], rec["lon"]
            # 0/0 is what a tracker without a fix reports; NaN never compares true.
            if (lat or lon) and -90 <= lat <= 90 and -180 <= lon <= 180:
                self._position.update({
                    "latitude": round(lat, 6), "longitude": round(lon, 6),
                    "speed": rec["speed"], "course": rec["course"],
                    "altitude": rec["alt"], "satellites": rec["sats"],
                    "position_time": time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(stamp)),
                })
            for sid, value in rec["sensors"]:
                if sid == SENSOR_HDOP and len(value) == 4:
                    self._position["hdop"] = round(struct.unpack("<f", value)[0], 2)
                elif sid in protocol.SENSOR_DEFS:
                    self._sensor_seen[sid] = now
                    self._ingest_sensor(protocol.decode_sensor(sid, value),
                                        observed=float(stamp), source="records")
        return used

    async def _keepalive_loop(self, session: VegaSession) -> None:
        """Keep a direct session up the way the cloud does.

        Written straight to the socket, not through send_raw: four frames a
        minute would bury everything else in the optional downlink log.
        """
        frame = protocol.build_frame(protocol.CMD_GET_DEV_INF, b"")
        try:
            while True:
                await asyncio.sleep(KEEPALIVE_SEC)
                if session.authenticated:
                    session.writer.write(frame)
                    await session.writer.drain()
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Vega: keep-alive to %s stopped: %s", session.peer, err)

    def _ingest_combine_position(self, pos: dict) -> None:
        mapping = {"lat": "latitude", "lon": "longitude", "speed": "speed",
                   "course": "course", "alt": "altitude", "sats": "satellites", "hdop": "hdop"}
        self._last_data = time.time()
        for src, dst in mapping.items():
            val = pos.get(src)
            if val is not None:
                self._position[dst] = val

    def _ingest_combine_param(self, p: dict, *, observed: float | None = None) -> None:
        sid = p.get("id")
        sdef = protocol.SENSOR_DEFS.get(sid)
        if sdef is None:
            return
        value = p.get("text") if sdef.get("type") == "string" else p.get("value")
        if value is None:
            return
        # Delivered by the push, so the "missing" poll mode need not ask for it.
        # Replayed history does not count: it says nothing about what arrives now.
        now = time.time()
        if observed is None or abs(now - observed) <= RECORD_FRESH_SEC:
            self._sensor_seen[sid] = now
        if sdef["name"] in HV_INPUTS:
            self._ingest_sensor({"name": sdef["name"], "value": value},
                                observed=observed, source="combine")
            return
        stype = sdef.get("type")
        if stype == "bool":
            value = bool(value)
        elif stype == "int":
            try:
                value = protocol.map_enum(sid, int(value))
            except (TypeError, ValueError):
                return
        elif stype == "float":
            try:
                value = float(value)
            except (TypeError, ValueError):
                return
        # One ingest path (applies SENSOR_KEY_MAP + the central_lock inversion).
        self._ingest_sensor({"name": sdef["name"], "value": value})

    # --- optional downlink (HA -> tracker) packet log ------------------------

    def _ha_downlink(self, frame: bytes) -> None:
        """Sink for HA-originated frames (inject/direct sessions)."""
        self._log_downlink("ha", frame, None)

    def _log_downlink(self, origin: str, data: bytes, peer) -> None:
        """Fire a vega_downlink event for one frame sent to the tracker.

        origin: 'ha' (our inject/direct frames) or 'proxy' (cloud frames relayed
        through us). No-op unless log_downlink is enabled. The Recorder persists
        the event and keeps it for its global purge_keep_days.
        """
        if not self.log_downlink or not data:
            return
        try:
            self.hass.bus.async_fire(DOWNLINK_EVENT, {
                "origin": origin,
                "imei": self.imei,
                "cmd": data[2] if len(data) >= 3 else None,
                "length": len(data),
                "hex": data.hex(),
                "peer": str(peer) if peer else None,
            })
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Vega downlink log failed: %s", err)

    # --- Vega binary ---------------------------------------------------------

    async def _handle_vega(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, initial: bytes) -> None:
        session = VegaSession(writer)
        session.downlink_cb = self._ha_downlink  # log HA frames to the tracker (direct)
        peer = session.peer
        self._vega_sessions[peer] = session
        _LOGGER.info("Vega binary session from %s", peer)
        first = None
        try:
            await session.send_raw(protocol.build_auth_frame(self._auth_pin))
            # Behind a mobile whitelist only the first packet of a session gets through. A waiting
            # command goes right behind AUTH without waiting for its answer; otherwise one sensor
            # query does. The IMEI query comes last and only while the IMEI is unknown.
            first = self._queue_send(session)
            if first is None and self.command_queue and self.poll_mode != POLL_MODE_OFF:
                sid = min(protocol.SENSOR_DEFS, key=lambda s: max(self._sensor_seen.get(s, 0.0),
                                                                  self._first_asked.get(s, 0.0)))
                self._first_asked[sid] = time.time()
                await session.send_raw(protocol.build_query_sensor_frame(session.get_next_req_id(), sid, 0))
            if not self.imei or self.imei == DEFAULT_IMEI:
                await session.send_raw(protocol.build_frame(protocol.CMD_GET_DEV_INF, b""))
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Vega: error sending auth to %s: %s", peer, err)
        if self._queued is not None:
            self._start_delivery(session, first)

        keepalive = asyncio.get_running_loop().create_task(self._keepalive_loop(session))
        buf = bytearray(initial)
        try:
            while True:
                chunk = await reader.read(2048)
                if not chunk:
                    break
                session.last_seen = time.time()
                buf.extend(chunk)
                for cmd, payload in protocol.iter_frames(buf):
                    await self._process_vega_frame(session, cmd, payload)
                self._publish()
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Vega: connection error from %s: %s", peer, err)
        finally:
            keepalive.cancel()
            self._vega_sessions.pop(peer, None)
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:  # noqa: BLE001
                pass

    async def _process_vega_frame(self, session: VegaSession, cmd: int, payload: bytes) -> None:
        if cmd == protocol.CMD_AUTORIZATION:
            await session.send_raw(protocol.build_auth_ack_frame(True))
            session.authenticated = True
            session.auth_ok.set()
        elif cmd == protocol.CMD_AUTORIZATION_ANS:
            status = payload[0] if payload else 0
            if status == 0x01:
                session.authenticated = True
                session.auth_ok.set()
                _LOGGER.info("Vega: tracker %s authorized", session.peer)
            elif not session.retried_pin:
                session.retried_pin = True
                await session.send_raw(protocol.build_auth_frame(self.pin2))
            else:
                _LOGGER.warning("Vega: tracker %s auth rejected with both PINs", session.peer)
        elif cmd == protocol.CMD_COMMAND_ANS:
            parsed = protocol.parse_command_ans(payload)
            if parsed is None:
                return
            fut = session.pending_requests.get(parsed["req_id"])
            if fut is not None and not fut.done():
                fut.set_result(parsed)
            if "sensor" in parsed:
                self._ingest_sensor(parsed["sensor"])
        elif cmd == protocol.CMD_RECORDS:
            # The tracker's own records. Acknowledge like the cloud does, or the
            # tracker keeps them queued for this server and sends them again.
            parsed = protocol.parse_records(payload)
            if parsed is None:
                _LOGGER.debug("Vega: unparsed records frame from %s (%d bytes)", session.peer, len(payload))
                return
            session.writer.write(protocol.build_records_ack_frame(parsed["seq"]))
            await session.writer.drain()
            self._ingest_records(parsed)
        elif cmd == protocol.CMD_COMMAND:
            # Unsolicited telemetry/command frame from the tracker: ACK it.
            if len(payload) >= 4:
                req_id = struct.unpack("<I", payload[:4])[0]
                ans = struct.pack("<IBB", req_id, 0x00, 0)
                await session.send_raw(protocol.build_frame(protocol.CMD_COMMAND_ANS, ans))
        elif cmd == protocol.CMD_GET_DEV_INF_ANS:
            imei = protocol.parse_imei(payload)
            if imei:
                self._learn(imei=imei)
        elif cmd == protocol.CMD_GET_FILE:
            if len(payload) >= 4:
                req_id = struct.unpack("<I", payload[:4])[0]
                ans = struct.pack("<IB", req_id, 0x01)
                await session.send_raw(protocol.build_frame(protocol.CMD_GET_FILE_ANS, ans))

    # --- queued direct command (see command_queue.py) ------------------------

    def _queued_path(self) -> str:
        return self.hass.config.path("vega", f"queued_command_{self.imei}.json")

    def _load_queued(self) -> None:
        try:
            with open(self._queued_path(), encoding="utf-8") as f:
                self._queued = command_queue.QueuedCommand.from_dict(json.load(f))
        except FileNotFoundError:
            return
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Vega: saved queued command is unusable, dropped: %s", err)
            return
        _LOGGER.info("Vega: «%s» still waits for the tracker (step %d of %d)",
                     self._queued.title, self._queued.idx + 1, len(self._queued.steps))
        self._arm_expiry()

    async def _save_queued(self) -> None:
        path = self._queued_path()
        data = self._queued.to_dict() if self._queued is not None else None

        def write():
            if data is None:
                if os.path.exists(path):
                    os.remove(path)
                return
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path + ".tmp", "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False)
            os.replace(path + ".tmp", path)

        try:
            await self.hass.async_add_executor_job(write)
        except OSError as err:
            _LOGGER.warning("Vega: could not save the queued command: %s", err)

    async def _replace_queued(self, plan, error: str | None) -> None:
        """End the current plan (error None = delivered) and keep `plan` (a rollback or None)."""
        if error:
            _LOGGER.warning("Vega: %s", error)
        result = self._queue_result
        if result is not None and not result.done():
            result.set_result(error)
        self._queue_result = None
        self._queued = plan
        self._arm_expiry()
        await self._save_queued()
        self._publish()

    def _arm_expiry(self) -> None:
        """The deadline is kept by a timer, not only at the next connection."""
        if self._queue_expiry is not None:
            self._queue_expiry.cancel()
            self._queue_expiry = None
        plan = self._queued
        if plan is None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._queue_expiry = loop.call_later(max(0.0, plan.deadline - time.time()),
                                             lambda: loop.create_task(self._expire_queued(plan)))

    async def _expire_queued(self, plan) -> None:
        if self._queued is not plan or plan.done:
            return
        if self._queue_task is not None:
            self._queue_task.cancel()
        await self._replace_queued(plan.give_up(), f"Команда «{plan.title}» не доставлена в срок "
                                   f"(шаг {plan.idx + 1} из {len(plan.steps)})")
        self._resume_delivery()

    def _resume_delivery(self) -> None:
        session = self._active_vega_session()
        if self._queued is not None and session is not None:
            self._start_delivery(session)

    async def async_cancel_queued(self) -> None:
        """The owner cancels the waiting command; a raised 1341 is still lowered."""
        plan = self._queued
        if plan is None or plan.done:
            raise CommandError("Команд в очереди нет")
        if self._queue_task is not None:
            self._queue_task.cancel()
        await self._replace_queued(plan.give_up(), f"Команда «{plan.title}» отменена")
        self._resume_delivery()

    async def _drop_rollback(self, title: str) -> None:
        """A command wrote 1341 past the queue: a late rollback must not switch that start off."""
        plan = self._queued
        if plan is None or not plan.rollback or plan.done:
            return
        if self._queue_task is not None:
            self._queue_task.cancel()
        _LOGGER.info("Vega: rollback of «%s» dropped: «%s» wrote 1341", plan.title, title)
        await self._replace_queued(None, None)

    def _queue_refusal(self, plan) -> str | None:
        """Why the due step must not go out; checked before every step, not only at the press."""
        if plan.unknown:
            return (f"Команда «{plan.title}»: неизвестно, запустил ли трекер скрипт (ответ не пришёл). "
                    f"Повторно не отправляю: скрипт сработал бы дважды")
        if plan.idx == 0 and not plan.rollback and self._sensors.get("ignition"):
            # Only before the plan starts: 1341 = 1 itself switches the ignition on, and a rollback must go out.
            return f"Команда «{plan.title}» не отправлена: зажигание включено"
        return None

    def _queue_send(self, session) -> asyncio.Future | None:
        """Write the due step of the waiting command; the future gets its answer."""
        plan = self._queued
        now = time.time()
        if (plan is None or plan.done or not self.direct_control
                or now < plan.not_before or now >= plan.deadline or self._queue_refusal(plan)):
            return None
        fut = session.pending_requests.get(plan.req)
        if fut is None or fut.done():
            fut = asyncio.get_running_loop().create_future()
            session.pending_requests[plan.req] = fut
        frame = plan.frame()
        if session.downlink_cb is not None:
            session.downlink_cb(frame)
        session.writer.write(frame)
        plan.mark_sent()  # behind AUTH it may run even if the AUTH answer never reaches us
        _LOGGER.info("Vega: «%s» step %d of %d sent to %s (req %d)",
                     plan.title, plan.idx + 1, len(plan.steps), session.peer, plan.req)
        return fut

    def _start_delivery(self, session, fut: asyncio.Future | None = None) -> None:
        if self._queue_task is not None:
            self._queue_task.cancel()  # the older session is stalled or gone
        self._queue_task = asyncio.get_running_loop().create_task(self._run_queued(session, fut))

    async def _run_queued(self, session, fut: asyncio.Future | None = None) -> None:
        """Deliver what this session can; the rest waits for the next connection."""
        try:
            while (plan := self._queued) is not None:
                if time.time() >= plan.deadline:
                    _LOGGER.warning("Vega: «%s» not delivered in time (step %d of %d), dropped",
                                    plan.title, plan.idx + 1, len(plan.steps))
                    await self._replace_queued(plan.give_up(), f"Команда «{plan.title}» не доставлена в срок")
                    fut = None
                    continue
                if time.time() < plan.not_before:
                    await asyncio.sleep(plan.not_before - time.time())
                    continue
                refusal = self._queue_refusal(plan)
                if refusal:
                    await self._replace_queued(plan.give_up(), refusal)
                    fut = None
                    continue
                if fut is None:
                    fut = self._queue_send(session)
                if fut is None:
                    return
                if plan.sent:
                    await self._save_queued()  # a step that may have run is never sent blind again
                answer = await self._await_step(session, plan, fut)
                fut = None
                if self._queued is not plan:  # replaced by a newer press meanwhile
                    continue
                if answer is None:
                    if plan.unknown:
                        continue  # the script may have run: the plan fails now, not at the next connection
                    _LOGGER.info("Vega: no answer to «%s» step %d of %d, waiting for the next connection",
                                 plan.title, plan.idx + 1, len(plan.steps))
                    return
                if not plan.accepted(answer):
                    await self._replace_queued(plan.give_up(), f"Команда «{plan.title}»: трекер отклонил шаг "
                                               f"{plan.idx + 1}: {answer.get('subcmd')} {answer.get('result_code')}")
                    continue
                plan.advance()
                if plan.done:
                    _LOGGER.info("Vega: «%s» delivered", plan.title)
                    await self._replace_queued(None, None)
                else:
                    await self._save_queued()
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Vega: queued command delivery on %s stopped: %s", session.peer, err)

    async def _await_step(self, session, plan, fut: asyncio.Future) -> dict | None:
        req = plan.req
        try:
            if not session.authenticated and not fut.done():
                try:
                    await asyncio.wait_for(session.auth_ok.wait(), QUEUE_REPLY_SEC * 2)
                except asyncio.TimeoutError:
                    return None
                if not fut.done() and not plan.is_script:
                    # A write from the first packet may have been dropped: send it again. Writing the
                    # same level of 1341 twice changes nothing. A script is never sent twice.
                    self._queue_send(session)
            for attempt in range(1 if plan.is_script else QUEUE_TRIES):
                if attempt:
                    self._queue_send(session)
                try:
                    return await asyncio.wait_for(asyncio.shield(fut), QUEUE_REPLY_SEC)
                except asyncio.TimeoutError:
                    continue
            return None
        finally:
            session.pending_requests.pop(req, None)

    async def _queue_command(self, action: str, title: str, steps: list[list]) -> dict:
        """Direct mode: keep the command until the tracker takes it, up to QUEUE_TTL_SEC."""
        old = self._queued
        if old is not None and old.idx > 0 and time.time() < old.deadline:
            raise CommandError(f"Команда «{title}»: предыдущая команда «{old.title}» ещё доставляется")
        # A pending rollback is replaced safely: every queued plan starts with 1341 = 0.
        if self._queue_result is not None and not self._queue_result.done():
            self._queue_result.set_result(f"Команда «{old.title}» заменена командой «{title}»")
        if self._queue_task is not None:
            self._queue_task.cancel()
        self._queued = command_queue.QueuedCommand(action, title, steps, after=old.seq if old else None)
        self._queue_result = result = asyncio.get_running_loop().create_future()
        self._arm_expiry()
        await self._save_queued()
        self._publish()
        session = self._active_vega_session()
        if session is not None:
            self._start_delivery(session)
        try:
            error = await asyncio.wait_for(asyncio.shield(result), QUEUE_WAIT_SEC)
        except asyncio.TimeoutError:
            _LOGGER.info("Vega: «%s» waits for the tracker, up to %d min", title, command_queue.QUEUE_TTL_SEC // 60)
            return {"success": True, "queued": True}
        if error:
            raise CommandError(error)
        return {"success": True, "action": action}

    async def _check_direct_script(self, session, action: str, slot: int, title: str) -> None:
        """Only a reference script is started. A stalled session does not answer the read,
        then the copy read from the tracker last time decides."""
        script = self._script_raws().get(slot)
        if session is not None:
            try:
                script = await self._read_setting(session, 5502, slot, protocol.CAN_SCRIPT_SIZE)
            except CommandError as err:
                _LOGGER.info("Vega: slot %s not read (%s), checking the saved copy", slot, err)
        if script not in protocol.DIRECT_SCRIPT_REFERENCES[action]:
            raise CommandError(f"Команда «{title}» недоступна: скрипт слота {slot} в трекере изменился, прочитайте настройки из трекера")

    # --- proxy / onboarding (MITM relay + learn PIN/IMEI) --------------------

    async def _proxy_degrade(self, reader, writer, initial: bytes, peer, reason: str) -> None:
        """Handle a tracker connection when the cloud upstream is unavailable.

        With direct control on we terminate locally (the tracker is served with
        the known PIN, telemetry + commands keep working; only the Evolute relay
        pauses until the upstream recovers). Otherwise we hold the connection a
        few seconds before closing so a fast-reconnecting tracker is throttled
        instead of spinning HA with back-to-back connects.
        """
        if self.direct_control:
            _LOGGER.warning("Vega proxy: upstream %s (%s); serving %s locally (direct control).",
                            self.upstream, reason, peer)
            await self._handle_vega(reader, writer, bytes(initial))
            return
        _LOGGER.warning("Vega proxy: upstream %s (%s); throttling %s for %ss then closing.",
                        self.upstream, reason, peer, UPSTREAM_THROTTLE_SEC)
        try:
            await asyncio.sleep(UPSTREAM_THROTTLE_SEC)
        except asyncio.CancelledError:
            raise
        finally:
            try:
                writer.close()
            except Exception:  # noqa: BLE001
                pass

    async def _handle_vega_proxy(self, reader, writer, initial: bytes) -> None:
        """Transparently relay a Vega connection to the cloud and learn PIN/IMEI.

        The tracker keeps talking to its real server through us; we only observe.
        The per-slot PIN (cloud->tracker CMD_AUTORIZATION) and the IMEI
        (tracker->cloud GET_DEV_INF_ANS) are captured so the user can then flip to
        direct control with a known PIN. Any CMD_COMMAND_ANS seen is also decoded
        so telemetry already appears during onboarding.
        """
        peer = writer.get_extra_info("peername")
        if getattr(self._inject_session, "is_cloud_relay", False):
            # The cloudru relay owns the authenticated S4 session, so the tracker
            # is not connecting here. Taking over would close the relay channel.
            _LOGGER.debug("Vega proxy: cloud relay owns S4, dropping %s", peer)
            writer.close()
            return
        if not self.upstream:
            _LOGGER.warning("Vega proxy: no upstream configured, draining %s", peer)
            try:
                writer.close()
            except Exception:  # noqa: BLE001
                pass
            return
        if time.time() - self._upstream_fail_at < UPSTREAM_BACKOFF_SEC:
            # Upstream is in a known-bad window: don't attempt another 8 s-hanging
            # open that would pile up on every tracker reconnect — degrade now.
            await self._proxy_degrade(reader, writer, initial, peer, "backoff")
            return
        try:
            up_reader, up_writer = await asyncio.wait_for(
                asyncio.open_connection(*self.upstream), timeout=8
            )
        except Exception as err:  # noqa: BLE001
            self._upstream_fail_at = time.time()
            _LOGGER.warning("Vega proxy: upstream %s unreachable: %s", self.upstream, err)
            self._note_upstream(False)
            await self._proxy_degrade(reader, writer, initial, peer, "unreachable")
            return
        self._upstream_fail_at = 0.0  # upstream healthy again
        self._note_upstream(True)
        _LOGGER.info(
            "Vega proxy: relaying %s <-> %s:%s (direct_control=%s)",
            peer, *self.upstream, self.direct_control,
        )
        raw_capture = RawCapture(self.hass)
        if initial:
            await raw_capture.feed("t2c", initial)
            up_writer.write(initial)
            await up_writer.drain()

        # Injection runs in parallel with the relay: HA writes its own frames to
        # the tracker (shared writer, locked) and matches replies in the t2c pipe.
        tracker_lock = asyncio.Lock()
        inject = InjectionSession(writer, tracker_lock)
        inject.downlink_cb = self._ha_downlink  # log HA-injected frames to the tracker
        # A tracker that reconnects (cellular) often leaves its previous TCP
        # half-open and ESTABLISHED on our side, so relays overlap. Close the
        # previous session's tracker connection before taking over. Otherwise the
        # newer relay overwrites self._inject_session and, when IT ends, nulls it
        # while the OLDER relay is still alive — leaving a live-but-unreferenced
        # session so async_send_command sees None and fails "no active Vega session"
        # even though telemetry (older poll loop) keeps flowing.
        prev = self._inject_session
        if prev is not None and prev is not inject:
            try:
                prev.writer.close()
            except Exception:  # noqa: BLE001
                pass
        self._inject_session = inject
        poll_task = self.hass.async_create_background_task(
            self._inject_poll_loop(inject), name="vega_inject_poll"
        )

        async def t2c() -> None:  # tracker -> cloud (relay + capture + resolve inject)
            pbuf = bytearray()
            try:
                while True:
                    chunk = await reader.read(4096)
                    if not chunk:
                        break
                    await raw_capture.feed("t2c", chunk)
                    up_writer.write(chunk)
                    await up_writer.drain()
                    inject.last_seen = time.time()
                    self._wialon_last_seen = time.time()
                    pbuf.extend(chunk)
                    for cmd, payload in protocol.iter_frames(pbuf):
                        self._capture("t2c", cmd, payload, inject)
            except Exception:  # noqa: BLE001
                pass
            finally:
                try:
                    up_writer.close()
                except Exception:  # noqa: BLE001
                    pass

        async def c2t() -> None:  # cloud -> tracker (locked; shares writer with inject)
            pbuf = bytearray()
            try:
                while True:
                    chunk = await up_reader.read(4096)
                    if not chunk:
                        break
                    await raw_capture.feed("c2t", chunk)
                    async with tracker_lock:
                        writer.write(chunk)
                        await writer.drain()
                    self._log_downlink("proxy", chunk, peer)  # cloud -> tracker, relayed
                    pbuf.extend(chunk)
                    for cmd, payload in protocol.iter_frames(pbuf):
                        self._capture("c2t", cmd, payload, inject)
            except Exception:  # noqa: BLE001
                pass
            finally:
                try:
                    writer.close()
                except Exception:  # noqa: BLE001
                    pass

        try:
            await asyncio.gather(t2c(), c2t())
        finally:
            if poll_task:
                poll_task.cancel()
            if self._inject_session is inject:
                self._inject_session = None

    async def _inject_poll_loop(self, inject: "InjectionSession") -> None:
        """Poll sensors by injecting queries into the relayed (cloud-authed) session."""
        try:
            # Wait for cloud authorization before injecting queries
            await asyncio.wait_for(inject.authenticated_event.wait(), timeout=15.0)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            return
        await asyncio.sleep(2.0)

        # If IMEI is still unknown, query device info now that we are authenticated
        if not self.imei or self.imei == DEFAULT_IMEI:
            try:
                async with inject.lock:
                    inject.writer.write(protocol.build_frame(protocol.CMD_GET_DEV_INF, b""))
                    await inject.writer.drain()
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("Vega: query IMEI failed: %s", err)
            await asyncio.sleep(1.0)

        while True:
            try:
                changed = await self._poll_sensors(inject)
                if changed:
                    self._publish()
                await asyncio.sleep(self.poll_interval)
            except asyncio.CancelledError:
                break
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("Vega inject poll error: %s", err)
                await asyncio.sleep(self.poll_interval)

    def _capture(self, direction: str, cmd: int, payload: bytes, inject: "InjectionSession | None" = None) -> None:
        _LOGGER.debug("Vega capture [%s]: cmd=0x%02X len=%d", direction, cmd, len(payload))
        if cmd in FIRMWARE_CMDS:
            # File/firmware frame (either direction) — capture losslessly + notify.
            self._filecap.feed(direction, cmd, payload, self.imei)
        # Log the full bytes of cloud->tracker COMMAND frames so we can see exactly
        # what the Evolute cloud sends for each app action (lock/unlock/etc).
        if direction == "c2t" and cmd == protocol.CMD_COMMAND:
            _LOGGER.debug("Vega capture [c2t] CMD payload=%s", payload.hex())
        if direction == "c2t" and cmd == protocol.CMD_AUTORIZATION:
            pin = protocol.parse_authorization_pin(payload)
            if pin and pin != self.learned_pin:
                self._learn(pin=pin)
        elif direction == "t2c" and cmd == protocol.CMD_AUTORIZATION_ANS:
            status = payload[0] if payload else 0
            if status == 0x01 and inject is not None:
                _LOGGER.info("Vega: cloud authentication confirmed, starting telemetry polling")
                inject.authenticated_event.set()
        elif direction == "t2c" and cmd == protocol.CMD_GET_DEV_INF_ANS:
            imei = protocol.parse_imei(payload)
            if imei:
                self._learn(imei=imei)
        elif direction == "t2c" and cmd == protocol.CMD_RECORDS:
            # Relayed session: the cloud acknowledges, HA only reads the data.
            parsed = protocol.parse_records(payload)
            if parsed is not None and self._ingest_records(parsed):
                self._publish()
        elif cmd == protocol.CMD_COMMAND_ANS:
            parsed = protocol.parse_command_ans(payload)
            if not parsed:
                return
            # resolve an injected request if this reply is one of ours
            if inject is not None:
                fut = inject.pending_requests.get(parsed["req_id"])
                if fut is not None and not fut.done():
                    fut.set_result(parsed)
            if "sensor" in parsed:
                self._ingest_sensor(parsed["sensor"])
                self._publish()

    def _learn(self, pin: str | None = None, imei: str | None = None) -> None:
        changed = {}
        if pin and pin != self.learned_pin:
            self.learned_pin = pin
            changed["learned_pin"] = pin
            _LOGGER.info("Vega proxy: learned PIN for this slot")
        if imei and imei != self.learned_imei and imei != DEFAULT_IMEI:
            self._wialon_imei = imei
            self.imei = imei
            self.learned_imei = imei
            changed["learned_imei"] = imei
            changed["imei"] = imei
            _LOGGER.info("Vega: learned tracker IMEI: %s", imei)
            self.load_scripts()
        if changed and self._persist_cb is not None:
            try:
                self._persist_cb(changed)
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("Vega: persist learned data failed: %s", err)
        self._publish()

    # --- Wialon IPS (telemetry/position only, no Traccar) --------------------

    async def _handle_wialon(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, initial: bytes) -> None:
        peer = writer.get_extra_info("peername")
        _LOGGER.info("Wialon IPS session from %s", peer)
        buf = bytearray(initial)
        try:
            while True:
                chunk = await reader.read(2048)
                if not chunk:
                    break
                self._wialon_last_seen = time.time()
                buf.extend(chunk)
                while b"\n" in buf:
                    idx = buf.find(b"\n")
                    line_bytes = bytes(buf[: idx + 1])
                    del buf[: idx + 1]
                    line = line_bytes.decode("utf-8", errors="replace").strip()
                    if line:
                        await self._process_wialon_line(writer, line)
                self._publish()
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Wialon: connection error from %s: %s", peer, err)
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:  # noqa: BLE001
                pass

    async def _process_wialon_line(self, writer: asyncio.StreamWriter, line: str) -> None:
        async def _send(data: bytes) -> None:
            writer.write(data)
            await writer.drain()

        if line.startswith("#L#"):
            payload = line[3:].rstrip("#")
            parts = payload.split(";")
            if len(parts) >= 2 and parts[0] in ("2.0", "1.1"):
                self._wialon_imei = parts[1]
            else:
                self._wialon_imei = parts[0] if parts else ""
            await _send(b"#AL#1\r\n")
            if self._wialon_imei and self._wialon_imei != DEFAULT_IMEI:
                self._learn(imei=self._wialon_imei)
            return
        if line.startswith("#P#"):
            await _send(b"#AP#\r\n")
            return

        if line.startswith("#D#") or line.startswith("#SD#") or line.startswith("#B#"):
            parsed = protocol.parse_wialon_data(line)
            if parsed:
                self._last_data = time.time()
                params = parsed.pop("params", None)
                for key, value in parsed.items():
                    if value is not None:
                        self._position[key] = value
                if isinstance(params, dict):
                    self._position.setdefault("_params", {}).update(params)
            if line.startswith("#D#"):
                await _send(b"#AD#1\r\n")
            elif line.startswith("#SD#"):
                await _send(b"#AD#1\r\n")
            else:
                cnt = max(1, line.count("|"))
                await _send(f"#AB#{cnt}\r\n".encode("ascii"))

    # --- poll loop + command path -------------------------------------------

    async def _poll_loop(self) -> None:
        await asyncio.sleep(1.0)
        while True:
            try:
                session = self._active_vega_session()
                if session is not None:
                    changed = await self._poll_sensors(session)
                    if self.direct_control:
                        await self._remote_state_watchdog(session)
                    if changed:
                        self._publish()
                await asyncio.sleep(self.poll_interval)
            except asyncio.CancelledError:
                raise
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("Vega poll loop error: %s", err)
                await asyncio.sleep(self.poll_interval)

    async def _remote_state_watchdog(self, session: VegaSession) -> None:
        """Clear the output that holds Remote when a Remote session ends by timer.

        This is a *write* to the vehicle, so it only runs when commands are
        enabled by the owner. 3 -> not-3 means the car left Remote on its own.
        Which output to clear is read from this tracker's scenarios. Where no
        scenario holds one (the i-Space 2025 profiles), or the scenarios have
        not been read, nothing is asked and nothing is written.
        """
        hold = protocol.remote_hold_setting(self._command_scenarios)
        if hold is None:
            self._last_remote_state = None
            return
        sensor = await session.query_sensor(protocol.REMOTE_STATE_SENSOR, 0)
        cur = sensor.get("value") if sensor else None
        prev = self._last_remote_state
        self._last_remote_state = cur
        if prev == 3 and cur is not None and cur != 3:
            _LOGGER.info("Vega: Remote session ended (%s -> %s), clearing output %s", prev, cur, hold)
            await session.set_setting(hold, 0, bytes([0]))

    async def async_poll_once(self) -> None:
        """One-shot sensor poll (used for a quick post-command confirmation)."""
        session = self._inject_session or self._active_vega_session()
        if session is None:
            return
        changed = False
        for sid in protocol.SENSOR_DEFS:
            try:
                sensor = await session.query_sensor(sid, 0)
            except Exception:  # noqa: BLE001
                sensor = None
            if sensor is not None:
                self._ingest_sensor(sensor)
                changed = True
        if changed:
            self._publish()

    # --- Passive HV battery profile: preview / back up / write -------------

    def _hv_session(self):
        session = self._inject_session or self._active_vega_session()
        if session is None:
            raise CommandError("Для настройки ВВБ нужно соединение Vega Binary. "
                               "Приём Combine доступен только для телеметрии")
        event = getattr(session, "authenticated_event", None)
        if not session.authenticated or (event is not None and not event.is_set()):
            raise CommandError("Дождитесь авторизации соединения Vega Binary")
        if not self.imei or self.imei == DEFAULT_IMEI:
            raise CommandError("Дождитесь определения IMEI трекера")
        return session

    def _hv_status(self, phase: str, message: str, **extra) -> None:
        self.hv_setup = {"phase": phase, "message": message, **extra}
        self._publish()

    async def _hv_snapshot(self, session) -> dict[str, bytes]:
        snapshot = {}
        for count, (setting, sub, size) in enumerate(hv_profile.READS, 1):
            if session is not self._hv_session():
                raise CommandError("Соединение трекера изменилось; повторите проверку")
            snapshot[f"{setting}/{sub}"] = await self._read_setting(session, setting, sub, size)
            if session is not self._hv_session():
                raise CommandError("Соединение трекера изменилось; повторите проверку")
            if count % 8 == 0 or count == len(hv_profile.READS):
                self._hv_status("reading", "Читаю настройки трекера…",
                                progress=count, total=len(hv_profile.READS))
        return snapshot

    async def async_prepare_hv_battery(self, profile: str) -> dict:
        """Read every CAN/ISO-TP slot and retain an opaque, device-bound plan."""
        if profile not in hv_profile.PROFILES:
            raise CommandError("Неизвестный профиль автомобиля")
        async with self._scripts_lock:
            self._hv_plan = None
            self._hv_status("reading", "Проверяю возможность настройки ВВБ…")
            try:
                session = self._hv_session()
                imei = self.imei
                plan = hv_profile.prepare(await self._hv_snapshot(session), profile)
                if imei != self.imei:
                    raise CommandError("IMEI изменился; повторите проверку")
                token = secrets.token_hex(16)
                self._hv_plan = {"id": token, "imei": imei, "plan": plan,
                                 "expires": time.monotonic() + 900}
                summary = plan.summary()
                self._hv_status("configured" if not plan.changes else "ready",
                                "Измерение мощности ВВБ уже настроено" if not plan.changes
                                else "Настройки прочитаны. Можно настроить измерение мощности ВВБ",
                                **summary)
                return {"plan_id": token, **summary}
            except (ValueError, CommandError, OSError, asyncio.TimeoutError) as err:
                self._hv_status("error", str(err))
                raise CommandError(str(err)) from err
            except asyncio.CancelledError:
                self._hv_status("error", "Проверка прервана; прочитайте настройки заново")
                raise

    async def _hv_audit(self, record: dict) -> None:
        path = self.hass.config.path("vega", f"hv_battery_backups_{self.imei}.jsonl")
        record = {"time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), **record}

        def write():
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "a", encoding="utf-8") as stream:
                stream.write(json.dumps(record, ensure_ascii=False) + "\n")
                stream.flush()
                os.fsync(stream.fileno())

        await self.hass.async_add_executor_job(write)

    async def async_configure_hv_battery(self, plan_id: str) -> dict:
        """Recheck, back up and apply once. Never overwrite a conflicting slot."""
        async with self._scripts_lock:
            saved = self._hv_plan
            if (not saved or saved["id"] != plan_id or saved["imei"] != self.imei
                    or time.monotonic() >= saved["expires"]):
                raise CommandError("План настройки устарел; проверьте трекер заново")
            # A plan is single-use, including after an uncertain/partial write.
            self._hv_plan = None
            plan = saved["plan"]
            confirmed, attempted = [], None
            try:
                if not self.direct_control:
                    raise CommandError("Для записи настроек включите Direct Control на странице устройства")
                session = self._hv_session()
                current = await self._hv_snapshot(session)
                if current != plan.originals:
                    raise CommandError("Настройки изменились после проверки; прочитайте их заново")
                if self.imei != saved["imei"]:
                    raise CommandError("IMEI изменился; повторите проверку")
                # Rebuild from readback as well as comparing the whole snapshot.
                hv_profile.prepare(current, plan.profile)
                if plan.changes:
                    await self._hv_audit({"phase": "backup", "plan_id": plan_id,
                        "profile": plan.profile,
                        "snapshot": {k: v.hex() for k, v in current.items()},
                        "changes": {k: {"before": current[k].hex(), "after": v.hex()}
                                    for k, v in plan.changes.items()}})
                for key, desired in plan.changes.items():
                    if not self.direct_control:
                        raise CommandError("Direct Control выключен; дальнейшая запись отменена")
                    if session is not self._hv_session() or self.imei != saved["imei"]:
                        raise CommandError("Трекер переподключился; повторите проверку")
                    setting, sub = map(int, key.split("/"))
                    before = await self._read_setting(session, setting, sub, len(desired))
                    if before != current[key]:
                        raise CommandError(f"{key}: настройка изменилась перед записью")
                    await self._hv_audit({"phase": "write_intent", "plan_id": plan_id, "key": key})
                    if not self.direct_control or session is not self._hv_session() or self.imei != saved["imei"]:
                        raise CommandError("Условия записи изменились; повторите проверку")
                    self._hv_status("writing", "Сохраняю настройки ВВБ…",
                                    progress=len(confirmed), total=len(plan.changes))
                    attempted = key
                    try:
                        await session.set_setting(setting, sub, desired)
                    except (OSError, asyncio.TimeoutError):
                        pass  # Lost ACK: read back; never repeat the write.
                    actual = None
                    for attempt in range(3):
                        try:
                            actual = await self._read_setting(session, setting, sub, len(desired))
                            if actual == desired:
                                break
                        except (CommandError, OSError, asyncio.TimeoutError):
                            actual = None
                        if attempt < 2:
                            await asyncio.sleep(0.3)
                    if actual != desired:
                        raise CommandError(f"{key}: запись не подтверждена обратным чтением")
                    confirmed.append(key)
                    attempted = None
                    await self._hv_audit({"phase": "verified", "plan_id": plan_id, "key": key})
                summary = {**plan.summary(), "configured": True, "change_count": 0}
                self._hv_status("configured", "Измерение мощности ВВБ настроено. Ожидаю свежие показания",
                                **summary)
                return {"verified": True, "unchanged": not confirmed, "written": confirmed, **summary}
            except (ValueError, CommandError, OSError, asyncio.TimeoutError) as err:
                detail = f"{err}. Подтверждённые записи: {', '.join(confirmed) or 'нет'}."
                if attempted:
                    detail += f" Возможна неподтверждённая запись {attempted}."
                detail += " Проверьте настройки заново перед повторной записью."
                self._hv_status("error", detail, written=confirmed, uncertain=attempted)
                raise CommandError(detail) from err
            except asyncio.CancelledError:
                self._hv_status("error", "Настройка прервана; проверьте трекер заново",
                                written=confirmed, uncertain=attempted)
                raise

    # --- climate form gate: tested vehicle profile ---------------------------
    def _climate_profile_path(self) -> str:
        return self.hass.config.path("vega", f"climate_profile_{self.imei}.json")

    def _load_climate_profile(self) -> None:
        state = {"verified": False, "verified_on": climate_profile.VERIFIED_ON}
        try:
            with open(self._climate_profile_path(), encoding="utf-8") as stream:
                saved = json.load(stream)
            if (saved.get("profile") == climate_profile.PROFILE and saved.get("imei") == self.imei
                    and saved.get("firmware") == climate_profile.VERIFIED_FIRMWARE):
                state.update(verified=True, profile=saved["profile"],
                             profile_name=climate_profile.PROFILE_NAME,
                             checked_at=saved.get("checked_at"))
        except (OSError, ValueError, AttributeError):
            pass
        self.climate_profile = state

    def _climate_status(self, phase: str, message: str, **extra) -> None:
        self.climate_check = {"phase": phase, "message": message, **extra}
        self._publish()

    async def async_check_climate_profile(self, profile: str) -> dict:
        """Read all CAN decoders and unlock the climate form only on a match.

        Read-only for the tracker. A failed check also locks a form that an
        earlier check had unlocked.
        """
        async with self._scripts_lock:
            self._climate_status("reading", "Проверяю совместимость автомобиля…")
            path = self._climate_profile_path()
            try:
                session = self._hv_session()
                imei = self.imei
                # The firmware is read live: a cached value may predate an update.
                sensor = await session.query_sensor(climate_profile.FIRMWARE_SENSOR, 0)
                firmware = None
                if sensor and sensor.get("id") == climate_profile.FIRMWARE_SENSOR:
                    try:
                        firmware = bytes.fromhex(sensor["raw_hex"]).split(b"\0", 1)[0].decode("latin1")
                    except (KeyError, TypeError, ValueError):
                        firmware = None
                climate_profile.check_firmware(profile, firmware)  # before the long scan
                snapshot = {}
                reads = climate_profile.FINGERPRINT_READS
                for count, (setting, sub, size) in enumerate(reads, 1):
                    if session is not self._hv_session():
                        raise CommandError("Соединение трекера изменилось; повторите проверку")
                    snapshot[f"{setting}/{sub}"] = await self._read_setting(session, setting, sub, size)
                    if count % 8 == 0 or count == len(reads):
                        self._climate_status("reading", "Читаю настройки трекера…",
                                             progress=count, total=len(reads))
                result = climate_profile.verify_vehicle(snapshot, profile, firmware)
                if imei != self.imei:
                    raise CommandError("IMEI изменился; повторите проверку")
                record = {"profile": result["profile"], "imei": imei, "firmware": result["firmware"],
                          "checked_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}

                def write():
                    os.makedirs(os.path.dirname(path), exist_ok=True)
                    with open(path + ".tmp", "w", encoding="utf-8") as stream:
                        json.dump(record, stream)
                    os.replace(path + ".tmp", path)

                await self.hass.async_add_executor_job(write)
                self._load_climate_profile()
                self._climate_status("verified", "Профиль подтверждён. Форма климата доступна")
                return {"verified": True, **self.climate_profile}
            except (ValueError, CommandError, OSError, asyncio.TimeoutError) as err:
                def lock():
                    if os.path.exists(path):
                        os.replace(path, path + ".rejected")

                try:
                    await self.hass.async_add_executor_job(lock)
                except OSError:
                    pass
                self.climate_profile = {"verified": False, "verified_on": climate_profile.VERIFIED_ON}
                self._climate_status("error", str(err))
                raise CommandError(str(err)) from err
            except asyncio.CancelledError:
                self._climate_status("error", "Проверка прервана; повторите её")
                raise

    # --- CAN scripts (Setting 5502 slots): read / view / write ---------------

    def slot_name(self, slot: int) -> str | None:
        return self._slot_names.get(slot)

    @property
    def profile_read(self) -> dict:
        return self._profile_read

    @property
    def tracker_info(self) -> dict:
        return self._tracker_info

    def _tracker_info_path(self) -> str:
        return self.hass.config.path("vega", f"tracker_info_{self.imei}.json")

    async def _read_tracker_info(self, session) -> None:
        """CAN profile name (5499) and MCU firmware (sensor 2): two reads, shown in the editor.

        Buttons and the editor do not depend on them, so a failed read only leaves them unknown.
        """
        info = {}
        for key, number in (("can_profile", profile_backup.PROFILE_NAME), ("firmware", 2)):
            try:
                sensor = await session.query_sensor(number, 0)
                if sensor and sensor.get("id") == number:
                    info[key] = bytes.fromhex(sensor["raw_hex"]).split(b"\0", 1)[0].decode("latin1").strip()
            except (CommandError, OSError, RuntimeError, asyncio.TimeoutError, KeyError, TypeError, ValueError) as err:
                _LOGGER.debug("Vega: %s not read: %s", key, err)
        if not info:
            return
        info["read_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        self._tracker_info = info
        path = self._tracker_info_path()

        def write():
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path + ".tmp", "w", encoding="utf-8") as stream:
                json.dump(info, stream, ensure_ascii=False)
            os.replace(path + ".tmp", path)

        try:
            await self.hass.async_add_executor_job(write)
        except OSError as err:
            _LOGGER.debug("Vega: persist tracker info failed: %s", err)

    @property
    def can_scripts(self) -> list[dict]:
        return self._can_scripts

    @property
    def scenarios(self) -> list[dict]:
        return self._scenarios

    @property
    def command_bindings(self) -> dict:
        return protocol.command_script_bindings(self._scenarios if self._scenario_read_at else [])

    @property
    def optional_commands_known(self) -> bool:
        """The scenarios and all eight slots are read (or restored from disk): whether the
        tracker has a button of protocol.OPTIONAL_SLOTS can be told."""
        return bool(self._command_scenarios) and len(self._script_raws()) == protocol.CAN_SCRIPT_COUNT

    @property
    def command_resolution(self) -> dict:
        """What each button will write, from the saved scenarios; the editor's bindings need a fresh read."""
        return protocol.resolve_commands(self._command_scenarios, self._script_raws())

    def _script_raws(self) -> dict[int, bytes]:
        """The scripts as last read from the tracker, for the direct start of a climate script."""
        raws = {}
        for script in self._can_scripts:
            try:
                raws[script["slot"]] = bytes.fromhex(script["raw"])
            except (KeyError, TypeError, ValueError):
                continue
        return raws

    @property
    def scenario_read_at(self) -> str | None:
        return self._scenario_read_at

    def command_slot(self, action: str) -> int | None:
        binding = self.command_bindings.get(action, {})
        if binding.get("status") == "single":
            return binding["slots"][0]
        direct = self.command_resolution.get(action, {})
        if direct.get("source") in ("direct", "custom") and "slot" in direct:
            return direct["slot"]
        return None

    def _scripts_path(self) -> str:
        return os.path.join(self.hass.config.path("vega"), f"can_scripts_{self.imei}.json")

    def load_scripts(self) -> None:
        """Load the last-saved scripts from disk so labels survive a restart."""
        self._can_scripts = []
        self._slot_names = {}
        self._scenarios = []
        self._scenario_read_at = None
        self._command_scenarios = []
        try:
            with open(self._tracker_info_path(), encoding="utf-8") as f:
                saved = json.load(f)
            self._tracker_info = {key: str(saved[key]) for key in ("can_profile", "firmware", "read_at") if key in saved}
        except (OSError, ValueError, TypeError):
            self._tracker_info = {}
        try:
            with open(self._command_scenarios_path(), encoding="utf-8") as f:
                saved = json.load(f)["scenarios"]
            if len(saved) == protocol.SCENARIO_COUNT:
                self._command_scenarios = [protocol.decode_scenario(bytes.fromhex(raw), index) for index, raw in enumerate(saved)]
        except FileNotFoundError:
            pass
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Vega: saved command scenarios are unusable, read them from the tracker: %s", err)
        self._load_climate_profile()
        try:
            path = self._scripts_path()
            if os.path.exists(path):
                with open(path, encoding="utf-8") as f:
                    cached = json.load(f)
                # The old cache decoded bus/count/delay incorrectly. Rebuild
                # from wire bytes; no cached slot is editable before a live read.
                for item in cached:
                    slot = protocol.validate_script_slot(item["slot"])
                    if item.get("raw"):
                        decoded = protocol.decode_can_script(bytes.fromhex(item["raw"]))
                        decoded.update(slot=slot, editable=False)
                    else:
                        decoded = {"slot": slot, "name": item.get("name", ""),
                                   "frames": [], "repeat": 0, "editable": False,
                                   "summary": "Перечитайте CAN-скрипт из трекера"}
                    self._can_scripts.append(decoded)
                self._slot_names = {
                    int(s["slot"]): s["name"] for s in self._can_scripts if s.get("name")
                }
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Vega: load scripts failed: %s", err)

    async def _persist_scripts(self) -> None:
        path = self._scripts_path()
        data = self._can_scripts

        def _write() -> None:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path + ".tmp", "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            os.replace(path + ".tmp", path)

        try:
            await self.hass.async_add_executor_job(_write)
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Vega: persist scripts failed: %s", err)

    def _script_session(self):
        session = self._inject_session or self._active_vega_session()
        if session is None:
            raise CommandError("Vehicle is offline (no active Vega session)")
        return session

    async def async_read_sensors(self, sensor_ids=sensor_pull.DEFAULT_IDS, timeout=2):
        """Read selected sensors without executing commands or mutating settings."""
        try:
            sensor_pull.validate(sensor_ids, timeout)
        except ValueError as err:
            raise CommandError(str(err)) from err
        async with self._scripts_lock:
            return await sensor_pull.read_sensors(self._script_session(), sensor_ids, timeout)

    @staticmethod
    async def _read_setting(session, setting: int, sub: int, size: int) -> bytes:
        sensor = await session.query_sensor(setting, sub)
        if not sensor or sensor.get("id") != setting:
            raise CommandError(f"Нет корректного ответа на чтение {setting}/{sub}")
        try:
            buf = bytes.fromhex(sensor["raw_hex"])
        except (KeyError, TypeError, ValueError) as err:
            raise CommandError(f"Некорректные данные {setting}/{sub}") from err
        if len(buf) != size:
            raise CommandError(f"{setting}/{sub}: прочитано {len(buf)} байт вместо {size}")
        return buf

    def _store_script(self, slot: int, buf: bytes) -> None:
        dec = protocol.decode_can_script(buf)
        dec.update(slot=slot, read_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
        # Do not offer a lossy edit of a format this encoder cannot reproduce.
        try:
            dec["editable"] = protocol.build_can_script_from_dict(
                {k: dec[k] for k in ("format_version", "name", "repeat", "frame_type", "chain_next", "frames")}
            ) == buf
        except ValueError:
            dec["editable"] = False
        self._can_scripts = sorted(
            [s for s in self._can_scripts if s["slot"] != slot] + [dec], key=lambda s: s["slot"]
        )
        self._slot_names[slot] = dec["name"]

    async def async_set_server_address(self, slot: int, address: str, expected_address: str) -> dict:
        """Change only the address of one slot, guarded by an expected baseline."""
        if not self.direct_control:
            raise CommandError("Direct control disabled")
        if not 1 <= slot <= 4 or not address.isascii() or not 1 <= len(address) <= 31:
            raise CommandError("Invalid server address")
        host, sep, port = address.rpartition(":")
        if not host or not sep or not port.isdigit() or not 1 <= int(port) <= 65535 or any(c.isspace() or ord(c)<33 for c in address):
            raise CommandError("Expected host:port")
        async with self._scripts_lock:
            session = self._script_session()
            raw = await self._read_setting(session, 3001, slot-1, 35)
            current = raw[:32].split(b"\0",1)[0].decode("ascii")
            if current != expected_address:
                raise CommandError("Server baseline changed; read slots again")
            if current == address:
                return {"slot":slot,"address":address,"changed":False}
            encoded = address.encode()
            target = encoded + b"\0" + raw[len(encoded)+1:]
            result = await session.set_setting(3001, slot-1, target)
            if not result.get("success"):
                raise CommandError("Server write not confirmed; read slots before retrying")
            return {"slot":slot,"address":address,"changed":True,"readback_required":True}

    async def async_read_server_slots(self) -> dict:
        """Read Setting 3001 sub0..3 only. Never return server PINs."""
        slots = []
        async with self._scripts_lock:
            session = self._script_session()
            for sub in range(4):
                sensor = await session.query_sensor(3001, sub)
                if not sensor or sensor.get("id") != 3001:
                    raise CommandError(f"Нет ответа на чтение 3001/{sub}")
                raw = bytes.fromhex(sensor["raw_hex"])
                if len(raw) not in (33, 35):
                    raise CommandError(f"Неизвестный формат 3001/{sub}: {len(raw)} байт")
                address = raw[:32].split(b"\0", 1)[0].decode("ascii")
                slots.append({"slot": sub + 1, "address": address,
                              "protocol": raw[-1], "enabled": raw[-1] != 0,
                              "period_raw": int.from_bytes(raw[32:34], "little") if len(raw) == 35 else None})
        return {"slots": slots, "read_at": datetime.now().astimezone().isoformat()}

    async def async_read_can_scripts(self) -> list[dict]:
        """Read scripts and all scenario routes. Never infer routes from slot names."""
        async with self._scripts_lock:
            self._scenarios = []
            self._scenario_read_at = None
            self._publish()
            session = self._script_session()
            scripts = []
            for slot in range(protocol.CAN_SCRIPT_COUNT):
                scripts.append(await self._read_setting(session, 5502, slot, protocol.CAN_SCRIPT_SIZE))
            for slot, buf in enumerate(scripts):
                self._store_script(slot, buf)
            await self._persist_scripts()
            self._publish()
            # Script editing remains usable if the firmware cannot supply 4001.
            # In that case the UI explicitly reports unknown command bindings.
            try:
                scenarios = []
                for index in range(protocol.SCENARIO_COUNT):
                    raw = await self._read_setting(session, 4001, index, 50)
                    scenarios.append(protocol.decode_scenario(raw, index))
                self._scenarios = scenarios
                self._scenario_read_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                await self._persist_scenarios()
            except (CommandError, ValueError, OSError) as err:
                _LOGGER.warning("Vega: scripts read; scenario bindings unavailable: %s", err)
            await self._read_tracker_info(session)
            self._publish()
            return self._can_scripts

    def _command_scenarios_path(self) -> str:
        return self.hass.config.path("vega", f"command_scenarios_{self.imei}.json")

    async def _persist_scenarios(self) -> None:
        path = self.hass.config.path("vega", f"scenarios_{self.imei}.json")
        data = self._scenarios
        # Buttons trust only a complete state confirmed by a read or a verified write. After an
        # uncertain write the bindings are unknown, so buttons stay blocked until the next read.
        # A failed read changes nothing on the tracker, so it leaves the buttons as they were.
        trusted = bool(self._scenario_read_at) and len(data) == protocol.SCENARIO_COUNT
        if trusted:
            self._command_scenarios, self._scenario_write_pending = list(data), False
        elif self._scenario_write_pending:
            self._command_scenarios = []
        commands_path = self._command_scenarios_path()
        commands = None if not trusted and not self._scenario_write_pending else {
            "read_at": self._scenario_read_at if trusted else None,
            "scenarios": [s["raw"] for s in sorted(data, key=lambda s: s["index"])] if trusted else []}

        def write():
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path + ".tmp", "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            os.replace(path + ".tmp", path)
            if commands is not None:
                with open(commands_path + ".tmp", "w", encoding="utf-8") as f:
                    json.dump(commands, f)
                os.replace(commands_path + ".tmp", commands_path)

        try:
            await self.hass.async_add_executor_job(write)
        except OSError as err:
            _LOGGER.warning("Vega: could not cache scenarios: %s", err)

    def _store_config_record(self, key: str, raw: bytes | None) -> None:
        setting, index = map(int, key.split("/"))
        if setting == 5502:
            if raw is not None:
                self._store_script(index, raw)
            else:
                self._can_scripts = [s for s in self._can_scripts if s["slot"] != index]
                self._slot_names.pop(index, None)
            return
        self._scenarios = [s for s in self._scenarios if s["index"] != index]
        if raw is not None:
            try:
                self._scenarios.append(protocol.decode_scenario(raw, index))
                self._scenarios.sort(key=lambda s: s["index"])
            except ValueError:
                self._scenario_read_at = None
        else:
            self._scenario_read_at = None

    @staticmethod
    def _prepare_command_edit(document: dict, expected: dict) -> tuple[dict, dict]:
        """Validate the entire edit before sending any requests to the tracker."""
        if not isinstance(document, dict) or not isinstance(expected, dict):
            raise ValueError("document и expected должны быть объектами")
        protocol._check_fields(document, {"scenarios", "scripts"}, set(), "document")
        originals = {}
        for key, value in expected.items():
            if not isinstance(key, str):
                raise ValueError("Некорректный ключ снимка")
            parts = key.split("/")
            if len(parts) != 2 or parts[0] not in ("4001", "5502") or not parts[1].isdigit():
                raise ValueError("Ключ снимка: 4001/индекс или 5502/слот")
            setting, index = map(int, parts)
            limit, size = (25, 50) if setting == 4001 else (8, 82)
            if not 0 <= index < limit or key != f"{setting}/{index}":
                raise ValueError("Индекс снимка вне диапазона")
            if not isinstance(value, str):
                raise ValueError("Исходные данные должны быть HEX-строкой")
            raw = bytes.fromhex(value)
            if len(raw) != size:
                raise ValueError(f"{key}: в снимке требуется {size} байт")
            originals[key] = raw
        requested = {}
        for field, setting, index_key, maximum in (("scenarios", 4001, "index", 25), ("scripts", 5502, "slot", 8)):
            items = document[field]
            if not isinstance(items, list) or len(items) > maximum:
                raise ValueError(f"{field}: требуется список, максимум {maximum}")
            for item in items:
                if not isinstance(item, dict) or index_key not in item:
                    raise ValueError(f"{field}: отсутствует {index_key}")
                index = protocol._integer(item[index_key], 0, maximum - 1, index_key)
                key = f"{setting}/{index}"
                if key in requested:
                    raise ValueError(f"{key}: повторяется в документе")
                if key not in originals:
                    raise ValueError(f"{key}: перечитайте настройки, исходный снимок отсутствует")
                spec = {k: v for k, v in item.items() if k != index_key}
                if setting == 4001:
                    # Refuse a baseline format the scenario decoder cannot explain.
                    if not protocol.decode_scenario(originals[key], index)["editable"]:
                        raise ValueError(f"{key}: неподдерживаемый формат сценария")
                    requested[key] = protocol.build_scenario_from_dict(spec, originals[key])
                    slot = spec["actions"]["can_script"]
                    if slot is not None and f"5502/{slot}" not in originals:
                        raise ValueError(f"Слот {slot}: нужен исходный снимок связанного CAN-скрипта")
                else:
                    original_spec = protocol.decode_can_script(originals[key])
                    if protocol.build_can_script_from_dict(original_spec) != originals[key]:
                        raise ValueError(f"{key}: формат CAN-скрипта нельзя сохранить без потерь")
                    requested[key] = protocol.build_can_script_from_dict(spec)
        if not requested:
            raise ValueError("Нет сценариев или CAN-скриптов для сохранения")
        return originals, requested

    async def _backup_command_edit(self, changes: dict, originals: dict) -> None:
        path = self.hass.config.path("vega", f"command_backups_{self.imei}.jsonl")
        record = {"time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                  "records": {k: {"before": originals[k].hex(), "requested": v.hex()} for k, v in changes.items()}}

        def write():
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "a", encoding="utf-8") as f:
                f.write(json.dumps(record) + "\n")
                f.flush()
                os.fsync(f.fileno())

        try:
            await self.hass.async_add_executor_job(write)
        except OSError as err:
            raise CommandError("Не удалось сохранить исходные настройки; запись отменена") from err

    async def async_write_commands(self, document: dict, expected: dict) -> dict:
        """Save a reviewed command document. No command execution or write retries.

        The device has no multi-record transaction. All baselines are checked
        and backed up first; scripts precede scenario references. A failure
        stops remaining writes and explicitly reports already verified records.
        """
        try:
            originals, requested = self._prepare_command_edit(document, expected)
        except (ValueError, TypeError) as err:
            raise CommandError(str(err)) from err
        async with self._scripts_lock:
            if not self.direct_control:
                raise CommandError("Direct Control выключен")
            session = self._script_session()
            confirmed = []
            attempted = None
            try:
                for key, before in originals.items():
                    setting, index = map(int, key.split("/"))
                    actual = await self._read_setting(session, setting, index, len(before))
                    self._store_config_record(key, actual)
                    if actual != before:
                        self._scenario_read_at = None
                        raise CommandError(f"{key}: настройки изменились после открытия редактора. Перечитайте их; запись отменена")
                changes = {k: v for k, v in requested.items() if v != originals[k]}
                if not changes:
                    return {"verified": True, "unchanged": True, "written": []}
                await self._backup_command_edit(changes, originals)
                # Write referenced CAN content before changing scenario actions.
                for key in sorted(changes, key=lambda k: (not k.startswith("5502/"), int(k.split("/")[1]))):
                    if not self.direct_control:
                        raise CommandError("Direct Control выключен; дальнейшая запись отменена")
                    setting, index = map(int, key.split("/"))
                    before, desired = originals[key], changes[key]
                    current = await self._read_setting(session, setting, index, len(before))
                    self._store_config_record(key, current)
                    if current != before:
                        raise CommandError(f"{key}: настройки изменились перед записью")
                    if not self.direct_control:
                        raise CommandError("Direct Control выключен; дальнейшая запись отменена")
                    attempted = key
                    try:
                        if setting == 4001:
                            self._scenario_write_pending = True   # until a confirmed state is saved
                        await session.set_setting(setting, index, desired)
                    except (OSError, asyncio.TimeoutError):
                        pass  # A lost ACK can still accompany a successful write.
                    actual = None
                    for attempt in range(3):
                        try:
                            actual = await self._read_setting(session, setting, index, len(desired))
                            if actual == desired:
                                break
                        except (CommandError, OSError, asyncio.TimeoutError):
                            actual = None
                        if attempt < 2:
                            await asyncio.sleep(0.3)
                    self._store_config_record(key, actual)
                    if actual != desired:
                        detail = "нет ответа на чтение" if actual is None else "прочитанные байты отличаются"
                        raise CommandError(f"{key}: запись не подтверждена — {detail}")
                    confirmed.append(key)
                    attempted = None
                return {"verified": True, "unchanged": False, "written": confirmed}
            except (CommandError, OSError, asyncio.TimeoutError) as err:
                self._scenario_read_at = None
                done = ", ".join(confirmed) or "нет"
                pending = f" Возможна неподтверждённая запись {attempted}." if attempted else ""
                raise CommandError(f"{err}. Подтверждённые записи: {done}.{pending} Перечитайте настройки; черновик сохранён в редакторе") from err
            except asyncio.CancelledError:
                if attempted:
                    self._store_config_record(attempted, None)
                self._scenario_read_at = None
                raise
            finally:
                await self._persist_scripts()
                await self._persist_scenarios()
                self._publish()

    # --- full command snapshots: backup / list / restore ---------------------
    _SNAPSHOT_ID = re.compile(r"\d{8}T\d{6}Z(-\d{1,3})?")

    def _snapshot_dir(self) -> str:
        return self.hass.config.path("vega", f"command_snapshots_{self.imei}")

    @staticmethod
    def _command_keys() -> list[tuple[str, int, int, int]]:
        return ([(f"5502/{i}", 5502, i, protocol.CAN_SCRIPT_SIZE) for i in range(protocol.CAN_SCRIPT_COUNT)]
                + [(f"4001/{i}", 4001, i, 50) for i in range(protocol.SCENARIO_COUNT)])

    async def _read_command_records(self, session) -> dict[str, bytes]:
        """Read every scenario and CAN slot and refresh the editor cache."""
        records = {}
        for key, setting, index, size in self._command_keys():
            records[key] = await self._read_setting(session, setting, index, size)
        self._scenario_read_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        for key, raw in records.items():
            self._store_config_record(key, raw)
        return records

    async def _save_command_snapshot(self, records: dict[str, bytes], note: str) -> dict:
        folder = self._snapshot_dir()
        now = time.gmtime()
        meta = {"time": time.strftime("%Y-%m-%dT%H:%M:%SZ", now), "note": note}
        document = {"version": 1, "imei": self.imei, **meta,
                    "records": {k: v.hex() for k, v in records.items()}}

        def write() -> str:
            os.makedirs(folder, exist_ok=True)
            base = time.strftime("%Y%m%dT%H%M%SZ", now)
            for suffix in [""] + [f"-{n}" for n in range(1, 1000)]:
                try:
                    stream = open(os.path.join(folder, f"{base}{suffix}.json"), "x", encoding="utf-8")
                except FileExistsError:
                    continue
                with stream:
                    json.dump(document, stream, ensure_ascii=False, indent=1)
                    stream.flush()
                    os.fsync(stream.fileno())
                return base + suffix
            raise OSError("no free snapshot name")

        try:
            backup_id = await self.hass.async_add_executor_job(write)
        except OSError as err:
            raise CommandError("Не удалось сохранить резервную копию") from err
        return {"backup_id": backup_id, **meta}

    def _load_command_snapshot(self, backup_id: str) -> dict[str, bytes]:
        if not isinstance(backup_id, str) or not self._SNAPSHOT_ID.fullmatch(backup_id):
            raise ValueError("Некорректный идентификатор резервной копии")
        try:
            with open(os.path.join(self._snapshot_dir(), backup_id + ".json"), encoding="utf-8") as stream:
                document = json.load(stream)
        except FileNotFoundError:
            raise ValueError("Резервная копия не найдена") from None
        if not isinstance(document, dict) or document.get("version") != 1:
            raise ValueError("Неизвестный формат резервной копии")
        if document.get("imei") != self.imei:
            raise ValueError("Резервная копия сделана с другого трекера")
        saved = document.get("records")
        expected = self._command_keys()
        if not isinstance(saved, dict) or set(saved) != {key for key, *_ in expected}:
            raise ValueError("Резервная копия неполная")
        records = {}
        for key, _setting, _index, size in expected:
            if not isinstance(saved[key], str):
                raise ValueError(f"{key}: повреждённые данные копии")
            raw = bytes.fromhex(saved[key])
            if len(raw) != size:
                raise ValueError(f"{key}: в копии требуется {size} байт")
            records[key] = raw
        return records

    async def async_backup_commands(self, note: str = "") -> dict:
        """Save all scenarios and CAN slots as read from the tracker right now."""
        note = " ".join(str(note or "").split())[:120]
        async with self._scripts_lock:
            session = self._script_session()
            try:
                records = await self._read_command_records(session)
                return await self._save_command_snapshot(records, note)
            except (OSError, asyncio.TimeoutError) as err:
                self._scenario_read_at = None
                raise CommandError(f"Чтение прервано: {err}") from err
            except CommandError:
                self._scenario_read_at = None
                raise
            finally:
                await self._persist_scripts()
                await self._persist_scenarios()
                self._publish()

    async def async_backup_profile(self, include_secrets: bool = False) -> dict:
        """Read the whole tracker profile and save it as a Vega Configurator .vsf file.

        Nothing is written to the tracker. The file appears only after a complete read:
        a record the tracker did not answer for fails the copy instead of being left out.
        """
        folder = self.hass.config.path("vega", f"profile_backups_{self.imei}")
        started = time.monotonic()

        def progress(percent: int, count: int) -> None:
            # Every state change stores all attributes of the sensor, so report in 5 % steps.
            step = percent - percent % 5
            if self._profile_read.get("percent") != step:
                self._profile_read = {"active": True, "percent": step, "records": count}
                self._publish()

        def failed(text: str) -> CommandError:
            self._profile_read = {"active": False, "error": text}
            self._publish()
            return CommandError(text)

        async with self._scripts_lock:
            self._profile_read = {"active": True, "percent": 0, "records": 0}
            self._publish()
            try:
                records, missing = await profile_backup.read_profile(
                    self._script_session(), include_secrets=include_secrets, progress=progress)
            except (profile_backup.ProfileReadError, CommandError) as err:
                raise failed(f"Копия профиля не сохранена: {err}") from err
            except OSError as err:
                raise failed(f"Копия профиля не сохранена: чтение прервано ({err})") from err
            except BaseException:
                self._profile_read = {"active": False, "error": "Чтение профиля прервано"}
                self._publish()
                raise
        content = profile_backup.build(records)
        now = time.gmtime()

        def write() -> tuple[str, bool]:
            os.makedirs(folder, mode=0o700, exist_ok=True)
            # A profile that has not changed since the newest copy is not stored twice.
            names = sorted(name for name in os.listdir(folder) if name.endswith(".vsf"))
            if names:
                with open(os.path.join(folder, names[-1]), "rb") as stream:
                    if stream.read() == content:
                        return os.path.join(folder, names[-1]), True
            base = f"vega-{self.imei}-{time.strftime('%Y%m%dT%H%M%SZ', now)}"
            for suffix in [""] + [f"-{n}" for n in range(1, 1000)]:
                path = os.path.join(folder, f"{base}{suffix}.vsf")
                try:
                    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                except FileExistsError:
                    continue
                with os.fdopen(descriptor, "wb") as stream:
                    stream.write(content)
                    stream.flush()
                    os.fsync(stream.fileno())
                with open(path, "rb") as stream:
                    if profile_backup.parse(stream.read()) != records:
                        raise OSError("saved file differs from what was read")
                return path, False
            raise OSError("no free file name")

        try:
            path, unchanged = await self.hass.async_add_executor_job(write)
        except (OSError, ValueError) as err:
            raise failed("Не удалось сохранить копию профиля") from err
        result = {"path": path, "file": os.path.basename(path), "bytes": len(content),
                  "records": len(records), "settings": len({setting for setting, _sub, _data in records}),
                  "missing": missing, "profile": profile_backup.profile_name(records),
                  "includes_secrets": include_secrets, "unchanged": unchanged,
                  "time": time.strftime("%Y-%m-%dT%H:%M:%SZ", now),
                  "seconds": round(time.monotonic() - started, 1)}
        self._profile_read = {"active": False, **{key: result[key] for key in (
            "file", "records", "profile", "includes_secrets", "unchanged", "time")}}
        self._publish()
        return result

    async def async_list_command_backups(self) -> dict:
        folder = self._snapshot_dir()

        def scan() -> list[dict]:
            items = []
            try:
                names = os.listdir(folder)
            except FileNotFoundError:
                return items
            for name in names:
                backup_id, ext = os.path.splitext(name)
                if ext != ".json" or not self._SNAPSHOT_ID.fullmatch(backup_id):
                    continue
                try:
                    with open(os.path.join(folder, name), encoding="utf-8") as stream:
                        document = json.load(stream)
                    items.append({"backup_id": backup_id, "time": str(document["time"]),
                                  "note": str(document.get("note") or ""),
                                  "this_tracker": document.get("imei") == self.imei})
                except (OSError, ValueError, KeyError, TypeError):
                    items.append({"backup_id": backup_id, "time": "", "note": "Файл повреждён",
                                  "this_tracker": False})
            return sorted(items, key=lambda item: item["backup_id"], reverse=True)

        return {"backups": await self.hass.async_add_executor_job(scan)}

    async def async_restore_commands(self, backup_id: str) -> dict:
        """Write back the records that differ from a snapshot, verifying each.

        The current state is saved as a new snapshot first. No retries: a
        failure stops the remaining writes and reports what was confirmed.
        """
        try:
            records = await self.hass.async_add_executor_job(self._load_command_snapshot, backup_id)
        except (ValueError, OSError) as err:
            raise CommandError(str(err)) from err
        async with self._scripts_lock:
            if not self.direct_control:
                raise CommandError("Direct Control выключен")
            session = self._script_session()
            confirmed = []
            attempted = None
            try:
                current = await self._read_command_records(session)
                changes = {k: v for k, v in records.items() if current[k] != v}
                if not changes:
                    return {"verified": True, "unchanged": True, "written": []}
                safety = await self._save_command_snapshot(
                    current, f"Автоматически перед восстановлением копии {backup_id}")
                for key in sorted(changes, key=lambda k: (not k.startswith("5502/"), int(k.split("/")[1]))):
                    if not self.direct_control:
                        raise CommandError("Direct Control выключен; дальнейшая запись отменена")
                    setting, index = map(int, key.split("/"))
                    desired = changes[key]
                    before = await self._read_setting(session, setting, index, len(desired))
                    self._store_config_record(key, before)
                    if before != current[key]:
                        raise CommandError(f"{key}: настройки изменились перед записью")
                    if not self.direct_control:
                        raise CommandError("Direct Control выключен; дальнейшая запись отменена")
                    attempted = key
                    try:
                        if setting == 4001:
                            self._scenario_write_pending = True   # until a confirmed state is saved
                        await session.set_setting(setting, index, desired)
                    except (OSError, asyncio.TimeoutError):
                        pass  # A lost ACK can still accompany a successful write.
                    actual = None
                    for attempt in range(3):
                        try:
                            actual = await self._read_setting(session, setting, index, len(desired))
                            if actual == desired:
                                break
                        except (CommandError, OSError, asyncio.TimeoutError):
                            actual = None
                        if attempt < 2:
                            await asyncio.sleep(0.3)
                    self._store_config_record(key, actual)
                    if actual != desired:
                        detail = "нет ответа на чтение" if actual is None else "прочитанные байты отличаются"
                        raise CommandError(f"{key}: запись не подтверждена — {detail}")
                    confirmed.append(key)
                    attempted = None
                return {"verified": True, "unchanged": False, "written": confirmed,
                        "safety_backup_id": safety["backup_id"]}
            except (CommandError, OSError, asyncio.TimeoutError) as err:
                self._scenario_read_at = None
                done = ", ".join(confirmed) or "нет"
                pending = f" Возможна неподтверждённая запись {attempted}." if attempted else ""
                raise CommandError(f"{err}. Подтверждённые записи: {done}.{pending} "
                                   "Перечитайте настройки и повторите восстановление") from err
            except asyncio.CancelledError:
                if attempted:
                    self._store_config_record(attempted, None)
                self._scenario_read_at = None
                raise
            finally:
                await self._persist_scripts()
                await self._persist_scenarios()
                self._publish()

    async def _backup_script(self, slot: int, before: bytes, requested: bytes) -> None:
        path = self.hass.config.path("vega", f"can_script_backups_{self.imei}.jsonl")
        record = {"time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                  "slot": slot, "before": before.hex(), "requested": requested.hex()}

        def _write():
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "a", encoding="utf-8") as f:
                f.write(json.dumps(record) + "\n")
                f.flush()
                os.fsync(f.fileno())

        try:
            await self.hass.async_add_executor_job(_write)
        except OSError as err:
            raise CommandError("Не удалось сохранить исходный слот; запись отменена") from err

    async def async_write_can_script(self, slot: int, spec: dict, expected_raw: str | None = None) -> dict:
        """Write once, then confirm the complete slot by reading it back."""
        try:
            protocol.validate_script_slot(slot)
            buf = protocol.build_can_script_from_dict(spec)
            expected = bytes.fromhex(expected_raw) if expected_raw is not None else None
            if expected is not None and len(expected) != protocol.CAN_SCRIPT_SIZE:
                raise ValueError("expected_raw: ожидалось 82 байта")
        except (ValueError, TypeError) as err:
            raise CommandError(str(err)) from err
        async with self._scripts_lock:
            if not self.direct_control:
                raise CommandError("Direct Control выключен")
            session = self._script_session()
            before = await self._read_setting(session, 5502, slot, protocol.CAN_SCRIPT_SIZE)
            self._store_script(slot, before)
            if expected is not None and expected != before:
                await self._persist_scripts()
                self._publish()
                raise CommandError("Слот изменился после открытия редактора. Прочитайте его заново; запись отменена")
            current = next(s for s in self._can_scripts if s["slot"] == slot)
            if not current["editable"]:
                await self._persist_scripts()
                self._publish()
                raise CommandError("Формат слота нельзя сохранить без потерь; запись отменена")
            if before == buf:
                await self._persist_scripts()
                self._publish()
                return {"slot": slot, "verified": True, "unchanged": True}
            await self._backup_script(slot, before, buf)
            # Direct Control may have been turned off while reading/backing up.
            if not self.direct_control:
                raise CommandError("Direct Control выключен; запись отменена")
            try:
                await session.set_setting(5502, slot, buf)
            except (OSError, asyncio.TimeoutError):
                # An absent ACK is not proof the write failed. Never resend it.
                pass
            actual = None
            for attempt in range(3):
                try:
                    actual = await self._read_setting(session, 5502, slot, protocol.CAN_SCRIPT_SIZE)
                    if actual == buf:
                        break
                except (CommandError, OSError, asyncio.TimeoutError):
                    actual = None
                if attempt < 2:
                    await asyncio.sleep(0.3)
            if actual is not None:
                self._store_script(slot, actual)
            else:
                self._can_scripts = [s for s in self._can_scripts if s["slot"] != slot]
                self._slot_names.pop(slot, None)
            await self._persist_scripts()
            self._publish()
            if actual != buf:
                detail = "ответ на чтение не получен" if actual is None else "прочитанные байты отличаются"
                raise CommandError(f"Запись слота {slot} не подтверждена: {detail}. Прочитайте слот заново")
            _LOGGER.info("Vega: slot %s write verified (82 bytes)", slot)
            return {"slot": slot, "verified": True, "unchanged": False}

    async def async_prime_command_scenarios(self, attempts: int = 12, delay: float = 10.0) -> bool:
        """Read the scenarios once when direct control is first switched on.

        Does nothing when they are already known. The tracker session may appear a little after the
        switch, so a few attempts are made; after that "Прочитать из трекера" is the way.
        """
        for attempt in range(attempts):
            if self._command_scenarios or not self.direct_control:
                return bool(self._command_scenarios)
            session = self._inject_session or self._active_vega_session()
            if session is not None:
                try:
                    async with self._scripts_lock:
                        scenarios = []
                        for index in range(protocol.SCENARIO_COUNT):
                            scenarios.append(protocol.decode_scenario(await self._read_setting(session, 4001, index, 50), index))
                        self._scenarios = scenarios
                        self._scenario_read_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                        await self._persist_scenarios()
                        self._publish()
                    return True
                except (CommandError, ValueError, OSError, asyncio.TimeoutError) as err:
                    _LOGGER.warning("Vega: scenarios not read after enabling direct control: %s", err)
            if attempt + 1 < attempts:
                await asyncio.sleep(delay)
        return False

    async def _direct_start(self, session, action: str, slot: int) -> dict:
        """1341 = 0, 1341 = 1, a pause, the script of the slot - as the Evolute cloud does.

        The script is read again first: only a reference script is started, whatever was saved
        earlier. An output raised without its script running is lowered again, otherwise the car
        stays with the ignition on and no climate. Nothing switches 1341 off afterwards.
        """
        title = protocol.COMMAND_TITLES.get(action, action)
        if not hasattr(session, "run_can_script"):
            raise CommandError(f"Команда «{title}» недоступна: через эту сессию трекера скрипт напрямую не запускается")
        if self._direct_lock.locked():
            raise CommandError(f"Команда «{title}»: предыдущий запуск ещё выполняется")
        async with self._direct_lock:
            return await self._direct_sequence(session, action, slot, title)

    async def _direct_sequence(self, session, action: str, slot: int, title: str) -> dict:
        if await self._read_setting(session, 5502, slot, protocol.CAN_SCRIPT_SIZE) not in protocol.DIRECT_SCRIPT_REFERENCES[action]:
            raise CommandError(f"Команда «{title}» недоступна: скрипт слота {slot} в трекере изменился, прочитайте настройки из трекера")
        remote = protocol.REMOTE_LEVEL_SETTING
        raised = False
        try:
            result = await session.set_setting(remote, 0, b"\x00")
            if not result.get("success"):
                raise CommandError(f"Vega command '{action}' was not accepted: {result}")
            await asyncio.sleep(1.0)
            raised = True   # from here the output may be up even if the answer is lost
            result = await session.set_setting(remote, 0, b"\x01")
            if not result.get("success"):
                raise CommandError(f"Vega command '{action}' was not accepted: {result}")
            await asyncio.sleep(protocol.DIRECT_SCRIPT_PAUSE)
            result = await session.run_can_script(slot)
            if not result.get("success"):
                raise CommandError(f"Команда «{title}»: трекер не запустил скрипт слота {slot}: {result}")
        except BaseException:
            if raised:
                try:
                    await asyncio.shield(session.set_setting(remote, 0, b"\x00"))
                    _LOGGER.warning("Vega: %s not started, output %s lowered again", action, remote)
                except Exception as err:  # noqa: BLE001
                    _LOGGER.error("Vega: %s not started and output %s could not be lowered: %s", action, remote, err)
            raise
        _LOGGER.info("Vega: direct %s -> %s=1, script slot %s accepted", action, remote, slot)
        return {**result, "setting_id": remote, "sub_id": 0}

    async def async_send_command(self, action: str) -> dict:
        if not self.direct_control:
            raise CommandError("Direct control is off; enable the 'Direct control' switch first.")
        if action not in protocol.COMMAND_MAP and action not in protocol.OPTIONAL_SLOTS:
            raise CommandError(f"Unknown Vega command '{action}'")
        spec = protocol.COMMAND_MAP.get(action, {})
        title = protocol.COMMAND_TITLES.get(action) or protocol.OPTIONAL_TITLES.get(action, action)
        # Prefer the proxy injection session (commands ride the cloud-authed relay);
        # otherwise use a locally-terminated authenticated session.
        session = self._inject_session or self._active_vega_session()
        # With the "Command queue" option and without the cloud relay a climate start or Remote
        # On/Off is queued and survives reconnects (command_queue.py). Locks, the trunk and the
        # horn are never queued: they go out now or not at all.
        queued = self.command_queue and self._inject_session is None and not self.proxy_mode
        if session is None and not queued:
            raise CommandError("Vehicle is offline (no active Vega session)")

        # The number to write comes from this tracker's scenarios, never from the table alone:
        # factory profiles of different vehicles bind the same buttons to different settings.
        # Nothing is read here: a command must not wait for 25 records.
        if not self._command_scenarios:
            raise CommandError("Сценарии трекера не прочитаны: откройте редактор команд и нажмите «Прочитать из трекера»")
        chosen = protocol.resolve_commands(self._command_scenarios, self._script_raws())[action]
        if "error" in chosen:
            raise CommandError(f"Команда «{title}» недоступна: {chosen['error']}")
        direct = chosen.get("source") == "direct" and "slot" in chosen
        if session is None and not (direct or {**spec, **chosen}.get("setting_id") == protocol.REMOTE_LEVEL_SETTING):
            raise CommandError("Vehicle is offline (no active Vega session)")
        if direct:
            if queued:
                await self._check_direct_script(session, action, chosen["slot"], title)
                return await self._queue_command(action, title, command_queue.direct_steps(chosen["slot"]))
            await self._drop_rollback(title)
            return await self._direct_start(session, action, chosen["slot"])
        spec = {**spec, **chosen}
        if queued and spec["setting_id"] == protocol.REMOTE_LEVEL_SETTING:
            return await self._queue_command(action, title, command_queue.remote_steps(spec["val"]))
        sid, sub, val = spec["setting_id"], spec["sub_id"], bytes([spec["val"]])
        if sid == protocol.REMOTE_LEVEL_SETTING:
            await self._drop_rollback(title)
        # The car reacts to a 0->1 edge, not a level. If 1341 is already armed the
        # command is accepted (res=0) yet silently ignored, so pre-clear it.
        if sid == protocol.REMOTE_LEVEL_SETTING and spec["val"] == 1:
            await session.set_setting(protocol.REMOTE_LEVEL_SETTING, 0, bytes([0]))
            await asyncio.sleep(1.0)
        result = await session.set_setting(sid, sub, val)
        if not result.get("success"):
            raise CommandError(f"Vega command '{action}' was not accepted: {result}")
        return result
