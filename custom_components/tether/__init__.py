"""Lovense control for Home Assistant over the local LAN, the Standard API or its Socket API."""
from __future__ import annotations

import logging

from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.typing import ConfigType

from .const import DOMAIN
from .coordinator import (
    LovenseConnectionUnavailable,
    LovenseCoordinator,
    TetherConfigEntry,
    active_coordinator,
    connection_store,
)
from .entity import async_create_hub_device, toy_id_from_device
from .services import async_setup_services
from .views import async_setup_views

PLATFORMS: list[Platform] = [
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.LIGHT,
    Platform.NUMBER,
    Platform.SELECT,
    Platform.SENSOR,
]

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)
_LOGGER = logging.getLogger(__name__)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register services and the callback view once per Home Assistant instance."""
    async_setup_services(hass)
    async_setup_views(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: TetherConfigEntry) -> bool:
    """Set up a Tether connection from a config entry."""
    coordinator = LovenseCoordinator(hass, entry)
    await coordinator.async_load_connection_info()
    entry.runtime_data = coordinator

    coordinator.hub_device_id = async_create_hub_device(hass, entry).id
    await coordinator.async_start_socket()

    try:
        await coordinator.async_config_entry_first_refresh()
    except ConfigEntryNotReady as err:
        if not isinstance(err.__cause__, LovenseConnectionUnavailable):
            raise
        _LOGGER.warning("Lovense Remote is unavailable; polling will continue: %s", err.__cause__)

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(async_reload_entry))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: TetherConfigEntry) -> bool:
    """Unload a config entry.

    The coordinator registers its own shutdown with the entry, which stops
    polling, callback reconciliation, preset timers and ramps after this.
    """
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_reload_entry(hass: HomeAssistant, entry: TetherConfigEntry) -> None:
    """Reload the entry after its options change.

    Reconfigure flows change the entry data and schedule their own reload, and
    a new title needs none, so only an options-only change reloads here.
    """
    coordinator = active_coordinator(entry)
    if (
        coordinator is None
        or dict(entry.data) != coordinator.config
        or dict(entry.options) == coordinator.options
    ):
        return
    await hass.config_entries.async_reload(entry.entry_id)


async def async_remove_entry(hass: HomeAssistant, entry: TetherConfigEntry) -> None:
    """Delete the stored Lovense Remote address with its config entry."""
    await connection_store(hass, entry.entry_id).async_remove()


async def async_remove_config_entry_device(
    hass: HomeAssistant, entry: TetherConfigEntry, device_entry: dr.DeviceEntry
) -> bool:
    """Let the user delete a toy that Lovense Remote no longer lists.

    The Lovense Remote hub device and toys that are still listed stay, since
    they would only be recreated.
    """
    toy_id = toy_id_from_device(entry.entry_id, device_entry)
    if toy_id is None:
        return False
    coordinator = active_coordinator(entry)
    if coordinator is None:
        return True
    if toy_id in coordinator.toy_data:
        return False
    coordinator.forget_toy(toy_id)
    return True
