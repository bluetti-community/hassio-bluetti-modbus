import asyncio
import functools
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.update_coordinator import UpdateFailed
from modbus_connection import ModbusTcpParams
from modbus_connection.exceptions import (
    ModbusConnectionError,
    ModbusExceptionError,
    ModbusTimeoutError,
)

from custom_components.bluetti_modbus.coordinator import (
    POLL_FAILURES_TOLERATED,
    READINGS_SCAN_INTERVAL,
    SETTINGS_FIRST_ADDRESS,
    SETTINGS_SCAN_INTERVAL,
    PollingCoordinator,
)
from custom_components.bluetti_modbus.vendor.bluetti_modbus_lib import (
    AC500,
    FP,
    Balco260,
    SMeter,
)

_COORDINATOR = "custom_components.bluetti_modbus.coordinator"


class _SharedConnection:
    """Home Assistant's shared Modbus connection, as the coordinator sees it.

    async_get_unit hands out one unit double per unit id; get_device builds
    `device` the first time (the readings device), then each of
    `extra_devices` in turn (the schema and settings of a split read plan);
    read_values polls through `read`.
    """

    def __init__(self) -> None:
        self.device: object = MagicMock()
        self.extra_devices: list[object] = []
        self.read = AsyncMock(return_value={})
        self.units: dict[int, MagicMock] = {}
        self.held: list[tuple[object, object, ModbusTcpParams, int]] = []
        self._built = False

    def get_unit(self, hass, entry, params, unit_id):
        self.held.append((hass, entry, params, unit_id))
        return self.units.setdefault(unit_id, MagicMock(unit_id=unit_id))

    def get_device(self, dev_type, unit):
        if not self._built:
            self._built = True
            return self.device
        return self.extra_devices.pop(0)

    async def read_values(self, device):
        return await self.read()


def _shared(test):
    @functools.wraps(test)
    async def wrapper(self, *mocks):
        link = _SharedConnection()
        with (
            patch(f"{_COORDINATOR}.async_get_unit", side_effect=link.get_unit),
            patch(f"{_COORDINATOR}.get_device", side_effect=link.get_device),
            patch(f"{_COORDINATOR}.read_values", side_effect=link.read_values),
        ):
            await test(self, link, *mocks)

    return wrapper


def _config():
    config = MagicMock()
    config.address = "10.2.1.60"
    config.port = 502
    config.dev_type = "balco260"
    config.name = "Test Device"
    return config


class TestPollingCoordinator(unittest.IsolatedAsyncioTestCase):
    @_shared
    async def test_unit_1_is_held_for_the_entry_on_the_devices_address(self, link):
        hass, entry = MagicMock(), MagicMock()

        PollingCoordinator(hass, entry, _config())

        self.assertEqual(
            link.held, [(hass, entry, ModbusTcpParams(host="10.2.1.60", port=502), 1)]
        )

    async def test_an_unknown_device_type_is_refused(self):
        config = _config()
        config.dev_type = "nope"
        with patch(f"{_COORDINATOR}.async_get_unit"), self.assertRaises(ValueError):
            PollingCoordinator(MagicMock(), MagicMock(), config)

    @_shared
    async def test_repeated_updates_reuse_the_same_client(self, link):
        link.read = AsyncMock(return_value={})
        coordinator = PollingCoordinator(MagicMock(), MagicMock(), _config())

        await coordinator._async_update_data()
        await coordinator._async_update_data()

        # A fresh connection on every poll is exactly the pattern that has
        # made the device's Modbus TCP stack unresponsive under load.
        self.assertEqual(len(link.held), 1)
        self.assertEqual(link.read.await_count, 2)

    @_shared
    async def test_async_update_data_maps_results_by_name(self, link):
        link.read = AsyncMock(return_value={"d_num_inverters": 1, "b_soc": 89})
        coordinator = PollingCoordinator(MagicMock(), MagicMock(), _config())

        result = await coordinator._async_update_data()

        self.assertEqual(result, {"d_num_inverters": 1, "b_soc": 89})

    @_shared
    async def test_async_update_data_with_no_fields_returns_empty_dict(self, link):
        link.read = AsyncMock(return_value={})
        coordinator = PollingCoordinator(MagicMock(), MagicMock(), _config())

        result = await coordinator._async_update_data()

        self.assertEqual(result, {})

    @_shared
    async def test_modbus_error_becomes_update_failed(self, link):
        # No values yet (the first refresh): nothing to ride out on, the
        # failure surfaces at once so setup fails properly.
        link.read = AsyncMock(
            side_effect=ModbusConnectionError("no route to host")
        )
        coordinator = PollingCoordinator(MagicMock(), MagicMock(), _config())

        with self.assertRaises(UpdateFailed) as raised:
            await coordinator._async_update_data()

        self.assertEqual(raised.exception.translation_domain, "bluetti_modbus")
        self.assertEqual(raised.exception.translation_key, "communication_error")
        self.assertEqual(
            raised.exception.translation_placeholders, {"error": "no route to host"}
        )

    @_shared
    async def test_a_failed_poll_keeps_the_last_values(self, link):
        # A Balco 260 fails about one poll an hour even after the library's
        # retries, and the next poll recovers: the entities keep their last
        # values instead of going unavailable for a cycle.
        link.read = AsyncMock(
            side_effect=ModbusConnectionError("Connection lost before response was received.")
        )
        coordinator = PollingCoordinator(MagicMock(), MagicMock(), _config())
        coordinator.data = {"b_soc": 89}

        result = await coordinator._async_update_data()

        self.assertEqual(result, {"b_soc": 89})

    @_shared
    async def test_more_failed_polls_than_tolerated_become_update_failed(self, link):
        link.read = AsyncMock(
            side_effect=ModbusConnectionError("Connection lost before response was received.")
        )
        coordinator = PollingCoordinator(MagicMock(), MagicMock(), _config())
        coordinator.data = {"b_soc": 89}

        for _ in range(POLL_FAILURES_TOLERATED):
            self.assertEqual(await coordinator._async_update_data(), {"b_soc": 89})
        with self.assertRaises(UpdateFailed):
            await coordinator._async_update_data()

    @_shared
    async def test_a_successful_poll_resets_the_tolerance(self, link):
        lost = ModbusConnectionError("Connection lost before response was received.")
        n = POLL_FAILURES_TOLERATED
        link.read = AsyncMock(
            side_effect=[lost] * n + [{"b_soc": 90}] + [lost] * (n + 1)
        )
        coordinator = PollingCoordinator(MagicMock(), MagicMock(), _config())
        coordinator.data = {"b_soc": 89}

        for _ in range(n):
            await coordinator._async_update_data()
        self.assertEqual(await coordinator._async_update_data(), {"b_soc": 90})
        coordinator.data = {"b_soc": 90}
        # The full tolerance is available again before the next one raises.
        for _ in range(n):
            await coordinator._async_update_data()
        with self.assertRaises(UpdateFailed):
            await coordinator._async_update_data()

    @_shared
    async def test_device_property_returns_the_clients_device(self, link):
        coordinator = PollingCoordinator(MagicMock(), MagicMock(), _config())

        self.assertIs(coordinator.device, link.device)

    @_shared
    async def test_async_write_calls_device_write(self, link):
        link.device.write = AsyncMock()
        coordinator = PollingCoordinator(MagicMock(), MagicMock(), _config())

        await coordinator.async_write("b_soc_low", 42)

        link.device.write.assert_awaited_once_with("b_soc_low", 42)

    @_shared
    async def test_async_read_registers_reads_through_the_device(self, link):
        link.device.read_registers = AsyncMock(return_value=[15, 95])
        coordinator = PollingCoordinator(MagicMock(), MagicMock(), _config())

        self.assertEqual(await coordinator.async_read_registers(57016, 2), [15, 95])
        link.device.read_registers.assert_awaited_once_with(57016, 2)

    @_shared
    async def test_read_registers_waits_for_an_in_flight_poll_to_finish(self, link):
        read_started = asyncio.Event()
        release_read = asyncio.Event()

        async def slow_read():
            read_started.set()
            await release_read.wait()
            return {}

        link.read = slow_read
        link.device.read_registers = AsyncMock(return_value=[1])
        coordinator = PollingCoordinator(MagicMock(), MagicMock(), _config())

        update_task = asyncio.ensure_future(coordinator._async_update_data())
        await read_started.wait()
        read_task = asyncio.ensure_future(coordinator.async_read_registers(57001, 1))
        await asyncio.sleep(0)
        self.assertFalse(link.device.read_registers.called)

        release_read.set()
        await update_task
        self.assertEqual(await read_task, [1])

    @_shared
    async def test_write_waits_for_an_in_flight_poll_to_finish(self, link):
        # Confirmed on real hardware: a write landing while the periodic
        # poll is mid-flight can come back as ModbusProtocolError("Expected
        # response to match request") - not because the device rejects the
        # write (the official BLUETTI app shows the new value took effect
        # regardless), but because this device's Modbus TCP stack is
        # fragile under overlapping requests on the same connection.
        # Serializing every read and write through the same lock means the
        # device only ever sees one request in flight at a time.
        read_started = asyncio.Event()
        release_read = asyncio.Event()

        async def slow_read():
            read_started.set()
            await release_read.wait()
            return {}

        link.read = slow_read
        link.device.write = AsyncMock()
        coordinator = PollingCoordinator(MagicMock(), MagicMock(), _config())

        update_task = asyncio.ensure_future(coordinator._async_update_data())
        await read_started.wait()

        write_task = asyncio.ensure_future(coordinator.async_write("ac_o_switch", 1))
        await asyncio.sleep(0)
        self.assertFalse(link.device.write.called)

        release_read.set()
        await update_task
        await write_task

        link.device.write.assert_awaited_once_with("ac_o_switch", 1)


