import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call, patch

from homeassistant.exceptions import ConfigEntryError, HomeAssistantError

from custom_components.bluetti_modbus import (
    _BALCO500_DROPPED_FIELD_SUFFIXES,
    _reconcile_config_entry_unique_id,
    _unique_id_for,
    async_migrate_entry,
    async_setup_entry,
    async_unload_entry,
    battery_device_info,
    battery_device_name,
    battery_firmware,
    device_info,
    device_info_fields,
    device_info_name,
    get_unique_id,
    pack_device_info,
    phase_device_info,
    phase_device_name,
    set_known_identity,
    stacked_battery_model,
    sub_device_model,
)
from custom_components.bluetti_modbus.const import (
    CONF_SLOTS_BEYOND_COUNT_PENDING,
    DOMAIN,
)
from custom_components.bluetti_modbus.field_metadata import FIELD_METADATA
from custom_components.bluetti_modbus.vendor.bluetti_modbus_lib import PACK_INFO_FIELDS
from custom_components.bluetti_modbus.vendor.bluetti_modbus_lib.devices.balco500 import (
    Balco500,
)


class TestAsyncUnloadEntry(unittest.IsolatedAsyncioTestCase):
    async def test_unload_success_shuts_down_coordinator_and_clears_data(self):
        entry = MagicMock()
        entry.entry_id = "test_entry"

        coordinator = MagicMock()
        coordinator.async_shutdown = AsyncMock()

        hass = MagicMock()
        entry.runtime_data = coordinator
        hass.config_entries.async_unload_platforms = AsyncMock(return_value=True)

        result = await async_unload_entry(hass, entry)

        self.assertTrue(result)
        coordinator.async_shutdown.assert_awaited_once()

    async def test_unload_failure_leaves_data_and_coordinator_untouched(self):
        entry = MagicMock()
        entry.entry_id = "test_entry"

        coordinator = MagicMock()
        coordinator.async_shutdown = AsyncMock()

        hass = MagicMock()
        entry.runtime_data = coordinator
        hass.config_entries.async_unload_platforms = AsyncMock(return_value=False)

        result = await async_unload_entry(hass, entry)

        self.assertFalse(result)
        coordinator.async_shutdown.assert_not_awaited()


class TestAsyncSetupEntry(unittest.IsolatedAsyncioTestCase):
    @patch("custom_components.bluetti_modbus.dr")
    @patch("custom_components.bluetti_modbus.PollingCoordinator")
    async def test_setup_creates_coordinator_and_forwards_platforms(
        self, coordinator_cls, dr_module
    ):
        # Empty data: d_serial/d_ver_arm/d_ver_dsp haven't been read yet (no
        # poll has happened), so the registered DeviceInfo shouldn't carry
        # serial_number/sw_version at all - see the next test for the case
        # where they have been.
        coordinator = MagicMock(data={})
        coordinator.async_config_entry_first_refresh = AsyncMock()
        coordinator_cls.return_value = coordinator
        device_registry = MagicMock()
        dr_module.async_get.return_value = device_registry

        entry = MagicMock()
        entry.entry_id = "entry1"
        entry.unique_id = "10.2.1.60"
        entry.data = {"address": "10.2.1.60", "port": 502, "name": "n", "type": "balco260"}

        hass = MagicMock()
        hass.data = {}
        hass.config_entries.async_forward_entry_setups = AsyncMock()

        result = await async_setup_entry(hass, entry)

        self.assertTrue(result)
        coordinator.async_config_entry_first_refresh.assert_awaited_once()
        hass.config_entries.async_forward_entry_setups.assert_awaited_once()
        self.assertIs(entry.runtime_data, coordinator)
        # The main device is registered explicitly, before platform setup -
        # S Meter's per-phase sub-devices (see phase_device_info()) need it
        # already present to resolve via_device_id against.
        device_registry.async_get_or_create.assert_called_once_with(
            config_entry_id="entry1",
            identifiers={(DOMAIN, "10.2.1.60")},
            name=entry.title,
            manufacturer="BLUETTI",
            model="Balco 260",
            configuration_url="http://10.2.1.60",
        )

    @patch("custom_components.bluetti_modbus.dr")
    @patch("custom_components.bluetti_modbus.PollingCoordinator")
    async def test_setup_includes_serial_and_firmware_once_read(
        self, coordinator_cls, dr_module
    ):
        # d_ver_arm/d_ver_dsp/d_iot_ver already arrive as "major.minor.patch"
        # strings by this point - bluetti_modbus_lib's dotted_version()
        # decodes them before they ever reach coordinator.data. d_serial
        # ("Inverter SN"), not d_iot_serial ("IoT SN"), is the main device's
        # serial_number - BLUETTI support confirmed by email it's "the
        # complete device serial number" - and b_ver_1 (BMS) no longer feeds
        # this at all, it's the battery sub-device's own sw_version now (see
        # TestBatteryDeviceInfo).
        coordinator = MagicMock(
            data={
                "d_serial": 1234567890123,
                "d_iot_ver": "50012.01.19",
                "d_ver_arm": "50011.01.12",
                "d_ver_dsp": "50014.01.10",
            }
        )
        coordinator.async_config_entry_first_refresh = AsyncMock()
        coordinator_cls.return_value = coordinator
        device_registry = MagicMock()
        dr_module.async_get.return_value = device_registry

        entry = MagicMock()
        entry.entry_id = "entry1"
        entry.data = {"address": "10.2.1.60", "port": 502, "name": "n", "type": "balco260"}

        hass = MagicMock()
        hass.data = {}
        hass.config_entries.async_forward_entry_setups = AsyncMock()

        await async_setup_entry(hass, entry)

        _, kwargs = device_registry.async_get_or_create.call_args
        self.assertEqual(kwargs["serial_number"], "1234567890123")
        self.assertEqual(
            kwargs["sw_version"],
            "IoT v50012.01.19, ARM v50011.01.12, DSP v50014.01.10",
        )

    @patch("custom_components.bluetti_modbus.PollingCoordinator")
    async def test_a_link_held_with_other_settings_is_a_setup_error(self, coordinator_cls):
        # async_get_unit, in the coordinator's constructor: retrying won't help.
        coordinator_cls.side_effect = HomeAssistantError("in use")
        entry = MagicMock()
        entry.data = {"address": "10.2.1.60", "port": 502, "name": "n", "type": "balco260"}

        with self.assertRaises(ConfigEntryError) as raised:
            await async_setup_entry(MagicMock(), entry)

        self.assertEqual(raised.exception.translation_key, "link_settings_in_use")
        self.assertEqual(raised.exception.translation_placeholders, {"error": "in use"})

    async def test_setup_with_invalid_entry_data_returns_false(self):
        entry = MagicMock()
        entry.data = {}
        hass = MagicMock()

        result = await async_setup_entry(hass, entry)

        self.assertFalse(result)


class TestReconcileConfigEntryUniqueId(unittest.TestCase):
    def _coordinator(self, *, dev_type="balco260", data=None):
        return MagicMock(
            config=MagicMock(dev_type=dev_type, address="10.2.1.60"), data=data or {}
        )

    def test_renames_unique_id_from_address_to_serial(self):
        hass = MagicMock()
        entry = MagicMock(unique_id="10.2.1.60")
        coordinator = self._coordinator(data={"d_serial": 1234567890123})

        _reconcile_config_entry_unique_id(hass, entry, coordinator)

        hass.config_entries.async_update_entry.assert_called_once_with(
            entry, unique_id="1234567890123"
        )

    def test_an_entry_keyed_on_a_serial_keeps_it_when_another_unit_answers(self):
        # The coordinator fails that poll instead (_check_same_device); the
        # entry must not adopt the other unit's serial.
        hass = MagicMock()
        entry = MagicMock(unique_id="1234567890123")
        coordinator = self._coordinator(data={"d_serial": 9999999999999})

        _reconcile_config_entry_unique_id(hass, entry, coordinator)

        hass.config_entries.async_update_entry.assert_not_called()

    def test_is_a_no_op_once_already_reconciled(self):
        hass = MagicMock()
        entry = MagicMock(unique_id="1234567890123")
        coordinator = self._coordinator(data={"d_serial": 1234567890123})

        _reconcile_config_entry_unique_id(hass, entry, coordinator)

        hass.config_entries.async_update_entry.assert_not_called()

    def test_is_a_no_op_for_smeter(self):
        # S Meter declares no serial-equivalent field over Modbus at all -
        # nothing to reconcile to, regardless of what dev_type == "smeter"'s
        # own coordinator.data happens to contain.
        hass = MagicMock()
        entry = MagicMock(unique_id="10.2.1.60")
        coordinator = self._coordinator(dev_type="smeter", data={"d_serial": 1234567890123})

        _reconcile_config_entry_unique_id(hass, entry, coordinator)

        hass.config_entries.async_update_entry.assert_not_called()

    def test_is_a_no_op_when_no_serial_is_known_yet(self):
        hass = MagicMock()
        entry = MagicMock(unique_id="10.2.1.60")
        coordinator = self._coordinator(data={})

        _reconcile_config_entry_unique_id(hass, entry, coordinator)

        hass.config_entries.async_update_entry.assert_not_called()


class TestAdoptBuiltInEntry(unittest.IsolatedAsyncioTestCase):
    def _entry(self, unit_id=1):
        entry = MagicMock()
        entry.version = 1
        entry.title = "My Balco"
        entry.data = {"host": "10.2.1.60", "port": 1502, "unit_id": unit_id}
        return entry

    @patch("custom_components.bluetti_modbus.er")
    async def test_converts_the_entry_and_skips_the_numbered_steps(self, er_module):
        hass = MagicMock()
        entry = self._entry()

        self.assertTrue(await async_migrate_entry(hass, entry))

        hass.config_entries.async_update_entry.assert_called_once_with(
            entry,
            data={"address": "10.2.1.60", "port": 1502, "name": "Balco 260", "type": "balco260"},
            version=35,
        )
        er_module.async_get.assert_not_called()

    async def test_leaves_an_entry_on_another_unit_id_alone(self):
        hass = MagicMock()

        with self.assertLogs("custom_components.bluetti_modbus", "ERROR") as logs:
            self.assertFalse(await async_migrate_entry(hass, self._entry(unit_id=2)))

        self.assertIn("unit id 2", logs.output[0])
        hass.config_entries.async_update_entry.assert_not_called()

    async def test_leaves_an_entry_without_a_unit_id_alone(self):
        hass = MagicMock()
        entry = self._entry()
        del entry.data["unit_id"]

        with self.assertLogs("custom_components.bluetti_modbus", "ERROR"):
            self.assertFalse(await async_migrate_entry(hass, entry))

        hass.config_entries.async_update_entry.assert_not_called()


