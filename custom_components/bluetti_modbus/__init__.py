"""BLUETTI Modbus Integration"""

from __future__ import annotations

import logging
import re
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, CONF_PORT, Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryError, HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import ChildDeviceInfo, DeviceInfo
from homeassistant.helpers.typing import ConfigType

from .const import (
    BUILT_IN_BATTERY_DEV_TYPES,
    CONF_SLOTS_BEYOND_COUNT_PENDING,
    DEVICE_TYPE_DISPLAY_NAMES,
    DOMAIN,
    MANUFACTURER,
    SEPARATE_BATTERY_DEV_TYPES,
)
from .coordinator import PollingCoordinator
from .network import NETWORK_STATUS_DEV_TYPES, NetworkStatusCoordinator
from .services import async_setup_services
from .types import FullDeviceConfig as FullDeviceConfig
from .types.initial_device_config import CONF_TYPE, InitialDeviceConfig
from .vendor.bluetti_modbus_lib import PACK_INFO_FIELDS

# The switch fields the 6 -> 7 migration retires as sensors: the ones that
# existed when switches were introduced. Frozen here, so a switch added for a
# later device never changes what an old migration does.
_V6_RETIRED_SWITCH_SENSORS = ("ac_o_switch", "dc_o_switch", "g_i_switch", "g_o_switch")

PLATFORMS: list[Platform] = [
    Platform.BINARY_SENSOR,
    Platform.NUMBER,
    Platform.SELECT,
    Platform.SENSOR,
    Platform.SWITCH,
    Platform.UPDATE,
]

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the actions, which then report a missing or unloaded entry."""
    async_setup_services(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up BLUETTI Powerstation from a config entry."""

    config = FullDeviceConfig.from_dict(entry.data)

    if config is None:
        return False

    logger = logging.getLogger(f"{__name__}.{config.address}")

    logger.debug("Init BLUETTI Modbus Integration")

    # Create coordinator for polling
    logger.debug("Creating coordinator")
    try:
        coordinator = PollingCoordinator(
            hass,
            entry,
            config,
        )
    except HomeAssistantError as err:
        # Home Assistant already reaches this address over other Modbus link
        # settings, which one shared connection cannot honour.
        raise ConfigEntryError(
            translation_domain=DOMAIN,
            translation_key="link_settings_in_use",
            translation_placeholders={"error": str(err)},
        ) from err
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator

    if config.dev_type in NETWORK_STATUS_DEV_TYPES:
        # Not a first refresh: an unanswered web page must not hold up setup.
        coordinator.network = NetworkStatusCoordinator(hass, entry, config.address)
        await coordinator.network.async_refresh()

    _reconcile_config_entry_unique_id(hass, entry, coordinator)
    _follow_address(hass, entry, config.address)

    # Registered explicitly, before the platforms below create any entity:
    # its child devices (the built-in battery, the PV inputs, an S Meter's
    # phases) and the expansion packs linked by via_device_id need it in the
    # registry already.
    main_device_info = device_info(entry, coordinator)
    if main_device_info is not None:
        # Kept as the parent of its child devices.
        coordinator.device_id = (
            dr.async_get(hass)
            .async_get_or_create(
                config_entry_id=entry.entry_id, **device_info_fields(main_device_info)
            )
            .id
        )

    logger.debug("Creating entities")
    # Setup platforms
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    logger.debug("Setup done")

    return True


def _reconcile_config_entry_unique_id(
    hass: HomeAssistant, entry: ConfigEntry, coordinator: PollingCoordinator
) -> None:
    """Rename this entry's own unique_id from its IP address to its real
    device serial number, once one is known.

    HA's own documented unique_id guidance (https://developers.home-
    assistant.io/docs/entity_registry_index/, already the reasoning behind
    _unique_id_for()'s identical choice at the entity level) explicitly
    prohibits basing one on an IP address - it can change (DHCP lease
    renewal, network reconfiguration), unlike the device's own serial.
    config_flow.py already prefers the serial for a *new* entry when one is
    available at setup time; this is what reconciles an *existing* entry
    still on the older, IP-only scheme once a live read confirms one.

    S Meter is skipped entirely - it declares no serial-equivalent field
    over Modbus at all (see _modbus_identity()'s own docstring), so there is
    nothing to reconcile to here. A newly *discovered* S Meter (see
    config_flow.py's zeroconf step) gets a real, mDNS-sourced serial
    instead, from the moment its entry is created - only an S Meter added
    through the older, manual-IP-only flow stays on its IP permanently to
    reconcile.

    Self-healing, not a versioned migration step - same reasoning as
    _unique_id_for(): async_migrate_entry() has no coordinator, so it can't
    know a serial until a live read has happened, which only exists here,
    after async_config_entry_first_refresh(). A no-op once already
    reconciled, or for as long as no serial is available yet.
    """
    if coordinator.config.dev_type == "smeter":
        return
    # Only from the address: an entry already keyed on a serial keeps it, and
    # another unit answering there fails the poll instead (coordinator.py's
    # _check_same_device()).
    if entry.unique_id not in (None, coordinator.config.address):
        return
    serial = (coordinator.data or {}).get("d_serial")
    if serial is None:
        return
    hass.config_entries.async_update_entry(entry, unique_id=str(serial))


def _address_part(value: str) -> str | None:
    """The part after the address in a sub-device's "<address>-<part>" identifier."""
    head, _, tail = value.rpartition("-")
    if head and tail == "battery":
        return tail
    address, _, kind = head.rpartition("-")
    if address and (
        (kind in ("pack", "pv") and tail.isdigit()) or (kind == "phase" and tail in ("a", "b", "c"))
    ):
        return f"{kind}-{tail}"
    return None


def _is_serial_based(value: str) -> bool:
    """A sub-device's "<serial>_battery" or "<serial>_pv_<n>" identifier."""
    return value.endswith("_battery") or value.rpartition("_pv_")[2].isdigit()


def _identifier_at(identifier: tuple[str, str], address: str, unique_id: str | None) -> tuple[str, str]:
    """identifier with the address it carries, if any, replaced by address."""
    domain, value = identifier
    if domain != DOMAIN or value == unique_id or value.isdigit() or _is_serial_based(value):
        return identifier
    if part := _address_part(value):
        return (DOMAIN, f"{address}-{part}")
    # The main device's own address.
    return (DOMAIN, address)


def _follow_address(hass: HomeAssistant, entry: ConfigEntry, address: str) -> None:
    """Move this entry's device identifiers to the address it now reads.

    Most identifiers carry the address, and the registry finds a device by
    them: without this, a unit set up again at another address would get new
    devices for its phases, packs and separate battery, the old ones left
    behind with their area and name. A device whose new identifier another
    one already has is left as it is.
    """
    registry = dr.async_get(hass)
    devices = dr.async_entries_for_config_entry(registry, entry.entry_id)
    children = dr.async_child_entries_for_config_entry(registry, entry.entry_id)
    taken = {identifier for device in (*devices, *children) for identifier in device.identifiers}

    def moved(device: dr.BaseDeviceEntry) -> set[tuple[str, str]] | None:
        """The device's identifiers at address, None to leave it as it is."""
        identifiers = {
            _identifier_at(identifier, address, entry.unique_id)
            for identifier in device.identifiers
        }
        added = identifiers - device.identifiers
        if identifiers == device.identifiers or added & taken:
            return None
        taken.update(added)
        return identifiers

    for device in devices:
        if (identifiers := moved(device)) is not None:
            registry.async_update_device(device.id, new_identifiers=identifiers)
    for child in children:
        if (identifiers := moved(child)) is not None:
            registry.async_update_child_device(child.id, new_identifiers=identifiers)


_CURRENT_VERSION = 35

# The entry format of Home Assistant's built-in bluetti_modbus integration,
# which shares this domain and only reads the Balco 260.
_BUILT_IN_CONF_UNIT_ID = "unit_id"
_BUILT_IN_DEV_TYPE = "balco260"

