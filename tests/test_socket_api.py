"""Socket API client, coordinator and config flow tests against a fake Lovense server."""
from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta
from typing import Any
from unittest.mock import AsyncMock, patch

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from homeassistant.components import persistent_notification
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from custom_components.tether.const import (
    CONF_CONNECTION_INFO,
    CONF_CONNECTION_TYPE,
    CONF_DEVELOPER_TOKEN,
    CONF_PLATFORM,
    CONF_SKIP_PAIRING_CHECK,
    CONF_USER_ID,
    CONF_USER_NAME,
    CONNECTION_SOCKET,
    DOMAIN,
)
from custom_components.tether.coordinator import (
    LovenseCommandError,
    LovenseCoordinator,
    connection_store,
)
from custom_components.tether.diagnostics import async_get_config_entry_diagnostics
from custom_components.tether.socket_api import (
    EVENT_APP_ONLINE,
    EVENT_APP_STATUS,
    EVENT_DEVICE_INFO,
    EVENT_GET_QRCODE,
    EVENT_SEND_COMMAND,
    LovenseSocketAuthError,
    LovenseSocketClient,
    LovenseSocketError,
    SocketEndpoint,
    build_websocket_url,
    decode_message,
    encode_event,
)
from custom_components.tether.utils import parse_toy_functions, socket_toys

from .conftest import USER_ID

NAMESPACE = "/developer"
SOCKET_DATA: dict[str, Any] = {
    CONF_CONNECTION_TYPE: CONNECTION_SOCKET,
    CONF_DEVELOPER_TOKEN: "dev-token",
    CONF_PLATFORM: "My Site",
    CONF_USER_ID: USER_ID,
    CONF_USER_NAME: "Home Assistant",
}
TOY = {
    "id": "nora1",
    "name": "Nora",
    "toyType": "nora",
    "nickname": "My Nora",
    "hVersion": "3",
    "fVersion": 300,
    "battery": 90,
    "connected": True,
}


