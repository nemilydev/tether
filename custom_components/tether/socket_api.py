"""Client for the Lovense Standard Socket API; no Home Assistant imports.

Lovense's socket server speaks Socket.IO 2 (Engine.IO protocol 3). Only the
small part of that protocol the Socket API uses is implemented here, over an
aiohttp WebSocket, so Tether needs no extra requirement that could conflict
with the Socket.IO libraries other integrations pin.

Home Assistant opens the connection to Lovense, so unlike the Standard API
callback, nothing has to be reachable from the internet.
"""
from __future__ import annotations

import asyncio
import json
import logging
import secrets
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlparse

import aiohttp

_LOGGER = logging.getLogger(__name__)

API_GET_TOKEN = "https://api.lovense-api.com/api/basicApi/getToken"
API_GET_SOCKET_URL = "https://api.lovense-api.com/api/basicApi/getSocketUrl"

EVENT_GET_QRCODE = "basicapi_get_qrcode_ts"
EVENT_QRCODE = "basicapi_get_qrcode_tc"
EVENT_SEND_COMMAND = "basicapi_send_toy_command_ts"
EVENT_DEVICE_INFO = "basicapi_update_device_info_tc"
EVENT_APP_STATUS = "basicapi_update_app_status_tc"
EVENT_APP_ONLINE = "basicapi_update_app_online_tc"

REQUEST_TIMEOUT = 10  # seconds
_DEFAULT_PATH = "/socket.io"
_RECONNECT_DELAYS = (1, 2, 5, 10, 30, 60)  # seconds
# Seconds; the first refusal may be a hiccup, but credentials rarely fix themselves.
_AUTH_RETRY_DELAYS = (30, 300)
# A connection that lasted this many seconds worked, so backoff starts afresh.
_STABLE_CONNECTION = 60

# Engine.IO 3 packet types (first character of every frame)
_EIO_OPEN = "0"
_EIO_CLOSE = "1"
_EIO_PING = "2"
_EIO_PONG = "3"
_EIO_MESSAGE = "4"
# Socket.IO 2 packet types (character after the Engine.IO message type)
_SIO_CONNECT = "0"
_SIO_DISCONNECT = "1"
_SIO_EVENT = "2"
_SIO_ERROR = "4"


class LovenseSocketError(Exception):
    """The Socket API connection failed or broke the protocol."""


class LovenseSocketAuthError(LovenseSocketError):
    """Lovense refused the developer token, user ID or platform name."""


@dataclass(frozen=True)
class SocketEndpoint:
    """Where to open the Socket.IO connection, as returned by getSocketUrl."""

    url: str
    path: str


def _describe_error(err: Exception) -> str:
    """Describe an error without the socket URL, whose query holds an access token."""
    if isinstance(err, aiohttp.ClientResponseError):
        return f"HTTP {err.status}"
    if isinstance(err, aiohttp.InvalidURL):
        return "invalid URL"
    return str(err) or type(err).__name__


async def _post_api(
    session: aiohttp.ClientSession, url: str, payload: dict[str, Any]
) -> dict[str, Any]:
    """POST to a Socket API HTTP endpoint and return its ``data`` object."""
    async with session.post(
        url, json=payload, timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT)
    ) as response:
        response.raise_for_status()
        try:
            result = await response.json(content_type=None)
        except ValueError as err:
            raise LovenseSocketError("Lovense returned invalid JSON") from err
    if not isinstance(result, dict):
        raise LovenseSocketError("Lovense returned a non-object response")
    if str(result.get("code")) not in {"0", "200"}:
        raise LovenseSocketAuthError(
            str(result.get("message") or f"Lovense error {result.get('code')}")
        )
    data = result.get("data")
    if not isinstance(data, dict):
        raise LovenseSocketError("Lovense response has no data")
    return data


async def async_get_socket_endpoint(
    session: aiohttp.ClientSession,
    *,
    developer_token: str,
    user_id: str,
    user_name: str,
    platform: str,
) -> SocketEndpoint:
    """Exchange the developer token for a user auth token, then a socket URL."""
    token_data = await _post_api(
        session,
        API_GET_TOKEN,
        {"token": developer_token, "uid": user_id, "uname": user_name},
    )
    auth_token = token_data.get("authToken")
    if not isinstance(auth_token, str) or not auth_token:
        raise LovenseSocketError("Lovense returned no auth token")
    url_data = await _post_api(
        session, API_GET_SOCKET_URL, {"platform": platform, "authToken": auth_token}
    )
    url = url_data.get("socketIoUrl")
    path = url_data.get("socketIoPath")
    if not isinstance(url, str) or not url.strip():
        raise LovenseSocketError("Lovense returned no socket URL")
    return SocketEndpoint(
        url=url.strip(), path=path.strip() if isinstance(path, str) and path.strip() else ""
    )


