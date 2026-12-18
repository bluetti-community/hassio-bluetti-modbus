import unittest
from enum import Enum
from unittest.mock import AsyncMock, MagicMock, call, patch

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorExtraStoredData,
    SensorStateClass,
)
from homeassistant.const import EntityCategory

from custom_components.bluetti_modbus.const import (
    BATTERY_FIELDS_NOT_SHOWN,
    FIELDS_SHOWN_VIA_BATTERY_DEVICE_INFO,
)
from custom_components.bluetti_modbus.sensor import (
    BluettiCodesSensor,
    BluettiSensor,
    _display_precision,
    _enum_options,
    _snake_case,
    async_setup_entry,
)
from custom_components.bluetti_modbus.vendor.bluetti_modbus_lib import (
    InverterFault,
    InverterWarning,
)


class _FakeEnum(Enum):
    Reserve = 0
    DcPv = 100


def _device_info():
    return {"name": "Test Device"}


def _pack_field(name):
    # A stand-in for any PACK_INFO_FIELDS lookup - what the unconditional
    # battery sub-device loop (and, when packs 2+ exist, the pack loop) both
    # call get_field() with. Shared so every test exercising either path
    # doesn't need its own copy.
    f = MagicMock(address=51221, unit="%", writable=False)
    f.name = name
    return f


def _sensor(**overrides) -> BluettiSensor:
    kwargs = {
        "coordinator": MagicMock(
            config_entry=MagicMock(entry_id="test_entry_id"), data={}
        ),
        "device_info": _device_info(),
        "device_name": "Test Device",
        "address": 50001,
        "response_key": "d_num_inverters",
    }
    kwargs.update(overrides)
    sensor = BluettiSensor(**kwargs)
    sensor.async_write_ha_state = MagicMock()
    return sensor


class TestSnakeCase(unittest.TestCase):
    def test_converts_real_enum_member_names(self):
        # Every value these enums actually use, confirmed against real
        # hardware and the official register spec's own wording.
        cases = {
            "Idle": "idle",
            "NoFault": "no_fault",
            "NoWarning": "no_warning",
            "Reserve": "reserve",
            "DcPv": "dc_pv",
            "AcPv": "ac_pv",
            "OffGrid": "off_grid",
            "GridConnectedOperation": "grid_connected_operation",
            "AbnormalOffGrid": "abnormal_off_grid",
        }
        for pascal, snake in cases.items():
            self.assertEqual(_snake_case(pascal), snake)


class TestEnumOptions(unittest.TestCase):
    def test_returns_snake_cased_member_names_for_an_enum_backed_field(self):
        field = MagicMock(convert=_FakeEnum)
        self.assertEqual(_enum_options(field), ["reserve", "dc_pv"])

    def test_returns_none_for_a_plain_numeric_field(self):
        field = MagicMock(convert=None)
        self.assertIsNone(_enum_options(field))

    def test_returns_none_for_a_lambda_convert(self):
        # e.g. reference_offset_current()/bit_flag()/dotted_version() in
        # bluetti_modbus_lib - a real function, not an Enum subclass.
        field = MagicMock(convert=lambda raw: raw)
        self.assertIsNone(_enum_options(field))

    def test_returns_none_when_field_has_no_convert_attribute(self):
        field = object()
        self.assertIsNone(_enum_options(field))


class TestDisplayPrecision(unittest.TestCase):
    def test_a_scaled_field_shows_the_decimals_it_has(self):
        self.assertEqual(_display_precision(MagicMock(scale=0.1)), 1)
        self.assertEqual(_display_precision(MagicMock(scale=0.01)), 2)

    def test_an_unscaled_field_keeps_home_assistants_default(self):
        self.assertIsNone(_display_precision(MagicMock(scale=1)))
        self.assertIsNone(_display_precision(MagicMock(scale=None)))
        self.assertIsNone(_display_precision(object()))

    def test_a_power_factor_shows_two_decimals(self):
        # A float ratio with no scale: an S Meter's total showed as
        # 0.858669281005859.
        from custom_components.bluetti_modbus.field_metadata import metadata_for
        from custom_components.bluetti_modbus.vendor.bluetti_modbus_lib import (
            get_device as real_get_device,
        )

        smeter = real_get_device("smeter")
        assert smeter is not None
        for name in ("ac_a_pf", "ac_b_pf", "ac_c_pf", "ac_pf_total"):
            field = smeter.get_field(name)
            self.assertIsNone(_display_precision(field))
            self.assertEqual(_display_precision(field, metadata_for(name).device_class), 2)
        voltage = smeter.get_field("ac_a_v")
        self.assertIsNone(_display_precision(voltage, metadata_for("ac_a_v").device_class))

    def test_the_real_profiles_give_the_decimals_their_readings_have(self):
        # 53.89 V and 49.9 Hz on a real Apex 300 showed as 54 V and 50 Hz.
        from custom_components.bluetti_modbus.vendor.bluetti_modbus_lib import (
            get_device as real_get_device,
        )

        pa030 = real_get_device("pa030")
        assert pa030 is not None
        self.assertEqual(_display_precision(pa030.get_field("b_v_total")), 2)
        self.assertEqual(_display_precision(pa030.get_field("g_i_f")), 1)
        self.assertIsNone(_display_precision(pa030.get_field("pv_i_p_total")))


class TestBluettiSensorInit(unittest.TestCase):
    def test_display_precision_is_suggested_for_a_numeric_sensor(self):
        sensor = _sensor(display_precision=2)
        self.assertEqual(sensor.suggested_display_precision, 2)

    def test_display_precision_is_not_set_without_one_or_on_an_enum(self):
        self.assertIsNone(_sensor().suggested_display_precision)
        sensor = _sensor(display_precision=1, options=["reserve", "dc_pv"])
        self.assertIsNone(sensor.suggested_display_precision)

    def test_unique_id_and_translation_key_from_response_key(self):
        sensor = _sensor(response_key="d_num_inverters")
        self.assertEqual(sensor._attr_translation_key, "d_num_inverters")
        self.assertEqual(sensor.unique_id, "test_entry_id_test_device_d_num_inverters")

    def test_pack_num_prefixes_response_key_and_translation_key(self):
        sensor = _sensor(response_key="b_soc", pack_num=2)
        self.assertEqual(sensor._response_key, "pack_2_b_soc")
        self.assertEqual(sensor._attr_translation_key, "pack_b_soc")

    def test_cell_num_sets_translation_placeholders(self):
        sensor = _sensor(response_key="b_v", cell_num=3)
        self.assertEqual(sensor._attr_translation_key, "pack_b_v")
        self.assertEqual(sensor._attr_translation_placeholders, {"cell_num": "3"})

    def test_device_class_state_class_category_are_set_from_ha_enums(self):
        sensor = _sensor(
            device_class=SensorDeviceClass.POWER,
            state_class=SensorStateClass.MEASUREMENT,
            category=EntityCategory.DIAGNOSTIC,
        )
        self.assertEqual(sensor._attr_device_class, SensorDeviceClass.POWER)
        self.assertEqual(sensor._attr_state_class, SensorStateClass.MEASUREMENT)
        self.assertEqual(sensor._attr_entity_category, EntityCategory.DIAGNOSTIC)

    def test_a_power_field_in_va_is_apparent_power(self):
        # field_metadata.py classes a field by its name; the AC240 serves its
        # grid and AC output powers in VA, which Home Assistant refuses under
        # POWER.
        sensor = _sensor(device_class=SensorDeviceClass.POWER, unit_of_measurement="VA")
        self.assertEqual(sensor._attr_device_class, SensorDeviceClass.APPARENT_POWER)
        self.assertEqual(sensor._attr_native_unit_of_measurement, "VA")

    def test_a_power_field_in_w_stays_power(self):
        sensor = _sensor(device_class=SensorDeviceClass.POWER, unit_of_measurement="W")
        self.assertEqual(sensor._attr_device_class, SensorDeviceClass.POWER)

    def test_options_sets_enum_device_class_and_options(self):
        # ENUM is mutually exclusive with a numeric device_class
        # (homeassistant/components/sensor/__init__.py rejects the
        # combination) - options= always wins over a device_class= passed
        # alongside it, since an enum-backed field never has a real one.
        sensor = _sensor(
            options=["reserve", "dc_pv"], device_class=SensorDeviceClass.POWER
        )
        self.assertEqual(sensor._attr_device_class, SensorDeviceClass.ENUM)
        self.assertEqual(sensor._attr_options, ["reserve", "dc_pv"])

    def test_config_category_becomes_diagnostic(self):
        # SensorEntity refuses entity_category=CONFIG outright - this
        # integration only exposes read-only sensors, so config-tagged
        # fields (e.g. b_soc_low/b_soc_high) must surface as diagnostic
        # instead, or adding the entity raises HomeAssistantError.
        sensor = _sensor(category=EntityCategory.CONFIG)
        self.assertEqual(sensor._attr_entity_category, EntityCategory.DIAGNOSTIC)

    def test_starts_unavailable(self):
        sensor = _sensor()
        self.assertFalse(sensor.available)

    def test_enabled_by_default_defaults_to_true(self):
        sensor = _sensor()
        self.assertTrue(sensor._attr_entity_registry_enabled_default)

    def test_enabled_by_default_can_be_set_to_false(self):
        sensor = _sensor(enabled_by_default=False)
        self.assertFalse(sensor._attr_entity_registry_enabled_default)


class TestSetAvailableUnavailable(unittest.TestCase):
    def test_set_available_resets_counter_and_writes_state(self):
        sensor = _sensor()
        sensor._unavailable_counter = 3
        sensor._set_available()
        self.assertTrue(sensor.available)
        self.assertEqual(sensor._unavailable_counter, 0)
        sensor.async_write_ha_state.assert_called_once()

    def test_set_unavailable_only_flips_after_five_strikes(self):
        sensor = _sensor()
        sensor._set_available()

        for _ in range(4):
            sensor._set_unavailable("test cause")
            self.assertTrue(sensor.available)

        sensor._set_unavailable("test cause")
        self.assertFalse(sensor.available)
        self.assertEqual(sensor._unavailable_counter, 5)


