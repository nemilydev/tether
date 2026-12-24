"""Diagnostics support for Tether."""
from __future__ import annotations

from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.core import HomeAssistant

from .const import (
    CONF_CALLBACK_URL,
    CONF_DEVELOPER_TOKEN,
    CONF_LOCAL_HOST,
    CONF_PLATFORM,
    CONF_USER_ID,
    CONF_USER_NAME,
    CONF_UTOKEN,
    CONNECTION_SOCKET,
)
from .coordinator import TetherConfigEntry

TO_REDACT = {
    # Credentials
    CONF_DEVELOPER_TOKEN,
    CONF_UTOKEN,
    "token",
    "authToken",
    # Account identity
    CONF_USER_ID,
    CONF_USER_NAME,
    CONF_PLATFORM,
    "uid",
    "uname",
    # Network location
    CONF_CALLBACK_URL,
    CONF_LOCAL_HOST,
    "domain",
    "ip",
    "local_ip",
    # Toy hardware identity
    "id",
    "mac",
    "nickName",
    "nickname",
    "deviceCode",
    "deviceId",
}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: TetherConfigEntry
) -> dict[str, Any]:
    """Return redacted connection and coordinator state for troubleshooting."""
    coordinator = entry.runtime_data
    toys = (coordinator.data or {}).get("toys", {})
    # Toy IDs are hardware identifiers, so the mapping keys are replaced too,
    # consistently across the toy list and Tether's assumed toy state.
    aliases: dict[str, str] = {}
    for toy_id in [*toys, *coordinator.toy_settings, *coordinator.toy_presets]:
        aliases.setdefault(toy_id, f"toy_{len(aliases) + 1}")
    anonymized_toys = {aliases[toy_id]: toy for toy_id, toy in toys.items()}
    assumed_state = {
        aliases[toy_id]: {
            "settings": coordinator.toy_settings.get(toy_id, {}),
            "preset": coordinator.toy_presets.get(toy_id),
        }
        for toy_id in aliases
        if toy_id in coordinator.toy_settings or toy_id in coordinator.toy_presets
    }
    socket_state = (
        {
            "socket": {
                "connected": coordinator.socket_connected,
                "app_linked": coordinator.app_linked,
            }
        }
        if coordinator.connection_type == CONNECTION_SOCKET
        else {}
    )
    return async_redact_data(
        {
            "entry": {
                "version": entry.version,
                "data": dict(entry.data),
                "options": dict(entry.options),
            },
            "connection": dict(coordinator.device_info),
            **socket_state,
            "coordinator": {
                "status": (coordinator.data or {}).get("status"),
                "last_update_success": coordinator.last_update_success,
                "toys": anonymized_toys,
                "assumed_state": assumed_state,
            },
        },
        TO_REDACT,
    )
