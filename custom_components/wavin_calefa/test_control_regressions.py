"""Standalone control regression tests: python3 <this file>. No live writes."""
import ast
import asyncio
import importlib.util
import json
import logging
import math
from pathlib import Path
import runpy
import sys
import unittest
from unittest.mock import AsyncMock
from types import SimpleNamespace

ROOT = Path(__file__).parent


class MemoryStore:
    values = {}

    def __init__(self, hass, version, key, **kwargs):
        self.key = key

    async def async_load(self):
        return self.values.get(self.key)

    async def async_save(self, value):
        self.values[self.key] = value.copy()


def load_class(filename, classname):
    tree = ast.parse((ROOT / filename).read_text())
    tree.body = [ast.ImportFrom(module='__future__', names=[ast.alias(name='annotations')], level=0)] + [
        node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == classname
    ]
    env = runpy.run_path(str(ROOT / 'const.py'))
    env.update(asyncio=asyncio, Store=MemoryStore, callback=lambda f: f,
               LOGGER=logging.getLogger('regression'),
               async_track_state_change_event=lambda *args: lambda: None)
    import time
    import math
    env['time'] = time
    env['math'] = math
    env['json'] = json
    exec(compile(ast.fix_missing_locations(tree), filename, 'exec'), env)
    return env[classname]


def load_function(filename, name, **extra):
    """Load one function plus the module-level constants it relies on."""
    tree = ast.parse((ROOT / filename).read_text())
    tree.body = [ast.ImportFrom(module='__future__', names=[ast.alias(name='annotations')], level=0)] + [
        node for node in tree.body
        if isinstance(node, ast.Assign)
        or (isinstance(node, ast.FunctionDef) and node.name == name)
    ]
    env = runpy.run_path(str(ROOT / 'const.py'))
    env.update(callback=lambda f: f, **extra)
    exec(compile(ast.fix_missing_locations(tree), filename, 'exec'), env)
    return env[name]


Demand = load_class('demand.py', 'WavinCalefaDemandTracker')
Standby = load_class('auto_standby.py', 'WavinCalefaAutoStandbyManager')
DOMAIN = runpy.run_path(str(ROOT / 'const.py'))['DOMAIN']