class FakeLovense:
    """Speak just enough Socket.IO 2 to stand in for Lovense's socket server."""

    def __init__(self) -> None:
        self.ws: web.WebSocketResponse | None = None
        self.query: dict[str, str] = {}
        self.events: list[tuple[str, Any]] = []
        self.joined = asyncio.Event()
        self.server: TestServer | None = None

    @property
    def endpoint(self) -> SocketEndpoint:
        assert self.server is not None
        return SocketEndpoint(
            url=f"http://127.0.0.1:{self.server.port}{NAMESPACE}?ntoken=abc", path="/sio"
        )

    async def handle(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        self.ws = ws
        self.query = dict(request.query)
        await ws.send_str('0{"sid":"s1","upgrades":[],"pingInterval":25000,"pingTimeout":5000}')
        await ws.send_str("40")
        async for message in ws:
            text = message.data
            if text.startswith(f"40{NAMESPACE}"):
                await ws.send_str(f"40{NAMESPACE},")
                self.joined.set()
            elif text == "2":
                await ws.send_str("3")
            elif text.startswith(f"42{NAMESPACE},"):
                event, data = json.loads(text[len(f"42{NAMESPACE},") :])
                self.events.append((event, data))
                if event == "basicapi_get_qrcode_ts":
                    await self.push(
                        "basicapi_get_qrcode_tc",
                        {
                            "code": 0,
                            "message": "Success",
                            "data": {
                                "qrcode": "raw",
                                "qrcodeUrl": "https://example.com/qr.png",
                                "ackId": data["ackId"],
                            },
                        },
                    )
        return ws

    async def push(self, event: str, data: Any) -> None:
        """Send an event the way Lovense does, with a JSON string payload."""
        assert self.ws is not None
        await self.ws.send_str(f"42{NAMESPACE}," + json.dumps([event, json.dumps(data)]))

    async def wait_for_event(self, name: str) -> Any:
        for _ in range(200):
            for event, data in self.events:
                if event == name:
                    return data
            await asyncio.sleep(0.01)
        raise AssertionError(f"{name} was not received")


@pytest.fixture
async def fake_lovense(socket_enabled: None) -> AsyncIterator[FakeLovense]:
    fake = FakeLovense()
    app = web.Application()
    app.router.add_get("/sio/", fake.handle)
    fake.server = TestServer(app, host="127.0.0.1")
    await fake.server.start_server()
    yield fake
    await fake.server.close()


def device_info(**overrides: Any) -> dict[str, Any]:
    return {
        "deviceCode": "abc",
        "online": True,
        "appVersion": "7.80.0",
        "platform": "android",
        "appType": "remote",
        "toyList": [TOY],
        **overrides,
    }


# Protocol helpers


def test_websocket_url_keeps_namespace_query_and_path() -> None:
    url, namespace, query = build_websocket_url(
        SocketEndpoint(url="https://socket.example.com/developer?ntoken=abc", path="/sio")
    )
    assert url == "wss://socket.example.com/sio/?ntoken=abc&EIO=3&transport=websocket"
    assert (namespace, query) == ("/developer", "ntoken=abc")


def test_websocket_url_defaults() -> None:
    url, namespace, _ = build_websocket_url(SocketEndpoint(url="socket.example.com", path=""))
    assert url == "wss://socket.example.com/socket.io/?EIO=3&transport=websocket"
    assert namespace == "/"


def test_messages_round_trip() -> None:
    frame = encode_event("/developer", "event", {"a": 1})
    assert frame == '42/developer,["event",{"a":1}]'
    assert decode_message(frame) == ("2", "/developer", ["event", {"a": 1}])
    assert decode_message("40/developer?ntoken=abc,") == ("0", "/developer", None)
    assert decode_message('4312["ack"]') == ("3", "/", ["ack"])


def test_socket_toys_map_to_get_toys_shape() -> None:
    toys = socket_toys([TOY, {"id": "t2", "connected": False}, "junk", {"name": "no id"}])
    assert set(toys) == {"nora1", "t2"}
    assert toys["nora1"]["nickName"] == "My Nora"
    assert (toys["nora1"]["status"], toys["t2"]["status"]) == (1, 0)
    assert socket_toys([TOY], online=False)["nora1"]["connected"] is False


def test_toy_type_supplies_functions_only_when_none_are_reported() -> None:
    assert parse_toy_functions({"toyType": "nora"}) == ["Vibrate", "Rotate"]
    assert parse_toy_functions({"toyType": "Solace Pro"}) == ["Thrusting", "Stroke"]
    assert parse_toy_functions({"toyType": "lush"}) == []
    assert parse_toy_functions({"toyType": "nora", "fullFunctionNames": ["Vibrate"]}) == [
        "Vibrate"
    ]


# Client


async def test_client_pairs_receives_events_and_sends_commands(
    fake_lovense: FakeLovense,
) -> None:
    received: list[tuple[str, Any]] = []
    states: list[bool] = []

    async def endpoint() -> SocketEndpoint:
        return fake_lovense.endpoint

    async with aiohttp.ClientSession() as session:
        client = LovenseSocketClient(
            session, endpoint, lambda event, data: received.append((event, data)), states.append
        )
        task = asyncio.create_task(client.async_run())
        try:
            assert await client.async_wait_connected(5)
            assert fake_lovense.query["ntoken"] == "abc"
            assert fake_lovense.query["EIO"] == "3"

            qr = await client.async_request_qr(timeout=5)
            assert qr["qrcodeUrl"] == "https://example.com/qr.png"

            await fake_lovense.push(EVENT_DEVICE_INFO, device_info())
            for _ in range(200):
                if received:
                    break
                await asyncio.sleep(0.01)
            assert received == [(EVENT_DEVICE_INFO, device_info())]

            await client.async_send_command({"command": "Function", "action": "Vibrate:5"})
            assert await fake_lovense.wait_for_event(EVENT_SEND_COMMAND) == {
                "command": "Function",
                "action": "Vibrate:5",
            }
        finally:
            await client.async_close()
            await asyncio.wait_for(task, 5)
    assert states == [True, False]


async def test_client_retries_after_refused_credentials() -> None:
    calls = 0

    async def endpoint() -> SocketEndpoint:
        nonlocal calls
        calls += 1
        raise LovenseSocketAuthError("Invalid token")

    async with aiohttp.ClientSession() as session:
        client = LovenseSocketClient(session, endpoint, lambda *_: None)
        task = asyncio.create_task(client.async_run())
        await asyncio.sleep(0.05)
        assert calls == 1
        assert client.last_error == "Invalid token"
        assert not client.connected
        await client.async_close()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


async def _run_until_delays(
    client: LovenseSocketClient, count: int, clock: list[float] | None = None
) -> list[float]:
    """Run the client without waiting between attempts; return the delays it chose."""
    delays: list[float] = []

    async def sleep(delay: float) -> None:
        delays.append(delay)
        if len(delays) == count:
            await client.async_close()

    with (
        patch("custom_components.tether.socket_api.asyncio.sleep", sleep),
        patch(
            "custom_components.tether.socket_api.time.monotonic",
            (lambda: clock[0]) if clock is not None else time.monotonic,
        ),
    ):
        await asyncio.wait_for(client.async_run(), 5)
    return delays


async def test_client_backs_off_and_survives_unexpected_errors() -> None:
    errors = [
        aiohttp.ClientConnectionError("down"),
        ConnectionResetError("reset"),
        KeyError("surprise"),
        TimeoutError(),
    ]

    async def endpoint() -> SocketEndpoint:
        raise errors.pop(0)

    async with aiohttp.ClientSession() as session:
        client = LovenseSocketClient(session, endpoint, lambda *_: None)
        assert await _run_until_delays(client, 4) == [1, 2, 5, 10]
    assert client.last_error == "TimeoutError"


async def test_client_waits_longer_after_repeated_refusals() -> None:
    async def endpoint() -> SocketEndpoint:
        raise LovenseSocketAuthError("Invalid token")

    async with aiohttp.ClientSession() as session:
        client = LovenseSocketClient(session, endpoint, lambda *_: None)
        assert await _run_until_delays(client, 3) == [30, 300, 300]


@pytest.mark.parametrize(
    ("lasted", "expected"), [(3600, [1, 1, 1]), (0, [1, 2, 5])], ids=["stable", "brief"]
)
async def test_client_only_resets_backoff_after_a_stable_connection(
    lasted: float, expected: list[float]
) -> None:
    clock = [1000.0]

    async def endpoint() -> SocketEndpoint:
        return SocketEndpoint(url="https://socket.example.com", path="")

    async def run_connection(_endpoint: SocketEndpoint) -> None:
        client._set_connected(True)
        clock[0] += lasted
        raise LovenseSocketError("Lovense closed the socket")

    async with aiohttp.ClientSession() as session:
        client = LovenseSocketClient(session, endpoint, lambda *_: None)
        with patch.object(client, "_async_run_connection", run_connection):
            assert await _run_until_delays(client, 3, clock) == expected


async def test_client_keeps_the_socket_token_out_of_errors(socket_enabled: None) -> None:
    async def refuse(request: web.Request) -> web.Response:
        return web.Response(status=403)

    app = web.Application()
    app.router.add_get("/sio/", refuse)
    server = TestServer(app, host="127.0.0.1")
    await server.start_server()

    async def endpoint() -> SocketEndpoint:
        return SocketEndpoint(url=f"http://127.0.0.1:{server.port}/?ntoken=secret", path="/sio")

    try:
        async with aiohttp.ClientSession() as session:
            client = LovenseSocketClient(session, endpoint, lambda *_: None)
            await _run_until_delays(client, 1)
        assert client.last_error == "HTTP 403"
    finally:
        await server.close()


# Config entry


async def test_socket_entry_creates_toys_and_sends_commands_through_lovense(
    hass: HomeAssistant, fake_lovense: FakeLovense
) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN, title=f"Tether ({USER_ID})", unique_id=USER_ID, data=SOCKET_DATA
    )
    entry.add_to_hass(hass)

    async def endpoint(*args: Any, **kwargs: Any) -> SocketEndpoint:
        assert kwargs["platform"] == "My Site"
        return fake_lovense.endpoint

    with patch("custom_components.tether.coordinator.async_get_socket_endpoint", endpoint):
        setup = hass.async_create_task(hass.config_entries.async_setup(entry.entry_id))
        await asyncio.wait_for(fake_lovense.joined.wait(), 5)
        await fake_lovense.push(EVENT_DEVICE_INFO, device_info())
        assert await setup
        await hass.async_block_till_done()
        assert entry.state is ConfigEntryState.LOADED

        registry = er.async_get(hass)
        light = registry.async_get_entity_id("light", DOMAIN, f"{entry.entry_id}_nora1_vibration")
        rotate = registry.async_get_entity_id("number", DOMAIN, f"{entry.entry_id}_nora1_rotate")
        connectivity = registry.async_get_entity_id(
            "binary_sensor", DOMAIN, f"{entry.entry_id}_nora1_connectivity"
        )
        assert light and rotate and connectivity
        assert hass.states.get(connectivity).state == "on"

        await hass.services.async_call(
            "light", "turn_on", {"entity_id": light, "brightness_pct": 50}, blocking=True
        )
        command = await fake_lovense.wait_for_event(EVENT_SEND_COMMAND)
        assert command["command"] == "Function"
        assert command["toy"] == "nora1"
        assert command["action"].startswith("Vibrate:")

        await fake_lovense.push(EVENT_APP_ONLINE, {"online": False})
        for _ in range(200):
            await hass.async_block_till_done()
            if hass.states.get(connectivity).state == "off":
                break
            await asyncio.sleep(0.01)
        assert hass.states.get(connectivity).state == "off"

        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


