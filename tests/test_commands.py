"""Scenario codec and multi-record command saves, without a live tracker."""
import asyncio
import copy
import json
from pathlib import Path
import struct
import tempfile
import types
import unittest
from unittest.mock import AsyncMock, patch

from test_can_config import protocol, runtime_module, VegaRuntime, CommandError, FakeSession, SCENARIOS, SLOTS, document


def edit_document():
    return {"scenarios": [{"index": 3, **protocol.scenario_document(SCENARIOS[3])}],
            "scripts": [{"slot": 4, **document(4)}]}


def versions():
    return {**{f"4001/{i}": raw.hex() for i, raw in SCENARIOS.items()},
            **{f"5502/{i}": raw.hex() for i, raw in SLOTS.items()}}


class ScenarioCodecTests(unittest.TestCase):
    def test_all_25_records_roundtrip_including_disabled_condition_values(self):
        for index, raw in SCENARIOS.items():
            with self.subTest(index=index):
                self.assertEqual(protocol.build_scenario_from_dict(protocol.scenario_document(raw), raw), raw)

    def test_heating_and_cooling_include_output_one_and_clear_own_trigger(self):
        for index, output, slot in [(3, 7, 4), (5, 6, 2)]:
            actions = protocol.scenario_document(SCENARIOS[index])["actions"]
            self.assertEqual(actions, {"external_output_on": 1, "external_output_on_seconds": 0,
                                      "external_output_off": output, "external_output_off_seconds": 0, "can_script": slot})

    def test_unedited_actions_and_shared_selector_bits_are_preserved(self):
        raw = bytearray(SCENARIOS[3])
        raw[15:42] = bytes(range(1, 28))  # phone/SMS/physical outputs/photo
        raw[46:49] = b"\x55\xaa\xf0"
        raw[49] |= 3
        doc = protocol.scenario_document(raw)
        doc["actions"]["can_script"] = 0
        doc["actions"]["external_output_on"] = 2
        result = protocol.build_scenario_from_dict(doc, bytes(raw))
        self.assertEqual([i for i in range(50) if raw[i] != result[i]], [42, 49])
        self.assertEqual(result[49], 7)  # slot 0 plus original low two bits
        self.assertTrue(protocol.decode_scenario(result, 3)["has_other_actions"])

    def test_second_condition_keeps_its_position_and_disabling_clears_sensor(self):
        raw = bytearray(SCENARIOS[3])
        raw[:7] = bytes(7)
        struct.pack_into("<HfB", raw, 8, 1347, 0.0, 1)
        doc = protocol.scenario_document(raw)
        self.assertIsNone(doc["conditions"][0])
        self.assertEqual(protocol.build_scenario_from_dict(doc, bytes(raw)), raw)
        doc["conditions"][1] = None
        result = protocol.build_scenario_from_dict(doc, bytes(raw))
        self.assertEqual(result[8:15], bytes(7))

    def test_validation_rejects_bad_conditions_outputs_and_unknown_fields(self):
        baseline = protocol.scenario_document(SCENARIOS[3])
        cases = []
        for field, bad in [("external_output_on", 16), ("external_output_off", -1),
                           ("external_output_on_seconds", 256), ("external_output_off_seconds", True),
                           ("can_script", 8), ("can_script", True)]:
            d = copy.deepcopy(baseline); d["actions"][field] = bad; cases.append(d)
        for field, bad in [("sensor", 0), ("sensor", "1347"), ("comparison", "lesser"),
                           ("value", float("nan")), ("value", float("inf")), ("value", 1e100), ("value", True)]:
            d = copy.deepcopy(baseline); d["conditions"][0][field] = bad; cases.append(d)
        cases += [{**baseline, "match": "AND"}, {**baseline, "conditions": []}, {**baseline, "raw": "00"}]
        for d in cases:
            with self.subTest(doc=d), self.assertRaises(ValueError):
                protocol.build_scenario_from_dict(d, SCENARIOS[3])

    def test_off_command_includes_scenarios_without_can_action(self):
        scenarios = [protocol.decode_scenario(raw, i) for i, raw in SCENARIOS.items()]
        bindings = protocol.command_script_bindings(scenarios)
        # Scenarios 1, 10 and 11 wait for «1341 стал меньше 1», i.e. the climate off (1341 = 0).
        for action in ("preheat_off", "cooling_off"):
            self.assertEqual([r["scenario"] for r in bindings[action]["scenario_routes"]], [1, 10, 11])
            self.assertEqual(bindings[action]["slots"], [])
        # Output 1341 by itself is not a command of any factory profile.
        self.assertNotIn("remote_on", protocol.COMMAND_MAP)
        self.assertNotIn("remote_off", protocol.COMMAND_MAP)


class CommandSaveTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        async def executor(fn, *args): return fn(*args)
        hass = types.SimpleNamespace(config=types.SimpleNamespace(path=lambda *p: str(Path(self.temp.name, *p))),
                                     async_add_executor_job=executor)
        self.runtime = VegaRuntime(hass, "test", 21443, "0000", "0000", 30, direct_control=True)
        self.session = FakeSession()
        self.runtime._inject_session = self.session
        self.doc = edit_document()
        self.doc["scenarios"][0]["actions"]["external_output_on"] = 2
        self.doc["scripts"][0]["name"] = "Edited preheat"
        self.expected = versions()
        self.runtime._scenarios = [protocol.decode_scenario(raw, i) for i, raw in SCENARIOS.items()]
        self.runtime._scenario_read_at = "today"

    async def test_whole_command_is_backed_up_written_in_dependency_order_and_verified(self):
        response = await self.runtime.async_write_commands(self.doc, self.expected)
        self.assertEqual(response["written"], ["5502/4", "4001/3"])
        self.assertEqual([(sid, sub) for sid, sub, _ in self.session.writes], [(5502, 4), (4001, 3)])
        self.assertEqual(self.session.settings[4001, 3][42], 2)
        backup = json.loads(Path(self.temp.name, "vega", "command_backups_test.jsonl").read_text())
        self.assertEqual(backup["records"]["4001/3"]["before"], SCENARIOS[3].hex())
        self.assertEqual(backup["records"]["5502/4"]["before"], SLOTS[4].hex())
        cache = json.loads(Path(self.temp.name, "vega", "scenarios_test.json").read_text())
        self.assertEqual(next(s for s in cache if s["index"] == 3)["document"]["actions"]["external_output_on"], 2)

    async def test_unchanged_document_only_reads(self):
        response = await self.runtime.async_write_commands(edit_document(), self.expected)
        self.assertTrue(response["unchanged"])
        self.assertEqual(self.session.writes, [])

    async def test_changed_snapshot_aborts_every_write(self):
        self.session.settings[4001, 9] = bytes(50)
        with self.assertRaisesRegex(CommandError, "настройки изменились"):
            await self.runtime.async_write_commands(self.doc, self.expected)
        self.assertEqual(self.session.writes, [])
        self.assertIsNone(self.runtime.command_slot("preheat"))

    async def test_invalid_last_record_never_sends_first_record(self):
        self.doc["scripts"][0]["frames"][0]["data"] = "ff"
        with self.assertRaises(CommandError):
            await self.runtime.async_write_commands(self.doc, self.expected)
        self.assertEqual(self.session.reads, [])
        self.assertEqual(self.session.writes, [])

    async def test_missing_dependency_duplicate_record_and_missing_snapshot_rejected(self):
        for mutate in [lambda: self.expected.pop("5502/4"),
                       lambda: self.doc["scenarios"].append(self.doc["scenarios"][0]),
                       lambda: self.expected.pop("4001/3")]:
            self.doc = edit_document(); self.expected = versions(); mutate()
            with self.assertRaises(CommandError):
                await self.runtime.async_write_commands(self.doc, self.expected)
        self.assertEqual(self.session.reads, [])

    async def test_failed_first_write_stops_scenarios(self):
        self.session.mode = "mismatch"
        with patch.object(runtime_module.asyncio, "sleep", new=AsyncMock()):
            with self.assertRaisesRegex(CommandError, "Подтверждённые записи: нет"):
                await self.runtime.async_write_commands(self.doc, self.expected)
        self.assertEqual(len(self.session.writes), 1)
        self.assertEqual(self.session.settings[4001, 3], SCENARIOS[3])

    async def test_partial_failure_reports_verified_script_and_preserves_actual_scenario(self):
        set_setting = self.session.set_setting
        async def fail_scenario(sid, sub, data):
            self.session.mode = "mismatch" if sid == 4001 else "normal"
            return await set_setting(sid, sub, data)
        self.session.set_setting = fail_scenario
        with patch.object(runtime_module.asyncio, "sleep", new=AsyncMock()):
            with self.assertRaisesRegex(CommandError, "Подтверждённые записи: 5502/4"):
                await self.runtime.async_write_commands(self.doc, self.expected)
        self.assertEqual(len(self.session.writes), 2)
        self.assertEqual(self.session.settings[4001, 3], SCENARIOS[3])
        self.assertEqual(self.runtime.slot_name(4), "Edited preheat")
        self.assertEqual(self.runtime.command_bindings["preheat"]["status"], "unavailable")

    async def test_lost_acks_with_matching_readback_are_accepted_without_resend(self):
        self.session.mode = "lost_ack"
        response = await self.runtime.async_write_commands(self.doc, self.expected)
        self.assertTrue(response["verified"])
        self.assertEqual(len(self.session.writes), 2)

    async def test_readback_timeout_clears_slot_and_stops_further_writes(self):
        self.session.mode = "read_timeout"
        with patch.object(runtime_module.asyncio, "sleep", new=AsyncMock()):
            with self.assertRaisesRegex(CommandError, "нет ответа на чтение"):
                await self.runtime.async_write_commands(self.doc, self.expected)
        self.assertIsNone(self.runtime.slot_name(4))
        self.assertEqual(len(self.session.writes), 1)

    async def test_control_off_and_backup_failure_never_write(self):
        self.runtime.direct_control = False
        with self.assertRaises(CommandError):
            await self.runtime.async_write_commands(self.doc, self.expected)
        self.assertEqual(self.session.reads, [])
        self.runtime.direct_control = True
        with patch.object(self.runtime, "_backup_command_edit", side_effect=CommandError("backup failure")):
            with self.assertRaises(CommandError):
                await self.runtime.async_write_commands(self.doc, self.expected)
        self.assertEqual(self.session.writes, [])

    async def test_disable_control_between_records_stops_remaining_write(self):
        set_setting = self.session.set_setting
        async def disable(sid, sub, data):
            result = await set_setting(sid, sub, data)
            self.runtime.direct_control = False
            return result
        self.session.set_setting = disable
        with self.assertRaisesRegex(CommandError, "Подтверждённые записи: 5502/4"):
            await self.runtime.async_write_commands(self.doc, self.expected)
        self.assertEqual(len(self.session.writes), 1)

    async def test_change_between_preflight_and_write_is_not_overwritten(self):
        original_backup = self.runtime._backup_command_edit
        async def change(*args):
            await original_backup(*args)
            self.session.settings[5502, 4] = SLOTS[5]
        with patch.object(self.runtime, "_backup_command_edit", side_effect=change):
            with self.assertRaisesRegex(CommandError, "изменились перед записью"):
                await self.runtime.async_write_commands(self.doc, self.expected)
        self.assertEqual(self.session.writes, [])

    async def test_cancelled_write_invalidates_uncertain_record(self):
        async def cancel(*args): raise asyncio.CancelledError
        self.session.set_setting = cancel
        with self.assertRaises(asyncio.CancelledError):
            await self.runtime.async_write_commands(self.doc, self.expected)
        self.assertIsNone(self.runtime.slot_name(4))


