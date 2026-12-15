"""Constants for the BLUETTI Modbus integration."""

DOMAIN = "bluetti_modbus"
MANUFACTURER = "BLUETTI"

CONF_OPTIONS = "options"

# Set in entry.data by the 19 -> 20 migration, cleared by the sensor platform
# once it has disabled the entities beyond the counts the unit reports.
CONF_SLOTS_BEYOND_COUNT_PENDING = "slots_beyond_count_pending"


# AC500 support (bluetti-modbus 0.15.0+) is community-confirmed against real
# hardware, not yet BLUETTI-support-confirmed like Balco260/S Meter - see
# bluetti-official/bluetti-modbus-tcp-slave#5. It was deliberately shipped
# as a beta pre-release (0.0.39-beta.1 through beta.5, GitHub "prerelease"
# flag) to keep it out of regular users' default update list while it was
# still being iterated on - `main` is a single linear branch, so any later,
# ordinary (non-beta) release built from it would otherwise have carried
# AC500 right along with it, since the code never left `main`.
#
# This flag decoupled AC500's visibility from release/version mechanics
# entirely: config_flow.py only offers "ac500" in its dropdown while this
# is True, regardless of what version is installed. Existing config entries
# already using "ac500" (from testing on the beta line) are unaffected
# either way - this only ever gated the dropdown for *new* entries.
#
# Flipped to True: ItsMe00007 confirmed the beta-line fixes (dc_o_switch
# naming, pv_1/2_i_type disabled, IoT v? firmware display, battery SoC
# device class) working on a real AC500 inside a real HA install and asked
# for AC500 to join the normal release line - see the discussion on
# bluetti-official/bluetti-modbus-tcp-slave#5.
AC500_CONFIRMED = True

# Balco 500 (bluetti-modbus 0.19.0+) reuses Balco260's own register set -
# BLUETTI's own official register spec files both under the same generic
# "BalcoXX" tab, not a Balco260-specific one (see bluetti-community/
# bluetti-registers#27). Read on a real unit (bluetti-registers#68) and
# offered on the 3.3.0 beta line for a test in Home Assistant. Same
# mechanism as AC500_CONFIRMED above: config_flow.py only offers "balco500"
# in its dropdown while this is True.
BALCO500_CONFIRMED = True

# AC200L (bluetti-modbus 0.22.1+, bluetti-registers 0.0.43): a
# portable power station absent from BLUETTI's official register list,
# profile contributed from a real unit cross-checked against the same
# unit's BLE readings (bluetti-modbus#76, bluetti-registers#31), and the
# generated profile confirmed on that unit in Home Assistant by its owner
# (#118, 2026-09-18: same entities and values, diagnostics posted). Same
# mechanism as BALCO500_CONFIRMED. The device names itself "AC200L";
# nothing yet says an original AC200L exposes Modbus TCP at all.
AC200L_CONFIRMED = True

# EP500P - the BLUETTI EP500Pro, named after the type string the device
# gives at 50200, as AC200L is (bluetti-modbus 0.25.0+, bluetti-registers
# ep500p-beta-2): a home backup station on which Modbus TCP appeared with
# IoT firmware 9041.17, absent from BLUETTI's official register list. Its
# profile is AC500's register set plus the read-only SOC thresholds, read
# on two real units (bluetti-registers#35: device type EP500P, SOC, AC/PV
# powers, grid frequency and firmware versions match the app), the AC/DC
# output switches switched on real hardware by the second owner. Flipped
# to True: the first owner ran the generated profile in Home Assistant on
# 0.0.74 (flag flipped by hand) and 0.0.75 (migrated entry) for a day -
# every value matching the app 1:1 (bluetti-registers#35, 2026-09-20).
# Same mechanism as BALCO500_CONFIRMED.
EP500P_CONFIRMED = True

# FP - the BLUETTI FridgePower, named after the type string the device
# gives at 50200 (bluetti-modbus 0.26.0+, bluetti-registers fp-beta-1): a
# fridge-sized station that, on the Modbus side, is a Balco-family device
# - a real US unit answered the whole Balco 260 profile with values
# matching the app (bluetti-registers#38: energy totals, SOC, thresholds,
# time to empty to the minute). Read-only until a write has been tested.
# Confirmed in Home Assistant by that unit's owner (hassio#127): device,
# battery sub-device and values as in the app.
FP_CONFIRMED = True