async def test_socket_entry_skips_unreachable_lan_address(
    hass: HomeAssistant, fake_lovense: FakeLovense
) -> None:
    """A LAN address that failed is skipped while the socket is up."""
    entry = MockConfigEntry(domain=DOMAIN, unique_id=USER_ID, data=SOCKET_DATA)
    entry.add_to_hass(hass)

    async def endpoint(*args: Any, **kwargs: Any) -> SocketEndpoint:
        return fake_lovense.endpoint

    with patch("custom_components.tether.coordinator.async_get_socket_endpoint", endpoint):
        setup = hass.async_create_task(hass.config_entries.async_setup(entry.entry_id))
        await asyncio.wait_for(fake_lovense.joined.wait(), 5)
        await fake_lovense.push(EVENT_DEVICE_INFO, device_info())
        assert await setup
        await hass.async_block_till_done()
        coordinator = entry.runtime_data
        coordinator.update_socket_device_info(
            device_info(domain="192-0-2-44.lovense.club", httpsPort=30010)
        )
        assert coordinator._local_candidates()
        coordinator._note_local_unreachable()
        assert coordinator._local_candidates() == []
        # An address outside lovense.club is never used.
        coordinator.update_socket_device_info(device_info(domain="evil.example.com"))
        assert coordinator.device_info["domain"] == "192-0-2-44.lovense.club"

        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


