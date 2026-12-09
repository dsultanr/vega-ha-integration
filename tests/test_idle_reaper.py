"""Idle-session reaper: silent direct sessions must not hold sockets forever.

Run with: python3 -B -m unittest discover -s tests -p 'test_idle_reaper.py'
No test opens a socket.
"""
import importlib
from pathlib import Path
import sys
import types
import unittest

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = "vega_reaper_tests"
pkg = types.ModuleType(PACKAGE)
pkg.__path__ = [str(ROOT / "custom_components" / "vega")]
sys.modules[PACKAGE] = pkg

for name in ("homeassistant", "homeassistant.core", "homeassistant.exceptions",
             "homeassistant.helpers"):
    module = types.ModuleType(name)
    if name != "homeassistant":
        module.__path__ = []
    sys.modules[name] = module
sys.modules["homeassistant.core"].HomeAssistant = object
sys.modules["homeassistant.core"].callback = lambda fn: fn
sys.modules["homeassistant.exceptions"].HomeAssistantError = type(
    "HomeAssistantError", (Exception,), {})

upd = types.ModuleType("homeassistant.helpers.update_coordinator")


class _Coordinator:
    def __class_getitem__(cls, item):
        return cls

    def __init__(self, *args, **kwargs):
        pass


upd.DataUpdateCoordinator = _Coordinator
sys.modules[upd.__name__] = upd
ev = types.ModuleType("homeassistant.helpers.event")
ev.async_call_later = lambda *args, **kwargs: (lambda: None)
sys.modules[ev.__name__] = ev

const = types.ModuleType(PACKAGE + ".const")
const.BLOCK_IGNITION = "ignition"
const.BLOCK_OFFLINE = "offline"
const.COMMAND_PENDING_TIMEOUT_SECONDS = 60
const.COMMAND_REFRESH_DELAYS = [1]
const.DEFAULT_IMEI = "000000000000000"
const.DOMAIN = "vega"
const.IGNITION_BLOCKED_COMMANDS = set()
sys.modules[const.__name__] = const

runtime = types.ModuleType(PACKAGE + ".runtime")
runtime.DATA_SILENCE_SEC = 300.0
runtime.VegaRuntime = type("VegaRuntime", (), {})
sys.modules[runtime.__name__] = runtime

coordinator_module = importlib.import_module(PACKAGE + ".coordinator")
VegaCoordinator = coordinator_module.VegaCoordinator


class _Writer:
    def __init__(self):
        self.closed = False

    def close(self):
        self.closed = True


class _Session:
    def __init__(self, authenticated, last_seen):
        self.authenticated = authenticated
        self.last_seen = last_seen
        self.peer = ("198.51.100.7", 4000)
        self.writer = _Writer()


class IdleReaperTests(unittest.TestCase):
    def test_reaps_only_sessions_past_their_limit(self):
        now = 10_000.0
        sessions = {
            "auth_old": _Session(True, now - 301),
            "auth_fresh": _Session(True, now - 299),
            "unauth_old": _Session(False, now - 61),
            "unauth_fresh": _Session(False, now - 59),
        }
        rt = types.SimpleNamespace(_vega_sessions=sessions)
        closed = VegaCoordinator._reap_once(rt, now)
        self.assertEqual(closed, 2)
        self.assertTrue(sessions["auth_old"].writer.closed)
        self.assertTrue(sessions["unauth_old"].writer.closed)
        self.assertFalse(sessions["auth_fresh"].writer.closed)
        self.assertFalse(sessions["unauth_fresh"].writer.closed)

    def test_empty_runtime_is_a_noop(self):
        rt = types.SimpleNamespace(_vega_sessions={})
        self.assertEqual(VegaCoordinator._reap_once(rt, 10_000.0), 0)


if __name__ == "__main__":
    unittest.main()