# The 27 -> 28 step: fields no longer shown, per device type, matched as
# unique_id suffixes. The PV inputs the AC200L and EP500P profiles dropped
# (bluetti-registers 0.0.66) lose their devices in the 28 -> 29 step.
_V28_RETIRED_FIELD_SUFFIXES: dict[str, tuple[str, ...]] = {
    "fp": ("_g_o_e_total", "_pv_ac_p", "_pv_ac_e", "_d_inverter_phase_count"),
    "ac200l": ("_pv_2_i_type", "_pv_2_i_p"),
    "ep500p": ("_pv_1_i_type", "_pv_1_i_p", "_pv_1_i_v", "_pv_2_i_type", "_pv_2_i_p"),
}
_V28_RETIRED_PV_INPUTS: dict[str, tuple[int, ...]] = {"ac200l": (2,), "ep500p": (1, 2)}

# The FridgePower's inverters 2 and 3, beyond d_num_inverters (1).
_FP_SPARE_INVERTER_SUFFIXES = tuple(
    f"_d_inverter_{num}_{reading}" for num in (2, 3) for reading in ("status", "p", "v", "c")
)

# The built-in battery's b_ver_2-4 sensors, retired by the 20 -> 21 step.
_BATTERY_FIRMWARE_SLOT_SUFFIXES = ("battery_b_ver_2", "battery_b_ver_3", "battery_b_ver_4")

# The twelve Balco260 registers bluetti-registers 0.0.42 dropped from its
# profile (bluetti-modbus 0.21.0 no longer declares them): matched as
# unique_id suffixes by the 17 -> 18 migration step. The _total counterparts
# (b_time_to_full_total, pv_i_e_total, ...) end differently and do not match.
_BALCO260_DROPPED_FIELD_SUFFIXES = (
    "_b_t_avg",
    "_b_time_to_full",
    "_b_time_to_empty",
    "_d_self_consumption",
    "_g_i_p_local",
    "_ac_o_p_local",
    "_pv_ac_p_local",
    "_g_i_e_local",
    "_g_o_e_local",
    "_ac_o_e_local",
    "_pv_i_e_local",
    "_pv_ac_e_local",
)

# The fields bluetti-registers 0.0.85 left out of the Balco 500 profile
# (bluetti-modbus 0.82.0), after a real unit read 0 or another register's
# value there (bluetti-registers#68): matched as unique_id suffixes by the
# 34 -> 35 migration step. The first five were never shown on a Balco 500.
_BALCO500_DROPPED_FIELD_SUFFIXES = (
    "_d_num_battery_packs",
    "_b_soc_total",
    "_b_soh_total",
    "_b_time_to_full_total",
    "_b_time_to_empty_total",
    "_b_status",
    "_b_time_to_full",
    "_b_time_to_empty",
    "_g_1_i_c",
    "_ac_1_o_c",
    "_g_i_p_local",
    "_ac_o_p_local",
    "_g_i_e_local",
    "_ac_o_e_local",
    "_d_self_consumption",
)


