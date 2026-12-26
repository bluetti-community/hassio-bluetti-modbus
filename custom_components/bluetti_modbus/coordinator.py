"""Coordinator for BLUETTI integration."""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import timedelta
from typing import Any

from homeassistant.components.modbus import async_get_unit
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from modbus_connection import ModbusTcpParams, ModbusUnit
from modbus_connection.exceptions import (
    AcknowledgeError,
    ModbusError,
    ModbusExceptionError,
    ServerDeviceBusyError,
    ServerDeviceFailureError,
)

from .const import DOMAIN, INDIVIDUAL_BC260_PACKS_CONFIRMED, PACK_WINDOW_DEV_TYPES
from .network import NetworkStatusCoordinator
from .types import FullDeviceConfig
from .vendor.bluetti_modbus_lib import (
    AC200L,
    AC240,
    AC300,
    AC500,
    AGGREGATE_SLAVE_ID,
    EP500P,
    EP2000,
    FP,
    MAX_BATTERY_PACKS,
    PA030,
    PACK_INFO_FIELDS,
    Balco260,
    Balco500,
    Balcotrans,
    SMeter,
    aggregate_pack_summary_component,
    battery_pack_component,
    fp_battery_pack_component,
    fp_pack_slave_id,
    get_device,
    pack_is_reporting,
    pack_slave_id,
    read_values,
)

# A FridgePower's built-in battery fields that read 0 at the device's own
# unit id and only report at unit 41 (bluetti-registers#38).
_FP_BUILT_IN_FIELDS_AT_41 = ("b_cycle_count", "b_i_e", "b_o_e")

# Every profile the library can build - what get_device() returns, minus None.
BluettiProfile = (
    AC200L
    | AC240
    | AC300
    | AC500
    | FP
    | PA030
    | Balco260
    | Balco500
    | Balcotrans
    | EP2000
    | EP500P
    | SMeter
)

# Failed polls in a row a coordinator rides out on its last values before
# its entities go unavailable. A Balco 260 fails about one poll an hour even
# after the library's own retries (a dropped connection, a corrupted reply,
# a timeout - always recovered by the next poll); without this, every such
# poll flipped a hundred entities to unavailable and logged an error. The
# grace period is 90 s on stale values before the entities say so, which at
# the 15 s readings cycle (READINGS_SCAN_INTERVAL below) is five tolerated
# failures - kept in time rather than in polls, so reading faster does not
# make entities go unavailable sooner.
POLL_FAILURES_TOLERATED = 5

# The data area is read on every cycle and the settings block on its own,
# slower one - the split home-assistant/core's sofar and solaredge_modbus
# integrations make between readings and settings. 57001 is where BLUETTI's
# register list starts its "Inverter Set" block: output switches, grid
# charging, SOC thresholds. Those change when an owner changes them, so
# reading them a quarter as often takes requests off a Modbus stack this
# device is known to struggle with, which is what pays for reading the data
# area twice as fast.
READINGS_SCAN_INTERVAL = timedelta(seconds=15)
SETTINGS_SCAN_INTERVAL = timedelta(seconds=60)
SETTINGS_FIRST_ADDRESS = 57001
# A device applies a write at once but serves the old value for a moment
# afterwards - on a Balco 260, b_soc_low written 15 -> 16 read back 15, and 16
# a moment later. The library's bluetti-modwrite waits this long before its
# own read-back for the same reason.
SETTINGS_WRITE_SETTLE = timedelta(seconds=2)

# A diagnostics dump tries a block the device refuses with exception 4, 5 or
# 6 this many times, RAW_READ_RETRY_DELAY seconds apart: a Balco 500 refused
# 57009-57010 with exception 4 now and then and answered the next request.
RAW_READ_ATTEMPTS = 3
RAW_READ_RETRY_DELAY = 1.0
_RAW_READ_RETRYABLE = (ServerDeviceFailureError, AcknowledgeError, ServerDeviceBusyError)

# {component: {address space: {address: word}}} and, per component, one
# record per block - see PollingCoordinator.async_read_raw_registers().
type RawRegisters = dict[str, dict[str, dict[int, int | bool]]]
type RawBlockReport = dict[str, list[dict[str, Any]]]


def _raw_block_record(
    address: int, count: int, result: str, attempts: int, errors: list[str]
) -> dict[str, Any]:
    """One block's line in a diagnostics dump's block report."""
    return {
        "address": address,
        "count": count,
        "result": result,
        "attempts": attempts,
        "errors": errors,
    }


