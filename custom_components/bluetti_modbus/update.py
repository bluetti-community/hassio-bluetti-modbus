"""BLUETTI Modbus firmware update: whether BLUETTI offers a newer IoT firmware.

Read-only: the update itself is installed from the BLUETTI app.
"""

from __future__ import annotations

import logging

from homeassistant.components.update import UpdateDeviceClass, UpdateEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import _unique_id_for, device_info_name
from . import device_info as dev_info
from .coordinator import PollingCoordinator
from .network import NetworkStatusCoordinator
from .web_page import FirmwareVersion

# Read-only: the coordinator does every read.
PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Set up the firmware update entity of a device whose web page is read."""
    coordinator = entry.runtime_data
    if not isinstance(coordinator, PollingCoordinator):
        logging.getLogger(__name__).error("No coordinator found")
        return
    network = getattr(coordinator, "network", None)
    if not isinstance(network, NetworkStatusCoordinator):
        return

    device_info = dev_info(entry)
    # Only None for invalid entry data, which setup already refused.
    assert device_info is not None
    async_add_entities(
        [
            BluettiFirmwareUpdate(
                network,
                device_info,
                _unique_id_for(coordinator, device_info_name(device_info), "iot_firmware", "update"),
            )
        ]
    )


class BluettiFirmwareUpdate(CoordinatorEntity[NetworkStatusCoordinator], UpdateEntity):
    """The IoT firmware the device runs and the newest one BLUETTI offers.

    No install feature, so Home Assistant files it under diagnostics.
    Unknown while the page does not say.
    """

    _attr_has_entity_name = True
    _attr_device_class = UpdateDeviceClass.FIRMWARE
    _attr_translation_key = "iot_firmware"

    def __init__(
        self, coordinator: NetworkStatusCoordinator, device_info: DeviceInfo, unique_id: str
    ) -> None:
        """Init the update entity."""
        super().__init__(coordinator)
        self._attr_device_info = device_info
        self._attr_unique_id = unique_id

    @property
    def _firmware(self) -> FirmwareVersion | None:
        """What the page last said about the IoT firmware."""
        return self.coordinator.data.firmware if self.coordinator.data else None

    @property
    def installed_version(self) -> str | None:
        """The IoT firmware the device runs."""
        return firmware.installed if (firmware := self._firmware) else None

    @property
    def latest_version(self) -> str | None:
        """The newest IoT firmware BLUETTI offers for the device."""
        return firmware.latest if (firmware := self._firmware) else None
