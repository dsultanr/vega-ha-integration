"""Idle-session reaper: silent direct sessions must not hold sockets forever.

Run with: python3 -B -m unittest discover -s tests -p 'test_idle_reaper.py'
No test opens a socket.
"""
import asyncio
import importlib
from pathlib import Path
import sys
import tempfile
import time
import types
import unittest

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = "vega_reaper_tests"
pkg = types.ModuleType(PACKAGE)
pkg.__path__ = [str(ROOT / "custom_components" / "vega")]
sys.modules[PACKAGE] = pkg

_ha_before = {name: sys.modules.get(name) for name in ("homeassistant", "homeassistant.core", "homeassistant.exceptions")}
for name in ("homeassistant", "homeassistant.core", "homeassistant.exceptions"):
    sys.modules[name] = types.ModuleType(name)
sys.modules["homeassistant.core"].HomeAssistant = object
sys.modules["homeassistant.exceptions"].HomeAssistantError = type(
    "HomeAssistantError", (Exception,), {})

# Always replace const: another test in the same run may leave a homeassistant
# stub in sys.modules, which would make the real const.py fail on components.
const = types.ModuleType(PACKAGE + ".const")
const.DEFAULT_IMEI = "000000000000000"
const.ONLINE_TIMEOUT = 180
const.SENSOR_KEY_MAP = {}
const.DOWNLINK_EVENT = "vega_downlink"
sys.modules[const.__name__] = const

runtime_module = importlib.import_module(PACKAGE + ".runtime")
# Put back what was there: with Home Assistant installed, later tests of the run need the real modules.
for name, module in _ha_before.items():
    if module is None:
        sys.modules.pop(name, None)
    else:
        sys.modules[name] = module
VegaRuntime = runtime_module.VegaRuntime


class _Transport:
    def __init__(self):
        self.aborted = False

    def abort(self):
        self.aborted = True


class _Writer:
    def __init__(self, with_transport=True):
        self.transport = _Transport() if with_transport else None
        self.closed = False

    def close(self):
        self.closed = True


class _Session:
    def __init__(self, authenticated, last_seen):
        self.authenticated = authenticated
        self.last_seen = last_seen
        self.peer = ("198.51.100.7", 4000)
        self.writer = _Writer()


def _runtime(tmp):
    async def executor(fn, *a):
        return fn(*a)
    hass = types.SimpleNamespace(
        config=types.SimpleNamespace(path=lambda *p: str(Path(tmp, *p))),
        async_add_executor_job=executor)
    return VegaRuntime(hass, "test", 21443, "0000", "0000", 30)


class IdleReaperTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)

    def test_reaps_only_sessions_past_their_limit(self):
        rt = _runtime(self.temp.name)
        now = time.time()
        sessions = {
            "auth_old": _Session(True, now - 301),
            "auth_fresh": _Session(True, now - 299),
            "unauth_old": _Session(False, now - 61),
            "unauth_fresh": _Session(False, now - 59),
        }
        rt._vega_sessions = sessions
        closed = rt._reap_once()
        self.assertEqual(closed, 2)
        self.assertTrue(sessions["auth_old"].writer.transport.aborted)
        self.assertTrue(sessions["unauth_old"].writer.transport.aborted)
        self.assertFalse(sessions["auth_fresh"].writer.transport.aborted)
        self.assertFalse(sessions["unauth_fresh"].writer.transport.aborted)

    def test_falls_back_to_close_without_transport(self):
        rt = _runtime(self.temp.name)
        session = _Session(False, time.time() - 61)
        session.writer = _Writer(with_transport=False)
        rt._vega_sessions = {"old": session}
        self.assertEqual(rt._reap_once(), 1)
        self.assertTrue(session.writer.closed)

    async def test_loop_closes_and_stops_with_the_runtime(self):
        rt = _runtime(self.temp.name)
        rt._server = object()
        session = _Session(False, time.time() - 61)
        rt._vega_sessions = {"old": session}
        old_interval = runtime_module.REAP_INTERVAL_SEC
        runtime_module.REAP_INTERVAL_SEC = 0.01
        try:
            task = asyncio.create_task(rt._reap_idle_sessions())
            await asyncio.sleep(0.05)
            self.assertTrue(session.writer.transport.aborted)
            rt._server = None
            await asyncio.wait_for(task, 1.0)
        finally:
            runtime_module.REAP_INTERVAL_SEC = old_interval


if __name__ == "__main__":
    unittest.main()