async def test_pairing_button_shows_a_new_qr_code_until_the_app_links(
    hass: HomeAssistant, fake_lovense: FakeLovense
) -> None:
    """Ending the link in Lovense Remote needs a new scan; the hub offers the QR code."""
    entry = MockConfigEntry(
        domain=DOMAIN, title=f"Tether ({USER_ID})", unique_id=USER_ID, data=SOCKET_DATA
    )
    entry.add_to_hass(hass)

    async def endpoint(*args: Any, **kwargs: Any) -> SocketEndpoint:
        return fake_lovense.endpoint

    with patch("custom_components.tether.coordinator.async_get_socket_endpoint", endpoint):
        setup = hass.async_create_task(hass.config_entries.async_setup(entry.entry_id))
        await asyncio.wait_for(fake_lovense.joined.wait(), 5)
        await fake_lovense.push(EVENT_DEVICE_INFO, device_info())
        assert await setup
        await hass.async_block_till_done()

        button = er.async_get(hass).async_get_entity_id(
            "button", DOMAIN, f"{entry.entry_id}_pairing_qr"
        )
        assert button
        await hass.services.async_call("button", "press", {"entity_id": button}, blocking=True)
        notifications = persistent_notification._async_get_or_create_notifications(hass)
        notification = notifications[f"{DOMAIN}_{entry.entry_id}_pairing"]
        assert "https://example.com/qr.png" in notification["message"]

        await fake_lovense.push(EVENT_APP_STATUS, {"status": 1})
        for _ in range(200):
            await hass.async_block_till_done()
            if f"{DOMAIN}_{entry.entry_id}_pairing" not in notifications:
                break
            await asyncio.sleep(0.01)
        assert f"{DOMAIN}_{entry.entry_id}_pairing" not in notifications

        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


