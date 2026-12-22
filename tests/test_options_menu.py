"""Configure: the menu of setting groups. Home Assistant and voluptuous are stubbed.

Run with: python3 -B -m unittest discover -s tests -p 'test_options_menu.py'
"""
import importlib
import json
from pathlib import Path
import sys
import types
import unittest

ROOT = Path(__file__).resolve().parents[1]
VEGA = ROOT / "custom_components" / "vega"
PACKAGE = "vega_options_menu_tests"
STUBS = ("voluptuous", "homeassistant", "homeassistant.config_entries", "homeassistant.core",
         "homeassistant.data_entry_flow", "homeassistant.helpers", "homeassistant.helpers.selector")
saved = {name: sys.modules.get(name) for name in STUBS}


class _Marker:
    def __init__(self, key, default=None, description=None):
        self.schema, self.default, self.description = key, default, description

    def __hash__(self):
        return hash(self.schema)

    def __eq__(self, other):
        return getattr(other, "schema", other) == self.schema


vol = types.ModuleType("voluptuous")
vol.Schema = lambda fields: types.SimpleNamespace(schema=fields)
vol.Required = type("Required", (_Marker,), {})
vol.Optional = type("Optional", (_Marker,), {})
vol.All = lambda *a: a
vol.Range = lambda **k: k


class _OptionsFlow:
    def async_show_menu(self, *, step_id, menu_options):
        return {"type": "menu", "step_id": step_id, "menu_options": menu_options}

    def async_show_form(self, *, step_id, data_schema=None, errors=None, description_placeholders=None):
        return {"type": "form", "step_id": step_id, "fields": {k.schema: k.default for k in data_schema.schema},
                "errors": errors or {}, "placeholders": description_placeholders}

    def async_create_entry(self, *, title, data):
        return {"type": "create_entry", "data": data}


config_entries = types.ModuleType("homeassistant.config_entries")
config_entries.OptionsFlow = _OptionsFlow
config_entries.ConfigFlow = type("ConfigFlow", (), {"__init_subclass__": classmethod(lambda cls, **kw: None)})
config_entries.ConfigEntry = object
core = types.ModuleType("homeassistant.core")
core.callback = lambda fn: fn
flow = types.ModuleType("homeassistant.data_entry_flow")
flow.FlowResult = dict
selector = types.ModuleType("homeassistant.helpers.selector")
selector.BooleanSelector = lambda *a: "bool"
selector.SelectSelector = lambda config: config
selector.SelectSelectorConfig = lambda **k: k
selector.SelectSelectorMode = types.SimpleNamespace(LIST="list", DROPDOWN="dropdown")
helpers = types.ModuleType("homeassistant.helpers")
helpers.selector = selector
ha = types.ModuleType("homeassistant")
ha.config_entries = config_entries
for name, module in zip(STUBS, (vol, ha, config_entries, core, flow, helpers, selector)):
    sys.modules[name] = module

pkg = types.ModuleType(PACKAGE)
pkg.__path__ = [str(VEGA)]
sys.modules[PACKAGE] = pkg
const = types.ModuleType(PACKAGE + ".const")
for line in (VEGA / "const.py").read_text(encoding="utf-8").splitlines():
    # const.py imports Home Assistant platforms; the flow needs only its plain assignments
    if line.startswith(("CONF_", "DEFAULT_", "DOMAIN", "POLL_MODE")) and " = " in line:
        exec(line, const.__dict__)
sys.modules[const.__name__] = const
config_flow = importlib.import_module(PACKAGE + ".config_flow")
for name, module in saved.items():  # leave no stubs behind for the other tests of the run
    if module is None:
        sys.modules.pop(name, None)
    else:
        sys.modules[name] = module


class _Entries:
    def __init__(self, entry):
        self.entry = entry

    def async_update_entry(self, entry, *, data=None, options=None):
        if data is not None:
            entry.data = data


class _Runtime:
    def __init__(self, fail=False):
        self.learned_pin, self.read, self.fail = "9999", 0, fail

    async def async_read_can_scripts(self):
        self.read += 1
        if self.fail:
            raise RuntimeError("Vehicle is offline")
        return []


def _flow(options=None, data=None, runtime=None):
    entry = types.SimpleNamespace(entry_id="e1", data=data or {"port": 21443, "imei": "860000000000001"},
                                  options=options or {})
    handler = config_flow.OptionsFlowHandler()
    handler.config_entry = entry
    handler.hass = types.SimpleNamespace(
        data={"vega": {"e1": types.SimpleNamespace(runtime=runtime)}} if runtime else {},
        config_entries=_Entries(entry))
    return handler, entry