class TestHandleCoordinatorUpdate(unittest.TestCase):
    def test_data_none_marks_unavailable(self):
        sensor = _sensor()
        sensor.coordinator.data = None
        sensor._handle_coordinator_update()
        self.assertFalse(sensor.available)

    def test_data_not_a_dict_marks_unavailable(self):
        sensor = _sensor()
        sensor.coordinator.data = "not a dict"
        sensor._handle_coordinator_update()
        self.assertFalse(sensor.available)

    def test_missing_key_marks_unavailable(self):
        sensor = _sensor(response_key="d_num_inverters")
        sensor.coordinator.data = {"some_other_field": 1}
        sensor._handle_coordinator_update()
        self.assertFalse(sensor.available)

    def test_invalid_type_marks_unavailable(self):
        sensor = _sensor(response_key="d_num_inverters")
        sensor.coordinator.data = {"d_num_inverters": object()}
        sensor._handle_coordinator_update()
        self.assertFalse(sensor.available)

    def test_numeric_value_becomes_available_with_native_value(self):
        sensor = _sensor(response_key="ac_o_p_total")
        sensor.coordinator.data = {"ac_o_p_total": 84}
        sensor._handle_coordinator_update()
        self.assertTrue(sensor.available)
        self.assertEqual(sensor.native_value, 84)

    def test_a_zero_marked_unknown_reads_unknown_and_other_values_pass(self):
        # A Balco 260's PV AC energy reads 0 for a single poll now and then:
        # a total_increasing sensor would count it as a meter reset.
        sensor = _sensor(response_key="pv_ac_e", zero_is_unknown=True)
        sensor.coordinator.data = {"pv_ac_e": 0}
        sensor._handle_coordinator_update()
        self.assertTrue(sensor.available)
        self.assertIsNone(sensor.native_value)
        sensor.coordinator.data = {"pv_ac_e": 138.2}
        sensor._handle_coordinator_update()
        self.assertEqual(sensor.native_value, 138.2)

    def test_a_zero_is_a_value_by_default(self):
        sensor = _sensor(response_key="g_o_e_total")
        sensor.coordinator.data = {"g_o_e_total": 0}
        sensor._handle_coordinator_update()
        self.assertEqual(sensor.native_value, 0)

    def test_enum_value_uses_its_snake_cased_name(self):
        # Not the raw PascalCase name - HA's hassfest requires translation
        # keys (and therefore the raw state values they translate) to match
        # [a-z0-9-_]+ (confirmed by a real CI failure on "DcPv" etc.).
        class InverterStatus(Enum):
            GridConnectedOperation = "GridConnectedOperation"

        sensor = _sensor(response_key="d_inverter_status")
        sensor.coordinator.data = {
            "d_inverter_status": InverterStatus.GridConnectedOperation
        }
        sensor._handle_coordinator_update()
        self.assertTrue(sensor.available)
        self.assertEqual(sensor.native_value, "grid_connected_operation")

    def test_list_value_without_cell_num_marks_unavailable_not_crash(self):
        # Regression test: len(response_data) < self._cell_num used to run
        # even when cell_num was None (the default - async_setup_entry never
        # passes it today), raising TypeError instead of handling it. No
        # field currently decodes to a list, but this is the guard that
        # protects the day one does.
        sensor = _sensor(response_key="some_list_field", cell_num=None)
        sensor.coordinator.data = {"some_list_field": [1, 2, 3]}
        sensor._handle_coordinator_update()
        self.assertFalse(sensor.available)

    def test_list_value_shorter_than_cell_num_marks_unavailable(self):
        sensor = _sensor(response_key="some_list_field", cell_num=5)
        sensor.coordinator.data = {"some_list_field": [1, 2, 3]}
        sensor._handle_coordinator_update()
        self.assertFalse(sensor.available)

    def test_list_value_with_valid_cell_num_picks_indexed_entry(self):
        sensor = _sensor(response_key="some_list_field", cell_num=2)
        sensor.coordinator.data = {"some_list_field": [10, 20, 30]}
        sensor._handle_coordinator_update()
        self.assertTrue(sensor.available)
        self.assertEqual(sensor.native_value, 20)


class TestAsyncAddedToHass(unittest.IsolatedAsyncioTestCase):
    async def test_primes_state_from_data_already_on_the_coordinator(self):
        # async_config_entry_first_refresh() already ran (see __init__.py)
        # before this entity was ever created - coordinator.data reflects
        # that read. Without priming here, this sensor would stay
        # unavailable (_attr_available starts False in __init__) until the
        # coordinator's next scheduled poll (update_interval, 30s).
        sensor = _sensor(response_key="d_num_inverters")
        sensor.coordinator.data = {"d_num_inverters": 2}

        await sensor.async_added_to_hass()

        self.assertTrue(sensor.available)
        self.assertEqual(sensor.native_value, 2)

    async def test_restores_a_total_increasing_value_the_coordinator_lacks(self):
        # The energy-counter case the doc calls out: a restart where this
        # exact field isn't in the coordinator's data yet (device slow to
        # answer this one field, say) - the restored reading stays visible
        # rather than the entity going unavailable with no value at all.
        sensor = _sensor(
            response_key="g_o_e_total", state_class=SensorStateClass.TOTAL_INCREASING
        )
        sensor.async_get_last_sensor_data = AsyncMock(
            return_value=SensorExtraStoredData(33.3, "kWh")
        )
        sensor.coordinator.data = {}  # this poll doesn't have this field (yet)

        await sensor.async_added_to_hass()

        self.assertTrue(sensor.available)
        self.assertEqual(sensor.native_value, 33.3)

    async def test_live_data_overrides_a_restored_value_when_both_are_present(self):
        # The common case: async_config_entry_first_refresh() already
        # succeeded before this entity was created, so live data is already
        # there - it wins over whatever was restored, which is now stale.
        sensor = _sensor(
            response_key="g_o_e_total", state_class=SensorStateClass.TOTAL_INCREASING
        )
        sensor.async_get_last_sensor_data = AsyncMock(
            return_value=SensorExtraStoredData(33.3, "kWh")
        )
        sensor.coordinator.data = {"g_o_e_total": 40.1}

        await sensor.async_added_to_hass()

        self.assertTrue(sensor.available)
        self.assertEqual(sensor.native_value, 40.1)

    async def test_does_not_restore_a_non_total_increasing_field(self):
        # Restoring an instantaneous reading (voltage, power, a status
        # enum...) across a restart would show a stale, possibly wrong
        # value until the next poll - only energy counters restore.
        sensor = _sensor(
            response_key="ac_o_p_total", state_class=SensorStateClass.MEASUREMENT
        )
        sensor.async_get_last_sensor_data = AsyncMock(
            return_value=SensorExtraStoredData(999, "W")
        )
        sensor.coordinator.data = {}

        await sensor.async_added_to_hass()

        sensor.async_get_last_sensor_data.assert_not_called()
        self.assertFalse(sensor.available)

    async def test_no_stored_data_falls_through_to_coordinator_priming(self):
        # First-ever setup, or nothing was ever restored - normal priming
        # from live coordinator data still works exactly as before.
        sensor = _sensor(
            response_key="g_o_e_total", state_class=SensorStateClass.TOTAL_INCREASING
        )
        sensor.async_get_last_sensor_data = AsyncMock(return_value=None)
        sensor.coordinator.data = {"g_o_e_total": 12.5}

        await sensor.async_added_to_hass()

        self.assertTrue(sensor.available)
        self.assertEqual(sensor.native_value, 12.5)