def _adopt_built_in_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Take over an entry created by Home Assistant's built-in integration.

    It stores {host, port, unit_id} and no device type, at its own version. The
    numbered steps of async_migrate_entry() are about this integration's own
    earlier entries, so none of them apply: the entry goes straight to the
    current version. Its serial-keyed unique_id, and the `<serial>_<field>`
    unique_ids of its entities, are already the ones used here.

    This integration only talks to unit id 1. An entry on another one is left
    as it is, for the built-in integration to keep using.
    """
    unit_id = entry.data.get(_BUILT_IN_CONF_UNIT_ID)
    if unit_id != 1:
        logging.getLogger(__name__).error(
            "Can't take over the built-in integration's setup of %s: it uses Modbus"
            " unit id %s and this integration only uses 1. Remove that setup and add"
            " the device again",
            entry.title,
            unit_id,
        )
        return False

    data = InitialDeviceConfig(
        entry.data[CONF_HOST],
        entry.data[CONF_PORT],
        DEVICE_TYPE_DISPLAY_NAMES[_BUILT_IN_DEV_TYPE],
        _BUILT_IN_DEV_TYPE,
    )
    hass.config_entries.async_update_entry(
        entry, data=data.as_dict, version=_CURRENT_VERSION
    )
    return True


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Migrate an old config entry to the current version.

    Steps cascade through a local `version` variable rather than re-checking
    entry.version after each one and calling async_update_entry per step -
    an entry several versions behind must catch up entirely within this one
    call (HA only calls this function once per setup attempt), and relying
    on async_update_entry to mutate entry.version in place for that would
    make the cascade only as trustworthy as that side effect.

    1 -> 2: d_timestamp (S Meter, register 55112) switched to disabled by
    default (field_metadata.py), but entity_registry_enabled_default only
    applies the first time an entity is ever registered - an entry set up
    before that change already has the entity registered as enabled, and
    nothing about bumping this integration's version changes that on its
    own (confirmed against home-assistant/core's entity_registry.py:
    async_get_or_create() only passes disabled_by down the "create" path,
    never "update"). Disable it explicitly, once, here instead - and only
    if it's still enabled, so this never fights a user who re-enables it
    themselves afterward.

    2 -> 3: d_serial/d_ver_arm/d_ver_dsp (Balco260/EP2000) are no longer
    separate sensors - they feed DeviceInfo instead (see device_info()),
    matching bluetti-home-assistant's identical fix. Entities from before
    this change don't disappear on their own just because the code stops
    creating them, so remove them explicitly, once.

    3 -> 4: config_flow.py's default title used to strip every separator out
    of the address and port instead of keeping them - re.sub("[^A-Za-z0-9]+",
    "", "192.168.1.128" + "502") produced "1921681128502" instead of
    something legible. That broken title cascades into DeviceInfo.name, and
    when a sensor's own translation hasn't loaded yet, HA falls back to
    showing the device name for it - so this could show up as every
    sensor's displayed name, not just the config entry's own title. Fix it
    once here, but only if the title still matches exactly what the old code
    would have produced - never overwrite a title the user has since
    customized themselves.

    4 -> 5: "Balco260" (the product's real name is "Balco 260", two words,
    matching "S Meter") was used without a space in DEVICE_TYPE_DISPLAY_NAMES
    and therefore in every title built from it, including by the 3 -> 4 step
    above. Add the missing space, once, but only if the title still starts
    with the old unspaced prefix exactly.

    5 -> 6: config_flow.py no longer appends the serial number (or, lacking
    one, the address) to the default title - just the plain product name,
    matching how other integrations name a single device. Drop the
    now-unwanted suffix, once, but only if the title still matches exactly
    what the old code would have produced: either "<type> (<address>)", or
    "<type> " followed by nothing but digits (a serial number - not
    reconstructible exactly at migration time, since that needs a live
    device read this function doesn't have, so digits-only is the closest
    safe check without risking a coincidental match against something the
    user typed themselves).

    6 -> 7: ac_o_switch/g_i_switch/g_o_switch (Balco260's AC output/grid
    charging/grid feed-in controls) are no longer plain sensors - they're
    switch.py entities now, wherever bluetti_modbus_lib marks them
    writable=True. Entities from before this change don't disappear on their
    own just because the code stops creating them as sensors, so remove
    those old sensor entities explicitly, once - matches the 2 -> 3 step's
    identical pattern for d_serial/d_ver_arm/d_ver_dsp.

    7 -> 8: b_ver_1 (the battery's own BMS firmware version) is no longer a
    plain sensor - it joins ARM/DSP in DeviceInfo.sw_version instead (see
    _modbus_identity()), now that bluetti_modbus_lib decodes it into the
    same dotted major.minor.patch format, confirmed against real hardware
    and the BLUETTI app. Remove the old sensor entity explicitly, once -
    matches the 2 -> 3 and 6 -> 7 steps' identical pattern. b_ver_2/3/4 are
    untouched - unlike b_ver_1, their meaning isn't confirmed, so they stay
    plain sensors.

    8 -> 9: d_iot_ver (the IoT/communication module's own firmware version)
    is no longer a plain sensor - it joins ARM/DSP/BMS in
    DeviceInfo.sw_version instead, for the same reason and using the same
    dotted format as the 7 -> 8 step. Remove the old sensor entity
    explicitly, once - matches the 2 -> 3, 6 -> 7, and 7 -> 8 steps'
    identical pattern. d_iot_model/d_iot_serial are untouched - DeviceInfo
    only has one name/model/serial slot each, already taken by the main
    device's own identity.

    9 -> 10: the battery (PACK_INFO_FIELDS, Balco260's own built-in one) gets
    its own sub-device now, like BC260 packs 2..5 already had - see
    battery_device_info() and sensor.py. Its serial_number/sw_version come
    from b_serial/b_ver_1 (the battery's own identity) instead of the main
    device's d_iot_serial/d_iot_ver/d_ver_arm/d_ver_dsp - and d_iot_serial
    ("IoT SN") replaces d_serial ("Inverter SN") as the main device's own
    serial_number, since a Balco260/EP2000 exposes 3 different serials
    (inverter/battery/IoT module) and only one can be "the" device's.
    d_serial becomes a plain sensor for the first time (never one before);
    every PACK_INFO_FIELDS name except b_ver_1 (already retired at 7 -> 8)
    was a plain sensor on the main device and needs its old entity removed,
    same pattern as every step above - they're all on the battery
    sub-device now.

    10 -> 11: every entity's unique_id now includes this entry's entry_id,
    fixing a real collision between two config entries of the same device
    type (see sensor.py/switch.py/number.py/binary_sensor.py and this
    step's own comment below) - re-keys every entity already registered
    under this entry rather than enumerating field names, unlike every
    step above.

    11 -> 12: d_serial ("Inverter SN") replaces d_iot_serial ("IoT SN") as
    the main device's own serial_number/unique_id identity - reversing the
    9 -> 10 step above, now that BLUETTI support has confirmed by email
    (2026-09-06) that d_serial is "the complete device serial number" (the
    official app's own primary "Numéro de série" field is exactly the model
    name prefixed to this register's value; d_iot_serial is what the app
    itself labels as the secondary "Numéro de série carte de communication"
    - see _modbus_identity()'s own docstring). d_iot_serial becomes a plain
    sensor for the first time, same treatment the app gives it.

    Unlike every step above, this can't rename entities in place: this
    function has no live coordinator read, so it can't reconstruct the
    *old*, already-serial-based unique_id (d_iot_serial's value) any more
    than it could compute the new one - _unique_id_for()'s own self-healing
    rename only ever recognizes the entry_id-based legacy form (from before
    any serial was known at all), not a different-serial-based one. Every
    entity on affected devices is removed outright instead, letting the
    normal setup path recreate them fresh under the new scheme - a
    deliberate breaking change, called out prominently in this release's
    notes (any automation/dashboard referencing the old entity_ids needs
    updating).

    12 -> 13: d_inverter_fault/d_inverter_warning get no entity at all any
    more (see const.py's FIELDS_NOT_SHOWN for why - the library's enums only
    decode their zero member, so a real fault reads as "unknown"). Remove
    the old sensor entities explicitly, once, same as the 2 -> 3, 6 -> 7,
    7 -> 8 and 8 -> 9 steps - matched here by unique_id suffix, since the
    11 -> 12 step means those ids now start with a serial this function
    can't read offline.

    13 -> 14: pv_1_i_type/pv_2_i_type (AC500 only) switched to disabled by
    default (sensor.py, unconfirmed against real hardware - see
    bluetti-official/bluetti-modbus-tcp-slave#5), but
    entity_registry_enabled_default only applies the first time an entity is
    ever registered - same class of issue as the 1 -> 2 step above. AC500
    only ever shipped on the beta track before this version existed, so
    real installs migrating in from there may already have these enabled;
    disable them explicitly, once, for dev_type == "ac500" entries only -
    same guard as the 1 -> 2 step (never fights a user who re-enables them
    themselves afterward, and a no-op if a beta install already had them
    disabled).

    14 -> 15: pv_i_p_local switched to disabled by default
    (field_metadata.py) - on a single-inverter system it duplicates
    pv_i_p_total, as reported on a real AC500 (#92). Same
    first-registration-only caveat as the 1 -> 2 and 13 -> 14 steps, so
    disable it explicitly here too. Guarded to dev_type == "ac500", where
    every install came off the beta track with it enabled and the
    duplication was actually reported - on a Balco260 the same field may be
    carrying readings someone already built on, and nothing says it is
    redundant there.

    15 -> 16: g_i_p_local/ac_o_p_local have been disabled by default since
    the 2026-09-06 real-hardware finding (field_metadata.py's
    _POWER_DISABLED), but nothing ever migrated the entries that already had
    them registered - so an install predating that change still shows them,
    which is the other half of #92: on the reporter's AC500 "Grid Input
    Power" reads the same as "Total Grid Input Power", per-inverter and
    system-wide being the same thing on a single-inverter system. Same
    dev_type == "ac500" guard and same reasoning as the 14 -> 15 step: on a
    Balco260 these read a permanent 0 rather than a duplicate, and a
    multi-inverter one might still be the case where they carry the real
    breakdown, so leave those entries alone rather than disabling an entity
    their owner may have deliberately kept.

    16 -> 17: b_t_avg, b_time_to_full, b_time_to_empty, d_self_consumption,
    pv_ac_p_local, pv_ac_e_local and pv_i_e_local switched to disabled by
    default (field_metadata.py) - a flat 0 on a real Balco260 over 11 days
    while the reading each stands for was available elsewhere. Same
    first-registration-only caveat as every step above, so disable them
    explicitly here. Guarded to dev_type == "balco260": that is the only
    device this was observed on, and on AC500 pv_i_e_local is the only
    cumulative PV energy reading (sensor.py keeps it enabled there).

    17 -> 18: those seven plus the five "(Single)" fields the 15 -> 16 step
    left alone (g_i_p_local, ac_o_p_local, g_i_e_local, g_o_e_local,
    ac_o_e_local) are gone from the Balco260 profile altogether -
    bluetti-registers 0.0.42, after BLUETTI confirmed none of them is
    supported on this device - so the vendored library no longer declares
    them and no entity is created for them. Remove their registry entries
    (_BALCO260_DROPPED_FIELD_SUFFIXES), or they would linger as
    permanently unavailable. Balco260 only: the other models still declare
    the fields.

    18 -> 19: the EP500Pro's dev_type is "ep500p" (the device's own type
    string, as AC200L's is), not the "ep500pro" 0.0.74 stored - that
    version only ever offered it behind EP500PRO_CONFIRMED, so the only
    entries carrying the old value are testers' who flipped the flag by
    hand; rewrite entry.data so their entry keeps loading instead of
    failing on a dev_type get_device() no longer knows.

    19 -> 20: entities numbered beyond the count the unit reports (phases,
    inverters, PV inputs, firmware slots - see sensor.py's _SLOT_GROUPS) are
    now created disabled. Existing installs have them registered as enabled,
    and the counts are only known after the first poll, so this step only
    flags the entry; the sensor platform disables them once and clears the
    flag (sensor.py's _disable_registered_beyond_count()).

    20 -> 21: the built-in battery's firmware slots b_ver_2-4 now join
    b_ver_1 on its device page (battery_firmware()) instead of being
    sensors. Remove the battery sub-device's registry entries for them,
    matched by the "battery_" its unique_ids carry - the BC260 expansion
    packs keep theirs.

    21 -> 22: d_hw_ver (EP2000) switched to disabled by default
    (field_metadata.py) - it reads empty on every unit seen, like the rest
    of its block. Same first-registration-only caveat as the 1 -> 2 step,
    so disable it explicitly here, EP2000 entries only.

    22 -> 23: g_i_switch (EP500P, grid charging) is writable now, so it is a
    switch entity instead of a read-only sensor. The switch reuses the same
    unique_id in the switch domain; remove the old sensor entry, EP500P
    entries only - same pattern as the 6 -> 7 step.

    27 -> 28: b_type is no sensor any more (BATTERY_FIELDS_NOT_SHOWN), nor
    the fields in _V28_RETIRED_FIELD_SUFFIXES: remove their entries. The
    FridgePower's inverters 2 and 3 are beyond d_num_inverters now: disable
    them.

    28 -> 29: remove the child devices of the PV inputs gone from a profile
    (_V28_RETIRED_PV_INPUTS). The 27 -> 28 step meant to, but looked them up
    among the main devices only.

    34 -> 35: the fields gone from the Balco 500 profile
    (_BALCO500_DROPPED_FIELD_SUFFIXES) have no entity any more: remove their
    entries, Balco 500 entries only.
    """
    version = entry.version
    if version >= _CURRENT_VERSION:
        return True

    if CONF_HOST in entry.data:
        return _adopt_built_in_entry(hass, entry)

    config = FullDeviceConfig.from_dict(entry.data)
    registry = er.async_get(hass)
    new_title: str | None = None

    if version == 1:
        if config is not None and config.dev_type == "smeter":
            unique_id = get_unique_id(f"{entry.title} d_timestamp")
            entity_id = registry.async_get_entity_id("sensor", DOMAIN, unique_id)
            if entity_id is not None:
                existing = registry.async_get(entity_id)
                if existing is not None and existing.disabled_by is None:
                    registry.async_update_entity(
                        entity_id, disabled_by=er.RegistryEntryDisabler.INTEGRATION
                    )
        version = 2

    if version == 2:
        # Frozen to exactly what was true when this step was written - not
        # FIELDS_SHOWN_VIA_DEVICE_INFO, whose live contents have since
        # changed (b_ver_1 moved to the battery sub-device at the 7 -> 8
        # step, d_serial dropped and d_iot_serial added at 9 -> 10) in ways
        # this historical step was never about.
        if config is not None and config.dev_type in ("balco260", "ep2000"):
            for field_name in ("d_serial", "d_ver_arm", "d_ver_dsp"):
                unique_id = get_unique_id(f"{entry.title} {field_name}")
                entity_id = registry.async_get_entity_id("sensor", DOMAIN, unique_id)
                if entity_id is not None:
                    registry.async_remove(entity_id)
        version = 3

    if version == 3:
        if config is not None:
            old_default = re.sub(
                "[^A-Za-z0-9]+", "", config.address + str(config.port)
            )
            if entry.title == old_default:
                display_type = DEVICE_TYPE_DISPLAY_NAMES.get(
                    config.dev_type, config.dev_type
                )
                new_title = f"{display_type} ({config.address})"
        version = 4

    if version == 4:
        # A cascading entry (version was 3 a moment ago) already has its new
        # title in new_title, not yet on entry.title - check that instead.
        title_to_check = new_title if new_title is not None else entry.title
        if title_to_check.startswith("Balco260 "):
            new_title = "Balco 260 " + title_to_check[len("Balco260 ") :]
        version = 5

    if version == 5:
        title_to_check = new_title if new_title is not None else entry.title
        if config is not None:
            display_type = DEVICE_TYPE_DISPLAY_NAMES.get(
                config.dev_type, config.dev_type
            )
            prefix = f"{display_type} "
            if title_to_check == f"{display_type} ({config.address})" or (
                title_to_check.startswith(prefix)
                and title_to_check[len(prefix) :].isdigit()
            ):
                new_title = display_type
        version = 6

    if version == 6:
        if config is not None and config.dev_type in ("balco260", "ep2000"):
            for field_name in _V6_RETIRED_SWITCH_SENSORS:
                unique_id = get_unique_id(f"{entry.title} {field_name}")
                entity_id = registry.async_get_entity_id("sensor", DOMAIN, unique_id)
                if entity_id is not None:
                    registry.async_remove(entity_id)
        version = 7

    if version == 7:
        if config is not None and config.dev_type in ("balco260", "ep2000"):
            unique_id = get_unique_id(f"{entry.title} b_ver_1")
            entity_id = registry.async_get_entity_id("sensor", DOMAIN, unique_id)
            if entity_id is not None:
                registry.async_remove(entity_id)
        version = 8

    if version == 8:
        if config is not None and config.dev_type in ("balco260", "ep2000"):
            unique_id = get_unique_id(f"{entry.title} d_iot_ver")
            entity_id = registry.async_get_entity_id("sensor", DOMAIN, unique_id)
            if entity_id is not None:
                registry.async_remove(entity_id)
        version = 9

    if version == 9:
        if config is not None and config.dev_type in ("balco260", "ep2000"):
            unique_id = get_unique_id(f"{entry.title} d_iot_serial")
            entity_id = registry.async_get_entity_id("sensor", DOMAIN, unique_id)
            if entity_id is not None:
                registry.async_remove(entity_id)
            # Every PACK_INFO_FIELDS name except b_ver_1 (already retired at
            # the 7 -> 8 step) was a plain sensor on the main device -
            # they're all battery sub-device sensors now (see
            # battery_device_info() and sensor.py).
            for field_name in PACK_INFO_FIELDS:
                if field_name == "b_ver_1":
                    continue
                unique_id = get_unique_id(f"{entry.title} {field_name}")
                entity_id = registry.async_get_entity_id("sensor", DOMAIN, unique_id)
                if entity_id is not None:
                    registry.async_remove(entity_id)
        version = 10

    if version == 10:
        # Every entity's unique_id now includes entry.entry_id (see
        # sensor.py/switch.py/number.py/binary_sensor.py) - two config
        # entries for the same device type default to the same title (see
        # config_flow.py's own comment on why), which made every field's
        # unique_id collide across them: a second Balco260 confirmed on
        # real hardware got a device with zero entities, all silently
        # rejected ("does not generate unique IDs") because the first
        # already claimed every one of them.
        #
        # Generic re-key rather than enumerating field names like every
        # step above - this one doesn't need to know what fields exist,
        # only that every entity already registered under this entry needs
        # entry_id prepended to what's already there. The startswith guard
        # makes it safe to run again if this step is ever replayed.
        prefix = get_unique_id(entry.entry_id)
        for entity_entry in er.async_entries_for_config_entry(registry, entry.entry_id):
            if not entity_entry.unique_id.startswith(f"{prefix}_"):
                registry.async_update_entity(
                    entity_entry.entity_id,
                    new_unique_id=f"{prefix}_{entity_entry.unique_id}",
                )
        version = 11

    if version == 11:
        # d_serial replaces d_iot_serial as the main device's identity
        # source (see this function's own docstring and _modbus_identity())
        # - every entity's unique_id on Balco260/EP2000 is derived from it
        # (see _unique_id_for()), so this isn't just about d_serial's own
        # entity. No live coordinator read here means no way to recompute
        # the old (d_iot_serial-based) unique_id to rename from - wipe every
        # entity on affected devices instead and let normal setup recreate
        # them fresh under the new scheme. S Meter never declares either
        # field, so it's untouched.
        if config is not None and config.dev_type in ("balco260", "ep2000"):
            for entity_entry in er.async_entries_for_config_entry(registry, entry.entry_id):
                registry.async_remove(entity_entry.entity_id)
        version = 12

    if version == 12:
        # d_inverter_fault/d_inverter_warning get no entity at all now (see
        # const.py's FIELDS_NOT_SHOWN) - remove the ones already registered.
        # Matched by unique_id suffix rather than rebuilt from the field
        # name like the 8 -> 9 and 9 -> 10 steps above: since the 11 -> 12
        # step those ids start with the device's own serial, which this
        # function can't know without a live read. get_unique_id() slugifies
        # "{identity} {device name} {field}", so the field name is always
        # the trailing component. S Meter declares neither field, same as
        # the 8 -> 9, 9 -> 10 and 11 -> 12 steps above.
        if config is not None and config.dev_type in ("balco260", "ep2000"):
            for entity_entry in er.async_entries_for_config_entry(registry, entry.entry_id):
                if entity_entry.unique_id.endswith(
                    ("_d_inverter_fault", "_d_inverter_warning")
                ):
                    registry.async_remove(entity_entry.entity_id)
        version = 13

    if version == 13:
        # pv_1_i_type/pv_2_i_type unique_id for the main device, no
        # sub-device involved - matched by unique_id suffix rather than
        # rebuilt from the field name, same reasoning as the 12 -> 13 step
        # above (get_unique_id() slugifies "{identity} {device name}
        # {field}", so the field name is always the trailing component,
        # regardless of which identity scheme a real AC500 install
        # migrating in from the beta track happens to already be on).
        if config is not None and config.dev_type == "ac500":
            for entity_entry in er.async_entries_for_config_entry(registry, entry.entry_id):
                if (
                    entity_entry.unique_id.endswith(("_pv_1_i_type", "_pv_2_i_type"))
                    and entity_entry.disabled_by is None
                ):
                    registry.async_update_entity(
                        entity_entry.entity_id,
                        disabled_by=er.RegistryEntryDisabler.INTEGRATION,
                    )
        version = 14

    if version == 14:
        # Matched by unique_id suffix for the same reason as the 12 -> 13 and
        # 13 -> 14 steps above.
        if config is not None and config.dev_type == "ac500":
            for entity_entry in er.async_entries_for_config_entry(registry, entry.entry_id):
                if (
                    entity_entry.unique_id.endswith("_pv_i_p_local")
                    and entity_entry.disabled_by is None
                ):
                    registry.async_update_entity(
                        entity_entry.entity_id,
                        disabled_by=er.RegistryEntryDisabler.INTEGRATION,
                    )
        version = 15

    if version == 15:
        # The two AC500 declares of the per-inverter family disabled on
        # 2026-09-06; matched by unique_id suffix for the same reason as the
        # 12 -> 13 through 14 -> 15 steps above.
        if config is not None and config.dev_type == "ac500":
            for entity_entry in er.async_entries_for_config_entry(registry, entry.entry_id):
                if (
                    entity_entry.unique_id.endswith(("_g_i_p_local", "_ac_o_p_local"))
                    and entity_entry.disabled_by is None
                ):
                    registry.async_update_entity(
                        entity_entry.entity_id,
                        disabled_by=er.RegistryEntryDisabler.INTEGRATION,
                    )
        version = 16

    if version == 16:
        # Matched by unique_id suffix for the same reason as the 12 -> 13
        # through 15 -> 16 steps above. b_t_avg and the two pack times sit
        # on the battery sub-device, whose unique_ids still end in the
        # field name.
        if config is not None and config.dev_type == "balco260":
            for entity_entry in er.async_entries_for_config_entry(registry, entry.entry_id):
                if (
                    entity_entry.unique_id.endswith(
                        (
                            "_b_t_avg",
                            "_b_time_to_full",
                            "_b_time_to_empty",
                            "_d_self_consumption",
                            "_pv_ac_p_local",
                            "_pv_ac_e_local",
                            "_pv_i_e_local",
                        )
                    )
                    and entity_entry.disabled_by is None
                ):
                    registry.async_update_entity(
                        entity_entry.entity_id,
                        disabled_by=er.RegistryEntryDisabler.INTEGRATION,
                    )
        version = 17

    if version == 17:
        if config is not None and config.dev_type == "balco260":
            for entity_entry in er.async_entries_for_config_entry(registry, entry.entry_id):
                if entity_entry.unique_id.endswith(_BALCO260_DROPPED_FIELD_SUFFIXES):
                    registry.async_remove(entity_entry.entity_id)
        version = 18

    new_data: dict[str, Any] | None = None
    if version == 18:
        if config is not None and config.dev_type == "ep500pro":
            new_data = {**entry.data, CONF_TYPE: "ep500p"}
        version = 19

    if version == 19:
        new_data = {**(new_data or entry.data), CONF_SLOTS_BEYOND_COUNT_PENDING: True}
        version = 20

    if version == 20:
        if config is not None and config.dev_type in BUILT_IN_BATTERY_DEV_TYPES:
            for entity_entry in er.async_entries_for_config_entry(registry, entry.entry_id):
                if entity_entry.unique_id.endswith(_BATTERY_FIRMWARE_SLOT_SUFFIXES):
                    registry.async_remove(entity_entry.entity_id)
        version = 21

    if version == 21:
        if config is not None and config.dev_type == "ep2000":
            for entity_entry in er.async_entries_for_config_entry(registry, entry.entry_id):
                if (
                    entity_entry.unique_id.endswith("_d_hw_ver")
                    and entity_entry.disabled_by is None
                ):
                    registry.async_update_entity(
                        entity_entry.entity_id,
                        disabled_by=er.RegistryEntryDisabler.INTEGRATION,
                    )
        version = 22

    if version == 22:
        if config is not None and config.dev_type == "ep500p":
            for entity_entry in er.async_entries_for_config_entry(registry, entry.entry_id):
                if entity_entry.domain == "sensor" and entity_entry.unique_id.endswith(
                    "_g_i_switch"
                ):
                    registry.async_remove(entity_entry.entity_id)
        version = 23

    if version == 23:
        # The EP2000's grid feed-in switch took a write on a real unit
        # (bluetti-registers#42): the read-only sensor gives way to the switch.
        if config is not None and config.dev_type == "ep2000":
            for entity_entry in er.async_entries_for_config_entry(registry, entry.entry_id):
                if entity_entry.domain == "sensor" and entity_entry.unique_id.endswith(
                    "_g_o_switch"
                ):
                    registry.async_remove(entity_entry.entity_id)
        version = 24

    if version == 24:
        # The Apex 300's grid charging switch took a write on a real unit
        # (bluetti-registers#49): the read-only sensor gives way to the switch.
        if config is not None and config.dev_type == "pa030":
            for entity_entry in er.async_entries_for_config_entry(registry, entry.entry_id):
                if entity_entry.domain == "sensor" and entity_entry.unique_id.endswith(
                    "_g_i_switch"
                ):
                    registry.async_remove(entity_entry.entity_id)
        version = 25

    if version == 25:
        # The Apex 300's grid charging switch has no effect after all
        # (bluetti-registers#49): the switch gives way to the read-only sensor.
        if config is not None and config.dev_type == "pa030":
            for entity_entry in er.async_entries_for_config_entry(registry, entry.entry_id):
                if entity_entry.domain == "switch" and entity_entry.unique_id.endswith(
                    "_g_i_switch"
                ):
                    registry.async_remove(entity_entry.entity_id)
        version = 26

    if version == 26:
        # The Apex 300's grid charging switch works in the Custom working
        # mode (bluetti-registers#49): the read-only sensor gives way to the
        # switch again.
        if config is not None and config.dev_type == "pa030":
            for entity_entry in er.async_entries_for_config_entry(registry, entry.entry_id):
                if entity_entry.domain == "sensor" and entity_entry.unique_id.endswith(
                    "_g_i_switch"
                ):
                    registry.async_remove(entity_entry.entity_id)
        version = 27

    if version == 27:
        if config is not None:
            retired = ("_b_type", *_V28_RETIRED_FIELD_SUFFIXES.get(config.dev_type, ()))
            for entity_entry in er.async_entries_for_config_entry(registry, entry.entry_id):
                if entity_entry.domain != "sensor":
                    continue
                if entity_entry.unique_id.endswith(retired):
                    registry.async_remove(entity_entry.entity_id)
                elif (
                    config.dev_type == "fp"
                    and entity_entry.unique_id.endswith(_FP_SPARE_INVERTER_SUFFIXES)
                    and entity_entry.disabled_by is None
                ):
                    registry.async_update_entity(
                        entity_entry.entity_id,
                        disabled_by=er.RegistryEntryDisabler.INTEGRATION,
                    )
        version = 28

    if version == 28:
        # The retired PV inputs' devices are child devices, which the 27 -> 28
        # step looked up among the main devices only and so never removed.
        if config is not None:
            device_registry = dr.async_get(hass)
            for input_num in _V28_RETIRED_PV_INPUTS.get(config.dev_type, ()):
                device = device_registry.async_get_child_device_by_identifier(
                    (DOMAIN, f"{config.address}-pv-{input_num}"), entry.entry_id
                )
                if device is not None:
                    device_registry.async_remove_device(device.id)
        version = 29

    if version == 29:
        # The EP2000's AC output switch took a write on a real unit
        # (bluetti-registers#42): the read-only sensor gives way to the switch.
        if config is not None and config.dev_type == "ep2000":
            for entity_entry in er.async_entries_for_config_entry(registry, entry.entry_id):
                if entity_entry.domain == "sensor" and entity_entry.unique_id.endswith(
                    "_ac_o_switch"
                ):
                    registry.async_remove(entity_entry.entity_id)
        version = 30

    if version == 30:
        # The EP2000's grid charging switch and SoC limits took writes on a
        # real unit (bluetti-registers#42): the read-only sensors give way.
        if config is not None and config.dev_type == "ep2000":
            for entity_entry in er.async_entries_for_config_entry(registry, entry.entry_id):
                if entity_entry.domain == "sensor" and entity_entry.unique_id.endswith(
                    ("_g_i_switch", "_b_soc_low", "_b_soc_high")
                ):
                    registry.async_remove(entity_entry.entity_id)
        version = 31

    if version == 31:
        # The Balco 500's SoC limits took writes on a real unit: the
        # read-only sensors give way to the numbers.
        if config is not None and config.dev_type == "balco500":
            for entity_entry in er.async_entries_for_config_entry(registry, entry.entry_id):
                if entity_entry.domain == "sensor" and entity_entry.unique_id.endswith(
                    ("_b_soc_low", "_b_soc_high")
                ):
                    registry.async_remove(entity_entry.entity_id)
        version = 32

    if version == 32:
        # The Balco 500's system switch, grid feed-in switch and working mode
        # took writes on a real unit: the read-only sensors give way to the
        # switches and the select.
        if config is not None and config.dev_type == "balco500":
            for entity_entry in er.async_entries_for_config_entry(registry, entry.entry_id):
                if entity_entry.domain == "sensor" and entity_entry.unique_id.endswith(
                    ("_ac_o_switch", "_g_o_switch", "_d_working_mode")
                ):
                    registry.async_remove(entity_entry.entity_id)
        version = 33

    if version == 33:
        # The Apex 300's pack count is not shown any more (PA030_FIELDS_NOT_SHOWN).
        if config is not None and config.dev_type == "pa030":
            for entity_entry in er.async_entries_for_config_entry(registry, entry.entry_id):
                if entity_entry.domain == "sensor" and entity_entry.unique_id.endswith(
                    "_d_num_battery_packs"
                ):
                    registry.async_remove(entity_entry.entity_id)
        version = 34

    if version == 34:
        if config is not None and config.dev_type == "balco500":
            for entity_entry in er.async_entries_for_config_entry(registry, entry.entry_id):
                if entity_entry.unique_id.endswith(_BALCO500_DROPPED_FIELD_SUFFIXES):
                    registry.async_remove(entity_entry.entity_id)
        version = 35

    updates: dict[str, Any] = {"version": version}
    if new_title is not None:
        updates["title"] = new_title
    if new_data is not None:
        updates["data"] = new_data
    hass.config_entries.async_update_entry(entry, **updates)

    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""

    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)

    if unloaded:
        coordinator: PollingCoordinator = entry.runtime_data
        # Home Assistant releases this entry's hold on the shared Modbus
        # connection itself once the unload completes (see the coordinator).
        await coordinator.async_shutdown()
        network = getattr(coordinator, "network", None)
        if isinstance(network, NetworkStatusCoordinator):
            await network.async_shutdown()

    return unloaded


