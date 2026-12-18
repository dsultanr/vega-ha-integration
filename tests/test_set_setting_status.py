"""A write is accepted only when the tracker answers status 01; 04 is a refusal.

Run with: python3 -B -m unittest discover -s tests -p 'test_set_setting_status.py'
The answers are the ones seen in captured exchanges: <req> 01 00 for 1341, 1347 and 1349.
"""
import asyncio
import importlib
from pathlib import Path
import struct
import sys
import types
import unittest

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = "vega_set_status_tests"
pkg = types.ModuleType(PACKAGE)
pkg.__path__ = [str(ROOT / "custom_components" / "vega")]
sys.modules[PACKAGE] = pkg
_ha_before = {name: sys.modules.get(name) for name in ("homeassistant", "homeassistant.core", "homeassistant.exceptions")}
for name in ("homeassistant", "homeassistant.core", "homeassistant.exceptions"):
    sys.modules[name] = types.ModuleType(name)
sys.modules["homeassistant.core"].HomeAssistant = object
sys.modules["homeassistant.exceptions"].HomeAssistantError = type("HomeAssistantError", (Exception,), {})
const = types.ModuleType(PACKAGE + ".const")
const.DEFAULT_IMEI = "000000000000000"
const.ONLINE_TIMEOUT = 180
const.SENSOR_KEY_MAP = {}
const.DOWNLINK_EVENT = "vega_downlink"
sys.modules[const.__name__] = const

protocol = importlib.import_module(PACKAGE + ".protocol")
runtime = importlib.import_module(PACKAGE + ".runtime")
# Put back what was there: with Home Assistant installed, later tests of the run need the real modules.
for name, module in _ha_before.items():
    if module is None:
        sys.modules.pop(name, None)
    else:
        sys.modules[name] = module


class _Writer:
    def __init__(self):
        self.sent = bytearray()

    def get_extra_info(self, name):
        return ("tracker", 4000)

    def write(self, data):
        self.sent.extend(data)

    async def drain(self):
        pass


class SetSettingStatusTests(unittest.IsolatedAsyncioTestCase):
    async def _write(self, session, status, timeout=1.0):
        task = asyncio.create_task(session.set_setting(1341, 0, b"\x01", timeout=timeout))
        await asyncio.sleep(0)
        if status is not None:
            (req, fut), = session.pending_requests.items()
            fut.set_result(protocol.parse_command_ans(struct.pack("<IBB", req, status, 0)))
        return await task

    async def test_direct_session(self):
        session = runtime.VegaSession(_Writer())
        self.assertTrue((await self._write(session, 0x01))["success"])
        refused = await self._write(session, 0x04)
        self.assertFalse(refused["success"])
        self.assertEqual(refused["result_code"], 4)
        self.assertFalse((await self._write(session, 0x06))["success"])
        self.assertFalse((await self._write(session, None, timeout=0.01))["success"])

    async def test_injection_session(self):
        session = runtime.InjectionSession(_Writer(), asyncio.Lock())
        self.assertTrue((await self._write(session, 0x01))["success"])
        self.assertFalse((await self._write(session, 0x04))["success"])


if __name__ == "__main__":
    unittest.main()