class TestAsyncSetupEntry(unittest.IsolatedAsyncioTestCase):
    @patch("custom_components.bluetti_modbus.sensor.phase_device_info")
    @patch("custom_components.bluetti_modbus.sensor.get_device")
    @patch("custom_components.bluetti_modbus.sensor.dev_info")
    @patch("custom_components.bluetti_modbus.sensor.FullDeviceConfig")
    async def test_adds_a_sensor_per_field(
        self, config_cls, dev_info_fn, get_device_fn, phase_device_info_fn
    ):
        # smeter, not balco260 - sidesteps the unconditional battery
        # sub-device construction (see TestCreatesBatterySensors for that),
        # irrelevant to what this test actually checks (field_metadata
        # lookup by name). Unlike the battery loop, S Meter's phase sensors
        # are still gated by get_sensors() below (kept to just
        # "ac_o_p_total"), so phase_device_info only needs a bare mock here,
        # not a real per-phase implementation.
        config_cls.from_dict.return_value = MagicMock(dev_type="smeter", address="10.2.1.60")
        dev_info_fn.return_value = _device_info()
        phase_device_info_fn.side_effect = lambda address, coordinator, phase: {
            "name": f"Test Device Phase {phase.upper()}"
        }

        # MagicMock(name=...) sets the mock's own repr, not a `.name`
        # attribute - must be assigned after construction to actually be
        # readable as field.name (this is what async_setup_entry now uses
        # to look metadata up by field name).
        field = MagicMock(address=50001, unit="W")
        field.name = "ac_o_p_total"
        bluetti_device = MagicMock()
        bluetti_device.get_sensors.return_value = ["ac_o_p_total"]
        bluetti_device.get_field.return_value = field
        get_device_fn.return_value = bluetti_device

        from custom_components.bluetti_modbus.coordinator import PollingCoordinator

        coordinator = MagicMock(spec=PollingCoordinator, config_entry=MagicMock(), data={})
        coordinator.data = {}
        hass = MagicMock()
        entry = MagicMock(entry_id="entry1")
        entry.runtime_data = coordinator
        added = []

        await async_setup_entry(hass, entry, added.extend)

        self.assertEqual(len(added), 1)
        sensor = added[0]
        self.assertIsInstance(sensor, BluettiSensor)
        # ac_o_p_total is in field_metadata.FIELD_METADATA as a power
        # measurement - proves async_setup_entry actually looks metadata up
        # by field name, not from the (now removed) field object itself.
        self.assertEqual(sensor._attr_device_class, SensorDeviceClass.POWER)
        self.assertEqual(sensor._attr_state_class, SensorStateClass.MEASUREMENT)

    @patch("custom_components.bluetti_modbus.sensor.phase_device_info")
    @patch("custom_components.bluetti_modbus.sensor.get_device")
    @patch("custom_components.bluetti_modbus.sensor.dev_info")
    @patch("custom_components.bluetti_modbus.sensor.FullDeviceConfig")
    async def test_d_status_is_skipped_it_is_a_binary_sensor_field(
        self, config_cls, dev_info_fn, get_device_fn, phase_device_info_fn
    ):
        # d_status/d_timestamp (55111/55112) are S Meter-only fields (see
        # const.py) - dev_type must actually be "smeter" here, not some
        # other device, for this fixture to mean what it claims.
        config_cls.from_dict.return_value = MagicMock(dev_type="smeter", address="10.2.1.60")
        dev_info_fn.return_value = _device_info()
        phase_device_info_fn.side_effect = lambda address, coordinator, phase: {
            "name": f"Test Device Phase {phase.upper()}"
        }

        field = MagicMock(address=55112, unit=None)
        field.name = "d_timestamp"
        bluetti_device = MagicMock()
        bluetti_device.get_sensors.return_value = ["d_status", "d_timestamp"]
        bluetti_device.get_field.side_effect = lambda name: {"d_timestamp": field}[name]
        get_device_fn.return_value = bluetti_device

        from custom_components.bluetti_modbus.coordinator import PollingCoordinator

        coordinator = MagicMock(spec=PollingCoordinator, config_entry=MagicMock(), data={})
        coordinator.data = {}
        hass = MagicMock()
        entry = MagicMock(entry_id="entry1")
        entry.runtime_data = coordinator
        added = []

        await async_setup_entry(hass, entry, added.extend)

        # get_field("d_status") would raise (not in the side_effect dict) if
        # d_status weren't skipped before it's ever looked up.
        self.assertEqual([s._response_key for s in added], ["d_timestamp"])

    @patch("custom_components.bluetti_modbus.sensor.phase_device_info")
    @patch("custom_components.bluetti_modbus.sensor.get_device")
    @patch("custom_components.bluetti_modbus.sensor.dev_info")
    @patch("custom_components.bluetti_modbus.sensor.FullDeviceConfig")
    async def test_fault_and_warning_fields_become_code_sensors(
        self, config_cls, dev_info_fn, get_device_fn, phase_device_info_fn
    ):
        # Not plain sensors (const.py's FIELDS_NOT_SHOWN): one code sensor
        # each, counting the active E codes.
        config_cls.from_dict.return_value = MagicMock(dev_type="smeter", address="10.2.1.60")
        dev_info_fn.return_value = _device_info()
        phase_device_info_fn.side_effect = lambda address, coordinator, phase: {
            "name": f"Test Device Phase {phase.upper()}"
        }

        field = MagicMock(address=50001, unit="W")
        field.name = "ac_o_p_total"
        bluetti_device = MagicMock()
        bluetti_device.get_sensors.return_value = [
            "d_inverter_fault",
            "d_inverter_warning",
            "ac_o_p_total",
        ]
        bluetti_device.get_field.side_effect = lambda name: {"ac_o_p_total": field}[name]
        get_device_fn.return_value = bluetti_device

        from custom_components.bluetti_modbus.coordinator import PollingCoordinator

        coordinator = MagicMock(spec=PollingCoordinator, config_entry=MagicMock(), data={})
        coordinator.data = {}
        hass = MagicMock()
        entry = MagicMock(entry_id="entry1")
        entry.runtime_data = coordinator
        added = []

        await async_setup_entry(hass, entry, added.extend)

        # Both would raise on get_field (not in the side_effect dict) if
        # they weren't skipped by the plain-sensor loop.
        plain = [s._response_key for s in added if isinstance(s, BluettiSensor)]
        self.assertEqual(plain, ["ac_o_p_total"])
        codes = [s._field_name for s in added if isinstance(s, BluettiCodesSensor)]
        self.assertEqual(codes, ["d_inverter_fault", "d_inverter_warning"])

    @patch("custom_components.bluetti_modbus.sensor.phase_device_info")
    @patch("custom_components.bluetti_modbus.sensor.get_device")
    @patch("custom_components.bluetti_modbus.sensor.dev_info")
    @patch("custom_components.bluetti_modbus.sensor.FullDeviceConfig")
    async def test_writable_b_soc_low_is_skipped_number_py_handles_it(
        self, config_cls, dev_info_fn, get_device_fn, phase_device_info_fn
    ):
        # smeter, not balco260 - the FIELDS_SHOWN_VIA_NUMBER check itself
        # doesn't care about dev_type, and this sidesteps the unconditional
        # battery sub-device construction (see TestCreatesBatterySensors).
        config_cls.from_dict.return_value = MagicMock(dev_type="smeter", address="10.2.1.60")
        dev_info_fn.return_value = _device_info()
        phase_device_info_fn.side_effect = lambda address, coordinator, phase: {
            "name": f"Test Device Phase {phase.upper()}"
        }

        field = MagicMock(address=57016, unit="%", writable=True)
        field.name = "b_soc_low"
        bluetti_device = MagicMock()
        bluetti_device.get_sensors.return_value = ["b_soc_low"]
        bluetti_device.get_field.return_value = field
        get_device_fn.return_value = bluetti_device

        from custom_components.bluetti_modbus.coordinator import PollingCoordinator

        coordinator = MagicMock(spec=PollingCoordinator, config_entry=MagicMock(), data={})
        coordinator.data = {}
        hass = MagicMock()
        entry = MagicMock(entry_id="entry1")
        entry.runtime_data = coordinator
        added = []

        await async_setup_entry(hass, entry, added.extend)

        self.assertEqual(added, [])

    @patch("custom_components.bluetti_modbus.sensor.phase_device_info")
    @patch("custom_components.bluetti_modbus.sensor.get_device")
    @patch("custom_components.bluetti_modbus.sensor.dev_info")
    @patch("custom_components.bluetti_modbus.sensor.FullDeviceConfig")
    async def test_writable_ac_o_switch_is_skipped_switch_py_handles_it(
        self, config_cls, dev_info_fn, get_device_fn, phase_device_info_fn
    ):
        # smeter, not balco260 - the FIELDS_SHOWN_VIA_SWITCH check itself
        # doesn't care about dev_type, and this sidesteps the unconditional
        # battery sub-device construction (see TestCreatesBatterySensors).
        config_cls.from_dict.return_value = MagicMock(dev_type="smeter", address="10.2.1.60")
        dev_info_fn.return_value = _device_info()
        phase_device_info_fn.side_effect = lambda address, coordinator, phase: {
            "name": f"Test Device Phase {phase.upper()}"
        }

        field = MagicMock(address=57001, unit=None, writable=True)
        field.name = "ac_o_switch"
        bluetti_device = MagicMock()
        bluetti_device.get_sensors.return_value = ["ac_o_switch"]
        bluetti_device.get_field.return_value = field
        get_device_fn.return_value = bluetti_device

        from custom_components.bluetti_modbus.coordinator import PollingCoordinator

        coordinator = MagicMock(spec=PollingCoordinator, config_entry=MagicMock(), data={})
        coordinator.data = {}
        hass = MagicMock()
        entry = MagicMock(entry_id="entry1")
        entry.runtime_data = coordinator
        added = []

        await async_setup_entry(hass, entry, added.extend)

        self.assertEqual(added, [])

    @patch("custom_components.bluetti_modbus.sensor.phase_device_info")
    @patch("custom_components.bluetti_modbus.sensor.get_device")
    @patch("custom_components.bluetti_modbus.sensor.dev_info")
    @patch("custom_components.bluetti_modbus.sensor.FullDeviceConfig")
    async def test_skips_d_charging_mode_when_writable(
        self, config_cls, dev_info_fn, get_device_fn, phase_device_info_fn
    ):
        # select.py offers it, and the select already shows the current
        # mode. smeter for the same reason as the ac_o_switch test above.
        config_cls.from_dict.return_value = MagicMock(dev_type="smeter", address="10.2.1.60")
        dev_info_fn.return_value = _device_info()
        phase_device_info_fn.side_effect = lambda address, coordinator, phase: {
            "name": f"Test Device Phase {phase.upper()}"
        }

        field = MagicMock(address=57023, unit=None, writable=True)
        field.name = "d_charging_mode"
        bluetti_device = MagicMock()
        bluetti_device.get_sensors.return_value = ["d_charging_mode"]
        bluetti_device.get_field.return_value = field
        get_device_fn.return_value = bluetti_device

        from custom_components.bluetti_modbus.coordinator import PollingCoordinator

        coordinator = MagicMock(spec=PollingCoordinator, config_entry=MagicMock(), data={})
        coordinator.data = {}
        hass = MagicMock()
        entry = MagicMock(entry_id="entry1")
        entry.runtime_data = coordinator
        added = []

        await async_setup_entry(hass, entry, added.extend)

        self.assertEqual(added, [])

    @patch("custom_components.bluetti_modbus.sensor.battery_device_info")
    @patch("custom_components.bluetti_modbus.sensor.get_device")
    @patch("custom_components.bluetti_modbus.sensor.dev_info")
    @patch("custom_components.bluetti_modbus.sensor.FullDeviceConfig")
    async def test_non_writable_ac_o_switch_stays_a_sensor(
        self, config_cls, dev_info_fn, get_device_fn, battery_device_info_fn
    ):
        # e.g. the Apex 300 today: the schema knows about ac_o_switch, but
        # bluetti_modbus_lib doesn't mark it writable there yet - it must
        # stay readable as a plain sensor, not disappear.
        config_cls.from_dict.return_value = MagicMock(dev_type="pa030", address="10.2.1.60")
        dev_info_fn.return_value = _device_info()
        battery_device_info_fn.return_value = {"name": "Test Device Battery"}

        field = MagicMock(address=57001, unit=None, writable=False)
        field.name = "ac_o_switch"
        bluetti_device = MagicMock()
        bluetti_device.get_sensors.return_value = ["ac_o_switch"]
        bluetti_device.get_field.side_effect = lambda n: field if n == "ac_o_switch" else None
        get_device_fn.return_value = bluetti_device

        from custom_components.bluetti_modbus.coordinator import PollingCoordinator

        coordinator = MagicMock(spec=PollingCoordinator, config_entry=MagicMock(), data={})
        coordinator.data = {}
        hass = MagicMock()
        entry = MagicMock(entry_id="entry1")
        entry.runtime_data = coordinator
        added = []

        await async_setup_entry(hass, entry, added.extend)

        self.assertEqual([s._response_key for s in added], ["ac_o_switch"])

    @patch("custom_components.bluetti_modbus.sensor.battery_device_info")
    @patch("custom_components.bluetti_modbus.sensor.get_device")
    @patch("custom_components.bluetti_modbus.sensor.dev_info")
    @patch("custom_components.bluetti_modbus.sensor.FullDeviceConfig")
    async def test_identity_fields_are_skipped_they_feed_device_info_instead(
        self, config_cls, dev_info_fn, get_device_fn, battery_device_info_fn
    ):
        config_cls.from_dict.return_value = MagicMock(dev_type="balco260", address="10.2.1.60")
        dev_info_fn.return_value = _device_info()
        battery_device_info_fn.return_value = {"name": "Test Device Battery"}

        # Permissive - unlike a narrow dict-of-one, this also answers the
        # unconditional battery sub-device loop's PACK_INFO_FIELDS lookups
        # (b_soc, b_v, ...), which aren't this test's concern.
        def _field(name):
            f = MagicMock(address=50001, unit=None)
            f.name = name
            return f

        bluetti_device = MagicMock()
        bluetti_device.get_sensors.return_value = [
            "d_serial",
            "d_ver_arm",
            "d_ver_dsp",
            "b_ver_1",
            "d_iot_ver",
            "d_iot_serial",
            "d_num_inverters",
        ]
        bluetti_device.get_field.side_effect = _field
        get_device_fn.return_value = bluetti_device

        from custom_components.bluetti_modbus.coordinator import PollingCoordinator

        coordinator = MagicMock(spec=PollingCoordinator, config_entry=MagicMock(), data={})
        coordinator.data = {}
        hass = MagicMock()
        entry = MagicMock(entry_id="entry1")
        entry.runtime_data = coordinator
        added = []

        await async_setup_entry(hass, entry, added.extend)

        response_keys = {s._response_key for s in added}
        # d_iot_serial is no longer excluded - it's real data, just not "the"
        # device serial anymore (see const.py's FIELDS_SHOWN_VIA_DEVICE_INFO
        # - d_serial replaced it there, BLUETTI-confirmed as "the complete
        # device serial number"). d_num_inverters is unrelated, proving
        # normal fields still get through.
        self.assertIn("d_iot_serial", response_keys)
        self.assertIn("d_num_inverters", response_keys)
        # d_ver_arm/d_ver_dsp/d_iot_ver/d_serial feed the main DeviceInfo
        # instead; b_ver_1 feeds the battery sub-device's - never plain
        # sensors.
        self.assertNotIn("d_ver_arm", response_keys)
        self.assertNotIn("d_ver_dsp", response_keys)
        self.assertNotIn("b_ver_1", response_keys)
        self.assertNotIn("d_iot_ver", response_keys)
        self.assertNotIn("d_serial", response_keys)

    @patch("custom_components.bluetti_modbus.sensor.battery_device_info")
    @patch("custom_components.bluetti_modbus.sensor.get_device")
    @patch("custom_components.bluetti_modbus.sensor.dev_info")
    @patch("custom_components.bluetti_modbus.sensor.FullDeviceConfig")
    async def test_non_writable_b_soc_low_stays_a_sensor(
        self, config_cls, dev_info_fn, get_device_fn, battery_device_info_fn
    ):
        # e.g. the Apex 300 today: the schema knows about b_soc_low, but
        # bluetti_modbus_lib doesn't mark it writable there yet - it must
        # stay readable as a plain sensor, not disappear.
        config_cls.from_dict.return_value = MagicMock(dev_type="pa030", address="10.2.1.60")
        dev_info_fn.return_value = _device_info()
        battery_device_info_fn.return_value = {"name": "Test Device Battery"}

        field = MagicMock(address=57016, unit="%", writable=False)
        field.name = "b_soc_low"
        bluetti_device = MagicMock()
        bluetti_device.get_sensors.return_value = ["b_soc_low"]
        bluetti_device.get_field.side_effect = lambda n: field if n == "b_soc_low" else None
        get_device_fn.return_value = bluetti_device

        from custom_components.bluetti_modbus.coordinator import PollingCoordinator

        coordinator = MagicMock(spec=PollingCoordinator, config_entry=MagicMock(), data={})
        coordinator.data = {}
        hass = MagicMock()
        entry = MagicMock(entry_id="entry1")
        entry.runtime_data = coordinator
        added = []

        await async_setup_entry(hass, entry, added.extend)

        self.assertEqual([s._response_key for s in added], ["b_soc_low"])

    @patch("custom_components.bluetti_modbus.sensor.battery_device_info")
    @patch("custom_components.bluetti_modbus.sensor.get_device")
    @patch("custom_components.bluetti_modbus.sensor.dev_info")
    @patch("custom_components.bluetti_modbus.sensor.FullDeviceConfig")
    async def test_fp_hides_the_grid_feed_in_switch(
        self, config_cls, dev_info_fn, get_device_fn, battery_device_info_fn
    ):
        # The FridgePower is off-grid only (user manual): the grid feed-in
        # switch it serves has no function there - const.py's
        # FP_FIELDS_NOT_SHOWN. Other devices keep it.
        dev_info_fn.return_value = _device_info()
        battery_device_info_fn.return_value = {"name": "Test Device Battery"}

        def _field(name):
            f = MagicMock(address=50001, unit=None, writable=False)
            f.name = name
            return f

        bluetti_device = MagicMock()
        bluetti_device.get_sensors.return_value = ["g_o_switch", "d_num_inverters"]
        bluetti_device.get_field.side_effect = _field
        get_device_fn.return_value = bluetti_device

        from custom_components.bluetti_modbus.coordinator import PollingCoordinator

        for dev_type, shown in (("fp", False), ("balco260", True)):
            config_cls.from_dict.return_value = MagicMock(dev_type=dev_type, address="10.2.1.60")
            coordinator = MagicMock(spec=PollingCoordinator, config_entry=MagicMock(), data={})
            coordinator.data = {}
            hass = MagicMock()
            added = []

            await async_setup_entry(hass, MagicMock(entry_id="entry1", runtime_data=coordinator), added.extend)

            keys = {s._response_key for s in added}
            self.assertEqual("g_o_switch" in keys, shown, dev_type)
            self.assertIn("d_num_inverters", keys, dev_type)

    @patch("custom_components.bluetti_modbus.sensor.battery_device_info")
    @patch("custom_components.bluetti_modbus.sensor.get_device")
    @patch("custom_components.bluetti_modbus.sensor.dev_info")
    @patch("custom_components.bluetti_modbus.sensor.FullDeviceConfig")
    async def test_ac240_and_pa030_hide_what_they_misreport(
        self, config_cls, dev_info_fn, get_device_fn, battery_device_info_fn
    ):
        # const.py's AC240_FIELDS_NOT_SHOWN: on the AC240, d_iot_serial is the
        # unit's own serial and d_num_battery_packs a maximum.
        # PA030_FIELDS_NOT_SHOWN: the Apex 300's pack count reads 0. Other
        # devices keep both.
        dev_info_fn.return_value = _device_info()
        battery_device_info_fn.return_value = {"name": "Test Device Battery"}

        def _field(name):
            f = MagicMock(address=50001, unit=None, writable=False)
            f.name = name
            return f

        bluetti_device = MagicMock()
        bluetti_device.get_sensors.return_value = [
            "d_iot_serial",
            "d_num_battery_packs",
            "d_num_inverters",
        ]
        bluetti_device.get_field.side_effect = _field
        get_device_fn.return_value = bluetti_device

        from custom_components.bluetti_modbus.coordinator import PollingCoordinator

        for dev_type, serial_shown, packs_shown in (
            ("ac240", False, False),
            ("pa030", True, False),
            ("ac500", True, True),
        ):
            config_cls.from_dict.return_value = MagicMock(dev_type=dev_type, address="10.2.1.60")
            coordinator = MagicMock(spec=PollingCoordinator, config_entry=MagicMock(), data={})
            coordinator.data = {}
            hass = MagicMock()
            added = []

            await async_setup_entry(hass, MagicMock(entry_id="entry1", runtime_data=coordinator), added.extend)

            keys = {s._response_key for s in added}
            self.assertEqual("d_iot_serial" in keys, serial_shown, dev_type)
            self.assertEqual("d_num_battery_packs" in keys, packs_shown, dev_type)
            self.assertIn("d_num_inverters", keys, dev_type)

    @patch("custom_components.bluetti_modbus.sensor.battery_device_info")
    @patch("custom_components.bluetti_modbus.sensor.get_device")
    @patch("custom_components.bluetti_modbus.sensor.dev_info")
    @patch("custom_components.bluetti_modbus.sensor.FullDeviceConfig")
    async def test_only_a_balco_260_pv_ac_energy_reads_a_zero_as_unknown(
        self, config_cls, dev_info_fn, get_device_fn, battery_device_info_fn
    ):
        dev_info_fn.return_value = _device_info()
        battery_device_info_fn.return_value = {"name": "Test Device Battery"}

        def _field(name):
            f = MagicMock(address=50020, unit="kWh", writable=False)
            f.name = name
            return f

        bluetti_device = MagicMock()
        bluetti_device.get_sensors.return_value = ["pv_ac_e", "pv_i_e_total"]
        bluetti_device.get_field.side_effect = _field
        get_device_fn.return_value = bluetti_device

        from custom_components.bluetti_modbus.coordinator import PollingCoordinator

        for dev_type, expected in (("balco260", True), ("balco500", False)):
            config_cls.from_dict.return_value = MagicMock(dev_type=dev_type, address="10.2.1.60")
            coordinator = MagicMock(spec=PollingCoordinator, config_entry=MagicMock(), data={})
            added = []

            await async_setup_entry(
                MagicMock(), MagicMock(entry_id="entry1", runtime_data=coordinator), added.extend
            )

            flags = {s._response_key: s._zero_is_unknown for s in added}
            self.assertEqual(flags["pv_ac_e"], expected, dev_type)
            self.assertFalse(flags["pv_i_e_total"], dev_type)

    @patch("custom_components.bluetti_modbus.sensor.battery_device_info")
    @patch("custom_components.bluetti_modbus.sensor.get_device")
    @patch("custom_components.bluetti_modbus.sensor.dev_info")
    @patch("custom_components.bluetti_modbus.sensor.FullDeviceConfig")
    async def test_balco500_hides_its_empty_totals_and_shows_its_pack_temperature(
        self, config_cls, dev_info_fn, get_device_fn, battery_device_info_fn
    ):
        # const.py's BALCO500_FIELDS_NOT_SHOWN: those totals read 0 on a real
        # Balco 500. A Balco 260 keeps them. The Balco 500's pack temperature
        # is a real reading, enabled; the Balco 260's starts disabled.
        dev_info_fn.return_value = _device_info()
        battery_device_info_fn.return_value = {"name": "Test Device Battery"}
        hidden = [
            "d_num_battery_packs",
            "b_soc_total",
            "b_soh_total",
            "b_time_to_empty_total",
            "b_time_to_full_total",
        ]

        def _field(name):
            f = MagicMock(address=50001, unit=None, writable=False)
            f.name = name
            return f

        bluetti_device = MagicMock()
        bluetti_device.get_sensors.return_value = [*hidden, "d_num_inverters", "b_t_avg"]
        bluetti_device.get_field.side_effect = _field
        get_device_fn.return_value = bluetti_device

        from custom_components.bluetti_modbus.coordinator import PollingCoordinator

        for dev_type, shown in (("balco500", False), ("balco260", True)):
            config_cls.from_dict.return_value = MagicMock(dev_type=dev_type, address="10.2.1.60")
            coordinator = MagicMock(spec=PollingCoordinator, config_entry=MagicMock(), data={})
            coordinator.data = {}
            hass = MagicMock()
            added = []

            await async_setup_entry(hass, MagicMock(entry_id="entry1", runtime_data=coordinator), added.extend)

            by_key = {s._response_key: s for s in added}
            for name in hidden:
                self.assertEqual(name in by_key, shown, (dev_type, name))
            self.assertIn("d_num_inverters", by_key, dev_type)
            self.assertEqual(
                by_key["b_t_avg"]._attr_entity_registry_enabled_default, not shown, dev_type
            )

    @patch("custom_components.bluetti_modbus.sensor.get_device")
    @patch("custom_components.bluetti_modbus.sensor.dev_info")
    @patch("custom_components.bluetti_modbus.sensor.FullDeviceConfig")
    async def test_ac500_field_overrides(self, config_cls, dev_info_fn, get_device_fn):
        # AC500-only exceptions layered on top of the device-agnostic
        # metadata from field_metadata.py - see const.py's
        # AC500_FIELDS_NOT_SHOWN and sensor.py's dataclasses.replace()
        # overrides for the real-hardware evidence behind each one.
        config_cls.from_dict.return_value = MagicMock(dev_type="ac500", address="10.2.1.60")
        dev_info_fn.return_value = _device_info()

        def _field(name):
            f = MagicMock(address=50001, unit=None, writable=False)
            f.name = name
            return f

        bluetti_device = MagicMock()
        bluetti_device.get_sensors.return_value = [
            "g_i_switch",
            "b_soc_total",
            "pv_1_i_type",
            "pv_2_i_type",
            "pv_i_e_local",
            "d_num_inverters",
        ]
        bluetti_device.get_field.side_effect = _field
        get_device_fn.return_value = bluetti_device

        from custom_components.bluetti_modbus.coordinator import PollingCoordinator

        coordinator = MagicMock(spec=PollingCoordinator, config_entry=MagicMock(), data={})
        coordinator.data = {}
        hass = MagicMock()
        entry = MagicMock(entry_id="entry1")
        entry.runtime_data = coordinator
        added = []

        await async_setup_entry(hass, entry, added.extend)

        by_key = {s._response_key: s for s in added}
        # g_i_switch (stuck at 1 on real AC500 hardware) is excluded
        # outright - not even a diagnostic sensor.
        self.assertNotIn("g_i_switch", by_key)
        # d_num_inverters is unrelated, proving normal fields still get
        # through untouched.
        self.assertIn("d_num_inverters", by_key)
        # AC500 has no plain b_soc - b_soc_total is its only SoC reading, so
        # it earns the battery device class here (unlike Balco260/S Meter,
        # where b_soc already claims that role).
        self.assertEqual(by_key["b_soc_total"]._attr_device_class, SensorDeviceClass.BATTERY)
        # Unconfirmed on real AC500 hardware (both read "Reserve" with PV
        # strings connected) - disabled by default until confirmed.
        self.assertFalse(by_key["pv_1_i_type"]._attr_entity_registry_enabled_default)
        self.assertFalse(by_key["pv_2_i_type"]._attr_entity_registry_enabled_default)
        # A flat 0 on Balco260 (disabled by default there), but AC500's only
        # cumulative PV energy reading - stays on.
        self.assertTrue(by_key["pv_i_e_local"]._attr_entity_registry_enabled_default)

    @patch("custom_components.bluetti_modbus.sensor.pv_input_device_info")
    @patch("custom_components.bluetti_modbus.sensor.battery_device_info")
    @patch("custom_components.bluetti_modbus.sensor.get_device")
    @patch("custom_components.bluetti_modbus.sensor.dev_info")
    @patch("custom_components.bluetti_modbus.sensor.FullDeviceConfig")
    async def test_ep2000_pv_slots_energies_and_temperature(
        self, config_cls, dev_info_fn, get_device_fn, battery_device_info_fn, pv_info_fn
    ):
        # Two MPPTs reported as PV1/PV2, their devices named after the
        # tracker; PV energy counters that read zero start off; the pack
        # temperature is real.
        battery_device_info_fn.return_value = {"name": "Test Device Battery"}
        names = ["pv_1_i_p", "pv_2_i_c", "pv_i_e_total", "pv_ac_p", "pv_ac_e", "b_t_avg"]
        for dev_type, ep2000 in (("ep2000", True), ("balco260", False)):
            pv_info_fn.reset_mock()
            pv_info_fn.side_effect = lambda address, coordinator, n, mppt: {"input": n}
            config_cls.from_dict.return_value = MagicMock(dev_type=dev_type, address="10.2.1.60")
            dev_info_fn.return_value = _device_info()

            def _field(name):
                f = MagicMock(address=50269, unit="W", writable=False, convert=None, scale=1)
                f.name = name
                return f

            bluetti_device = MagicMock()
            bluetti_device.get_sensors.return_value = names
            bluetti_device.get_field.side_effect = _field
            get_device_fn.return_value = bluetti_device

            from custom_components.bluetti_modbus.coordinator import PollingCoordinator

            coordinator = MagicMock(spec=PollingCoordinator, config_entry=MagicMock(), data={})
            coordinator.data = {}
            hass = MagicMock()
            added = []

            await async_setup_entry(hass, MagicMock(entry_id="entry1", runtime_data=coordinator), added.extend)

            by_key = {s._response_key: s for s in added}
            self.assertEqual(by_key["pv_1_i_p"]._attr_translation_key, "input_power")
            self.assertEqual(by_key["pv_2_i_c"]._attr_translation_key, "input_current")
            self.assertEqual(by_key["pv_1_i_p"]._attr_device_info, {"input": 1})
            self.assertEqual(by_key["pv_2_i_c"]._attr_device_info, {"input": 2})
            self.assertEqual(
                pv_info_fn.call_args_list,
                [
                    call("10.2.1.60", coordinator, 1, mppt=ep2000),
                    call("10.2.1.60", coordinator, 2, mppt=ep2000),
                ],
            )
            self.assertTrue(by_key["pv_1_i_p"].unique_id.endswith("pv_1_i_p"))
            for name in ("pv_i_e_total", "pv_ac_p", "pv_ac_e"):
                self.assertEqual(
                    by_key[name]._attr_entity_registry_enabled_default, not ep2000, name
                )
            self.assertEqual(by_key["b_t_avg"]._attr_entity_registry_enabled_default, ep2000)

    @patch("custom_components.bluetti_modbus.sensor.battery_device_info")
    @patch("custom_components.bluetti_modbus.sensor.get_device")
    @patch("custom_components.bluetti_modbus.sensor.dev_info")
    @patch("custom_components.bluetti_modbus.sensor.FullDeviceConfig")
    async def test_ep2000_grid_total_starts_disabled(
        self, config_cls, dev_info_fn, get_device_fn, battery_device_info_fn
    ):
        # The sum of the phases without their signs on this model: the
        # per-phase powers are the readings to use.
        battery_device_info_fn.return_value = {"name": "Test Device Battery"}
        for dev_type, enabled in (("ep2000", False), ("balco260", True)):
            config_cls.from_dict.return_value = MagicMock(dev_type=dev_type, address="10.2.1.60")
            dev_info_fn.return_value = _device_info()

            def _field(name):
                f = MagicMock(address=50006, unit="W", writable=False, convert=None, scale=1)
                f.name = name
                return f

            bluetti_device = MagicMock()
            bluetti_device.get_sensors.return_value = ["g_i_p_total"]
            bluetti_device.get_field.side_effect = _field
            get_device_fn.return_value = bluetti_device

            from custom_components.bluetti_modbus.coordinator import PollingCoordinator

            coordinator = MagicMock(spec=PollingCoordinator, config_entry=MagicMock(), data={})
            coordinator.data = {}
            hass = MagicMock()
            added = []

            await async_setup_entry(hass, MagicMock(entry_id="entry1", runtime_data=coordinator), added.extend)

            by_key = {s._response_key: s for s in added}
            self.assertEqual(
                by_key["g_i_p_total"]._attr_entity_registry_enabled_default, enabled, dev_type
            )

    @patch("custom_components.bluetti_modbus.sensor.get_device")
    @patch("custom_components.bluetti_modbus.sensor.dev_info")
    @patch("custom_components.bluetti_modbus.sensor.FullDeviceConfig")
    async def test_ac200l_shares_ac500s_field_overrides(self, config_cls, dev_info_fn, get_device_fn):
        # Same register family as AC500 (bluetti-registers#31): no plain
        # b_soc, PV types unverified, no pv_i_e_total - the three AC500
        # exceptions apply.
        config_cls.from_dict.return_value = MagicMock(dev_type="ac200l", address="10.2.1.60")
        dev_info_fn.return_value = _device_info()

        def _field(name):
            f = MagicMock(address=50001, unit=None, writable=False)
            f.name = name
            return f

        bluetti_device = MagicMock()
        bluetti_device.get_sensors.return_value = [
            "b_soc_total",
            "pv_1_i_type",
            "pv_i_e_local",
            "d_num_inverters",
        ]
        bluetti_device.get_field.side_effect = _field
        get_device_fn.return_value = bluetti_device

        from custom_components.bluetti_modbus.coordinator import PollingCoordinator

        coordinator = MagicMock(spec=PollingCoordinator, config_entry=MagicMock(), data={})
        coordinator.data = {}
        hass = MagicMock()
        entry = MagicMock(entry_id="entry1")
        entry.runtime_data = coordinator
        added = []

        await async_setup_entry(hass, entry, added.extend)

        by_key = {s._response_key: s for s in added}
        self.assertIn("d_num_inverters", by_key)
        self.assertEqual(by_key["b_soc_total"]._attr_device_class, SensorDeviceClass.BATTERY)
        self.assertFalse(by_key["pv_1_i_type"]._attr_entity_registry_enabled_default)
        self.assertTrue(by_key["pv_i_e_local"]._attr_entity_registry_enabled_default)

    @patch("custom_components.bluetti_modbus.sensor.pv_input_device_info")
    @patch("custom_components.bluetti_modbus.sensor.dev_info")
    @patch("custom_components.bluetti_modbus.sensor.FullDeviceConfig")
    async def test_ac200l_grid_voltage_is_a_station_sensor(
        self, config_cls, dev_info_fn, pv_input_device_info_fn
    ):
        # 50236, read on an AC200PL in whole volts (bluetti-registers#94):
        # one grid phase, so on the station, enabled, as on the AC240.
        config_cls.from_dict.return_value = MagicMock(dev_type="ac200l", address="10.2.1.60")
        station = _device_info()
        dev_info_fn.return_value = station
        pv_input_device_info_fn.return_value = {"name": "Test Device PV 1"}

        from custom_components.bluetti_modbus.coordinator import PollingCoordinator

        coordinator = MagicMock(spec=PollingCoordinator, config_entry=MagicMock(), data={})
        coordinator.data = {}
        hass = MagicMock()
        entry = MagicMock(entry_id="entry1")
        entry.runtime_data = coordinator
        added = []

        await async_setup_entry(hass, entry, added.extend)

        voltage = {getattr(s, "_response_key", None): s for s in added}["g_1_i_v"]
        self.assertIs(voltage.device_info, station)
        self.assertEqual(voltage._attr_device_class, SensorDeviceClass.VOLTAGE)
        self.assertEqual(voltage._attr_native_unit_of_measurement, "V")
        self.assertTrue(voltage._attr_entity_registry_enabled_default)

    @patch("custom_components.bluetti_modbus.sensor.get_device")
    @patch("custom_components.bluetti_modbus.sensor.dev_info")
    @patch("custom_components.bluetti_modbus.sensor.FullDeviceConfig")
    async def test_ep500p_shares_ac500s_field_overrides_but_keeps_g_i_switch(
        self, config_cls, dev_info_fn, get_device_fn
    ):
        # AC500's register set read on a real EP500P (bluetti-registers
        # #35): the three AC500 exceptions apply - but its g_i_switch read
        # 0 there, not AC500's stuck 1, so AC500_FIELDS_NOT_SHOWN does not,
        # and the (read-only) switch state stays a sensor.
        config_cls.from_dict.return_value = MagicMock(dev_type="ep500p", address="10.2.1.60")
        dev_info_fn.return_value = _device_info()

        def _field(name):
            f = MagicMock(address=50001, unit=None, writable=False)
            f.name = name
            return f

        bluetti_device = MagicMock()
        bluetti_device.get_sensors.return_value = [
            "b_soc_total",
            "pv_1_i_type",
            "pv_i_e_local",
            "g_i_switch",
        ]
        bluetti_device.get_field.side_effect = _field
        get_device_fn.return_value = bluetti_device

        from custom_components.bluetti_modbus.coordinator import PollingCoordinator

        coordinator = MagicMock(spec=PollingCoordinator, config_entry=MagicMock(), data={})
        coordinator.data = {}
        hass = MagicMock()
        entry = MagicMock(entry_id="entry1")
        entry.runtime_data = coordinator
        added = []

        await async_setup_entry(hass, entry, added.extend)

        by_key = {s._response_key: s for s in added}
        self.assertIn("g_i_switch", by_key)
        self.assertEqual(by_key["b_soc_total"]._attr_device_class, SensorDeviceClass.BATTERY)
        self.assertFalse(by_key["pv_1_i_type"]._attr_entity_registry_enabled_default)
        self.assertTrue(by_key["pv_i_e_local"]._attr_entity_registry_enabled_default)

    @patch("custom_components.bluetti_modbus.sensor.get_device")
    @patch("custom_components.bluetti_modbus.sensor.dev_info")
    @patch("custom_components.bluetti_modbus.sensor.FullDeviceConfig")
    async def test_ac300_shares_ac500s_battery_and_pv_energy_overrides(
        self, config_cls, dev_info_fn, get_device_fn
    ):
        # AC500's register set read on a real AC300 (bluetti-registers#47):
        # no plain b_soc, and pv_i_e_local is the app's PV yield, the only
        # cumulative PV energy the profile has.
        config_cls.from_dict.return_value = MagicMock(dev_type="ac300", address="10.2.1.60")
        dev_info_fn.return_value = _device_info()

        def _field(name):
            f = MagicMock(address=50001, unit=None, writable=False)
            f.name = name
            return f

        bluetti_device = MagicMock()
        bluetti_device.get_sensors.return_value = ["b_soc_total", "pv_i_e_local"]
        bluetti_device.get_field.side_effect = _field
        get_device_fn.return_value = bluetti_device

        from custom_components.bluetti_modbus.coordinator import PollingCoordinator

        coordinator = MagicMock(spec=PollingCoordinator, config_entry=MagicMock(), data={})
        coordinator.data = {}
        hass = MagicMock()
        entry = MagicMock(entry_id="entry1")
        entry.runtime_data = coordinator
        added = []

        await async_setup_entry(hass, entry, added.extend)

        by_key = {s._response_key: s for s in added}
        self.assertEqual(by_key["b_soc_total"]._attr_device_class, SensorDeviceClass.BATTERY)
        self.assertTrue(by_key["pv_i_e_local"]._attr_entity_registry_enabled_default)

    @patch("custom_components.bluetti_modbus.sensor.battery_device_info")
    @patch("custom_components.bluetti_modbus.sensor.get_device")
    @patch("custom_components.bluetti_modbus.sensor.dev_info")
    @patch("custom_components.bluetti_modbus.sensor.FullDeviceConfig")
    async def test_pa030_shares_ac500s_overrides_but_keeps_its_pv_types(
        self, config_cls, dev_info_fn, get_device_fn, battery_device_info_fn
    ):
        # AC500's register set read in full on a real Apex 300
        # (bluetti-registers#49): no plain b_soc, so the battery-class
        # exception applies. The PV type one does not - both strings read
        # DcPv there, the mapping Balco260 confirms - and it serves
        # pv_i_e_total, so pv_i_e_local stays the disabled repeat it is on the
        # Balco family.
        config_cls.from_dict.return_value = MagicMock(dev_type="pa030", address="10.2.1.60")
        dev_info_fn.return_value = _device_info()
        battery_device_info_fn.return_value = {"name": "Test Device Battery"}

        def _field(name):
            f = MagicMock(address=50001, unit=None, writable=False)
            f.name = name
            return f

        bluetti_device = MagicMock()
        bluetti_device.get_sensors.return_value = [
            "b_soc_total",
            "pv_1_i_type",
            "pv_2_i_type",
            "pv_i_e_local",
        ]
        bluetti_device.get_field.side_effect = _field
        get_device_fn.return_value = bluetti_device

        from custom_components.bluetti_modbus.coordinator import PollingCoordinator

        coordinator = MagicMock(spec=PollingCoordinator, config_entry=MagicMock(), data={})
        coordinator.data = {}
        hass = MagicMock()
        entry = MagicMock(entry_id="entry1")
        entry.runtime_data = coordinator
        added = []

        await async_setup_entry(hass, entry, added.extend)

        by_key = {s._response_key: s for s in added}
        self.assertEqual(by_key["b_soc_total"]._attr_device_class, SensorDeviceClass.BATTERY)
        self.assertTrue(by_key["pv_1_i_type"]._attr_entity_registry_enabled_default)
        self.assertTrue(by_key["pv_2_i_type"]._attr_entity_registry_enabled_default)
        self.assertFalse(by_key["pv_i_e_local"]._attr_entity_registry_enabled_default)

    @patch("custom_components.bluetti_modbus.sensor.phase_device_info")
    @patch("custom_components.bluetti_modbus.sensor.get_device")
    @patch("custom_components.bluetti_modbus.sensor.dev_info")
    @patch("custom_components.bluetti_modbus.sensor.FullDeviceConfig")
    async def test_smeter_routes_phase_fields_to_their_own_sub_device(
        self, config_cls, dev_info_fn, get_device_fn, phase_device_info_fn
    ):
        config_cls.from_dict.return_value = MagicMock(dev_type="smeter", address="10.2.1.60")
        dev_info_fn.return_value = _device_info()
        phase_device_info_fn.side_effect = lambda address, coordinator, phase: {
            "name": f"Test Device Phase {phase.upper()}"
        }

        main_field = MagicMock(address=55112, unit=None)
        main_field.name = "d_timestamp"
        phase_a_field = MagicMock(address=55114, unit="V")
        phase_a_field.name = "ac_a_v"
        import_field = MagicMock(address=55168, unit="kWh")
        import_field.name = "g_i_e_total"
        bluetti_device = MagicMock()
        bluetti_device.get_sensors.return_value = ["d_timestamp", "ac_a_v", "g_i_e_total"]
        bluetti_device.get_field.side_effect = lambda name: {
            "d_timestamp": main_field,
            "ac_a_v": phase_a_field,
            "g_i_e_total": import_field,
        }[name]
        get_device_fn.return_value = bluetti_device

        from custom_components.bluetti_modbus.coordinator import PollingCoordinator

        coordinator = MagicMock(spec=PollingCoordinator, config_entry=MagicMock(), data={})
        coordinator.data = {}
        hass = MagicMock()
        entry = MagicMock(entry_id="entry1")
        entry.runtime_data = coordinator
        added = []

        await async_setup_entry(hass, entry, added.extend)

        by_key = {s._response_key: s for s in added}
        self.assertEqual(by_key["d_timestamp"].device_info, _device_info())
        self.assertEqual(
            by_key["ac_a_v"].device_info, {"name": "Test Device Phase A"}
        )
        phase_device_info_fn.assert_any_call("10.2.1.60", coordinator, "a")
        # Named by its device class on the phase's device ("Voltage").
        self.assertIsNone(by_key["ac_a_v"]._attr_translation_key)
        self.assertEqual(by_key["d_timestamp"]._attr_translation_key, "d_timestamp")
        # Named as on the BLUETTI app's meter screen, not as on a station.
        self.assertEqual(by_key["g_i_e_total"]._attr_translation_key, "smeter_g_i_e_total")
        # Its unique_id is still built from the field: history is kept.
        self.assertTrue(by_key["g_i_e_total"].unique_id.endswith("_test_device_g_i_e_total"))

    @patch("custom_components.bluetti_modbus.sensor.INDIVIDUAL_BC260_PACKS_CONFIRMED", True)
    @patch("custom_components.bluetti_modbus.sensor.battery_device_info")
    @patch("custom_components.bluetti_modbus.sensor.pack_device_info")
    @patch("custom_components.bluetti_modbus.sensor.get_device")
    @patch("custom_components.bluetti_modbus.sensor.dev_info")
    @patch("custom_components.bluetti_modbus.sensor.FullDeviceConfig")
    async def test_creates_pack_sensors_when_multiple_packs_are_present(
        self, config_cls, dev_info_fn, get_device_fn, pack_device_info_fn, battery_device_info_fn
    ):
        config_cls.from_dict.return_value = MagicMock(dev_type="balco260", address="10.2.1.60")
        dev_info_fn.return_value = _device_info()
        # The coordinator is passed along so a pack can be named after its
        # own b_type - see sub_device_model().
        pack_device_info_fn.side_effect = lambda hass, entry, pack_num, coordinator: {
            "name": f"Test Device Pack {pack_num}"
        }
        battery_device_info_fn.return_value = {"name": "Test Device Battery"}

        def _field(name):
            f = MagicMock(address=51221, unit="%", writable=False)
            f.name = name
            return f

        bluetti_device = MagicMock()
        bluetti_device.get_sensors.return_value = []  # main-loop sensors irrelevant here
        bluetti_device.get_field.side_effect = _field
        get_device_fn.return_value = bluetti_device

        from custom_components.bluetti_modbus.coordinator import PollingCoordinator
        from custom_components.bluetti_modbus.vendor.bluetti_modbus_lib import (
            PACK_INFO_FIELDS,
        )

        coordinator = MagicMock(spec=PollingCoordinator, config_entry=MagicMock(), data={})
        coordinator.data = {"d_num_battery_packs": 2}
        hass = MagicMock()
        entry = MagicMock(entry_id="entry1")
        entry.runtime_data = coordinator
        added = []

        await async_setup_entry(hass, entry, added.extend)

        # The unconditional battery sub-device (see
        # TestCreatesBatterySensors) also creates sensors now - filter this
        # test's own assertions down to pack 2's, which are what it's
        # actually about.
        pack_sensors = [s for s in added if s._response_key.startswith("pack_2_")]
        self.assertEqual(len(pack_sensors), len(PACK_INFO_FIELDS - BATTERY_FIELDS_NOT_SHOWN))
        self.assertEqual(pack_sensors[0].device_info, {"name": "Test Device Pack 2"})

    @patch("custom_components.bluetti_modbus.sensor.battery_device_info")
    @patch("custom_components.bluetti_modbus.sensor.pack_device_info")
    @patch("custom_components.bluetti_modbus.sensor.get_device")
    @patch("custom_components.bluetti_modbus.sensor.dev_info")
    @patch("custom_components.bluetti_modbus.sensor.FullDeviceConfig")
    async def test_a_fridgepower_bc200_gets_its_own_pack_sensors(
        self, config_cls, dev_info_fn, get_device_fn, pack_device_info_fn, battery_device_info_fn
    ):
        # bluetti-registers#38: a FridgePower counts its BC200 the way a
        # Balco 260 counts its BC260 packs, d_num_battery_packs 2.
        config_cls.from_dict.return_value = MagicMock(dev_type="fp", address="10.2.1.60")
        dev_info_fn.return_value = _device_info()
        pack_device_info_fn.side_effect = lambda hass, entry, pack_num, coordinator: {
            "name": f"Test Device Pack {pack_num}"
        }
        battery_device_info_fn.return_value = {"name": "Test Device Battery"}
        bluetti_device = MagicMock()
        bluetti_device.get_sensors.return_value = []
        bluetti_device.get_field.side_effect = _pack_field
        get_device_fn.return_value = bluetti_device

        from custom_components.bluetti_modbus.coordinator import PollingCoordinator
        from custom_components.bluetti_modbus.vendor.bluetti_modbus_lib import (
            PACK_INFO_FIELDS,
        )

        coordinator = MagicMock(spec=PollingCoordinator, config_entry=MagicMock(), data={})
        coordinator.data = {"d_num_battery_packs": 2}
        hass = MagicMock()
        entry = MagicMock(entry_id="entry1")
        entry.runtime_data = coordinator
        added = []

        await async_setup_entry(hass, entry, added.extend)

        pack_sensors = [s for s in added if s._response_key.startswith("pack_2_")]
        self.assertEqual(len(pack_sensors), len(PACK_INFO_FIELDS - BATTERY_FIELDS_NOT_SHOWN))
        self.assertEqual(pack_sensors[0].device_info, {"name": "Test Device Pack 2"})
        self.assertFalse([s for s in added if s._response_key.startswith("pack_3_")])

    @patch("custom_components.bluetti_modbus.sensor.pack_device_info")
    @patch("custom_components.bluetti_modbus.sensor.battery_device_info")
    @patch("custom_components.bluetti_modbus.sensor.get_device")
    @patch("custom_components.bluetti_modbus.sensor.dev_info")
    @patch("custom_components.bluetti_modbus.sensor.FullDeviceConfig")
    @patch("custom_components.bluetti_modbus.sensor.INDIVIDUAL_BC260_PACKS_CONFIRMED", False)
    async def test_no_pack_sensors_when_the_gate_is_off(
        self, config_cls, dev_info_fn, get_device_fn, battery_device_info_fn, pack_device_info_fn
    ):
        # INDIVIDUAL_BC260_PACKS_CONFIRMED is True by default now (#55) -
        # the gate itself still works, proven by patching it back to False.
        config_cls.from_dict.return_value = MagicMock(dev_type="balco260", address="10.2.1.60")
        dev_info_fn.return_value = _device_info()
        battery_device_info_fn.return_value = {"name": "Test Device Battery"}
        bluetti_device = MagicMock()
        bluetti_device.get_sensors.return_value = []
        bluetti_device.get_field.side_effect = _pack_field
        get_device_fn.return_value = bluetti_device

        from custom_components.bluetti_modbus.coordinator import PollingCoordinator

        coordinator = MagicMock(spec=PollingCoordinator, config_entry=MagicMock(), data={})
        coordinator.data = {"d_num_battery_packs": 4}
        hass = MagicMock()
        entry = MagicMock(entry_id="entry1")
        entry.runtime_data = coordinator
        added = []

        await async_setup_entry(hass, entry, added.extend)

        pack_device_info_fn.assert_not_called()
        self.assertEqual([s for s in added if s._response_key.startswith("pack_")], [])

    @patch("custom_components.bluetti_modbus.sensor.INDIVIDUAL_BC260_PACKS_CONFIRMED", True)
    @patch("custom_components.bluetti_modbus.sensor.battery_device_info")
    @patch("custom_components.bluetti_modbus.sensor.get_device")
    @patch("custom_components.bluetti_modbus.sensor.dev_info")
    @patch("custom_components.bluetti_modbus.sensor.FullDeviceConfig")
    async def test_no_pack_sensors_for_a_single_installed_pack(
        self, config_cls, dev_info_fn, get_device_fn, battery_device_info_fn
    ):
        config_cls.from_dict.return_value = MagicMock(dev_type="balco260", address="10.2.1.60")
        dev_info_fn.return_value = _device_info()
        battery_device_info_fn.return_value = {"name": "Test Device Battery"}
        bluetti_device = MagicMock()
        bluetti_device.get_sensors.return_value = []
        bluetti_device.get_field.side_effect = _pack_field
        get_device_fn.return_value = bluetti_device

        from custom_components.bluetti_modbus.coordinator import PollingCoordinator

        coordinator = MagicMock(spec=PollingCoordinator, config_entry=MagicMock(), data={})
        coordinator.data = {"d_num_battery_packs": 1}
        hass = MagicMock()
        entry = MagicMock(entry_id="entry1")
        entry.runtime_data = coordinator
        added = []

        await async_setup_entry(hass, entry, added.extend)

        # No BC260 pack sub-device (1 = only the built-in battery) - but the
        # battery's own sensors (unconditional, unprefixed) are still there.
        self.assertEqual([s for s in added if s._response_key.startswith("pack_")], [])
        self.assertTrue(len(added) > 0)

    @patch("custom_components.bluetti_modbus.sensor.INDIVIDUAL_BC260_PACKS_CONFIRMED", True)
    @patch("custom_components.bluetti_modbus.sensor.battery_device_info")
    @patch("custom_components.bluetti_modbus.sensor.get_device")
    @patch("custom_components.bluetti_modbus.sensor.dev_info")
    @patch("custom_components.bluetti_modbus.sensor.FullDeviceConfig")
    async def test_no_pack_sensors_for_zero_installed_packs(
        self, config_cls, dev_info_fn, get_device_fn, battery_device_info_fn
    ):
        # The most common real-world value for a bare Balco260 with no BC260
        # pack attached at all - distinct from "1" (see the test above) and
        # from "missing" (coordinator.data.get() returning None, also
        # excluded by the isinstance check in sensor.py). Confirmed against
        # real hardware this session.
        config_cls.from_dict.return_value = MagicMock(dev_type="balco260", address="10.2.1.60")
        dev_info_fn.return_value = _device_info()
        battery_device_info_fn.return_value = {"name": "Test Device Battery"}
        bluetti_device = MagicMock()
        bluetti_device.get_sensors.return_value = []
        bluetti_device.get_field.side_effect = _pack_field
        get_device_fn.return_value = bluetti_device

        from custom_components.bluetti_modbus.coordinator import PollingCoordinator

        coordinator = MagicMock(spec=PollingCoordinator, config_entry=MagicMock(), data={})
        coordinator.data = {"d_num_battery_packs": 0}
        hass = MagicMock()
        entry = MagicMock(entry_id="entry1")
        entry.runtime_data = coordinator
        added = []

        await async_setup_entry(hass, entry, added.extend)

        # The built-in battery's own sensors are still there even with 0
        # total packs reported - "0" doesn't mean "no battery at all", see
        # battery_device_info()'s own docstring.
        self.assertEqual([s for s in added if s._response_key.startswith("pack_")], [])
        self.assertTrue(len(added) > 0)

    @patch("custom_components.bluetti_modbus.sensor.FullDeviceConfig")
    async def test_no_coordinator_does_not_add_entities(self, config_cls):
        config_cls.from_dict.return_value = MagicMock(dev_type="balco260", address="10.2.1.60")

        hass = MagicMock()
        entry = MagicMock(entry_id="entry1")
        entry.runtime_data = MagicMock()
        async_add_entities = MagicMock()

        await async_setup_entry(hass, entry, async_add_entities)

        async_add_entities.assert_not_called()