class TestAsyncMigrateEntry(unittest.IsolatedAsyncioTestCase):
    def _entry(self, *, version=1, dev_type="smeter"):
        entry = MagicMock()
        entry.entry_id = "entry1"
        entry.version = version
        entry.title = "My Device"
        entry.data = {"address": "10.2.1.60", "port": 502, "name": "n", "type": dev_type}
        return entry

    @patch("custom_components.bluetti_modbus.er")
    async def test_disables_an_already_enabled_d_timestamp_entity(self, er_module):
        registry = MagicMock()
        er_module.async_get.return_value = registry
        registry.async_get_entity_id.return_value = "sensor.my_device_d_timestamp"
        registry.async_get.return_value = MagicMock(disabled_by=None)
        hass = MagicMock()
        entry = self._entry()

        result = await async_migrate_entry(hass, entry)

        self.assertTrue(result)
        registry.async_get_entity_id.assert_any_call(
            "sensor", DOMAIN, get_unique_id("My Device d_timestamp")
        )
        registry.async_update_entity.assert_called_once_with(
            "sensor.my_device_d_timestamp",
            disabled_by=er_module.RegistryEntryDisabler.INTEGRATION,
        )
        # A version-1 entry cascades all the way to the current version in
        # one call - see async_migrate_entry's own docstring for why.
        hass.config_entries.async_update_entry.assert_called_once_with(
            entry, version=35, data={**entry.data, CONF_SLOTS_BEYOND_COUNT_PENDING: True}
        )

    @patch("custom_components.bluetti_modbus.er")
    async def test_does_not_touch_an_already_disabled_d_timestamp_entity(self, er_module):
        registry = MagicMock()
        er_module.async_get.return_value = registry
        registry.async_get_entity_id.return_value = "sensor.my_device_d_timestamp"
        registry.async_get.return_value = MagicMock(disabled_by="user")
        hass = MagicMock()
        entry = self._entry()

        await async_migrate_entry(hass, entry)

        registry.async_update_entity.assert_not_called()
        hass.config_entries.async_update_entry.assert_called_once_with(
            entry, version=35, data={**entry.data, CONF_SLOTS_BEYOND_COUNT_PENDING: True}
        )

    @patch("custom_components.bluetti_modbus.er")
    async def test_d_timestamp_not_yet_registered_is_a_no_op(self, er_module):
        registry = MagicMock()
        er_module.async_get.return_value = registry
        registry.async_get_entity_id.return_value = None
        hass = MagicMock()
        entry = self._entry()

        result = await async_migrate_entry(hass, entry)

        self.assertTrue(result)
        registry.async_get.assert_not_called()
        registry.async_update_entity.assert_not_called()
        hass.config_entries.async_update_entry.assert_called_once_with(
            entry, version=35, data={**entry.data, CONF_SLOTS_BEYOND_COUNT_PENDING: True}
        )

    @patch("custom_components.bluetti_modbus.er")
    async def test_non_smeter_device_skips_d_timestamp_handling(self, er_module):
        registry = MagicMock()
        er_module.async_get.return_value = registry
        registry.async_get_entity_id.return_value = None
        hass = MagicMock()
        entry = self._entry(dev_type="balco260")

        result = await async_migrate_entry(hass, entry)

        self.assertTrue(result)
        registry.async_update_entity.assert_not_called()
        hass.config_entries.async_update_entry.assert_called_once_with(
            entry, version=35, data={**entry.data, CONF_SLOTS_BEYOND_COUNT_PENDING: True}
        )

    @patch("custom_components.bluetti_modbus.er")
    async def test_invalid_entry_data_still_bumps_the_version(self, er_module):
        registry = MagicMock()
        er_module.async_get.return_value = registry
        hass = MagicMock()
        entry = self._entry()
        entry.data = {}

        result = await async_migrate_entry(hass, entry)

        self.assertTrue(result)
        registry.async_get_entity_id.assert_not_called()
        hass.config_entries.async_update_entry.assert_called_once_with(
            entry, version=35, data={**entry.data, CONF_SLOTS_BEYOND_COUNT_PENDING: True}
        )

    @patch("custom_components.bluetti_modbus.er")
    async def test_removes_retired_sensors_for_balco260(self, er_module):
        # Cascading from version 2 all the way to 10 (see the docstring)
        # hits all five retired-sensor-removal steps for this dev_type:
        # 2 -> 3 (identity fields), 6 -> 7 (switch fields), 7 -> 8 (BMS
        # firmware version), 8 -> 9 (IoT firmware version), and 9 -> 10
        # (d_iot_serial + every PACK_INFO_FIELDS name except b_ver_1, now
        # the battery sub-device's own sensors).
        registry = MagicMock()
        er_module.async_get.return_value = registry
        registry.async_get_entity_id.side_effect = lambda domain, dom, uid: f"sensor.{uid}"
        hass = MagicMock()
        entry = self._entry(version=2, dev_type="balco260")

        result = await async_migrate_entry(hass, entry)

        self.assertTrue(result)
        removed = {c.args[0] for c in registry.async_remove.call_args_list}
        self.assertEqual(
            removed,
            {
                "sensor.my_device_d_serial",
                "sensor.my_device_d_ver_arm",
                "sensor.my_device_d_ver_dsp",
                "sensor.my_device_ac_o_switch",
                "sensor.my_device_g_i_switch",
                "sensor.my_device_g_o_switch",
                # dc_o_switch is AC500-only hardware, but the migration code
                # iterates its frozen switch list regardless of dev_type (see
                # __init__.py) and this test's registry mock resolves every
                # entity_id unconditionally, so it shows up here too.
                "sensor.my_device_dc_o_switch",
                "sensor.my_device_b_ver_1",
                "sensor.my_device_d_iot_ver",
                "sensor.my_device_d_iot_serial",
                *(
                    f"sensor.my_device_{name}"
                    for name in PACK_INFO_FIELDS
                    if name != "b_ver_1"
                ),
            },
        )
        hass.config_entries.async_update_entry.assert_called_once_with(
            entry, version=35, data={**entry.data, CONF_SLOTS_BEYOND_COUNT_PENDING: True}
        )

    @patch("custom_components.bluetti_modbus.er")
    async def test_skips_a_retired_sensor_that_was_never_registered(self, er_module):
        registry = MagicMock()
        er_module.async_get.return_value = registry
        registry.async_get_entity_id.return_value = None
        hass = MagicMock()
        entry = self._entry(version=2, dev_type="balco260")

        await async_migrate_entry(hass, entry)

        registry.async_remove.assert_not_called()

    @patch("custom_components.bluetti_modbus.er")
    async def test_smeter_skips_retired_identity_sensor_removal(self, er_module):
        # d_serial/d_ver_arm/d_ver_dsp don't exist on S Meter at all.
        registry = MagicMock()
        er_module.async_get.return_value = registry
        hass = MagicMock()
        entry = self._entry(version=2, dev_type="smeter")

        await async_migrate_entry(hass, entry)

        registry.async_get_entity_id.assert_not_called()
        registry.async_remove.assert_not_called()

    @patch("custom_components.bluetti_modbus.er")
    async def test_removes_retired_switch_sensors_for_an_entry_already_on_version_6(
        self, er_module
    ):
        # Not cascading from an earlier version - an entry that already sat
        # at version 6 with ac_o_switch/g_i_switch/g_o_switch still
        # registered as plain sensors. Cascading 6 -> 10 also hits the
        # 7 -> 8, 8 -> 9, and 9 -> 10 steps, same permissive side_effect
        # picking them up too.
        registry = MagicMock()
        er_module.async_get.return_value = registry
        registry.async_get_entity_id.side_effect = lambda domain, dom, uid: f"sensor.{uid}"
        hass = MagicMock()
        entry = self._entry(version=6, dev_type="balco260")

        result = await async_migrate_entry(hass, entry)

        self.assertTrue(result)
        removed = {c.args[0] for c in registry.async_remove.call_args_list}
        self.assertEqual(
            removed,
            {
                "sensor.my_device_ac_o_switch",
                "sensor.my_device_g_i_switch",
                "sensor.my_device_g_o_switch",
                # dc_o_switch is AC500-only hardware, but the migration code
                # iterates its frozen switch list regardless of dev_type (see
                # __init__.py) and this test's registry mock resolves every
                # entity_id unconditionally, so it shows up here too.
                "sensor.my_device_dc_o_switch",
                "sensor.my_device_b_ver_1",
                "sensor.my_device_d_iot_ver",
                "sensor.my_device_d_iot_serial",
                *(
                    f"sensor.my_device_{name}"
                    for name in PACK_INFO_FIELDS
                    if name != "b_ver_1"
                ),
            },
        )
        hass.config_entries.async_update_entry.assert_called_once_with(
            entry, version=35, data={**entry.data, CONF_SLOTS_BEYOND_COUNT_PENDING: True}
        )

    @patch("custom_components.bluetti_modbus.er")
    async def test_skips_a_retired_switch_sensor_that_was_never_registered(
        self, er_module
    ):
        registry = MagicMock()
        er_module.async_get.return_value = registry
        registry.async_get_entity_id.return_value = None
        hass = MagicMock()
        entry = self._entry(version=6, dev_type="balco260")

        await async_migrate_entry(hass, entry)

        registry.async_remove.assert_not_called()

    @patch("custom_components.bluetti_modbus.er")
    async def test_smeter_skips_retired_switch_sensor_removal(self, er_module):
        # ac_o_switch/g_i_switch/g_o_switch don't exist on S Meter at all.
        registry = MagicMock()
        er_module.async_get.return_value = registry
        hass = MagicMock()
        entry = self._entry(version=6, dev_type="smeter")

        await async_migrate_entry(hass, entry)

        registry.async_get_entity_id.assert_not_called()
        registry.async_remove.assert_not_called()

    @patch("custom_components.bluetti_modbus.er")
    async def test_removes_retired_b_ver_1_sensor_for_an_entry_already_on_version_7(
        self, er_module
    ):
        # Not cascading from an earlier version - an entry that already sat
        # at version 7 with b_ver_1 still registered as a plain sensor.
        # Cascading 7 -> 10 also hits the 8 -> 9 (d_iot_ver) and 9 -> 10
        # steps, same permissive side_effect picking them up too.
        registry = MagicMock()
        er_module.async_get.return_value = registry
        registry.async_get_entity_id.side_effect = lambda domain, dom, uid: f"sensor.{uid}"
        hass = MagicMock()
        entry = self._entry(version=7, dev_type="balco260")

        result = await async_migrate_entry(hass, entry)

        self.assertTrue(result)
        removed = {c.args[0] for c in registry.async_remove.call_args_list}
        self.assertEqual(
            removed,
            {
                "sensor.my_device_b_ver_1",
                "sensor.my_device_d_iot_ver",
                "sensor.my_device_d_iot_serial",
                *(
                    f"sensor.my_device_{name}"
                    for name in PACK_INFO_FIELDS
                    if name != "b_ver_1"
                ),
            },
        )
        hass.config_entries.async_update_entry.assert_called_once_with(
            entry, version=35, data={**entry.data, CONF_SLOTS_BEYOND_COUNT_PENDING: True}
        )

    @patch("custom_components.bluetti_modbus.er")
    async def test_skips_a_retired_b_ver_1_sensor_that_was_never_registered(
        self, er_module
    ):
        registry = MagicMock()
        er_module.async_get.return_value = registry
        registry.async_get_entity_id.return_value = None
        hass = MagicMock()
        entry = self._entry(version=7, dev_type="balco260")

        await async_migrate_entry(hass, entry)

        registry.async_remove.assert_not_called()

    @patch("custom_components.bluetti_modbus.er")
    async def test_smeter_skips_retired_b_ver_1_sensor_removal(self, er_module):
        # b_ver_1 doesn't exist on S Meter at all.
        registry = MagicMock()
        er_module.async_get.return_value = registry
        hass = MagicMock()
        entry = self._entry(version=7, dev_type="smeter")

        await async_migrate_entry(hass, entry)

        registry.async_get_entity_id.assert_not_called()
        registry.async_remove.assert_not_called()

    @patch("custom_components.bluetti_modbus.er")
    async def test_removes_retired_d_iot_ver_sensor_for_an_entry_already_on_version_8(
        self, er_module
    ):
        # Not cascading from an earlier version - an entry that already sat
        # at version 8 with d_iot_ver still registered as a plain sensor.
        # Cascading 8 -> 10 also hits the 9 -> 10 step, same permissive
        # side_effect picking it up too.
        registry = MagicMock()
        er_module.async_get.return_value = registry
        registry.async_get_entity_id.side_effect = lambda domain, dom, uid: f"sensor.{uid}"
        hass = MagicMock()
        entry = self._entry(version=8, dev_type="balco260")

        result = await async_migrate_entry(hass, entry)

        self.assertTrue(result)
        removed = {c.args[0] for c in registry.async_remove.call_args_list}
        self.assertEqual(
            removed,
            {
                "sensor.my_device_d_iot_ver",
                "sensor.my_device_d_iot_serial",
                *(
                    f"sensor.my_device_{name}"
                    for name in PACK_INFO_FIELDS
                    if name != "b_ver_1"
                ),
            },
        )
        hass.config_entries.async_update_entry.assert_called_once_with(
            entry, version=35, data={**entry.data, CONF_SLOTS_BEYOND_COUNT_PENDING: True}
        )

    @patch("custom_components.bluetti_modbus.er")
    async def test_skips_a_retired_d_iot_ver_sensor_that_was_never_registered(
        self, er_module
    ):
        registry = MagicMock()
        er_module.async_get.return_value = registry
        registry.async_get_entity_id.return_value = None
        hass = MagicMock()
        entry = self._entry(version=8, dev_type="balco260")

        await async_migrate_entry(hass, entry)

        registry.async_remove.assert_not_called()

    @patch("custom_components.bluetti_modbus.er")
    async def test_smeter_skips_retired_d_iot_ver_sensor_removal(self, er_module):
        # d_iot_ver doesn't exist on S Meter at all.
        registry = MagicMock()
        er_module.async_get.return_value = registry
        hass = MagicMock()
        entry = self._entry(version=8, dev_type="smeter")

        await async_migrate_entry(hass, entry)

        registry.async_get_entity_id.assert_not_called()
        registry.async_remove.assert_not_called()

    @patch("custom_components.bluetti_modbus.er")
    async def test_removes_retired_battery_sensors_for_an_entry_already_on_version_9(
        self, er_module
    ):
        # Not cascading from an earlier version - an entry that already sat
        # at version 9 with d_iot_serial and every PACK_INFO_FIELDS name
        # (except b_ver_1, already retired at 7 -> 8) still registered as
        # plain sensors on the main device.
        registry = MagicMock()
        er_module.async_get.return_value = registry
        registry.async_get_entity_id.side_effect = lambda domain, dom, uid: f"sensor.{uid}"
        hass = MagicMock()
        entry = self._entry(version=9, dev_type="balco260")

        result = await async_migrate_entry(hass, entry)

        self.assertTrue(result)
        removed = {c.args[0] for c in registry.async_remove.call_args_list}
        self.assertEqual(
            removed,
            {
                "sensor.my_device_d_iot_serial",
                *(
                    f"sensor.my_device_{name}"
                    for name in PACK_INFO_FIELDS
                    if name != "b_ver_1"
                ),
            },
        )
        hass.config_entries.async_update_entry.assert_called_once_with(
            entry, version=35, data={**entry.data, CONF_SLOTS_BEYOND_COUNT_PENDING: True}
        )

    @patch("custom_components.bluetti_modbus.er")
    async def test_skips_a_retired_battery_sensor_that_was_never_registered(
        self, er_module
    ):
        registry = MagicMock()
        er_module.async_get.return_value = registry
        registry.async_get_entity_id.return_value = None
        hass = MagicMock()
        entry = self._entry(version=9, dev_type="balco260")

        await async_migrate_entry(hass, entry)

        registry.async_remove.assert_not_called()

    @patch("custom_components.bluetti_modbus.er")
    async def test_smeter_skips_retired_battery_sensor_removal(self, er_module):
        # d_iot_serial and PACK_INFO_FIELDS don't exist on S Meter at all.
        registry = MagicMock()
        er_module.async_get.return_value = registry
        hass = MagicMock()
        entry = self._entry(version=9, dev_type="smeter")

        await async_migrate_entry(hass, entry)

        registry.async_get_entity_id.assert_not_called()
        registry.async_remove.assert_not_called()

    @patch("custom_components.bluetti_modbus.er")
    async def test_prefixes_existing_entity_unique_ids_with_the_entry_id(
        self, er_module
    ):
        # An entry that already sat at version 10, with entities registered
        # under the old (pre-entry_id) unique_id format - the real scenario
        # a second Balco260 hit on real hardware (see this step's own
        # comment in __init__.py).
        registry = MagicMock()
        er_module.async_get.return_value = registry
        old_format = MagicMock(
            entity_id="sensor.my_device_d_num_inverters",
            unique_id="my_device_d_num_inverters",
        )
        er_module.async_entries_for_config_entry.return_value = [old_format]
        hass = MagicMock()
        entry = self._entry(version=10, dev_type="balco260")

        result = await async_migrate_entry(hass, entry)

        self.assertTrue(result)
        # Called twice on a balco260 entry cascading this far in one go -
        # once by this step, once more by the 11 -> 12 step right after,
        # which wipes every entity outright (see that step's own test).
        # Both calls hit the same mocked registry.
        er_module.async_entries_for_config_entry.assert_any_call(registry, "entry1")
        registry.async_update_entity.assert_called_once_with(
            "sensor.my_device_d_num_inverters",
            new_unique_id="entry1_my_device_d_num_inverters",
        )
        hass.config_entries.async_update_entry.assert_called_once_with(
            entry, version=35, data={**entry.data, CONF_SLOTS_BEYOND_COUNT_PENDING: True}
        )

    @patch("custom_components.bluetti_modbus.er")
    async def test_skips_an_entity_unique_id_already_prefixed_with_the_entry_id(
        self, er_module
    ):
        # Idempotency guard - a replay of this step (or an entity that
        # somehow already has the new format) must not double-prefix it.
        registry = MagicMock()
        er_module.async_get.return_value = registry
        already_prefixed = MagicMock(
            entity_id="sensor.my_device_d_num_inverters",
            unique_id="entry1_my_device_d_num_inverters",
        )
        er_module.async_entries_for_config_entry.return_value = [already_prefixed]
        hass = MagicMock()
        entry = self._entry(version=10, dev_type="balco260")

        await async_migrate_entry(hass, entry)

        registry.async_update_entity.assert_not_called()

    @patch("custom_components.bluetti_modbus.er")
    async def test_removes_every_entity_for_balco260_once_identity_switches_to_d_serial(
        self, er_module
    ):
        # d_serial replaces d_iot_serial as the main device's identity
        # source - every entity's unique_id is derived from it (see
        # _unique_id_for()), and there's no live coordinator read here to
        # recompute the old one, so every entity gets removed outright
        # rather than renamed (see this step's own comment in __init__.py).
        registry = MagicMock()
        er_module.async_get.return_value = registry
        entities = [
            MagicMock(
                entity_id="sensor.my_device_d_num_inverters",
                unique_id="entry1_my_device_d_num_inverters",
            ),
            MagicMock(
                entity_id="sensor.my_device_d_serial",
                unique_id="entry1_my_device_d_serial",
            ),
            MagicMock(
                entity_id="switch.my_device_ac_o_switch",
                unique_id="entry1_my_device_ac_o_switch",
            ),
        ]
        er_module.async_entries_for_config_entry.return_value = entities
        hass = MagicMock()
        entry = self._entry(version=11, dev_type="balco260")

        result = await async_migrate_entry(hass, entry)

        self.assertTrue(result)
        # Twice, not once: the 12 -> 13 step cascades right after this one
        # and walks the same entity list.
        er_module.async_entries_for_config_entry.assert_called_with(registry, "entry1")
        removed = {c.args[0] for c in registry.async_remove.call_args_list}
        self.assertEqual(
            removed,
            {
                "sensor.my_device_d_num_inverters",
                "sensor.my_device_d_serial",
                "switch.my_device_ac_o_switch",
            },
        )
        hass.config_entries.async_update_entry.assert_called_once_with(
            entry, version=35, data={**entry.data, CONF_SLOTS_BEYOND_COUNT_PENDING: True}
        )

    @patch("custom_components.bluetti_modbus.er")
    async def test_removes_fault_and_warning_entities(self, er_module):
        # d_inverter_fault/d_inverter_warning get no entity at all now (see
        # const.py's FIELDS_NOT_SHOWN) - matched by unique_id suffix, since
        # since the 11 -> 12 step those ids start with a serial this
        # function can't read offline.
        registry = MagicMock()
        er_module.async_get.return_value = registry
        entities = [
            MagicMock(
                entity_id="sensor.my_device_inverter_fault",
                unique_id="balco2601_my_device_d_inverter_fault",
            ),
            MagicMock(
                entity_id="sensor.my_device_inverter_warning",
                unique_id="balco2601_my_device_d_inverter_warning",
            ),
            MagicMock(
                entity_id="sensor.my_device_inverter_status",
                unique_id="balco2601_my_device_d_inverter_status",
            ),
        ]
        er_module.async_entries_for_config_entry.return_value = entities
        hass = MagicMock()
        entry = self._entry(version=12, dev_type="balco260")

        result = await async_migrate_entry(hass, entry)

        self.assertTrue(result)
        removed = {c.args[0] for c in registry.async_remove.call_args_list}
        self.assertEqual(
            removed,
            {
                "sensor.my_device_inverter_fault",
                "sensor.my_device_inverter_warning",
            },
        )
        hass.config_entries.async_update_entry.assert_called_once_with(
            entry, version=35, data={**entry.data, CONF_SLOTS_BEYOND_COUNT_PENDING: True}
        )

    @patch("custom_components.bluetti_modbus.er")
    async def test_smeter_skips_fault_and_warning_removal(self, er_module):
        # S Meter has no inverter, so neither field exists there.
        registry = MagicMock()
        er_module.async_get.return_value = registry
        hass = MagicMock()
        entry = self._entry(version=12, dev_type="smeter")

        result = await async_migrate_entry(hass, entry)

        self.assertTrue(result)
        registry.async_remove.assert_not_called()
        hass.config_entries.async_update_entry.assert_called_once_with(
            entry, version=35, data={**entry.data, CONF_SLOTS_BEYOND_COUNT_PENDING: True}
        )

    @patch("custom_components.bluetti_modbus.er")
    async def test_disables_already_enabled_pv_type_entities_for_ac500(self, er_module):
        registry = MagicMock()
        er_module.async_get.return_value = registry
        entities = [
            MagicMock(
                entity_id="sensor.my_device_pv_1_input_type",
                unique_id="1234_my_device_pv_1_i_type",
                disabled_by=None,
            ),
            MagicMock(
                entity_id="sensor.my_device_pv_2_input_type",
                unique_id="1234_my_device_pv_2_i_type",
                disabled_by=None,
            ),
            MagicMock(
                entity_id="sensor.my_device_battery_soc",
                unique_id="1234_my_device_b_soc_total",
                disabled_by=None,
            ),
        ]
        er_module.async_entries_for_config_entry.return_value = entities
        hass = MagicMock()
        entry = self._entry(version=13, dev_type="ac500")

        result = await async_migrate_entry(hass, entry)

        self.assertTrue(result)
        registry.async_update_entity.assert_has_calls(
            [
                call(
                    "sensor.my_device_pv_1_input_type",
                    disabled_by=er_module.RegistryEntryDisabler.INTEGRATION,
                ),
                call(
                    "sensor.my_device_pv_2_input_type",
                    disabled_by=er_module.RegistryEntryDisabler.INTEGRATION,
                ),
            ],
            any_order=True,
        )
        self.assertEqual(registry.async_update_entity.call_count, 2)
        hass.config_entries.async_update_entry.assert_called_once_with(
            entry, version=35, data={**entry.data, CONF_SLOTS_BEYOND_COUNT_PENDING: True}
        )

    @patch("custom_components.bluetti_modbus.er")
    async def test_does_not_touch_an_already_disabled_pv_type_entity_for_ac500(self, er_module):
        registry = MagicMock()
        er_module.async_get.return_value = registry
        entities = [
            MagicMock(
                entity_id="sensor.my_device_pv_1_input_type",
                unique_id="1234_my_device_pv_1_i_type",
                disabled_by="user",
            ),
        ]
        er_module.async_entries_for_config_entry.return_value = entities
        hass = MagicMock()
        entry = self._entry(version=13, dev_type="ac500")

        await async_migrate_entry(hass, entry)

        registry.async_update_entity.assert_not_called()

    @patch("custom_components.bluetti_modbus.er")
    async def test_non_ac500_skips_pv_type_disabling(self, er_module):
        registry = MagicMock()
        er_module.async_get.return_value = registry
        hass = MagicMock()
        entry = self._entry(version=13, dev_type="balco260")

        result = await async_migrate_entry(hass, entry)

        self.assertTrue(result)
        # pv_1_i_type/pv_2_i_type are plain, always-enabled sensors on
        # Balco260 (only unconfirmed - and disabled - on AC500) - this step
        # must not disable anything for any other dev_type. (The 16 -> 17
        # step further down the cascade does look the entities up for a
        # Balco260, and finds nothing to disable here.)
        registry.async_update_entity.assert_not_called()
        hass.config_entries.async_update_entry.assert_called_once_with(
            entry, version=35, data={**entry.data, CONF_SLOTS_BEYOND_COUNT_PENDING: True}
        )

    @patch("custom_components.bluetti_modbus.er")
    async def test_disables_an_already_enabled_pv_local_power_entity_for_ac500(self, er_module):
        registry = MagicMock()
        er_module.async_get.return_value = registry
        entities = [
            MagicMock(
                entity_id="sensor.my_device_pv_input_power",
                unique_id="1234_my_device_pv_i_p_local",
                disabled_by=None,
            ),
            MagicMock(
                entity_id="sensor.my_device_total_pv_input_power",
                unique_id="1234_my_device_pv_i_p_total",
                disabled_by=None,
            ),
            # AC500 declares no pv_i_e_total, so its only cumulative PV
            # energy reading has to survive this step.
            MagicMock(
                entity_id="sensor.my_device_pv_input_energy",
                unique_id="1234_my_device_pv_i_e_local",
                disabled_by=None,
            ),
        ]
        er_module.async_entries_for_config_entry.return_value = entities
        hass = MagicMock()
        entry = self._entry(version=14, dev_type="ac500")

        result = await async_migrate_entry(hass, entry)

        self.assertTrue(result)
        registry.async_update_entity.assert_called_once_with(
            "sensor.my_device_pv_input_power",
            disabled_by=er_module.RegistryEntryDisabler.INTEGRATION,
        )
        hass.config_entries.async_update_entry.assert_called_once_with(
            entry, version=35, data={**entry.data, CONF_SLOTS_BEYOND_COUNT_PENDING: True}
        )

    @patch("custom_components.bluetti_modbus.er")
    async def test_does_not_touch_an_already_disabled_pv_local_entity_for_ac500(self, er_module):
        registry = MagicMock()
        er_module.async_get.return_value = registry
        entities = [
            MagicMock(
                entity_id="sensor.my_device_pv_input_power",
                unique_id="1234_my_device_pv_i_p_local",
                disabled_by="user",
            ),
        ]
        er_module.async_entries_for_config_entry.return_value = entities
        hass = MagicMock()
        entry = self._entry(version=14, dev_type="ac500")

        await async_migrate_entry(hass, entry)

        registry.async_update_entity.assert_not_called()

    @patch("custom_components.bluetti_modbus.er")
    async def test_non_ac500_keeps_its_pv_local_power_entity(self, er_module):
        registry = MagicMock()
        er_module.async_get.return_value = registry
        hass = MagicMock()
        entry = self._entry(version=14, dev_type="balco260")

        result = await async_migrate_entry(hass, entry)

        self.assertTrue(result)
        # Only AC500 reported the duplication, and only AC500 shipped this
        # enabled off the beta track - a Balco260 install may have readings
        # built on it already.
        registry.async_update_entity.assert_not_called()
        hass.config_entries.async_update_entry.assert_called_once_with(
            entry, version=35, data={**entry.data, CONF_SLOTS_BEYOND_COUNT_PENDING: True}
        )

    @patch("custom_components.bluetti_modbus.er")
    async def test_disables_already_enabled_grid_and_ac_local_entities_for_ac500(self, er_module):
        registry = MagicMock()
        er_module.async_get.return_value = registry
        entities = [
            MagicMock(
                entity_id="sensor.my_device_grid_input_power",
                unique_id="1234_my_device_g_i_p_local",
                disabled_by=None,
            ),
            MagicMock(
                entity_id="sensor.my_device_ac_output_power",
                unique_id="1234_my_device_ac_o_p_local",
                disabled_by=None,
            ),
            MagicMock(
                entity_id="sensor.my_device_total_grid_input_power",
                unique_id="1234_my_device_g_i_p_total",
                disabled_by=None,
            ),
        ]
        er_module.async_entries_for_config_entry.return_value = entities
        hass = MagicMock()
        entry = self._entry(version=15, dev_type="ac500")

        result = await async_migrate_entry(hass, entry)

        self.assertTrue(result)
        registry.async_update_entity.assert_has_calls(
            [
                call(
                    "sensor.my_device_grid_input_power",
                    disabled_by=er_module.RegistryEntryDisabler.INTEGRATION,
                ),
                call(
                    "sensor.my_device_ac_output_power",
                    disabled_by=er_module.RegistryEntryDisabler.INTEGRATION,
                ),
            ],
            any_order=True,
        )
        # The _total counterpart is the one that stays.
        self.assertEqual(registry.async_update_entity.call_count, 2)
        hass.config_entries.async_update_entry.assert_called_once_with(
            entry, version=35, data={**entry.data, CONF_SLOTS_BEYOND_COUNT_PENDING: True}
        )

    @patch("custom_components.bluetti_modbus.er")
    async def test_does_not_touch_an_already_disabled_grid_local_entity_for_ac500(self, er_module):
        registry = MagicMock()
        er_module.async_get.return_value = registry
        entities = [
            MagicMock(
                entity_id="sensor.my_device_grid_input_power",
                unique_id="1234_my_device_g_i_p_local",
                disabled_by="user",
            ),
        ]
        er_module.async_entries_for_config_entry.return_value = entities
        hass = MagicMock()
        entry = self._entry(version=15, dev_type="ac500")

        await async_migrate_entry(hass, entry)

        registry.async_update_entity.assert_not_called()

    @patch("custom_components.bluetti_modbus.er")
    async def test_non_ac500_keeps_its_grid_and_ac_local_entities(self, er_module):
        registry = MagicMock()
        er_module.async_get.return_value = registry
        hass = MagicMock()
        entry = self._entry(version=15, dev_type="balco260")

        result = await async_migrate_entry(hass, entry)

        self.assertTrue(result)
        # On a Balco260 these read a permanent 0 rather than a duplicate, and
        # a multi-inverter one might be where they carry the real breakdown -
        # don't disable an entity its owner may have deliberately kept.
        registry.async_update_entity.assert_not_called()
        hass.config_entries.async_update_entry.assert_called_once_with(
            entry, version=35, data={**entry.data, CONF_SLOTS_BEYOND_COUNT_PENDING: True}
        )

    @patch("custom_components.bluetti_modbus.er")
    async def test_disables_the_never_populated_balco260_entities(self, er_module):
        registry = MagicMock()
        er_module.async_get.return_value = registry
        entities = [
            # Battery sub-device entities keep the field name as the
            # trailing unique_id component too.
            MagicMock(
                entity_id="sensor.balco_260_battery_average_battery_temperature",
                unique_id="1234_balco_260_battery_b_t_avg",
                disabled_by=None,
            ),
            MagicMock(
                entity_id="sensor.balco_260_self_consumption",
                unique_id="1234_balco_260_d_self_consumption",
                disabled_by=None,
            ),
            MagicMock(
                entity_id="sensor.balco_260_pv_input_energy",
                unique_id="1234_balco_260_pv_i_e_local",
                disabled_by=None,
            ),
            # The _total counterparts carry the real readings and must stay.
            MagicMock(
                entity_id="sensor.balco_260_total_time_to_full_charge",
                unique_id="1234_balco_260_b_time_to_full_total",
                disabled_by=None,
            ),
            MagicMock(
                entity_id="sensor.balco_260_total_pv_input_energy",
                unique_id="1234_balco_260_pv_i_e_total",
                disabled_by=None,
            ),
        ]
        er_module.async_entries_for_config_entry.return_value = entities
        hass = MagicMock()
        entry = self._entry(version=16, dev_type="balco260")

        result = await async_migrate_entry(hass, entry)

        self.assertTrue(result)
        registry.async_update_entity.assert_has_calls(
            [
                call(
                    "sensor.balco_260_battery_average_battery_temperature",
                    disabled_by=er_module.RegistryEntryDisabler.INTEGRATION,
                ),
                call(
                    "sensor.balco_260_self_consumption",
                    disabled_by=er_module.RegistryEntryDisabler.INTEGRATION,
                ),
                call(
                    "sensor.balco_260_pv_input_energy",
                    disabled_by=er_module.RegistryEntryDisabler.INTEGRATION,
                ),
            ],
            any_order=True,
        )
        self.assertEqual(registry.async_update_entity.call_count, 3)
        hass.config_entries.async_update_entry.assert_called_once_with(
            entry, version=35, data={**entry.data, CONF_SLOTS_BEYOND_COUNT_PENDING: True}
        )

    @patch("custom_components.bluetti_modbus.er")
    async def test_does_not_touch_an_already_disabled_never_populated_entity(self, er_module):
        registry = MagicMock()
        er_module.async_get.return_value = registry
        er_module.async_entries_for_config_entry.return_value = [
            MagicMock(
                entity_id="sensor.balco_260_battery_average_battery_temperature",
                unique_id="1234_balco_260_battery_b_t_avg",
                disabled_by="user",
            ),
        ]
        hass = MagicMock()
        entry = self._entry(version=16, dev_type="balco260")

        await async_migrate_entry(hass, entry)

        registry.async_update_entity.assert_not_called()

    @patch("custom_components.bluetti_modbus.er")
    async def test_non_balco260_keeps_its_never_populated_entities(self, er_module):
        registry = MagicMock()
        er_module.async_get.return_value = registry
        hass = MagicMock()
        entry = self._entry(version=16, dev_type="ac500")

        result = await async_migrate_entry(hass, entry)

        self.assertTrue(result)
        # Only observed on a Balco260 - and on AC500 pv_i_e_local is the
        # only cumulative PV energy reading there is.
        registry.async_remove.assert_not_called()
        hass.config_entries.async_update_entry.assert_called_once_with(
            entry, version=35, data={**entry.data, CONF_SLOTS_BEYOND_COUNT_PENDING: True}
        )

    @patch("custom_components.bluetti_modbus.er")
    async def test_removes_the_dropped_balco260_entities(self, er_module):
        registry = MagicMock()
        er_module.async_get.return_value = registry
        entities = [
            MagicMock(
                entity_id="sensor.balco_260_battery_average_battery_temperature",
                unique_id="1234_balco_260_battery_b_t_avg",
                disabled_by="integration",
            ),
            MagicMock(
                entity_id="sensor.balco_260_grid_input_power",
                unique_id="1234_balco_260_g_i_p_local",
                disabled_by=None,
            ),
            MagicMock(
                entity_id="sensor.balco_260_battery_time_to_full_charge",
                unique_id="1234_balco_260_battery_b_time_to_full",
                disabled_by="user",
            ),
            # The _total counterparts carry the real readings and must stay -
            # their unique_ids end differently from the dropped fields'.
            MagicMock(
                entity_id="sensor.balco_260_total_time_to_full_charge",
                unique_id="1234_balco_260_b_time_to_full_total",
                disabled_by=None,
            ),
            MagicMock(
                entity_id="sensor.balco_260_total_grid_input_power",
                unique_id="1234_balco_260_g_i_p_total",
                disabled_by=None,
            ),
            # pv_i_p_local is the one "(Single)" field a Balco260 populates.
            MagicMock(
                entity_id="sensor.balco_260_pv_charging_power",
                unique_id="1234_balco_260_pv_i_p_local",
                disabled_by="integration",
            ),
        ]
        er_module.async_entries_for_config_entry.return_value = entities
        hass = MagicMock()
        entry = self._entry(version=17, dev_type="balco260")

        result = await async_migrate_entry(hass, entry)

        self.assertTrue(result)
        # Removed whether enabled, disabled by the integration or by the
        # user: the library no longer declares the field, so no entity would
        # ever back the entry again.
        registry.async_remove.assert_has_calls(
            [
                call("sensor.balco_260_battery_average_battery_temperature"),
                call("sensor.balco_260_grid_input_power"),
                call("sensor.balco_260_battery_time_to_full_charge"),
            ],
            any_order=True,
        )
        self.assertEqual(registry.async_remove.call_count, 3)
        hass.config_entries.async_update_entry.assert_called_once_with(
            entry, version=35, data={**entry.data, CONF_SLOTS_BEYOND_COUNT_PENDING: True}
        )

    @patch("custom_components.bluetti_modbus.er")
    async def test_non_balco260_keeps_the_fields_its_profile_still_declares(self, er_module):
        registry = MagicMock()
        er_module.async_get.return_value = registry
        hass = MagicMock()
        entry = self._entry(version=17, dev_type="ac500")

        result = await async_migrate_entry(hass, entry)

        self.assertTrue(result)
        # AC500, EP2000 and Balco500 still declare these fields.
        registry.async_remove.assert_not_called()
        registry.async_remove.assert_not_called()
        hass.config_entries.async_update_entry.assert_called_once_with(
            entry, version=35, data={**entry.data, CONF_SLOTS_BEYOND_COUNT_PENDING: True}
        )

    @patch("custom_components.bluetti_modbus.er")
    async def test_invalid_entry_data_skips_fault_and_warning_removal(self, er_module):
        registry = MagicMock()
        er_module.async_get.return_value = registry
        hass = MagicMock()
        entry = self._entry(version=12)
        entry.data = {}

        result = await async_migrate_entry(hass, entry)

        self.assertTrue(result)
        registry.async_remove.assert_not_called()

    @patch("custom_components.bluetti_modbus.er")
    async def test_removes_every_entity_for_ep2000_too(self, er_module):
        registry = MagicMock()
        er_module.async_get.return_value = registry
        entities = [
            MagicMock(
                entity_id="sensor.my_device_d_num_inverters",
                unique_id="entry1_my_device_d_num_inverters",
            )
        ]
        er_module.async_entries_for_config_entry.return_value = entities
        hass = MagicMock()
        entry = self._entry(version=11, dev_type="ep2000")

        await async_migrate_entry(hass, entry)

        registry.async_remove.assert_called_once_with("sensor.my_device_d_num_inverters")

    @patch("custom_components.bluetti_modbus.er")
    async def test_smeter_skips_identity_switch_entity_removal(self, er_module):
        # S Meter never declares d_serial or d_iot_serial at all - nothing
        # to migrate.
        registry = MagicMock()
        er_module.async_get.return_value = registry
        hass = MagicMock()
        entry = self._entry(version=11, dev_type="smeter")

        result = await async_migrate_entry(hass, entry)

        self.assertTrue(result)
        registry.async_remove.assert_not_called()
        registry.async_remove.assert_not_called()

    @patch("custom_components.bluetti_modbus.er")
    async def test_invalid_entry_data_skips_identity_switch_entity_removal(
        self, er_module
    ):
        registry = MagicMock()
        er_module.async_get.return_value = registry
        hass = MagicMock()
        entry = self._entry(version=11, dev_type="balco260")
        entry.data = {}

        result = await async_migrate_entry(hass, entry)

        self.assertTrue(result)
        registry.async_remove.assert_not_called()
        registry.async_remove.assert_not_called()

    @patch("custom_components.bluetti_modbus.er")
    async def test_renames_the_old_illegible_default_title(self, er_module):
        registry = MagicMock()
        er_module.async_get.return_value = registry
        hass = MagicMock()
        entry = self._entry(version=3, dev_type="balco260")
        # What config_flow.py's old re.sub("[^A-Za-z0-9]+", "", ...) title
        # generation would have produced for this entry's address+port.
        entry.title = "102160502"

        result = await async_migrate_entry(hass, entry)

        self.assertTrue(result)
        # The 5 -> 6 step (same cascading call) strips the address-based
        # title the 3 -> 4 step just produced down to the plain product
        # name - see its own docstring.
        hass.config_entries.async_update_entry.assert_called_once_with(
            entry, title="Balco 260", version=35,
            data={**entry.data, CONF_SLOTS_BEYOND_COUNT_PENDING: True},
        )

    @patch("custom_components.bluetti_modbus.er")
    async def test_does_not_rename_a_title_the_user_has_customized(self, er_module):
        registry = MagicMock()
        er_module.async_get.return_value = registry
        hass = MagicMock()
        entry = self._entry(version=3, dev_type="balco260")
        entry.title = "Garage Battery"

        await async_migrate_entry(hass, entry)

        hass.config_entries.async_update_entry.assert_called_once_with(
            entry, version=35, data={**entry.data, CONF_SLOTS_BEYOND_COUNT_PENDING: True}
        )

    @patch("custom_components.bluetti_modbus.er")
    async def test_invalid_entry_data_skips_the_title_rename(self, er_module):
        registry = MagicMock()
        er_module.async_get.return_value = registry
        hass = MagicMock()
        entry = self._entry(version=3)
        entry.data = {}
        entry.title = "102160502"

        await async_migrate_entry(hass, entry)

        hass.config_entries.async_update_entry.assert_called_once_with(
            entry, version=35, data={**entry.data, CONF_SLOTS_BEYOND_COUNT_PENDING: True}
        )

    @patch("custom_components.bluetti_modbus.er")
    async def test_adds_the_missing_space_for_an_entry_already_on_version_4(
        self, er_module
    ):
        # Not cascading from version 3 - an entry that already sat at
        # version 4 with the (still unspaced) "Balco260 ..." title.
        registry = MagicMock()
        er_module.async_get.return_value = registry
        hass = MagicMock()
        entry = self._entry(version=4, dev_type="balco260")
        entry.title = "Balco260 1234567890123"

        await async_migrate_entry(hass, entry)

        # The 5 -> 6 step (same cascading call) strips the serial number the
        # 4 -> 5 step just re-spaced down to the plain product name.
        hass.config_entries.async_update_entry.assert_called_once_with(
            entry, title="Balco 260", version=35,
            data={**entry.data, CONF_SLOTS_BEYOND_COUNT_PENDING: True},
        )

    @patch("custom_components.bluetti_modbus.er")
    async def test_drops_a_serial_suffixed_title_for_an_entry_already_on_version_5(
        self, er_module
    ):
        # Not cascading - an entry that already sat at version 5 with the
        # (already spaced) "Balco 260 <serial>" title.
        registry = MagicMock()
        er_module.async_get.return_value = registry
        hass = MagicMock()
        entry = self._entry(version=5, dev_type="balco260")
        entry.title = "Balco 260 1234567890123"

        await async_migrate_entry(hass, entry)

        hass.config_entries.async_update_entry.assert_called_once_with(
            entry, title="Balco 260", version=35,
            data={**entry.data, CONF_SLOTS_BEYOND_COUNT_PENDING: True},
        )

    @patch("custom_components.bluetti_modbus.er")
    async def test_drops_an_address_suffixed_title_for_an_entry_already_on_version_5(
        self, er_module
    ):
        registry = MagicMock()
        er_module.async_get.return_value = registry
        hass = MagicMock()
        entry = self._entry(version=5, dev_type="smeter")
        entry.title = "S Meter (10.2.1.60)"

        await async_migrate_entry(hass, entry)

        hass.config_entries.async_update_entry.assert_called_once_with(
            entry, title="S Meter", version=35,
            data={**entry.data, CONF_SLOTS_BEYOND_COUNT_PENDING: True},
        )

    @patch("custom_components.bluetti_modbus.er")
    async def test_does_not_drop_a_non_digit_suffix_the_user_added_themselves(
        self, er_module
    ):
        # "Balco 260 Garage" looks similar to the auto-generated pattern but
        # isn't pure digits after the prefix - a real user-chosen title, not
        # something this step's own old code would ever have produced.
        registry = MagicMock()
        er_module.async_get.return_value = registry
        hass = MagicMock()
        entry = self._entry(version=5, dev_type="balco260")
        entry.title = "Balco 260 Garage"

        await async_migrate_entry(hass, entry)

        hass.config_entries.async_update_entry.assert_called_once_with(
            entry, version=35, data={**entry.data, CONF_SLOTS_BEYOND_COUNT_PENDING: True}
        )

    @patch("custom_components.bluetti_modbus.er")
    async def test_invalid_entry_data_skips_the_serial_suffix_drop(self, er_module):
        registry = MagicMock()
        er_module.async_get.return_value = registry
        hass = MagicMock()
        entry = self._entry(version=5)
        entry.data = {}
        entry.title = "S Meter 12345"

        await async_migrate_entry(hass, entry)

        hass.config_entries.async_update_entry.assert_called_once_with(
            entry, version=35, data={**entry.data, CONF_SLOTS_BEYOND_COUNT_PENDING: True}
        )

    @patch("custom_components.bluetti_modbus.er")
    async def test_18_to_19_renames_a_hand_flipped_ep500pro_entry(self, er_module):
        # 0.0.74 stored "ep500pro" for the EP500Pro, behind a flag only a
        # tester would have flipped; the profile is "ep500p" since 0.0.75
        # (the device's own type string), so such an entry is rewritten
        # rather than left to fail on a dev_type get_device() no longer
        # knows.
        registry = MagicMock()
        er_module.async_get.return_value = registry
        hass = MagicMock()
        entry = self._entry(version=18, dev_type="ep500pro")

        await async_migrate_entry(hass, entry)

        hass.config_entries.async_update_entry.assert_called_once_with(
            entry,
            version=35,
            data={
                "address": "10.2.1.60",
                "port": 502,
                "name": "n",
                "type": "ep500p",
                CONF_SLOTS_BEYOND_COUNT_PENDING: True,
            },
        )

    @patch("custom_components.bluetti_modbus.er")
    async def test_18_to_19_leaves_every_other_dev_type_alone(self, er_module):
        registry = MagicMock()
        er_module.async_get.return_value = registry
        hass = MagicMock()
        entry = self._entry(version=18, dev_type="ac500")

        await async_migrate_entry(hass, entry)

        hass.config_entries.async_update_entry.assert_called_once_with(
            entry, version=35, data={**entry.data, CONF_SLOTS_BEYOND_COUNT_PENDING: True}
        )

    @patch("custom_components.bluetti_modbus.er")
    async def test_19_to_20_flags_the_entry_for_the_sensor_platform(self, er_module):
        # The counts are only known after the first poll, so this step only
        # flags the entry and touches no entity itself.
        registry = MagicMock()
        er_module.async_get.return_value = registry
        hass = MagicMock()
        entry = self._entry(version=19, dev_type="balco260")

        await async_migrate_entry(hass, entry)

        registry.async_update_entity.assert_not_called()
        hass.config_entries.async_update_entry.assert_called_once_with(
            entry,
            version=35,
            data={
                "address": "10.2.1.60",
                "port": 502,
                "name": "n",
                "type": "balco260",
                CONF_SLOTS_BEYOND_COUNT_PENDING: True,
            },
        )

    @patch("custom_components.bluetti_modbus.er")
    async def test_20_to_21_removes_the_battery_firmware_slot_sensors(self, er_module):
        # The built-in battery's b_ver_2-4 move to its device page; the BC260
        # expansion packs keep theirs, as does every other battery sensor.
        registry = MagicMock()
        er_module.async_get.return_value = registry
        entities = [
            MagicMock(entity_id=f"sensor.{suffix}", unique_id=f"123_ep2000_{suffix}")
            for suffix in (
                "battery_b_ver_2",
                "battery_b_ver_3",
                "battery_b_ver_4",
                "battery_b_ver_count",
                "battery_b_soc",
                "pack_2_b_ver_2",
            )
        ]
        er_module.async_entries_for_config_entry.return_value = entities
        hass = MagicMock()
        entry = self._entry(version=20, dev_type="ep2000")

        await async_migrate_entry(hass, entry)

        removed = {call.args[0] for call in registry.async_remove.call_args_list}
        self.assertEqual(
            removed,
            {"sensor.battery_b_ver_2", "sensor.battery_b_ver_3", "sensor.battery_b_ver_4"},
        )
        hass.config_entries.async_update_entry.assert_called_once_with(entry, version=35)

    @patch("custom_components.bluetti_modbus.er")
    async def test_20_to_21_leaves_devices_without_a_built_in_battery_alone(self, er_module):
        registry = MagicMock()
        er_module.async_get.return_value = registry
        hass = MagicMock()
        entry = self._entry(version=20, dev_type="ac500")

        await async_migrate_entry(hass, entry)

        registry.async_remove.assert_not_called()
        registry.async_remove.assert_not_called()
        hass.config_entries.async_update_entry.assert_called_once_with(entry, version=35)

    @patch("custom_components.bluetti_modbus.er")
    async def test_21_to_22_disables_the_ep2000_hardware_version(self, er_module):
        registry = MagicMock()
        er_module.async_get.return_value = registry
        entities = [
            MagicMock(entity_id="sensor.hw", unique_id="123_ep2000_d_hw_ver", disabled_by=None),
            MagicMock(
                entity_id="sensor.hw_user",
                unique_id="456_ep2000_d_hw_ver",
                disabled_by=er_module.RegistryEntryDisabler.USER,
            ),
            MagicMock(entity_id="sensor.f", unique_id="123_ep2000_g_i_f", disabled_by=None),
        ]
        er_module.async_entries_for_config_entry.return_value = entities
        hass = MagicMock()
        entry = self._entry(version=21, dev_type="ep2000")

        await async_migrate_entry(hass, entry)

        registry.async_update_entity.assert_called_once_with(
            "sensor.hw", disabled_by=er_module.RegistryEntryDisabler.INTEGRATION
        )
        hass.config_entries.async_update_entry.assert_called_once_with(entry, version=35)

    @patch("custom_components.bluetti_modbus.er")
    async def test_21_to_22_leaves_other_devices_alone(self, er_module):
        registry = MagicMock()
        er_module.async_get.return_value = registry
        hass = MagicMock()
        entry = self._entry(version=21, dev_type="balco260")

        await async_migrate_entry(hass, entry)

        registry.async_remove.assert_not_called()
        registry.async_update_entity.assert_not_called()
        hass.config_entries.async_update_entry.assert_called_once_with(entry, version=35)

    @patch("custom_components.bluetti_modbus.er")
    async def test_22_to_23_removes_the_ep500p_grid_charging_sensor(self, er_module):
        # The switch keeps the same unique_id in the switch domain; only the
        # old sensor entry goes.
        registry = MagicMock()
        er_module.async_get.return_value = registry
        entities = [
            MagicMock(entity_id="sensor.gc", unique_id="123_ep500p_g_i_switch", domain="sensor"),
            MagicMock(entity_id="switch.gc", unique_id="123_ep500p_g_i_switch", domain="switch"),
            MagicMock(entity_id="sensor.soc", unique_id="123_ep500p_b_soc_total", domain="sensor"),
        ]
        er_module.async_entries_for_config_entry.return_value = entities
        hass = MagicMock()
        entry = self._entry(version=22, dev_type="ep500p")

        await async_migrate_entry(hass, entry)

        registry.async_remove.assert_called_once_with("sensor.gc")
        hass.config_entries.async_update_entry.assert_called_once_with(entry, version=35)

    @patch("custom_components.bluetti_modbus.er")
    async def test_22_to_23_leaves_other_devices_alone(self, er_module):
        registry = MagicMock()
        er_module.async_get.return_value = registry
        hass = MagicMock()
        entry = self._entry(version=22, dev_type="ac500")

        await async_migrate_entry(hass, entry)

        registry.async_remove.assert_not_called()
        registry.async_remove.assert_not_called()
        hass.config_entries.async_update_entry.assert_called_once_with(entry, version=35)

    @patch("custom_components.bluetti_modbus.er")
    async def test_23_to_24_removes_the_ep2000_grid_feed_in_sensor(self, er_module):
        # The switch keeps the same unique_id in the switch domain; only the
        # old sensor entry goes.
        registry = MagicMock()
        er_module.async_get.return_value = registry
        entities = [
            MagicMock(entity_id="sensor.fi", unique_id="123_ep2000_g_o_switch", domain="sensor"),
            MagicMock(entity_id="switch.fi", unique_id="123_ep2000_g_o_switch", domain="switch"),
            MagicMock(entity_id="sensor.ems", unique_id="123_ep2000_d_ems_ctrl", domain="sensor"),
        ]
        er_module.async_entries_for_config_entry.return_value = entities
        hass = MagicMock()
        entry = self._entry(version=23, dev_type="ep2000")

        await async_migrate_entry(hass, entry)

        registry.async_remove.assert_called_once_with("sensor.fi")
        hass.config_entries.async_update_entry.assert_called_once_with(entry, version=35)

    @patch("custom_components.bluetti_modbus.er")
    async def test_23_to_24_leaves_other_devices_alone(self, er_module):
        registry = MagicMock()
        er_module.async_get.return_value = registry
        hass = MagicMock()
        entry = self._entry(version=23, dev_type="balco260")

        await async_migrate_entry(hass, entry)

        registry.async_remove.assert_not_called()
        registry.async_remove.assert_not_called()
        hass.config_entries.async_update_entry.assert_called_once_with(entry, version=35)

    @patch("custom_components.bluetti_modbus.er")
    async def test_24_to_25_removes_the_apex_300_grid_charging_sensor(self, er_module):
        registry = MagicMock()
        er_module.async_get.return_value = registry
        entities = [
            MagicMock(entity_id="sensor.gc", unique_id="123_g_i_switch", domain="sensor"),
            MagicMock(entity_id="switch.gc", unique_id="123_g_i_switch", domain="switch"),
            MagicMock(entity_id="sensor.ac", unique_id="123_ac_o_switch", domain="sensor"),
        ]
        er_module.async_entries_for_config_entry.return_value = entities
        hass = MagicMock()
        entry = self._entry(version=24, dev_type="pa030")

        await async_migrate_entry(hass, entry)

        # 24 -> 25 removes the sensor, 25 -> 26 the switch it had made, and
        # 26 -> 27 the sensor that one had brought back.
        self.assertEqual(
            [c.args[0] for c in registry.async_remove.call_args_list],
            ["sensor.gc", "switch.gc", "sensor.gc"],
        )
        hass.config_entries.async_update_entry.assert_called_once_with(entry, version=35)

    @patch("custom_components.bluetti_modbus.er")
    async def test_25_to_26_removes_the_apex_300_grid_charging_switch(self, er_module):
        registry = MagicMock()
        er_module.async_get.return_value = registry
        entities = [
            MagicMock(entity_id="switch.gc", unique_id="123_g_i_switch", domain="switch"),
            MagicMock(entity_id="switch.ac", unique_id="123_ac_o_switch", domain="switch"),
        ]
        er_module.async_entries_for_config_entry.return_value = entities
        hass = MagicMock()
        entry = self._entry(version=25, dev_type="pa030")

        await async_migrate_entry(hass, entry)

        registry.async_remove.assert_called_once_with("switch.gc")
        hass.config_entries.async_update_entry.assert_called_once_with(entry, version=35)

    @patch("custom_components.bluetti_modbus.er")
    async def test_25_to_26_leaves_other_devices_alone(self, er_module):
        registry = MagicMock()
        er_module.async_get.return_value = registry
        hass = MagicMock()
        entry = self._entry(version=25, dev_type="balco260")

        await async_migrate_entry(hass, entry)

        registry.async_remove.assert_not_called()
        hass.config_entries.async_update_entry.assert_called_once_with(entry, version=35)

    @patch("custom_components.bluetti_modbus.er")
    async def test_26_to_27_brings_back_the_apex_300_grid_charging_switch(self, er_module):
        registry = MagicMock()
        er_module.async_get.return_value = registry
        entities = [
            MagicMock(entity_id="sensor.gc", unique_id="123_g_i_switch", domain="sensor"),
            MagicMock(entity_id="sensor.ac", unique_id="123_ac_o_switch", domain="sensor"),
        ]
        er_module.async_entries_for_config_entry.return_value = entities
        hass = MagicMock()
        entry = self._entry(version=26, dev_type="pa030")

        await async_migrate_entry(hass, entry)

        registry.async_remove.assert_called_once_with("sensor.gc")
        hass.config_entries.async_update_entry.assert_called_once_with(entry, version=35)

    @patch("custom_components.bluetti_modbus.dr")
    @patch("custom_components.bluetti_modbus.er")
    async def test_27_to_28_retires_the_fridgepower_fields_and_spare_inverters(
        self, er_module, dr_module
    ):
        registry = MagicMock()
        er_module.async_get.return_value = registry
        entities = [
            MagicMock(entity_id="sensor.type", unique_id="123_b_type", domain="sensor"),
            MagicMock(entity_id="sensor.pack", unique_id="456_n_pack_2_b_type", domain="sensor"),
            MagicMock(entity_id="sensor.export", unique_id="123_g_o_e_total", domain="sensor"),
            MagicMock(entity_id="sensor.ac_pv", unique_id="123_pv_ac_p", domain="sensor"),
            MagicMock(entity_id="sensor.ac_pv_e", unique_id="123_pv_ac_e", domain="sensor"),
            MagicMock(
                entity_id="sensor.phases", unique_id="123_d_inverter_phase_count", domain="sensor"
            ),
            MagicMock(
                entity_id="sensor.inv2",
                unique_id="123_d_inverter_2_p",
                domain="sensor",
                disabled_by=None,
            ),
            MagicMock(
                entity_id="sensor.inv3",
                unique_id="123_d_inverter_3_status",
                domain="sensor",
                disabled_by="user",
            ),
            MagicMock(
                entity_id="sensor.inv1",
                unique_id="123_d_inverter_1_p",
                domain="sensor",
                disabled_by=None,
            ),
            MagicMock(entity_id="sensor.local", unique_id="123_pv_ac_p_local", domain="sensor"),
            MagicMock(entity_id="switch.feed_in", unique_id="123_g_o_switch", domain="switch"),
        ]
        er_module.async_entries_for_config_entry.return_value = entities
        hass = MagicMock()
        entry = self._entry(version=27, dev_type="fp")

        await async_migrate_entry(hass, entry)

        removed = {call.args[0] for call in registry.async_remove.call_args_list}
        self.assertEqual(
            removed,
            {
                "sensor.type",
                "sensor.pack",
                "sensor.export",
                "sensor.ac_pv",
                "sensor.ac_pv_e",
                "sensor.phases",
            },
        )
        registry.async_update_entity.assert_called_once_with(
            "sensor.inv2", disabled_by=er_module.RegistryEntryDisabler.INTEGRATION
        )
        dr_module.async_get.return_value.async_remove_device.assert_not_called()
        hass.config_entries.async_update_entry.assert_called_once_with(entry, version=35)

    @patch("custom_components.bluetti_modbus.dr")
    @patch("custom_components.bluetti_modbus.er")
    async def test_27_to_28_removes_the_ep500p_pv_inputs_and_their_devices(
        self, er_module, dr_module
    ):
        registry = MagicMock()
        er_module.async_get.return_value = registry
        entities = [
            MagicMock(entity_id="sensor.pv1", unique_id="123_pv_1_i_p", domain="sensor"),
            MagicMock(entity_id="sensor.pv2t", unique_id="123_pv_2_i_type", domain="sensor"),
            MagicMock(entity_id="sensor.total", unique_id="123_pv_i_p_total", domain="sensor"),
        ]
        er_module.async_entries_for_config_entry.return_value = entities
        devices = dr_module.async_get.return_value
        pv_1 = MagicMock(id="pv1")
        devices.async_get_child_device_by_identifier.side_effect = (
            lambda identifier, config_entry_id: (
                pv_1
                if (identifier, config_entry_id) == ((DOMAIN, "10.2.1.60-pv-1"), "entry1")
                else None
            )
        )
        hass = MagicMock()
        entry = self._entry(version=27, dev_type="ep500p")

        await async_migrate_entry(hass, entry)

        removed = {call.args[0] for call in registry.async_remove.call_args_list}
        self.assertEqual(removed, {"sensor.pv1", "sensor.pv2t"})
        self.assertEqual(devices.async_get_child_device_by_identifier.call_count, 2)
        devices.async_remove_device.assert_called_once_with("pv1")
        hass.config_entries.async_update_entry.assert_called_once_with(entry, version=35)

    @patch("custom_components.bluetti_modbus.dr")
    @patch("custom_components.bluetti_modbus.er")
    async def test_28_to_29_removes_the_retired_pv_input_child_devices(
        self, er_module, dr_module
    ):
        # An entry already migrated to 28 kept them: that step looked them
        # up among the main devices only.
        devices = dr_module.async_get.return_value
        pv_2 = MagicMock(id="pv2")
        devices.async_get_child_device_by_identifier.return_value = pv_2
        hass = MagicMock()
        entry = self._entry(version=28, dev_type="ac200l")

        await async_migrate_entry(hass, entry)

        devices.async_get_child_device_by_identifier.assert_called_once_with(
            (DOMAIN, "10.2.1.60-pv-2"), "entry1"
        )
        devices.async_remove_device.assert_called_once_with("pv2")
        er_module.async_get.return_value.async_remove.assert_not_called()
        hass.config_entries.async_update_entry.assert_called_once_with(entry, version=35)

    @patch("custom_components.bluetti_modbus.er")
    async def test_27_to_28_invalid_entry_data_still_bumps_the_version(self, er_module):
        hass = MagicMock()
        entry = self._entry(version=27)
        entry.data = {}

        await async_migrate_entry(hass, entry)

        er_module.async_entries_for_config_entry.assert_not_called()
        hass.config_entries.async_update_entry.assert_called_once_with(entry, version=35)

    @patch("custom_components.bluetti_modbus.er")
    async def test_26_to_27_leaves_other_devices_alone(self, er_module):
        registry = MagicMock()
        er_module.async_get.return_value = registry
        hass = MagicMock()
        entry = self._entry(version=26, dev_type="ep500p")

        await async_migrate_entry(hass, entry)

        registry.async_remove.assert_not_called()
        hass.config_entries.async_update_entry.assert_called_once_with(entry, version=35)

    @patch("custom_components.bluetti_modbus.er")
    async def test_24_to_25_leaves_other_devices_alone(self, er_module):
        registry = MagicMock()
        er_module.async_get.return_value = registry
        hass = MagicMock()
        entry = self._entry(version=24, dev_type="ep500p")

        await async_migrate_entry(hass, entry)

        registry.async_remove.assert_not_called()
        hass.config_entries.async_update_entry.assert_called_once_with(entry, version=35)

    @patch("custom_components.bluetti_modbus.er")
    async def test_29_to_30_removes_the_ep2000_ac_output_sensor(self, er_module):
        registry = MagicMock()
        er_module.async_get.return_value = registry
        entities = [
            MagicMock(entity_id="sensor.ac", unique_id="123_ac_o_switch", domain="sensor"),
            MagicMock(entity_id="switch.ac", unique_id="123_ac_o_switch", domain="switch"),
            MagicMock(entity_id="sensor.go", unique_id="123_g_o_switch", domain="sensor"),
        ]
        er_module.async_entries_for_config_entry.return_value = entities
        hass = MagicMock()
        entry = self._entry(version=29, dev_type="ep2000")

        await async_migrate_entry(hass, entry)

        registry.async_remove.assert_called_once_with("sensor.ac")
        hass.config_entries.async_update_entry.assert_called_once_with(entry, version=35)

    @patch("custom_components.bluetti_modbus.er")
    async def test_30_to_31_removes_the_ep2000_sensors_that_became_controls(self, er_module):
        registry = MagicMock()
        er_module.async_get.return_value = registry
        entities = [
            MagicMock(entity_id="sensor.gc", unique_id="123_g_i_switch", domain="sensor"),
            MagicMock(entity_id="sensor.low", unique_id="123_b_soc_low", domain="sensor"),
            MagicMock(entity_id="sensor.high", unique_id="123_b_soc_high", domain="sensor"),
            MagicMock(entity_id="switch.gc", unique_id="123_g_i_switch", domain="switch"),
            MagicMock(entity_id="number.low", unique_id="123_b_soc_low", domain="number"),
            MagicMock(entity_id="sensor.soc", unique_id="123_b_soc_total", domain="sensor"),
        ]
        er_module.async_entries_for_config_entry.return_value = entities
        hass = MagicMock()
        entry = self._entry(version=30, dev_type="ep2000")

        await async_migrate_entry(hass, entry)

        self.assertEqual(
            [call.args[0] for call in registry.async_remove.call_args_list],
            ["sensor.gc", "sensor.low", "sensor.high"],
        )
        hass.config_entries.async_update_entry.assert_called_once_with(entry, version=35)

    @patch("custom_components.bluetti_modbus.er")
    async def test_32_to_33_removes_the_balco500s_sensors_now_controls(self, er_module):
        registry = MagicMock()
        er_module.async_get.return_value = registry
        entities = [
            MagicMock(entity_id="sensor.sys", unique_id="123_ac_o_switch", domain="sensor"),
            MagicMock(entity_id="sensor.mode", unique_id="123_d_working_mode", domain="sensor"),
            MagicMock(entity_id="select.mode", unique_id="123_d_working_mode", domain="select"),
            MagicMock(entity_id="sensor.feed", unique_id="123_g_o_switch", domain="sensor"),
            MagicMock(entity_id="sensor.gc", unique_id="123_g_i_switch", domain="sensor"),
            MagicMock(entity_id="switch.feed", unique_id="123_g_o_switch", domain="switch"),
        ]
        er_module.async_entries_for_config_entry.return_value = entities
        hass = MagicMock()
        entry = self._entry(version=32, dev_type="balco500")

        await async_migrate_entry(hass, entry)

        self.assertEqual(
            [call.args[0] for call in registry.async_remove.call_args_list],
            ["sensor.sys", "sensor.mode", "sensor.feed"],
        )
        hass.config_entries.async_update_entry.assert_called_once_with(entry, version=35)

    @patch("custom_components.bluetti_modbus.er")
    async def test_32_to_33_leaves_other_devices_alone(self, er_module):
        registry = MagicMock()
        er_module.async_get.return_value = registry
        er_module.async_entries_for_config_entry.return_value = [
            MagicMock(entity_id="sensor.feed", unique_id="123_g_o_switch", domain="sensor"),
            MagicMock(entity_id="sensor.mode", unique_id="123_d_working_mode", domain="sensor"),
        ]
        hass = MagicMock()
        entry = self._entry(version=32, dev_type="pa030")

        await async_migrate_entry(hass, entry)

        registry.async_remove.assert_not_called()
        hass.config_entries.async_update_entry.assert_called_once_with(entry, version=35)

    @patch("custom_components.bluetti_modbus.er")
    async def test_31_to_32_removes_the_balco500s_soc_limit_sensors(self, er_module):
        registry = MagicMock()
        er_module.async_get.return_value = registry
        entities = [
            MagicMock(entity_id="sensor.low", unique_id="123_b_soc_low", domain="sensor"),
            MagicMock(entity_id="sensor.high", unique_id="123_b_soc_high", domain="sensor"),
            MagicMock(entity_id="sensor.gc", unique_id="123_g_i_switch", domain="sensor"),
            MagicMock(entity_id="number.low", unique_id="123_b_soc_low", domain="number"),
            MagicMock(entity_id="sensor.soc", unique_id="123_b_soc", domain="sensor"),
        ]
        er_module.async_entries_for_config_entry.return_value = entities
        hass = MagicMock()
        entry = self._entry(version=31, dev_type="balco500")

        await async_migrate_entry(hass, entry)

        self.assertEqual(
            [call.args[0] for call in registry.async_remove.call_args_list],
            ["sensor.low", "sensor.high"],
        )
        hass.config_entries.async_update_entry.assert_called_once_with(entry, version=35)

    @patch("custom_components.bluetti_modbus.er")
    async def test_31_to_32_leaves_other_devices_alone(self, er_module):
        registry = MagicMock()
        er_module.async_get.return_value = registry
        er_module.async_entries_for_config_entry.return_value = [
            MagicMock(entity_id="sensor.low", unique_id="123_b_soc_low", domain="sensor"),
        ]
        hass = MagicMock()
        entry = self._entry(version=31, dev_type="ac500")

        await async_migrate_entry(hass, entry)

        registry.async_remove.assert_not_called()
        hass.config_entries.async_update_entry.assert_called_once_with(entry, version=35)

    @patch("custom_components.bluetti_modbus.er")
    async def test_30_to_31_leaves_other_devices_alone(self, er_module):
        registry = MagicMock()
        er_module.async_get.return_value = registry
        er_module.async_entries_for_config_entry.return_value = [
            MagicMock(entity_id="sensor.low", unique_id="123_b_soc_low", domain="sensor"),
        ]
        hass = MagicMock()
        entry = self._entry(version=30, dev_type="ac500")

        await async_migrate_entry(hass, entry)

        registry.async_remove.assert_not_called()
        hass.config_entries.async_update_entry.assert_called_once_with(entry, version=35)

    @patch("custom_components.bluetti_modbus.er")
    async def test_29_to_30_leaves_other_devices_alone(self, er_module):
        registry = MagicMock()
        er_module.async_get.return_value = registry
        entities = [
            MagicMock(entity_id="sensor.ac", unique_id="123_ac_o_switch", domain="sensor"),
        ]
        er_module.async_entries_for_config_entry.return_value = entities
        hass = MagicMock()
        entry = self._entry(version=29, dev_type="ac500")

        await async_migrate_entry(hass, entry)

        registry.async_remove.assert_not_called()
        hass.config_entries.async_update_entry.assert_called_once_with(entry, version=35)

    @patch("custom_components.bluetti_modbus.er")
    async def test_33_to_34_removes_the_apex_300s_pack_count(self, er_module):
        registry = MagicMock()
        er_module.async_get.return_value = registry
        er_module.async_entries_for_config_entry.return_value = [
            MagicMock(entity_id="sensor.packs", unique_id="123_d_num_battery_packs", domain="sensor"),
            MagicMock(entity_id="sensor.inv", unique_id="123_d_num_inverters", domain="sensor"),
        ]
        hass = MagicMock()
        entry = self._entry(version=33, dev_type="pa030")

        await async_migrate_entry(hass, entry)

        self.assertEqual(
            [call.args[0] for call in registry.async_remove.call_args_list], ["sensor.packs"]
        )
        hass.config_entries.async_update_entry.assert_called_once_with(entry, version=35)

    @patch("custom_components.bluetti_modbus.er")
    async def test_33_to_34_leaves_other_devices_alone(self, er_module):
        registry = MagicMock()
        er_module.async_get.return_value = registry
        er_module.async_entries_for_config_entry.return_value = [
            MagicMock(entity_id="sensor.packs", unique_id="123_d_num_battery_packs", domain="sensor"),
        ]
        hass = MagicMock()
        entry = self._entry(version=33, dev_type="balco260")

        await async_migrate_entry(hass, entry)

        registry.async_remove.assert_not_called()
        hass.config_entries.async_update_entry.assert_called_once_with(entry, version=35)

    @patch("custom_components.bluetti_modbus.er")
    async def test_34_to_35_removes_the_fields_gone_from_the_balco_500_profile(self, er_module):
        registry = MagicMock()
        er_module.async_get.return_value = registry
        er_module.async_entries_for_config_entry.return_value = [
            MagicMock(entity_id="sensor.status", unique_id="123_battery_b_status", domain="sensor"),
            MagicMock(entity_id="sensor.grid_current", unique_id="123_g_1_i_c", domain="sensor"),
            MagicMock(entity_id="sensor.self", unique_id="123_d_self_consumption", domain="sensor"),
            MagicMock(entity_id="sensor.inv", unique_id="123_d_inverter_1_c", domain="sensor"),
            MagicMock(entity_id="sensor.volts", unique_id="123_b_v_total", domain="sensor"),
        ]
        hass = MagicMock()
        entry = self._entry(version=34, dev_type="balco500")

        await async_migrate_entry(hass, entry)

        self.assertEqual(
            [call.args[0] for call in registry.async_remove.call_args_list],
            ["sensor.status", "sensor.grid_current", "sensor.self"],
        )
        hass.config_entries.async_update_entry.assert_called_once_with(entry, version=35)

    @patch("custom_components.bluetti_modbus.er")
    async def test_34_to_35_leaves_other_devices_alone(self, er_module):
        registry = MagicMock()
        er_module.async_get.return_value = registry
        er_module.async_entries_for_config_entry.return_value = [
            MagicMock(entity_id="sensor.grid_current", unique_id="123_g_1_i_c", domain="sensor"),
        ]
        hass = MagicMock()
        entry = self._entry(version=34, dev_type="balco260")

        await async_migrate_entry(hass, entry)

        registry.async_remove.assert_not_called()
        hass.config_entries.async_update_entry.assert_called_once_with(entry, version=35)

    def test_34_to_35_matches_only_fields_the_balco_500_no_longer_has(self):
        # Each suffix is a known field (a typo would match nothing) that the
        # vendored Balco 500 profile does not declare.
        names = {suffix.removeprefix("_") for suffix in _BALCO500_DROPPED_FIELD_SUFFIXES}
        self.assertEqual(len(names), 15)
        self.assertLessEqual(names, set(FIELD_METADATA))
        self.assertFalse(names & set(Balco500(None).field_names()))

    @patch("custom_components.bluetti_modbus.er")
    async def test_already_current_version_is_a_no_op(self, er_module):
        hass = MagicMock()
        entry = self._entry(version=35)

        result = await async_migrate_entry(hass, entry)

        self.assertTrue(result)
        er_module.async_get.assert_not_called()
        hass.config_entries.async_update_entry.assert_not_called()