def _modbus_identity(coordinator: PollingCoordinator | None) -> tuple[str | None, str | None]:
    """(serial_number, sw_version) from d_serial/d_iot_ver/d_ver_arm/
    d_ver_dsp, if read yet.

    d_serial (the inverter's own serial number, per the official register
    spec's "Inverter SN" abbreviation) is what DeviceInfo.serial_number
    uses - not d_iot_serial (the IoT/communication module's own "IoT SN")
    or b_serial (the battery's own "Pack SN", now the battery sub-device's
    own identity - see battery_device_info()). BLUETTI support confirmed by
    email (2026-09-06) that d_serial is "the complete device serial
    number": the official app's own primary, unqualified "Numéro de série"
    field (distinct from its secondary "Numéro de série carte de
    communication", which is d_iot_serial) is exactly the device model name
    prefixed to this register's decoded value (e.g.
    "Balco2602611110033917" - the model name isn't repeated here since
    DeviceInfo.model already carries it separately). d_iot_serial previously
    held this slot (see git history) - demoted to a plain sensor now,
    matching how the app itself treats it as secondary rather than dropping
    it. (None, None) before the coordinator's first successful refresh, or
    if no coordinator is given (e.g. S Meter, which doesn't declare these
    fields at all).

    The built-in battery's firmware (battery_firmware(), "BMS v...") comes
    last when that battery is a child device, which has no firmware of its
    own; a battery that is a device of its own (SEPARATE_BATTERY_DEV_TYPES)
    keeps it on its own page instead.

    AC500 exception: it doesn't declare d_iot_ver at all (real hardware
    confirmed this field is simply absent, see bluetti-official/bluetti-
    modbus-tcp-slave#5) - only a field this device actually declares gets a
    segment below, omitted entirely otherwise, rather than a permanent "v?"
    placeholder (real hardware regression: AC500 showed "IoT v?" on every
    single poll before this). d_serial itself needs no AC500-specific
    handling - every device already uses it uniformly, above.
    """
    if coordinator is None:
        return None, None
    data = coordinator.data or {}
    serial = data.get("d_serial")
    iot = data.get("d_iot_ver")
    arm = data.get("d_ver_arm")
    dsp = data.get("d_ver_dsp")
    serial_number = str(serial) if serial is not None else None
    segments = []
    if iot is not None:
        segments.append(f"IoT v{iot}")
    if arm is not None:
        segments.append(f"ARM v{arm}")
    if dsp is not None:
        segments.append(f"DSP v{dsp}")
    if battery_is_child_device(coordinator.config.dev_type):
        bms = battery_firmware(data)
        if bms is not None:
            segments.append(bms)
    sw_version = ", ".join(segments) if segments else None
    return serial_number, sw_version