class TestWriteToAnUnavailableUnit(unittest.IsolatedAsyncioTestCase):
    @_shared
    async def test_a_write_after_a_failed_poll_is_refused(self, link):
        link.device.write = AsyncMock()
        coordinator = PollingCoordinator(MagicMock(), MagicMock(title="Balco 260"), _config())
        coordinator.last_update_success = False

        with self.assertRaises(HomeAssistantError) as raised:
            await coordinator.async_write("ac_o_switch", 1)

        self.assertEqual(raised.exception.translation_key, "device_unavailable")
        self.assertEqual(raised.exception.translation_placeholders, {"device": "Balco 260"})
        link.device.write.assert_not_awaited()

    @_shared
    async def test_a_write_waiting_for_a_poll_that_finds_another_unit_is_refused(self, link):
        read_started = asyncio.Event()
        release_read = asyncio.Event()

        async def slow_read():
            read_started.set()
            await release_read.wait()
            return {"d_serial": 9999999999999}

        link.read = slow_read
        link.device.write = AsyncMock()
        entry = MagicMock(unique_id="1234567890123", title="Balco 260")
        coordinator = PollingCoordinator(MagicMock(), entry, _config())
        coordinator.data = {"d_serial": 1234567890123}
        # Its "Error fetching" line needs a running Home Assistant to format.
        coordinator.logger = MagicMock()

        refresh = asyncio.ensure_future(coordinator.async_refresh())
        await read_started.wait()
        write = asyncio.ensure_future(coordinator.async_write("ac_o_switch", 1))
        await asyncio.sleep(0)
        release_read.set()
        await refresh

        with self.assertRaises(HomeAssistantError):
            await write
        self.assertFalse(coordinator.last_update_success)
        link.device.write.assert_not_awaited()


_EMPTY_WINDOW = {"b_ver_1": "0.00", "b_v": 0.0, "b_soc": 0, "b_soh": 0, "b_soc_total": 98}
_FILLED_WINDOW = {"b_ver_1": "1035.04", "b_v": 53.6, "b_soc": 99, "b_soh": 86, "b_soc_total": 99}