# Balcotrans - the Balco Transfer Hub, named after the type string the
# device gives at 50200, as AC200L and EP500P are (bluetti-modbus 0.31.0+,
# bluetti-registers 0.0.46): a grid-tie controller that links a portable
# power station to the mains. It has no battery of its own, so its SOC,
# battery voltage and PV registers carry the connected station's values.
# The profile was built from four probe runs on two real hubs in opposite
# states, one charging a station and one feeding the grid, every value
# checked against the BLUETTI app (bluetti-registers#29). Confirmed in Home
# Assistant by that owner across three prereleases, the last of them
# matching his app field for field: grid power 99 W against the app's 99 W,
# the connected station's charge 25 % against its 25 %, its battery at 52 V
# against the station's own 51.83 V, its PV at 168 W, both firmware
# versions against the hub's own web page, and the grid at 50 Hz.
# Read-only: this firmware serves no writable register at all.
BALCOTRANS_CONFIRMED = True

# PA030 - the BLUETTI Apex 300, named after the type string the device
# gives at 50200, as AC200L, EP500P and FP are (bluetti-modbus 0.36.0+,
# bluetti-registers 0.0.49): a new-generation station on which the local
# web page and the Modbus TCP switch arrive with IoT firmware v8026.14,
# reached over the unit's own Wi-Fi access point. A real unit answered the
# whole AC500 register set - every field, 31 isolated block reads, no
# errors, values matching the app (bluetti-registers#49). Two things set it
# apart from its AC500 cousins: its pack voltage is scaled 0.01 V, and it
# populates the PV metadata and energy counters they leave empty. Confirmed
# in Home Assistant by that owner, against his app: PV 231 W at 36 V and
# 6.4 A per string, the battery at 74 % and 54 V, AC output 29 W, the grid
# at 50 Hz. Nothing is writable - no write of any kind has been tried on
# this model.
PA030_CONFIRMED = True

# EP2000 - BLUETTI's three-phase home system, whose EMS answers as EBOX
# (bluetti-modbus 0.37.0+, bluetti-registers 0.0.50). Its profile is BLUETTI's
# own EBOX register sheet, withdrawn here in August when the one unit checked
# had no Modbus TCP port at all. A real unit has since been read in full -
# 15 blocks, no error, battery power equal to current x voltage to the watt -
# and that read corrected the signed powers and two-part versions in 0.0.50
# (bluetti-registers#42). On this model the port is opened by the BLUETTI
# app's VPP option, not by a switch on the web page. Confirmed in Home Assistant
# on a real unit (hassio-bluetti-modbus#145); its writable fields are the ones
# tested on real units (bluetti-registers#42), see the library's import.py.
EP2000_CONFIRMED = True

# AC240 (bluetti-modbus 0.51.0+, bluetti-registers 0.0.61): a portable
# station absent from BLUETTI's official register list. A full
# single-register scan of a real unit read the AC500 register set one field
# at a time, with grid and AC output powers in VA, and its owner wrote and
# read back the AC and DC output, AC ECO, power lifting and grid charging
# switches (grid charging only in the "Custom UPS" charging mode;
# bluetti-registers#65). Offered from the 3.1.0 betas, for its owner's test
# in Home Assistant; not yet confirmed there.
AC240_CONFIRMED = True

# AC300 (bluetti-modbus 0.75.0+, bluetti-registers 0.0.80): AC500's register
# set, read on a real unit against the BLUETTI app, the AC and DC output
# switches written and seen to follow (bluetti-registers#47). Offered from
# the 3.7.0 betas, for its owner's test in Home Assistant.
AC300_CONFIRMED = True

# Devices whose own built-in battery reports through PACK_INFO_FIELDS at
# the main unit's Modbus address, and so get a battery sub-device: every
# profile that carries that block - the Balco 260 and Balco 500, the
# FridgePower, the EP2000, whose block describes its HV800 battery, and the
# Apex 300, whose block is the unit's own battery (not its expansions). A
# profile with those fields but missing here would have them skipped from the
# main device and shown nowhere; a test checks the two never drift apart.
BUILT_IN_BATTERY_DEV_TYPES = ("ac240", "balco260", "balco500", "ep2000", "fp", "pa030")

