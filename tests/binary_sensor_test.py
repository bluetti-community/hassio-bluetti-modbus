import unittest
from unittest.mock import MagicMock, patch

from homeassistant.components.binary_sensor import BinarySensorDeviceClass
from homeassistant.const import EntityCategory
from modbus_connection.mock import MockModbusConnection

from custom_components.bluetti_modbus.binary_sensor import (
    BluettiCodeBinarySensor,
    BluettiOnlineBinarySensor,
    async_setup_entry,
)
from custom_components.bluetti_modbus.const import DEVICE_TYPE_DISPLAY_NAMES
from custom_components.bluetti_modbus.vendor.bluetti_modbus_lib import (
    InverterFault,
    InverterWarning,
    get_device,
)


def _device_info():
    return {"name": "Test Device"}


def _sensor() -> BluettiOnlineBinarySensor:
    coordinator = MagicMock(config_entry=MagicMock(entry_id="test_entry_id"), data={})
    sensor = BluettiOnlineBinarySensor(coordinator, _device_info())
    sensor.async_write_ha_state = MagicMock()
    return sensor


class TestBluettiOnlineBinarySensorInit(unittest.TestCase):
    def test_device_class_is_connectivity(self):
        sensor = _sensor()
        self.assertEqual(sensor._attr_device_class, BinarySensorDeviceClass.CONNECTIVITY)

    def test_translation_key_and_unique_id(self):
        sensor = _sensor()
        self.assertEqual(sensor._attr_translation_key, "d_status")
        self.assertEqual(sensor.unique_id, "test_entry_id_test_device_d_status")

    def test_is_on_starts_unknown(self):
        # No available/_attr_available override here - that's
        # CoordinatorEntity's own (coordinator.last_update_success), not
        # reimplemented on this class. is_on itself starts unknown (None),
        # BinarySensorEntity's own default.
        sensor = _sensor()
        self.assertIsNone(sensor.is_on)


class TestHandleCoordinatorUpdate(unittest.TestCase):
    def test_data_none_leaves_is_on_unknown(self):
        sensor = _sensor()
        sensor.coordinator.data = None
        sensor._handle_coordinator_update()
        self.assertIsNone(sensor.is_on)

    def test_data_not_a_dict_leaves_is_on_unknown(self):
        sensor = _sensor()
        sensor.coordinator.data = "not-a-dict"
        sensor._handle_coordinator_update()
        self.assertIsNone(sensor.is_on)

    def test_missing_d_status_leaves_is_on_unknown(self):
        sensor = _sensor()
        sensor.coordinator.data = {}
        sensor._handle_coordinator_update()
        self.assertIsNone(sensor.is_on)

    def test_non_bool_d_status_leaves_is_on_unknown(self):
        # bluetti_modbus_lib decodes d_status to a bool (bit_flag()) - a
        # raw int here would mean a stale/unexpected vendored copy, not a
        # value this entity should trust or try to interpret itself. Bit
        # extraction is that library's job, not this integration's - see
        # bit_flag()'s own tests for that.
        sensor = _sensor()
        sensor.coordinator.data = {"d_status": 4}
        sensor._handle_coordinator_update()
        self.assertIsNone(sensor.is_on)

    def test_d_status_false_is_offline(self):
        sensor = _sensor()
        sensor.coordinator.data = {"d_status": False}
        sensor._handle_coordinator_update()
        self.assertFalse(sensor.is_on)

    def test_d_status_true_is_online(self):
        sensor = _sensor()
        sensor.coordinator.data = {"d_status": True}
        sensor._handle_coordinator_update()
        self.assertTrue(sensor.is_on)