def build_websocket_url(endpoint: SocketEndpoint) -> tuple[str, str, str]:
    """Return the Engine.IO WebSocket URL, Socket.IO namespace and query.

    As in the Socket.IO 2 JavaScript client, the URL's path names the
    namespace, its query string is sent along, and ``path`` is where the
    server listens.
    """
    url = endpoint.url
    if "://" not in url:
        url = f"https://{url}"
    parsed = urlparse(url)
    scheme = {"http": "ws", "https": "wss", "ws": "ws", "wss": "wss"}.get(parsed.scheme)
    if scheme is None or not parsed.netloc:
        raise LovenseSocketError("Lovense returned an unsupported socket URL")
    namespace = parsed.path.rstrip("/") or "/"
    query = parsed.query
    path = "/" + (endpoint.path or _DEFAULT_PATH).strip("/") + "/"
    params = [
        *parse_qsl(query, keep_blank_values=True),
        ("EIO", "3"),
        ("transport", "websocket"),
    ]
    return f"{scheme}://{parsed.netloc}{path}?{urlencode(params)}", namespace, query


def encode_event(namespace: str, event: str, data: Any) -> str:
    """Encode a Socket.IO 2 EVENT frame."""
    prefix = "" if namespace == "/" else f"{namespace},"
    body = json.dumps([event, data], separators=(",", ":"))
    return f"{_EIO_MESSAGE}{_SIO_EVENT}{prefix}{body}"


def decode_message(frame: str) -> tuple[str, str, Any]:
    """Decode a Socket.IO 2 packet from an Engine.IO MESSAGE frame.

    Returns the packet type, its namespace and its JSON data (or None).
    """
    if len(frame) < 2 or frame[0] != _EIO_MESSAGE:
        raise LovenseSocketError("Not a Socket.IO message")
    packet_type = frame[1]
    rest = frame[2:]
    namespace = "/"
    if rest.startswith("/"):
        namespace, _, rest = rest.partition(",")
        namespace = namespace.partition("?")[0]
    # Skip an acknowledgement ID, if any.
    index = 0
    while index < len(rest) and rest[index].isdigit():
        index += 1
    rest = rest[index:]
    if not rest:
        return packet_type, namespace, None
    try:
        return packet_type, namespace, json.loads(rest)
    except (ValueError, RecursionError) as err:
        raise LovenseSocketError("Invalid Socket.IO payload") from err


def parse_payload(value: Any) -> Any:
    """Lovense sends event payloads as JSON strings; decode them when they are."""
    if isinstance(value, str):
        try:
            return json.loads(value)
        except (ValueError, RecursionError):
            return value
    return value


