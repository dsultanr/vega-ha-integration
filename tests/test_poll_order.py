"""The poll order: a sensor left unanswered goes to the end of the next cycle.

Run with: python3 -B -m unittest discover -s tests -p 'test_poll_order.py'
No test opens a socket. IMEIs are made up.
"""
import asyncio
import importlib
from pathlib import Path
import sys
import tempfile
import types
import unittest

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = "vega_poll_order_tests"
pkg = types.ModuleType(PACKAGE)
pkg.__path__ = [str(ROOT / "custom_components" / "vega")]
sys.modules[PACKAGE] = pkg

# Always replace homeassistant/const: another test in the same run may leave a
# stub in sys.modules, which would make the real const.py fail on components.
_ha_before = {name: sys.modules.get(name) for name in ("homeassistant", "homeassistant.core", "homeassistant.exceptions")}
for name in ("homeassistant", "homeassistant.core", "homeassistant.exceptions"):
    sys.modules[name] = types.ModuleType(name)
sys.modules["homeassistant.core"].HomeAssistant = object
sys.modules["homeassistant.exceptions"].HomeAssistantError = type(
    "HomeAssistantError", (Exception,), {})
const = types.ModuleType(PACKAGE + ".const")
const.DEFAULT_IMEI = "000000000000000"
const.ONLINE_TIMEOUT = 180
const.SENSOR_KEY_MAP = {}
const.DOWNLINK_EVENT = "vega_downlink"
sys.modules[const.__name__] = const

protocol = importlib.import_module(PACKAGE + ".protocol")
runtime_module = importlib.import_module(PACKAGE + ".runtime")
# Put back what was there: with Home Assistant installed, later tests of the run need the real modules.
for name, module in _ha_before.items():
    if module is None:
        sys.modules.pop(name, None)
    else:
        sys.modules[name] = module

IMEI = "860000000000001"


def _runtime(tmp):
    async def executor(fn, *a):
        return fn(*a)
    hass = types.SimpleNamespace(
        config=types.SimpleNamespace(path=lambda *p: str(Path(tmp, *p))),
        async_add_executor_job=executor)
    rt = runtime_module.VegaRuntime(hass, IMEI, 21443, "0000", "0000", 30, direct_control=True)
    return rt



class _Session:
    def __init__(self, silent):
        self.silent = silent
        self.timeouts = 0
        self.asked = []

    async def query_sensor(self, sid, sub=0):
        self.asked.append(sid)
        if sid in self.silent:
            self.timeouts += 1
        return None


class PollOrderTests(unittest.IsolatedAsyncioTestCase):
    async def test_silent_sensors_go_to_the_end(self):
        with tempfile.TemporaryDirectory() as tmp:
            rt = _runtime(tmp)
            rt.poll_mode = runtime_module.POLL_MODE_ALL
            every = list(protocol.SENSOR_DEFS)
            session = _Session(set(every[:runtime_module.POLL_SILENT_LIMIT]))
            await rt._poll_sensors(session)
            self.assertEqual(session.asked, every[:runtime_module.POLL_SILENT_LIMIT])  # cycle cut short
            session.asked.clear()
            await rt._poll_sensors(session)
            self.assertEqual(session.asked[0], every[runtime_module.POLL_SILENT_LIMIT])
            self.assertEqual(sorted(session.asked), sorted(every))


if __name__ == "__main__":
    unittest.main()
