"""Stop button for each Lovense toy, and a pairing button for Socket API entries."""
from __future__ import annotations

from typing import Any

from homeassistant.components.button import ButtonEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import CMD_FUNCTION, CONNECTION_SOCKET, DOMAIN
from .coordinator import LovenseCoordinator, TetherConfigEntry
from .entity import EntityFactories, TetherEntity, async_setup_toy_entities

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: TetherConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Create a stop button for every discovered toy."""
    coordinator = entry.runtime_data

    def build(toy_id: str, toy_info: dict[str, Any]) -> EntityFactories:
        return {"stop": lambda: TetherStopButton(coordinator, toy_id, toy_info)}

    async_setup_toy_entities(entry, async_add_entities, build)
    if coordinator.connection_type == CONNECTION_SOCKET:
        async_add_entities([TetherPairingButton(coordinator)])


class TetherPairingButton(CoordinatorEntity[LovenseCoordinator], ButtonEntity):
    """Show a new pairing QR code on the Lovense Remote hub device."""

    _attr_has_entity_name = True
    _attr_translation_key = "pairing_qr"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: LovenseCoordinator) -> None:
        super().__init__(coordinator)
        entry_id = coordinator.config_entry.entry_id
        self._attr_unique_id = f"{entry_id}_pairing_qr"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, entry_id)})

    @property
    def available(self) -> bool:
        """Return whether Lovense can be asked for a QR code right now."""
        return self.coordinator.socket_connected

    async def async_press(self) -> None:
        await self.coordinator.async_show_pairing_qr()


class TetherStopButton(TetherEntity, ButtonEntity):
    """Stop every active function on the toy."""

    def __init__(
        self, coordinator: LovenseCoordinator, toy_id: str, toy_info: dict[str, Any]
    ) -> None:
        super().__init__(coordinator, toy_id, toy_info, "stop")

    async def async_press(self) -> None:
        await self.coordinator.send_command(
            CMD_FUNCTION, action="Stop", timeSec=0, toy=self.toy_id, apiVer=1
        )