async def _read_raw_block(
    unit: ModbusUnit, address: int, count: int
) -> tuple[list[int | bool] | None, dict[str, Any], bool]:
    """One block for a diagnostics dump: its words (None if it was refused),
    its record, and whether the link was lost on it."""
    errors: list[str] = []
    for attempt in range(1, RAW_READ_ATTEMPTS + 1):
        try:
            words = await unit.read_holding_registers(address, count)
        except _RAW_READ_RETRYABLE as err:
            errors.append(f"{type(err).__name__}: {err}")
            if attempt < RAW_READ_ATTEMPTS:
                await asyncio.sleep(RAW_READ_RETRY_DELAY)
            continue
        except ModbusExceptionError as err:
            errors.append(f"{type(err).__name__}: {err}")
            return None, _raw_block_record(address, count, "refused", attempt, errors), False
        except (ModbusError, TimeoutError) as err:
            errors.append(f"{type(err).__name__}: {err}")
            return None, _raw_block_record(address, count, "no reply", attempt, errors), True
        return list(words), _raw_block_record(address, count, "ok", attempt, errors), False
    return None, _raw_block_record(address, count, "refused", RAW_READ_ATTEMPTS, errors), False


class PollingCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Polling coordinator."""

    # Narrows DataUpdateCoordinator's own `config_entry: ConfigEntry | None`
    # - always a real ConfigEntry here, __init__ below never omits it (the
    # base class only leaves it None when a caller skips the parameter
    # entirely, using contextvars as a fallback instead - not something this
    # coordinator ever does). Entity classes rely on this being non-None to
    # read entry_id for their own unique_id (see e.g. sensor.py).
    config_entry: ConfigEntry

    # The main device's registry id, the parent of its child devices (the
    # built-in battery, the PV inputs, an S Meter's phases) - set by
    # async_setup_entry().
    device_id: str | None = None

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: ConfigEntry,
        config: FullDeviceConfig,
    ):
        """Initialize coordinator."""
        super().__init__(
            hass,
            logging.getLogger(f"{__name__}.{config.address}"),
            config_entry=config_entry,
            name="BLUETTI polling coordinator",
            # BLUETTI's Modbus TCP stack is fragile under frequent connections -
            # a rapid burst of TCP connections during testing once made the
            # device's web interface unresponsive and required a factory
            # reset to recover. The connection is persistent and the settings
            # block only comes along every fourth cycle (see
            # SETTINGS_SCAN_INTERVAL), which is what makes this rate safe.
            update_interval=READINGS_SCAN_INTERVAL,
        )

        self.config = config
        # The connection is Home Assistant's own, shared with anything else
        # that reaches this device through the modbus integration (its YAML
        # hubs, another integration, this integration's config flow) and
        # listed under Settings -> Connectivity -> Modbus. It stays open
        # between polls - a fresh connection on every poll is exactly the
        # pattern that has made the device's Modbus TCP stack unresponsive
        # under load - and Home Assistant closes it once the last holder has
        # unloaded. Each unit id this entry reads is held on it.
        self._params = ModbusTcpParams(host=config.address, port=config.port)
        device = get_device(config.dev_type, self._unit(1))
        if device is None:
            raise ValueError(f"Unsupported device type: {config.dev_type!r}")
        self._readings: BluettiProfile = device
        # Confirmed on real hardware: a switch/number write landing while the
        # periodic poll below is mid-flight can come back as
        # ModbusProtocolError("Expected response to match request") - not
        # because the write was rejected (the official BLUETTI app shows the
        # new value took effect regardless), but because this device's
        # Modbus TCP stack is fragile under overlapping requests on the same
        # connection (see this class's own update_interval comment) and
        # returns a response that doesn't match either request. Serializing
        # every read and write through this lock means the device only ever
        # sees one request in flight at a time, regardless of what HA
        # schedules concurrently.
        self._io_lock = asyncio.Lock()
        # Split the profile's read plan in two - see SETTINGS_SCAN_INTERVAL.
        # self._schema keeps the whole profile, unpolled, for everything that
        # needs every field: the platforms building entities, writes, and the
        # raw diagnostics dump. On a profile with no settings field there is
        # nothing to split, and all three stay the one device above.
        self._schema: BluettiProfile = device
        self._settings: BluettiProfile | None = None
        self._settings_values: dict[str, Any] = {}
        # Monotonic deadline for the next settings read; 0.0 = on this poll.
        self._settings_due_at = 0.0
        self._split_read_plan()
        # Balco260 only - BC260 packs beyond the first, built lazily once
        # d_num_battery_packs is known from the main device's own read, keyed
        # by pack number (2..MAX_BATTERY_PACKS). Pack 1's data already comes
        # from the main device's own fields (same Modbus slave address); the
        # others answer at slave 41 and up, pack_slave_id() does the
        # arithmetic - see bluetti_modbus_lib.battery_pack()'s docstring.
        # A FridgePower's packs are keyed the same way from 1, its built-in
        # battery - see _async_update_fp_packs().
        self._packs: dict[int, Balco260 | FP] = {}
        # Balco260 only - the aggregate "Pack Summary" block (51001-51008,
        # including d_num_battery_packs itself), which only reports
        # correctly at a different Modbus slave address (250) than the main
        # device's own - see bluetti_modbus_lib.aggregate_pack_summary()'s
        # docstring. Built lazily on first use, same as self._packs.
        self._aggregate_summary: Balco260 | None = None
        # Failed polls since the last successful one - see
        # POLL_FAILURES_TOLERATED.
        self._failed_polls = 0
        # The web page's network status, on the devices that serve it - set
        # by async_setup_entry().
        self.network: NetworkStatusCoordinator | None = None

    def _unit(self, unit_id: int) -> ModbusUnit:
        """Hold unit_id on this device's shared connection, until unload."""
        return async_get_unit(self.hass, self.config_entry, self._params, unit_id)

    @property
    def device(self) -> BluettiProfile:
        """The underlying bluetti_modbus_lib device - for reading fields.

        Not for writing - call async_write() instead of device.write()
        directly, so a write is serialized against the periodic poll below
        via self._io_lock (see its own comment in __init__).
        """
        return self._schema

    def _split_read_plan(self) -> None:
        """Move the settings fields out of the every-cycle read.

        The readings device keeps the data area and is what each poll reads;
        a second component on the same unit keeps the settings and is read
        on SETTINGS_SCAN_INTERVAL; a third, whole and unpolled, becomes the
        schema the device property returns.
        """
        device = self._readings
        settings_names = [
            name
            for name in device.field_names()
            if (field := device.get_field(name)) is not None
            and field.address >= SETTINGS_FIRST_ADDRESS
        ]
        if not settings_names:
            return
        unit = device.modbus_unit
        schema = get_device(self.config.dev_type, unit)
        settings = get_device(self.config.dev_type, unit)
        # __init__ already built this profile, so get_device() cannot miss.
        assert schema is not None and settings is not None
        wanted = set(settings_names)
        readings_names = [n for n in device.field_names() if n not in wanted]
        settings.restrict_fields(settings_names)
        device.restrict_fields(readings_names)
        self._schema = schema
        self._settings = settings

    async def async_read_raw_registers(self) -> tuple[RawRegisters, RawBlockReport]:
        """Read every block a poll reads again, one by one, undecoded.

        For a diagnostics dump only - one extra Modbus read of the same
        blocks the poll reads, on the same connection, serialized against
        the poll via self._io_lock like a write is. The words are what the
        device put on the wire before any decode, {address space: {address:
        word}} as modbus_connection's mock loads them - the one thing that
        settles "decode bug or device bug" (width, sign, word order) when a
        decoded value looks wrong, which the decoded snapshot in
        coordinator.data can't.

        Each block is its own request (the library's poll_blocks()), so a
        refused block costs only its own words: one refused with exception
        4, 5 or 6 is tried again (RAW_READ_ATTEMPTS), another code moves on
        to the next block, and a lost link (no reply, a dropped connection)
        ends the dump, the blocks after it marked "not read". The report
        says, per block, how it went.

        "device" is the main device at its own unit id; "aggregate_pack_summary"
        is the Balco260-only Pack Summary block at unit 250 (see
        aggregate_pack_summary()'s docstring), present once the poll has
        built that component.
        """
        components: list[tuple[str, BluettiProfile]] = [("device", self.device)]
        if self._aggregate_summary is not None:
            components.append(("aggregate_pack_summary", self._aggregate_summary))
        raw: RawRegisters = {}
        report: RawBlockReport = {}
        link_lost = False
        async with self._io_lock:
            for name, component in components:
                words: dict[int, int | bool] = {}
                records: list[dict[str, Any]] = []
                for address, count in component.poll_blocks():
                    if link_lost:
                        records.append(_raw_block_record(address, count, "not read", 0, []))
                        continue
                    got, record, link_lost = await _read_raw_block(
                        component.modbus_unit, address, count
                    )
                    records.append(record)
                    if got is not None:
                        words.update(zip(range(address, address + count), got, strict=True))
                raw[name] = {"holding": words}
                report[name] = records
        return raw, report

    async def async_read_registers(self, address: int, count: int) -> list[int]:
        """Read raw holding registers, serialized against the poll.

        The library's read_registers() refuses, with ValueError, a read
        outside the ranges the profile reads or longer than its max_span.
        """
        async with self._io_lock:
            return await self.device.read_registers(address, count)

    async def async_write(self, field_name: str, value: int) -> None:
        """Write a single field, serialized against the periodic poll.

        The device's own way of confirming a write - at its internal
        register address rather than the Modbus one - is recognised by the
        library's BluettiDevice.write(), which logs the echoed address
        (debug when it is the one on file, warning when it isn't); nothing
        to handle here beyond the serialization.
        """
        async with self._io_lock:
            # A write that waited for a poll goes no further if that poll
            # found the unit gone, or another one at its address.
            if not self.last_update_success:
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="device_unavailable",
                    translation_placeholders={"device": self.config_entry.title},
                )
            await self.device.write(field_name, value)
        # Keep what was just written in the settings snapshot, and confirm it
        # on the first poll after the device has settled. Both halves matter:
        # without the first, a poll before the next settings read would merge
        # the old value back in and the switch would snap back; without the
        # settle, a settings read straight after the write would read the old
        # value - see SETTINGS_WRITE_SETTLE - and then keep it for a minute.
        if self._settings is not None and self._settings.get_field(field_name) is not None:
            self._settings_values[field_name] = value
            self._settings_due_at = time.monotonic() + SETTINGS_WRITE_SETTLE.total_seconds()

    async def _async_update_data(self) -> dict[str, Any]:
        """Fetch data from device."""
        try:
            async with self._io_lock:
                result = await read_values(self._readings)
                await self._async_read_settings_if_due()
                result = {**self._settings_values, **result}
                await self._async_update_battery_packs(result)
            self._clear_empty_pack_window(result)
        except ModbusError as err:
            # The library already retried the transient failures this
            # device is known for; reaching here means the whole poll
            # failed. Ride out the first POLL_FAILURES_TOLERATED on the last
            # values (the next poll recovers in nearly every case), then
            # surface it as an ordinary failed update rather than letting it
            # fall through to DataUpdateCoordinator's "unexpected exception"
            # path, which would log a full traceback for an expected,
            # recoverable condition.
            if self.data is not None and self._failed_polls < POLL_FAILURES_TOLERATED:
                self._failed_polls += 1
                self.logger.debug(
                    "Poll failed (%d of %d tolerated), keeping the last values: %s",
                    self._failed_polls,
                    POLL_FAILURES_TOLERATED,
                    err,
                )
                return self.data
            raise UpdateFailed(
                translation_domain=DOMAIN,
                translation_key="communication_error",
                translation_placeholders={"error": str(err)},
            ) from err

        self._check_same_device(result)
        self._failed_polls = 0
        return result

    def _check_same_device(self, result: dict[str, Any]) -> None:
        """Fail the poll when another unit answers at this entry's address.

        An entry keyed on a serial number must keep reading that serial: a
        router can hand the address to another unit, and that unit's values
        would otherwise go into this one's history. An entry still keyed on
        its address (a unit with no serial, or one set up before serials)
        has nothing to compare against. Not ridden out like a failed read:
        the next poll checks again, and the entities come back once the
        right unit answers.

        A serial read as 0 or empty says nothing about which unit answered,
        so it is not compared. The comparison relies on the serial decoding
        the same way as when the entry was keyed on it: a library change to
        how d_serial decodes needs a migration of the existing unique IDs.
        """
        entry = self.config_entry
        serial = result.get("d_serial")
        if entry is None or not serial:
            return
        unique_id = entry.unique_id
        if not isinstance(unique_id, str) or unique_id == self.config.address:
            return
        if str(serial) != unique_id:
            raise UpdateFailed(
                translation_domain=DOMAIN,
                translation_key="wrong_device",
                translation_placeholders={"address": self.config.address},
            )

    def _clear_empty_pack_window(self, result: dict[str, Any]) -> None:
        """No reading, rather than zeros, from an empty pack window.

        See PACK_WINDOW_DEV_TYPES: such a block reads all zeros until the
        BLUETTI app opens the pack. pack_is_reporting() tells a filled
        block from an empty one, as it does for an expansion slot.
        """
        if self.config.dev_type not in PACK_WINDOW_DEV_TYPES or pack_is_reporting(result):
            return
        for name in PACK_INFO_FIELDS:
            if name in result:
                result[name] = None

    async def _async_read_settings_if_due(self) -> None:
        """Read the settings block when its own interval has come round.

        Runs inside the poll's lock, on the connection the poll just used. A
        failure here does not fail the poll: the settings keep their last
        values and the next cycle tries again, the reasoning behind
        POLL_FAILURES_TOLERATED applied to a block read a quarter as often.
        """
        if self._settings is None:
            return
        now = time.monotonic()
        if now < self._settings_due_at:
            return
        try:
            await self._settings.async_update_with_retry()
        except ModbusError as err:
            self.logger.debug("Settings read failed, keeping the last values: %s", err)
            return
        self._settings_values = dict(self._settings.values)
        self._settings_due_at = now + SETTINGS_SCAN_INTERVAL.total_seconds()

    async def _async_update_battery_packs(self, result: dict[str, Any]) -> None:
        """Overwrite the aggregate "Pack Summary" fields in result (they
        only report correctly at a different slave address than the main
        device's own - see aggregate_pack_summary()'s docstring), then read
        BC260 packs 2..N into result as pack_{n}_{field}.

        Balco260 only, per this integration's current scope - EP2000's
        battery-pack behavior is unconfirmed on real hardware. Packs share
        the main device's own Modbus connection (a different slave address,
        not a new TCP connection), held from the first poll that needs them.
        """
        if isinstance(self.device, FP):
            await self._async_update_fp_packs(result)
            return
        if not isinstance(self.device, Balco260):
            return

        if self._aggregate_summary is None:
            self._aggregate_summary = aggregate_pack_summary_component(
                self._unit(AGGREGATE_SLAVE_ID)
            )
        await self._aggregate_summary.async_update_with_retry()
        result.update(self._aggregate_summary.values)

        # Individual packs - see INDIVIDUAL_BC260_PACKS_CONFIRMED's own
        # comment for the hardware this was confirmed on.
        if not INDIVIDUAL_BC260_PACKS_CONFIRMED:
            return

        num_packs = result.get("d_num_battery_packs")
        if not isinstance(num_packs, int):
            return

        for pack_num in range(2, min(num_packs, MAX_BATTERY_PACKS) + 1):
            pack = self._packs.get(pack_num)
            if pack is None:
                pack = battery_pack_component(self._unit(pack_slave_id(pack_num)))
                self._packs[pack_num] = pack
            await pack.async_update_with_retry()
            # A slot that reports nothing but its serial number (every
            # other field 0 - a firmware issue BLUETTI has confirmed and
            # plans to fix) publishes nothing: its entities then read "No
            # data" and go unavailable, instead of showing 0 %, 0 V and the
            # 3000 A that b_c's raw 0 decodes to.
            if not pack_is_reporting(pack.values):
                continue
            for name, value in pack.values.items():
                result[f"pack_{pack_num}_{name}"] = value

    async def _async_update_fp_packs(self, result: dict[str, Any]) -> None:
        """Read a FridgePower's built-in battery at 41 and its BC200 packs.

        The built-in battery answers its block at the device's own unit id
        too, but only at 41 with its cycle count and energies, so 41's
        values replace those in result; when 41 has nothing, its cycle count
        and energies are unknown rather than the device's 0, which the energy
        statistics would take for a meter reset. BC200 packs 2..N land in
        result as pack_{n}_{field}, as on the Balco 260. d_num_battery_packs
        comes from the device's own read. A failed pack read keeps the
        device's own values for this poll rather than failing it.
        """
        for name in _FP_BUILT_IN_FIELDS_AT_41:
            if name in result:
                result[name] = None
        num_packs = result.get("d_num_battery_packs")
        last = min(num_packs, MAX_BATTERY_PACKS) if isinstance(num_packs, int) else 1
        for pack_num in range(1, last + 1):
            pack = self._packs.get(pack_num)
            if pack is None:
                pack = fp_battery_pack_component(self._unit(fp_pack_slave_id(pack_num)))
                self._packs[pack_num] = pack
            try:
                await pack.async_update_with_retry()
            except ModbusError as err:
                self.logger.debug("Battery pack %d read failed: %s", pack_num, err)
                continue
            if not pack_is_reporting(pack.values):
                continue
            prefix = "" if pack_num == 1 else f"pack_{pack_num}_"
            for name, value in pack.values.items():
                result[f"{prefix}{name}"] = value