class Controls(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        MemoryStore.values.clear()
        self.entry = SimpleNamespace(entry_id='test', options={
            'auto_standby_enabled': True,
            'heat_call_climate_entities': ['climate.test'],
            'heat_call_restart_delay_minutes': 0,
        })
        self.coordinator = SimpleNamespace(
            data={'standby': 0},
            last_update_success=True, async_add_listener=lambda *args: lambda: None,
            async_write_holding_registers=AsyncMock(),
            async_write_holding_register=AsyncMock())
        self.demand = Demand(SimpleNamespace(), self.entry)
        self.demand.evaluate_demand = lambda: (True, True)
        self.demand.evaluate_all_warm = lambda: (True, False)

    async def test_owned_standby_survives_new_manager(self):
        first = Standby(SimpleNamespace(), self.entry, self.coordinator, self.demand)
        await first._async_engage()
        self.coordinator.data['standby'] = 1
        second = Standby(SimpleNamespace(), self.entry, self.coordinator, self.demand)
        await second.async_setup()
        self.coordinator.async_write_holding_register.assert_awaited_with(26, 0)
        self.assertFalse(second._engaged)
        self.assertFalse((await second._store.async_load())['engaged'])

    async def test_unowned_standby_is_released_for_real_demand(self):
        self.coordinator.data['standby'] = 1
        manager = Standby(SimpleNamespace(), self.entry, self.coordinator, self.demand)
        await manager.async_setup()
        self.coordinator.async_write_holding_register.assert_awaited_with(26, 0)

    async def test_not_all_warm_releases_owned_standby_immediately(self):
        self.entry.options['heat_call_restart_delay_minutes'] = 30
        self.demand.evaluate_demand = lambda: (True, False)
        self.demand.evaluate_all_warm = lambda: (True, False)
        manager = Standby(SimpleNamespace(), self.entry, self.coordinator, self.demand)
        await manager._async_engage()
        self.coordinator.data['standby'] = 1
        self.coordinator.async_write_holding_register.reset_mock()
        await manager._async_evaluate()
        self.coordinator.async_write_holding_register.assert_awaited_once_with(26, 0)
        self.assertFalse(manager._engaged)

    async def test_near_target_radiator_breaks_standby_without_debounce(self):
        """A room inside the hysteresis band still needs standby released."""
        self.entry.options.update({
            'heat_call_hysteresis': 0.5,
            'heat_call_restart_delay_minutes': 30,
        })
        tracker = Demand(SimpleNamespace(states={
            'climate.test': SimpleNamespace(
                state='heat', attributes={
                    'current_temperature': 21.7,
                    'temperature': 22.0,
                    'hvac_action': 'idle',
                }),
        }), self.entry)
        self.assertEqual(tracker.evaluate_demand(), (True, False))
        self.assertEqual(tracker.evaluate_all_warm(), (True, False))

        manager = Standby(SimpleNamespace(), self.entry, self.coordinator, tracker)
        await manager._async_engage()
        self.coordinator.data['standby'] = 1
        self.coordinator.async_write_holding_register.reset_mock()
        await manager._async_evaluate()
        self.coordinator.async_write_holding_register.assert_awaited_once_with(26, 0)
        self.assertFalse(manager._engaged)

    async def test_better_thermostat_subthreshold_pulse_does_not_reset_warm_delay(self):
        self.entry.options['heat_call_valve_threshold'] = 5.0
        tracker = Demand(SimpleNamespace(states={
            'climate.test': SimpleNamespace(
                state='heat', attributes={
                    'current_temperature': 22.0,
                    'temperature': 22.0,
                    'hvac_action': 'heating',
                    'calibration_balance': json.dumps({
                        'climate.valve_one': {'valve%': 4},
                        'climate.valve_two': {'valve%': 0},
                    }),
                }),
        }), self.entry)
        self.assertEqual(tracker.evaluate_demand(), (True, False))
        self.assertEqual(tracker.evaluate_all_warm(), (True, True))

    async def test_better_thermostat_open_valve_is_real_demand(self):
        self.entry.options['heat_call_valve_threshold'] = 5.0
        tracker = Demand(SimpleNamespace(states={
            'climate.test': SimpleNamespace(
                state='heat', attributes={
                    'current_temperature': 22.0,
                    'temperature': 22.0,
                    'hvac_action': 'heating',
                    'calibration_balance': {'climate.valve': {'valve%': 6}},
                }),
        }), self.entry)
        self.assertEqual(tracker.evaluate_demand(), (True, True))
        self.assertEqual(tracker.evaluate_all_warm(), (True, False))

    async def test_generic_heating_action_remains_fail_safe(self):
        tracker = Demand(SimpleNamespace(states={
            'climate.test': SimpleNamespace(
                state='heat', attributes={
                    'current_temperature': 22.0,
                    'temperature': 22.0,
                    'hvac_action': 'heating',
                }),
        }), self.entry)
        self.assertEqual(tracker.evaluate_demand(), (True, True))
        self.assertEqual(tracker.evaluate_all_warm(), (True, False))

    async def test_valve_demand_releases_standby_without_restart_delay(self):
        self.entry.options.update({
            'heat_call_climate_entities': [],
            'heat_call_valve_entities': ['binary_sensor.radiator_valve'],
            'heat_call_restart_delay_minutes': 30,
        })
        tracker = Demand(SimpleNamespace(states={
            'binary_sensor.radiator_valve': SimpleNamespace(state='on'),
        }), self.entry)
        manager = Standby(SimpleNamespace(), self.entry, self.coordinator, tracker)
        await manager._async_engage()
        self.coordinator.data['standby'] = 1
        self.coordinator.async_write_holding_register.reset_mock()
        await manager._async_evaluate()
        self.coordinator.async_write_holding_register.assert_awaited_once_with(26, 0)

    async def test_valve_only_configuration_is_a_demand_source(self):
        self.entry.options.update({
            'heat_call_climate_entities': [],
            'heat_call_valve_entities': ['sensor.radiator_valve'],
        })
        tracker = Demand(SimpleNamespace(states={
            'sensor.radiator_valve': SimpleNamespace(state='35'),
        }), self.entry)
        self.assertTrue(tracker.has_demand_sources)
        self.assertEqual(tracker.evaluate_demand(), (True, True))
        self.assertEqual(tracker.evaluate_all_warm(), (True, False))

    async def test_unavailable_configured_valve_invalidates_standby_data(self):
        self.entry.options['heat_call_valve_entities'] = ['sensor.radiator_valve']
        tracker = Demand(SimpleNamespace(states={
            'climate.test': SimpleNamespace(
                state='heat', attributes={
                    'current_temperature': 22.0,
                    'temperature': 22.0,
                    'hvac_action': 'idle',
                }),
            'sensor.radiator_valve': SimpleNamespace(state='unavailable'),
        }), self.entry)
        self.assertEqual(tracker.evaluate_demand(), (False, False))
        self.assertEqual(tracker.evaluate_all_warm(), (False, True))

    async def test_manual_choice_clears_saved_ownership(self):
        manager = Standby(SimpleNamespace(), self.entry, self.coordinator, self.demand)
        await manager._async_engage()
        await manager.async_manual_standby(True)
        self.assertFalse(manager._engaged)
        self.assertFalse((await manager._store.async_load())['engaged'])

    async def test_concurrent_standby_evaluations_only_engage_once(self):
        self.demand.evaluate_demand = lambda: (True, False)
        self.demand.evaluate_all_warm = lambda: (True, True)
        self.entry.options['auto_standby_delay_minutes'] = 0
        async def write(address, value):
            await asyncio.sleep(0)
            self.coordinator.data['standby'] = value
        self.coordinator.async_write_holding_register.side_effect = write
        manager = Standby(SimpleNamespace(), self.entry, self.coordinator, self.demand)
        await asyncio.gather(*(manager._async_evaluate() for _ in range(20)))
        self.assertEqual(self.coordinator.async_write_holding_register.await_count, 1)

    async def test_settled_heating_circuit_skips_warm_delay(self):
        self.demand.evaluate_demand = lambda: (True, False)
        self.demand.evaluate_all_warm = lambda: (True, True)
        self.entry.options['auto_standby_delay_minutes'] = 15
        self.coordinator.data.update(
            standby=0, itc_pump_demand=0, itc_pump_status=0,
            cvv_valve_position=0.0)
        manager = Standby(SimpleNamespace(), self.entry, self.coordinator, self.demand)

        await manager._async_evaluate()

        self.coordinator.async_write_holding_register.assert_awaited_once_with(26, 1)
        self.assertTrue(manager._engaged)

    async def test_running_heating_circuit_keeps_warm_delay(self):
        self.demand.evaluate_demand = lambda: (True, False)
        self.demand.evaluate_all_warm = lambda: (True, True)
        self.entry.options['auto_standby_delay_minutes'] = 15
        self.coordinator.data.update(
            standby=0, itc_pump_demand=1, itc_pump_status=1,
            cvv_valve_position=8.0)
        manager = Standby(SimpleNamespace(), self.entry, self.coordinator, self.demand)

        await manager._async_evaluate()

        self.coordinator.async_write_holding_register.assert_not_awaited()
        self.assertIsNotNone(manager._warm_since)
        self.assertFalse(manager._engaged)

    async def test_missing_standby_read_does_not_forget_ownership(self):
        manager = Standby(SimpleNamespace(), self.entry, self.coordinator, self.demand)
        await manager._async_engage()
        self.demand.evaluate_demand = lambda: (True, False)
        self.demand.evaluate_all_warm = lambda: (True, True)
        self.coordinator.data.pop('standby')
        await manager._async_evaluate()
        self.assertTrue(manager._engaged)

    async def test_late_safe_stop_clears_latched_fault(self):
        manager = Standby(SimpleNamespace(), self.entry, self.coordinator, self.demand)
        manager._pumpstop_error = True
        manager._engaged = True
        self.coordinator.data.update(
            standby=1, itc_pump_demand=0, itc_pump_status=0,
            cvv_valve_position=0.0)
        await manager._async_check_pumpstop_safe()
        self.assertTrue(manager._pumpstop_confirmed)
        self.assertFalse(manager._pumpstop_error)

    async def test_running_pump_keeps_real_fault_latched(self):
        manager = Standby(SimpleNamespace(), self.entry, self.coordinator, self.demand)
        manager._pumpstop_error = True
        manager._engaged = True
        self.coordinator.data.update(
            standby=1, itc_pump_demand=0, itc_pump_status=1,
            cvv_valve_position=0.0, ch_state=1)
        await manager._async_check_pumpstop_safe()
        self.assertFalse(manager._pumpstop_confirmed)
        self.assertTrue(manager._pumpstop_error)

    async def test_circulating_pump_behind_closed_valve_is_not_a_fault(self):
        """Calefa may keep the radiator pump running in standby with the valve shut."""
        self.demand.evaluate_demand = lambda: (True, False)
        self.demand.evaluate_all_warm = lambda: (True, True)
        manager = Standby(SimpleNamespace(), self.entry, self.coordinator, self.demand)
        await manager._async_engage()
        self.coordinator.data.update(
            standby=1, itc_pump_demand=1, itc_pump_status=1,
            cvv_valve_position=0.0, ch_state=0)
        self.coordinator.async_write_holding_register.reset_mock()

        await manager._async_evaluate()

        self.assertTrue(manager.pumpstop_confirmed)
        self.assertFalse(manager.fault)
        self.assertTrue(manager.pump_circulating)
        self.assertEqual(manager.status_text(True), 'Standby aktiv, pumpe cirkulerer')
        self.coordinator.async_write_holding_register.assert_not_awaited()

        self.coordinator.data.update(itc_pump_demand=0, itc_pump_status=0)
        await manager._async_evaluate()
        self.assertFalse(manager.pump_circulating)
        self.assertEqual(manager.status_text(True), 'Standby aktiv')

    async def test_latched_fault_clears_once_heating_circuit_stops(self):
        manager = Standby(SimpleNamespace(), self.entry, self.coordinator, self.demand)
        manager._pumpstop_error = True
        manager._engaged = True
        self.coordinator.data.update(
            standby=1, itc_pump_demand=1, itc_pump_status=1,
            cvv_valve_position=0.0, ch_state=0)
        await manager._async_check_pumpstop_safe()
        self.assertTrue(manager._pumpstop_confirmed)
        self.assertFalse(manager._pumpstop_error)

    async def test_open_valve_still_counts_as_running_heat(self):
        manager = Standby(SimpleNamespace(), self.entry, self.coordinator, self.demand)
        await manager._async_engage()
        manager._pumpstop_next_retry_at = 0
        self.coordinator.data.update(
            standby=1, itc_pump_demand=1, itc_pump_status=1,
            cvv_valve_position=12.0, ch_state=0)
        await manager._async_check_pumpstop_safe()
        self.assertFalse(manager._pumpstop_confirmed)

    async def test_binary_afterheat_blocks_standby(self):
        self.entry.options['heat_call_climate_entities'] = []
        self.entry.options['heat_call_valve_entities'] = ['binary_sensor.afterheat']
        self.entry.options['heat_call_sensor_rooms'] = 'sensor.room:22'
        tracker = Demand(SimpleNamespace(states={
            'binary_sensor.afterheat': SimpleNamespace(state='on'),
            'sensor.room': SimpleNamespace(state='23'),
        }), self.entry)
        self.assertEqual(tracker.evaluate_demand(), (True, True))
        self.assertEqual(tracker.evaluate_all_warm(), (True, False))

    async def test_sensor_room_target_can_follow_input_number(self):
        self.entry.options['heat_call_climate_entities'] = []
        self.entry.options['heat_call_sensor_rooms'] = (
            'sensor.bathroom:input_number.bathroom_target'
        )
        states = {
            'sensor.bathroom': SimpleNamespace(state='20.2'),
            'input_number.bathroom_target': SimpleNamespace(state='20'),
        }
        tracker = Demand(SimpleNamespace(states=states), self.entry)
        self.assertEqual(tracker.sensor_rooms, [
            ('sensor.bathroom', 'input_number.bathroom_target')
        ])
        self.assertEqual(tracker.evaluate_demand(), (True, False))
        self.assertEqual(tracker.evaluate_all_warm(), (True, True))

        states['input_number.bathroom_target'].state = '22'
        self.assertEqual(tracker.evaluate_demand(), (True, True))
        self.assertEqual(tracker.evaluate_all_warm(), (True, False))

    async def test_unavailable_sensor_room_target_fails_safe(self):
        self.entry.options['heat_call_climate_entities'] = []
        self.entry.options['heat_call_sensor_rooms'] = (
            'sensor.bathroom:input_number.bathroom_target'
        )
        tracker = Demand(SimpleNamespace(states={
            'sensor.bathroom': SimpleNamespace(state='21'),
            'input_number.bathroom_target': SimpleNamespace(state='unavailable'),
        }), self.entry)
        self.assertEqual(tracker.evaluate_demand(), (False, False))
        self.assertEqual(tracker.evaluate_all_warm(), (False, True))

    async def test_one_dead_room_sensor_is_ignored(self):
        """A single offline room must not stall automatic standby."""
        self.entry.options['heat_call_climate_entities'] = ['climate.a', 'climate.b']
        self.entry.options['heat_call_sensor_rooms'] = 'sensor.bath:23'
        states = {
            'climate.a': SimpleNamespace(state='heat', attributes={
                'current_temperature': 22.1, 'temperature': 22.0, 'hvac_action': 'idle'}),
            'climate.b': SimpleNamespace(state='heat', attributes={
                'current_temperature': 21.0, 'temperature': 21.0, 'hvac_action': 'idle'}),
            'sensor.bath': SimpleNamespace(state='unavailable'),
        }
        tracker = Demand(SimpleNamespace(states=states), self.entry)
        self.assertEqual(tracker.evaluate_demand(), (True, False))
        self.assertEqual(tracker.evaluate_all_warm(), (True, True))
        self.assertEqual(tracker.missing_sources, ['sensor.bath'])

        states['climate.b'].attributes['current_temperature'] = 20.0
        self.assertEqual(tracker.evaluate_demand(), (True, True))
        self.assertEqual(tracker.evaluate_all_warm(), (True, False))

        states['sensor.bath'] = SimpleNamespace(state='22.4')
        self.assertEqual(tracker.evaluate_all_warm(), (True, False))
        self.assertEqual(tracker.missing_sources, [])

    async def test_most_rooms_dead_fails_safe(self):
        self.entry.options['heat_call_climate_entities'] = ['climate.a', 'climate.b']
        self.entry.options['heat_call_sensor_rooms'] = 'sensor.bath:23'
        tracker = Demand(SimpleNamespace(states={
            'climate.a': SimpleNamespace(state='heat', attributes={
                'current_temperature': 22.1, 'temperature': 22.0, 'hvac_action': 'idle'}),
            'climate.b': SimpleNamespace(state='unavailable', attributes={}),
            'sensor.bath': SimpleNamespace(state='unavailable'),
        }), self.entry)
        self.assertEqual(tracker.evaluate_demand(), (False, False))
        self.assertEqual(tracker.evaluate_all_warm()[0], False)

    async def test_waiting_and_pumpstop_countdowns_are_bounded(self):
        manager = Standby(SimpleNamespace(), self.entry, self.coordinator, self.demand)
        manager.runtime_enabled = True
        manager.data_valid = True
        manager.all_warm = True
        manager.demand = False
        manager._warm_since = __import__('time').time() - 60
        self.entry.options['auto_standby_delay_minutes'] = 15
        self.assertTrue(839 <= manager.warm_delay_remaining_seconds() <= 840)
        self.assertIn('nedtællingen', manager.status_description(True))

        manager.standby_engaged = True
        manager._pumpstop_started_at = __import__('time').time() - 60
        self.assertTrue(239 <= manager.pumpstop_remaining_seconds() <= 240)
        self.assertIn('Venter på', manager.status_description(True))


class FakeDeviceRegistry:
    def __init__(self, devices):
        self.devices = devices
        self.updates = []

    def async_update_device(self, device_id, **changes):
        self.updates.append((device_id, changes))


def device(device_id, identifier, via_device_id=None, domain=DOMAIN):
    return SimpleNamespace(
        id=device_id, identifiers={(domain, identifier)}, via_device_id=via_device_id)


class DeviceLinking(unittest.TestCase):
    def link(self, devices):
        registry = FakeDeviceRegistry(devices)
        fake_dr = SimpleNamespace(
            async_get=lambda hass: registry,
            async_entries_for_config_entry=lambda reg, entry_id: reg.devices)
        link = load_function('entity_helpers.py', 'async_link_control_devices', dr=fake_dr)
        link(SimpleNamespace(), SimpleNamespace(entry_id='test'))
        return registry.updates

    def test_control_subdevices_link_to_main_unit(self):
        updates = self.link([
            device('unit', 'test'),
            device('heating', 'test_heating'),
            device('room', 'test_room', via_device_id='unit'),
            device('foreign', 'test_dhw', domain='other_domain'),
        ])
        self.assertEqual(updates, [('heating', {'via_device_id': 'unit'})])

    def test_linking_waits_for_main_unit(self):
        self.assertEqual(self.link([device('heating', 'test_heating')]), [])

    def test_no_deprecated_via_device_keyword(self):
        # via_device is deprecated from Home Assistant 2026.8, removed in 2027.8.
        offenders = [
            f'{path.name}:{node.lineno}'
            for path in sorted(ROOT.glob('*.py'))
            for node in ast.walk(ast.parse(path.read_text()))
            if isinstance(node, ast.keyword) and node.arg == 'via_device'
        ]
        self.assertEqual(offenders, [])


# -- automatic return limit ------------------------------------------------
def load_module(filename):
    spec = importlib.util.spec_from_file_location(Path(filename).stem, ROOT / filename)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


RC = load_module('return_control.py')


def load_learning():
    """brake_learning.py imports from its package; hand it return_control."""
    source = (ROOT / 'brake_learning.py').read_text().replace('from .return_control', 'from return_control')
    module = type(sys)('brake_learning')
    sys.modules['brake_learning'] = module
    exec(compile(source, 'brake_learning.py', 'exec'), module.__dict__)
    return module


BL = load_learning()


def unit(**changes):
    """One reading of a unit that is heating normally."""
    return {'source_inlet_temperature': 70.0, 'source_return_temperature': 41.4,
            'cvv_return_temperature': 40.0, 'cvv_valve_position': 40, 'standby': 0,
            'domestic_cold_water_flow': 0, 'return_limiter_mode': 2,
            'return_limiter_max_temperature': 40.0, **changes}


def follow(calc, start, hours, limit=40.0, target=25.0, **changes):
    now = start
    while now < start + hours * 3600:
        now += 30
        calc.observe(now, unit(**changes), limit, target)
    return now


class ReturnLimit(unittest.TestCase):
    def test_limit_follows_the_supply(self):
        hot, cold = RC.ReturnLimitCalculator(), RC.ReturnLimitCalculator()
        follow(hot, 0, 3)
        follow(cold, 0, 3, source_inlet_temperature=64.0)
        self.assertAlmostEqual(hot.ideal(25, 35, 46), 43.6, places=1)
        self.assertAlmostEqual(cold.ideal(25, 35, 46), 37.6, places=1)

    def test_raises_only_when_heat_is_held_back(self):
        calc = RC.ReturnLimitCalculator()
        now = follow(calc, 0, 2, cvv_return_temperature=33.0, source_return_temperature=34.4)
        self.assertIsNone(calc.next_limit(now, 40, 25, 35, 46))
        now = follow(calc, now, 0.2)
        self.assertEqual(calc.next_limit(now, 40, 25, 35, 46), 41)

    def test_one_degree_at_a_time_and_not_too_often(self):
        calc = RC.ReturnLimitCalculator()
        now = follow(calc, 0, 2)
        calc.changed_at = now - 1800
        self.assertIsNone(calc.next_limit(now, 40, 25, 35, 46))
        calc.changed_at = now - 3600
        self.assertEqual(calc.next_limit(now, 40, 25, 35, 46), 41)
        self.assertEqual(calc.next_limit(now, 46, 25, 35, 46), 45)

    def test_no_flapping_around_the_ideal_limit(self):
        calc = RC.ReturnLimitCalculator()
        now = follow(calc, 0, 3)  # ideal 43.6
        self.assertIsNone(calc.next_limit(now, 43, 25, 35, 46))
        self.assertIsNone(calc.next_limit(now, 44, 25, 35, 46))

    def test_hot_water_and_standstill_do_not_count(self):
        calc = RC.ReturnLimitCalculator()
        now = follow(calc, 0, 2)
        supply, offset = calc.supply, calc.offset
        now = follow(calc, now, 0.3, source_inlet_temperature=50.0,
                     source_return_temperature=20.0, domestic_cold_water_flow=600)
        now = follow(calc, now, 0.3, source_inlet_temperature=45.0, cvv_valve_position=0)
        self.assertEqual((calc.supply, calc.offset), (supply, offset))
        now = follow(calc, now, 1, cvv_valve_position=0)
        self.assertFalse(calc.ready(now))

    def test_meter_correction_tightens_and_is_bounded(self):
        calc = RC.ReturnLimitCalculator()
        energy, volume, now = 1000.0, 100.0, 0.0
        for _ in range(24 * 10):
            now = follow(calc, now, 1)
            energy += 5
            volume += 5 / 20 / RC.WATER_KWH_PER_M3_K  # metered cooling 20
            calc.add_meter(now, 2030, energy, volume)
        self.assertAlmostEqual(calc.recent_cooling(now), 20, places=1)
        self.assertAlmostEqual(calc.year_cooling(), 20, places=1)
        self.assertEqual(calc.correction, -3.0)

    def test_single_meter_glitch_is_ignored(self):
        calc = RC.ReturnLimitCalculator()
        for hour in range(30):
            calc.add_meter(hour * 3600, 2030, 1000 + 5 * hour, 100 + 0.2 * hour)
        rows, year = list(calc.meter), dict(calc.year)
        calc.add_meter(29.5 * 3600, 2030, 3, 1)
        calc.add_meter(29.6 * 3600, 2030, 99999, 101)
        self.assertEqual((calc.meter, calc.year), (rows, year))
        for minute in range(0, 120, 10):  # a new meter stays different
            calc.add_meter(31 * 3600 + minute * 60, 2030, 3, 1)
        self.assertEqual(calc.meter[-1][1], 3)
        self.assertEqual(calc.year['energy'], 3)

    def test_share_of_heating_time_held_back(self):
        calc = RC.ReturnLimitCalculator()
        self.assertIsNone(calc.held_back_share())
        now = follow(calc, 0, 6)
        now = follow(calc, now, 6, cvv_return_temperature=35.0)
        now = follow(calc, now, 6, cvv_valve_position=0)
        self.assertAlmostEqual(calc.held_back_share(), 50, delta=0.5)
        follow(calc, now, 30, cvv_return_temperature=35.0)
        self.assertEqual(calc.held_back_share(), 0)

    def test_survives_damaged_storage(self):
        for saved in (None, 5, {'meter': [[1]], 'offset': 'x', 'year': {'year': 1}}):
            calc = RC.ReturnLimitCalculator.from_dict(saved)
            self.assertEqual((calc.meter, calc.offset), ([], RC.OFFSET_DEFAULT))
        calc = RC.ReturnLimitCalculator()
        calc.add_meter(10, 2030, 5, 5)
        self.assertEqual(
            RC.ReturnLimitCalculator.from_dict(json.loads(json.dumps(calc.as_dict()))), calc)

    def test_quick_down_after_a_sudden_drop_in_supply(self):
        slow, quick = RC.ReturnLimitCalculator(), RC.ReturnLimitCalculator()
        for calc in slow, quick:
            now = follow(calc, 0, 3, limit=43.0, cvv_return_temperature=43.0,
                         source_return_temperature=44.4)
            calc.changed_at = now - 7200
            self.assertIsNone(calc.next_limit(now, 43, 25, 35, 46, quick=True))
            later = follow(calc, now, 0.25, limit=43.0, source_inlet_temperature=60.0,
                           cvv_return_temperature=43.0, source_return_temperature=44.4)
        self.assertIsNone(slow.next_limit(later, 43, 25, 35, 46))
        self.assertEqual(quick.next_limit(later, 43, 25, 35, 46, quick=True), 41)
        quick.changed_at = later - 300  # not again within ten minutes
        self.assertIsNone(quick.next_limit(later, 41, 25, 35, 46, quick=True))
        # A small drop is left to the calm control.
        calm = RC.ReturnLimitCalculator()
        now = follow(calm, 0, 3, limit=43.0)
        now = follow(calm, now, 1, limit=43.0, source_inlet_temperature=68.0)
        calm.changed_at = now - 1200
        self.assertIsNone(calm.next_limit(now, 43, 25, 35, 46, quick=True))

    def test_quick_down_never_raises_again_while_fast_supply_is_still_cold(self):
        calc = RC.ReturnLimitCalculator()
        now = follow(calc, 0, 4, limit=46.0, source_inlet_temperature=70.0,
                     cvv_return_temperature=46.0, source_return_temperature=47.4)
        # Sudden drop to 59 C: quick_down steps down, while slow supply lags behind.
        now = follow(calc, now, 0.7, limit=46.0, source_inlet_temperature=59.0,
                     cvv_return_temperature=46.0, source_return_temperature=47.4)
        # After quick_down reached 37 C and an hour passed, slow ideal is still > 39 C,
        # while fast_ideal is ~35 C (no longer 3 K below 37, so quick_down stops).
        # The slow filter must NOT raise the limit back up while fast_ideal is cold.
        now = follow(calc, now, 1.0, limit=37.0, source_inlet_temperature=59.0,
                     cvv_return_temperature=38.0, source_return_temperature=39.4)
        calc.changed_at = now - 7200
        self.assertGreater(calc.ideal(23, 35, 46), 39.0)
        self.assertIsNone(calc.next_limit(now, 37, 23, 35, 46, quick=True))
        # supply_fast survives storage.
        restored = RC.ReturnLimitCalculator.from_dict(json.loads(json.dumps(calc.as_dict())))
        self.assertAlmostEqual(restored.supply_fast, calc.supply_fast)

    def test_meter_correction_does_not_wind_up_at_ceiling_or_floor(self):
        # At ceiling (46 C) with high cooling: positive correction must not wind up.
        high_calc = RC.ReturnLimitCalculator()
        energy, volume, now = 1000.0, 100.0, 0.0
        for _ in range(48):
            for _ in range(120):
                now += 30
                high_calc.observe(
                    now,
                    unit(source_inlet_temperature=72.0, cvv_return_temperature=46.0,
                         source_return_temperature=47.4),
                    46.0, 23.0, 35.0, 46.0,
                )
            energy += 5
            volume += 5 / 28 / RC.WATER_KWH_PER_M3_K  # 28 K > 23 K
            high_calc.add_meter(now, 2030, energy, volume)
        self.assertEqual(high_calc.correction, 0.0)
        # A prior negative correction is allowed to unwind back to 0, but not above 0.
        high_calc.correction = -0.5
        for _ in range(20):
            for _ in range(120):
                now += 30
                high_calc.observe(
                    now,
                    unit(source_inlet_temperature=72.0, cvv_return_temperature=46.0,
                         source_return_temperature=47.4),
                    46.0, 23.0, 35.0, 46.0,
                )
            energy += 5
            volume += 5 / 28 / RC.WATER_KWH_PER_M3_K
            high_calc.add_meter(now, 2030, energy, volume)
        self.assertEqual(high_calc.correction, 0.0)

        # At floor (35 C) with low cooling: negative correction must not wind up.
        low_calc = RC.ReturnLimitCalculator()
        energy, volume, now = 1000.0, 100.0, 0.0
        for _ in range(48):
            for _ in range(120):
                now += 30
                low_calc.observe(
                    now,
                    unit(source_inlet_temperature=56.0, cvv_return_temperature=35.0,
                         source_return_temperature=36.4),
                    35.0, 23.0, 35.0, 46.0,
                )
            energy += 5
            volume += 5 / 19 / RC.WATER_KWH_PER_M3_K  # 19 K < 23 K
            low_calc.add_meter(now, 2030, energy, volume)
        self.assertEqual(low_calc.correction, 0.0)

    def history(self, days, cooling, energy=12000.0, volume=600.0, per_day=40.0):
        """Daily readings up to `energy`/`volume`, oldest first."""
        rows = []
        for day in range(days, 0, -1):
            used = per_day * day
            rows.append([1e9 - day * 86400, energy - used,
                         volume - used / cooling / RC.WATER_KWH_PER_M3_K])
        return rows

    def test_old_meter_readings_give_the_yearly_averages(self):
        calc = RC.ReturnLimitCalculator()
        self.assertFalse(calc.seed(1e9, 2030, 0, self.history(100, 22)))  # no live reading yet
        calc.add_meter(1e9, 2030, 12000.0, 600.0)
        rows = self.history(200, 22)
        rows[50][1] = 3.0  # one reading that cannot be right
        self.assertTrue(calc.seed(1e9, 2030, 1e9 - 90 * 86400, rows))
        self.assertAlmostEqual(calc.long_cooling(), 22, places=1)
        self.assertAlmostEqual(calc.long_time() / 86400, 200, places=0)
        self.assertAlmostEqual(calc.year_cooling(), 22, places=1)
        self.assertAlmostEqual(calc.year['since'], 1e9 - 90 * 86400)
        self.assertEqual(RC.ReturnLimitCalculator.from_dict(calc.as_dict()).long, calc.long)
        # Readings in another unit, or from another meter, are not used.
        other = RC.ReturnLimitCalculator()
        other.add_meter(1e9, 2030, 12000.0, 600.0)
        self.assertFalse(other.seed(1e9, 2030, 0, [[row[0], row[1] / 1000, row[2]] for row in rows]))
        self.assertFalse(other.seed(1e9, 2030, 0, [[row[0], row[1] * 1000, row[2]] for row in rows]))
        self.assertIsNone(other.long_cooling())

    def test_catches_up_only_when_the_year_is_behind_and_known(self):
        calc = RC.ReturnLimitCalculator()
        calc.add_meter(1e9, 2030, 12000.0, 600.0)
        calc.seed(1e9, 2030, 0, self.history(200, 22))
        self.assertEqual(calc.catch_up(25, 2), 2.0)      # 3.5 missing, at most 2
        self.assertEqual(calc.catch_up(22.5, 5), 1.0)
        self.assertEqual(calc.catch_up(20, 2), 0.0)      # ahead: never loosens
        self.assertEqual(calc.catch_up(0, 2), 0.0)       # switched off
        short = RC.ReturnLimitCalculator()
        short.add_meter(1e9, 2030, 12000.0, 600.0)
        short.seed(1e9, 2030, 0, self.history(60, 22))
        self.assertEqual(short.catch_up(25, 2), 0.0)     # too little history


class FakeError(Exception):
    pass


def load_managers():
    """The shared base and both managers, with fakes for Home Assistant."""
    env = runpy.run_path(str(ROOT / 'const.py'))
    env.update(vars(RC))
    env.update(vars(BL))
    env.update(
        __name__='managers', asyncio=asyncio, logging=logging, math=math, Any=object,
        Store=MemoryStore, callback=lambda f: f,
        WavinCalefaError=FakeError, HomeAssistantError=FakeError)
    for filename in ('owned_register.py', 'auto_return.py', 'auto_brake.py'):
        tree = ast.parse((ROOT / filename).read_text())
        tree.body = [ast.ImportFrom(module='__future__', names=[ast.alias(name='annotations')], level=0)] + [
            node for node in tree.body if not isinstance(node, (ast.Import, ast.ImportFrom))]
        exec(compile(ast.fix_missing_locations(tree), filename, 'exec'), env)
    return env


MANAGERS = load_managers()


class ReturnLimitManager(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        MemoryStore.values = {}
        self.now = 1e9
        MANAGERS.update(
            time=SimpleNamespace(time=lambda: self.now),
            dt_util=SimpleNamespace(now=lambda: SimpleNamespace(year=2030)))
        self.data = unit()
        self.fail = False
        self.writes = []

        async def write(address, raw):
            if self.fail:
                raise FakeError('offline')
            if address == 7717:
                self.data['return_limiter_max_gain'] = (raw - 65536 if raw > 32767 else raw) / 10
                return
            self.assertEqual(address, 7716)
            self.writes.append(raw / 100)
            self.data['return_limiter_max_temperature'] = raw / 100

        self.coordinator = SimpleNamespace(
            data=self.data, last_update_success=True, async_write_holding_register=write,
            async_add_listener=lambda update: lambda: None)
        self.manager = self.make()

    def make(self):
        return MANAGERS['WavinCalefaAutoReturnManager'](
            SimpleNamespace(states=SimpleNamespace(get=lambda entity: None)),
            SimpleNamespace(entry_id='x', options={}), self.coordinator)

    async def run_hours(self, hours, **changes):
        self.data.update(changes)
        for _ in range(int(hours * 120)):
            self.now += 30
            await self.manager.async_evaluate()

    async def test_off_by_default_and_never_writes(self):
        await self.run_hours(5)
        self.assertFalse(self.manager.enabled)
        self.assertEqual(self.writes, [])

    async def test_raises_gradually_and_restores_when_switched_off(self):
        await self.manager.async_set_enabled(True)
        await self.run_hours(6, cvv_return_temperature=43.0, source_return_temperature=44.4)
        self.assertEqual(self.writes, [41, 42, 43])
        self.assertEqual(self.manager.status, 'steady')
        await self.manager.async_set_enabled(False)
        self.assertEqual(self.writes[-1], 40)
        self.assertEqual([c['reason'] for c in self.manager.changes], ['raised'] * 3 + ['restored'])
        self.assertEqual((self.manager.changes[0]['from'], self.manager.changes[0]['to']), (40, 41))
        self.assertEqual(self.manager.changes_last_day, 4)

    async def test_manual_change_wins(self):
        await self.manager.async_set_enabled(True)
        await self.run_hours(1)
        self.writes.clear()
        await self.run_hours(3, return_limiter_max_temperature=38.0)
        self.assertEqual((self.manager.enabled, self.manager.status), (False, 'manual'))
        await self.manager.async_set_enabled(False)
        self.assertEqual(self.writes, [])

    async def test_one_stale_reading_is_not_a_manual_change(self):
        await self.manager.async_set_enabled(True)
        await self.run_hours(1)
        current = self.data['return_limiter_max_temperature']
        self.assertEqual(current, 41)
        await self.run_hours(1 / 120, return_limiter_max_temperature=40.0)
        await self.run_hours(1 / 60, return_limiter_max_temperature=41.0)
        self.assertTrue(self.manager.enabled)

    async def test_step_time_is_saved_with_the_change(self):
        """Home Assistant can stop without unloading, right after a change."""
        await self.manager.async_set_enabled(True)
        await self.run_hours(1.4, cvv_return_temperature=45.0, source_return_temperature=46.4)
        self.assertEqual(self.writes, [41, 42])
        self.manager = self.make()  # no unload: only what was saved survives
        await self.manager.async_load()
        await self.run_hours(0.6)
        self.assertEqual(self.writes, [41, 42])
        await self.run_hours(0.5)
        self.assertEqual(self.writes, [41, 42, 43])

    async def test_quick_down_and_yearly_requirement_are_off_by_default(self):
        self.assertEqual(self.manager.settings['quick_down'], 'off')
        self.assertEqual(self.manager.settings['year_requirement'], 0)
        self.assertEqual(self.manager.target, self.manager.min_cooling)
        calc = self.manager.calculator
        calc.add_meter(self.now, 2030, 5000.0, 300.0)
        calc.seed(self.now, 2030, 0, [
            [self.now - day * 86400, 5000.0 - 40.0 * day, 300.0 - 40.0 * day / 22 / 1.15]
            for day in range(200, 0, -1)])
        await self.manager.async_set('year_requirement', 25)
        self.assertEqual(self.manager.target, self.manager.min_cooling + 2)
        await self.manager.async_set('year_extra', 0.5)
        self.assertEqual(self.manager.target, self.manager.min_cooling + 0.5)
        with self.assertRaises(FakeError):
            await self.manager.async_set('quick_down', 'maybe')

    async def test_restart_continues_and_remembers_the_own_limit(self):
        await self.manager.async_set_enabled(True)
        await self.run_hours(1)
        await self.manager.async_unload()
        self.assertEqual(self.data['return_limiter_max_temperature'], 41)
        self.manager = self.make()
        await self.manager.async_load()
        self.assertTrue(self.manager.enabled)
        await self.run_hours(0.1)
        self.assertTrue(self.manager.enabled)
        await self.manager.async_set_enabled(False)
        self.assertEqual(self.data['return_limiter_max_temperature'], 40)

    async def test_missing_sensors_restore_the_own_limit(self):
        await self.manager.async_set_enabled(True)
        await self.run_hours(1)
        await self.run_hours(0.4, source_inlet_temperature=None)
        self.assertEqual(self.data['return_limiter_max_temperature'], 41)
        await self.run_hours(0.2)
        self.assertEqual(self.manager.status, 'failsafe')
        self.assertEqual(self.data['return_limiter_max_temperature'], 40)
        await self.run_hours(2, source_inlet_temperature=70.0)
        self.assertGreater(self.data['return_limiter_max_temperature'], 40)

    async def test_failed_write_keeps_switch_on_and_retries_calmly(self):
        await self.manager.async_set_enabled(True)
        await self.run_hours(1)
        self.fail = True
        with self.assertRaises(FakeError):
            await self.manager.async_set_enabled(False)
        self.assertTrue(self.manager.enabled)
        await self.run_hours(2)
        self.assertEqual(self.manager.status, 'write_error')
        self.fail = False
        await self.run_hours(0.5)
        self.assertEqual(self.data['return_limiter_max_temperature'], 42)

    async def test_limiter_switched_off_is_reported(self):
        await self.manager.async_set_enabled(True)
        await self.run_hours(2, return_limiter_mode=0)
        self.assertEqual((self.manager.status, self.writes), ('mode', []))

    async def test_settings_are_checked_kept_and_used(self):
        await self.manager.async_set('limit_max', 42)
        await self.manager.async_set('tempo', 'fast')
        for key, value in (('limit_max', 51), ('tempo', 'x'), ('step', True)):
            with self.assertRaises(FakeError):
                await self.manager.async_set(key, value)
        self.manager = self.make()
        await self.manager.async_load()
        self.assertEqual((self.manager.settings['limit_max'], self.manager.calculator.tempo), (42, 'fast'))
        await self.manager.async_set_enabled(True)
        await self.run_hours(3, cvv_return_temperature=45.0, source_return_temperature=46.4)
        self.assertEqual(self.writes, [41, 42])

    async def test_larger_step(self):
        await self.manager.async_set('step', 3)
        await self.manager.async_set_enabled(True)
        await self.run_hours(0.5)
        self.assertEqual(self.writes, [43])

    async def test_brake_learning_owns_and_restores_the_gain(self):
        self.data['return_limiter_max_gain'] = -2.0
        make = lambda: MANAGERS['WavinCalefaBrakeLearningManager'](
            None, SimpleNamespace(entry_id='x', options={}), self.coordinator, self.manager)
        keeper, self.manager = self.manager, make()
        self.manager._auto_return = keeper
        await self.manager.async_set('days', 1)
        await self.manager.async_set_enabled(True)
        await self.run_hours(25)
        self.assertEqual((self.data['return_limiter_max_gain'], self.manager.status), (-1.6, 'settling'))
        await self.manager.async_unload()
        self.manager = make()
        self.manager._auto_return = keeper
        await self.manager.async_load()
        await self.run_hours(1)
        self.assertEqual((self.manager.enabled, self.manager.learner.candidate), (True, 1.6))
        await self.manager.async_set_enabled(False)
        self.assertEqual(self.data['return_limiter_max_gain'], -2.0)
        await self.manager.async_set_enabled(True)
        self.manager.learner.best = 1.2
        await self.run_hours(0.1)
        await self.manager.async_keep()
        self.assertEqual((self.data['return_limiter_max_gain'], self.manager.enabled), (-1.2, False))
        await self.manager.async_set_enabled(True)
        await self.run_hours(0.1, return_limiter_max_gain=-3.0)
        self.assertEqual((self.manager.status, self.manager.learner.best), ('manual', None))
        self.assertEqual(self.writes, [])

    async def test_failsafe_status_when_owned_register_missing_and_offline_notifies(self):
        notified = []
        self.manager.async_add_listener(lambda: notified.append(self.coordinator.last_update_success))
        await self.manager.async_set_enabled(True)
        await self.run_hours(0.6, return_limiter_max_temperature=None)
        self.assertEqual(self.manager.status, 'failsafe')
        notified.clear()
        self.coordinator.last_update_success = False
        await self.manager.async_evaluate()
        self.assertEqual(notified, [False])

    async def test_manual_gain_change_keeps_past_results_for_reference(self):
        self.data['return_limiter_max_gain'] = -2.0
        learner_mgr = MANAGERS['WavinCalefaBrakeLearningManager'](
            None, SimpleNamespace(entry_id='x', options={}), self.coordinator, self.manager)
        learner_mgr.learner.results = [{'at': self.now, 'verdict': 'measured', 'strength': 2.0}]
        await learner_mgr.async_set_enabled(True)
        self.data['return_limiter_max_gain'] = -3.0
        for _ in range(3):
            self.now += 30
            await learner_mgr.async_evaluate()
        self.assertEqual((learner_mgr.status, learner_mgr.learner.best), ('manual', None))
        self.assertEqual(len(learner_mgr.learner.results), 1)

    async def test_max_and_min_status_reflect_unclamped_limit(self):
        await self.manager.async_set('limit_max', 43)
        await self.manager.async_set_enabled(True)
        # supply 70, min_cooling 25, offset 1.4 -> raw_ideal 43.6 (>= 43 + 0.5)
        await self.run_hours(5, cvv_return_temperature=43.0, source_return_temperature=44.4)
        self.assertEqual(self.manager.status, 'max')
        self.assertAlmostEqual(self.manager.attributes(False)['unclamped_limit'], 43.6, places=1)
        # Drop supply so raw_ideal is 43.0 (fits right on the ceiling, not blocked by it)
        await self.run_hours(6, source_inlet_temperature=69.4, cvv_return_temperature=43.0,
                             source_return_temperature=44.4)
        self.assertEqual(self.manager.status, 'steady')


class BrakeLearning(unittest.TestCase):
    """A house whose return swings with the strength; the best one is 1.0."""

    def live(self, learner, days, settings, swing=None, cooling=28.0, outdoor=2.0, start=0.0):
        swing = swing or (lambda strength: 1.0 + 1.5 * abs(strength - 1.0))
        now = start
        while now < start + days * 86400:
            now += 60
            strength = learner.wanted
            wave = math.sin(2 * math.pi * now / 6000) * swing(strength) * math.sqrt(2)
            warm = cooling(strength) if callable(cooling) else cooling
            cold = outdoor(now) if callable(outdoor) else outdoor
            learner.observe(now, unit(
                cvv_return_temperature=40 + wave, source_inlet_temperature=70.0,
                source_return_temperature=70.0 - warm, outdoor_temperature=cold), 40.0, None, True)
            before = learner.wanted
            learner.decide(now, settings)
            if learner.wanted != before:
                learner.applied(now)
        return now

    def test_measurement_starts_over_when_the_limit_moves(self):
        learner = BL.BrakeLearner()
        learner.start(2.0)
        now = 0.0
        for limit in (40.0, 40.0, 41.0, 44.0):
            for _ in range(240):
                now += 60
                learner.observe(now, unit(cvv_return_temperature=40 + (now // 60) % 2,
                                          outdoor_temperature=2.0), limit, None, True)
            if limit == 41.0:
                started = learner.period['start']
                self.assertFalse(learner.limit_moving(now))
        self.assertTrue(learner.limit_moving(learner.limit_moved_at + 3600))
        self.assertFalse(learner.limit_moving(now + 86400))
        self.assertGreater(learner.period['start'], started)
        self.assertAlmostEqual(learner.period['limit'] / learner.period['heat'], 44.0)

    def test_finds_the_best_strength_and_stops(self):
        learner = BL.BrakeLearner()
        learner.start(2.0)
        self.live(learner, 18, BL.LearningSettings())
        self.assertAlmostEqual(learner.best, 1.2 if learner.best > 1 else 0.8)
        self.assertEqual((learner.phase, learner.wanted), ('done', learner.best))

    def test_goes_stronger_when_that_is_better(self):
        learner = BL.BrakeLearner()
        learner.start(0.4)
        self.live(learner, 30, BL.LearningSettings(weakest=0.1), swing=lambda s: 4 - s)
        self.assertGreater(learner.best, 2)

    def test_never_leaves_the_range(self):
        learner, seen = BL.BrakeLearner(), set()
        learner.start(2.0)
        settings, now = BL.LearningSettings(weakest=1.5, strongest=2.2), 0.0
        for _ in range(40):
            now = self.live(learner, 0.5, settings, start=now)
            seen.add(learner.wanted)
        self.assertTrue(all(1.5 <= value <= 2.2 for value in seen), seen)

    def test_too_little_cooling_is_turned_down(self):
        learner = BL.BrakeLearner()
        learner.start(2.0)
        self.live(learner, 30, BL.LearningSettings(target_cooling=25),
                  cooling=lambda strength: 26.0 if strength >= 2.0 else 23.0)
        self.assertEqual(learner.best, 2.0)
        self.assertIn('cooling', [result['verdict'] for result in learner.results])

    def test_no_difference_changes_nothing(self):
        learner = BL.BrakeLearner()
        learner.start(2.0)
        self.live(learner, 18, BL.LearningSettings(), swing=lambda s: 2.4 + 0.05 * s)
        self.assertEqual((learner.best, learner.phase), (2.0, 'done'))

    def test_changed_weather_is_not_a_result(self):
        learner = BL.BrakeLearner()
        learner.start(2.0)
        self.live(learner, 5, BL.LearningSettings(), outdoor=lambda now: 8.0 if now > 2.1 * 86400 else 2.0)
        self.assertEqual([r['verdict'] for r in learner.results], ['measured', 'unclear'])
        self.assertEqual((learner.wanted, learner.rejected), (2.0, []))

    def test_idle_brake_is_left_alone(self):
        learner = BL.BrakeLearner()
        learner.start(2.0)
        for minute in range(5 * 1440):
            learner.observe(minute * 60, unit(cvv_return_temperature=35.0), 45.0, None, True)
            learner.decide(minute * 60, BL.LearningSettings())
        self.assertEqual((learner.phase, learner.wanted), ('not_needed', 2.0))

    def test_survives_storage(self):
        learner = BL.BrakeLearner()
        learner.start(2.0)
        self.live(learner, 3, BL.LearningSettings())
        again = BL.BrakeLearner.from_dict(json.loads(json.dumps(learner.as_dict())))
        self.assertEqual(again.as_dict(), learner.as_dict())
        self.assertIsNone(BL.BrakeLearner.from_dict({'best': 'x'}).best)

    def test_swing_ignores_idle_return_and_meter_joins_late(self):
        learner = BL.BrakeLearner()
        learner.start(2.0)
        now = 0.0
        # 24h of big swings far below the limit (brake never active), meter absent at start.
        for minute in range(24 * 60):
            now = minute * 60
            meter = [now, 1000.0 + minute * 0.1, 100.0 + minute * 0.1 / 27.0 / RC.WATER_KWH_PER_M3_K] if minute >= 30 else None
            wave = 4.0 * math.sin(2 * math.pi * now / 1800)
            learner.observe(now, unit(cvv_return_temperature=32.0 + wave,
                                      source_inlet_temperature=70.0,
                                      source_return_temperature=50.0,  # deliberately off
                                      outdoor_temperature=2.0), 45.0, meter, True)
        # Next 24h near the limit with tiny swing (0.3 K), meter continues.
        for minute in range(24 * 60, 48 * 60):
            now = minute * 60
            meter = [now, 1000.0 + minute * 0.1, 100.0 + minute * 0.1 / 27.0 / RC.WATER_KWH_PER_M3_K]
            wave = 0.3 * math.sin(2 * math.pi * now / 1800)
            learner.observe(now, unit(cvv_return_temperature=45.0 + wave,
                                      source_inlet_temperature=70.0,
                                      source_return_temperature=50.0,
                                      outdoor_temperature=2.0), 45.0, meter, True)
        summary = learner._summary(0.75)
        self.assertLess(summary['swing'], 0.8)  # 4 K off-brake noise did not pollute swing
        self.assertAlmostEqual(summary['cooling'], 27.0, places=0)  # late meter was used

    def test_done_phase_stays_empty_and_wakes_up_after_three_weeks(self):
        learner = BL.BrakeLearner()
        learner.start(2.0)
        learner.done_at = 1000.0
        learner.observe(2000.0, unit(cvv_return_temperature=40.0), 40.0, None, True)
        learner.observe(2060.0, unit(cvv_return_temperature=40.0), 40.0, None, True)
        self.assertEqual(learner.period, {})
        learner.decide(1000.0 + BL.LOOK_AGAIN_AFTER + 10, BL.LearningSettings())
        self.assertIsNone(learner.done_at)
        self.assertEqual(learner.phase, 'baseline')
        # Progress never goes negative on small clock step backwards.
        learner.period = {'start': 5000.0, 'heat': 0.0}
        self.assertEqual(learner.progress(4900.0, BL.LearningSettings()), 0.0)

    def test_legacy_period_without_swing_time_survives_upgrade(self):
        learner = BL.BrakeLearner()
        learner.start(2.0)
        learner.period = {
            'start': 0.0, 'heat': 36000.0, 'swing': 36000.0, 'over': 0.0, 'held': 10000.0,
            'outdoor': 72000.0, 'outdoor_time': 36000.0, 'limit': 1620000.0,
            'cooling': 900000.0, 'cooling_time': 36000.0,
        }
        learner.observe(36060.0, unit(cvv_return_temperature=45.0), 45.0, None, True)
        learner.observe(36120.0, unit(cvv_return_temperature=45.0), 45.0, None, True)
        self.assertIn('swing_time', learner.period)
        self.assertAlmostEqual(learner._summary(0.75)['swing'], 1.0, places=1)


class PortScannerAndFirmwareVersion(unittest.TestCase):
    def setUp(self):
        self.const = runpy.run_path(str(ROOT / 'const.py'))
        self.modbus = runpy.run_path(str(ROOT / 'modbus.py'))
        tree = ast.parse((ROOT / 'sensor.py').read_text())
        tree.body = [
            ast.ImportFrom(module='__future__', names=[ast.alias(name='annotations')], level=0),
            *[
                node for node in tree.body
                if isinstance(node, ast.FunctionDef) and node.name == '_format_software_version'
            ],
        ]
        env = {}
        exec(compile(ast.fix_missing_locations(tree), 'sensor.py', 'exec'), env)
        self.format_sw = env['_format_software_version']

    def _start_mock_server(self, responder):
        import socket
        import threading

        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(('127.0.0.1', 0))
        srv.listen(5)
        srv.settimeout(0.2)
        stop = threading.Event()

        def serve():
            while not stop.is_set():
                try:
                    conn, _ = srv.accept()
                except TimeoutError:
                    continue
                except OSError:
                    break
                with conn:
                    conn.settimeout(0.5)
                    try:
                        req = conn.recv(64)
                    except OSError:
                        req = b''
                    reply = responder(req)
                    if reply:
                        try:
                            conn.sendall(reply)
                        except OSError:
                            pass

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        return srv, srv.getsockname()[1], stop, thread

    def test_known_calefa_ports_are_in_candidates(self):
        candidates = self.const['PORT_SCAN_CANDIDATES']
        for port in (10223, 10256, 11635, 11949, 502):
            self.assertIn(port, candidates)

    def test_fallback_range_scan_finds_unknown_modbus_port_and_skips_http(self):
        import struct

        def modbus_reply(req):
            if len(req) < 12:
                return b''
            tid, proto, _, unit_id, fn = struct.unpack('>HHHBB', req[:8])
            pdu = struct.pack('>BBH', fn, 2, 3)
            return struct.pack('>HHHB', tid, proto, len(pdu) + 1, unit_id) + pdu

        def http_reply(_req):
            return b'HTTP/1.1 400 Bad Request\r\n\r\n'

        modbus_srv, modbus_port, stop_m, thread_m = self._start_mock_server(modbus_reply)
        http_srv, http_port, stop_h, thread_h = self._start_mock_server(http_reply)
        try:
            lo = min(modbus_port, http_port) - 5
            hi = max(modbus_port, http_port) + 5
            # Use a closed port on localhost as the only candidate so saw_refused=True.
            closed_port = lo - 1 if lo > 1024 else hi + 1
            found = self.modbus['find_modbus_port'](
                '127.0.0.1',
                0,
                1,
                candidates=(closed_port,),
                probe_timeout=0.5,
                range_start=lo,
                range_end=hi,
                range_timeout=0.2,
                range_concurrency=16,
                range_max_seconds=3.0,
            )
            self.assertEqual(found, modbus_port)
        finally:
            stop_m.set()
            stop_h.set()
            modbus_srv.close()
            http_srv.close()
            thread_m.join(timeout=1.0)
            thread_h.join(timeout=1.0)

    def test_range_scan_skipped_when_host_is_unreachable(self):
        # Monkeypatch probe_modbus_port in module namespace to simulate timeouts.
        orig_probe = self.modbus['probe_modbus_port']
        called_ports = []

        def fake_probe(host, port, unit_id, timeout=1.0):
            called_ports.append(port)
            return 'unreachable'

        self.modbus['find_modbus_port'].__globals__['probe_modbus_port'] = fake_probe
        try:
            found = self.modbus['find_modbus_port'](
                '192.0.2.1',
                0,
                1,
                candidates=(10223, 11635),
                range_start=10000,
                range_end=10100,
            )
            self.assertIsNone(found)
            self.assertEqual(called_ports, [10223, 11635])
        finally:
            self.modbus['find_modbus_port'].__globals__['probe_modbus_port'] = orig_probe

    def test_format_software_version(self):
        self.assertEqual(
            self.format_sw({'software_version': 2, 'software_version_minor': 12}),
            '2.12',
        )
        self.assertEqual(self.format_sw({'software_version': 2}), '2')
        self.assertIsNone(self.format_sw({'software_version_minor': 12}))


if __name__ == '__main__':
    unittest.main()
