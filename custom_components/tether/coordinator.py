"""Lovense API data coordinator and command transport."""
from __future__ import annotations

import asyncio
import ipaddress
import logging
import re
import time
from collections.abc import Coroutine
from datetime import timedelta
from typing import Any

import aiohttp

from homeassistant.components import persistent_notification
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import (
    API_COMMAND_SERVER,
    CALLBACK_RECONCILE_COOLDOWN,
    CMD_FUNCTION,
    CMD_POSITION,
    CMD_PRESET,
    CONF_CONNECTION_INFO,
    CONF_CONNECTION_TYPE,
    CONF_DEFAULT_TIME_SEC,
    CONF_DEVELOPER_TOKEN,
    CONF_LOCAL_HOST,
    CONF_LOCAL_PORT,
    CONF_PLATFORM,
    CONF_POLL_INTERVAL,
    CONF_USER_ID,
    CONF_USER_NAME,
    CONF_USE_HTTPS,
    CONF_VERIFY_SSL,
    CONNECTION_LOCAL,
    CONNECTION_SOCKET,
    DOMAIN,
    LOCAL_RETRY_INTERVAL,
    REQUEST_TIMEOUT,
    SCAN_INTERVAL,
    SOCKET_STARTUP_WAIT,
    STORAGE_VERSION,
    X_PLATFORM,
)
from .socket_api import (
    EVENT_APP_ONLINE,
    EVENT_APP_STATUS,
    EVENT_DEVICE_INFO,
    LovenseSocketClient,
    LovenseSocketError,
    async_get_socket_endpoint,
)
from .utils import (
    ACTUATOR_ACTIONS,
    ACTUATOR_OVERLAPS,
    build_function_action,
    connection_info_from_callback,
    merge_callback_toys,
    next_actuator_state,
    extract_qr_image_url,
    normalize_toys,
    qr_markdown,
    socket_toys,
    valid_connection_fields,
)

_LOGGER = logging.getLogger(__name__)
_UNIFIED_SETTINGS = frozenset({"position", *(key for key, _ in ACTUATOR_ACTIONS)})
_DASHED_IP_DOMAIN = re.compile(r"^(?P<ip>[0-9-]+)\.lovense\.club$", re.IGNORECASE)
_ERROR_MESSAGES = {
    "400": "Invalid command",
    "401": "Toy not found",
    "402": "Toy not connected",
    "403": "Toy does not support this command",
    "404": "Invalid parameter",
    "500": "Lovense HTTP server is stopped or disabled",
    "501": "Invalid developer token",
    "502": "Developer account has no permission to use this API",
    "503": "Invalid user ID",
    "506": "Lovense server error; restart Lovense Remote",
    "507": "Lovense app is offline",
}
_CLOUD_FALLBACK_CODES = frozenset({"500", "501", "502", "503", "506", "507"})
# What Lovense Remote answers to every local request once its link has ended.
_UNLINKED_CODE = "400"
# Key in the connection store marking a Socket API link the app has ended.
_STORE_APP_UNLINKED = "app_unlinked"


def _is_success_code(code: Any) -> bool:
    return str(code) in {"0", "200"}


def _is_connection_unavailable(error: Exception) -> bool:
    """Distinguish a missing endpoint from TLS configuration errors."""
    return isinstance(error, (aiohttp.ClientConnectionError, TimeoutError)) and not isinstance(
        error, (aiohttp.ClientSSLError, aiohttp.ServerFingerprintMismatch)
    )