class TestDeviceInfo(unittest.TestCase):
    def test_returns_device_info_for_valid_entry(self):
        entry = MagicMock()
        entry.unique_id = "10.2.1.60"
        entry.data = {"address": "10.2.1.60", "port": 502, "name": "n", "type": "balco260"}
        entry.title = "My Balco260"

        info = device_info(entry)

        self.assertEqual(device_info_fields(info)["identifiers"], {(DOMAIN, "10.2.1.60")})
        self.assertEqual(device_info_fields(info)["name"], "My Balco260")
        self.assertEqual(device_info_fields(info)["model"], "Balco 260")
        self.assertEqual(device_info_fields(info)["configuration_url"], "http://10.2.1.60")

    def test_a_serial_keyed_entry_also_identifies_the_device_by_serial(self):
        # The identifier Home Assistant's built-in bluetti_modbus gives it.
        entry = MagicMock()
        entry.unique_id = "1234567890123"
        entry.data = {"address": "10.2.1.60", "port": 502, "name": "n", "type": "balco260"}
        entry.title = "Balco 260"

        info = device_info(entry)

        self.assertEqual(
            device_info_fields(info)["identifiers"], {(DOMAIN, "10.2.1.60"), (DOMAIN, "1234567890123")}
        )

    def test_returns_none_for_invalid_entry(self):
        entry = MagicMock()
        entry.data = {}

        self.assertIsNone(device_info(entry))

    def test_falls_back_to_the_entry_s_own_serial_when_modbus_has_none(self):
        # S Meter has no serial-equivalent Modbus register at all (see
        # _modbus_identity()'s own docstring) - its only possible source is
        # the one zeroconf discovery learned from the mDNS instance name and
        # stored on the config entry itself (see async_step_zeroconf in
        # config_flow.py).
        entry = MagicMock()
        entry.data = {
            "address": "10.2.1.80",
            "port": 502,
            "name": "n",
            "type": "smeter",
            "serial": "1234567890123",
        }
        entry.title = "My S Meter"

        info = device_info(entry)

        self.assertEqual(device_info_fields(info)["serial_number"], "1234567890123")

    def test_prefers_the_live_modbus_serial_over_the_entry_s_own_serial(self):
        # Can't happen for a real device today (only S Meter ever has
        # config.serial set, and S Meter never has a Modbus d_serial) - but
        # this pins the intended priority: a live Modbus read is always more
        # trustworthy than what was learned once, out of band, at discovery
        # time.
        entry = MagicMock()
        entry.data = {
            "address": "10.2.1.60",
            "port": 502,
            "name": "n",
            "type": "balco260",
            "serial": "stale-value",
        }
        entry.title = "My Balco260"
        coordinator = MagicMock(data={"d_serial": 1234567890123})

        info = device_info(entry, coordinator)

        self.assertEqual(device_info_fields(info)["serial_number"], "1234567890123")

    def test_falls_back_to_the_entry_s_own_firmware_version_when_modbus_has_none(self):
        # S Meter's only source is a one-time, best-effort WebSocket query
        # made during zeroconf discovery (see smeter_ws.py), stored on the
        # config entry itself - not a live Modbus read.
        entry = MagicMock()
        entry.data = {
            "address": "10.2.1.80",
            "port": 502,
            "name": "n",
            "type": "smeter",
            "firmware_version": "V300510106",
        }
        entry.title = "My S Meter"

        info = device_info(entry)

        self.assertEqual(device_info_fields(info)["sw_version"], "V300510106")

    def test_prefers_the_live_modbus_firmware_over_the_entry_s_own_firmware(self):
        # Same reasoning as the serial priority test above - can't happen
        # for a real device today, but pins the intended priority.
        entry = MagicMock()
        entry.data = {
            "address": "10.2.1.60",
            "port": 502,
            "name": "n",
            "type": "balco260",
            "firmware_version": "stale-value",
        }
        entry.title = "My Balco260"
        coordinator = MagicMock(data={"d_ver_arm": "1.0", "d_ver_dsp": "2.0"})

        info = device_info(entry, coordinator)

        self.assertEqual(device_info_fields(info)["sw_version"], "ARM v1.0, DSP v2.0")