# The BUILT_IN_BATTERY_DEV_TYPES whose battery stays a device of its own,
# linked to the station by via_device. Every other one is part of the
# station, so it is a child device with no serial, model or firmware of its
# own (its BMS version joins the station's). An EP2000's battery is an HV800
# controller over stacked B700 packs, with three firmware versions and a
# serial that is not the station's
# (https://github.com/bluetti-community/hassio-bluetti-modbus/issues/145#issuecomment-5980420529).
SEPARATE_BATTERY_DEV_TYPES = ("ep2000",)

# dev_type (config_flow's stored, lowercase value) -> the product's real
# display name, for DeviceInfo.model. Without this, the Devices page would
# show the raw stored string ("smeter") instead of "S Meter".
DEVICE_TYPE_DISPLAY_NAMES: dict[str, str] = {
    "ac200l": "AC200L",
    "ac240": "AC240",
    "ac300": "AC300",
    "ac500": "AC500",
    "balco260": "Balco 260",
    "balco500": "Balco 500",
    "balcotrans": "Balco Transfer Hub",
    "ep2000": "EP2000",
    "ep500p": "EP500Pro",
    "fp": "FridgePower",
    "pa030": "Apex 300",
    "smeter": "S Meter",
}

# S Meter's per-phase fields (modbus-tcp/smeter.json), each phase on a child
# device of the meter ("Phase A") and named by device class (Voltage,
# Current, Power, ...). Everything else on S Meter (status, timestamp, grid
# frequency, and the *_total/*_avg/*_unbalance aggregates) stays on the main
# device - there's no phase to attribute them to.
SMETER_PHASE_FIELDS: dict[str, tuple[str, ...]] = {
    "a": ("ac_a_v", "ac_a_c", "ac_a_p", "ac_a_p_reactive", "ac_a_p_apparent", "ac_a_pf"),
    "b": ("ac_b_v", "ac_b_c", "ac_b_p", "ac_b_p_reactive", "ac_b_p_apparent", "ac_b_pf"),
    "c": ("ac_c_v", "ac_c_c", "ac_c_p", "ac_c_p_reactive", "ac_c_p_apparent", "ac_c_pf"),
}

# S Meter fields named as on the BLUETTI app's meter screen, under a key of
# their own: the stations share the field and keep their name.
SMETER_TRANSLATION_KEYS = {"g_i_e_total": "smeter_g_i_e_total"}

# d_status (55111) decodes to a bool already (bluetti_modbus_lib's
# bit_flag()) - a confirmed, single-bit online status, unlike this project's
# other undecoded bitmap/status registers. Routed to binary_sensor.py
# instead of sensor.py, which only handles numeric/enum/string values.
FIELDS_SHOWN_VIA_BINARY_SENSOR = {"d_status"}

# d_inverter_fault/d_inverter_warning: not plain sensors. Each set bit is one
# BLUETTI E code, so sensor.py shows them as BluettiCodesSensor (count of
# active codes, the codes and their meaning as attributes) and
# binary_sensor.py as BluettiCodeBinarySensor (any code, then one per code).
FIELDS_NOT_SHOWN = {"d_inverter_fault", "d_inverter_warning"}

# g_i_switch (57009, same address as Balco260's, a real switch there): reads
# a clean, error-free 1 regardless of state on real AC500 hardware, per two
# independent testers (bluetti-official/bluetti-modbus-tcp-slave#5,
# bluetti-community/bluetti-registers#13: "the AC500 does not have Grid
# Input/output switches") - a stuck, always-1 reading carries no real
# information, so it doesn't even earn a diagnostic sensor. Balco260/EP2000
# are unaffected - g_i_switch is a genuine, working switch there (see
# FIELDS_SHOWN_VIA_SWITCH below). A flat set, not a dict keyed by dev_type
# like DEVICE_TYPE_DISPLAY_NAMES above - AC500 is the only device with a
# per-field exclusion like this so far, and a dict for one entry would be
# premature.
AC500_FIELDS_NOT_SHOWN = {"g_i_switch"}

