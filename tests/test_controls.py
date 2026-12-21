"""Entity state, multi-toy services, ramp safety and device removal tests."""
from __future__ import annotations

import asyncio
import logging
from typing import Any
from unittest.mock import patch

import pytest
import voluptuous as vol
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from custom_components.tether import async_remove_config_entry_device
from custom_components.tether.const import DOMAIN

from .conftest import LOCAL_DATA, LOCAL_HOST, LOCAL_URL, TOY_ID, USER_ID, toy, toys_response

CALLBACK = "/api/tether/callback"


async def _setup(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


def _entity_id(
    hass: HomeAssistant, platform: str, entry: MockConfigEntry, key: str, toy_id: str = TOY_ID
) -> str:
    entity_id = er.async_get(hass).async_get_entity_id(
        platform, DOMAIN, f"{entry.entry_id}_{toy_id}_{key}"
    )
    assert entity_id is not None, f"{platform} {key} was not created"
    return entity_id


def _commands(aioclient_mock: AiohttpClientMocker) -> list[dict[str, Any]]:
    return [call[2] for call in aioclient_mock.mock_calls if call[2]["command"] != "GetToys"]


async def test_light_and_number_share_state_and_stop_clears_it(
    hass: HomeAssistant, local_entry: MockConfigEntry, mock_local_api: AiohttpClientMocker
) -> None:
    await _setup(hass, local_entry)
    light = _entity_id(hass, "light", local_entry, "vibration")
    number = _entity_id(hass, "number", local_entry, "vibrate")

    await hass.services.async_call(
        "light", "turn_on", {"entity_id": light, "brightness": 255}, blocking=True
    )
    assert hass.states.get(light).state == "on"
    assert hass.states.get(light).attributes["brightness"] == 255
    assert hass.states.get(number).state == "20"

    await hass.services.async_call(
        "number", "set_value", {"entity_id": number, "value": 10}, blocking=True
    )
    assert hass.states.get(light).attributes["brightness"] == 128

    await hass.services.async_call(
        "button", "press", {"entity_id": _entity_id(hass, "button", local_entry, "stop")},
        blocking=True,
    )
    assert hass.states.get(light).state == "off"
    assert hass.states.get(number).state == "0"


async def test_light_remembers_brightness_when_turned_back_on(
    hass: HomeAssistant, local_entry: MockConfigEntry, mock_local_api: AiohttpClientMocker
) -> None:
    await _setup(hass, local_entry)
    light = _entity_id(hass, "light", local_entry, "vibration")
    await hass.services.async_call(
        "light", "turn_on", {"entity_id": light, "brightness": 51}, blocking=True
    )
    await hass.services.async_call("light", "turn_off", {"entity_id": light}, blocking=True)
    await hass.services.async_call("light", "turn_on", {"entity_id": light}, blocking=True)
    assert [command["action"] for command in _commands(mock_local_api)] == [
        "Vibrate:4",
        "Vibrate:0",
        "Vibrate:4",
    ]


async def test_preset_is_shown_until_another_command_replaces_it(
    hass: HomeAssistant, local_entry: MockConfigEntry, mock_local_api: AiohttpClientMocker
) -> None:
    await _setup(hass, local_entry)
    select = _entity_id(hass, "select", local_entry, "preset")
    light = _entity_id(hass, "light", local_entry, "vibration")

    await hass.services.async_call(
        "select", "select_option", {"entity_id": select, "option": "wave"}, blocking=True
    )
    assert hass.states.get(select).state == "wave"
    assert hass.states.get(light).state == "on"
    assert hass.states.get(light).attributes["effect"] == "wave"

    await hass.services.async_call("light", "turn_off", {"entity_id": light}, blocking=True)
    assert _commands(mock_local_api)[-1]["action"] == "Stop"
    assert hass.states.get(select).state == "unknown"
    assert hass.states.get(light).state == "off"


async def test_stroke_numbers_send_a_valid_range_with_thrusting(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=f"local:{LOCAL_HOST}:20010",
        data=LOCAL_DATA,
        options={"stroke_control_type": "numbers"},
    )
    entry.add_to_hass(hass)
    aioclient_mock.post(
        LOCAL_URL,
        json=toys_response(toy(name="solace pro", fullFunctionNames=["Thrusting", "Stroke"])),
    )
    await _setup(hass, entry)
    start = _entity_id(hass, "number", entry, "stroke_start")
    end = _entity_id(hass, "number", entry, "stroke")
    thrusting = _entity_id(hass, "number", entry, "thrusting")

    # Without thrusting the range is only recorded; Lovense needs both together.
    await hass.services.async_call(
        "number", "set_value", {"entity_id": end, "value": 30}, blocking=True
    )
    assert _commands(aioclient_mock) == []
    assert hass.states.get(start).state == "0"
    assert hass.states.get(end).state == "30"

    await hass.services.async_call(
        "number", "set_value", {"entity_id": thrusting, "value": 5}, blocking=True
    )
    await hass.services.async_call(
        "number", "set_value", {"entity_id": start, "value": 60}, blocking=True
    )
    actions = [command["action"] for command in _commands(aioclient_mock)]
    assert actions == ["Stroke:0-30,Thrusting:5", "Stroke:60-80,Thrusting:5"]


async def test_stop_all_reaches_every_toy_when_one_fails(
    hass: HomeAssistant, local_entry: MockConfigEntry, aioclient_mock: AiohttpClientMocker
) -> None:
    aioclient_mock.post(LOCAL_URL, json=toys_response(toy(), toy(id="toy2")))
    await _setup(hass, local_entry)
    coordinator = local_entry.runtime_data
    stopped: list[str] = []
    original = coordinator.send_command

    async def send(command: str, **kwargs: Any) -> dict[str, Any]:
        if kwargs["toy"] == TOY_ID:
            raise HomeAssistantError("Toy not connected")
        stopped.append(kwargs["toy"])
        return await original(command, **kwargs)

    with (
        patch.object(coordinator, "send_command", side_effect=send),
        pytest.raises(HomeAssistantError, match="Toy not connected"),
    ):
        await hass.services.async_call(
            DOMAIN,
            "stop_all",
            {
                "entity_id": [
                    _entity_id(hass, "light", local_entry, "vibration"),
                    _entity_id(hass, "light", local_entry, "vibration", "toy2"),
                ]
            },
            blocking=True,
        )
    assert stopped == ["toy2"]


async def test_failures_of_several_toys_are_reported_together(
    hass: HomeAssistant, local_entry: MockConfigEntry, aioclient_mock: AiohttpClientMocker
) -> None:
    aioclient_mock.post(LOCAL_URL, json=toys_response(toy(), toy(id="toy2")))
    await _setup(hass, local_entry)

    async def send(command: str, **kwargs: Any) -> dict[str, Any]:
        raise HomeAssistantError(f"{kwargs['toy']} failed")

    with (
        patch.object(local_entry.runtime_data, "send_command", side_effect=send),
        pytest.raises(HomeAssistantError, match="2 of 2 toys failed"),
    ):
        await hass.services.async_call(
            DOMAIN,
            "stop_all",
            {
                "entity_id": [
                    _entity_id(hass, "light", local_entry, "vibration"),
                    _entity_id(hass, "light", local_entry, "vibration", "toy2"),
                ]
            },
            blocking=True,
        )


async def test_cancelled_ramp_stops_vibration(
    hass: HomeAssistant, local_entry: MockConfigEntry, mock_local_api: AiohttpClientMocker
) -> None:
    await _setup(hass, local_entry)
    task = hass.async_create_task(
        hass.services.async_call(
            DOMAIN,
            "ramp",
            {
                "entity_id": _entity_id(hass, "light", local_entry, "vibration"),
                "peak": 20,
                "climb": 0,
                "hold": 300,
                "decay": 0,
            },
            blocking=True,
        )
    )
    for _ in range(50):
        await asyncio.sleep(0)
        if len(_commands(mock_local_api)) == 10:
            break
    assert _commands(mock_local_api)[-1]["action"] == "Vibrate:20"
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await hass.async_block_till_done()
    assert _commands(mock_local_api)[-1]["action"] == "Vibrate:0"
    light = _entity_id(hass, "light", local_entry, "vibration")
    assert hass.states.get(light).state == "off"


def _start_ramp(hass: HomeAssistant, light: str, **timing: int) -> asyncio.Task:
    return hass.async_create_task(
        hass.services.async_call(
            DOMAIN,
            "ramp",
            {"entity_id": light, "peak": 20, "climb": 0, "hold": 300, "decay": 0, **timing},
            blocking=True,
        )
    )


async def _wait_for_commands(aioclient_mock: AiohttpClientMocker, count: int) -> None:
    for _ in range(50):
        await asyncio.sleep(0)
        if len(_commands(aioclient_mock)) >= count:
            return
    raise AssertionError(f"Expected {count} commands, got {len(_commands(aioclient_mock))}")


@pytest.mark.parametrize(
    ("service", "platform", "key", "data"),
    [
        (f"{DOMAIN}.stop_all", "light", "vibration", {}),
        ("button.press", "button", "stop", {}),
        ("light.turn_off", "light", "vibration", {}),
    ],
)
async def test_stop_ends_running_ramp(
    hass: HomeAssistant,
    local_entry: MockConfigEntry,
    mock_local_api: AiohttpClientMocker,
    service: str,
    platform: str,
    key: str,
    data: dict[str, Any],
) -> None:
    """A stop must not be undone by the ramp's next step."""
    await _setup(hass, local_entry)
    light = _entity_id(hass, "light", local_entry, "vibration")
    task = _start_ramp(hass, light, hold=0, decay=10)
    await _wait_for_commands(mock_local_api, 10)
    domain, name = service.split(".")
    await hass.services.async_call(
        domain,
        name,
        {"entity_id": _entity_id(hass, platform, local_entry, key), **data},
        blocking=True,
    )
    sent = len(_commands(mock_local_api))
    # The ramp service returns normally once a stop replaces it.
    await asyncio.wait_for(task, timeout=1)
    await hass.async_block_till_done()
    assert len(_commands(mock_local_api)) == sent
    assert _commands(mock_local_api)[-1]["action"] in {"Stop", "Vibrate:0"}
    assert hass.states.get(light).state == "off"


async def test_manual_command_replaces_ramp_without_stopping_it(
    hass: HomeAssistant, local_entry: MockConfigEntry, mock_local_api: AiohttpClientMocker
) -> None:
    """A slider change ends the ramp, and the ramp does not stop the new level."""
    await _setup(hass, local_entry)
    light = _entity_id(hass, "light", local_entry, "vibration")
    task = _start_ramp(hass, light)
    await _wait_for_commands(mock_local_api, 10)
    await hass.services.async_call(
        "light", "turn_on", {"entity_id": light, "brightness": 128}, blocking=True
    )
    await asyncio.wait_for(task, timeout=1)
    await hass.async_block_till_done()
    assert _commands(mock_local_api)[-1]["action"] == "Vibrate:10"
    assert hass.states.get(light).state == "on"


async def test_new_ramp_replaces_running_ramp(
    hass: HomeAssistant, local_entry: MockConfigEntry, mock_local_api: AiohttpClientMocker
) -> None:
    await _setup(hass, local_entry)
    light = _entity_id(hass, "light", local_entry, "vibration")
    first = _start_ramp(hass, light)
    await _wait_for_commands(mock_local_api, 10)
    second = _start_ramp(hass, light, peak=4)
    await asyncio.wait_for(first, timeout=1)
    await _wait_for_commands(mock_local_api, 14)
    actions = [command["action"] for command in _commands(mock_local_api)[10:]]
    assert actions == ["Vibrate:1", "Vibrate:2", "Vibrate:3", "Vibrate:4"]
    second.cancel()
    with pytest.raises(asyncio.CancelledError):
        await second
    await hass.async_block_till_done()
    assert _commands(mock_local_api)[-1]["action"] == "Vibrate:0"


async def test_unload_stops_running_ramp(
    hass: HomeAssistant, local_entry: MockConfigEntry, mock_local_api: AiohttpClientMocker
) -> None:
    await _setup(hass, local_entry)
    light = _entity_id(hass, "light", local_entry, "vibration")
    task = _start_ramp(hass, light)
    await _wait_for_commands(mock_local_api, 10)
    assert await hass.config_entries.async_unload(local_entry.entry_id)
    with pytest.raises(HomeAssistantError, match="interrupted"):
        await asyncio.wait_for(task, timeout=1)
    await hass.async_block_till_done()
    assert _commands(mock_local_api)[-1]["action"] == "Vibrate:0"


async def test_ramp_with_peak_one_still_decays(
    hass: HomeAssistant, local_entry: MockConfigEntry, mock_local_api: AiohttpClientMocker
) -> None:
    await _setup(hass, local_entry)
    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    with patch("custom_components.tether.services.asyncio.sleep", side_effect=fake_sleep):
        await hass.services.async_call(
            DOMAIN,
            "ramp",
            {
                "entity_id": _entity_id(hass, "light", local_entry, "vibration"),
                "peak": 1,
                "climb": 2,
                "hold": 3,
                "decay": 4,
            },
            blocking=True,
        )
    assert [command["action"] for command in _commands(mock_local_api)] == [
        "Vibrate:1",
        "Vibrate:0",
    ]
    assert sleeps == [2, 3, 4]


async def test_commands_to_one_toy_are_serialized(
    hass: HomeAssistant, local_entry: MockConfigEntry, mock_local_api: AiohttpClientMocker
) -> None:
    await _setup(hass, local_entry)
    coordinator = local_entry.runtime_data
    in_flight = 0
    overlap = False
    original = coordinator._async_dispatch_command

    async def dispatch(payload: dict[str, Any], toy_id: str | None) -> dict[str, Any]:
        nonlocal in_flight, overlap
        in_flight += 1
        overlap |= in_flight > 1
        await asyncio.sleep(0)
        try:
            return await original(payload, toy_id)
        finally:
            in_flight -= 1

    with patch.object(coordinator, "_async_dispatch_command", side_effect=dispatch):
        await asyncio.gather(
            coordinator.send_unified_command(TOY_ID, vibration=5),
            coordinator.send_command("Function", action="Vibrate:1", toy=TOY_ID),
            coordinator.send_unified_command(TOY_ID, vibration=7),
        )
    assert not overlap


async def test_polling_accepts_unlabelled_json(
    hass: HomeAssistant, local_entry: MockConfigEntry, aioclient_mock: AiohttpClientMocker
) -> None:
    aioclient_mock.post(
        LOCAL_URL,
        text='{"code": 200, "data": {"toy1": {"id": "toy1", "status": "1"}}}',
        headers={"Content-Type": "text/plain"},
    )
    await _setup(hass, local_entry)
    assert TOY_ID in local_entry.runtime_data.data["toys"]


async def test_only_unlisted_toy_devices_can_be_removed(
    hass: HomeAssistant, local_entry: MockConfigEntry, aioclient_mock: AiohttpClientMocker
) -> None:
    aioclient_mock.post(LOCAL_URL, json=toys_response(toy(), toy(id="toy2")))
    await _setup(hass, local_entry)
    devices = dr.async_get(hass)
    entry_id = local_entry.entry_id

    def device(identifier: str) -> dr.DeviceEntry:
        return next(
            device
            for device in dr.async_entries_for_config_entry(devices, entry_id)
            if (DOMAIN, identifier) in device.identifiers
        )

    assert not await async_remove_config_entry_device(hass, local_entry, device(entry_id))
    assert not await async_remove_config_entry_device(
        hass, local_entry, device(f"{entry_id}_toy2")
    )

    # toy2 disappears from Lovense Remote: the user may now delete it, and it
    # gets fresh entities if it is ever connected again.
    aioclient_mock.clear_requests()
    aioclient_mock.post(LOCAL_URL, json=toys_response(toy()))
    await local_entry.runtime_data.async_refresh()
    toy2 = device(f"{entry_id}_toy2")
    assert await async_remove_config_entry_device(hass, local_entry, toy2)
    devices.async_remove_device(toy2.id)
    await hass.async_block_till_done()
    assert er.async_get(hass).async_get_entity_id(
        "light", DOMAIN, f"{entry_id}_toy2_vibration"
    ) is None

    aioclient_mock.clear_requests()
    aioclient_mock.post(LOCAL_URL, json=toys_response(toy(), toy(id="toy2")))
    await local_entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert _entity_id(hass, "light", local_entry, "vibration", "toy2")


async def test_rejected_callbacks_log_one_warning_per_interval(
    hass: HomeAssistant,
    hass_client_no_auth,
    local_entry: MockConfigEntry,
    mock_local_api: AiohttpClientMocker,
    caplog: pytest.LogCaptureFixture,
) -> None:
    await _setup(hass, local_entry)
    client = await hass_client_no_auth()
    caplog.set_level(logging.WARNING, logger="custom_components.tether.views")
    for _ in range(5):
        response = await client.post(CALLBACK, json={"uid": USER_ID, "utoken": "wrong"})
        assert response.status == 401
    warnings = [r for r in caplog.records if r.name == "custom_components.tether.views"]
    assert len(warnings) == 1


async def test_background_ramp_returns_at_once_and_stops_with_the_entry(
    hass: HomeAssistant, local_entry: MockConfigEntry, mock_local_api: AiohttpClientMocker
) -> None:
    await _setup(hass, local_entry)
    light = _entity_id(hass, "light", local_entry, "vibration")
    # The call returns while the ramp holds its peak for five minutes.
    await asyncio.wait_for(
        hass.services.async_call(
            DOMAIN,
            "ramp",
            {"entity_id": light, "climb": 0, "hold": 300, "decay": 0, "wait": False},
            blocking=True,
        ),
        timeout=1,
    )
    await _wait_for_commands(mock_local_api, 10)
    assert hass.states.get(light).state == "on"

    assert await hass.config_entries.async_unload(local_entry.entry_id)
    await hass.async_block_till_done()
    assert _commands(mock_local_api)[-1]["action"] == "Vibrate:0"


async def test_background_ramp_is_replaced_by_stop(
    hass: HomeAssistant, local_entry: MockConfigEntry, mock_local_api: AiohttpClientMocker
) -> None:
    await _setup(hass, local_entry)
    light = _entity_id(hass, "light", local_entry, "vibration")
    await hass.services.async_call(
        DOMAIN,
        "ramp",
        {"entity_id": light, "climb": 0, "hold": 300, "decay": 0, "wait": False},
        blocking=True,
    )
    await _wait_for_commands(mock_local_api, 10)
    await hass.services.async_call(DOMAIN, "stop_all", {"entity_id": light}, blocking=True)
    await hass.async_block_till_done()
    assert _commands(mock_local_api)[-1]["action"] == "Stop"
    assert hass.states.get(light).state == "off"


@pytest.mark.parametrize(
    ("functions", "rule"),
    [
        (None, "V:1;F:v;S:500#"),
        (["p", "v", "r", "v"], "V:1;F:v,r,p;S:500#"),
    ],
)
async def test_pattern_drives_the_chosen_functions(
    hass: HomeAssistant,
    local_entry: MockConfigEntry,
    mock_local_api: AiohttpClientMocker,
    functions: list[str] | None,
    rule: str,
) -> None:
    await _setup(hass, local_entry)
    data: dict[str, Any] = {
        "entity_id": _entity_id(hass, "light", local_entry, "vibration"),
        "pattern": "4;8;12",
        "interval": 500,
    }
    if functions is not None:
        data["functions"] = functions
    await hass.services.async_call(DOMAIN, "play_pattern", data, blocking=True)
    assert _commands(mock_local_api)[-1]["rule"] == rule


@pytest.mark.parametrize("functions", [[], ["x"], ["Vibrate"]])
async def test_pattern_rejects_unknown_functions(
    hass: HomeAssistant,
    local_entry: MockConfigEntry,
    mock_local_api: AiohttpClientMocker,
    functions: list[str],
) -> None:
    await _setup(hass, local_entry)
    with pytest.raises(vol.Invalid):
        await hass.services.async_call(
            DOMAIN,
            "play_pattern",
            {
                "entity_id": _entity_id(hass, "light", local_entry, "vibration"),
                "pattern": "4;8",
                "functions": functions,
            },
            blocking=True,
        )
    assert _commands(mock_local_api) == []


@pytest.mark.parametrize(
    ("service", "data"),
    [
        ("send_function", {"action": "Vibrate:5", "time_sec": 1}),
        ("send_function", {"action": "Vibrate:5", "loop_running_sec": 1}),
        ("send_function", {"action": "Vibrate:5", "loop_pause_sec": 1}),
        ("play_preset", {"name": "pulse", "time_sec": 1}),
        ("play_pattern", {"pattern": "4;8", "time_sec": 1}),
        ("play_pattern", {"pattern": "4;8", "interval": 100}),
    ],
)
async def test_services_reject_timings_lovense_ignores(
    hass: HomeAssistant,
    local_entry: MockConfigEntry,
    mock_local_api: AiohttpClientMocker,
    service: str,
    data: dict[str, Any],
) -> None:
    """Lovense takes 0 or more than 1 second, and pattern steps over 100 ms."""
    await _setup(hass, local_entry)
    with pytest.raises(vol.Invalid):
        await hass.services.async_call(
            DOMAIN,
            service,
            {"entity_id": _entity_id(hass, "light", local_entry, "vibration"), **data},
            blocking=True,
        )
    assert _commands(mock_local_api) == []


async def test_services_accept_the_shortest_valid_timings(
    hass: HomeAssistant, local_entry: MockConfigEntry, mock_local_api: AiohttpClientMocker
) -> None:
    await _setup(hass, local_entry)
    entity_id = _entity_id(hass, "light", local_entry, "vibration")
    await hass.services.async_call(
        DOMAIN,
        "send_function",
        {
            "entity_id": entity_id,
            "action": "Vibrate:5",
            "time_sec": 2,
            "loop_running_sec": 2,
            "loop_pause_sec": 2,
        },
        blocking=True,
    )
    await hass.services.async_call(
        DOMAIN,
        "play_pattern",
        {"entity_id": entity_id, "pattern": "4;8", "interval": 101, "time_sec": 2},
        blocking=True,
    )
    function, pattern = _commands(mock_local_api)[-2:]
    assert (function["timeSec"], function["loopRunningSec"], function["loopPauseSec"]) == (2, 2, 2)
    assert (pattern["rule"], pattern["timeSec"]) == ("V:1;F:v;S:101#", 2)


async def test_services_accept_a_toy_device_as_target(
    hass: HomeAssistant, local_entry: MockConfigEntry, mock_local_api: AiohttpClientMocker
) -> None:
    await _setup(hass, local_entry)
    device = next(
        device
        for device in dr.async_entries_for_config_entry(
            dr.async_get(hass), local_entry.entry_id
        )
        if (DOMAIN, f"{local_entry.entry_id}_{TOY_ID}") in device.identifiers
    )
    await hass.services.async_call(DOMAIN, "stop_all", {"device_id": device.id}, blocking=True)
    assert _commands(mock_local_api) == [
        {"command": "Function", "apiVer": 1, "action": "Stop", "timeSec": 0, "toy": TOY_ID}
    ]
