"""Queued direct commands, first-packet delivery, the IMEI guard and the poll order.

Run with: python3 -B -m unittest discover -s tests -p 'test_command_queue.py'
No test opens a socket. IMEIs are made up.
"""
import asyncio
import importlib
import json
import os
from pathlib import Path
import struct
import sys
import tempfile
import types
import unittest

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = "vega_queue_tests"
pkg = types.ModuleType(PACKAGE)
pkg.__path__ = [str(ROOT / "custom_components" / "vega")]
sys.modules[PACKAGE] = pkg

# Always replace homeassistant/const: another test in the same run may leave a
# stub in sys.modules, which would make the real const.py fail on components.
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
command_queue = importlib.import_module(PACKAGE + ".command_queue")
runtime_module = importlib.import_module(PACKAGE + ".runtime")
QueuedCommand = command_queue.QueuedCommand

IMEI = "860000000000001"
OTHER_IMEI = "860000000000002"
REMOTE = protocol.REMOTE_LEVEL_SETTING


class _Transport:
    def __init__(self):
        self.aborted = False

    def abort(self):
        self.aborted = True


class _Writer:
    def __init__(self):
        self.sent = bytearray()
        self.transport = _Transport()

    def get_extra_info(self, name):
        return ("tracker", 4000)

    def write(self, data):
        self.sent.extend(data)

    async def drain(self):
        pass

    def close(self):
        pass

    async def wait_closed(self):
        pass

    def frames(self):
        return list(protocol.iter_frames(bytearray(self.sent)))

    def commands(self):
        return [p for c, p in self.frames() if c == protocol.CMD_COMMAND]


class _Reader:
    def __init__(self):
        self.queue = asyncio.Queue()

    def feed(self, data):
        self.queue.put_nowait(data)

    async def read(self, n):
        return await self.queue.get()


def _runtime(tmp):
    async def executor(fn, *a):
        return fn(*a)
    hass = types.SimpleNamespace(
        config=types.SimpleNamespace(path=lambda *p: str(Path(tmp, *p))),
        async_add_executor_job=executor)
    rt = runtime_module.VegaRuntime(hass, IMEI, 21443, "0000", "0000", 30, direct_control=True)
    return rt


def _req(payload):
    return struct.unpack("<I", payload[:4])[0]


def _answer(req, subcmd=0x02, code=0):
    return protocol.build_frame(protocol.CMD_COMMAND_ANS, struct.pack("<IBB", req, subcmd, code))


AUTH_OK = protocol.build_frame(protocol.CMD_AUTORIZATION_ANS, b"\x01")


class PlanTests(unittest.TestCase):
    def test_request_number_is_kept_until_the_step_is_accepted(self):
        plan = QueuedCommand("lock", "Lock", command_queue.setting_steps(1349, 0, 1), now=1000)
        first = plan.req
        self.assertEqual(_req(plan.frame()[3:]), first)
        self.assertEqual(_req(plan.frame()[3:]), first)  # a retry repeats the number
        plan.advance(now=1000)
        self.assertTrue(plan.done)
        later = QueuedCommand("lock", "Lock", command_queue.setting_steps(1349, 0, 1), now=1001)
        self.assertGreater(later.req, first)  # the next command never reuses a number

    def test_remote_on_is_preceded_by_off(self):
        self.assertEqual(command_queue.setting_steps(REMOTE, 0, 1), [["set", REMOTE, 0, 0], ["set", REMOTE, 0, 1]])
        self.assertEqual(command_queue.setting_steps(REMOTE, 0, 0), [["set", REMOTE, 0, 0]])

    def test_pauses_and_rollback_of_a_raised_output(self):
        plan = QueuedCommand("preheat", "Прогрев", command_queue.direct_steps(4), now=1000)
        self.assertIsNone(plan.give_up(now=1000))
        plan.advance(now=1000)
        self.assertEqual(plan.not_before, 1001.0)
        plan.advance(now=1002)
        self.assertEqual(plan.not_before, 1002 + protocol.DIRECT_SCRIPT_PAUSE)
        self.assertTrue(plan.raised)
        rollback = plan.give_up(now=1003)
        self.assertEqual(rollback.steps, [["set", REMOTE, 0, 0]])
        self.assertGreater(rollback.req, plan.req)
        self.assertFalse(plan.accepted({"subcmd": 0x02, "result_code": 0}))  # a script answers with 0x01
        self.assertTrue(plan.accepted({"subcmd": 0x01, "result_code": 0}))
        plan.advance(now=1010)
        self.assertTrue(plan.done)
        self.assertIsNone(plan.give_up(now=1010))

    def test_survives_json(self):
        plan = QueuedCommand("preheat", "Прогрев", command_queue.direct_steps(4), now=1000)
        plan.advance(now=1000)
        copy = QueuedCommand.from_dict(json.loads(json.dumps(plan.to_dict())))
        self.assertEqual(copy.to_dict(), plan.to_dict())


class DeliveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        for name, value in (("QUEUE_REPLY_SEC", 0.03), ("QUEUE_WAIT_SEC", 0.05)):
            saved = getattr(runtime_module, name)
            setattr(runtime_module, name, value)
            self.addCleanup(setattr, runtime_module, name, saved)
        self.rt = _runtime(self.temp.name)
        self.addAsyncCleanup(self.rt.stop)

    async def _connect(self):
        reader, writer = _Reader(), _Writer()
        task = asyncio.create_task(self.rt._handle_vega(reader, writer, b""))
        await asyncio.sleep(0.01)
        return reader, writer, task

    async def _queue(self, steps):
        self.rt._queued = QueuedCommand("lock", "Lock", steps)
        await self.rt._save_queued()
        return self.rt._queued

    async def test_step_rides_behind_auth_and_is_repeated_after_auth_ok(self):
        plan = await self._queue(command_queue.setting_steps(1349, 0, 1))
        reader, writer, task = await self._connect()
        self.assertEqual([c for c, _ in writer.frames()], [protocol.CMD_AUTORIZATION, protocol.CMD_COMMAND])
        self.assertEqual(_req(writer.commands()[0]), plan.req)
        reader.feed(AUTH_OK)
        await asyncio.sleep(0.01)
        self.assertEqual(writer.commands(), [writer.commands()[0]] * 2)  # same frame, same number
        reader.feed(_answer(plan.req))
        await asyncio.sleep(0.01)
        self.assertIsNone(self.rt._queued)
        self.assertFalse(os.path.exists(self.rt._queued_path()))
        reader.feed(b"")
        await task

    async def test_unanswered_step_waits_for_the_next_connection_and_a_restart(self):
        plan = await self._queue(command_queue.setting_steps(1349, 0, 1))
        req = plan.req
        reader, writer, task = await self._connect()
        reader.feed(AUTH_OK)
        await asyncio.sleep(0.2)
        self.assertTrue(self.rt._queue_task.done())
        self.assertEqual({_req(p) for p in writer.commands()}, {req})
        reader.feed(b"")
        await task
        reader, writer, task = await self._connect()
        self.assertEqual(_req(writer.commands()[0]), req)
        reader.feed(b"")
        await task
        restarted = _runtime(self.temp.name)
        restarted._load_queued()
        self.assertEqual((restarted._queued.req, restarted._queued.idx), (req, 0))

    async def test_refused_script_lowers_the_raised_output(self):
        plan = await self._queue(command_queue.direct_steps(4))
        plan.advance()
        plan.advance()
        plan.not_before = 0
        reader, writer, task = await self._connect()
        reader.feed(AUTH_OK)
        await asyncio.sleep(0.01)
        reader.feed(_answer(plan.req, subcmd=0x01, code=1))
        await asyncio.sleep(0.01)
        self.assertEqual(self.rt._queued.steps, [["set", REMOTE, 0, 0]])
        last = writer.commands()[-1]
        self.assertEqual(last, protocol.build_set_setting_frame(self.rt._queued.req, REMOTE, 0, b"\x00")[3:-4])
        reader.feed(b"")
        await task

    async def test_offline_press_is_queued_and_saved(self):
        result = await self.rt._queue_command("lock", "Lock", command_queue.setting_steps(1349, 0, 1))
        self.assertEqual(result, {"success": True, "queued": True})
        self.assertTrue(os.path.exists(self.rt._queued_path()))
        with self.assertRaises(runtime_module.CommandError):  # a started plan is not replaced
            self.rt._queued.idx = 1
            await self.rt._queue_command("lock", "Lock", command_queue.setting_steps(1349, 0, 1))

    async def test_first_packet_carries_one_sensor_query_without_a_command(self):
        reader, writer, task = await self._connect()
        frames = writer.frames()
        self.assertEqual([c for c, _ in frames], [protocol.CMD_AUTORIZATION, protocol.CMD_COMMAND])
        self.assertEqual(frames[1][1][4], 0x03)  # query sensor
        reader.feed(b"")
        await task

    async def test_another_imei_on_this_port_is_dropped(self):
        reader, writer, task = await self._connect()
        reader.feed(AUTH_OK + protocol.build_frame(protocol.CMD_GET_DEV_INF_ANS, OTHER_IMEI.encode()))
        await asyncio.sleep(0.01)
        self.assertTrue(writer.transport.aborted)
        self.assertEqual(self.rt.imei, IMEI)
        reader.feed(b"")
        await task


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