def _disconnected(toys: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Return the toys marked as not connected."""
    return {toy_id: {**toy, "status": 0, "connected": False} for toy_id, toy in toys.items()}


def connection_store(hass: HomeAssistant, entry_id: str) -> Store[dict[str, Any]]:
    """Return the per-entry store holding the last Lovense Remote address."""
    return Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry_id}.connection")


type TetherConfigEntry = ConfigEntry[LovenseCoordinator]

_ACTIVE_STATES = (ConfigEntryState.LOADED, ConfigEntryState.SETUP_IN_PROGRESS)


@callback
def active_coordinator(entry: ConfigEntry | None) -> LovenseCoordinator | None:
    """Return the coordinator of a Tether entry that is set up or loading."""
    if entry is None or entry.domain != DOMAIN or entry.state not in _ACTIVE_STATES:
        return None
    coordinator = getattr(entry, "runtime_data", None)
    return coordinator if isinstance(coordinator, LovenseCoordinator) else None


@callback
def active_coordinators(hass: HomeAssistant) -> list[LovenseCoordinator]:
    """Return the coordinators of every active Tether config entry."""
    return [
        coordinator
        for entry in hass.config_entries.async_entries(DOMAIN)
        if (coordinator := active_coordinator(entry)) is not None
    ]


class LovenseCommandError(UpdateFailed):
    """Lovense returned a command error in an otherwise successful HTTP response."""

    def __init__(self, code: int | str, message: str | None = None) -> None:
        self.code = code
        super().__init__(
            f"Lovense error {code}: {message or _ERROR_MESSAGES.get(str(code), 'command failed')}"
        )


class LovenseConnectionUnavailable(UpdateFailed):
    """Lovense Remote and any configured fallback cannot be reached."""


class LovenseCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Poll Lovense and send commands through local or cloud API transports."""

    config_entry: TetherConfigEntry

    def __init__(self, hass: HomeAssistant, entry: TetherConfigEntry) -> None:
        config = entry.data
        self.session = async_get_clientsession(hass)
        self.config = dict(config)
        self.options = dict(entry.options)
        self.connection_type = config.get(CONF_CONNECTION_TYPE, CONNECTION_LOCAL)
        self.developer_token = config.get(CONF_DEVELOPER_TOKEN, "")
        self.user_id = config.get(CONF_USER_ID, "")
        self.user_name = config.get(CONF_USER_NAME, "")
        self.verify_ssl = self.options.get(
            CONF_VERIFY_SSL, config.get(CONF_VERIFY_SSL, True)
        )
        self.device_info: dict[str, Any] = {}
        self.toy_data: dict[str, dict[str, Any]] = {}
        self.toy_settings: dict[str, dict[str, Any]] = {}
        # Bumped whenever toy state is learned outside GetToys; reads that began
        # before the latest bump are older than that state and are discarded.
        self._toy_revision = 0
        # Preset each toy is playing, as far as Tether knows, and the timers
        # that clear presets started with a duration.
        self.toy_presets: dict[str, str] = {}
        self._preset_timers: dict[str, CALLBACK_TYPE] = {}
        # Serializes read-modify-write command sequences per toy (None: all toys).
        self._command_locks: dict[str | None, asyncio.Lock] = {}
        # Running ramp per toy, and the ramps ended by a newer command, which
        # must not send their own stop on top of that command.
        self._ramp_tasks: dict[str, asyncio.Task[None]] = {}
        self._superseded_ramps: set[asyncio.Task[None]] = set()
        # Entity keys each platform has created, so removed toys can come back.
        self._entity_trackers: list[set[tuple[str, str]]] = []
        self._reconcile_requested = False
        self._reconcile_task: asyncio.Task[None] | None = None
        self._store = connection_store(hass, entry.entry_id)
        # Device registry ID of the Lovense Remote hub, set during entry setup.
        self.hub_device_id: str | None = None
        # Socket API entries: the open connection to Lovense, the first device
        # info it delivers, and when to try the LAN address again after it failed.
        self.socket_client: LovenseSocketClient | None = None
        self._socket_device_info = asyncio.Event()
        # Whether Lovense Remote is linked to this entry. Lovense keeps pushing
        # toys after the app ends the link but drops commands until it scans a
        # new QR code; it reports the change with an app status of 0 or 1. An
        # ended link is stored, since Lovense may not report it after a restart.
        self.app_linked = True
        self._pairing_qr_offered = False
        # Whether the app has answered GetToys locally during the current link,
        # so that a later refusal means the link has ended.
        self._local_accepted = False
        self._last_toy_list: list[Any] | None = None
        self._local_retry_at = 0.0
        if self.connection_type == CONNECTION_LOCAL:
            self.device_info = {
                "host": config[CONF_LOCAL_HOST],
                "port": config[CONF_LOCAL_PORT],
                "use_https": config.get(CONF_USE_HTTPS, False),
            }
        elif isinstance(config.get(CONF_CONNECTION_INFO), dict):
            self.device_info = dict(config[CONF_CONNECTION_INFO])

        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=timedelta(
                seconds=self.options.get(CONF_POLL_INTERVAL, SCAN_INTERVAL)
            ),
        )

    async def _async_update_data(self) -> dict[str, Any]:
        """Fetch current toys, using the configured connection mode."""
        try:
            if not self.device_info and not self.remote_available:
                if self.connection_type == CONNECTION_SOCKET:
                    raise LovenseConnectionUnavailable(
                        "Waiting for the Lovense Socket API connection"
                    )
                return {"status": "awaiting_pairing", "toys": self.toy_data}
            revision = self._toy_revision
            try:
                toys = await self._async_fetch_toys()
            except UpdateFailed as err:
                if self.device_info or isinstance(err, LovenseConnectionUnavailable):
                    raise
                # Not paired yet: the cloud is the only route, and a failure
                # there must not block setup while waiting for the callback.
                raise LovenseConnectionUnavailable(str(err)) from err
            if revision == self._toy_revision:
                self.toy_data = toys
            # Otherwise a callback landed mid-read and its reconcile read wins.
            return {"status": "connected", "toys": self.toy_data}
        except UpdateFailed:
            raise
        except (aiohttp.ClientError, TimeoutError, ValueError) as err:
            raise UpdateFailed(f"Error communicating with Lovense: {err}") from err

    @property
    def cloud_available(self) -> bool:
        """Return whether commands and toy reads can go through the cloud API."""
        return bool(
            self.connection_type not in (CONNECTION_LOCAL, CONNECTION_SOCKET)
            and self.developer_token
            and self.user_id
        )

    @property
    def socket_connected(self) -> bool:
        """Return whether the Socket API connection to Lovense is up."""
        return self.socket_client is not None and self.socket_client.connected

    @property
    def remote_available(self) -> bool:
        """Return whether commands can go through Lovense's servers."""
        return self.cloud_available or self.socket_connected

    async def _async_fetch_toys(self) -> dict[str, dict[str, Any]]:
        """Read toys locally, falling back to the cloud API for Standard entries."""
        if self.connection_type == CONNECTION_SOCKET:
            return await self._async_fetch_toys_socket()
        try:
            return await self._get_toys_local()
        except (aiohttp.ClientError, TimeoutError, UpdateFailed) as local_error:
            if self.connection_type == CONNECTION_LOCAL:
                raise
            _LOGGER.debug("Local Lovense API unavailable; trying cloud API")
            try:
                return await self._get_toys_server()
            except (aiohttp.ClientError, TimeoutError, UpdateFailed) as cloud_error:
                error_type = (
                    LovenseConnectionUnavailable
                    if isinstance(local_error, LovenseConnectionUnavailable)
                    and _is_connection_unavailable(cloud_error)
                    else UpdateFailed
                )
                raise error_type(
                    f"Local and cloud APIs unavailable: {cloud_error}"
                ) from local_error

    async def _async_fetch_toys_socket(self) -> dict[str, dict[str, Any]]:
        """Read toys locally, falling back to the toy list Lovense last pushed.

        Lovense Remote only answers local requests while it is linked, so this
        also catches link changes that happened while the socket was down.
        """
        revision = self._toy_revision
        try:
            toys = await self._get_toys_local()
        except (aiohttp.ClientError, TimeoutError, UpdateFailed) as err:
            if (
                self.app_linked
                and self._local_accepted
                and revision == self._toy_revision
                and isinstance(err, LovenseCommandError)
                and str(err.code) == _UNLINKED_CODE
            ):
                self._set_app_linked(False)
            if not self.app_linked:
                return _disconnected(self.toy_data)
            if self.socket_connected:
                return dict(self.toy_data)
            raise LovenseConnectionUnavailable(
                "Lovense Remote and the Lovense Socket API are unavailable"
            ) from err
        if revision == self._toy_revision:
            # Not overtaken by a pushed update, such as the link ending mid-read.
            if not self.app_linked:
                self._set_app_linked(True)
            self._local_accepted = True
        return toys

    async def async_load_connection_info(self) -> None:
        """Restore the last Lovense Remote address and whether its link had ended.

        The stored address is newer than the one captured during pairing, so it
        wins; without it, Standard entries would wait for a fresh callback after
        every Home Assistant restart.
        """
        if self.connection_type == CONNECTION_LOCAL:
            return
        stored = await self._store.async_load()
        if not isinstance(stored, dict):
            return
        info = dict(stored)
        if info.pop(_STORE_APP_UNLINKED, False) and self.connection_type == CONNECTION_SOCKET:
            self.app_linked = False
        if info.get("domain"):
            self.device_info = info

    @callback
    def _save_socket_state(self) -> None:
        """Store the app's address, and whether it has ended its link."""

        def data() -> dict[str, Any]:
            unlinked = {} if self.app_linked else {_STORE_APP_UNLINKED: True}
            return {**self.device_info, **unlinked}

        self._store.async_delay_save(data, 1)

    async def async_shutdown(self) -> None:
        """Stop callback reconciliation along with scheduled polling."""
        if self.socket_client is not None:
            await self.socket_client.async_close()
        self._reconcile_requested = False
        if self._reconcile_task is not None:
            self._reconcile_task.cancel()
            self._reconcile_task = None
        for cancel in self._preset_timers.values():
            cancel()
        self._preset_timers.clear()
        # Not superseded: each ramp stops its own vibration as it ends.
        self.cancel_ramps(None, superseded=False)
        await super().async_shutdown()

    def _local_candidates(self) -> list[tuple[str, bool | None]]:
        """Build ordered local endpoint candidates, including the LAN DNS fallback."""
        if self.connection_type == CONNECTION_SOCKET and time.monotonic() < self._local_retry_at:
            # Not on Lovense Remote's network a moment ago; use the socket.
            return []
        info = self.device_info
        if "host" in info:
            host = str(info["host"]).strip().strip("[]")
            host_for_url = f"[{host}]" if ":" in host else host
            port = int(info["port"])
            if info.get("use_https"):
                return [(f"https://{host_for_url}:{port}/command", self.verify_ssl)]
            return [(f"http://{host_for_url}:{port}/command", None)]

        candidates: list[tuple[str, bool | None]] = []
        domain = info.get("domain")
        https_port = info.get("httpsPort")
        http_port = info.get("httpPort")
        if domain and https_port:
            candidates.append((f"https://{domain}:{int(https_port)}/command", self.verify_ssl))
        if domain and http_port:
            candidates.append((f"http://{domain}:{int(http_port)}/command", None))
        if isinstance(domain, str):
            match = _DASHED_IP_DOMAIN.fullmatch(domain)
            if match:
                try:
                    ip_address = ipaddress.ip_address(match.group("ip").replace("-", "."))
                except ValueError:
                    ip_address = None
                if ip_address is not None:
                    if https_port:
                        candidates.append((f"https://{ip_address}:{int(https_port)}/command", False))
                    if http_port:
                        candidates.append((f"http://{ip_address}:{int(http_port)}/command", None))
        return candidates

    async def _post_json(
        self,
        url: str,
        payload: dict[str, Any],
        ssl: bool | None = None,
        headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """POST a command and validate Lovense's application-level response.

        Lovense does not always label its JSON replies, so the content type is
        not checked; a body that is not a JSON object is reported as UpdateFailed.
        """
        async with self.session.post(
            url,
            json=payload,
            headers=headers,
            timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT),
            ssl=ssl,
        ) as response:
            response.raise_for_status()
            try:
                result = await response.json(content_type=None)
            except ValueError as err:
                raise UpdateFailed("Lovense returned invalid JSON") from err
        if not isinstance(result, dict):
            raise UpdateFailed("Lovense returned a non-object response")
        code = result.get("code")
        if not _is_success_code(code):
            raise LovenseCommandError(
                "unknown" if code is None else code, result.get("message")
            )
        return result

    async def _post_command(
        self,
        url: str,
        payload: dict[str, Any],
        ssl: bool | None,
    ) -> dict[str, Any]:
        """POST one command to Lovense Remote's local API."""
        return await self._post_json(url, payload, ssl, {"X-platform": X_PLATFORM})

    async def _post_cloud(self, payload: dict[str, Any]) -> dict[str, Any]:
        """POST one command through the Standard API cloud endpoint."""
        return await self._post_json(
            API_COMMAND_SERVER,
            {"token": self.developer_token, "uid": self.user_id, **payload},
        )

    async def _get_toys_local(self) -> dict[str, dict[str, Any]]:
        """Get toys from Lovense Remote over the local API."""
        candidates = self._local_candidates()
        if not candidates:
            raise LovenseConnectionUnavailable("No local Lovense endpoint is available")
        errors: list[Exception] = []
        for url, ssl in candidates:
            try:
                result = await self._post_command(url, {"command": "GetToys"}, ssl)
                return normalize_toys(result.get("data", {}))
            except LovenseCommandError:
                raise
            except (aiohttp.ClientError, TimeoutError, UpdateFailed, ValueError) as err:
                errors.append(err)
        unreachable = all(_is_connection_unavailable(error) for error in errors)
        if unreachable:
            self._note_local_unreachable()
        error_type = LovenseConnectionUnavailable if unreachable else UpdateFailed
        raise error_type(
            "All local Lovense endpoints failed: "
            + "; ".join(str(error) for error in errors)
        )

    async def _get_toys_server(self) -> dict[str, dict[str, Any]]:
        """Get toys using the Standard API cloud command endpoint."""
        if not self.developer_token or not self.user_id:
            raise UpdateFailed("Cloud API credentials are not configured")
        result = await self._post_cloud({"command": "GetToys"})
        return normalize_toys(result.get("data", {}))

    def _note_local_unreachable(self) -> None:
        """Skip the LAN address of a Socket API entry for a while after it failed."""
        if self.connection_type == CONNECTION_SOCKET and self.socket_connected:
            self._local_retry_at = time.monotonic() + LOCAL_RETRY_INTERVAL

    def _command_lock(self, toy_id: str | None) -> asyncio.Lock:
        return self._command_locks.setdefault(toy_id, asyncio.Lock())

    async def send_command(self, command: str, **kwargs: Any) -> dict[str, Any]:
        """Send a command over local LAN, falling back to the cloud API if configured.

        A command sent to a toy replaces whatever it was doing, so it also ends
        any ramp running on that toy; otherwise the ramp's next step would undo
        it, for example restarting vibration right after a stop.
        """
        toy_id = str(kwargs["toy"]) if kwargs.get("toy") else None
        self.cancel_ramps(toy_id)
        async with self._command_lock(toy_id):
            return await self._async_send(command, kwargs)

    async def send_ramp_command(self, command: str, **kwargs: Any) -> dict[str, Any]:
        """Send one step of a running ramp without ending that ramp."""
        toy_id = str(kwargs["toy"]) if kwargs.get("toy") else None
        async with self._command_lock(toy_id):
            return await self._async_send(command, kwargs)

    @callback
    def cancel_ramps(self, toy_id: str | None, *, superseded: bool = True) -> None:
        """Cancel the ramp of one toy, or of every toy when ``toy_id`` is None.

        A superseded ramp ends without stopping vibration, since the command
        that replaced it has already decided what the toy does next.
        """
        for target in [toy_id] if toy_id else list(self._ramp_tasks):
            task = self._ramp_tasks.pop(target, None)
            if task is None or task.done():
                continue
            if superseded:
                self._superseded_ramps.add(task)
            task.cancel()

    def ramp_superseded(self) -> bool:
        """Return whether the running ramp task was replaced by a newer command."""
        return asyncio.current_task() in self._superseded_ramps

    async def async_run_ramp(
        self, toy_id: str, ramp: Coroutine[Any, Any, None]
    ) -> None:
        """Run a ramp as the toy's only ramp, until it finishes or is replaced.

        Returns normally when a newer command ends the ramp. Cancelling the
        caller cancels the ramp, which then stops vibration.
        """
        self.cancel_ramps(toy_id)
        task = self.hass.async_create_task(ramp, f"{DOMAIN} ramp {toy_id}")
        self._ramp_tasks[toy_id] = task
        try:
            await task
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if current is not None and current.cancelling():
                raise
            if task in self._superseded_ramps:
                return
            raise HomeAssistantError("Ramp was interrupted") from None
        finally:
            self._superseded_ramps.discard(task)
            if self._ramp_tasks.get(toy_id) is task:
                del self._ramp_tasks[toy_id]

    async def _async_send(self, command: str, kwargs: dict[str, Any]) -> dict[str, Any]:
        """Send one command and record its effect; the caller holds the toy's lock."""
        payload = {"command": command, "apiVer": 1, **kwargs}
        payload.setdefault("timeSec", self.options.get(CONF_DEFAULT_TIME_SEC, 0))
        toy_id = str(kwargs["toy"]) if kwargs.get("toy") else None
        try:
            result = await self._async_dispatch_command(payload, toy_id)
        except (Exception, asyncio.CancelledError) as err:
            # The command may or may not have run, so stop assuming any levels.
            self._forget_actuator_state(toy_id)
            self.async_update_listeners()
            if isinstance(err, (UpdateFailed, aiohttp.ClientError, TimeoutError)):
                raise HomeAssistantError(f"Lovense command failed: {err}") from err
            raise
        self._track_actuator_state(toy_id, command, payload)
        self._track_preset(toy_id, command, payload)
        self.async_update_listeners()
        return result

    async def _async_dispatch_command(
        self, payload: dict[str, Any], toy_id: str | None
    ) -> dict[str, Any]:
        """Deliver one command payload through the first transport that answers."""
        if self.connection_type == CONNECTION_SOCKET and not self.app_linked:
            raise UpdateFailed(
                "Lovense Remote is not linked to Home Assistant; press Show pairing QR code "
                "and scan the code with Lovense Remote"
            )
        cloud_available = self.cloud_available
        remote_available = self.remote_available
        if not self.device_info and not remote_available:
            raise UpdateFailed("No Lovense device connection is available")
        errors: list[Exception] = []
        try:
            for url, ssl in self._local_candidates():
                try:
                    return await self._post_command(url, payload, ssl)
                except LovenseCommandError as err:
                    if str(err.code) in _CLOUD_FALLBACK_CODES and remote_available:
                        continue
                    raise
                except (aiohttp.ClientError, TimeoutError, UpdateFailed) as err:
                    errors.append(err)
            if errors and all(_is_connection_unavailable(error) for error in errors):
                self._note_local_unreachable()
            if cloud_available:
                return await self._post_cloud(payload)
            if self.socket_client is not None and self.socket_connected:
                try:
                    await self.socket_client.async_send_command(payload)
                except LovenseSocketError as err:
                    errors.append(err)
                else:
                    # Lovense relays the command without reporting the result.
                    return {"code": 200}
        except LovenseCommandError as err:
            if str(err.code) == "402" and toy_id:
                self._mark_toy_disconnected(toy_id)
            raise
        raise UpdateFailed(
            "No Lovense command endpoint responded: "
            + "; ".join(str(error) for error in errors)
        )

    async def async_start_socket(self) -> None:
        """Open the Socket API connection and wait briefly for the first device info.

        The connection runs as a background task of the entry, reconnecting
        until the entry is unloaded.
        """
        if self.connection_type != CONNECTION_SOCKET:
            return
        session = self.session
        config = self.config

        async def endpoint() -> Any:
            return await async_get_socket_endpoint(
                session,
                developer_token=self.developer_token,
                user_id=self.user_id,
                user_name=self.user_name,
                platform=str(config.get(CONF_PLATFORM, "")),
            )

        self.socket_client = LovenseSocketClient(
            session, endpoint, self._handle_socket_event, self._handle_socket_connection
        )
        self.config_entry.async_create_background_task(
            self.hass, self.socket_client.async_run(), f"{DOMAIN} socket {self.user_id}"
        )
        try:
            await asyncio.wait_for(self._socket_device_info.wait(), SOCKET_STARTUP_WAIT)
        except TimeoutError:
            _LOGGER.debug("No Lovense device info yet; continuing setup")

    @callback
    def _handle_socket_connection(self, connected: bool) -> None:
        if connected and self.config_entry.state is ConfigEntryState.LOADED:
            # Reconnected: the LAN may be reachable again and the toys may have changed.
            self.config_entry.async_create_task(
                self.hass, self.async_request_refresh(), f"{DOMAIN} socket refresh"
            )
        elif not connected:
            # The LAN address may work again by the time the socket is back.
            self._local_retry_at = 0.0
        if connected and not self.app_linked:
            self._offer_pairing_qr()
        self.async_update_listeners()

    @callback
    def _handle_socket_event(self, event: str, payload: Any) -> None:
        """Apply a device or app update pushed over the Socket API."""
        if isinstance(payload, dict) and isinstance(payload.get("data"), dict):
            # Accept the payload with or without a response envelope.
            if "code" in payload or "message" in payload:
                payload = payload["data"]
        if event == EVENT_DEVICE_INFO and isinstance(payload, dict):
            self.update_socket_device_info(payload)
        elif event == EVENT_APP_ONLINE:
            _LOGGER.debug("Lovense app online state changed: %s", payload)
            online = payload.get("online") if isinstance(payload, dict) else None
            if online in (False, 0, "0", "false"):
                self._mark_all_toys_disconnected()
            elif online in (True, 1, "1", "true") and self.app_linked:
                self._restore_last_toys()
        elif event == EVENT_APP_STATUS:
            # Status 1 when Lovense Remote scans the QR code, 0 when it ends the link.
            _LOGGER.debug("Lovense app status changed: %s", payload)
            status = payload.get("status") if isinstance(payload, dict) else None
            if status in (0, "0", False, "false"):
                self._handle_app_unlinked()
            else:
                self._handle_app_linked()

    @callback
    def _handle_app_unlinked(self) -> None:
        """Show the toys as unavailable and offer a QR code to link the app again."""
        self._set_app_linked(False)
        self._mark_all_toys_disconnected()

    @callback
    def _handle_app_linked(self) -> None:
        was_linked = self.app_linked
        self._set_app_linked(True)
        if not was_linked:
            self._restore_last_toys()
        self.config_entry.async_create_task(
            self.hass, self.async_request_refresh(), f"{DOMAIN} app status refresh"
        )

    @callback
    def _set_app_linked(self, linked: bool) -> None:
        """Record whether the app is linked, and show or close the pairing QR code."""
        changed = linked != self.app_linked
        self.app_linked = linked
        if changed:
            self._local_accepted = False
            self._save_socket_state()
        if linked:
            self._pairing_qr_offered = False
            persistent_notification.async_dismiss(self.hass, self.pairing_notification_id)
            return
        if changed:
            _LOGGER.info("Lovense Remote ended its link to %s", self.config_entry.title)
        self._offer_pairing_qr()

    @callback
    def _restore_last_toys(self) -> None:
        """Show the toys Lovense last reported, without waiting for a new report."""
        if self._last_toy_list is not None:
            self._publish_toys(
                merge_callback_toys(self.toy_data, socket_toys(self._last_toy_list))
            )

    @callback
    def _offer_pairing_qr(self) -> None:
        """Show a QR code once per ended link, as soon as Lovense can provide one."""
        if not self._pairing_qr_offered and self.socket_connected:
            self.config_entry.async_create_background_task(
                self.hass, self._async_offer_pairing_qr(), f"{DOMAIN} pairing QR"
            )

    async def _async_offer_pairing_qr(self) -> None:
        try:
            await self.async_show_pairing_qr(unlinked=True)
        except HomeAssistantError as err:
            _LOGGER.warning(
                "Lovense Remote ended its link; could not show a new pairing QR code: %s", err
            )

    @property
    def pairing_notification_id(self) -> str:
        return f"{DOMAIN}_{self.config_entry.entry_id}_pairing"

    async def async_show_pairing_qr(self, *, unlinked: bool = False) -> None:
        """Show a fresh pairing QR code as a notification, to link Lovense Remote again.

        Lovense keeps reporting toys after the app ends its link to Tether, but
        drops the commands sent through its servers until the app scans again.
        """
        if self.socket_client is None or not self.socket_connected:
            raise HomeAssistantError("The Lovense Socket API is not connected")
        try:
            qr = await self.socket_client.async_request_qr()
        except (TimeoutError, LovenseSocketError) as err:
            raise HomeAssistantError(f"Could not get a pairing QR code: {err}") from err
        if unlinked and self.app_linked:
            return  # linked again in the meantime
        image_url = extract_qr_image_url(qr)
        if not image_url:
            raise HomeAssistantError("Lovense returned no displayable QR code")
        intro = (
            f"Lovense Remote ended its link to {self.config_entry.title}, so its toys "
            "can't be controlled. "
            if unlinked
            else ""
        )
        persistent_notification.async_create(
            self.hass,
            f"{intro}Scan this QR code with the Lovense Remote mobile app to link it to "
            f"{self.config_entry.title} again. The code expires after 4 hours; press "
            "Show pairing QR code on the Lovense Remote device for a new one.\n\n"
            + qr_markdown(image_url),
            title="Pair Lovense Remote",
            notification_id=self.pairing_notification_id,
        )
        if not self.app_linked:
            self._pairing_qr_offered = True

    @callback
    def update_socket_device_info(self, info: dict[str, Any]) -> None:
        """Apply a Socket API device info update: the app's address and its toys."""
        if not valid_connection_fields(info):
            _LOGGER.warning("Ignoring Lovense device info with an invalid address")
            return
        connection = connection_info_from_callback(info)
        if connection.get("domain") and connection != self.device_info:
            self.device_info = connection
            self._local_retry_at = 0.0
            self._local_accepted = False
            self._save_socket_state()
        online = self.app_linked and info.get("online") not in (False, 0, "0", "false")
        if "toyList" in info:
            self._last_toy_list = info["toyList"]
            self._publish_toys(
                merge_callback_toys(self.toy_data, socket_toys(info["toyList"], online=online))
            )
        elif not online:
            self._mark_all_toys_disconnected()
        self._socket_device_info.set()

    @callback
    def _mark_all_toys_disconnected(self) -> None:
        self._publish_toys(_disconnected(self.toy_data))

    @callback
    def update_device_info(self, device_info: dict[str, Any]) -> None:
        """Apply a Lovense callback, then confirm its toy state with GetToys.

        Callbacks can be delivered late, so their toy state is provisional: it is
        shown immediately and then replaced by a GetToys read that starts after
        the most recent callback.
        """
        info = dict(device_info)
        toys = info.pop("toys", None)
        # Keep only the address fields: commands are sent wherever device_info
        # points, so a callback must not be able to set keys such as ``host``.
        connection = connection_info_from_callback(info)
        if connection.get("domain"):
            self.device_info = connection
            self._store.async_delay_save(lambda: connection, 1)
        if toys is not None:
            self._publish_toys(merge_callback_toys(self.toy_data, normalize_toys(toys)))
        else:
            self.async_set_updated_data({"status": "connected", "toys": self.toy_data})
        self._schedule_toy_reconcile()

    @callback
    def _publish_toys(self, toys: dict[str, dict[str, Any]]) -> None:
        """Publish toy state learned outside GetToys, superseding in-flight reads."""
        self._toy_revision += 1
        self.toy_data = toys
        self.async_set_updated_data({"status": "connected", "toys": toys})

    @callback
    def _schedule_toy_reconcile(self) -> None:
        self._reconcile_requested = True
        if self._reconcile_task is None or self._reconcile_task.done():
            self._reconcile_task = self.hass.async_create_background_task(
                self._async_reconcile_toys(), f"{DOMAIN} callback toy reconcile"
            )

    async def _async_reconcile_toys(self) -> None:
        """Re-read toys until a read has started after the latest callback."""
        while self._reconcile_requested:
            self._reconcile_requested = False
            revision = self._toy_revision
            try:
                toys = await self._async_fetch_toys()
            except (aiohttp.ClientError, TimeoutError, UpdateFailed, ValueError) as err:
                _LOGGER.debug("Could not confirm Lovense callback toy state: %s", err)
            else:
                if revision == self._toy_revision:
                    self.toy_data = toys
                    self.async_set_updated_data({"status": "connected", "toys": toys})
            if self._reconcile_requested:
                await asyncio.sleep(CALLBACK_RECONCILE_COOLDOWN)

    def _mark_toy_disconnected(self, toy_id: str) -> None:
        """Publish the disconnected state when Lovense returns error 402."""
        if toy_id not in self.toy_data:
            return
        toys = dict(self.toy_data)
        toys[toy_id] = {**toys[toy_id], "status": 0, "connected": False}
        self._publish_toys(toys)

    def _track_actuator_state(
        self, toy_id: str | None, command: str, payload: dict[str, Any]
    ) -> None:
        """Record which actuator levels keep running after a successful command."""
        for target in [toy_id] if toy_id else list(self.toy_settings):
            state = next_actuator_state(
                self.toy_settings.get(target, {}), command, payload
            )
            if state:
                self.toy_settings[target] = state
            else:
                self.toy_settings.pop(target, None)

    def _forget_actuator_state(self, toy_id: str | None) -> None:
        if toy_id:
            self.toy_settings.pop(toy_id, None)
        else:
            self.toy_settings.clear()
        self._clear_presets(toy_id)

    def _track_preset(
        self, toy_id: str | None, command: str, payload: dict[str, Any]
    ) -> None:
        """Remember a started preset; any other command is assumed to replace it."""
        self._clear_presets(toy_id)
        if command != CMD_PRESET or not toy_id or not payload.get("name"):
            return
        self.toy_presets[toy_id] = str(payload["name"])
        try:
            duration = int(payload.get("timeSec") or 0)
        except (TypeError, ValueError):
            duration = 0
        if duration > 0:

            @callback
            def _expire(_now: Any) -> None:
                self._preset_timers.pop(toy_id, None)
                self.toy_presets.pop(toy_id, None)
                self.async_update_listeners()

            self._preset_timers[toy_id] = async_call_later(self.hass, duration, _expire)

    def _clear_presets(self, toy_id: str | None) -> None:
        for target in [toy_id] if toy_id else list(self.toy_presets):
            self.toy_presets.pop(target, None)
            if cancel := self._preset_timers.pop(target, None):
                cancel()

    @callback
    def register_entity_tracker(self, tracked: set[tuple[str, str]]) -> CALLBACK_TYPE:
        """Share a platform's created (toy ID, key) set so removed toys can return."""
        self._entity_trackers.append(tracked)
        return lambda: self._entity_trackers.remove(tracked)

    @callback
    def forget_toy(self, toy_id: str) -> None:
        """Drop all state of a toy whose device the user deleted."""
        for tracked in self._entity_trackers:
            tracked.difference_update({entry for entry in tracked if entry[0] == toy_id})
        self.toy_settings.pop(toy_id, None)
        self._clear_presets(toy_id)
        self.cancel_ramps(toy_id, superseded=False)

    async def send_unified_command(self, toy_id: str, **settings: Any) -> None:
        """Send combined actuator state without stopping unrelated actuators.

        ``None`` leaves an actuator unchanged, except ``stroke_range=None`` which
        clears the range. ``position`` sends a one-shot Position command.
        """
        unknown = set(settings) - _UNIFIED_SETTINGS
        if unknown:
            raise ValueError(
                f"Unsupported Lovense actuator settings: {', '.join(sorted(unknown))}"
            )
        position = settings.pop("position", None)
        changes = {
            key: value
            for key, value in settings.items()
            if value is not None or key == "stroke_range"
        }
        if position is not None:
            if changes:
                raise ValueError("Position cannot be combined with other actuator settings")
            await self.send_command(
                CMD_POSITION,
                value=str(int(position)),
                toy=toy_id,
            )
            return
        if not changes:
            raise ValueError("At least one Lovense actuator setting is required")

        self.cancel_ramps(toy_id)
        async with self._command_lock(toy_id):
            state = dict(self.toy_settings.get(toy_id, {}))
            for key in changes:
                for stale in ACTUATOR_OVERLAPS.get(key, ()):
                    state.pop(stale, None)
            action = build_function_action({**state, **changes}, changes)
            if action:
                await self._async_send(
                    CMD_FUNCTION,
                    {
                        "action": action,
                        "timeSec": 0,
                        "toy": toy_id,
                        "stopPrevious": 0,
                    },
                )
            # Commit only after Lovense accepted the command; also records clears
            # such as stroke_range=None that the action string cannot express.
            self.toy_settings.setdefault(toy_id, {}).update(changes)
        self.async_update_listeners()