# Scenarios of the factory ISpace_11092025 profile (ISpace_09072025 has the same ones): the same
# scripts in the same slots, started by other settings than on ISpace_4wd.
SCENARIOS_2025 = {i: bytes(50) for i in range(25)}
SCENARIOS_2025.update({i: bytes.fromhex(h) for i, h in {
    0: "e40433333b4100013e050000000001000000000000000000000000000000000000000000000000000000010f000000000000",
    1: "3f05000000000100000000000000000000000000000000000000000000000000000000000000000000000500000000000000",
    2: "3f050000803f0000000000000000000000000000000000000000000000000000000000000000000000000000050000000000",
    3: "4205000000000100000000000000000000000000000000000000000000000000000000000000000000000303000000000000",
    4: "4205000000000100000000000000000000000000000000000000000000000000000000000000000000000601000000000004",
    5: "4305000000000100000000000000000000000000000000000000000000000000000000000000000000000303000000000000",
    6: "4305000000000100000000000000000000000000000000000000000000000000000000000000000000000701000000000008",
    7: "4405000000000100000000000000000000000000000000000000000000000000000000000000000000000303000000000018",
    8: "4405000000000100000000000000000000000000000000000000000000000000000000000000000000000803000000000000",
    9: "4405000000000100000000000000000000000000000000000000000000000000000000000000000000000701000000000000",
    10: "4505000000000100000000000000000000000000000000000000000000000000000000000000000000000303000000000000",
    11: "4505000000000100000000000000000000000000000000000000000000000000000000000000000000000901000000000020",
    12: "e404000010410000000000000000000000000000000000000000000000000000000000000000000000000000010000000000",
}.items()})


