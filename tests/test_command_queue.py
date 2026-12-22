"""The command queue: first-packet delivery, no blind repeat of a script, the 1341 rollback.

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
import time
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
REMOTE = protocol.REMOTE_LEVEL_SETTING
QUERY_SENSOR = 0x03  # the subcommand byte of a sensor query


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
    rt = runtime_module.VegaRuntime(hass, IMEI, 21443, "0000", "0000", 30, direct_control=True,
                                    command_queue=True)
    return rt


def _req(payload):
    return struct.unpack("<I", payload[:4])[0]


def _answer(req, subcmd=0x01, code=0):
    return protocol.build_frame(protocol.CMD_COMMAND_ANS, struct.pack("<IBB", req, subcmd, code))


AUTH_OK = protocol.build_frame(protocol.CMD_AUTORIZATION_ANS, b"\x01")


class PlanTests(unittest.TestCase):
    def test_request_numbers_are_kept_per_step_and_grow_between_plans(self):
        plan = QueuedCommand("remote_on", "Remote", command_queue.remote_steps(1), now=1000)
        first = plan.req
        self.assertEqual(_req(plan.frame()[3:]), first)
        self.assertEqual(_req(plan.frame()[3:]), first)  # a retry of a write repeats the number
        same_second = QueuedCommand("remote_on", "Remote", command_queue.remote_steps(1), now=1000, after=plan.seq)
        self.assertGreater(same_second.req, first)       # two plans in one second never share a number
        later = QueuedCommand("remote_on", "Remote", command_queue.remote_steps(1), now=1001)
        self.assertNotEqual(later.req, first)            # a plan with no predecessor takes the clock

    def test_remote_on_is_preceded_by_off(self):
        self.assertEqual(command_queue.remote_steps(1), [["set", REMOTE, 0, 0], ["set", REMOTE, 0, 1]])
        self.assertEqual(command_queue.remote_steps(0), [["set", REMOTE, 0, 0]])

    def test_only_01_00_is_success(self):
        self.assertTrue(QueuedCommand.accepted({"subcmd": 0x01, "result_code": 0}))
        self.assertFalse(QueuedCommand.accepted({"subcmd": 0x04, "result_code": 0}))  # a refused write
        self.assertFalse(QueuedCommand.accepted({"subcmd": 0x06, "result_code": 0}))
        self.assertFalse(QueuedCommand.accepted({"subcmd": 0x01, "result_code": 1}))

    def test_1341_counts_as_raised_once_sent_and_a_sent_script_is_unknown(self):
        plan = QueuedCommand("preheat", "Прогрев", command_queue.direct_steps(4), now=1000)
        self.assertIsNone(plan.give_up(now=1000))
        plan.advance(now=1000)
        self.assertEqual(plan.not_before, 1001.0)
        plan.mark_sent()                                 # 1341 = 1 went out, the answer is lost
        rollback = plan.give_up(now=1001)
        self.assertEqual(rollback.steps, [["set", REMOTE, 0, 0]])
        self.assertTrue(rollback.rollback)
        self.assertEqual(rollback.deadline, 1001 + command_queue.ROLLBACK_TTL_SEC)  # outlives the 5 minutes
        self.assertGreater(rollback.req, plan.req)
        plan.advance(now=1002)
        self.assertEqual(plan.not_before, 1002 + protocol.DIRECT_SCRIPT_PAUSE)
        self.assertTrue(plan.raised and plan.is_script and not plan.unknown)
        plan.mark_sent()
        self.assertTrue(plan.unknown)
        plan.advance(now=1010)
        self.assertTrue(plan.done)
        self.assertIsNone(plan.give_up(now=1010))

    def test_survives_json(self):
        plan = QueuedCommand("preheat", "Прогрев", command_queue.direct_steps(4), now=1000)
        plan.advance(now=1000)
        plan.mark_sent()
        copy = QueuedCommand.from_dict(json.loads(json.dumps(plan.to_dict())))
        self.assertEqual(copy.to_dict(), plan.to_dict())


def _at_script(plan):
    plan.advance()
    plan.mark_sent()
    plan.advance()
    plan.not_before = 0
    return plan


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

    async def _queue(self, steps, action="remote_on"):
        self.rt._queued = QueuedCommand(action, "Cmd", steps)
        await self.rt._save_queued()
        return self.rt._queued

    @staticmethod
    def _writes(writer):
        return [p for p in writer.commands() if p[4] != QUERY_SENSOR]

    async def test_write_rides_behind_auth_and_is_repeated_after_auth_ok(self):
        plan = await self._queue(command_queue.remote_steps(0))
        reader, writer, task = await self._connect()
        self.assertEqual([c for c, _ in writer.frames()], [protocol.CMD_AUTORIZATION, protocol.CMD_COMMAND])
        self.assertEqual(_req(writer.commands()[0]), plan.req)
        reader.feed(AUTH_OK)
        await asyncio.sleep(0.01)
        self.assertEqual(writer.commands(), [writer.commands()[0]] * 2)  # same level, same number
        reader.feed(_answer(plan.req))
        await asyncio.sleep(0.01)
        self.assertIsNone(self.rt._queued)
        self.assertFalse(os.path.exists(self.rt._queued_path()))
        reader.feed(b"")
        await task

    async def test_script_is_sent_once_and_without_an_answer_1341_is_lowered(self):
        plan = _at_script(await self._queue(command_queue.direct_steps(4), "preheat"))
        reader, writer, task = await self._connect()
        reader.feed(AUTH_OK)
        await asyncio.sleep(0.2)
        writes = self._writes(writer)
        scripts = [p for p in writes if p[4] == protocol.SUBCMD_RUN_CAN_SCRIPT]
        self.assertEqual(len(scripts), 1)                # not again after «PIN accepted», not on a timeout
        self.assertEqual(self.rt._queued.steps, [["set", REMOTE, 0, 0]])
        self.assertEqual(writes[-1][4:], protocol.build_set_setting_frame(1, REMOTE, 0, b"\x00")[7:-4])
        reader.feed(b"")
        await task

    async def test_a_script_sent_before_a_restart_is_not_sent_again(self):
        plan = _at_script(await self._queue(command_queue.direct_steps(4), "preheat"))
        plan.mark_sent()
        await self.rt._save_queued()
        restarted = _runtime(self.temp.name)
        self.addAsyncCleanup(restarted.stop)
        restarted._load_queued()
        self.rt = restarted
        reader, writer, task = await self._connect()
        reader.feed(AUTH_OK)
        await asyncio.sleep(0.1)
        self.assertFalse([p for p in self._writes(writer) if p[4] == protocol.SUBCMD_RUN_CAN_SCRIPT])
        self.assertEqual(self.rt._queued.steps, [["set", REMOTE, 0, 0]])
        reader.feed(b"")
        await task

    async def test_script_behind_an_unanswered_auth_is_not_sent_again(self):
        plan = _at_script(await self._queue(command_queue.direct_steps(4), "preheat"))
        reader, writer, task = await self._connect()     # no answer to AUTH at all
        await asyncio.sleep(0.2)
        self.assertEqual(len([p for p in self._writes(writer) if p[4] == protocol.SUBCMD_RUN_CAN_SCRIPT]), 1)
        self.assertEqual(self.rt._queued.steps, [["set", REMOTE, 0, 0]])
        reader.feed(b"")
        await task
        reader, writer, task = await self._connect()
        reader.feed(AUTH_OK)
        await asyncio.sleep(0.05)
        self.assertFalse([p for p in self._writes(writer) if p[4] == protocol.SUBCMD_RUN_CAN_SCRIPT])
        reader.feed(b"")
        await task

    async def test_1341_1_behind_an_unanswered_auth_is_lowered_on_expiry(self):
        plan = await self._queue(command_queue.direct_steps(4), "preheat")
        plan.advance()
        plan.not_before = 0
        reader, writer, task = await self._connect()     # 1341 = 1 rides behind AUTH, no answer to either
        await asyncio.sleep(0.2)
        self.assertTrue(plan.raised)
        plan.deadline = time.time() + 0.05
        self.rt._arm_expiry()
        await asyncio.sleep(0.15)
        self.assertEqual(self.rt._queued.steps, [["set", REMOTE, 0, 0]])
        reader.feed(b"")
        await task

    async def test_rollback_goes_out_with_the_ignition_on(self):
        self.rt._sensors["ignition"] = True
        plan = await self._queue(command_queue.direct_steps(4), "preheat")
        self.rt._queued = plan.give_up() or QueuedCommand("preheat", "откат", [["set", REMOTE, 0, 0]], rollback=True)
        rollback = self.rt._queued
        reader, writer, task = await self._connect()
        reader.feed(AUTH_OK)
        await asyncio.sleep(0.01)
        reader.feed(_answer(rollback.req))
        await asyncio.sleep(0.02)
        self.assertIsNone(self.rt._queued)
        reader.feed(b"")
        await task

    async def test_unanswered_write_waits_for_the_next_connection_and_a_restart(self):
        plan = await self._queue(command_queue.remote_steps(0))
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

    async def test_lost_answer_to_1341_1_still_lowers_it_when_the_plan_expires(self):
        plan = await self._queue(command_queue.direct_steps(4), "preheat")
        plan.advance()
        plan.not_before = 0
        reader, writer, task = await self._connect()
        reader.feed(AUTH_OK)
        await asyncio.sleep(0.2)                         # 1341 = 1 left unanswered
        self.assertIs(self.rt._queued, plan)
        plan.deadline = time.time() + 0.05
        self.rt._arm_expiry()                            # no new connection: the timer ends the plan
        await asyncio.sleep(0.15)
        self.assertEqual(self.rt._queued.steps, [["set", REMOTE, 0, 0]])
        reader.feed(b"")
        await task

    async def test_refused_write_answers_04_00_and_is_not_success(self):
        plan = await self._queue(command_queue.remote_steps(1))
        reader, writer, task = await self._connect()
        reader.feed(AUTH_OK)
        await asyncio.sleep(0.01)
        reader.feed(_answer(plan.req, subcmd=0x04, code=0))
        await asyncio.sleep(0.02)
        self.assertIsNone(self.rt._queued)               # dropped, nothing was raised
        self.assertEqual({_req(p) for p in writer.commands()}, {plan.req})
        reader.feed(b"")
        await task

    async def test_refused_script_lowers_the_raised_output(self):
        plan = _at_script(await self._queue(command_queue.direct_steps(4), "preheat"))
        reader, writer, task = await self._connect()
        reader.feed(AUTH_OK)
        await asyncio.sleep(0.01)
        reader.feed(_answer(plan.req, subcmd=0x01, code=1))
        await asyncio.sleep(0.01)
        self.assertEqual(self.rt._queued.steps, [["set", REMOTE, 0, 0]])
        reader.feed(b"")
        await task

    async def test_ignition_on_stops_the_plan_before_its_first_step(self):
        self.rt._sensors["ignition"] = True
        await self._queue(command_queue.direct_steps(4), "preheat")
        reader, writer, task = await self._connect()
        reader.feed(AUTH_OK)
        await asyncio.sleep(0.05)
        self.assertEqual(self._writes(writer), [])
        self.assertIsNone(self.rt._queued)
        reader.feed(b"")
        await task

    async def test_cancel_is_visible_and_lowers_a_raised_output(self):
        plan = await self._queue(command_queue.direct_steps(4), "preheat")
        self.assertEqual(self.rt.snapshot()["queued_command"], "Cmd (1/3)")
        self.assertTrue(self.rt.snapshot()["queued_command_active"])
        plan.advance()
        plan.mark_sent()
        await self.rt.async_cancel_queued()
        self.assertEqual(self.rt._queued.steps, [["set", REMOTE, 0, 0]])
        await self.rt.async_cancel_queued()              # the rollback itself can be cancelled too
        self.assertFalse(self.rt.snapshot()["queued_command_active"])
        with self.assertRaises(runtime_module.CommandError):
            await self.rt.async_cancel_queued()

    async def test_press_replaces_a_rollback_or_an_expired_plan_but_not_a_running_one(self):
        result = await self.rt._queue_command("remote_on", "Remote", command_queue.remote_steps(1))
        self.assertEqual(result, {"success": True, "queued": True})
        self.assertTrue(os.path.exists(self.rt._queued_path()))
        self.rt._queued.idx = 1
        with self.assertRaises(runtime_module.CommandError):
            await self.rt._queue_command("remote_on", "Remote", command_queue.remote_steps(1))
        old = self.rt._queued
        old.deadline = time.time() - 1                   # expired: no longer blocks
        await self.rt._queue_command("preheat", "Прогрев", command_queue.direct_steps(4))
        self.assertGreater(self.rt._queued.req, old.req)
        self.rt._queued = QueuedCommand("preheat", "Прогрев: откат 1341", [["set", REMOTE, 0, 0]])
        await self.rt._queue_command("preheat", "Прогрев", command_queue.direct_steps(4))
        self.assertEqual(self.rt._queued.steps[0], ["set", REMOTE, 0, 0])

    async def test_rollback_is_short_and_dropped_when_1341_is_written_past_the_queue(self):
        self.assertLessEqual(command_queue.ROLLBACK_TTL_SEC, 30 * 60)
        self.rt._queued = QueuedCommand("preheat", "Прогрев: откат 1341", [["set", REMOTE, 0, 0]], rollback=True)
        await self.rt._save_queued()
        await self.rt._drop_rollback("Remote On")
        self.assertIsNone(self.rt._queued)
        self.assertFalse(os.path.exists(self.rt._queued_path()))
        plan = await self._queue(command_queue.direct_steps(4), "preheat")
        await self.rt._drop_rollback("Remote On")        # a running command is not a rollback: kept
        self.assertIs(self.rt._queued, plan)

    async def test_first_packet_carries_a_sensor_query_only_with_the_option(self):
        reader, writer, task = await self._connect()
        frames = writer.frames()
        self.assertEqual([c for c, _ in frames], [protocol.CMD_AUTORIZATION, protocol.CMD_COMMAND])
        self.assertEqual(frames[1][1][4], QUERY_SENSOR)
        reader.feed(b"")
        await task
        self.rt.command_queue = False
        reader, writer, task = await self._connect()
        self.assertEqual([c for c, _ in writer.frames()], [protocol.CMD_AUTORIZATION])
        reader.feed(b"")
        await task


if __name__ == "__main__":
    unittest.main()