class TestCreatesBatterySensors(unittest.IsolatedAsyncioTestCase):
    """Balco260's built-in battery, on its own sub-device (const.py's
    FIELDS_SHOWN_VIA_BATTERY_DEVICE_INFO) - same PACK_INFO_FIELDS block as
    BC260 packs 2..5 (TestAsyncSetupEntry's pack tests), but unconditional
    (a Balco260 always has a built-in battery) and without a pack_num
    prefix (its data comes from the main device's own read, under plain
    field names - see coordinator.py)."""

    @patch("custom_components.bluetti_modbus.sensor.battery_device_info")
    @patch("custom_components.bluetti_modbus.sensor.get_device")
    @patch("custom_components.bluetti_modbus.sensor.dev_info")
    @patch("custom_components.bluetti_modbus.sensor.FullDeviceConfig")
    async def test_creates_a_sensor_per_field_except_the_battery_device_info_ones(
        self, config_cls, dev_info_fn, get_device_fn, battery_device_info_fn
    ):
        config_cls.from_dict.return_value = MagicMock(dev_type="balco260", address="10.2.1.60")
        dev_info_fn.return_value = _device_info()
        battery_device_info_fn.return_value = {"name": "Test Device Battery"}

        bluetti_device = MagicMock()
        bluetti_device.get_sensors.return_value = []  # main-loop sensors irrelevant here
        bluetti_device.get_field.side_effect = _pack_field
        get_device_fn.return_value = bluetti_device

        from custom_components.bluetti_modbus.coordinator import PollingCoordinator
        from custom_components.bluetti_modbus.vendor.bluetti_modbus_lib import (
            PACK_INFO_FIELDS,
        )

        coordinator = MagicMock(spec=PollingCoordinator, config_entry=MagicMock(), data={})
        coordinator.data = {}  # no BC260 packs - the battery still gets sensors
        hass = MagicMock()
        entry = MagicMock(entry_id="entry1")
        entry.runtime_data = coordinator
        added = []

        await async_setup_entry(hass, entry, added.extend)

        response_keys = {s._response_key for s in added}
        # b_serial and the firmware slots b_ver_1-4 feed the battery's own
        # DeviceInfo instead (see FIELDS_SHOWN_VIA_BATTERY_DEVICE_INFO) - not
        # sensors here.
        self.assertEqual(
            response_keys,
            PACK_INFO_FIELDS - FIELDS_SHOWN_VIA_BATTERY_DEVICE_INFO - BATTERY_FIELDS_NOT_SHOWN,
        )
        # No pack_N_ prefix - unlike packs 2+, unprefixed (see the class
        # docstring).
        self.assertTrue(all("pack_" not in k for k in response_keys))
        self.assertTrue(all(s.device_info == {"name": "Test Device Battery"} for s in added))

    @patch("custom_components.bluetti_modbus.sensor.battery_device_info")
    @patch("custom_components.bluetti_modbus.sensor.get_device")
    @patch("custom_components.bluetti_modbus.sensor.dev_info")
    @patch("custom_components.bluetti_modbus.sensor.FullDeviceConfig")
    async def test_fridgepower_gets_the_battery_sub_device_too(
        self, config_cls, dev_info_fn, get_device_fn, battery_device_info_fn
    ):
        # A FridgePower is a Balco-family device with the same built-in
        # battery block at the main unit's address (bluetti-registers#38)
        # - const.py's BUILT_IN_BATTERY_DEV_TYPES. Without this gate its
        # b_soc/b_v/... would be skipped from the main device (they are
        # PACK_INFO_FIELDS) and shown nowhere.
        config_cls.from_dict.return_value = MagicMock(dev_type="fp", address="10.2.1.60")
        dev_info_fn.return_value = _device_info()
        battery_device_info_fn.return_value = {"name": "Test Device Battery"}

        bluetti_device = MagicMock()
        bluetti_device.get_sensors.return_value = []
        bluetti_device.get_field.side_effect = _pack_field
        get_device_fn.return_value = bluetti_device

        from custom_components.bluetti_modbus.coordinator import PollingCoordinator
        from custom_components.bluetti_modbus.vendor.bluetti_modbus_lib import (
            PACK_INFO_FIELDS,
        )

        coordinator = MagicMock(spec=PollingCoordinator, config_entry=MagicMock(), data={})
        coordinator.data = {}
        hass = MagicMock()
        entry = MagicMock(entry_id="entry1")
        entry.runtime_data = coordinator
        added = []

        await async_setup_entry(hass, entry, added.extend)

        response_keys = {s._response_key for s in added}
        self.assertEqual(
            response_keys,
            PACK_INFO_FIELDS - FIELDS_SHOWN_VIA_BATTERY_DEVICE_INFO - BATTERY_FIELDS_NOT_SHOWN,
        )
        self.assertTrue(all(s.device_info == {"name": "Test Device Battery"} for s in added))

    @patch("custom_components.bluetti_modbus.sensor.battery_device_info")
    @patch("custom_components.bluetti_modbus.sensor.dev_info")
    @patch("custom_components.bluetti_modbus.sensor.FullDeviceConfig")
    async def test_apex_300_battery_shows_the_part_of_the_block_it_serves(
        self, config_cls, dev_info_fn, battery_device_info_fn
    ):
        # The Apex 300's pack block is its own battery, and it serves only
        # part of it (bluetti-registers#49): the battery sub-device shows
        # those fields and skips the rest, against the real profile.
        config_cls.from_dict.return_value = MagicMock(dev_type="pa030", address="10.2.1.60")
        dev_info_fn.return_value = _device_info()
        battery = {"name": "Test Device Battery"}
        battery_device_info_fn.return_value = battery

        from custom_components.bluetti_modbus.coordinator import PollingCoordinator

        coordinator = MagicMock(spec=PollingCoordinator, config_entry=MagicMock(), data={})
        coordinator.data = {}
        hass = MagicMock()
        entry = MagicMock(entry_id="entry1")
        entry.runtime_data = coordinator
        added = []

        await async_setup_entry(hass, entry, added.extend)

        on_battery = {s._response_key for s in added if s.device_info is battery}
        self.assertEqual(on_battery, {"b_ver_count", "b_soc", "b_cell_count", "b_ntc_count"})

    def test_every_profile_with_a_battery_block_gets_the_battery_sub_device(self):
        # PACK_INFO_FIELDS are always skipped from the main device, so a
        # profile carrying them must have the battery sub-device to receive
        # them, or its battery's SOC, health, cycles and identity are shown
        # nowhere - what the EP2000 and the Balco 500 were missing. Checked
        # against the real profiles, both ways.
        from custom_components.bluetti_modbus.const import (
            BUILT_IN_BATTERY_DEV_TYPES,
            DEVICE_TYPE_DISPLAY_NAMES,
        )
        from custom_components.bluetti_modbus.vendor.bluetti_modbus_lib import (
            PACK_INFO_FIELDS,
        )
        from custom_components.bluetti_modbus.vendor.bluetti_modbus_lib import (
            get_device as real_get_device,
        )

        with_block = set()
        for dev_type in DEVICE_TYPE_DISPLAY_NAMES:
            device = real_get_device(dev_type)
            assert device is not None
            if PACK_INFO_FIELDS & set(device.field_names()):
                with_block.add(dev_type)

        self.assertEqual(with_block, set(BUILT_IN_BATTERY_DEV_TYPES))

    @patch("custom_components.bluetti_modbus.sensor.battery_device_info")
    @patch("custom_components.bluetti_modbus.sensor.phase_device_info")
    @patch("custom_components.bluetti_modbus.sensor.get_device")
    @patch("custom_components.bluetti_modbus.sensor.dev_info")
    @patch("custom_components.bluetti_modbus.sensor.FullDeviceConfig")
    async def test_smeter_has_no_battery_sub_device(
        self, config_cls, dev_info_fn, get_device_fn, phase_device_info_fn, battery_device_info_fn
    ):
        config_cls.from_dict.return_value = MagicMock(dev_type="smeter", address="10.2.1.60")
        dev_info_fn.return_value = _device_info()
        phase_device_info_fn.side_effect = lambda address, coordinator, phase: {
            "name": f"Test Device Phase {phase.upper()}"
        }

        bluetti_device = MagicMock()
        bluetti_device.get_sensors.return_value = []
        get_device_fn.return_value = bluetti_device

        from custom_components.bluetti_modbus.coordinator import PollingCoordinator

        coordinator = MagicMock(spec=PollingCoordinator, config_entry=MagicMock(), data={})
        coordinator.data = {}
        hass = MagicMock()
        entry = MagicMock(entry_id="entry1")
        entry.runtime_data = coordinator
        added = []

        await async_setup_entry(hass, entry, added.extend)

        battery_device_info_fn.assert_not_called()
        self.assertEqual(added, [])