class TestSameDevice(unittest.IsolatedAsyncioTestCase):
    @_shared
    async def test_another_serial_at_the_address_fails_the_poll(self, link):
        # Not ridden out on the last values: those belong to the right unit,
        # and every poll checks again.
        link.read = AsyncMock(return_value={"d_serial": 9999999999999, "b_soc": 40})
        entry = MagicMock(unique_id="1234567890123")
        coordinator = PollingCoordinator(MagicMock(), entry, _config())
        coordinator.data = {"d_serial": 1234567890123, "b_soc": 89}

        with self.assertRaises(UpdateFailed) as raised:
            await coordinator._async_update_data()

        self.assertEqual(raised.exception.translation_key, "wrong_device")
        self.assertEqual(raised.exception.translation_placeholders, {"address": "10.2.1.60"})

    @_shared
    async def test_the_entrys_own_serial_passes(self, link):
        link.read = AsyncMock(return_value={"d_serial": 1234567890123, "b_soc": 40})
        coordinator = PollingCoordinator(
            MagicMock(), MagicMock(unique_id="1234567890123"), _config()
        )

        result = await coordinator._async_update_data()

        self.assertEqual(result["b_soc"], 40)

    @_shared
    async def test_an_entry_keyed_on_its_address_is_not_checked(self, link):
        # Set up before serials, or a unit without one: nothing to compare.
        link.read = AsyncMock(return_value={"d_serial": 9999999999999})
        coordinator = PollingCoordinator(MagicMock(), MagicMock(unique_id="10.2.1.60"), _config())

        result = await coordinator._async_update_data()

        self.assertEqual(result["d_serial"], 9999999999999)

    @_shared
    async def test_a_serial_read_as_zero_is_not_compared(self, link):
        # An empty answer says nothing about which unit replied: no failed
        # poll for it.
        coordinator = PollingCoordinator(
            MagicMock(), MagicMock(unique_id="1234567890123"), _config()
        )
        for blank in (0, ""):
            with self.subTest(blank=blank):
                link.read = AsyncMock(return_value={"d_serial": blank, "b_soc": 40})

                result = await coordinator._async_update_data()

                self.assertEqual(result["b_soc"], 40)

    @_shared
    async def test_a_poll_without_a_serial_is_not_checked(self, link):
        # The S Meter serves no serial number over Modbus.
        link.read = AsyncMock(return_value={"b_soc": 40})
        coordinator = PollingCoordinator(
            MagicMock(), MagicMock(unique_id="1234567890123"), _config()
        )

        result = await coordinator._async_update_data()

        self.assertEqual(result, {"b_soc": 40})


class TestEmptyPackWindow(unittest.IsolatedAsyncioTestCase):
    """An AC240's pack block reads all zeros until the BLUETTI app opens it."""

    async def _poll(self, link, dev_type, values):
        link.read = AsyncMock(return_value=dict(values))
        config = _config()
        config.dev_type = dev_type
        return await PollingCoordinator(MagicMock(), MagicMock(), config)._async_update_data()

    @_shared
    async def test_an_empty_window_is_no_reading(self, link):
        result = await self._poll(link, "ac240", _EMPTY_WINDOW)

        self.assertEqual(
            result,
            {"b_ver_1": None, "b_v": None, "b_soc": None, "b_soh": None, "b_soc_total": 98},
        )

    @_shared
    async def test_a_filled_window_is_kept(self, link):
        result = await self._poll(link, "ac240", _FILLED_WINDOW)

        self.assertEqual(result, _FILLED_WINDOW)

    @_shared
    async def test_other_devices_keep_their_zeros(self, link):
        result = await self._poll(link, "ep2000", _EMPTY_WINDOW)

        self.assertEqual(result, _EMPTY_WINDOW)