class CommandResolutionTests(unittest.TestCase):
    """The setting a button writes comes from the tracker's scenarios, not from a fixed table."""

    def test_4wd_tracker_keeps_the_table_numbers(self):
        scenarios = [protocol.decode_scenario(raw, i) for i, raw in SCENARIOS.items()]
        resolved = protocol.resolve_commands(scenarios)
        for action, spec in protocol.COMMAND_MAP.items():
            with self.subTest(action=action):
                self.assertEqual((resolved[action]["setting_id"], resolved[action]["val"]), (spec["setting_id"], spec["val"]))

    def test_2025_profile_uses_its_own_numbers(self):
        scenarios = [protocol.decode_scenario(raw, i) for i, raw in SCENARIOS_2025.items()]
        resolved = protocol.resolve_commands(scenarios)
        self.assertEqual({a: resolved[a].get("setting_id") for a in ("lock", "unlock", "horn")},
                         {"lock": 1346, "unlock": 1347, "horn": 1349})
        self.assertTrue(all(resolved[a]["val"] == 1 and resolved[a]["source"] == "scenario" for a in ("lock", "unlock", "horn")))
        # 1346/1347 lock and unlock here, so the climate buttons must not send them.
        self.assertIn("Закрыть ЦЗ", resolved["cooling"]["error"])
        self.assertIn("Открыть ЦЗ", resolved["preheat"]["error"])
        # Nothing listens to 1341 on this profile.
        for action in ("cooling_off", "preheat_off"):
            self.assertIn("1341", resolved[action]["error"])
        bindings = protocol.command_script_bindings(scenarios)
        self.assertEqual((bindings["lock"]["setting_id"], bindings["lock"]["slots"], bindings["lock"]["status"]), (1346, [0], "single"))
        self.assertEqual((bindings["horn"]["setting_id"], bindings["horn"]["slots"], bindings["horn"]["table_setting_id"]), (1349, [7], 1348))
        self.assertEqual((bindings["cooling"]["resolved"], bindings["cooling"]["slots"], bindings["cooling"]["status"]), (False, [], "none"))

    def test_rebound_button_on_a_4wd_tracker_still_sends_its_number(self):
        raws = dict(SCENARIOS)
        unlock = bytearray(raws[9]); unlock[49] = 4 * (3 + 1); raws[9] = bytes(unlock)   # 1350 now runs slot 3
        resolved = protocol.resolve_commands([protocol.decode_scenario(raw, i) for i, raw in raws.items()])
        self.assertEqual((resolved["unlock"]["setting_id"], resolved["unlock"]["source"]), (1350, "table"))

    def test_unread_or_ambiguous_scenarios_resolve_nothing(self):
        scenarios = [protocol.decode_scenario(raw, i) for i, raw in SCENARIOS.items()]
        self.assertTrue(all("error" in r for r in protocol.resolve_commands(scenarios[:-1]).values()))
        self.assertTrue(all("error" in r for r in protocol.resolve_commands([]).values()))
        raws = dict(SCENARIOS_2025)
        extra = bytearray(raws[4]); struct.pack_into("<H", extra, 0, 1351); raws[13] = bytes(extra)   # slot 0 by 1346 and 1351
        resolved = protocol.resolve_commands([protocol.decode_scenario(raw, i) for i, raw in raws.items()])
        self.assertIn("несколько команд", resolved["lock"]["error"])