async def test_ended_link_makes_toys_unavailable_and_offers_a_qr_code(
    hass: HomeAssistant, fake_lovense: FakeLovense
) -> None:
    """Lovense sends app status 0 when the app ends the link, and 1 once it scans again."""
    entry = MockConfigEntry(
        domain=DOMAIN, title=f"Tether ({USER_ID})", unique_id=USER_ID, data=SOCKET_DATA
    )
    entry.add_to_hass(hass)
    notification_id = f"{DOMAIN}_{entry.entry_id}_pairing"
    notifications = persistent_notification._async_get_or_create_notifications(hass)

    async def endpoint(*args: Any, **kwargs: Any) -> SocketEndpoint:
        return fake_lovense.endpoint

    async def wait_until(check: Any) -> None:
        for _ in range(200):
            await hass.async_block_till_done()
            if check():
                return
            await asyncio.sleep(0.01)
        raise AssertionError("condition not met")

    with patch("custom_components.tether.coordinator.async_get_socket_endpoint", endpoint):
        setup = hass.async_create_task(hass.config_entries.async_setup(entry.entry_id))
        await asyncio.wait_for(fake_lovense.joined.wait(), 5)
        await fake_lovense.push(EVENT_DEVICE_INFO, device_info())
        assert await setup
        await hass.async_block_till_done()
        registry = er.async_get(hass)
        connectivity = registry.async_get_entity_id(
            "binary_sensor", DOMAIN, f"{entry.entry_id}_nora1_connectivity"
        )
        light = registry.async_get_entity_id("light", DOMAIN, f"{entry.entry_id}_nora1_vibration")

        await fake_lovense.push(EVENT_APP_STATUS, {"status": 0})
        await wait_until(lambda: notification_id in notifications)
        assert "ended its link" in notifications[notification_id]["message"]
        assert hass.states.get(connectivity).state == "off"
        assert hass.states.get(light).state == "unavailable"

        # Toy updates while unlinked keep the toys unavailable, and polling does too.
        await fake_lovense.push(EVENT_DEVICE_INFO, device_info())
        await entry.runtime_data.async_refresh()
        await hass.async_block_till_done()
        assert hass.states.get(connectivity).state == "off"
        with pytest.raises(HomeAssistantError, match="not linked"):
            await entry.runtime_data.send_command("Function", action="Vibrate:5", toy="nora1")

        await fake_lovense.push(EVENT_APP_STATUS, {"status": 1})
        await wait_until(lambda: notification_id not in notifications)
        await wait_until(lambda: hass.states.get(connectivity).state == "on")

        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


LAN_ADDRESS = {"domain": "192-0-2-44.lovense.club", "httpsPort": 30010}


async def _wait_until(hass: HomeAssistant, check: Any) -> None:
    for _ in range(200):
        await hass.async_block_till_done()
        if check():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition not met")