def _unique_id_for(
    coordinator: PollingCoordinator,
    device_name: str | None,
    response_key: str,
    domain: str,
    *,
    pack_num: int | None = None,
    cell_num: int | None = None,
) -> str:
    """This entity's unique_id - a real device serial number read directly
    from the device over Modbus, for this entity's own physical sub-device,
    when one is available, else this config entry's own entry_id.

    Per https://developers.home-assistant.io/docs/entity_registry_index/,
    HA's own documented unique_id guidance ranks a device's serial number
    above a config entry ID (a "last resort" when no better identifier is
    available) - and explicitly prohibits basing it on a device name (this
    integration's own original scheme, fixed by the 10 -> 11 migration
    below) or an IP address. A serial number also survives this config
    entry itself being deleted and re-added (restoring an HA backup, moving
    to a new HA instance) - entry_id does not, since HA generates a fresh
    one for every new entry.

    Not every model's own Modbus register schema (see bluetti_modbus_lib's
    devices/*.py, this integration's vendored per-device-type field maps)
    declares a serial for every sub-device - S Meter never does at all, see
    _modbus_identity()'s own docstring - and even where one is declared,
    this only sees it once a live read has actually populated
    coordinator.data. Either way, this always falls back to entry_id when
    the relevant serial isn't known (yet, or ever), matching HA's own
    documented "last resort" framing exactly.

    Self-healing, not a versioned migration step: async_migrate_entry() has
    no coordinator, so it can't know a serial until a live read has
    happened - this runs instead every time an entity is constructed
    (already after the coordinator's first refresh, see async_setup_entry),
    and if this entity was still registered under the older, entry_id-only
    scheme (this integration's 0.0.31) and a serial is now known, renames it
    in place so it keeps its history instead of getting a second,
    disconnected entity_id. A no-op once already reconciled, or for as long
    as no serial is available yet.

    The main device's own identity source switched from d_iot_serial to
    d_serial (see _modbus_identity()'s own docstring for why) - this
    self-healing rename only ever looks for the *entry_id-based* legacy
    unique_id, not a *different-serial-based* one, so it can't seamlessly
    carry over an already-reconciled d_iot_serial-based unique_id to the new
    d_serial-based one. The 11 -> 12 migration handles that transition by
    removing every entity on affected devices outright rather than
    computing an unknowable-offline old unique_id - a deliberate, called-out
    breaking change (see that step's own comment and this release's notes).
    """
    data = coordinator.data or {}
    if pack_num is not None:
        serial = data.get(f"pack_{pack_num}_b_serial")
    elif response_key in PACK_INFO_FIELDS:
        serial = data.get("b_serial")
    else:
        serial = data.get("d_serial")
    identity = str(serial) if serial is not None else coordinator.config_entry.entry_id

    # The name of the device the entity sits on, as the older schemes below
    # spelled it - for the built-in battery, battery_device_name(), which it
    # keeps as a child device.
    name = device_name
    suffix = f"{response_key} {cell_num}" if cell_num is not None else response_key
    named_unique_id = get_unique_id(f"{identity} {name} {suffix}")

    # The scheme Home Assistant's built-in bluetti_modbus uses, the device
    # serial then the field: an entity keeps its entity_id and history when
    # an entry moves between the two. Packs, cells and devices with no
    # serial (an S Meter) keep the named scheme above.
    d_serial = data.get("d_serial")
    if pack_num is None and cell_num is None and d_serial not in (None, 0, ""):
        new_unique_id = f"{d_serial}_{response_key}"
    else:
        new_unique_id = named_unique_id

    legacy_unique_ids = [named_unique_id]
    if serial is not None:
        legacy_unique_ids.append(
            get_unique_id(f"{coordinator.config_entry.entry_id} {name} {suffix}")
        )
    legacy_unique_ids = [uid for uid in legacy_unique_ids if uid != new_unique_id]
    if legacy_unique_ids:
        registry = er.async_get(coordinator.hass)
        if registry.async_get_entity_id(domain, DOMAIN, new_unique_id) is None:
            for legacy_unique_id in legacy_unique_ids:
                entity_id = registry.async_get_entity_id(domain, DOMAIN, legacy_unique_id)
                if entity_id is not None:
                    registry.async_update_entity(entity_id, new_unique_id=new_unique_id)
                    break

    return new_unique_id


