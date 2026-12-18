"""Listener cleanup when a connection handler raises.

Run with: python3 -B -m unittest discover -s tests -p 'test_connection_cleanup.py'
No test opens a socket.
"""
import asyncio
import importlib
from pathlib import Path
import sys
import tempfile
import types
import unittest

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = "vega_cleanup_tests"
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
    def __init__(self):
        self.transport = _Transport()
        self.closed = False

    def get_extra_info(self, name):
        return ("198.51.100.7", 4000)

    def close(self):
        self.closed = True


class _Reader:
    async def read(self, n):
        return b""


def _runtime(tmp):
    async def executor(fn, *a):
        return fn(*a)
    hass = types.SimpleNamespace(
        config=types.SimpleNamespace(path=lambda *p: str(Path(tmp, *p))),
        async_add_executor_job=executor)
    return VegaRuntime(hass, "test", 21443, "0000", "0000", 30)


class ConnectionCleanupTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)

    async def test_handler_exception_aborts_the_socket(self):
        rt = _runtime(self.temp.name)

        async def boom(reader, writer):
            raise ConnectionResetError("peer reset")

        rt._handle_connection = boom
        writer = _Writer()
        await rt._tracked_connection(_Reader(), writer)
        self.assertTrue(writer.transport.aborted)
        self.assertNotIn(writer, rt._writers)

    async def test_cancellation_aborts_and_propagates(self):
        rt = _runtime(self.temp.name)

        async def cancel(reader, writer):
            raise asyncio.CancelledError

        rt._handle_connection = cancel
        writer = _Writer()
        with self.assertRaises(asyncio.CancelledError):
            await rt._tracked_connection(_Reader(), writer)
        self.assertTrue(writer.transport.aborted)
        self.assertNotIn(writer, rt._writers)

    async def test_normal_close_is_untouched(self):
        rt = _runtime(self.temp.name)

        async def ok(reader, writer):
            return

        rt._handle_connection = ok
        writer = _Writer()
        await rt._tracked_connection(_Reader(), writer)
        self.assertFalse(writer.transport.aborted)
        self.assertNotIn(writer, rt._writers)


if __name__ == "__main__":
    unittest.main()
