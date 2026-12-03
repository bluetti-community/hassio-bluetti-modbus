"""BLUETTI Modbus sensors."""

from __future__ import annotations

import dataclasses
import logging
import math
import re
from decimal import Decimal
from enum import Enum
from typing import Any

from homeassistant.components.sensor import (
    RestoreSensor,
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import SIGNAL_STRENGTH_DECIBELS_MILLIWATT, EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import ChildDeviceInfo, DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import (
    FullDeviceConfig,
    _unique_id_for,
    battery_device_info,
    battery_device_name,
    battery_is_child_device,
    device_info_name,
    pack_device_info,
    phase_device_info,
    phase_device_name,
    pv_input_device_info,
)
from . import device_info as dev_info
from .const import (
    AC240_FIELDS_NOT_SHOWN,
    AC500_FIELDS_NOT_SHOWN,
    BALCO500_FIELDS_NOT_SHOWN,
    BATTERY_FIELDS_NOT_SHOWN,
    BUILT_IN_BATTERY_DEV_TYPES,
    CONF_SLOTS_BEYOND_COUNT_PENDING,
    DOMAIN,
    EXPANSION_PACK_DEV_TYPES,
    FIELDS_NOT_SHOWN,
    FIELDS_SHOWN_VIA_BATTERY_DEVICE_INFO,
    FIELDS_SHOWN_VIA_BINARY_SENSOR,
    FIELDS_SHOWN_VIA_DEVICE_INFO,
    FIELDS_SHOWN_VIA_NUMBER,
    FIELDS_SHOWN_VIA_SELECT,
    FIELDS_SHOWN_VIA_SWITCH,
    FP_FIELDS_NOT_SHOWN,
    INDIVIDUAL_BC260_PACKS_CONFIRMED,
    PA030_FIELDS_NOT_SHOWN,
    SMETER_PHASE_FIELDS,
    SMETER_TRANSLATION_KEYS,
)
from .coordinator import PollingCoordinator
from .field_metadata import metadata_for
from .network import NetworkStatusCoordinator
from .vendor.bluetti_modbus_lib import (
    FAULT_DESCRIPTIONS,
    MAX_BATTERY_PACKS,
    PACK_INFO_FIELDS,
    WARNING_DESCRIPTIONS,
    get_device,
)

# field name -> phase, the reverse of SMETER_PHASE_FIELDS's phase -> fields.
# AC500, AC200L, EP500P and PA030: the same register family (AC200L's
# profile was derived from AC500's and confirmed on hardware -
# bluetti-registers#31; EP500P's is AC500's, read on two real units -
# bluetti-registers#35; PA030's is AC500's too, answered in full on a real
# Apex 300 - bluetti-registers#49), so the AC500-specific sensor exceptions
# below hold for all four. Not AC500_FIELDS_NOT_SHOWN, though: the EP500P's
# g_i_switch is a working grid charging switch.
_AC_FAMILY = ("ac500", "ac200l", "ac240", "ac300", "ep500p", "pa030")

# The PV type exception below is the one member of that set the Apex 300
# does not share: on it both strings read DcPv, with two DC inputs declared,
# which is the mapping Balco260 confirms - not the raw 0 that makes the
# reading suspect on the other three (bluetti-registers#49). So its PV type
# sensors are enabled like any other confirmed field.
_PV_TYPE_UNVERIFIED = ("ac500", "ac200l", "ep500p")

# The AC family members whose profile has no pv_i_e_total. On the AC300,
# pv_i_e_local reads the BLUETTI app's PV yield (bluetti-registers#47).
_NO_PV_ENERGY_TOTAL = ("ac500", "ac200l", "ac300", "ep500p")

# The EP2000 has two MPPTs - terminals PV1+PV2 on one, PV3+PV4 on the other -
# and reports them in the PV1 and PV2 slots, so their devices are named after
# the tracker rather than a terminal. It fills none of the PV energy counters
# (zero on every read so far), and its pack temperature is a real reading,
# as is the Balco 500's.
_MPPT_SLOTS = ("ep2000",)
_NO_PV_ENERGY_COUNTERS = ("ep2000",)
_PV_ENERGY_COUNTERS = ("pv_i_e_total", "pv_ac_p", "pv_ac_e")
_REAL_PACK_TEMPERATURE = ("balco500", "ep2000")

# On the EP2000 the total grid power is the sum of the three phases without
# their signs (324 W for phases of -318, 4 and 2 W), so it cannot tell export
# from import; the signed per-phase powers are the readings to use.
_UNSIGNED_GRID_TOTAL = ("ep2000",)

# Lifetime totals a device reads as 0 for a single poll now and then, the
# next poll bringing the real total back: shown as unknown instead, since a
# total_increasing sensor would count each 0 as a meter reset and add the
# whole total to the statistics again when it returns.
_ZERO_IS_UNKNOWN = {("balco260", "pv_ac_e")}

# The built-in battery's entities on its child device, named without the
# "Battery" their keys on a battery device of its own carry: the device name
# says it already, as in Home Assistant's built-in bluetti_modbus. None is
# named by its device class (Voltage, Current). Every other field keeps its
# key.
_CHILD_BATTERY_TRANSLATION_KEYS: dict[str, str | None] = {
    "b_v": None,
    "b_c": None,
    "b_soc": "soc",
    "b_soh": "soh",
    "b_cycle_count": "cycle_count",
    "b_i_e": "total_charged_energy",
    "b_o_e": "total_discharged_energy",
    "b_type": "type",
    "b_protect": "protection_status",
    "b_error": "system_error",
    "b_alarm_residential": "residential_alarm",
    "b_alarm_portable": "portable_alarm",
    "b_ver_count": "firmware_version_slots",
}

# One PV input's readings, each input on a child device of the station ("PV
# n", or "MPPT n" on _MPPT_SLOTS) and named without its number, as Home
# Assistant's Fronius integration does its MPPTs. The totals stay on the
# station.
PV_INPUT_FIELD = re.compile(r"^pv_([1-4])_i_(p|v|c|type)$")
PV_INPUT_TRANSLATION_KEYS = {
    "p": "input_power",
    "v": "input_voltage",
    "c": "input_current",
    "type": "input_type",
}

# Numbered fields and the count the unit reports for their group: a number
# above the count is a phase, inverter, PV input or firmware slot the unit
# says it does not have, so the station gets no entity for it, and a PV
# input no device. An expansion pack's firmware slots beyond its own count
# are created disabled instead. The registers are still read - they sit inside the same block reads as their
# neighbours. On the EP2000 d_inverter_1..3 are the three phases of one
# inverter (d_num_inverters reads 1), hence d_inverter_phase_count; the
# FridgePower reads that one 0, so its inverter count stands in. A count
# that is missing or 0 hides nothing.
_SLOT_GROUPS = (
    (re.compile(r"^g_(\d)_[ip]_"), "d_phase_count", None, None),
    (re.compile(r"^ac_(\d)_o_"), "ac_phase_count", None, None),
    (re.compile(r"^d_inverter_(\d)_"), "d_inverter_phase_count", None, "d_num_inverters"),
    (re.compile(r"^pv_(\d)_i_"), "pv_dc_count", "pv_ac_count", None),
    (re.compile(r"^b_ver_(\d)$"), "b_ver_count", None, None),
)


def _count(value: object) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


def beyond_reported_count(field_name: str, data: dict[str, Any], prefix: str = "") -> bool:
    """Whether field_name's number exceeds the count the unit reports.

    prefix is "pack_{n}_" for an expansion pack, whose counts are its own.
    """
    for pattern, count_key, extra_key, fallback_key in _SLOT_GROUPS:
        match = pattern.match(field_name)
        if match is None:
            continue
        count = _count(data.get(prefix + count_key))
        if not count and fallback_key is not None:
            count = _count(data.get(prefix + fallback_key))
        if count is None:
            return False
        if extra_key is not None:
            count += _count(data.get(prefix + extra_key)) or 0
        return count > 0 and int(match.group(1)) > count
    return False


_PHASE_FOR_FIELD = {
    field_name: phase
    for phase, field_names in SMETER_PHASE_FIELDS.items()
    for field_name in field_names
}


def _snake_case(name: str) -> str:
    """PascalCase (a Python enum member's own .name) -> snake_case.

    HA's hassfest requires translation keys - and therefore the raw state
    values they translate - to match [a-z0-9-_]+ (confirmed by a real CI
    failure: "Invalid translation key 'DcPv'..."). bluetti_modbus_lib's enum
    member names are plain PascalCase Python identifiers (no separate
    machine-readable slug), so this integration derives one rather than
    hand-listing every value; translations/en.json's state blocks use the
    same derived keys.
    """
    s = re.sub(r"(.)([A-Z][a-z]+)", r"\1_\2", name)
    return re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", s).lower()


def _enum_options(field: object) -> list[str] | None:
    """The valid state strings for an enum-backed field, or None otherwise.

    bluetti_modbus_lib's enum() field constructor sets a RegisterField's
    `convert` to the Enum class itself (see modbus_connection's NumberField -
    calling convert(raw) performs the value lookup) - detect that here rather
    than tracking field names, so a newly-generated enum field picks this up
    automatically. bluetti_modbus_lib's own get_field()/get_sensors() only
    ever hand back real RegisterField instances, always with a `convert`
    attribute (None for a plain numeric field) - not a proper superclass this
    integration can import without a circular dependency on internals, hence
    the loose `object` type and getattr below rather than an isinstance check
    against RegisterField itself.
    """
    convert = getattr(field, "convert", None)
    if isinstance(convert, type) and issubclass(convert, Enum):
        return [_snake_case(member.name) for member in convert]
    return None


def _display_precision(
    field: object, device_class: SensorDeviceClass | None = None
) -> int | None:
    """The decimals a scaled field carries, or None to keep HA's default.

    Home Assistant shows a voltage, a frequency or a power with no decimal
    unless told otherwise, so 53.89 V read as 54 V and 49.9 Hz as 50 Hz.
    A field read at 0.1 or 0.01 shows the one or two decimals it has.

    A power factor is a ratio between -1 and 1 read as a float, with no
    scale to go by and no default in Home Assistant, which then shows every
    digit of the float: two decimals.
    """
    if device_class is SensorDeviceClass.POWER_FACTOR:
        return 2
    scale = getattr(field, "scale", None)
    if isinstance(scale, (int, float)) and 0 < scale < 1:
        return round(-math.log10(scale))
    return None


# Read-only: the coordinator does every read.
PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Setup sensor entities."""

    config = FullDeviceConfig.from_dict(entry.data)
    coordinator = entry.runtime_data

    if config is None or not isinstance(coordinator, PollingCoordinator):
        logging.getLogger(__name__).error("No coordinator found")
        return

    logger = logging.getLogger(f"{__name__}.{config.address}")

    # Generate device info
    logger.info("Creating sensors for device with address %s", config.address)
    device_info = dev_info(entry)
    # dev_info() re-parses entry.data itself; it can only return None for the
    # same "invalid data" case already ruled out by the config check above.
    assert device_info is not None

    # S Meter's per-phase fields sit on a child device per phase (see
    # phase_device_info()) - built once per phase, not per field.
    phase_device_infos: dict[str, ChildDeviceInfo] = {}
    if config.dev_type == "smeter":
        for phase in SMETER_PHASE_FIELDS:
            phase_device_infos[phase] = phase_device_info(config.address, coordinator, phase)

    # Expansion packs (a Balco 260's BC260, a FridgePower's BC200) get their
    # own sub-device (see pack_device_info()'s docstring and coordinator.py's
    # _async_update_battery_packs()), only for however many packs the
    # device's own first refresh already found.
    pack_device_infos: dict[int, DeviceInfo] = {}
    if config.dev_type in EXPANSION_PACK_DEV_TYPES and INDIVIDUAL_BC260_PACKS_CONFIRMED:
        num_packs = coordinator.data.get("d_num_battery_packs")
        if isinstance(num_packs, int):
            for pack_num in range(2, min(num_packs, MAX_BATTERY_PACKS) + 1):
                info = pack_device_info(hass, entry, pack_num, coordinator)
                assert info is not None  # same guarantee as dev_info() above
                pack_device_infos[pack_num] = info

    # The built-in battery gets its own sub-device too, like the BC260
    # packs above - but unconditionally (a Balco260, or a FridgePower,
    # always has one), unlike those, which depend on d_num_battery_packs
    # having been read. Without it, PACK_INFO_FIELDS - skipped from the
    # main device below - would have nowhere to go on such a device. A child
    # device on most models (see battery_device_info()).
    battery_info: DeviceInfo | ChildDeviceInfo | None = None
    battery_is_child = battery_is_child_device(config.dev_type)
    if config.dev_type in BUILT_IN_BATTERY_DEV_TYPES:
        battery_info = battery_device_info(hass, entry, coordinator)
        assert battery_info is not None  # same guarantee as dev_info() above

    # Add sensors
    bluetti_device = get_device(config.dev_type)
    # get_device() only returns None for a dev_type it doesn't recognize -
    # config.dev_type was chosen from config_flow's fixed dropdown of known
    # types when this entry was set up, so it's always one of those.
    assert bluetti_device is not None
    sensor_fields = []
    for f in bluetti_device.get_sensors():
        if f in FIELDS_NOT_SHOWN:
            continue
        if config.dev_type == "ac500" and f in AC500_FIELDS_NOT_SHOWN:
            continue
        if config.dev_type == "fp" and f in FP_FIELDS_NOT_SHOWN:
            continue
        if config.dev_type == "ac240" and f in AC240_FIELDS_NOT_SHOWN:
            continue
        if config.dev_type == "balco500" and f in BALCO500_FIELDS_NOT_SHOWN:
            continue
        if config.dev_type == "pa030" and f in PA030_FIELDS_NOT_SHOWN:
            continue
        if f in FIELDS_SHOWN_VIA_BINARY_SENSOR:
            continue
        if f in FIELDS_SHOWN_VIA_DEVICE_INFO:
            continue
        # PACK_INFO_FIELDS (Balco260's built-in battery, the same block
        # BC260 packs 2..5 use) are the battery sub-device's own sensors
        # now, not the main device's - see the dedicated loop below.
        if f in PACK_INFO_FIELDS:
            continue
        field = bluetti_device.get_field(f)
        # get_sensors() only yields names that are keys in this same
        # device's registered fields, so get_field() always finds them.
        assert field is not None
        # Only skip if number.py/switch.py/select.py will actually create an
        # entity for it on this device - a field in
        # FIELDS_SHOWN_VIA_NUMBER/_SWITCH/_SELECT that isn't writable here
        # (e.g. the AC500's SoC limits) stays a normal read-only sensor, same as
        # before this field existed in that set at all.
        if f in FIELDS_SHOWN_VIA_NUMBER and field.writable:
            continue
        if f in FIELDS_SHOWN_VIA_SWITCH and field.writable:
            continue
        if f in FIELDS_SHOWN_VIA_SELECT and field.writable:
            continue
        sensor_fields.append(field)

    sensors_to_add = []
    sensors_beyond_count: list[BluettiSensor] = []
    data = coordinator.data or {}
    # Each PV input's child device, built once for the fields it has.
    pv_device_infos: dict[int, ChildDeviceInfo] = {}
    # The PV inputs beyond the count, and the unique_ids every field beyond
    # a count had.
    pv_inputs_not_served: set[int] = set()
    unique_ids_not_served: list[str] = []

    for field in sensor_fields:
        metadata = metadata_for(field.name)
        # b_soc_total is deliberately not device_class=BATTERY elsewhere
        # (see field_metadata.py's own comment) because Balco260/S Meter
        # also have a plain b_soc, which claims that role instead - AC500
        # has no such field at all (confirmed: absent from its own register
        # map), so b_soc_total is the only SoC reading it will ever have,
        # and skipping this override would leave AC500 with no battery-icon
        # sensor whatsoever.
        # AC200L shares AC500's register family: no plain b_soc, no
        # pv_i_e_total, PV types unverified (read 0 with no panels) - the
        # three exceptions below apply to it as well.
        if config.dev_type in _AC_FAMILY and field.name == "b_soc_total":
            metadata = dataclasses.replace(metadata, device_class=SensorDeviceClass.BATTERY)
        # pv_1_i_type/pv_2_i_type share PvType (0=Reserve, 100/101=DcPv/
        # AcPv) with Balco260, where it's confirmed correct - but on a real
        # AC500 with 2 confirmed-connected DC PV strings, both read
        # "Reserve" (raw 0) instead of "DcPv", and there's no confirmation
        # yet of what AC500's own firmware actually means by that value
        # (bluetti-official/bluetti-modbus-tcp-slave#5). Disabled by
        # default on AC500 only - not Balco260, where it isn't wrong - until
        # BLUETTI or further real-hardware testing confirms the mapping;
        # showing a plausible-looking but potentially-wrong type string by
        # default would be worse than not showing it at all.
        if config.dev_type in _PV_TYPE_UNVERIFIED and field.name in (
            "pv_1_i_type",
            "pv_2_i_type",
        ):
            metadata = dataclasses.replace(metadata, enabled_by_default=False)
        # pv_i_e_local is disabled by default as a flat-0 register on
        # Balco260 (field_metadata.py), but AC500 declares no pv_i_e_total
        # (confirmed: absent from its own register map), so there it is the
        # only cumulative PV energy reading - the one an Energy dashboard
        # would use - and must stay on. The Apex 300 serves pv_i_e_total, so
        # its pv_i_e_local is the repeat it is on the Balco family.
        if config.dev_type in _NO_PV_ENERGY_TOTAL and field.name == "pv_i_e_local":
            metadata = dataclasses.replace(metadata, enabled_by_default=True)
        if config.dev_type in _UNSIGNED_GRID_TOTAL and field.name == "g_i_p_total":
            metadata = dataclasses.replace(metadata, enabled_by_default=False)
        if config.dev_type in _NO_PV_ENERGY_COUNTERS and field.name in _PV_ENERGY_COUNTERS:
            metadata = dataclasses.replace(metadata, enabled_by_default=False)
        if config.dev_type in _REAL_PACK_TEMPERATURE and field.name == "b_t_avg":
            metadata = dataclasses.replace(metadata, enabled_by_default=True)
        translation_key = None
        field_device_info: DeviceInfo | ChildDeviceInfo = device_info
        device_name = device_info_name(device_info)
        field_phase = _PHASE_FOR_FIELD.get(field.name)
        pv_input = PV_INPUT_FIELD.match(field.name)
        if beyond_reported_count(field.name, data):
            if pv_input:
                pv_inputs_not_served.add(int(pv_input.group(1)))
            unique_ids_not_served.append(
                _unique_id_for(coordinator, device_name, field.name, "sensor")
            )
            continue
        if field_phase:
            field_device_info = phase_device_infos[field_phase]
            # The unique_id keeps the name of the device the phase had.
            device_name = phase_device_name(entry, field_phase)
        elif pv_input:
            input_num = int(pv_input.group(1))
            if input_num not in pv_device_infos:
                pv_device_infos[input_num] = pv_input_device_info(
                    config.address, coordinator, input_num, mppt=config.dev_type in _MPPT_SLOTS
                )
            # The unique_id keeps the station's name the entity had there.
            field_device_info = pv_device_infos[input_num]
            translation_key = PV_INPUT_TRANSLATION_KEYS[pv_input.group(2)]
        elif config.dev_type == "smeter":
            translation_key = SMETER_TRANSLATION_KEYS.get(field.name)
        sensor = BluettiSensor(
            coordinator,
            field_device_info,
            device_name,
            field.address,
            field.name,
            unit_of_measurement=field.unit,
            category=metadata.category,
            device_class=metadata.device_class,
            state_class=metadata.state_class,
            options=_enum_options(field),
            display_precision=_display_precision(field, metadata.device_class),
            enabled_by_default=metadata.enabled_by_default,
            logger=logger,
            translation_key=translation_key,
            zero_is_unknown=(config.dev_type, field.name) in _ZERO_IS_UNKNOWN,
            # A phase's readings are named by device class on its device:
            # "Phase A" "Voltage".
            named_by_device_class=bool(field_phase),
        )
        sensors_to_add.append(sensor)

    for pack_num, pack_info in pack_device_infos.items():
        for name in PACK_INFO_FIELDS:
            if name in BATTERY_FIELDS_NOT_SHOWN:
                continue
            # Same field object as the built-in battery's own instance of
            # this field (see the dedicated loop below) - packs share the
            # exact same schema, just at a different Modbus slave address
            # (see battery_pack()'s docstring in bluetti_modbus_lib).
            field = bluetti_device.get_field(name)
            assert field is not None  # PACK_INFO_FIELDS names are Balco260 fields
            metadata = metadata_for(name)
            beyond_count = beyond_reported_count(name, data, f"pack_{pack_num}_")
            if beyond_count:
                metadata = dataclasses.replace(metadata, enabled_by_default=False)
            sensor = BluettiSensor(
                coordinator,
                pack_info,
                device_info_name(pack_info),
                field.address,
                field.name,
                unit_of_measurement=field.unit,
                category=metadata.category,
                device_class=metadata.device_class,
                state_class=metadata.state_class,
                options=_enum_options(field),
                display_precision=_display_precision(field, metadata.device_class),
                enabled_by_default=metadata.enabled_by_default,
                logger=logger,
                pack_num=pack_num,
            )
            sensors_to_add.append(sensor)
            if beyond_count:
                sensors_beyond_count.append(sensor)

    if battery_info is not None:
        for name in PACK_INFO_FIELDS:
            if name in FIELDS_SHOWN_VIA_BATTERY_DEVICE_INFO | BATTERY_FIELDS_NOT_SHOWN:
                continue
            field = bluetti_device.get_field(name)
            # The Apex 300 serves only part of the block.
            if field is None:
                continue
            metadata = metadata_for(name)
            translation_key = (
                _CHILD_BATTERY_TRANSLATION_KEYS.get(name, name) if battery_is_child else name
            )
            # No count check here: the built-in battery's only numbered
            # fields, its firmware slots, are on its device page.
            sensor = BluettiSensor(
                coordinator,
                battery_info,
                battery_device_name(entry),
                field.address,
                field.name,
                unit_of_measurement=field.unit,
                category=metadata.category,
                device_class=metadata.device_class,
                state_class=metadata.state_class,
                options=_enum_options(field),
                display_precision=_display_precision(field, metadata.device_class),
                enabled_by_default=metadata.enabled_by_default,
                logger=logger,
                translation_key=translation_key,
                named_by_device_class=translation_key is None,
                # No pack_num - unlike packs 2..5 (own Modbus slave
                # address), the built-in battery's data comes from the
                # main device's own read, under its plain field names
                # (e.g. "b_soc", not "pack_1_b_soc" - see
                # coordinator.py).
            )
            sensors_to_add.append(sensor)

    if entry.data.get(CONF_SLOTS_BEYOND_COUNT_PENDING) is True:
        _disable_registered_beyond_count(hass, entry, sensors_beyond_count)
    if unique_ids_not_served:
        _remove_slots_not_served(
            hass, entry, config.address, unique_ids_not_served, pv_inputs_not_served
        )

    async_add_entities(sensors_to_add)

    # The inverter's fault and warning registers: one BLUETTI E code per set
    # bit, on the devices whose profile reads them.
    async_add_entities(
        BluettiCodesSensor(
            coordinator,
            device_info,
            name,
            _unique_id_for(coordinator, device_info_name(device_info), name, "sensor"),
        )
        for name in _CODE_DESCRIPTIONS
        if name in bluetti_device.get_sensors()
    )

    network = getattr(coordinator, "network", None)
    if isinstance(network, NetworkStatusCoordinator):
        async_add_entities(
            [
                BluettiWifiSignalSensor(
                    network,
                    device_info,
                    _unique_id_for(coordinator, device_info_name(device_info), "wifi_rssi", "sensor"),
                )
            ]
        )


class BluettiWifiSignalSensor(CoordinatorEntity[NetworkStatusCoordinator], SensorEntity):
    """The device's Wi-Fi signal strength, from its own web page."""

    _attr_has_entity_name = True
    _attr_translation_key = "wifi_rssi"
    _attr_device_class = SensorDeviceClass.SIGNAL_STRENGTH
    _attr_native_unit_of_measurement = SIGNAL_STRENGTH_DECIBELS_MILLIWATT
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(
        self, coordinator: NetworkStatusCoordinator, device_info: DeviceInfo, unique_id: str
    ) -> None:
        """Init the sensor."""
        super().__init__(coordinator)
        self._attr_device_info = device_info
        self._attr_unique_id = unique_id

    @property
    def native_value(self) -> int | None:
        """The signal, in dBm, or unknown when the page did not say."""
        return self.coordinator.data.rssi if self.coordinator.data else None


# The descriptions of each code field's E codes (BLUETTI's fault and alarm
# table, from the library).
_CODE_DESCRIPTIONS: dict[str, dict[str, str]] = {
    "d_inverter_fault": FAULT_DESCRIPTIONS,
    "d_inverter_warning": WARNING_DESCRIPTIONS,
}


class BluettiCodesSensor(CoordinatorEntity[PollingCoordinator], SensorEntity):
    """How many inverter fault or warning codes are active, and which.

    The state is the count (0 when all is well); the codes and their meaning
    are attributes, so an automation can trigger on the count and a card can
    show the codes.
    """

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(
        self,
        coordinator: PollingCoordinator,
        device_info: DeviceInfo,
        field_name: str,
        unique_id: str,
    ) -> None:
        """Init the sensor."""
        super().__init__(coordinator)
        self._field_name = field_name
        self._descriptions = _CODE_DESCRIPTIONS[field_name]
        self._attr_device_info = device_info
        self._attr_unique_id = unique_id
        self._attr_translation_key = field_name

    def _codes(self) -> list[str] | None:
        """The active codes, or None when the field was not read."""
        value = (self.coordinator.data or {}).get(self._field_name)
        if value is None:
            return None
        return [code.name for code in value if code.name]

    @property
    def native_value(self) -> int | None:
        """The number of active codes."""
        codes = self._codes()
        return None if codes is None else len(codes)

    @property
    def extra_state_attributes(self) -> dict[str, list[str]]:
        """The active codes and what each one means."""
        codes = self._codes() or []
        return {
            "codes": codes,
            "descriptions": [self._descriptions[code] for code in codes],
        }


def _disable_registered_beyond_count(
    hass: HomeAssistant, entry: ConfigEntry, sensors: list[BluettiSensor]
) -> None:
    """Disable, once, the entities beyond the reported counts that an
    existing install already has registered as enabled.

    enabled_by_default only applies when an entity is first registered, and
    the 19 -> 20 migration cannot read the counts (it runs before the first
    poll), so it only sets the pending flag this clears. Done before
    async_add_entities, so a disabled entity is never added. An entity the
    user re-enables afterwards stays enabled.
    """
    registry = er.async_get(hass)
    for sensor in sensors:
        assert sensor.unique_id is not None  # set in BluettiSensor.__init__
        entity_id = registry.async_get_entity_id("sensor", DOMAIN, sensor.unique_id)
        if entity_id is None:
            continue
        registry_entry = registry.async_get(entity_id)
        if registry_entry is not None and registry_entry.disabled_by is None:
            registry.async_update_entity(
                entity_id, disabled_by=er.RegistryEntryDisabler.INTEGRATION
            )
    new_data = {k: v for k, v in entry.data.items() if k != CONF_SLOTS_BEYOND_COUNT_PENDING}
    hass.config_entries.async_update_entry(entry, data=new_data)


def _remove_slots_not_served(
    hass: HomeAssistant,
    entry: ConfigEntry,
    address: str,
    unique_ids: list[str],
    input_nums: set[int],
) -> None:
    """Remove what an earlier version registered beyond the counts: the
    entities of phases, inverters and PV inputs the unit does not have, and
    those PV inputs' child devices.
    """
    entity_registry = er.async_get(hass)
    for unique_id in unique_ids:
        entity_id = entity_registry.async_get_entity_id("sensor", DOMAIN, unique_id)
        if entity_id is not None:
            entity_registry.async_remove(entity_id)
    device_registry = dr.async_get(hass)
    for input_num in sorted(input_nums):
        device = device_registry.async_get_child_device_by_identifier(
            (DOMAIN, f"{address}-pv-{input_num}"), entry.entry_id
        )
        if device is not None:
            device_registry.async_remove_device(device.id)


class BluettiSensor(CoordinatorEntity, RestoreSensor):
    """BLUETTI universal sensor.

    RestoreSensor (instead of plain SensorEntity) so TOTAL_INCREASING energy
    counters can restore their last known value across an HA restart - see
    async_added_to_hass()'s own comment for why only those, not every
    sensor, actually use the restored value.
    """

    def __init__(
        self,
        coordinator: PollingCoordinator,
        device_info: DeviceInfo | ChildDeviceInfo,
        device_name: str | None,
        address: int,
        response_key: str,
        unit_of_measurement: str | None = None,
        device_class: SensorDeviceClass | None = None,
        state_class: SensorStateClass | None = None,
        category: EntityCategory | None = None,
        options: list[str] | None = None,
        pack_num: int | None = None,
        cell_num: int | None = None,
        logger: logging.Logger | None = None,
        enabled_by_default: bool = True,
        display_precision: int | None = None,
        translation_key: str | None = None,
        zero_is_unknown: bool = False,
        named_by_device_class: bool = False,
    ) -> None:
        """Init sensor entity.

        device_name is the name its unique_id is built from (see
        _unique_id_for()), given apart from device_info: a child device's
        info is not read back.
        """
        super().__init__(coordinator)
        self.coordinator = coordinator
        self._zero_is_unknown = zero_is_unknown
        self._pack_num = pack_num
        self._cell_num = cell_num
        self._logger = logger or logging.getLogger(__name__)

        self._attr_has_entity_name = True
        self._address = address
        self._response_key = (
            f"pack_{pack_num}_{response_key}" if pack_num else response_key
        )
        self._unavailable_counter = 0

        self._attr_device_info = device_info
        self._attr_translation_key = translation_key or (
            f"pack_{response_key}" if pack_num else response_key
        )

        if cell_num is not None:
            self._attr_translation_key = f"pack_{response_key}"
            self._attr_translation_placeholders = {"cell_num": str(cell_num)}
        if named_by_device_class:
            # No name of its own: Home Assistant names it after its device
            # class ("Voltage").
            self._attr_translation_key = None

        self._attr_available = False
        self._attr_unique_id = _unique_id_for(
            coordinator,
            device_name,
            response_key,
            "sensor",
            pack_num=pack_num,
            cell_num=cell_num,
        )
        self._attr_native_unit_of_measurement = unit_of_measurement
        if options is not None:
            # ENUM is mutually exclusive with a numeric device_class/
            # state_class (homeassistant/components/sensor/__init__.py
            # rejects the combination) - an enum-backed field never carries
            # either of those anyway (see field_metadata.py), so this never
            # actually overrides a real device_class.
            self._attr_device_class = SensorDeviceClass.ENUM
            self._attr_options = options
        elif device_class is SensorDeviceClass.POWER and unit_of_measurement == "VA":
            # field_metadata.py names a power field's class by its name, and
            # on some models (the AC240's grid and AC output) the same field
            # is apparent power: VA is not a unit Home Assistant accepts
            # under POWER.
            self._attr_device_class = SensorDeviceClass.APPARENT_POWER
        elif device_class is not None:
            self._attr_device_class = device_class
        if options is None and display_precision is not None:
            self._attr_suggested_display_precision = display_precision
        if state_class is not None:
            self._attr_state_class = state_class
        # Stored plainly rather than read back from _attr_state_class in
        # async_added_to_hass() - that attribute is backed by a
        # cached_property on SensorEntity in this HA version, which raises
        # AttributeError when read before ever being set (confirmed
        # directly: a bare, freshly-constructed SensorEntity() already
        # fails the same way) rather than falling back to a default.
        self._restorable = state_class in (
            SensorStateClass.TOTAL,
            SensorStateClass.TOTAL_INCREASING,
        )
        if category is not None:
            # SensorEntity refuses to be added with entity_category CONFIG
            # (homeassistant/components/sensor/__init__.py) - it's reserved
            # for entities that can be adjusted, and this integration only
            # exposes read-only sensors today (no number/switch entities
            # for writeable registers yet). Surface config-tagged fields as
            # diagnostic instead of crashing entity registration.
            self._attr_entity_category = (
                EntityCategory.DIAGNOSTIC if category == EntityCategory.CONFIG else category
            )
        self._attr_entity_registry_enabled_default = enabled_by_default

    async def async_added_to_hass(self) -> None:
        """Restore a TOTAL_INCREASING reading, then prime state from
        whatever the coordinator already has.

        Only TOTAL_INCREASING (and TOTAL) sensors restore anything - the
        energy counters (see field_metadata.py's _ENERGY_DIAGNOSTIC*
        presets). Restoring an instantaneous reading (voltage, power, an
        enum status...) across a restart would show a stale, possibly wrong
        value until the next poll; a monotonically-increasing counter's old
        value is still correct, just not current - exactly the distinction
        modbus_connection's own integration guide calls out: these sensors
        "must remain available during device offline periods and restore
        their last value...to preserve energy dashboard history".

        Marks available=True on a successful restore (normally False until
        _handle_coordinator_update() below runs) so the restored value is
        actually visible for the brief window before that happens, rather
        than sitting in _attr_native_value unseen.

        CoordinatorEntity.async_added_to_hass() only registers a listener for
        FUTURE updates (confirmed against homeassistant's update_coordinator.py) -
        it never calls _handle_coordinator_update() itself. Since
        async_config_entry_first_refresh() already ran before this entity was
        created (see __init__.py), coordinator.data is already populated;
        without this, this sensor would stay unavailable (_attr_available
        starts False in __init__) until the coordinator's next scheduled
        poll, up to update_interval (15 s) later - _handle_coordinator_update()
        below still runs regardless of whether a value was just restored, so
        a restored value only remains visible if this device doesn't answer
        this particular field on the very next poll either.
        """
        await super().async_added_to_hass()
        if self._restorable:
            last_data = await self.async_get_last_sensor_data()
            if last_data is not None:
                self._attr_native_value = last_data.native_value
                self._attr_available = True
        self._handle_coordinator_update()

    @property
    def available(self) -> bool:
        """Return if entity is available."""
        return self._attr_available

    def _set_available(self) -> None:
        """Set sensor as available."""
        self._attr_available = True
        self._unavailable_counter = 0
        self._attr_extra_state_attributes = {
            "register": self._address,
        }
        self.async_write_ha_state()

    def _set_unavailable(self, cause: str = "Unknown") -> None:
        """Set sensor as unavailable."""
        self._unavailable_counter += 1

        self._attr_extra_state_attributes = {
            "register": self._address,
            "unavailable_counter": self._unavailable_counter,
            "unavailable_cause": cause,
        }

        if self._unavailable_counter >= 5:
            self._attr_available = False

        self.async_write_ha_state()

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""

        if self.coordinator.data is None:
            self._logger.debug(
                "Data from coordinator is None",
            )
            self._set_unavailable("Data is None")
            return

        if not isinstance(self.coordinator.data, dict):
            self._logger.warning(
                "Invalid data from coordinator (sensor.%s)",
                self._attr_unique_id,
            )
            self._set_unavailable("Invalid data")
            return

        self._logger.debug(
            "Coordinator data: %s",
            self.coordinator.data,
        )

        response_data = self.coordinator.data.get(self._response_key)
        if response_data is None:
            self._logger.debug("No data for available for (%s)", self._response_key)
            self._set_unavailable("No data")
            return

        if (
            not isinstance(response_data, int)
            and not isinstance(response_data, float)
            and not isinstance(response_data, Decimal)
            and not isinstance(response_data, Enum)
            and not isinstance(response_data, str)
            and not isinstance(response_data, list)
        ):
            self._logger.warning(
                "Invalid response data type from coordinator (sensor.%s): %s has type %s",
                self._attr_unique_id,
                response_data,
                type(response_data),
            )
            self._set_unavailable("Invalid data type")
            return

        cell_num = self._cell_num
        if isinstance(response_data, list) and (
            cell_num is None or len(response_data) < cell_num
        ):
            self._set_unavailable("Invalid list length")
            return

        self._set_available()

        # Different for enum and numeric
        if isinstance(response_data, Enum):
            # Enum - matches _enum_options()'s own conversion, so the state
            # is always one of _attr_options (SensorEntity enforces this -
            # see homeassistant/components/sensor/__init__.py).
            self._attr_native_value = _snake_case(response_data.name)
        elif isinstance(response_data, list):
            assert cell_num is not None
            self._attr_native_value = response_data[cell_num - 1]
        elif self._zero_is_unknown and response_data == 0:
            self._attr_native_value = None
        else:
            # Numeric
            self._attr_native_value = response_data
        self.async_write_ha_state()