class TestPhaseDeviceInfo(unittest.TestCase):
    # Patched for the same reason as in TestBatteryDeviceInfo below.
    @patch("custom_components.bluetti_modbus.ChildDeviceInfo")
    def test_a_phase_is_a_child_device_of_the_meter(self, child_info_cls):
        coordinator = MagicMock(device_id="main-device-id")

        info = phase_device_info("10.2.1.60", coordinator, "a")

        self.assertIs(info, child_info_cls.return_value)
        # The identifier the phase had as a device of its own: the registry
        # converts that device in place.
        child_info_cls.assert_called_once_with(
            identifiers={(DOMAIN, "10.2.1.60-phase-a")},
            parent_device_id="main-device-id",
            translation_key="phase",
            translation_placeholders={"phase": "A"},
        )

    def test_the_name_its_unique_ids_carry(self):
        entry = MagicMock()
        entry.title = "My S Meter"

        self.assertEqual(phase_device_name(entry, "b"), "My S Meter Phase B")


class TestDeviceInfoBothForms(unittest.TestCase):
    # A plain dict up to Home Assistant 2026.10, an object with attributes
    # and as_dict() from 2026.11: each helper is run on both, whatever the
    # installed version.

    def test_the_name_of_a_dict(self):
        self.assertEqual(device_info_name({"name": "Balco 260"}), "Balco 260")
        self.assertIsNone(device_info_name({}))

    def test_the_name_of_an_object(self):
        self.assertEqual(device_info_name(SimpleNamespace(name="Balco 260")), "Balco 260")
        # An unset field holds a sentinel, not a string.
        self.assertIsNone(device_info_name(SimpleNamespace(name=object())))
        self.assertIsNone(device_info_name(SimpleNamespace(name=None)))

    def test_the_fields_of_a_dict(self):
        info = {"name": "Balco 260", "model": "Balco 260"}

        fields = device_info_fields(info)

        self.assertEqual(fields, info)
        self.assertIsNot(fields, info)

    def test_the_fields_of_an_object(self):
        info = SimpleNamespace(as_dict=lambda: {"name": "Balco 260"})

        self.assertEqual(device_info_fields(info), {"name": "Balco 260"})

    def test_a_dict_gets_only_the_known_identity(self):
        info = {}

        set_known_identity(info, serial_number="2530000084722", sw_version=None)
        self.assertEqual(info, {"serial_number": "2530000084722"})

        set_known_identity(info, serial_number=None, sw_version="V300510106")
        self.assertEqual(info, {"serial_number": "2530000084722", "sw_version": "V300510106"})

    def test_an_object_gets_only_the_known_identity(self):
        info = SimpleNamespace()

        set_known_identity(info, serial_number="2530000084722", sw_version=None)
        self.assertEqual(vars(info), {"serial_number": "2530000084722"})

        set_known_identity(info, serial_number=None, sw_version="V300510106")
        self.assertEqual(
            vars(info), {"serial_number": "2530000084722", "sw_version": "V300510106"}
        )