@asynccontextmanager
async def _running_entry(
    hass: HomeAssistant,
    fake_lovense: FakeLovense,
    stored: dict[str, Any] | None = None,
    **info: Any,
) -> AsyncIterator[MockConfigEntry]:
    """Set up a Socket API entry against the fake server; unload it afterwards."""
    entry = MockConfigEntry(
        domain=DOMAIN, title=f"Tether ({USER_ID})", unique_id=USER_ID, data=SOCKET_DATA
    )
    entry.add_to_hass(hass)
    if stored is not None:
        await connection_store(hass, entry.entry_id).async_save(stored)

    async def endpoint(*args: Any, **kwargs: Any) -> SocketEndpoint:
        return fake_lovense.endpoint

    with patch("custom_components.tether.coordinator.async_get_socket_endpoint", endpoint):
        setup = hass.async_create_task(hass.config_entries.async_setup(entry.entry_id))
        await asyncio.wait_for(fake_lovense.joined.wait(), 5)
        await fake_lovense.push(EVENT_DEVICE_INFO, device_info(**info))
        assert await setup
        await hass.async_block_till_done()
        yield entry
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


def _has_qr(hass: HomeAssistant, entry: MockConfigEntry) -> bool:
    notifications = persistent_notification._async_get_or_create_notifications(hass)
    return f"{DOMAIN}_{entry.entry_id}_pairing" in notifications


def _toy_connected(entry: MockConfigEntry) -> bool:
    return entry.runtime_data.toy_data["nora1"]["connected"]


async def test_ended_link_is_stored_until_the_app_links_again(
    hass: HomeAssistant, fake_lovense: FakeLovense, hass_storage: dict[str, Any]
) -> None:
    async with _running_entry(hass, fake_lovense) as entry:
        key = f"{DOMAIN}.{entry.entry_id}.connection"
        for status, unlinked in ((0, True), (1, False)):
            await fake_lovense.push(EVENT_APP_STATUS, {"status": status})
            await _wait_until(hass, lambda: entry.runtime_data.app_linked is not unlinked)
            async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=5))
            await _wait_until(
                hass,
                lambda: hass_storage.get(key, {}).get("data", {}).get("app_unlinked", False)
                is unlinked,
            )


async def test_restart_keeps_an_ended_link_and_offers_a_new_qr_code(
    hass: HomeAssistant, fake_lovense: FakeLovense
) -> None:
    """Lovense keeps pushing toys for an ended link, which must not look linked."""
    async with _running_entry(hass, fake_lovense, {"app_unlinked": True}) as entry:
        await _wait_until(hass, lambda: _has_qr(hass, entry))
        assert not _toy_connected(entry)
        with pytest.raises(HomeAssistantError, match="not linked"):
            await entry.runtime_data.send_command("Function", action="Vibrate:5", toy="nora1")

        await fake_lovense.push(EVENT_APP_STATUS, {"status": 1})
        await _wait_until(hass, lambda: _toy_connected(entry))
        assert not _has_qr(hass, entry)


async def test_restart_of_a_linked_entry_needs_no_qr_code(
    hass: HomeAssistant, fake_lovense: FakeLovense
) -> None:
    async with _running_entry(hass, fake_lovense, {}) as entry:
        assert _toy_connected(entry)
        assert not _has_qr(hass, entry)
        assert not [event for event, _ in fake_lovense.events if event == EVENT_GET_QRCODE]


async def test_dropped_socket_reconnects_without_a_qr_code(
    hass: HomeAssistant, fake_lovense: FakeLovense
) -> None:
    with patch("custom_components.tether.socket_api._RECONNECT_DELAYS", (0.01,)):
        async with _running_entry(hass, fake_lovense) as entry:
            fake_lovense.joined.clear()
            assert fake_lovense.ws is not None
            await fake_lovense.ws.close()
            await asyncio.wait_for(fake_lovense.joined.wait(), 5)
            await _wait_until(hass, lambda: entry.runtime_data.socket_connected)
            assert _toy_connected(entry)
            await entry.runtime_data.send_command("Function", action="Vibrate:5", toy="nora1")
            await fake_lovense.wait_for_event(EVENT_SEND_COMMAND)
            assert not _has_qr(hass, entry)