class TestReadingsAndSettingsSplit(unittest.IsolatedAsyncioTestCase):
    """The data area every cycle, the settings block on its own slower one."""

    def _coordinator(self, link):
        # The real Balco 260 profile as the readings device, so the split runs
        # on genuine addresses; the two components it builds are doubles, so
        # nothing here can reach for a connection.
        device = Balco260(None)
        link.device = device
        link.read = AsyncMock(return_value={"b_soc_total": 80})
        schema = MagicMock()
        schema.write = AsyncMock()
        settings = MagicMock()
        settings.async_update_with_retry = AsyncMock()
        settings.values = {"ac_o_switch": 1}
        settings.get_field.side_effect = lambda name: (
            MagicMock() if name == "ac_o_switch" else None
        )
        link.extra_devices = [schema, settings]
        coordinator = PollingCoordinator(MagicMock(), MagicMock(), _config())
        return coordinator, device, schema, settings

    def test_the_intervals_are_fifteen_and_sixty_seconds(self):
        self.assertEqual(READINGS_SCAN_INTERVAL.total_seconds(), 15)
        self.assertEqual(SETTINGS_SCAN_INTERVAL.total_seconds(), 60)

    def test_reading_faster_keeps_the_ninety_second_grace_period(self):
        # The tolerance is a time budget, not a poll count: stale values are
        # kept for 90 s before entities go unavailable, as at 30 s with two
        # tolerated failures. Halving the interval must not halve that.
        grace = (POLL_FAILURES_TOLERATED + 1) * READINGS_SCAN_INTERVAL.total_seconds()
        self.assertEqual(grace, 90)

    @_shared
    async def test_the_settings_block_leaves_the_every_cycle_read(self, link):
        coordinator, device, schema, settings = self._coordinator(link)

        self.assertEqual(coordinator.update_interval, READINGS_SCAN_INTERVAL)
        # What every cycle reads: no field from 57001 up is left in it.
        polled = [device.get_field(n) for n in device.field_names()]
        self.assertTrue(polled)
        self.assertTrue(all(f.address < SETTINGS_FIRST_ADDRESS for f in polled))
        # The settings component gets exactly those fields, and the platforms
        # keep a whole profile to build their entities from.
        kept = settings.restrict_fields.call_args.args[0]
        self.assertIn("ac_o_switch", kept)
        self.assertIs(coordinator.device, schema)
        schema.restrict_fields.assert_not_called()

    @_shared
    async def test_the_first_poll_reads_both_and_merges_them(self, link):
        coordinator, _device, _schema, settings = self._coordinator(link)

        result = await coordinator._async_update_data()

        self.assertEqual(result, {"ac_o_switch": 1, "b_soc_total": 80})
        settings.async_update_with_retry.assert_awaited_once()

    @patch("custom_components.bluetti_modbus.coordinator.time.monotonic")
    @_shared
    async def test_settings_are_read_once_a_minute_and_kept_in_between(
        self, link, monotonic
    ):
        coordinator, _device, _schema, settings = self._coordinator(link)

        monotonic.return_value = 1000.0
        await coordinator._async_update_data()
        monotonic.return_value = 1015.0
        result = await coordinator._async_update_data()

        # Read once, and still in the snapshot fifteen seconds later.
        settings.async_update_with_retry.assert_awaited_once()
        self.assertEqual(result["ac_o_switch"], 1)

        monotonic.return_value = 1060.0
        await coordinator._async_update_data()
        self.assertEqual(settings.async_update_with_retry.await_count, 2)

    @_shared
    async def test_a_failed_settings_read_keeps_the_poll_and_the_last_values(
        self, link
    ):
        coordinator, _device, _schema, settings = self._coordinator(link)
        await coordinator._async_update_data()
        settings.async_update_with_retry.side_effect = ModbusConnectionError("dropped")
        coordinator._settings_due_at = 0.0

        result = await coordinator._async_update_data()

        self.assertEqual(result, {"ac_o_switch": 1, "b_soc_total": 80})
        # Still due, so the very next cycle tries again.
        self.assertEqual(coordinator._settings_due_at, 0.0)

    @patch("custom_components.bluetti_modbus.coordinator.time.monotonic")
    @_shared
    async def test_a_settings_write_brings_the_settings_read_forward(
        self, link, monotonic
    ):
        coordinator, _device, schema, settings = self._coordinator(link)
        monotonic.return_value = 1000.0
        await coordinator._async_update_data()

        await coordinator.async_write("ac_o_switch", 0)

        # Written through the whole profile, and confirmed on the first poll
        # once the device has settled rather than up to a minute later.
        schema.write.assert_awaited_once_with("ac_o_switch", 0)
        settings.values = {"ac_o_switch": 0}
        monotonic.return_value = 1015.0
        result = await coordinator._async_update_data()
        self.assertEqual(settings.async_update_with_retry.await_count, 2)
        self.assertEqual(result["ac_o_switch"], 0)

    @patch("custom_components.bluetti_modbus.coordinator.time.monotonic")
    @_shared
    async def test_a_poll_right_after_a_write_keeps_the_written_value(
        self, link, monotonic
    ):
        # The device serves the old value for a moment after a write. A poll
        # landing in that moment must neither read the settings - it would
        # read the old value and keep it for a minute - nor merge the old
        # snapshot back in: the switch would snap back under the owner's hand.
        coordinator, _device, _schema, settings = self._coordinator(link)
        monotonic.return_value = 1000.0
        await coordinator._async_update_data()

        await coordinator.async_write("ac_o_switch", 0)
        monotonic.return_value = 1001.0
        result = await coordinator._async_update_data()

        settings.async_update_with_retry.assert_awaited_once()
        self.assertEqual(result["ac_o_switch"], 0)

    @_shared
    async def test_a_data_area_write_leaves_the_settings_schedule_alone(
        self, link
    ):
        coordinator, _device, _schema, _settings = self._coordinator(link)
        await coordinator._async_update_data()
        due = coordinator._settings_due_at

        await coordinator.async_write("b_soc_total", 50)

        self.assertEqual(coordinator._settings_due_at, due)

    @_shared
    async def test_a_profile_without_settings_is_not_split(self, link):
        # An S Meter declares nothing from 57001 up: nothing to split, and the
        # readings device stays the schema exactly as before.
        link.device = SMeter(None)
        link.read = AsyncMock(return_value={})

        coordinator = PollingCoordinator(MagicMock(), MagicMock(), _config())

        self.assertEqual(link.extra_devices, [])
        self.assertIs(coordinator.device, link.device)
        self.assertEqual(await coordinator._async_update_data(), {})


def _refused(code: int) -> ModbusExceptionError:
    return ModbusExceptionError.from_code(code, f"returned Modbus exception code {code}")


def _record(address, count, result, attempts, errors=()):
    return {
        "address": address,
        "count": count,
        "result": result,
        "attempts": attempts,
        "errors": list(errors),
    }