class TestSubDeviceModel(unittest.TestCase):
    """A battery or pack shows its own type only when it adds something."""

    def test_a_type_that_only_repeats_the_device_name_keeps_the_name(self):
        # A Balco 260's built-in battery reports "Balco260".
        self.assertEqual(sub_device_model("Balco260", "balco260"), "Balco 260")
        self.assertEqual(sub_device_model("FP", "fp"), "FridgePower")
        self.assertEqual(sub_device_model("fridge-power", "fp"), "FridgePower")

    def test_a_type_that_names_something_else_is_shown(self):
        self.assertEqual(sub_device_model("HV800", "ep2000"), "HV800")
        self.assertEqual(sub_device_model(" BC260 ", "balco260"), "BC260")

    def test_an_empty_or_unread_type_keeps_the_name(self):
        for b_type in (None, "", "   ", 0):
            self.assertEqual(sub_device_model(b_type, "ep2000"), "EP2000")


class TestPackDeviceInfo(unittest.TestCase):
    @patch("custom_components.bluetti_modbus.dr")
    def test_returns_sub_device_info_linked_to_the_main_device(self, dr_module):
        dr_module.async_get_device_id_by_identifier.return_value = "main-device-id"
        entry = MagicMock()
        entry.entry_id = "entry1"
        entry.data = {"address": "10.2.1.60", "port": 502, "name": "n", "type": "balco260"}
        entry.title = "My Balco260"
        hass = MagicMock()

        info = pack_device_info(hass, entry, 2)

        self.assertEqual(device_info_fields(info)["identifiers"], {(DOMAIN, "10.2.1.60-pack-2")})
        self.assertEqual(device_info_fields(info)["name"], "My Balco260 Pack 2")
        self.assertEqual(device_info_fields(info)["via_device_id"], "main-device-id")
        dr_module.async_get_device_id_by_identifier.assert_called_once_with(
            hass, (DOMAIN, "10.2.1.60"), config_entry_id="entry1"
        )

    def test_returns_none_for_invalid_entry(self):
        entry = MagicMock()
        entry.data = {}
        hass = MagicMock()

        self.assertIsNone(pack_device_info(hass, entry, 2))

    @patch("custom_components.bluetti_modbus.dr")
    def test_an_expansion_pack_is_shown_as_its_own_type(self, dr_module):
        # A Balco 260's expansion packs report "BC260": that is what they are,
        # not a Balco 260. Before the first read there is nothing to go on.
        entry = MagicMock()
        entry.entry_id = "entry1"
        entry.data = {"address": "10.2.1.60", "port": 502, "name": "n", "type": "balco260"}
        entry.title = "My Balco260"
        coordinator = MagicMock(data={"pack_2_b_type": "BC260"})

        with_type = pack_device_info(MagicMock(), entry, 2, coordinator)
        before_first_read = pack_device_info(MagicMock(), entry, 2)

        self.assertEqual(device_info_fields(with_type)["model"], "BC260")
        self.assertEqual(device_info_fields(before_first_read)["model"], "Balco 260")