def device_info(
    entry: ConfigEntry, coordinator: PollingCoordinator | None = None
) -> DeviceInfo | None:
    """Device info.

    coordinator is only needed to fill in serial_number/sw_version (from
    d_iot_serial/d_iot_ver/d_ver_arm/d_ver_dsp) - omit it for a per-entity DeviceInfo dict
    (sensor.py/binary_sensor.py/number.py), where entity_platform only ever
    applies the keys actually present, so leaving these two out there never
    overwrites what async_setup_entry's own main-device registration
    already set with a coordinator.
    """
    config = FullDeviceConfig.from_dict(entry.data)

    if config is None:
        return None

    identifiers = {(DOMAIN, config.address)}
    # The identifier Home Assistant's built-in bluetti_modbus gives the same
    # unit, its serial: the device is found again when an entry moves.
    if entry.unique_id not in (None, config.address):
        identifiers.add((DOMAIN, str(entry.unique_id)))
    info = DeviceInfo(
        identifiers=identifiers,
        name=entry.title,
        manufacturer=MANUFACTURER,
        model=DEVICE_TYPE_DISPLAY_NAMES.get(config.dev_type, config.dev_type),
        # The device's own local web server, the same one Modbus TCP has to
        # be enabled through in the first place - see the README's setup
        # steps. Port 80: the Modbus port (config.port) is a different,
        # unrelated service on the same device.
        configuration_url=f"http://{config.address}",
    )

    # Only set when actually known (coordinator given and already read at
    # least once) - a field set to None would overwrite what the main device
    # registration already set, see this function's docstring.
    serial_number, sw_version = _modbus_identity(coordinator)
    # S Meter has no serial-equivalent Modbus register at all (see
    # _modbus_identity()'s own docstring), so it never gets one this way -
    # config.serial is its only possible source, learned once from zeroconf
    # discovery's own mDNS instance name (see async_step_zeroconf in
    # config_flow.py) and stored in the config entry at creation time.
    # Every other device type already gets a live one above and never has
    # config.serial set at all, so this never overrides a real Modbus read.
    if serial_number is None:
        serial_number = config.serial
    # Same reasoning as config.serial above, but for firmware - S Meter's
    # only source is a one-time, best-effort WebSocket query made during
    # zeroconf discovery (see smeter_ws.py), not a live Modbus read, so this
    # can go stale after a firmware update - see config.firmware_version's
    # own docstring.
    if sw_version is None:
        sw_version = config.firmware_version
    set_known_identity(info, serial_number=serial_number, sw_version=sw_version)

    return info