class TestCodesSensor(unittest.TestCase):
    def _sensor(self, field_name, data):
        coordinator = MagicMock(config_entry=MagicMock(entry_id="e"), data=data)
        return BluettiCodesSensor(coordinator, _device_info(), field_name, "uid")

    def test_counts_the_active_codes_and_names_them(self):
        # A Balco 260 that showed E012 in the BLUETTI app read 2048 in 50027.
        sensor = self._sensor(
            "d_inverter_fault", {"d_inverter_fault": InverterFault.E012 | InverterFault.E065}
        )

        self.assertEqual(sensor.native_value, 2)
        self.assertEqual(
            sensor.extra_state_attributes,
            {
                "codes": ["E012", "E065"],
                "descriptions": ["Main relay failure", "DC output short circuit"],
            },
        )
        self.assertEqual(sensor.translation_key, "d_inverter_fault")
        self.assertEqual(sensor.entity_category, EntityCategory.DIAGNOSTIC)
        self.assertEqual(sensor.unique_id, "uid")

    def test_no_code_is_zero(self):
        sensor = self._sensor(
            "d_inverter_warning", {"d_inverter_warning": InverterWarning.NoWarning}
        )

        self.assertEqual(sensor.native_value, 0)
        self.assertEqual(sensor.extra_state_attributes, {"codes": [], "descriptions": []})

    def test_unknown_before_any_read(self):
        for data in (None, {}):
            with self.subTest(data=data):
                sensor = self._sensor("d_inverter_warning", data)
                self.assertIsNone(sensor.native_value)
                self.assertEqual(
                    sensor.extra_state_attributes, {"codes": [], "descriptions": []}
                )
