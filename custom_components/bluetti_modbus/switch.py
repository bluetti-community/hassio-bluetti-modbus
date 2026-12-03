"""BLUETTI Modbus switch entities."""

from __future__ import annotations

import logging

# Home Assistant 2026.10 re-exports the device class without declaring it.
from homeassistant.components.switch import (  # type: ignore[attr-defined,unused-ignore]
    SwitchDeviceClass,
    SwitchEntity,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from modbus_connection.exceptions import ModbusError

from . import FullDeviceConfig, _unique_id_for, device_info_name
from . import device_info as dev_info
from .const import DOMAIN, FIELDS_SHOWN_VIA_SWITCH, SWITCH_TRANSLATION_KEYS
from .coordinator import PollingCoordinator

# One write at a time: the device takes one Modbus request at a time.
PARALLEL_UPDATES = 1


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Setup switch entities."""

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
    for field_name in FIELDS_SHOWN_VIA_SWITCH:
        field = coordinator.device.get_field(field_name)
        # Only where bluetti_modbus_lib marks the field writable (see that
        # library's import.py). Not every device declares every field in
        # FIELDS_SHOWN_VIA_SWITCH at all.
        if field is not None and field.writable:
            entities.append(
                BluettiSwitchEntity(
                    coordinator,
                    device_info,
                    field_name,
                    SWITCH_TRANSLATION_KEYS.get((config.dev_type, field_name)),
                )
            )

    async_add_entities(entities)


class BluettiSwitchEntity(CoordinatorEntity[PollingCoordinator], SwitchEntity):
    """A writable BLUETTI Modbus register, e.g. the AC output switch."""

    _attr_has_entity_name = True
    # Generic SWITCH, not OUTLET - these control internal AC/grid relays on
    # the inverter, not a literal power outlet a user plugs something into.
    # Only sets the default icon; the user can still override it per-entity
    # (Settings -> Devices & services -> Entities -> entity -> icon) same as
    # any other HA entity, device_class or not.
    _attr_device_class = SwitchDeviceClass.SWITCH

    def __init__(
        self,
        coordinator: PollingCoordinator,
        device_info: DeviceInfo,
        field_name: str,
        translation_key: str | None = None,
    ) -> None:
        """Init switch entity."""
        super().__init__(coordinator)
        self._field_name = field_name
        self._attr_device_info = device_info
        # HA's own Entity._attr_device_info is typed `DeviceInfo | None` -
        # kept separately, narrowed to the always-real value this class is
        # constructed with, so _async_write below doesn't need a None check
        # for something that's never actually None here.
        self._device_name = device_info_name(device_info)
        self._attr_translation_key = translation_key or field_name
        self._attr_unique_id = _unique_id_for(coordinator, self._device_name, field_name, "switch")

    async def async_added_to_hass(self) -> None:
        """Prime is_on from whatever the coordinator already has.

        CoordinatorEntity.async_added_to_hass() only registers a listener for
        FUTURE updates (confirmed against homeassistant's update_coordinator.py) -
        it never calls _handle_coordinator_update() itself. Since
        async_config_entry_first_refresh() already ran before this entity was
        created (see __init__.py), coordinator.data is already populated;
        without this, is_on would stay unknown until the coordinator's next
        scheduled poll, up to update_interval (15 s) later.
        """
        await super().async_added_to_hass()
        self._handle_coordinator_update()

    async def async_turn_on(self, **kwargs: object) -> None:
        """Write 1 to the device."""
        await self._async_write(1)

    async def async_turn_off(self, **kwargs: object) -> None:
        """Write 0 to the device."""
        await self._async_write(0)

    async def _async_write(self, value: int) -> None:
        try:
            await self.coordinator.async_write(self._field_name, value)
        except ModbusError as err:
            # Real-world log: a raw ModbusError left to propagate out of a
            # service call becomes an opaque "unknown_error" toast in the
            # frontend, with a full traceback in the log for what's often
            # just a transient Modbus write failure - the same class of
            # error _async_update_data (coordinator.py) already turns into a
            # clean UpdateFailed for reads. HomeAssistantError is what HA's
            # own service-call handling expects an entity to raise instead,
            # to show the user a readable message.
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
        self._attr_is_on = bool(value)
        self.async_write_ha_state()

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""
        data = self.coordinator.data
        if isinstance(data, dict) and isinstance(data.get(self._field_name), int):
            self._attr_is_on = bool(data[self._field_name])
        else:
            self._attr_is_on = None
        self.async_write_ha_state()