# Device infos are TypedDicts, plain dicts, up to Home Assistant 2026.10 and
# dataclasses from 2026.11, whose dict-style access warns from 2026.12 and
# stops working in 2027.12. These three handle both.


def set_known_identity(
    info: DeviceInfo, *, serial_number: str | None, sw_version: str | None
) -> None:
    """Set the serial number and firmware that are known, leave the others unset."""
    if isinstance(info, dict):
        if serial_number is not None:
            info["serial_number"] = serial_number
        if sw_version is not None:
            info["sw_version"] = sw_version
        return
    if serial_number is not None:
        info.serial_number = serial_number
    if sw_version is not None:
        info.sw_version = sw_version


def device_info_name(info: DeviceInfo | ChildDeviceInfo) -> str | None:
    """The name a device info sets, None when it sets none."""
    if isinstance(info, dict):
        return info.get("name")
    name = info.name
    return name if isinstance(name, str) else None


def device_info_fields(info: DeviceInfo) -> dict[str, Any]:
    """The fields a device info sets, as async_get_or_create() takes them."""
    if isinstance(info, dict):
        return dict(info)
    return info.as_dict()


def phase_device_name(entry: ConfigEntry, phase: str) -> str:
    """The name an S Meter phase's device was registered under.

    A child device is named by its translation instead, but the phase's
    entity unique_ids carry this name (see _unique_id_for()).
    """
    return f"{entry.title} Phase {phase.upper()}"


def phase_device_info(
    address: str, coordinator: PollingCoordinator, phase: str
) -> ChildDeviceInfo:
    """Device info for one of an S Meter's phases ('a'/'b'/'c'), a child device.

    A phase is a logical part of the meter, with no serial, model or
    firmware of its own, so a child device of the main one, as each PV
    input is (pv_input_device_info()). Its identifier is the one the phase
    had as a device of its own, linked by via_device: the registry finds
    that device and converts it in place, keeping its id, area and custom
    name.
    """
    # Set by async_setup_entry() before the platforms, which are the only
    # callers.
    assert coordinator.device_id is not None
    return ChildDeviceInfo(
        identifiers={(DOMAIN, f"{address}-phase-{phase}")},
        parent_device_id=coordinator.device_id,
        translation_key="phase",
        translation_placeholders={"phase": phase.upper()},
    )


def sub_device_model(b_type: Any, dev_type: str) -> str:
    """The model a battery or pack sub-device shows on the Devices page.

    Its own b_type when that says something the device's name does not - an
    EP2000's battery reports "HV800", a Balco 260's expansion packs "BC260" -
    and the device's name otherwise: a Balco 260's built-in battery reports
    "Balco260", which adds nothing to "Balco 260". Compared without case,
    spaces, hyphens or underscores, against both the name and the type
    string; an empty or unread b_type keeps the name.
    """
    name = DEVICE_TYPE_DISPLAY_NAMES.get(dev_type, dev_type)
    if not isinstance(b_type, str) or not b_type.strip():
        return name

    def _key(value: str) -> str:
        return re.sub(r"[\s_-]", "", value).lower()

    if _key(b_type) in {_key(name), _key(dev_type)}:
        return name
    return b_type.strip()