def _battery_entry(dev_type, title="My Balco260"):
    entry = MagicMock()
    entry.entry_id = "entry1"
    entry.data = {"address": "10.2.1.60", "port": 502, "name": "n", "type": dev_type}
    entry.title = title
    return entry


class TestBatteryDeviceInfo(unittest.TestCase):
    # Patched: a TypedDict in Home Assistant 2026.10, a dataclass later, so
    # only the arguments it is built with are checked.
    @patch("custom_components.bluetti_modbus.ChildDeviceInfo")
    def test_a_built_in_battery_is_a_child_of_the_main_device(self, child_info_cls):
        for dev_type in ("ac240", "balco260", "balco500", "fp", "pa030"):
            with self.subTest(dev_type=dev_type):
                child_info_cls.reset_mock()
                coordinator = MagicMock(data={"d_serial": 2611110033917}, device_id="main-id")

                info = battery_device_info(MagicMock(), _battery_entry(dev_type), coordinator)

                self.assertIs(info, child_info_cls.return_value)
                # The address-based identifier converts the battery's old
                # device in place; the serial-based one is Home Assistant's
                # built-in bluetti_modbus's.
                child_info_cls.assert_called_once_with(
                    identifiers={
                        (DOMAIN, "10.2.1.60-battery"),
                        (DOMAIN, "2611110033917_battery"),
                    },
                    parent_device_id="main-id",
                    translation_key="built_in_battery",
                )

    @patch("custom_components.bluetti_modbus.ChildDeviceInfo")
    def test_a_child_battery_without_a_serial_keeps_the_address_identifier_only(
        self, child_info_cls
    ):
        for data in ({}, {"d_serial": 0}):
            with self.subTest(data=data):
                child_info_cls.reset_mock()
                coordinator = MagicMock(data=data, device_id="main-id")

                battery_device_info(MagicMock(), _battery_entry("balco260"), coordinator)

                self.assertEqual(
                    child_info_cls.call_args.kwargs["identifiers"],
                    {(DOMAIN, "10.2.1.60-battery")},
                )

    @patch("custom_components.bluetti_modbus.dr")
    def test_an_ep2000_battery_stays_a_device_linked_to_the_main_one(self, dr_module):
        dr_module.async_get_device_id_by_identifier.return_value = "main-device-id"
        entry = _battery_entry("ep2000", "EP2000")
        hass = MagicMock()

        info = battery_device_info(hass, entry, MagicMock(data={}))

        self.assertEqual(device_info_fields(info)["identifiers"], {(DOMAIN, "10.2.1.60-battery")})
        self.assertEqual(device_info_fields(info)["name"], "EP2000 Battery")
        self.assertEqual(device_info_fields(info)["via_device_id"], "main-device-id")
        dr_module.async_get_device_id_by_identifier.assert_called_once_with(
            hass, (DOMAIN, "10.2.1.60"), config_entry_id="entry1"
        )
        # Not read yet: no serial or firmware to show.
        self.assertNotIn("serial_number", device_info_fields(info))
        self.assertNotIn("sw_version", device_info_fields(info))

    @patch("custom_components.bluetti_modbus.dr")
    def test_an_ep2000_battery_shows_its_serial_and_stack(self, dr_module):
        # 96 cells under an HV800 controller: three 32-cell B700 packs.
        coordinator = MagicMock(
            data={"b_type": "HV800", "b_cell_count": 96, "b_serial": 2530000084722}
        )

        info = battery_device_info(MagicMock(), _battery_entry("ep2000", "EP2000"), coordinator)

        self.assertEqual(device_info_fields(info)["model"], "HV800 + 3 × B700")
        self.assertEqual(device_info_fields(info)["serial_number"], "2530000084722")

    @patch("custom_components.bluetti_modbus.dr")
    def test_an_ep2000_battery_lists_its_three_firmware_versions(self, dr_module):
        coordinator = MagicMock(
            data={
                "b_type": "HV800",
                "b_ver_count": 3,
                "b_ver_1": "1074.18",
                "b_ver_2": "1076.05",
                "b_ver_3": "1075.07",
                "b_ver_4": "0.00",
            }
        )

        info = battery_device_info(MagicMock(), _battery_entry("ep2000", "EP2000"), coordinator)

        self.assertEqual(
            device_info_fields(info)["sw_version"], "BCU v1074.18, Safety Module v1076.05, BMU v1075.07"
        )

    @patch("custom_components.bluetti_modbus.dr")
    def test_an_ep2000_battery_reporting_only_its_type_shows_it(self, dr_module):
        coordinator = MagicMock(data={"b_type": "HV800"})

        info = battery_device_info(MagicMock(), _battery_entry("ep2000"), coordinator)

        self.assertEqual(device_info_fields(info)["model"], "HV800")

    def test_returns_none_for_invalid_entry(self):
        entry = MagicMock()
        entry.data = {}

        self.assertIsNone(battery_device_info(MagicMock(), entry, MagicMock()))

    def test_the_legacy_name_is_the_title_and_battery(self):
        self.assertEqual(battery_device_name(_battery_entry("balco260")), "My Balco260 Battery")