class TestAsyncAddedToHass(unittest.IsolatedAsyncioTestCase):
    async def test_primes_is_on_from_data_already_on_the_coordinator(self):
        # async_config_entry_first_refresh() already ran (see __init__.py)
        # before this entity was ever created - coordinator.data reflects
        # that read. Without priming here, is_on would stay unknown until
        # the coordinator's next scheduled poll (update_interval, 30s).
        sensor = _sensor()
        sensor.coordinator.data = {"d_status": True}

        await sensor.async_added_to_hass()

        self.assertTrue(sensor.is_on)


def _code_sensor(field, code=None, data=None) -> BluettiCodeBinarySensor:
    coordinator = MagicMock(config_entry=MagicMock(entry_id="test_entry_id"), data=data)
    return BluettiCodeBinarySensor(coordinator, _device_info(), field, code)


class TestBluettiCodeBinarySensor(unittest.IsolatedAsyncioTestCase):
    def test_the_summary_is_a_problem_enabled_by_default(self):
        sensor = _code_sensor("d_inverter_fault", data={"d_serial": 2611110033917})

        self.assertEqual(sensor.device_class, BinarySensorDeviceClass.PROBLEM)
        self.assertEqual(sensor.translation_key, "inverter_fault")
        self.assertIsNone(sensor.entity_category)
        self.assertTrue(sensor.entity_registry_enabled_default)
        # Home Assistant's built-in bluetti_modbus uses the same ones.
        self.assertEqual(sensor.unique_id, "2611110033917_d_inverter_fault")

    def test_a_code_is_a_diagnostic_problem_disabled_by_default(self):
        sensor = _code_sensor(
            "d_inverter_fault", InverterFault.E012, data={"d_serial": 2611110033917}
        )

        self.assertEqual(sensor.device_class, BinarySensorDeviceClass.PROBLEM)
        self.assertEqual(sensor.translation_key, "e012")
        self.assertEqual(sensor.entity_category, EntityCategory.DIAGNOSTIC)
        self.assertFalse(sensor.entity_registry_enabled_default)
        self.assertEqual(sensor.unique_id, "2611110033917_d_inverter_fault_e012")

    def test_unknown_when_not_read(self):
        for data in (None, {}):
            for code in (None, InverterFault.E012):
                with self.subTest(data=data, code=code):
                    self.assertIsNone(_code_sensor("d_inverter_fault", code, data).is_on)

    async def test_states_follow_the_registers(self):
        # Registers a Balco 260 answers -> the codes that are on.
        cases = (
            ({}, set(), set()),
            # Read while the BLUETTI app showed E012.
            ({50027: 2048}, {"E012"}, set()),
            # Two faults at once, in two registers.
            ({50027: 1, 50028: 512}, {"E001", "E026"}, set()),
            ({50023: 8, 50024: 2}, set(), {"E116", "E130"}),
            ({50023: 16384}, set(), {"E127"}),
            ({50031: 1}, {"E065"}, set()),
        )
        for registers, faults, warnings in cases:
            with self.subTest(registers=registers):
                data = await self._read(registers)
                for field, codes, active in (
                    ("d_inverter_fault", InverterFault, faults),
                    ("d_inverter_warning", InverterWarning, warnings),
                ):
                    self.assertIs(_code_sensor(field, data=data).is_on, bool(active))
                    on = {c.name for c in codes if _code_sensor(field, c, data).is_on}
                    self.assertEqual(on, active)

    async def test_a_reserved_bit_only_turns_the_summary_on(self):
        # Bit 12 of 50028 has no code in BLUETTI's table.
        data = await self._read({50028: 1 << 12})

        self.assertTrue(_code_sensor("d_inverter_fault", data=data).is_on)
        for code in InverterFault:
            self.assertFalse(_code_sensor("d_inverter_fault", code, data).is_on, code)

    async def _read(self, registers):
        """What the Balco 260 profile decodes these registers to."""
        unit = MockModbusConnection().for_unit(1)
        for address in range(50001, 57020):
            unit.holding[address] = registers.get(address, 0)
        profile = get_device("balco260")
        assert profile is not None
        device = type(profile)(unit)
        await device.async_update()
        return device.values