async def test_app_coming_back_online_restores_the_toys(
    hass: HomeAssistant, fake_lovense: FakeLovense
) -> None:
    async with _running_entry(hass, fake_lovense) as entry:
        await fake_lovense.push(EVENT_APP_ONLINE, {"online": False})
        await _wait_until(hass, lambda: not _toy_connected(entry))
        assert not _has_qr(hass, entry)
        await fake_lovense.push(EVENT_APP_ONLINE, {"online": True})
        await _wait_until(hass, lambda: _toy_connected(entry))

        # Being online says nothing about a link the app has ended.
        await fake_lovense.push(EVENT_APP_STATUS, {"status": 0})
        await _wait_until(hass, lambda: _has_qr(hass, entry))
        await fake_lovense.push(EVENT_APP_ONLINE, {"online": True})
        await fake_lovense.push(EVENT_DEVICE_INFO, device_info(battery=50))
        await hass.async_block_till_done()
        assert not _toy_connected(entry)


async def test_local_answers_reveal_missed_link_changes(
    hass: HomeAssistant, fake_lovense: FakeLovense
) -> None:
    """The app answers local requests only while it is linked."""
    refused = LovenseCommandError(400)
    local = AsyncMock(side_effect=refused)
    with patch.object(LovenseCoordinator, "_post_command", local):
        async with _running_entry(hass, fake_lovense, **LAN_ADDRESS) as entry:
            coordinator = entry.runtime_data
            # Refused from the start: the local API may just be off, so trust the socket.
            await coordinator.async_refresh()
            assert coordinator.app_linked and _toy_connected(entry)

            answer = {"code": 200, "data": {"nora1": {**TOY, "status": 1}}}
            local.side_effect = None
            local.return_value = answer
            await coordinator.async_refresh()
            local.side_effect = refused
            await coordinator.async_refresh()
            await _wait_until(hass, lambda: _has_qr(hass, entry))
            assert not coordinator.app_linked and not _toy_connected(entry)

            local.side_effect = None
            await coordinator.async_refresh()
            assert coordinator.app_linked and _toy_connected(entry)
            assert not _has_qr(hass, entry)


async def test_link_ending_during_a_local_read_is_not_undone(
    hass: HomeAssistant, fake_lovense: FakeLovense
) -> None:
    async with _running_entry(hass, fake_lovense) as entry:
        coordinator = entry.runtime_data

        async def read() -> dict[str, Any]:
            coordinator._handle_socket_event(EVENT_APP_STATUS, {"status": 0})
            return {"nora1": {**TOY, "status": 1}}

        with patch.object(coordinator, "_get_toys_local", read):
            await coordinator.async_refresh()
        assert not coordinator.app_linked and not _toy_connected(entry)


async def test_diagnostics_report_the_socket_link(
    hass: HomeAssistant, fake_lovense: FakeLovense
) -> None:
    async with _running_entry(hass, fake_lovense) as entry:
        diagnostics = await async_get_config_entry_diagnostics(hass, entry)
        assert diagnostics["socket"] == {"connected": True, "app_linked": True}


async def test_pairing_button_is_only_offered_for_socket_entries(
    hass: HomeAssistant, local_entry: MockConfigEntry, mock_local_api: Any
) -> None:
    assert await hass.config_entries.async_setup(local_entry.entry_id)
    await hass.async_block_till_done()
    assert (
        er.async_get(hass).async_get_entity_id(
            "button", DOMAIN, f"{local_entry.entry_id}_pairing_qr"
        )
        is None
    )


# Config flow


SOCKET_INPUT = {
    CONF_DEVELOPER_TOKEN: "dev-token",
    CONF_PLATFORM: " My Site ",
    CONF_USER_ID: f" {USER_ID} ",
    CONF_USER_NAME: "Home Assistant",
}


async def _start_socket_flow(hass: HomeAssistant) -> dict[str, Any]:
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    return await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_CONNECTION_TYPE: CONNECTION_SOCKET}
    )