class TestGetUniqueId(unittest.TestCase):
    def test_without_sensor_type(self):
        self.assertEqual(get_unique_id("My Sensor Name"), "my_sensor_name")

    def test_with_sensor_type(self):
        self.assertEqual(
            get_unique_id("My Sensor Name", "sensor"), "sensor.my_sensor_name"
        )


class TestUniqueIdFor(unittest.TestCase):
    def _coordinator(self, *, data=None, entry_id="entry1"):
        coordinator = MagicMock()
        coordinator.data = data if data is not None else {}
        coordinator.config_entry.entry_id = entry_id
        return coordinator

    @patch("custom_components.bluetti_modbus.er")
    def test_falls_back_to_entry_id_when_no_serial_is_known(self, er_module):
        coordinator = self._coordinator(data={})

        result = _unique_id_for(
            coordinator, "My Device", "d_num_inverters", "sensor"
        )

        self.assertEqual(result, "entry1_my_device_d_num_inverters")
        # No registry lookup at all when there's no serial to reconcile
        # towards - nothing to potentially rename.
        er_module.async_get.assert_not_called()

    @patch("custom_components.bluetti_modbus.er")
    def test_uses_the_main_device_serial_when_known(self, er_module):
        registry = MagicMock()
        er_module.async_get.return_value = registry
        registry.async_get_entity_id.return_value = None
        coordinator = self._coordinator(data={"d_serial": 1234567890123})

        result = _unique_id_for(
            coordinator, "My Device", "d_num_inverters", "sensor"
        )

        # Home Assistant's built-in bluetti_modbus scheme: serial, then field.
        self.assertEqual(result, "1234567890123_d_num_inverters")

    @patch("custom_components.bluetti_modbus.er")
    def test_a_serial_read_as_0_keeps_the_named_scheme(self, er_module):
        er_module.async_get.return_value.async_get_entity_id.return_value = None
        coordinator = self._coordinator(data={"d_serial": 0})

        result = _unique_id_for(
            coordinator, "My Device", "d_num_inverters", "sensor"
        )

        self.assertEqual(result, "0_my_device_d_num_inverters")

    @patch("custom_components.bluetti_modbus.er")
    def test_uses_the_battery_serial_for_a_pack_info_field_without_pack_num(
        self, er_module
    ):
        # b_soc is a PACK_INFO_FIELDS name with no pack_num - the built-in
        # battery sub-device (see battery_device_info()), whose own identity
        # is b_serial, not the main device's d_serial.
        registry = MagicMock()
        er_module.async_get.return_value = registry
        registry.async_get_entity_id.return_value = None
        coordinator = self._coordinator(data={"b_serial": 999, "d_serial": 111})

        result = _unique_id_for(
            coordinator, "My Device Battery", "b_soc", "sensor"
        )

        # The built-in battery's fields go on the device serial too, as in
        # Home Assistant's built-in integration; the renaming looks up the
        # battery-serial name they had before.
        self.assertEqual(result, "111_b_soc")
        registry.async_get_entity_id.assert_any_call(
            "sensor", DOMAIN, "999_my_device_battery_b_soc"
        )

    @patch("custom_components.bluetti_modbus.er")
    def test_uses_the_pack_serial_when_pack_num_is_given(self, er_module):
        registry = MagicMock()
        er_module.async_get.return_value = registry
        registry.async_get_entity_id.return_value = None
        coordinator = self._coordinator(data={"pack_2_b_serial": 555, "b_serial": 999})

        result = _unique_id_for(
            coordinator, "My Device Pack 2", "b_soc", "sensor", pack_num=2
        )

        self.assertEqual(result, "555_my_device_pack_2_b_soc")

    @patch("custom_components.bluetti_modbus.er")
    def test_includes_cell_num_in_the_suffix(self, er_module):
        # b_v (per-cell battery voltage) is a PACK_INFO_FIELDS name - the
        # battery's own b_serial applies, same as
        # test_uses_the_battery_serial_for_a_pack_info_field_without_pack_num.
        registry = MagicMock()
        er_module.async_get.return_value = registry
        registry.async_get_entity_id.return_value = None
        coordinator = self._coordinator(data={"b_serial": 111})

        result = _unique_id_for(
            coordinator, "My Device", "b_v", "sensor", cell_num=3
        )

        self.assertEqual(result, "111_my_device_b_v_3")

    @patch("custom_components.bluetti_modbus.er")
    def test_renames_an_existing_entry_id_based_registration_once_a_serial_is_known(
        self, er_module
    ):
        # The real self-healing scenario: an entity registered under
        # 0.0.31's entry_id-only scheme, now that a live read has revealed a
        # serial number - it must keep its history, not get a second,
        # disconnected entity_id.
        registry = MagicMock()
        er_module.async_get.return_value = registry
        registered = {"entry1_my_device_d_num_inverters": "sensor.my_device_d_num_inverters"}
        registry.async_get_entity_id.side_effect = lambda d, p, uid: registered.get(uid)
        coordinator = self._coordinator(data={"d_serial": 1234567890123})

        result = _unique_id_for(
            coordinator, "My Device", "d_num_inverters", "sensor"
        )

        self.assertEqual(result, "1234567890123_d_num_inverters")
        registry.async_update_entity.assert_called_once_with(
            "sensor.my_device_d_num_inverters",
            new_unique_id="1234567890123_d_num_inverters",
        )

    @patch("custom_components.bluetti_modbus.er")
    def test_renames_a_named_scheme_registration_to_the_built_in_scheme(self, er_module):
        # Every entity registered before: serial, device name, field.
        registry = MagicMock()
        er_module.async_get.return_value = registry
        registered = {"1234567890123_my_device_d_num_inverters": "sensor.x"}
        registry.async_get_entity_id.side_effect = lambda d, p, uid: registered.get(uid)
        coordinator = self._coordinator(data={"d_serial": 1234567890123})

        _unique_id_for(coordinator, "My Device", "d_num_inverters", "sensor")

        registry.async_update_entity.assert_called_once_with(
            "sensor.x", new_unique_id="1234567890123_d_num_inverters"
        )

    @patch("custom_components.bluetti_modbus.er")
    def test_does_not_rename_onto_a_unique_id_already_taken(self, er_module):
        registry = MagicMock()
        er_module.async_get.return_value = registry
        registry.async_get_entity_id.return_value = "sensor.taken"
        coordinator = self._coordinator(data={"d_serial": 1234567890123})

        _unique_id_for(coordinator, "My Device", "d_num_inverters", "sensor")

        registry.async_update_entity.assert_not_called()

    @patch("custom_components.bluetti_modbus.er")
    def test_does_not_rename_anything_for_a_fresh_install_with_no_legacy_entity(
        self, er_module
    ):
        # A serial was already known the very first time this entity was
        # ever created - there's no older entry_id-based registration to
        # find, so nothing to rename.
        registry = MagicMock()
        er_module.async_get.return_value = registry
        registry.async_get_entity_id.return_value = None
        coordinator = self._coordinator(data={"d_serial": 1234567890123})

        _unique_id_for(coordinator, "My Device", "d_num_inverters", "sensor")

        registry.async_update_entity.assert_not_called()


