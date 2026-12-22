"""Config and options flow for the Vega integration."""
from __future__ import annotations

from typing import Any

import voluptuous as vol

from homeassistant import config_entries
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import callback
from homeassistant.data_entry_flow import FlowResult

from homeassistant.helpers import selector

from .combine_mirror import parse_target
from .const import (
    CONF_IMEI,
    CONF_PIN,
    CONF_PIN2,
    CONF_COMBINE_UPSTREAM,
    CONF_POLL_INTERVAL,
    CONF_POLL_MODE,
    DEFAULT_POLL_MODE,
    POLL_MODES,
    CONF_PORT,
    CONF_UPSTREAM_HOST,
    CONF_UPSTREAM_PORT,
    CONF_PROXY_MODE,
    CONF_DIRECT_CONTROL,
    CONF_COMMANDS_ENABLED,
    CONF_LEARNED_PIN,
    DEFAULT_PROXY_MODE,
    DEFAULT_DIRECT_CONTROL,
    CONF_LOG_DOWNLINK,
    DEFAULT_LOG_DOWNLINK,
    CONF_COMMAND_QUEUE,
    DEFAULT_COMMAND_QUEUE,
    DEFAULT_IMEI,
    DEFAULT_PIN,
    DEFAULT_PIN2,
    DEFAULT_POLL_INTERVAL,
    DEFAULT_PORT,
    DEFAULT_UPSTREAM_HOST,
    DEFAULT_UPSTREAM_PORT,
    DOMAIN,
)

# One-off actions of the maintenance group; never stored in the options.
ACTION_READ_TRACKER = "read_tracker"
ACTION_FORGET_PIN = "forget_learned_pin"

# IMEI and PIN can be specified up-front or learned automatically in proxy mode.
# If IMEI is left blank, entity registration is deferred until the tracker connects.
STEP_USER_DATA_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_PORT, default=DEFAULT_PORT): vol.All(int, vol.Range(min=1, max=65535)),
        vol.Optional(CONF_IMEI, default=""): str,
        vol.Optional(CONF_UPSTREAM_HOST, default=DEFAULT_UPSTREAM_HOST): str,
        vol.Optional(CONF_UPSTREAM_PORT, default=DEFAULT_UPSTREAM_PORT): vol.All(int, vol.Range(min=1, max=65535)),
    }
)


class ConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Vega."""

    VERSION = 1

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        """Handle the initial step."""
        if user_input is not None:
            raw_imei = str(user_input.get(CONF_IMEI, "")).strip()
            imei = raw_imei or DEFAULT_IMEI
            await self.async_set_unique_id(imei)
            self._abort_if_unique_id_configured()
            data = {**user_input}
            if raw_imei:
                data[CONF_IMEI] = raw_imei
                data[CONF_LEARNED_IMEI] = raw_imei
            return self.async_create_entry(title=f"Vega {raw_imei}" if raw_imei else "Vega", data=data)

        return self.async_show_form(step_id="user", data_schema=STEP_USER_DATA_SCHEMA)

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> "OptionsFlowHandler":
        return OptionsFlowHandler()


class OptionsFlowHandler(config_entries.OptionsFlow):
    """Configure: a menu of setting groups, each saved from its own short form."""

    def __init__(self) -> None:
        self._pending: dict[str, Any] = {}  # the mode form, kept while the cloud address is asked

    def _current(self) -> dict[str, Any]:
        return {**self.config_entry.data, **self.config_entry.options}

    def _runtime(self):
        coordinator = self.hass.data.get(DOMAIN, {}).get(self.config_entry.entry_id)
        return getattr(coordinator, "runtime", None)

    def _save(self, changes: dict[str, Any]) -> FlowResult:
        # Merge into the stored options: the switches on the device page and the learned
        # data live there too and must survive a save from any group.
        return self.async_create_entry(title="", data={**self.config_entry.options, **changes})

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        current = self._current()
        groups = ["connection", "mode", "polling"]
        if current.get(CONF_PROXY_MODE, DEFAULT_PROXY_MODE):
            groups.append("cloud")
        groups += ["combine_copy", "maintenance"]
        return self.async_show_menu(step_id="init", menu_options=groups)

    async def async_step_connection(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        if user_input is not None:
            changes = {**user_input}
            raw_imei = str(user_input.get(CONF_IMEI, "")).strip()
            if raw_imei:
                changes[CONF_IMEI] = raw_imei
            else:
                changes.pop(CONF_IMEI, None)
            return self._save(changes)
        current = self._current()
        schema = vol.Schema(
            {
                vol.Required(CONF_PORT, default=current.get(CONF_PORT, DEFAULT_PORT)): vol.All(int, vol.Range(min=1, max=65535)),
                vol.Optional(CONF_IMEI, default=current.get(CONF_IMEI, current.get("learned_imei", ""))): str,
                vol.Required(CONF_PIN, default=current.get(CONF_PIN, DEFAULT_PIN)): str,
                vol.Optional(CONF_PIN2, default=current.get(CONF_PIN2, DEFAULT_PIN2)): str,
            }
        )
        return self.async_show_form(step_id="connection", data_schema=schema)

    async def async_step_mode(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        current = self._current()
        was_proxy = bool(current.get(CONF_PROXY_MODE, DEFAULT_PROXY_MODE))
        if user_input is not None:
            if user_input[CONF_PROXY_MODE] and not was_proxy:
                # The cloud address matters only now: ask for it before saving.
                self._pending = {**user_input}
                return await self.async_step_cloud()
            return self._save(user_input)
        legacy = current.get(CONF_COMMANDS_ENABLED, DEFAULT_DIRECT_CONTROL)
        schema = vol.Schema(
            {
                vol.Required(CONF_PROXY_MODE, default=was_proxy): selector.BooleanSelector(),
                vol.Required(CONF_DIRECT_CONTROL, default=bool(current.get(CONF_DIRECT_CONTROL, legacy))): selector.BooleanSelector(),
                vol.Required(
                    CONF_COMMAND_QUEUE, default=bool(current.get(CONF_COMMAND_QUEUE, DEFAULT_COMMAND_QUEUE))
                ): selector.BooleanSelector(),
            }
        )
        return self.async_show_form(step_id="mode", data_schema=schema)

    async def async_step_polling(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        if user_input is not None:
            return self._save(user_input)
        current = self._current()
        schema = vol.Schema(
            {
                vol.Required(CONF_POLL_MODE, default=current.get(CONF_POLL_MODE, DEFAULT_POLL_MODE)): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=list(POLL_MODES),
                        translation_key=CONF_POLL_MODE,
                        mode=selector.SelectSelectorMode.LIST,
                    )
                ),
                vol.Required(CONF_POLL_INTERVAL, default=current.get(CONF_POLL_INTERVAL, DEFAULT_POLL_INTERVAL)): vol.All(int, vol.Range(min=5, max=3600)),
            }
        )
        return self.async_show_form(step_id="polling", data_schema=schema)

    async def async_step_cloud(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        if user_input is not None:
            return self._save({**self._pending, **user_input})
        current = self._current()
        schema = vol.Schema(
            {
                vol.Required(CONF_UPSTREAM_HOST, default=current.get(CONF_UPSTREAM_HOST, DEFAULT_UPSTREAM_HOST)): str,
                vol.Required(CONF_UPSTREAM_PORT, default=current.get(CONF_UPSTREAM_PORT, DEFAULT_UPSTREAM_PORT)): vol.All(int, vol.Range(min=1, max=65535)),
            }
        )
        return self.async_show_form(step_id="cloud", data_schema=schema)

    async def async_step_combine_copy(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            # An emptied text field is left out of user_input, so read it
            # explicitly: clearing the field must turn the copy off.
            target = str(user_input.get(CONF_COMBINE_UPSTREAM) or "").strip()
            try:
                parse_target(target)
            except ValueError:
                errors[CONF_COMBINE_UPSTREAM] = "invalid_combine_upstream"
            else:
                return self._save({CONF_COMBINE_UPSTREAM: target})
        shown = (user_input or {}).get(CONF_COMBINE_UPSTREAM, self._current().get(CONF_COMBINE_UPSTREAM, ""))
        schema = vol.Schema({vol.Optional(CONF_COMBINE_UPSTREAM, description={"suggested_value": shown}): str})
        return self.async_show_form(step_id="combine_copy", data_schema=schema, errors=errors)

    async def async_step_maintenance(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        errors: dict[str, str] = {}
        placeholders = {"error": ""}  # filled for the read_tracker_failed message
        runtime = self._runtime()
        current = self._current()
        if user_input is not None:
            if user_input.get(ACTION_READ_TRACKER):
                try:
                    if runtime is None:
                        raise RuntimeError("integration is not loaded")
                    await runtime.async_read_can_scripts()
                except Exception as err:  # noqa: BLE001 - shown to the owner, nothing is written
                    errors[ACTION_READ_TRACKER] = "read_tracker_failed"
                    placeholders["error"] = str(err)
            if user_input.get(ACTION_FORGET_PIN) and not errors:
                if runtime is not None:
                    runtime.learned_pin = None
                data = {k: v for k, v in self.config_entry.data.items() if k != CONF_LEARNED_PIN}
                self.hass.config_entries.async_update_entry(self.config_entry, data=data)
            if not errors:
                return self._save({CONF_LOG_DOWNLINK: bool(user_input.get(CONF_LOG_DOWNLINK, False))})
        shown = (user_input or {}).get(CONF_LOG_DOWNLINK, current.get(CONF_LOG_DOWNLINK, DEFAULT_LOG_DOWNLINK))
        schema = vol.Schema(
            {
                vol.Required(CONF_LOG_DOWNLINK, default=bool(shown)): selector.BooleanSelector(),
                vol.Optional(ACTION_READ_TRACKER, default=False): selector.BooleanSelector(),
                vol.Optional(ACTION_FORGET_PIN, default=False): selector.BooleanSelector(),
            }
        )
        return self.async_show_form(step_id="maintenance", data_schema=schema, errors=errors,
                                    description_placeholders=placeholders)