class LovenseSocketClient:
    """Keep one Socket API connection open, reconnecting until closed."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        endpoint_factory: Callable[[], Awaitable[SocketEndpoint]],
        on_event: Callable[[str, Any], None],
        on_connection_change: Callable[[bool], None] | None = None,
    ) -> None:
        self._session = session
        self._endpoint_factory = endpoint_factory
        self._on_event = on_event
        self._on_connection_change = on_connection_change
        self._ws: aiohttp.ClientWebSocketResponse | None = None
        self._namespace = "/"
        self._connected = asyncio.Event()
        self._closing = False
        self._connected_at: float | None = None
        self._qr_waiters: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self.last_error: str | None = None

    @property
    def connected(self) -> bool:
        return self._connected.is_set()

    async def async_wait_connected(self, timeout: float) -> bool:
        """Wait up to ``timeout`` seconds for the connection; return whether it is up."""
        try:
            await asyncio.wait_for(self._connected.wait(), timeout)
        except TimeoutError:
            return False
        return True

    async def async_run(self) -> None:
        """Connect and keep reconnecting with backoff until ``async_close``."""
        attempt = 0
        refusals = 0
        while not self._closing:
            refused = False
            error = "connection closed"
            self._connected_at = None
            try:
                endpoint = await self._endpoint_factory()
                await self._async_run_connection(endpoint)
            except LovenseSocketAuthError as err:
                refused = True
                error = str(err)
                _LOGGER.warning("Lovense Socket API refused the credentials: %s", err)
            except (OSError, aiohttp.ClientError, LovenseSocketError) as err:
                error = _describe_error(err)
            except Exception as err:  # nothing else restarts this task, so keep going
                error = type(err).__name__
                _LOGGER.exception("Unexpected Lovense Socket API error")
            finally:
                self._set_connected(False)
            if self._closing:
                return
            self.last_error = error
            if self._connected_at is not None:
                refusals = 0
                if time.monotonic() - self._connected_at >= _STABLE_CONNECTION:
                    attempt = 0
            if refused:
                delay = _AUTH_RETRY_DELAYS[min(refusals, len(_AUTH_RETRY_DELAYS) - 1)]
                refusals += 1
            else:
                delay = _RECONNECT_DELAYS[min(attempt, len(_RECONNECT_DELAYS) - 1)]
                attempt += 1
            _LOGGER.debug("Lovense Socket API is down (%s); retrying in %s s", error, delay)
            await asyncio.sleep(delay)

    async def async_close(self) -> None:
        """Close the connection and stop reconnecting."""
        self._closing = True
        self._set_connected(False)
        if self._ws is not None and not self._ws.closed:
            await self._ws.close()

    async def async_emit(self, event: str, data: Any) -> None:
        """Send one event; raises LovenseSocketError while disconnected."""
        ws = self._ws
        if not self.connected or ws is None or ws.closed:
            raise LovenseSocketError("Lovense Socket API is not connected")
        try:
            await ws.send_str(encode_event(self._namespace, event, data))
        except (aiohttp.ClientError, ConnectionError, RuntimeError) as err:
            raise LovenseSocketError(f"Could not send to Lovense: {err}") from err

    async def async_send_command(self, payload: dict[str, Any]) -> None:
        """Send a Standard API command for Lovense to relay to the app."""
        await self.async_emit(EVENT_SEND_COMMAND, payload)

    async def async_request_qr(self, timeout: float = REQUEST_TIMEOUT) -> dict[str, Any]:
        """Ask Lovense for the pairing QR code; returns the response ``data``."""
        ack_id = secrets.token_hex(8)
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._qr_waiters[ack_id] = future
        try:
            await self.async_emit(EVENT_GET_QRCODE, {"ackId": ack_id})
            return await asyncio.wait_for(future, timeout)
        finally:
            self._qr_waiters.pop(ack_id, None)

    def _set_connected(self, connected: bool) -> None:
        if connected == self.connected:
            return
        if connected:
            self._connected.set()
            self._connected_at = time.monotonic()
            self.last_error = None
        else:
            self._connected.clear()
            for future in self._qr_waiters.values():
                if not future.done():
                    future.set_exception(LovenseSocketError("Lovense Socket API disconnected"))
        if self._on_connection_change is not None:
            self._on_connection_change(connected)

    async def _async_run_connection(self, endpoint: SocketEndpoint) -> None:
        """Run one connection until it closes; raises on failures."""
        url, namespace, query = build_websocket_url(endpoint)
        self._namespace = namespace
        async with asyncio.timeout(REQUEST_TIMEOUT):
            ws = await self._session.ws_connect(
                url, timeout=aiohttp.ClientWSTimeout(ws_close=REQUEST_TIMEOUT), autoping=True
            )
        self._ws = ws
        try:
            ping_interval, ping_timeout = await self._async_open(ws, namespace, query)
            self._set_connected(True)
            _LOGGER.debug("Connected to the Lovense Socket API")
            await self._async_receive(ws, ping_interval, ping_timeout)
        finally:
            self._ws = None
            await ws.close()

    async def _async_open(
        self, ws: aiohttp.ClientWebSocketResponse, namespace: str, query: str
    ) -> tuple[float, float]:
        """Complete the Engine.IO handshake and join the namespace."""
        frame = await self._async_receive_text(ws, REQUEST_TIMEOUT)
        if not frame.startswith(_EIO_OPEN):
            raise LovenseSocketError("Lovense did not open the socket")
        try:
            handshake = json.loads(frame[1:])
            ping_interval = float(handshake.get("pingInterval", 25000)) / 1000
            ping_timeout = float(handshake.get("pingTimeout", 20000)) / 1000
        except (AttributeError, TypeError, ValueError) as err:
            raise LovenseSocketError("Invalid socket handshake") from err
        if namespace != "/":
            suffix = f"?{query}" if query else ""
            await ws.send_str(f"{_EIO_MESSAGE}{_SIO_CONNECT}{namespace}{suffix},")
        # Wait for the server to confirm the namespace (sent unasked for "/").
        deadline = time.monotonic() + REQUEST_TIMEOUT
        while True:
            frame = await self._async_receive_text(ws, max(0.0, deadline - time.monotonic()))
            if frame == _EIO_PING:
                await ws.send_str(_EIO_PONG)
                continue
            if not frame.startswith(_EIO_MESSAGE):
                continue
            packet_type, packet_namespace, data = decode_message(frame)
            if packet_namespace != namespace:
                continue
            if packet_type == _SIO_CONNECT:
                return ping_interval, ping_timeout
            if packet_type == _SIO_ERROR:
                raise LovenseSocketAuthError(f"Lovense refused the socket: {data}")
            if packet_type == _SIO_EVENT:
                self._dispatch(data)

    async def _async_receive(
        self, ws: aiohttp.ClientWebSocketResponse, ping_interval: float, ping_timeout: float
    ) -> None:
        """Read frames and send Engine.IO 3 pings until the connection ends."""
        last_pong = time.monotonic()
        next_ping = last_pong + ping_interval
        while not self._closing:
            now = time.monotonic()
            if now - last_pong > ping_interval + ping_timeout:
                raise LovenseSocketError("Lovense stopped answering pings")
            if now >= next_ping:
                await ws.send_str(_EIO_PING)
                next_ping = now + ping_interval
            try:
                frame = await self._async_receive_text(
                    ws, max(0.1, min(next_ping, last_pong + ping_interval + ping_timeout) - now)
                )
            except TimeoutError:
                continue
            if frame == _EIO_PONG:
                last_pong = time.monotonic()
            elif frame == _EIO_PING:
                await ws.send_str(_EIO_PONG)
            elif frame == _EIO_CLOSE:
                return
            elif frame.startswith(_EIO_MESSAGE):
                last_pong = time.monotonic()  # any traffic proves the link is alive
                packet_type, namespace, data = decode_message(frame)
                if namespace != self._namespace:
                    continue
                if packet_type == _SIO_EVENT:
                    self._dispatch(data)
                elif packet_type == _SIO_DISCONNECT:
                    return
                elif packet_type == _SIO_ERROR:
                    raise LovenseSocketError(f"Lovense socket error: {data}")

    async def _async_receive_text(
        self, ws: aiohttp.ClientWebSocketResponse, timeout: float
    ) -> str:
        message = await asyncio.wait_for(ws.receive(), timeout)
        if message.type == aiohttp.WSMsgType.TEXT:
            return str(message.data)
        if message.type in (
            aiohttp.WSMsgType.CLOSE,
            aiohttp.WSMsgType.CLOSING,
            aiohttp.WSMsgType.CLOSED,
            aiohttp.WSMsgType.ERROR,
        ):
            raise LovenseSocketError("Lovense closed the socket")
        return ""  # binary frames are not used by the Socket API

    def _dispatch(self, data: Any) -> None:
        """Hand an EVENT packet to the QR waiters and the event callback."""
        if not isinstance(data, list) or not data or not isinstance(data[0], str):
            return
        event = data[0]
        payload = parse_payload(data[1]) if len(data) > 1 else None
        if event == EVENT_QRCODE:
            self._resolve_qr(payload)
            return
        try:
            self._on_event(event, payload)
        except Exception:  # one bad payload must not drop the connection
            _LOGGER.exception("Error handling Lovense Socket API event %s", event)

    def _resolve_qr(self, payload: Any) -> None:
        if not isinstance(payload, dict):
            return
        data = payload.get("data")
        if not isinstance(data, dict):
            return
        future = self._qr_waiters.get(str(data.get("ackId")))
        if future is None or future.done():
            return
        if str(payload.get("code", 0)) not in {"0", "200"}:
            future.set_exception(
                LovenseSocketError(str(payload.get("message") or "QR code request failed"))
            )
        else:
            future.set_result(data)