# Expansion batteries stacked under one controller, counted from the cells
# the controller reports: an EP2000 battery is an HV800 controller over 2-7
# B700 packs of 32 cells each (EP2000 user manual, ch. 11) - 96 cells on a
# 320 V stack with 48 sensors is three, 224 cells at 754 V is seven.
STACKED_BATTERIES: dict[str, tuple[str, int, range]] = {
    "ep2000": ("B700", 32, range(2, 8)),
}


def stacked_battery_model(model: str, dev_type: str, cell_count: Any) -> str:
    """The battery sub-device's model, with its stacked packs when it has them.

    "HV800 + 3 × B700" on an EP2000 reporting 96 cells; the plain model when
    the count is unread, does not divide into whole packs, or falls outside
    the range the manual allows.
    """
    stack = STACKED_BATTERIES.get(dev_type)
    if stack is None or not isinstance(cell_count, int) or isinstance(cell_count, bool):
        return model
    pack, cells_per_pack, allowed = stack
    count, rest = divmod(cell_count, cells_per_pack)
    if rest or count not in allowed:
        return model
    return f"{model} + {count} × {pack}"


def pack_device_info(
    hass: HomeAssistant,
    entry: ConfigEntry,
    pack_num: int,
    coordinator: PollingCoordinator | None = None,
) -> DeviceInfo | None:
    """Device info for one expansion pack's sub-device: a Balco 260's BC260,
    a FridgePower's BC200.

    pack_num: 2..MAX_BATTERY_PACKS - pack 1 is the built-in battery, see
    battery_device_info() and coordinator.py's _async_update_battery_packs().
    """
    config = FullDeviceConfig.from_dict(entry.data)

    if config is None:
        return None

    return DeviceInfo(
        identifiers={(DOMAIN, f"{config.address}-pack-{pack_num}")},
        name=f"{entry.title} Pack {pack_num}",
        manufacturer=MANUFACTURER,
        model=sub_device_model(
            (coordinator.data or {}).get(f"pack_{pack_num}_b_type") if coordinator else None,
            config.dev_type,
        ),
        # Groups this sub-device under the main Balco260 device on the
        # Devices page. The main device is registered explicitly in
        # async_setup_entry() above before this can ever be resolved.
        via_device_id=dr.async_get_device_id_by_identifier(
            hass, (DOMAIN, config.address), config_entry_id=entry.entry_id
        ),
    )


def battery_is_child_device(dev_type: str) -> bool:
    """Whether dev_type's built-in battery is a child device of the station."""
    return dev_type in BUILT_IN_BATTERY_DEV_TYPES and dev_type not in SEPARATE_BATTERY_DEV_TYPES


def battery_device_name(entry: ConfigEntry) -> str:
    """The name the built-in battery's device was registered under.

    A child device is named by its translation instead, but the battery's
    older entity unique_ids carry this name (see _unique_id_for()).
    """
    return f"{entry.title} Battery"


def battery_device_info(
    hass: HomeAssistant, entry: ConfigEntry, coordinator: PollingCoordinator
) -> DeviceInfo | ChildDeviceInfo | None:
    """Device info for the station's own built-in battery.

    Unlike the expansion packs (pack_device_info() above), this one always
    exists, so it doesn't depend on d_num_battery_packs having been read yet.

    Part of the station on most models, so a child device of the main one:
    no serial, model or firmware of its own (its BMS version is on the main
    device, see _modbus_identity()). Its identifiers are the address-based
    one the battery had as a device of its own - the registry finds that
    device and converts it in place, keeping its id, area and custom name -
    and the serial-based one Home Assistant's built-in bluetti_modbus gives
    it, so an entry moving there finds it again.

    On SEPARATE_BATTERY_DEV_TYPES it stays a device of its own, linked by
    via_device: serial_number/sw_version come from b_serial ("Pack SN") and
    its firmware slots, properties of the battery itself.
    """
    config = FullDeviceConfig.from_dict(entry.data)

    if config is None:
        return None

    data = coordinator.data or {}

    if battery_is_child_device(config.dev_type):
        # Set by async_setup_entry() before the platforms, which are the only
        # callers.
        assert coordinator.device_id is not None
        identifiers = {(DOMAIN, f"{config.address}-battery")}
        serial = data.get("d_serial")
        if serial not in (None, 0, ""):
            identifiers.add((DOMAIN, f"{serial}_battery"))
        return ChildDeviceInfo(
            identifiers=identifiers,
            parent_device_id=coordinator.device_id,
            translation_key="built_in_battery",
        )

    info = DeviceInfo(
        identifiers={(DOMAIN, f"{config.address}-battery")},
        name=battery_device_name(entry),
        manufacturer=MANUFACTURER,
        model=stacked_battery_model(
            sub_device_model(data.get("b_type"), config.dev_type),
            config.dev_type,
            data.get("b_cell_count"),
        ),
        # Groups this sub-device under the main device on the Devices page -
        # same pattern as pack_device_info() above. The main device is
        # registered explicitly in async_setup_entry() above before this can
        # ever be resolved.
        via_device_id=dr.async_get_device_id_by_identifier(
            hass, (DOMAIN, config.address), config_entry_id=entry.entry_id
        ),
    )

    serial = data.get("b_serial")
    set_known_identity(
        info,
        serial_number=None if serial is None else str(serial),
        sw_version=battery_firmware(data),
    )

    return info


def pv_input_device_info(
    address: str, coordinator: PollingCoordinator, input_num: int, *, mppt: bool
) -> ChildDeviceInfo:
    """Device info for one PV input, a child device of the station.

    Named "PV n", or "MPPT n" where the slot is a tracker rather than a
    terminal (mppt). As for the built-in battery, the address-based
    identifier keeps the device found before a serial is read, and the
    serial-based one follows Home Assistant's built-in bluetti_modbus.
    """
    # Set by async_setup_entry() before the platforms, which are the only
    # callers.
    assert coordinator.device_id is not None
    identifiers = {(DOMAIN, f"{address}-pv-{input_num}")}
    serial = (coordinator.data or {}).get("d_serial")
    if serial not in (None, 0, ""):
        identifiers.add((DOMAIN, f"{serial}_pv_{input_num}"))
    return ChildDeviceInfo(
        identifiers=identifiers,
        parent_device_id=coordinator.device_id,
        translation_key="mppt" if mppt else "pv_input",
        translation_placeholders={"input": str(input_num)},
    )


# The part each firmware slot belongs to, per battery type, as the app's
# firmware upgrade page names them (slot order: b_ver_1, b_ver_2, ...).
_FIRMWARE_PART_NAMES: dict[str, tuple[str, ...]] = {
    "HV800": ("BCU", "Safety Module", "BMU"),
}


def battery_firmware(data: dict[str, Any]) -> str | None:
    """The built-in battery's firmware, as its device page shows it.

    One valid slot (b_ver_count 1, the Balco family) is the BMS. Several
    (the EP2000's HV800 reports three) are listed in slot order, each named
    after its part when the battery type is known, unnamed otherwise.
    """
    count = data.get("b_ver_count")
    if not isinstance(count, int) or isinstance(count, bool) or count <= 1:
        bms = data.get("b_ver_1")
        return None if bms is None else f"BMS v{bms}"
    b_type = data.get("b_type")
    names = _FIRMWARE_PART_NAMES.get(b_type.strip(), ()) if isinstance(b_type, str) else ()
    parts = []
    for slot in range(1, min(count, 4) + 1):
        version = data.get(f"b_ver_{slot}")
        if version is None:
            continue
        name = names[slot - 1] if slot <= len(names) else None
        parts.append(f"{name} v{version}" if name else f"v{version}")
    return ", ".join(parts) or None


def get_unique_id(name: str, sensor_type: str | None = None) -> str:
    """Generate an unique id."""
    res = re.sub("[^A-Za-z0-9]+", "_", name).lower()
    if sensor_type is not None:
        return f"{sensor_type}.{res}"
    return res