class TestBatteryFirmware(unittest.TestCase):
    def test_a_single_slot_is_the_bms(self):
        data = {"b_ver_count": 1, "b_ver_1": "50008.01.10", "b_ver_2": "0.00.00"}
        self.assertEqual(battery_firmware(data), "BMS v50008.01.10")

    def test_several_slots_are_listed_in_order_up_to_the_count(self):
        # The EP2000's HV800, with no battery type read.
        data = {
            "b_ver_count": 3,
            "b_ver_1": "1074.18",
            "b_ver_2": "1076.05",
            "b_ver_3": "1075.07",
            "b_ver_4": "0.00",
        }
        self.assertEqual(battery_firmware(data), "v1074.18, v1076.05, v1075.07")

    def test_the_hv800_names_its_parts(self):
        data = {
            "b_type": "HV800 ",
            "b_ver_count": 3,
            "b_ver_1": "1074.18",
            "b_ver_2": "1076.05",
            "b_ver_3": "1075.07",
            "b_ver_4": "0.00",
        }
        self.assertEqual(
            battery_firmware(data),
            "BCU v1074.18, Safety Module v1076.05, BMU v1075.07",
        )

    def test_a_slot_beyond_the_known_parts_stays_unnamed(self):
        data = {"b_type": "HV800", "b_ver_count": 4, "b_ver_2": "1076.05", "b_ver_4": "9.00"}
        self.assertEqual(battery_firmware(data), "Safety Module v1076.05, v9.00")

    def test_a_count_above_four_reads_the_four_slots(self):
        data = {"b_ver_count": 9, **{f"b_ver_{i}": f"{i}.00" for i in range(1, 5)}}
        self.assertEqual(battery_firmware(data), "v1.00, v2.00, v3.00, v4.00")

    def test_a_missing_or_unusable_count_falls_back_to_the_bms(self):
        for count in (None, 0, True, "3"):
            data = {"b_ver_count": count, "b_ver_1": "1074.18", "b_ver_2": "1076.05"}
            self.assertEqual(battery_firmware(data), "BMS v1074.18", count)

    def test_nothing_read_yet_gives_none(self):
        self.assertIsNone(battery_firmware({}))
        self.assertIsNone(battery_firmware({"b_ver_count": 3}))


class TestStackedBatteryModel(unittest.TestCase):
    def test_counts_whole_packs_within_the_manuals_range(self):
        self.assertEqual(stacked_battery_model("HV800", "ep2000", 96), "HV800 + 3 × B700")
        self.assertEqual(stacked_battery_model("HV800", "ep2000", 224), "HV800 + 7 × B700")
        self.assertEqual(stacked_battery_model("HV800", "ep2000", 64), "HV800 + 2 × B700")

    def test_keeps_the_plain_model_otherwise(self):
        for cells in (None, 0, 32, 256, 95, True, "96"):
            self.assertEqual(stacked_battery_model("HV800", "ep2000", cells), "HV800", cells)
        self.assertEqual(stacked_battery_model("Balco 260", "balco260", 16), "Balco 260")
