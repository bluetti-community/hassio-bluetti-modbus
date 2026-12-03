"""BLUETTI Modbus number entities."""

from __future__ import annotations

import logging

from homeassistant.components.number import NumberDeviceClass, NumberEntity, NumberMode
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from modbus_connection.exceptions import ModbusError

from . import FullDeviceConfig, _unique_id_for, device_info_name
from . import device_info as dev_info
from .const import DOMAIN, FIELDS_SHOWN_VIA_NUMBER
from .coordinator import PollingCoordinator

# Percent limits with no Range in the profile get the full scale.
_DEFAULT_BOUNDS = (0, 100)

_DEVICE_CLASSES = {
    "b_soc_low": NumberDeviceClass.BATTERY,
    "b_soc_high": NumberDeviceClass.BATTERY,
}


# One write at a time: the device takes one Modbus request at a time.
PARALLEL_UPDATES = 1


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Setup number entities."""

    config = FullDeviceConfig.from_dict(entry.data)
    coordinator = entry.runtime_data

    if config is None or not isinstance(coordinator, PollingCoordinator):
        logging.getLogger(__name__).error("No coordinator found")
        return

    device_info = dev_info(entry)
    # dev_info() re-parses entry.data itself; it can only return None for the
    # same "invalid data" case already ruled out by the config check above.
    assert device_info is not None

    entities = []
    for field_name in FIELDS_SHOWN_VIA_NUMBER:
        field = coordinator.device.get_field(field_name)
        # Only where bluetti_modbus_lib marks the field writable (see that
        # library's import.py). Not every device declares every field in
        # FIELDS_SHOWN_VIA_NUMBER at all.
        if field is not None and field.writable:
            entities.append(BluettiNumberEntity(coordinator, device_info, field_name))

    async_add_entities(entities)


class BluettiNumberEntity(CoordinatorEntity[PollingCoordinator], NumberEntity):
    """A writable BLUETTI Modbus register, e.g. a battery SOC threshold."""

    _attr_has_entity_name = True
    _attr_native_step = 1
    # A limit set once in a while, typed in: under Configuration, as a box.
    _attr_entity_category = EntityCategory.CONFIG
    _attr_mode = NumberMode.BOX

    def __init__(
        self,
        coordinator: PollingCoordinator,
        device_info: DeviceInfo,
        field_name: str,
    ) -> None:
        """Init number entity."""
        super().__init__(coordinator)
        self._field_name = field_name
        self._attr_device_info = device_info
        # HA's own Entity._attr_device_info is typed `DeviceInfo | None` -
        # kept separately, narrowed to the always-real value this class is
        # constructed with, so async_set_native_value below doesn't need a
        # None check for something that's never actually None here.
        self._device_name = device_info_name(device_info)
        self._attr_translation_key = field_name
        self._attr_unique_id = _unique_id_for(coordinator, self._device_name, field_name, "number")
        # The profile's own Range, which the library also enforces at write
        # time: bounds differ per device and per field.
        field = coordinator.device.get_field(field_name)
        writable = field.writable if field is not None else None
        self._attr_native_min_value = getattr(writable, "min", _DEFAULT_BOUNDS[0])
        self._attr_native_max_value = getattr(writable, "max", _DEFAULT_BOUNDS[1])
        # The profile's unit, as for a sensor.
        unit = getattr(field, "unit", None)
        self._attr_native_unit_of_measurement = unit if isinstance(unit, str) else None
        self._attr_device_class = _DEVICE_CLASSES.get(field_name)

    async def async_added_to_hass(self) -> None:
        """Prime native_value from whatever the coordinator already has.

        CoordinatorEntity.async_added_to_hass() only registers a listener for
        FUTURE updates (confirmed against homeassistant's update_coordinator.py) -
        it never calls _handle_coordinator_update() itself. Since
        async_config_entry_first_refresh() already ran before this entity was
        created (see __init__.py), coordinator.data is already populated;
        without this, native_value would stay unknown until the coordinator's
        next scheduled poll, up to update_interval (15 s) later.
        """
        await super().async_added_to_hass()
        self._handle_coordinator_update()

    async def async_set_native_value(self, value: float) -> None:
        """Write the new value to the device."""
        try:
            await self.coordinator.async_write(self._field_name, int(value))
        except ModbusError as err:
            # See switch.py's _async_write for why this is HomeAssistantError,
            # not a bare propagated exception - a raw ModbusError left to
            # propagate out of a service call becomes an opaque
            # "unknown_error" toast in the frontend instead of a readable
            # message.
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="write_failed",
                translation_placeholders={
                    "device": str(self._device_name),
                    "field": self._field_name,
                    "error": str(err),
                },
            ) from err
        # Optimistic - the coordinator keeps the written value and confirms
        # it against the device on the first poll after the device has
        # settled (see coordinator.SETTINGS_WRITE_SETTLE), same as every other
        # write-capable HA entity.
        self._attr_native_value = value
        self.async_write_ha_state()

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""
        data = self.coordinator.data
        if isinstance(data, dict) and isinstance(data.get(self._field_name), int):
            self._attr_native_value = data[self._field_name]
        else:
            self._attr_native_value = None
        self.async_write_ha_state()