class OptionsMenuTests(unittest.IsolatedAsyncioTestCase):
    async def test_menu_shows_the_cloud_group_only_in_proxy_mode(self):
        handler, _ = _flow({"proxy_mode": True})
        self.assertEqual((await handler.async_step_init())["menu_options"],
                         ["connection", "mode", "polling", "cloud", "combine_copy", "maintenance"])
        handler, _ = _flow({"proxy_mode": False})
        self.assertNotIn("cloud", (await handler.async_step_init())["menu_options"])

    async def test_a_group_saves_its_fields_and_keeps_the_other_options(self):
        stored = {"proxy_mode": False, "direct_control": True, "combine_upstream": "example.org:20332", "poll_mode": "all"}
        handler, _ = _flow(dict(stored))
        form = await handler.async_step_polling()
        self.assertEqual(form["fields"], {"poll_mode": "all", "poll_interval": const.DEFAULT_POLL_INTERVAL})
        saved = await handler.async_step_polling({"poll_mode": "off", "poll_interval": 60})
        self.assertEqual(saved["data"], {**stored, "poll_mode": "off", "poll_interval": 60})

    async def test_connection_form_shows_stored_values_and_drops_an_empty_imei(self):
        handler, _ = _flow({"pin": "1234"})
        form = await handler.async_step_connection()
        self.assertEqual(form["fields"], {"port": 21443, "imei": "860000000000001", "pin": "1234", "pin2": const.DEFAULT_PIN2})
        saved = await handler.async_step_connection({"port": 21444, "imei": "  ", "pin": "1234", "pin2": "0000"})
        self.assertEqual(saved["data"], {"pin": "1234", "port": 21444, "pin2": "0000"})

    async def test_switching_proxy_mode_on_asks_for_the_cloud_address_before_saving(self):
        handler, _ = _flow({"proxy_mode": False})
        self.assertEqual((await handler.async_step_mode())["fields"], {"proxy_mode": False, "direct_control": False,
                                                                       "command_queue": False})
        step = await handler.async_step_mode({"proxy_mode": True, "direct_control": True})
        self.assertEqual((step["type"], step["step_id"]), ("form", "cloud"))
        saved = await handler.async_step_cloud({"upstream_host": "cloud.example", "upstream_port": 21123})
        self.assertEqual(saved["data"], {"proxy_mode": True, "direct_control": True,
                                         "upstream_host": "cloud.example", "upstream_port": 21123})
        handler, _ = _flow({"proxy_mode": True})                 # already on: saved at once
        self.assertEqual((await handler.async_step_mode({"proxy_mode": True, "direct_control": False}))["type"], "create_entry")

    async def test_legacy_commands_enabled_is_shown_as_direct_control(self):
        handler, _ = _flow({"commands_enabled": True})
        self.assertTrue((await handler.async_step_mode())["fields"]["direct_control"])

    async def test_combine_copy_validates_and_can_be_cleared(self):
        handler, _ = _flow({"combine_upstream": "example.org:20332"})
        bad = await handler.async_step_combine_copy({"combine_upstream": "no-port"})
        self.assertEqual(bad["errors"], {"combine_upstream": "invalid_combine_upstream"})
        self.assertEqual((await handler.async_step_combine_copy({}))["data"], {"combine_upstream": ""})

    async def test_maintenance_runs_actions_once_and_stores_only_the_log_flag(self):
        runtime = _Runtime()
        handler, entry = _flow({"log_downlink": False}, {"port": 21443, "learned_pin": "9999"}, runtime)
        saved = await handler.async_step_maintenance({"log_downlink": True, "read_tracker": True, "forget_learned_pin": True})
        self.assertEqual(saved["data"], {"log_downlink": True})
        self.assertEqual((runtime.read, runtime.learned_pin, entry.data), (1, None, {"port": 21443}))
        runtime = _Runtime()
        handler, entry = _flow({}, {"learned_pin": "9999"}, runtime)
        await handler.async_step_maintenance({"log_downlink": False})
        self.assertEqual((runtime.read, runtime.learned_pin, entry.data), (0, "9999", {"learned_pin": "9999"}))

    async def test_a_failed_read_is_shown_and_nothing_else_runs(self):
        runtime = _Runtime(fail=True)
        handler, entry = _flow({}, {"learned_pin": "9999"}, runtime)
        form = await handler.async_step_maintenance({"log_downlink": True, "read_tracker": True, "forget_learned_pin": True})
        self.assertEqual(form["errors"], {"read_tracker": "read_tracker_failed"})
        self.assertEqual(form["placeholders"], {"error": "Vehicle is offline"})
        self.assertEqual((runtime.learned_pin, entry.data, form["fields"]["log_downlink"]), ("9999", {"learned_pin": "9999"}, True))

    def test_every_step_and_field_is_translated(self):
        steps = {"init": [], "connection": ["port", "imei", "pin", "pin2"], "mode": ["proxy_mode", "direct_control", "command_queue"],
                 "polling": ["poll_mode", "poll_interval"], "cloud": ["upstream_host", "upstream_port"],
                 "combine_copy": ["combine_upstream"], "maintenance": ["log_downlink", "read_tracker", "forget_learned_pin"]}
        for name in ("strings.json", "translations/en.json", "translations/ru.json"):
            text = json.loads((VEGA / name).read_text(encoding="utf-8"))["options"]
            self.assertEqual(sorted(text["step"]), sorted(steps), name)
            self.assertEqual(sorted(text["step"]["init"]["menu_options"]), sorted(set(steps) - {"init"}), name)
            for step, fields in steps.items():
                self.assertTrue(text["step"][step]["title"], name)
                self.assertEqual(sorted(text["step"][step].get("data", {})), sorted(fields), f"{name} {step}")
            self.assertIn("{error}", text["error"]["read_tracker_failed"])


if __name__ == "__main__":
    unittest.main()