# g_o_switch (57010, the grid feed-in switch): served by the FridgePower
# because it carries the whole Balco register map, but the unit is for
# off-grid use only ("do not connect its AC output to the grid", user
# manual) - there is no feed-in to switch. Not shown, like AC500's
# g_i_switch above. Nor its feed-in energy, AC-coupled PV power and energy
# (pv_ac_count reads 0) or inverter phase count, 0 on every unit
# (bluetti-registers#38).
FP_FIELDS_NOT_SHOWN = {
    "g_o_switch",
    "g_o_e_total",
    "pv_ac_p",
    "pv_ac_e",
    "d_inverter_phase_count",
}

# AC240: d_iot_serial (53007) serves the unit's own serial, the same as
# d_serial, not the communication board's serial the BLUETTI app shows, and
# d_num_battery_packs (51001) reads 5 on a unit with only its built-in
# battery - the most it takes (one plus four B210), not a count
# (bluetti-registers#65). Neither is shown.
AC240_FIELDS_NOT_SHOWN = {"d_iot_serial", "d_num_battery_packs"}

# Balco 500: the totals block reads 0 for the pack count, total SoC, total
# SoH and the total times on a real unit, while the pack block holds the
# real values (bluetti-registers#68), so those totals are not shown.
BALCO500_FIELDS_NOT_SHOWN = {
    "d_num_battery_packs",
    "b_soc_total",
    "b_soh_total",
    "b_time_to_empty_total",
    "b_time_to_full_total",
}

# Apex 300: d_num_battery_packs (51001) reads 0 with four packs attached,
# whether the BLUETTI app is closed or shows the packs (bluetti-modbus#164),
# so it is not shown.
PA030_FIELDS_NOT_SHOWN = {"d_num_battery_packs"}

# Devices whose built-in battery block (PACK_INFO_FIELDS) is a window on
# the pack the BLUETTI app last showed: it reads all zeros until the app
# opens that pack, then fills (AC240, bluetti-registers#65). While it is
# empty its values are no reading, not 0 %, 0 V and "BMS v0.00".
PACK_WINDOW_DEV_TYPES = ("ac240",)

# b_soc_low/b_soc_high (57016/57017): battery empty/full SOC thresholds,
# 0-100% - genuinely user-configurable settings, not readings. Routed to
# number.py instead of sensor.py, but only where bluetti_modbus_lib actually
# marks the field writable (see that library's import.py) - sensor.py falls
# back to its normal read-only handling for a device where it isn't, so
# nothing is lost there.
FIELDS_SHOWN_VIA_NUMBER = {"b_soc_low", "b_soc_high"}

# ac_o_switch/g_i_switch/g_o_switch (57001/57009/57010) and dc_o_switch
# (57005) - AC output, grid charging, grid feed-in, and DC output controls -
# genuinely user-actuated switches, not readings. Routed to switch.py instead
# of sensor.py, but only where bluetti_modbus_lib actually marks the field
# writable (AC500's own g_i_switch is confirmed non-functional instead, see
# AC500_FIELDS_NOT_SHOWN above), same gating as
# FIELDS_SHOWN_VIA_NUMBER below - sensor.py falls back to its normal
# read-only handling for a device where a name here isn't writable, so
# nothing is lost there.
FIELDS_SHOWN_VIA_SWITCH = {
    "ac_o_switch",
    "dc_o_switch",
    "g_i_switch",
    "g_o_switch",
    # AC240 and FridgePower.
    "ac_eco_switch",
    "ac_power_lifting_switch",
}

# d_charging_mode (57023, AC200L, FP and PA030 profiles): the AC charging speed,
# Standard/Silent/Turbo, plus Custom on the Apex 300 - a setting chosen from
# a fixed list. Routed to select.py instead of
# sensor.py where bluetti_modbus_lib marks the field writable, same gating
# as FIELDS_SHOWN_VIA_SWITCH above - the select already shows the current
# mode, so a read-only sensor next to it would only duplicate it.
#
# d_working_mode (57020): the working mode, writable on a Balco 260 and a
# Balco 500 (Custom, Self-Consumption, Backup). Read-only on an Apex 300
# and a FridgePower (the app's UPS modes), where it stays a sensor.
FIELDS_SHOWN_VIA_SELECT = {"d_charging_mode", "d_working_mode"}