class DirectStartResolutionTests(unittest.TestCase):
    """ISpace_2WD_17072026: no scenario starts the climate scripts, the button starts them itself."""

    def setUp(self):
        self.scenarios = [protocol.decode_scenario(raw, i) for i, raw in SCENARIOS_2025.items()]
        self.scripts = {slot: next(iter(protocol.DIRECT_SCRIPT_REFERENCES[action]))
                        for action, slot in protocol.DIRECT_SCRIPT_SLOTS.items()}

    def test_reference_scripts_give_the_climate_buttons_a_direct_route(self):
        resolved = protocol.resolve_commands(self.scenarios, self.scripts)
        self.assertEqual(resolved["preheat"], {"setting_id": 1341, "sub_id": 0, "val": 1, "source": "direct", "slot": 4})
        self.assertEqual(resolved["cooling"], {"setting_id": 1341, "sub_id": 0, "val": 1, "source": "direct", "slot": 2})
        for action in ("preheat_off", "cooling_off"):
            self.assertEqual(resolved[action], {"setting_id": 1341, "sub_id": 0, "val": 0, "source": "direct"})
        # the scenario buttons are as before, and nothing is invented for Remote
        self.assertEqual({a: resolved[a]["setting_id"] for a in ("lock", "unlock", "horn")},
                         {"lock": 1346, "unlock": 1347, "horn": 1349})
        self.assertEqual(set(resolved), {*protocol.COMMAND_MAP, *protocol.OPTIONAL_SLOTS})
        self.assertTrue(all("error" in resolved[a] for a in protocol.OPTIONAL_SLOTS))   # slots 5 and 6 not given

    def test_another_script_in_the_slot_is_not_started(self):
        # ISpace_11092025: slot 2 is also a cooling script, with other frames
        other = bytearray(self.scripts[2]); other[20] ^= 1
        resolved = protocol.resolve_commands(self.scenarios, {**self.scripts, 2: bytes(other)})
        self.assertIn("error", resolved["cooling"])
        self.assertEqual(resolved["preheat"]["source"], "direct")
        self.assertEqual(resolved["cooling_off"]["source"], "direct")       # off is the same output
        resolved = protocol.resolve_commands(self.scenarios, {2: bytes(other)})
        self.assertTrue(all("error" in resolved[a] for a in ("preheat", "cooling", "preheat_off", "cooling_off")))

    def test_without_scripts_nothing_changes(self):
        self.assertEqual(protocol.resolve_commands(self.scenarios, {}), protocol.resolve_commands(self.scenarios))
        self.assertIn("error", protocol.resolve_commands(self.scenarios)["preheat"])

    def test_the_scenario_route_wins_and_a_profile_listening_to_1341_is_left_alone(self):
        scenarios = [protocol.decode_scenario(raw, i) for i, raw in SCENARIOS.items()]      # ISpace_4wd
        self.assertEqual(protocol.resolve_commands(scenarios, self.scripts), protocol.resolve_commands(scenarios))
        raws = dict(SCENARIOS_2025)
        extra = bytearray(raws[12]); struct.pack_into("<H", extra, 0, 1341); raws[13] = bytes(extra)
        resolved = protocol.resolve_commands([protocol.decode_scenario(raw, i) for i, raw in raws.items()], self.scripts)
        self.assertIn("error", resolved["preheat"])

    def test_run_script_frame(self):
        frame = protocol.build_run_can_script_frame(0x11223344, 4)
        self.assertEqual(next(protocol.iter_frames(bytearray(frame)))[1], bytes.fromhex("44332211430104"))


class OptionalButtonResolutionTests(unittest.TestCase):
    """Remote On/Off exist only where slots 5 and 6 of a 4WD profile hold the owner's own scripts."""

    def setUp(self):
        self.s2025 = [protocol.decode_scenario(raw, i) for i, raw in SCENARIOS_2025.items()]
        self.s4wd = [protocol.decode_scenario(raw, i) for i, raw in SCENARIOS.items()]

    def optional(self, scenarios, scripts):
        resolved = protocol.resolve_commands(scenarios, scripts)
        return {a: (resolved[a]["setting_id"], resolved[a]["val"], resolved[a]["source"], resolved[a]["slot"])
                for a in protocol.OPTIONAL_SLOTS if "setting_id" in resolved[a]}

    def test_own_scripts_in_slots_5_and_6_of_a_4wd_tracker_are_remote_on_and_off(self):
        self.assertEqual(self.optional(self.s4wd, dict(SLOTS)),        # the owner's tracker: RemoteOn, RemoteOff
                         {"remote_on": (1341, 1, "custom", 5), "remote_off": (1341, 0, "custom", 6)})
        self.assertEqual(self.optional(self.s4wd, {**SLOTS, 6: protocol.FACTORY_4WD_BOOT_SCRIPTS[6]}),
                         {"remote_on": (1341, 1, "custom", 5)})
        self.assertEqual(self.optional(self.s4wd, {}), {})
        empty = bytes(16) + protocol._EMPTY_SCRIPT_BODY
        self.assertEqual(self.optional(self.s4wd, {5: empty, 6: SLOTS[6]}), {})

    def test_factory_boot_scripts_and_profiles_without_1341_give_no_button(self):
        # with the factory script in slot 5, 1341 = 1 is what the Evolute app sends to open the boot
        self.assertEqual(self.optional(self.s4wd, protocol.FACTORY_4WD_BOOT_SCRIPTS), {})
        self.assertEqual(self.optional(self.s4wd, {**SLOTS, 5: protocol.FACTORY_4WD_BOOT_SCRIPTS[5]}), {})
        self.assertEqual(self.optional(self.s2025, dict(SLOTS)), {})
        # the base buttons do not depend on slots 5 and 6
        base = protocol.resolve_commands(self.s4wd)
        for scripts in ({}, dict(SLOTS), protocol.FACTORY_4WD_BOOT_SCRIPTS):
            resolved = protocol.resolve_commands(self.s4wd, scripts)
            self.assertEqual({a: resolved[a] for a in protocol.COMMAND_MAP}, {a: base[a] for a in protocol.COMMAND_MAP})
        self.assertNotIn("trunk_open", base)


class DirectStartSendTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        async def executor(fn, *args): return fn(*args)
        hass = types.SimpleNamespace(config=types.SimpleNamespace(path=lambda *p: str(Path(self.temp.name, *p))),
                                     async_add_executor_job=executor)
        self.runtime = VegaRuntime(hass, "test", 21443, "0000", "0000", 30, direct_control=True)
        self.session = FakeSession()
        self.session.settings.update({(4001, i): raw for i, raw in SCENARIOS_2025.items()})
        for action, slot in protocol.DIRECT_SCRIPT_SLOTS.items():
            self.session.settings[5502, slot] = next(iter(protocol.DIRECT_SCRIPT_REFERENCES[action]))
        self.log, self.script_ok, self.refuse = [], True, None
        async def set_setting(sid, sub, data):
            self.log.append(("set", sid, data[0]))
            return {"success": self.refuse != (sid, data[0])}
        async def run_can_script(slot):
            self.log.append(("script", slot))
            return {"success": self.script_ok}
        self.session.set_setting, self.session.run_can_script = set_setting, run_can_script
        self.runtime._inject_session = self.session
        sleep = patch.object(runtime_module.asyncio, "sleep", AsyncMock())
        self.sleep = sleep.start(); self.addCleanup(sleep.stop)
        await self.runtime.async_read_can_scripts()
        self.session.reads.clear()

    async def test_preheat_and_cooling_raise_1341_then_start_their_script(self):
        await self.runtime.async_send_command("preheat")
        self.assertEqual(self.session.reads, [(5502, 4)])                   # the script is checked again
        self.assertEqual(self.log, [("set", 1341, 0), ("set", 1341, 1), ("script", 4)])
        self.assertEqual([c.args[0] for c in self.sleep.await_args_list], [1.0, protocol.DIRECT_SCRIPT_PAUSE])
        self.log.clear()
        await self.runtime.async_send_command("cooling")
        self.assertEqual(self.log, [("set", 1341, 0), ("set", 1341, 1), ("script", 2)])
        self.log.clear()
        await self.runtime.async_send_command("preheat_off")
        await self.runtime.async_send_command("cooling_off")
        self.assertEqual(self.log, [("set", 1341, 0), ("set", 1341, 0)])
        self.assertEqual((self.runtime.command_slot("preheat"), self.runtime.command_slot("cooling")), (4, 2))
        self.log.clear()
        await self.runtime.async_send_command("lock")
        self.assertEqual(self.log, [("set", 1346, 1)])

    async def test_a_second_start_while_one_runs_is_refused_and_writes_nothing(self):
        gate = asyncio.Event()
        async def slow(_delay): await gate.wait()
        self.sleep.side_effect = slow
        first = asyncio.ensure_future(self.runtime.async_send_command("preheat"))
        await asyncio.wait({first}, timeout=0.05)             # asyncio.sleep is patched; let the first start reach its pause
        self.assertFalse(first.done())
        with self.assertRaisesRegex(CommandError, "предыдущий запуск ещё выполняется"):
            await self.runtime.async_send_command("cooling")
        gate.set(); await first
        self.assertEqual(self.log, [("set", 1341, 0), ("set", 1341, 1), ("script", 4)])

    async def test_optional_buttons_are_decided_only_on_a_complete_read(self):
        self.assertTrue(self.runtime.optional_commands_known)
        self.runtime._can_scripts = [s for s in self.runtime._can_scripts if s["slot"] != 5]
        self.assertFalse(self.runtime.optional_commands_known)
        self.runtime._command_scenarios = []
        self.assertFalse(self.runtime.optional_commands_known)

    async def test_a_refused_script_lowers_the_output_again(self):
        self.script_ok = False
        with self.assertRaisesRegex(CommandError, "не запустил скрипт слота 4"):
            await self.runtime.async_send_command("preheat")
        self.assertEqual(self.log, [("set", 1341, 0), ("set", 1341, 1), ("script", 4), ("set", 1341, 0)])

    async def test_a_refused_output_starts_no_script(self):
        self.refuse = (1341, 1)
        with self.assertRaisesRegex(CommandError, "not accepted"):
            await self.runtime.async_send_command("cooling")
        self.assertEqual(self.log, [("set", 1341, 0), ("set", 1341, 1), ("set", 1341, 0)])

    async def test_a_script_changed_on_the_tracker_is_not_started(self):
        changed = bytearray(self.session.settings[5502, 4]); changed[30] ^= 1
        self.session.settings[5502, 4] = bytes(changed)
        with self.assertRaisesRegex(CommandError, "скрипт слота 4 в трекере изменился"):
            await self.runtime.async_send_command("preheat")
        self.assertEqual(self.log, [])

    async def test_remote_on_and_off_on_a_4wd_tracker_with_own_scripts(self):
        self.session.settings.update({(4001, i): raw for i, raw in SCENARIOS.items()})
        self.session.settings.update({(5502, i): raw for i, raw in SLOTS.items()})
        await self.runtime.async_read_can_scripts()                           # the owner's tracker: RemoteOn / RemoteOff
        await self.runtime.async_send_command("remote_on")
        await self.runtime.async_send_command("remote_off")
        self.assertEqual(self.log, [("set", 1341, 0), ("set", 1341, 1), ("set", 1341, 0)])
        self.assertEqual((self.runtime.command_slot("remote_on"), self.runtime.command_slot("remote_off")), (5, 6))
        self.session.settings.update({(5502, slot): raw for slot, raw in protocol.FACTORY_4WD_BOOT_SCRIPTS.items()})
        await self.runtime.async_read_can_scripts()                           # a factory ISpace_4wd
        self.log.clear()
        for action in ("remote_on", "remote_off"):
            with self.assertRaisesRegex(CommandError, "недоступна"):
                await self.runtime.async_send_command(action)
        with self.assertRaisesRegex(CommandError, "Unknown Vega command"):
            await self.runtime.async_send_command("trunk_open")
        self.assertEqual(self.log, [])

    async def test_with_the_queue_option_an_offline_climate_start_is_queued_after_a_check_of_the_saved_script(self):
        self.runtime._inject_session = None                                   # direct mode, tracker not connected
        with self.assertRaisesRegex(CommandError, "offline"):                 # the option is off by default
            await self.runtime.async_send_command("preheat")
        self.runtime.command_queue = True
        with self.assertRaisesRegex(CommandError, "offline"):                 # a lock is never queued
            await self.runtime.async_send_command("lock")
        with patch.object(runtime_module, "QUEUE_WAIT_SEC", 0.01):
            self.assertEqual(await self.runtime.async_send_command("preheat"), {"success": True, "queued": True})
            self.assertEqual(self.runtime._queued.steps, [["set", 1341, 0, 0], ["set", 1341, 0, 1], ["script", 4]])
            self.runtime._queued = None
            self.runtime._can_scripts = [{**s, "raw": "00" * protocol.CAN_SCRIPT_SIZE} if s["slot"] == 4 else s
                                         for s in self.runtime._can_scripts]
            with self.assertRaisesRegex(CommandError, "недоступна"):            # a changed saved copy starts nothing
                await self.runtime.async_send_command("preheat")
        self.assertIsNone(self.runtime._queued)
        self.assertEqual(self.log, [])

    async def test_a_session_that_cannot_start_scripts_refuses_before_any_write(self):
        del self.session.run_can_script
        with self.assertRaisesRegex(CommandError, "напрямую не запускается"):
            await self.runtime.async_send_command("preheat")
        self.assertEqual(self.log, [])


class CommandSendTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        async def executor(fn, *args): return fn(*args)
        hass = types.SimpleNamespace(config=types.SimpleNamespace(path=lambda *p: str(Path(self.temp.name, *p))),
                                     async_add_executor_job=executor)
        self.runtime = VegaRuntime(hass, "test", 21443, "0000", "0000", 30, direct_control=True)
        self.session = FakeSession()
        async def set_setting(sid, sub, data):
            self.session.writes.append((sid, sub, data)); return {"success": True}
        self.session.set_setting = set_setting
        self.runtime._inject_session = self.session

    async def test_first_enable_reads_once_then_commands_use_the_trackers_numbers(self):
        self.session.settings.update({(4001, i): raw for i, raw in SCENARIOS_2025.items()})
        # Nothing is read by a button press: without scenarios the command is refused.
        with self.assertRaisesRegex(CommandError, "Сценарии трекера не прочитаны.*Прочитать из трекера"):
            await self.runtime.async_send_command("lock")
        self.assertEqual((self.session.reads, self.session.writes), ([], []))
        self.assertTrue(await self.runtime.async_prime_command_scenarios(attempts=1))
        self.assertEqual(self.session.reads, [(4001, i) for i in range(25)])
        await self.runtime.async_send_command("lock")
        await self.runtime.async_send_command("horn")
        self.assertEqual(self.session.writes, [(1346, 0, b"\x01"), (1349, 0, b"\x01")])
        self.assertEqual(len(self.session.reads), 25)                      # commands never read
        self.assertTrue(await self.runtime.async_prime_command_scenarios(attempts=1))
        self.assertEqual(len(self.session.reads), 25)                      # already known: not read again
        with self.assertRaisesRegex(CommandError, "Охлаждение.*недоступна.*Закрыть ЦЗ"):
            await self.runtime.async_send_command("cooling")
        with self.assertRaisesRegex(CommandError, "Remote ON.*недоступна"):
            await self.runtime.async_send_command("remote_on")
        with self.assertRaisesRegex(CommandError, "Unknown Vega command"):
            await self.runtime.async_send_command("trunk")
        self.assertEqual(len(self.session.writes), 2)
        self.assertEqual(self.runtime.command_bindings["lock"]["setting_id"], 1346)

    async def test_scenarios_survive_a_restart_and_follow_read_from_tracker(self):
        await self.runtime.async_prime_command_scenarios(attempts=1)        # 4WD fixtures
        self.runtime.load_scripts()                                         # as after a restart
        self.assertEqual(len(self.runtime._command_scenarios), 25)
        self.session.reads.clear()
        await self.runtime.async_send_command("lock")
        self.assertEqual((self.session.reads, self.session.writes), ([], [(1349, 0, b"\x01")]))
        # The profile was changed outside HA; "Прочитать из трекера" picks the new numbers up.
        self.session.settings.update({(4001, i): raw for i, raw in SCENARIOS_2025.items()})
        await self.runtime.async_send_command("lock")
        self.assertEqual(self.session.writes[-1], (1349, 0, b"\x01"))      # still the saved state
        await self.runtime.async_read_can_scripts()
        await self.runtime.async_send_command("lock")
        self.assertEqual(self.session.writes[-1], (1346, 0, b"\x01"))

    async def test_failed_read_keeps_buttons_and_unconfirmed_scenario_write_blocks_them(self):
        await self.runtime.async_prime_command_scenarios(attempts=1)
        del self.session.settings[4001, 7]
        await self.runtime.async_read_can_scripts()                         # scenarios unreadable now
        await self.runtime.async_send_command("lock")                       # tracker unchanged: still allowed
        self.assertEqual(self.session.writes, [(1349, 0, b"\x01")])
        self.runtime._scenario_write_pending = True                         # a 4001 write went out...
        self.runtime._scenario_read_at = None                               # ...and was not confirmed
        await self.runtime._persist_scenarios()
        with self.assertRaisesRegex(CommandError, "не прочитаны"):
            await self.runtime.async_send_command("lock")
        self.runtime.load_scripts()
        self.assertEqual(self.runtime._command_scenarios, [])

    async def test_first_enable_without_a_session_or_with_direct_control_off_reads_nothing(self):
        self.runtime._inject_session = None
        with patch.object(runtime_module.asyncio, "sleep", new=AsyncMock()):
            self.assertFalse(await self.runtime.async_prime_command_scenarios(attempts=2))
        self.runtime._inject_session = self.session
        self.runtime.direct_control = False
        self.assertFalse(await self.runtime.async_prime_command_scenarios(attempts=1))
        self.assertEqual(self.session.reads, [])


if __name__ == "__main__":
    unittest.main()