class TestAsyncSetupEntry(unittest.IsolatedAsyncioTestCase):
    @patch("custom_components.bluetti_modbus.binary_sensor.dev_info")
    @patch("custom_components.bluetti_modbus.binary_sensor.FullDeviceConfig")
    async def test_adds_online_sensor_for_smeter(self, config_cls, dev_info_fn):
        config_cls.from_dict.return_value = MagicMock(dev_type="smeter", address="10.2.1.60")
        dev_info_fn.return_value = _device_info()

        from custom_components.bluetti_modbus.coordinator import PollingCoordinator

        coordinator = MagicMock(spec=PollingCoordinator, config_entry=MagicMock(), data={})
        hass = MagicMock()
        entry = MagicMock(entry_id="entry1")
        entry.runtime_data = coordinator
        added = []

        await async_setup_entry(hass, entry, added.extend)

        self.assertEqual(len(added), 1)
        self.assertIsInstance(added[0], BluettiOnlineBinarySensor)
        self.assertEqual(added[0].device_info, _device_info())

    @patch("custom_components.bluetti_modbus.binary_sensor.dev_info")
    @patch("custom_components.bluetti_modbus.binary_sensor.FullDeviceConfig")
    async def test_fault_and_warning_sensors_follow_the_profile(self, config_cls, dev_info_fn):
        # One sensor for any code plus one per E code, for each of the two
        # registers the model's profile reads.
        dev_info_fn.return_value = _device_info()

        from custom_components.bluetti_modbus.coordinator import PollingCoordinator

        faults = {"d_inverter_fault": 54}
        warnings = {"d_inverter_warning": 13}
        expected = {
            "smeter": {},
            **dict.fromkeys(("ac200l", "ac240", "ac300", "ac500", "ep500p", "pa030"), warnings),
            **dict.fromkeys(
                ("balco260", "balco500", "balcotrans", "ep2000", "fp"), faults | warnings
            ),
        }
        self.assertEqual(set(expected), set(DEVICE_TYPE_DISPLAY_NAMES))
        for dev_type, counts in expected.items():
            with self.subTest(dev_type=dev_type):
                config_cls.from_dict.return_value = MagicMock(
                    dev_type=dev_type, address="10.2.1.60"
                )
                coordinator = MagicMock(
                    spec=PollingCoordinator, config_entry=MagicMock(), data={}
                )
                entry = MagicMock(entry_id="entry1")
                entry.runtime_data = coordinator
                added = []

                await async_setup_entry(MagicMock(), entry, added.extend)

                fields = [s._field for s in added if isinstance(s, BluettiCodeBinarySensor)]
                self.assertEqual({f: fields.count(f) for f in fields}, counts)
                self.assertEqual(len({s.unique_id for s in added}), len(added))

    @patch("custom_components.bluetti_modbus.binary_sensor.FullDeviceConfig")
    async def test_no_coordinator_logs_error_and_adds_nothing(self, config_cls):
        config_cls.from_dict.return_value = MagicMock(dev_type="smeter", address="10.2.1.60")

        hass = MagicMock()
        entry = MagicMock(entry_id="entry1")
        entry.runtime_data = MagicMock()
        added = []

        await async_setup_entry(hass, entry, added.extend)

        self.assertEqual(added, [])

    @patch("custom_components.bluetti_modbus.binary_sensor.dev_info")
    async def test_invalid_config_data_adds_nothing(self, dev_info_fn):
        from custom_components.bluetti_modbus.coordinator import PollingCoordinator

        coordinator = MagicMock(spec=PollingCoordinator, config_entry=MagicMock(), data={})
        hass = MagicMock()
        entry = MagicMock(entry_id="entry1", data={})
        entry.runtime_data = coordinator
        added = []

        await async_setup_entry(hass, entry, added.extend)

        self.assertEqual(added, [])
        dev_info_fn.assert_not_called()