async def test_socket_flow_pairs_with_qr_code(
    hass: HomeAssistant, fake_lovense: FakeLovense
) -> None:
    async def endpoint(*args: Any, **kwargs: Any) -> SocketEndpoint:
        assert kwargs["platform"] == "My Site"
        assert kwargs["user_id"] == USER_ID
        return fake_lovense.endpoint

    with patch("custom_components.tether.config_flow.async_get_socket_endpoint", endpoint):
        result = await _start_socket_flow(hass)
        assert result["step_id"] == "socket"
        result = await hass.config_entries.flow.async_configure(result["flow_id"], SOCKET_INPUT)
        assert result["step_id"] == "socket_pair"
        assert "https://example.com/qr.png" in result["description_placeholders"]["qr_code"]

        # Submitting before the app scans the code asks to try again.
        with patch("custom_components.tether.config_flow.PAIRING_WAIT_TIMEOUT", 0.05):
            result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
        assert result["errors"] == {"base": "socket_pairing_not_received"}

        await fake_lovense.push(
            EVENT_DEVICE_INFO,
            {"code": 0, "data": device_info(domain="192-0-2-44.lovense.club", httpsPort=30010)},
        )
        with patch("custom_components.tether.async_setup_entry", return_value=True):
            result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
            await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_USER_ID] == USER_ID
    assert result["data"][CONF_PLATFORM] == "My Site"
    assert result["data"][CONF_CONNECTION_INFO]["domain"] == "192-0-2-44.lovense.club"


async def test_socket_flow_can_skip_waiting_for_the_app(
    hass: HomeAssistant, fake_lovense: FakeLovense
) -> None:
    async def endpoint(*args: Any, **kwargs: Any) -> SocketEndpoint:
        return fake_lovense.endpoint

    with patch("custom_components.tether.config_flow.async_get_socket_endpoint", endpoint):
        result = await _start_socket_flow(hass)
        result = await hass.config_entries.flow.async_configure(result["flow_id"], SOCKET_INPUT)
        with patch("custom_components.tether.async_setup_entry", return_value=True):
            result = await hass.config_entries.flow.async_configure(
                result["flow_id"], {CONF_SKIP_PAIRING_CHECK: True}
            )
            await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert CONF_CONNECTION_INFO not in result["data"]


async def test_reconfigure_forgets_an_ended_link(
    hass: HomeAssistant, fake_lovense: FakeLovense
) -> None:
    """A new pairing starts linked, even if the previous link was ended."""
    entry = MockConfigEntry(domain=DOMAIN, unique_id=USER_ID, data=SOCKET_DATA)
    entry.add_to_hass(hass)
    store = connection_store(hass, entry.entry_id)
    await store.async_save({**LAN_ADDRESS, "app_unlinked": True})

    async def endpoint(*args: Any, **kwargs: Any) -> SocketEndpoint:
        return fake_lovense.endpoint

    with (
        patch("custom_components.tether.config_flow.async_get_socket_endpoint", endpoint),
        patch("custom_components.tether.async_setup_entry", return_value=True),
    ):
        result = await entry.start_reconfigure_flow(hass)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_CONNECTION_TYPE: CONNECTION_SOCKET}
        )
        result = await hass.config_entries.flow.async_configure(result["flow_id"], SOCKET_INPUT)
        assert result["step_id"] == "reconfigure_socket_pair"
        await fake_lovense.push(EVENT_DEVICE_INFO, device_info(**LAN_ADDRESS))
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
        await hass.async_block_till_done()
    assert result["reason"] == "reconfigure_successful"
    stored = await connection_store(hass, entry.entry_id).async_load()
    assert stored is not None
    assert stored["domain"] == LAN_ADDRESS["domain"]
    assert "app_unlinked" not in stored


async def test_socket_flow_reports_refused_credentials(hass: HomeAssistant) -> None:
    async def endpoint(*args: Any, **kwargs: Any) -> SocketEndpoint:
        raise LovenseSocketAuthError("Invalid token")

    with patch("custom_components.tether.config_flow.async_get_socket_endpoint", endpoint):
        result = await _start_socket_flow(hass)
        result = await hass.config_entries.flow.async_configure(result["flow_id"], SOCKET_INPUT)
    assert result["step_id"] == "socket"
    assert result["errors"] == {"base": "invalid_auth"}
