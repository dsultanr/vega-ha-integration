"""Push coordinator for the Vega integration (with command block/pending tracking).

The tracker pushes to us, so there is no polling interval: the runtime calls
``push`` whenever a frame changes the snapshot. The coordinator also tracks
command safety (block reasons) and pending state, mirroring the evolute UX.
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from time import monotonic, time
from typing import Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

from .const import (
    BLOCK_IGNITION,
    BLOCK_OFFLINE,
    COMMAND_PENDING_TIMEOUT_SECONDS,
    COMMAND_REFRESH_DELAYS,
    DEFAULT_IMEI,
    DOMAIN,
    IGNITION_BLOCKED_COMMANDS,
)
from .runtime import DATA_SILENCE_SEC, VegaRuntime

_LOGGER = logging.getLogger(__name__)

# A direct session that stops sending bytes keeps two descriptors until the
# kernel TCP timeout (15-58 min observed). During an outage the tracker
# reconnects every few seconds, so silent sessions must be reaped before they
# pile up and exhaust the process fd limit.
HANDSHAKE_TIMEOUT_SEC = 60.0
REAP_INTERVAL_SEC = 30.0


@dataclass
class PendingCommand:
    confirm_key: str | None
    baseline: Any
    expires_at: float


class VegaCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Holds the latest snapshot and the command block/pending state."""

    def __init__(self, hass: HomeAssistant, runtime: VegaRuntime, imei: str, name: str) -> None:
        super().__init__(hass, _LOGGER, name=DOMAIN, update_interval=None)
        self.runtime = runtime
        self.imei = imei
        self.device_name = name
        self._pending: dict[str, PendingCommand] = {}
        self._burst_cancels: list[Any] = []
        create = getattr(hass, "async_create_background_task", None)
        if create is not None:
            create(self._reap_idle_sessions(), name="vega_idle_reaper")

    async def _reap_idle_sessions(self) -> None:
        """Close direct sessions that stopped sending bytes.

        The runtime binds its listener just after this coordinator is built, so
        wait for it instead of racing the setup. On unload ``runtime.stop()``
        clears ``_server`` and the loop ends.
        """
        for _ in range(60):
            if self.runtime._server is not None:
                break
            await asyncio.sleep(1.0)
        else:
            return  # setup failed or the entry was unloaded before the bind
        while self.runtime._server is not None:
            await asyncio.sleep(REAP_INTERVAL_SEC)
            self._reap_once(self.runtime, time())

    @staticmethod
    def _reap_once(runtime: VegaRuntime, now: float) -> int:
        """Close silent sessions once; returns how many were closed."""
        closed = 0
        for session in list(runtime._vega_sessions.values()):
            timeout = DATA_SILENCE_SEC if session.authenticated else HANDSHAKE_TIMEOUT_SEC
            if now - session.last_seen <= timeout:
                continue
            _LOGGER.warning(
                "Vega: closing %s session from %s after %ss without data",
                "idle" if session.authenticated else "unauthenticated",
                session.peer, timeout,
            )
            try:
                session.writer.close()
                closed += 1
            except Exception:  # noqa: BLE001
                pass
        return closed

    async def _async_update_data(self) -> dict[str, Any]:
        return self.runtime.snapshot()

    @callback
    def push(self, data: dict[str, Any]) -> None:
        """Runtime update callback: resolve pending commands, then publish."""
        learned = data.get("learned_imei")
        if (not self.imei or self.imei == DEFAULT_IMEI) and learned and learned != DEFAULT_IMEI:
            self.imei = str(learned)
            self.device_name = f"Vega {self.imei}"
        self._resolve_pending(data)
        self.async_set_updated_data(data)

    # --- command blocking (checks) -------------------------------------------

    def command_block_reason(self, action: str) -> str | None:
        data = self.data or {}
        if not data.get("is_online"):
            return BLOCK_OFFLINE
        if action in IGNITION_BLOCKED_COMMANDS and data.get("ignition"):
            return BLOCK_IGNITION
        return None

    def is_command_blocked(self, action: str) -> bool:
        return self.command_block_reason(action) is not None

    # --- pending tracking ----------------------------------------------------

    def is_command_pending(self, action: str) -> bool:
        return action in self._pending

    async def async_send_command(self, action: str, confirm_key: str | None) -> None:
        """Send via the runtime (raises CommandError on failure) and track pending."""
        await self.runtime.async_send_command(action)
        if confirm_key:
            baseline = (self.data or {}).get(confirm_key)
            self._pending[action] = PendingCommand(
                confirm_key, baseline, monotonic() + COMMAND_PENDING_TIMEOUT_SECONDS
            )
            self.async_update_listeners()
            self._schedule_refreshes()

    @callback
    def _schedule_refreshes(self) -> None:
        self._cancel_refreshes()
        for delay in COMMAND_REFRESH_DELAYS:
            self._burst_cancels.append(async_call_later(self.hass, delay, self._burst_refresh))

    @callback
    def _cancel_refreshes(self) -> None:
        for cancel in self._burst_cancels:
            cancel()
        self._burst_cancels.clear()

    async def _burst_refresh(self, _now: Any) -> None:
        await self.runtime.async_poll_once()

    def _resolve_pending(self, data: dict[str, Any]) -> None:
        now = monotonic()
        for action, pending in list(self._pending.items()):
            confirmed = pending.confirm_key is not None and data.get(pending.confirm_key) != pending.baseline
            if confirmed or now >= pending.expires_at:
                del self._pending[action]
        if not self._pending:
            self._cancel_refreshes()