@patch(f"{_COORDINATOR}.RAW_READ_RETRY_DELAY", 0)
class TestReadRawRegisters(unittest.IsolatedAsyncioTestCase):
    """The undecoded register words behind a diagnostics dump - see
    PollingCoordinator.async_read_raw_registers()."""

    def _device(self, link, *replies):
        link.device.poll_blocks = MagicMock(return_value=((50001, 2), (57009, 2)))
        read = AsyncMock(side_effect=list(replies))
        link.device.modbus_unit.read_holding_registers = read
        return read

    @_shared
    async def test_reads_each_poll_block_on_its_own(self, link):
        read = self._device(link, [1, 432], [0, 1])
        coordinator = PollingCoordinator(MagicMock(), MagicMock(), _config())

        raw, report = await coordinator.async_read_raw_registers()

        self.assertEqual(raw, {"device": {"holding": {50001: 1, 50002: 432, 57009: 0, 57010: 1}}})
        self.assertEqual(
            report,
            {"device": [_record(50001, 2, "ok", 1), _record(57009, 2, "ok", 1)]},
        )
        self.assertEqual(
            [c.args for c in read.await_args_list], [(50001, 2), (57009, 2)]
        )

    @_shared
    async def test_a_block_refused_with_code_4_5_or_6_is_tried_again(self, link):
        self._device(link)
        coordinator = PollingCoordinator(MagicMock(), MagicMock(), _config())
        for code in (4, 5, 6):
            with self.subTest(code=code):
                self._device(link, [1, 2], _refused(code), [0, 1])

                raw, report = await coordinator.async_read_raw_registers()

                self.assertEqual(raw["device"]["holding"][57010], 1)
                record = report["device"][1]
                self.assertEqual((record["result"], record["attempts"]), ("ok", 2))
                self.assertEqual(len(record["errors"]), 1)

    @_shared
    async def test_a_block_still_refused_keeps_the_others(self, link):
        self._device(link, [1, 2], _refused(4), _refused(4), _refused(4))
        coordinator = PollingCoordinator(MagicMock(), MagicMock(), _config())

        raw, report = await coordinator.async_read_raw_registers()

        self.assertEqual(raw, {"device": {"holding": {50001: 1, 50002: 2}}})
        record = report["device"][1]
        self.assertEqual((record["result"], record["attempts"]), ("refused", 3))
        self.assertEqual(len(record["errors"]), 3)

    @_shared
    async def test_another_code_is_not_tried_again(self, link):
        read = self._device(link, _refused(2), [0, 1])
        coordinator = PollingCoordinator(MagicMock(), MagicMock(), _config())

        raw, report = await coordinator.async_read_raw_registers()

        self.assertEqual(raw, {"device": {"holding": {57009: 0, 57010: 1}}})
        self.assertEqual(report["device"][0]["result"], "refused")
        self.assertEqual(report["device"][0]["attempts"], 1)
        self.assertEqual(read.await_count, 2)

    @patch(f"{_COORDINATOR}.aggregate_pack_summary_component")
    @_shared
    async def test_a_lost_link_ends_the_dump(self, link, aggregate_fn):
        link.device = MagicMock(spec=Balco260)
        read = self._device(link, ModbusTimeoutError("no reply"))
        link.read = AsyncMock(return_value={})
        aggregate = aggregate_fn.return_value
        aggregate.async_update_with_retry = AsyncMock()
        aggregate.values = {}
        aggregate.poll_blocks = MagicMock(return_value=((51001, 8),))
        aggregate.modbus_unit.read_holding_registers = AsyncMock()
        coordinator = PollingCoordinator(MagicMock(), MagicMock(), _config())
        await coordinator._async_update_data()

        raw, report = await coordinator.async_read_raw_registers()

        self.assertEqual(
            raw,
            {"device": {"holding": {}}, "aggregate_pack_summary": {"holding": {}}},
        )
        self.assertEqual(
            report,
            {
                "device": [
                    _record(50001, 2, "no reply", 1, ["ModbusTimeoutError: no reply"]),
                    _record(57009, 2, "not read", 0),
                ],
                "aggregate_pack_summary": [_record(51001, 8, "not read", 0)],
            },
        )
        self.assertEqual(read.await_count, 1)
        aggregate.modbus_unit.read_holding_registers.assert_not_awaited()

    @patch(f"{_COORDINATOR}.aggregate_pack_summary_component")
    @_shared
    async def test_includes_the_aggregate_summary_once_a_poll_has_built_it(
        self, link, aggregate_fn
    ):
        link.device = MagicMock(spec=Balco260)
        self._device(link, [1, 2], [0, 1], [1, 2], [0, 1])
        link.read = AsyncMock(return_value={})
        aggregate = aggregate_fn.return_value
        aggregate.async_update_with_retry = AsyncMock()
        aggregate.values = {}
        aggregate.poll_blocks = MagicMock(return_value=((51001, 1),))
        aggregate.modbus_unit.read_holding_registers = AsyncMock(return_value=[4])
        coordinator = PollingCoordinator(MagicMock(), MagicMock(), _config())

        # Before any poll the aggregate component doesn't exist yet - the
        # raw dump only covers the main device.
        raw, report = await coordinator.async_read_raw_registers()
        self.assertEqual(list(raw), ["device"])
        self.assertEqual(list(report), ["device"])

        await coordinator._async_update_data()

        raw, report = await coordinator.async_read_raw_registers()
        self.assertEqual(raw["aggregate_pack_summary"], {"holding": {51001: 4}})
        self.assertEqual(report["aggregate_pack_summary"], [_record(51001, 1, "ok", 1)])

    @_shared
    async def test_waits_for_an_in_flight_poll_to_finish(self, link):
        # Same reason as async_write: this device's Modbus TCP stack is
        # fragile under overlapping requests on one connection, so a
        # diagnostics read must queue behind the poll, not race it.
        read_started = asyncio.Event()
        release_read = asyncio.Event()

        async def slow_read():
            read_started.set()
            await release_read.wait()
            return {}

        link.read = slow_read
        raw_read = self._device(link, [1, 2], [0, 1])
        coordinator = PollingCoordinator(MagicMock(), MagicMock(), _config())

        update_task = asyncio.ensure_future(coordinator._async_update_data())
        await read_started.wait()

        raw_task = asyncio.ensure_future(coordinator.async_read_raw_registers())
        await asyncio.sleep(0)
        self.assertFalse(raw_read.called)

        release_read.set()
        await update_task
        await raw_task

        self.assertEqual(raw_read.await_count, 2)


class TestAggregatePackSummary(unittest.IsolatedAsyncioTestCase):
    """The "Pack Summary" block (51001-51008) - only reports correctly at a
    different Modbus slave address (250) than the main device's own, see
    coordinator.py and bluetti_modbus_lib.aggregate_pack_summary()."""

    @patch("custom_components.bluetti_modbus.coordinator.INDIVIDUAL_BC260_PACKS_CONFIRMED", False)
    @patch("custom_components.bluetti_modbus.coordinator.aggregate_pack_summary_component")
    @_shared
    async def test_aggregate_summary_is_read_and_merged_into_result(
        self, link, aggregate_fn
    ):
        # Gate patched off so this stays about the aggregate summary alone
        # (with 4 packs reported, the per-pack reads would otherwise run).
        link.device = MagicMock(spec=Balco260)
        # The main read's own (wrong, slave-1) value - overwritten below by
        # the aggregate summary's (correct, slave-250) value.
        link.read = AsyncMock(
            return_value={"d_num_battery_packs": 0}
        )
        summary = MagicMock()
        summary.async_update_with_retry = AsyncMock()
        summary.values = {"d_num_battery_packs": 4, "b_soc_total": 100}
        aggregate_fn.return_value = summary
        coordinator = PollingCoordinator(MagicMock(), MagicMock(), _config())

        result = await coordinator._async_update_data()

        aggregate_fn.assert_called_once_with(link.units[250])
        summary.async_update_with_retry.assert_awaited_once()
        self.assertEqual(result["d_num_battery_packs"], 4)
        self.assertEqual(result["b_soc_total"], 100)

    @patch("custom_components.bluetti_modbus.coordinator.aggregate_pack_summary_component")
    @_shared
    async def test_reuses_the_same_aggregate_component_across_polls(
        self, link, aggregate_fn
    ):
        link.device = MagicMock(spec=Balco260)
        link.read = AsyncMock(return_value={})
        summary = MagicMock()
        summary.async_update_with_retry = AsyncMock()
        summary.values = {}
        aggregate_fn.return_value = summary
        coordinator = PollingCoordinator(MagicMock(), MagicMock(), _config())

        await coordinator._async_update_data()
        await coordinator._async_update_data()

        aggregate_fn.assert_called_once_with(link.units[250])
        self.assertEqual(summary.async_update_with_retry.await_count, 2)

    @patch("custom_components.bluetti_modbus.coordinator.aggregate_pack_summary_component")
    @_shared
    async def test_skips_aggregate_summary_for_non_balco260_devices(
        self, link, aggregate_fn
    ):
        # EP2000/S Meter's battery-pack behavior is unconfirmed on real
        # hardware - this integration's scope is Balco260 only.
        link.device = MagicMock(spec=SMeter)
        link.read = AsyncMock(return_value={})
        coordinator = PollingCoordinator(MagicMock(), MagicMock(), _config())

        await coordinator._async_update_data()

        aggregate_fn.assert_not_called()

    @patch("custom_components.bluetti_modbus.coordinator.aggregate_pack_summary_component")
    @_shared
    async def test_skips_aggregate_summary_for_ac500(self, link, aggregate_fn):
        # AC500's own d_num_battery_packs means "device maximum," not
        # Balco260's confirmed "actual installed count" (real-hardware
        # testing) - aggregate_pack_summary() stays Balco260-only for now.
        link.device = MagicMock(spec=AC500)
        link.read = AsyncMock(return_value={})
        coordinator = PollingCoordinator(MagicMock(), MagicMock(), _config())

        await coordinator._async_update_data()

        aggregate_fn.assert_not_called()