# A switch the BLUETTI app names differently on one model. Balco 500: 57001
# switches the whole system, "System ON/OFF" in the app.
SWITCH_TRANSLATION_KEYS = {("balco500", "ac_o_switch"): "system_switch"}

# d_ver_arm/d_ver_dsp/d_iot_ver/d_serial (Balco260/EP2000 only - S Meter's
# address range doesn't include these): the main unit's own identity, not
# readings - fed into the main DeviceInfo (serial_number/sw_version, see
# _modbus_identity() in __init__.py) instead of shown as plain sensors.
# d_serial ("Inverter SN") is DeviceInfo.serial_number - confirmed by
# BLUETTI support directly (email, 2026-09-06): the app's own "Numéro de
# série" (the unqualified, primary one - distinct from "Numéro de série
# carte de communication") is exactly the device model name prefixed to
# this register's decoded uint64 value (e.g. "Balco2602611110033917").
# d_iot_serial ("IoT SN", the communication/IoT module's own identity - what
# the app itself calls the *secondary* serial) previously held this slot;
# now demoted to a plain sensor, same treatment BLUETTI's own app gives it.
# Not b_serial ("Pack SN", the battery's own - see
# FIELDS_SHOWN_VIA_BATTERY_DEVICE_INFO below). d_iot_model stays a plain
# sensor - DeviceInfo only has one name/model slot, already taken by the
# main device's own identity.
FIELDS_SHOWN_VIA_DEVICE_INFO = {"d_ver_arm", "d_ver_dsp", "d_iot_ver", "d_serial"}

# b_serial/b_ver_1 (part of PACK_INFO_FIELDS, i.e. Balco260's built-in
# battery, address block 51200-51249): the battery's own identity, not
# readings - fed into the battery sub-device's own DeviceInfo instead (see
# battery_device_info() in __init__.py), same reasoning as
# FIELDS_SHOWN_VIA_DEVICE_INFO above but for the battery specifically.
# b_serial ("Pack SN") is the battery sub-device's serial_number; the
# firmware slots b_ver_1-4, up to b_ver_count, are its sw_version
# (battery_firmware()). Every other PACK_INFO_FIELDS name becomes a plain
# sensor on that same sub-device instead of the main device - see sensor.py.
FIELDS_SHOWN_VIA_BATTERY_DEVICE_INFO = {"b_serial", "b_ver_1", "b_ver_2", "b_ver_3", "b_ver_4"}

# b_type: the station's own type on a built-in battery, and the model an
# expansion pack's or a separate battery's device already shows.
BATTERY_FIELDS_NOT_SHOWN = {"b_type"}

# Individual BC260 packs beyond the built-in one: confirmed on a real
# Balco260 with three packs on 2026-09-18 (bluetti-modbus#55) - each answers
# the whole pack block at its own Modbus slave address, 41 and up
# (bluetti_modbus_lib.pack_slave_id()), with its own type, serial, voltage,
# SOC, cycle count and energies; d_num_battery_packs at the aggregate slave
# counts them. An earlier reading had them at slave 2 and up, where they read
# as zeros - wrong addresses, not missing data - which is what this gate
# waited on. Kept as a constant rather than removed so the mechanism stays
# in one place: both coordinator.py and sensor.py check it before doing
# anything with packs 2+. One thing the same hardware showed: a slot can
# answer its serial number and zeros for everything else - a firmware
# issue BLUETTI has confirmed and plans to fix - and coordinator.py
# publishes nothing for such a slot (bluetti_modbus_lib.pack_is_reporting()),
# so its entities go unavailable rather than showing 0 %, 0 V.
INDIVIDUAL_BC260_PACKS_CONFIRMED = True

# Devices whose expansion packs are read one by one: the Balco 260's BC260
# at 41 and up, the FridgePower's BC200 at 42 and up (its built-in battery
# is at 41).
EXPANSION_PACK_DEV_TYPES = ("balco260", "fp")