class TestBatteryPacks(unittest.IsolatedAsyncioTestCase):
    """Individual BC260 packs beyond the first - see coordinator.py and
    const.INDIVIDUAL_BC260_PACKS_CONFIRMED's own comment for the hardware
    this was confirmed on."""

    def _mock_aggregate(self, aggregate_fn, num_packs: int) -> None:
        summary = MagicMock()
        summary.async_update_with_retry = AsyncMock()
        summary.values = {"d_num_battery_packs": num_packs}
        aggregate_fn.return_value = summary

    @patch("custom_components.bluetti_modbus.coordinator.INDIVIDUAL_BC260_PACKS_CONFIRMED", False)
    @patch("custom_components.bluetti_modbus.coordinator.aggregate_pack_summary_component")
    @patch("custom_components.bluetti_modbus.coordinator.battery_pack_component")
    @_shared
    async def test_the_gate_still_works_when_off(
        self, link, battery_pack_fn, aggregate_fn
    ):
        # INDIVIDUAL_BC260_PACKS_CONFIRMED is True by default now (#55) -
        # proven by patching it back to False.
        link.device = MagicMock(spec=Balco260)
        link.read = AsyncMock(return_value={})
        self._mock_aggregate(aggregate_fn, 4)
        coordinator = PollingCoordinator(MagicMock(), MagicMock(), _config())

        result = await coordinator._async_update_data()

        battery_pack_fn.assert_not_called()
        self.assertEqual(result["d_num_battery_packs"], 4)

    @patch("custom_components.bluetti_modbus.coordinator.aggregate_pack_summary_component")
    @patch("custom_components.bluetti_modbus.coordinator.battery_pack_component")
    @_shared
    async def test_a_pack_that_is_not_reporting_publishes_nothing(
        self, link, battery_pack_fn, aggregate_fn
    ):
        # Real hardware (2026-09-18, three packs): slot 41 answered its
        # serial number and zeros for everything else - a pack asleep or
        # off. Its values are not published, so its entities go unavailable
        # instead of showing 0 %, 0 V (and 3000 A for b_c's raw 0).
        link.device = MagicMock(spec=Balco260)
        link.read = AsyncMock(return_value={})
        self._mock_aggregate(aggregate_fn, 3)
        silent = MagicMock()
        silent.async_update_with_retry = AsyncMock()
        silent.values = {"b_type": "", "b_serial": 2615112301352, "b_v": 0.0, "b_c": 3000.0, "b_soc": 0}
        live = MagicMock()
        live.async_update_with_retry = AsyncMock()
        live.values = {"b_type": "BC260", "b_serial": 2610110280905, "b_v": 27.2, "b_soc": 85}
        battery_pack_fn.side_effect = [silent, live]
        coordinator = PollingCoordinator(MagicMock(), MagicMock(), _config())

        result = await coordinator._async_update_data()

        self.assertNotIn("pack_2_b_soc", result)
        self.assertNotIn("pack_2_b_serial", result)
        self.assertEqual(result["pack_3_b_soc"], 85)
        self.assertEqual(result["pack_3_b_type"], "BC260")

    @patch("custom_components.bluetti_modbus.coordinator.INDIVIDUAL_BC260_PACKS_CONFIRMED", True)
    @patch("custom_components.bluetti_modbus.coordinator.aggregate_pack_summary_component")
    @patch("custom_components.bluetti_modbus.coordinator.battery_pack_component")
    @_shared
    async def test_reads_battery_packs_when_multiple_are_present(
        self, link, battery_pack_fn, aggregate_fn
    ):
        link.device = MagicMock(spec=Balco260)
        link.read = AsyncMock(return_value={})
        self._mock_aggregate(aggregate_fn, 2)
        pack2 = MagicMock()
        pack2.async_update_with_retry = AsyncMock()
        pack2.values = {"b_type": "BC260", "b_v": 27.2, "b_soc": 77}
        battery_pack_fn.return_value = pack2
        coordinator = PollingCoordinator(MagicMock(), MagicMock(), _config())

        result = await coordinator._async_update_data()

        # Pack 2 is the first expansion pack, at slave 41 (pack_slave_id()).
        battery_pack_fn.assert_called_once_with(link.units[41])
        pack2.async_update_with_retry.assert_awaited_once()
        self.assertEqual(result["pack_2_b_soc"], 77)
        self.assertNotIn("pack_1_b_soc", result)  # same slave as the main unit

    @patch("custom_components.bluetti_modbus.coordinator.INDIVIDUAL_BC260_PACKS_CONFIRMED", True)
    @patch("custom_components.bluetti_modbus.coordinator.aggregate_pack_summary_component")
    @patch("custom_components.bluetti_modbus.coordinator.battery_pack_component")
    @_shared
    async def test_reads_every_pack_from_2_to_num_packs(
        self, link, battery_pack_fn, aggregate_fn
    ):
        link.device = MagicMock(spec=Balco260)
        link.read = AsyncMock(return_value={})
        self._mock_aggregate(aggregate_fn, 3)
        pack = MagicMock()
        pack.async_update_with_retry = AsyncMock()
        pack.values = {"b_type": "BC260", "b_v": 27.0, "b_soc": 50}
        battery_pack_fn.return_value = pack
        coordinator = PollingCoordinator(MagicMock(), MagicMock(), _config())

        await coordinator._async_update_data()

        self.assertEqual(
            [c.args[0].unit_id for c in battery_pack_fn.call_args_list],
            [41, 42],
        )

    @patch("custom_components.bluetti_modbus.coordinator.INDIVIDUAL_BC260_PACKS_CONFIRMED", True)
    @patch("custom_components.bluetti_modbus.coordinator.aggregate_pack_summary_component")
    @patch("custom_components.bluetti_modbus.coordinator.battery_pack_component")
    @_shared
    async def test_caps_at_max_battery_packs(self, link, battery_pack_fn, aggregate_fn):
        # d_num_battery_packs reporting more than BLUETTI's own confirmed
        # maximum (5) must not be trusted past that cap.
        link.device = MagicMock(spec=Balco260)
        link.read = AsyncMock(return_value={})
        self._mock_aggregate(aggregate_fn, 16)
        pack = MagicMock()
        pack.async_update_with_retry = AsyncMock()
        pack.values = {}
        battery_pack_fn.return_value = pack
        coordinator = PollingCoordinator(MagicMock(), MagicMock(), _config())

        await coordinator._async_update_data()

        self.assertEqual(
            [c.args[0].unit_id for c in battery_pack_fn.call_args_list],
            [41, 42, 43, 44],
        )

    @patch("custom_components.bluetti_modbus.coordinator.INDIVIDUAL_BC260_PACKS_CONFIRMED", True)
    @patch("custom_components.bluetti_modbus.coordinator.aggregate_pack_summary_component")
    @patch("custom_components.bluetti_modbus.coordinator.battery_pack_component")
    @_shared
    async def test_reuses_the_same_pack_component_across_polls(
        self, link, battery_pack_fn, aggregate_fn
    ):
        link.device = MagicMock(spec=Balco260)
        link.read = AsyncMock(return_value={})
        self._mock_aggregate(aggregate_fn, 2)
        pack = MagicMock()
        pack.async_update_with_retry = AsyncMock()
        pack.values = {"b_type": "BC260", "b_v": 27.0, "b_soc": 50}
        battery_pack_fn.return_value = pack
        coordinator = PollingCoordinator(MagicMock(), MagicMock(), _config())

        await coordinator._async_update_data()
        await coordinator._async_update_data()

        # Pack 2 is the first expansion pack, at slave 41 (pack_slave_id()).
        battery_pack_fn.assert_called_once_with(link.units[41])
        self.assertEqual(pack.async_update_with_retry.await_count, 2)

    @patch("custom_components.bluetti_modbus.coordinator.INDIVIDUAL_BC260_PACKS_CONFIRMED", True)
    @patch("custom_components.bluetti_modbus.coordinator.aggregate_pack_summary_component")
    @patch("custom_components.bluetti_modbus.coordinator.battery_pack_component")
    @_shared
    async def test_skips_packs_for_a_single_installed_pack(
        self, link, battery_pack_fn, aggregate_fn
    ):
        link.device = MagicMock(spec=Balco260)
        link.read = AsyncMock(return_value={})
        self._mock_aggregate(aggregate_fn, 1)
        coordinator = PollingCoordinator(MagicMock(), MagicMock(), _config())

        result = await coordinator._async_update_data()

        battery_pack_fn.assert_not_called()
        self.assertEqual(result, {"d_num_battery_packs": 1})

    @patch("custom_components.bluetti_modbus.coordinator.INDIVIDUAL_BC260_PACKS_CONFIRMED", True)
    @patch("custom_components.bluetti_modbus.coordinator.aggregate_pack_summary_component")
    @patch("custom_components.bluetti_modbus.coordinator.battery_pack_component")
    @_shared
    async def test_skips_packs_for_zero_installed_packs(
        self, link, battery_pack_fn, aggregate_fn
    ):
        link.device = MagicMock(spec=Balco260)
        link.read = AsyncMock(return_value={})
        self._mock_aggregate(aggregate_fn, 0)
        coordinator = PollingCoordinator(MagicMock(), MagicMock(), _config())

        result = await coordinator._async_update_data()

        battery_pack_fn.assert_not_called()
        self.assertEqual(result, {"d_num_battery_packs": 0})

    @patch("custom_components.bluetti_modbus.coordinator.INDIVIDUAL_BC260_PACKS_CONFIRMED", True)
    @patch("custom_components.bluetti_modbus.coordinator.aggregate_pack_summary_component")
    @patch("custom_components.bluetti_modbus.coordinator.battery_pack_component")
    @_shared
    async def test_skips_packs_when_d_num_battery_packs_is_missing(
        self, link, battery_pack_fn, aggregate_fn
    ):
        link.device = MagicMock(spec=Balco260)
        link.read = AsyncMock(return_value={})
        summary = MagicMock()
        summary.async_update_with_retry = AsyncMock()
        summary.values = {}
        aggregate_fn.return_value = summary
        coordinator = PollingCoordinator(MagicMock(), MagicMock(), _config())

        result = await coordinator._async_update_data()

        battery_pack_fn.assert_not_called()
        self.assertEqual(result, {})

    @patch("custom_components.bluetti_modbus.coordinator.INDIVIDUAL_BC260_PACKS_CONFIRMED", True)
    @patch("custom_components.bluetti_modbus.coordinator.aggregate_pack_summary_component")
    @patch("custom_components.bluetti_modbus.coordinator.battery_pack_component")
    @_shared
    async def test_skips_packs_for_non_balco260_devices(
        self, link, battery_pack_fn, aggregate_fn
    ):
        # EP2000's battery-pack behavior is unconfirmed on real hardware -
        # this integration's scope is Balco260 only for this feature.
        link.device = MagicMock(spec=SMeter)
        link.read = AsyncMock(
            return_value={"d_num_battery_packs": 3}
        )
        coordinator = PollingCoordinator(MagicMock(), MagicMock(), _config())

        result = await coordinator._async_update_data()

        battery_pack_fn.assert_not_called()
        aggregate_fn.assert_not_called()
        self.assertEqual(result, {"d_num_battery_packs": 3})


class TestFridgePowerPacks(unittest.IsolatedAsyncioTestCase):
    """A FridgePower's built-in battery at 41 and BC200 packs at 42 and up
    (bluetti-registers#38)."""

    @staticmethod
    def _pack(values):
        pack = MagicMock()
        pack.async_update_with_retry = AsyncMock()
        pack.values = values
        return pack

    @patch(f"{_COORDINATOR}.fp_battery_pack_component")
    @_shared
    async def test_reads_the_built_in_battery_at_41_and_a_bc200_at_42(self, link, fp_pack_fn):
        link.device = MagicMock(spec=FP)
        link.read = AsyncMock(
            return_value={"d_num_battery_packs": 2, "b_type": "FP", "b_v": 19.63, "b_cycle_count": 0}
        )
        built_in = self._pack({"b_type": "FP", "b_v": 19.63, "b_cycle_count": 20, "b_i_e": 42680})
        bc200 = self._pack({"b_type": "BC200", "b_v": 19.6, "b_soc": 61, "b_cycle_count": 11})
        fp_pack_fn.side_effect = [built_in, bc200]
        coordinator = PollingCoordinator(MagicMock(), MagicMock(), _config())

        result = await coordinator._async_update_data()

        self.assertEqual(
            [c.args[0] for c in fp_pack_fn.call_args_list], [link.units[41], link.units[42]]
        )
        # Only 41 carries the built-in battery's cycles and energies.
        self.assertEqual(result["b_cycle_count"], 20)
        self.assertEqual(result["b_i_e"], 42680)
        self.assertNotIn("pack_1_b_type", result)
        self.assertEqual(result["pack_2_b_type"], "BC200")
        self.assertEqual(result["pack_2_b_soc"], 61)

    @patch(f"{_COORDINATOR}.fp_battery_pack_component")
    @_shared
    async def test_reuses_the_pack_components_across_polls(self, link, fp_pack_fn):
        link.device = MagicMock(spec=FP)
        link.read = AsyncMock(return_value={"d_num_battery_packs": 2})
        fp_pack_fn.side_effect = [
            self._pack({"b_type": "FP", "b_v": 19.6}),
            self._pack({"b_type": "BC200", "b_v": 19.6}),
        ]
        coordinator = PollingCoordinator(MagicMock(), MagicMock(), _config())

        await coordinator._async_update_data()
        await coordinator._async_update_data()

        self.assertEqual(fp_pack_fn.call_count, 2)

    @patch(f"{_COORDINATOR}.fp_battery_pack_component")
    @_shared
    async def test_an_empty_slot_publishes_nothing(self, link, fp_pack_fn):
        link.device = MagicMock(spec=FP)
        link.read = AsyncMock(return_value={"d_num_battery_packs": 2, "b_cycle_count": 0})
        fp_pack_fn.side_effect = [
            self._pack({"b_type": "", "b_v": 0.0, "b_cycle_count": 0}),
            self._pack({"b_type": "", "b_serial": 0, "b_v": 0.0}),
        ]
        coordinator = PollingCoordinator(MagicMock(), MagicMock(), _config())

        result = await coordinator._async_update_data()

        # The device's own 0 is not the built-in battery's count.
        self.assertEqual(result, {"d_num_battery_packs": 2, "b_cycle_count": None})

    @patch(f"{_COORDINATOR}.fp_battery_pack_component")
    @_shared
    async def test_a_failed_pack_read_keeps_the_poll(self, link, fp_pack_fn):
        link.device = MagicMock(spec=FP)
        link.read = AsyncMock(
            return_value={"d_num_battery_packs": 2, "b_soc": 51, "b_i_e": 0, "b_o_e": 0}
        )
        failing = self._pack({})
        failing.async_update_with_retry = AsyncMock(side_effect=ModbusConnectionError("timeout"))
        fp_pack_fn.side_effect = [failing, self._pack({"b_type": "BC200", "b_v": 19.6})]
        coordinator = PollingCoordinator(MagicMock(), MagicMock(), _config())

        result = await coordinator._async_update_data()

        self.assertEqual(result["b_soc"], 51)
        # Unknown, not 0: a 0 would read as a reset of the energy meters.
        self.assertIsNone(result["b_i_e"])
        self.assertIsNone(result["b_o_e"])
        self.assertEqual(result["pack_2_b_type"], "BC200")

    @patch(f"{_COORDINATOR}.fp_battery_pack_component")
    @_shared
    async def test_without_a_pack_count_only_the_built_in_battery_is_read(
        self, link, fp_pack_fn
    ):
        link.device = MagicMock(spec=FP)
        link.read = AsyncMock(return_value={})
        fp_pack_fn.return_value = self._pack({"b_type": "FP", "b_v": 19.6})
        coordinator = PollingCoordinator(MagicMock(), MagicMock(), _config())

        await coordinator._async_update_data()

        fp_pack_fn.assert_called_once_with(link.units[41])


class TestHomeAssistantsSharedConnection(unittest.IsolatedAsyncioTestCase):
    """Against Home Assistant's own async_get_unit, not a double: the units
    this entry holds are what Settings -> Connectivity -> Modbus lists."""

    async def test_the_entry_is_listed_on_the_devices_connection_until_it_unloads(self):
        from homeassistant.components.modbus.connection import async_get_connection_info

        hass = MagicMock()
        hass.data = {}
        entry = MagicMock()
        entry.entry_id = "entry"
        on_unload = []
        entry.async_on_unload.side_effect = on_unload.append

        PollingCoordinator(hass, entry, _config())

        [info] = async_get_connection_info(hass)
        self.assertEqual(info.endpoint, ("tcp", "10.2.1.60", 502))
        self.assertEqual(info.units, {"entry": [1]})

        for release in on_unload:
            await release()
        self.assertEqual(async_get_connection_info(hass), [])

