"""Pure helpers for Lovense payloads; no Home Assistant imports."""
from __future__ import annotations

import json
import logging
import re
from collections.abc import Iterable, Mapping
from typing import Any
from urllib.parse import urlparse

from .const import CMD_FUNCTION, CMD_POSITION, CONF_STROKE_CONTROL_TYPE, STROKE_CONTROL_LIGHTS

_LOGGER = logging.getLogger(__name__)


def stroke_control_type(entry: Any) -> str:
    """Return how stroke toys are exposed: options win over setup-time data."""
    return str(
        entry.options.get(
            CONF_STROKE_CONTROL_TYPE,
            entry.data.get(CONF_STROKE_CONTROL_TYPE, STROKE_CONTROL_LIGHTS),
        )
    )

# Actuator state keys and the Lovense Function action each one maps to.
ACTUATOR_ACTIONS: tuple[tuple[str, str], ...] = (
    ("vibration", "Vibrate"),
    ("stroke_range", "Stroke"),
    ("thrusting", "Thrusting"),
    ("pump", "Pump"),
    ("rotate", "Rotate"),
    ("fingering", "Fingering"),
    ("suction", "Suction"),
    ("depth", "Depth"),
    ("oscillate", "Oscillate"),
    ("vibrate1", "Vibrate1"),
    ("vibrate2", "Vibrate2"),
    ("vibrate3", "Vibrate3"),
)
ACTION_TO_ACTUATOR: dict[str, str] = {action: key for key, action in ACTUATOR_ACTIONS}
# Vibrate drives every motor and VibrateN one of them, so setting either makes
# the other's last known level stale.
_MOTORS = ("vibrate1", "vibrate2", "vibrate3")
ACTUATOR_OVERLAPS: dict[str, tuple[str, ...]] = {
    "vibration": _MOTORS,
    **{motor: ("vibration",) for motor in _MOTORS},
}


def _overlaps_every_actuator(name: str) -> bool:
    """Return whether an unmodelled action, such as All or Vibrate4, may move any actuator."""
    if name in ACTION_TO_ACTUATOR:
        return False
    return name == "All" or name.rstrip("0123456789") in ACTION_TO_ACTUATOR


def parse_stroke_range(value: Any) -> tuple[int, int] | None:
    """Parse a ``lower-upper`` stroke range, returning ``None`` when malformed."""
    lower, separator, upper = str(value or "").partition("-")
    try:
        return (int(lower), int(upper)) if separator else None
    except ValueError:
        return None


def normalize_toys(payload: Any, *, strict: bool = False) -> dict[str, dict[str, Any]]:
    """Normalize toy collections, optionally rejecting malformed callback snapshots."""
    while True:
        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except (ValueError, RecursionError) as err:
                if strict:
                    raise ValueError("Invalid toy JSON") from err
                return {}
        if isinstance(payload, dict) and "toys" in payload:
            payload = payload["toys"]
            continue
        break
    if not isinstance(payload, dict):
        if strict:
            raise ValueError("Expected a toy mapping")
        return {}
    if strict and any(not isinstance(info, dict) for info in payload.values()):
        raise ValueError("Expected toy objects")
    return {
        str(toy_id): toy_info
        for toy_id, toy_info in payload.items()
        if isinstance(toy_info, dict)
    }


def merge_callback_toys(
    current: Mapping[str, Mapping[str, Any]],
    incoming: Mapping[str, Mapping[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Apply a callback toy snapshot without dropping fields only GetToys reports.

    The callback lists every toy known to Lovense Remote, so it decides which toys
    exist, but it omits metadata such as battery and function names.
    """
    return {
        toy_id: {**current.get(toy_id, {}), **toy_info}
        for toy_id, toy_info in incoming.items()
    }


_QR_IMAGE_KEYS = (
    "qr",
    "qrcode",
    "qrCode",
    "qrUrl",
    "qr_url",
    "qrCodeUrl",
    "qrcodeUrl",
    "qr_code",
    "qrcode_url",
    "url",
)
# Callback fields needed to reach Lovense Remote again; everything else is volatile.
CONNECTION_INFO_KEYS = (
    "domain",
    "httpPort",
    "httpsPort",
    "wsPort",
    "wssPort",
    "platform",
    "appType",
    "appVersion",
    "version",
)


def extract_qr_image_url(qr_data: Mapping[str, Any]) -> str:
    """Return the QR image URL from a getQrCode ``data`` object, if it is HTTPS."""
    for key in _QR_IMAGE_KEYS:
        value = qr_data.get(key)
        if not isinstance(value, str):
            continue
        value = value.strip()
        if any(ord(char) < 32 for char in value):
            continue
        try:
            parsed = urlparse(value)
            hostname = parsed.hostname
            port = parsed.port
        except ValueError:
            continue
        if (
            parsed.scheme == "https"
            and hostname
            and not any(char.isspace() for char in hostname)
            and parsed.username is None
            and parsed.password is None
            and (port is None or port > 0)
        ):
            return value
    return ""


def extract_pairing_code(qr_data: Mapping[str, Any]) -> str:
    """Return the code Lovense Remote for PC accepts instead of scanning the QR."""
    code = qr_data.get("code")
    if (
        not isinstance(code, bool)
        and isinstance(code, (str, int))
        and str(code).strip().isalnum()
    ):
        return str(code).strip()
    return ""


def qr_markdown(image_url: str) -> str:
    """Render the QR image so Home Assistant's flow dialog displays it inline."""
    if not image_url:
        return ""
    safe_url = image_url.replace("(", "%28").replace(")", "%29").replace(" ", "%20")
    return f"![Lovense pairing QR code]({safe_url})\n\n[Open the QR code in a new tab]({safe_url})"


LOVENSE_DOMAIN = re.compile(
    r"^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+lovense\.club$",
    re.IGNORECASE | re.ASCII,
)
PORT_KEYS = ("httpsPort", "httpPort", "wsPort", "wssPort")


def valid_port(value: Any) -> bool:
    """Return whether a reported port is an integer from 1 to 65535."""
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        return False
    try:
        return 1 <= int(value) <= 65535
    except (TypeError, ValueError):
        return False


def valid_connection_fields(data: Mapping[str, Any]) -> bool:
    """Return whether a reported Lovense Remote address is safe to send commands to.

    Commands go wherever this address points, so only ``*.lovense.club`` hosts
    and integer ports are accepted.
    """
    domain = data.get("domain")
    if domain is not None and (
        not isinstance(domain, str) or len(domain) > 253 or not LOVENSE_DOMAIN.fullmatch(domain)
    ):
        return False
    return all(data.get(key) is None or valid_port(data[key]) for key in PORT_KEYS)


def socket_toys(toy_list: Any, *, online: bool = True) -> dict[str, dict[str, Any]]:
    """Convert a Socket API ``toyList`` into the GetToys toy mapping.

    A toy only counts as connected while the app itself is online.
    """
    toys: dict[str, dict[str, Any]] = {}
    for item in toy_list if isinstance(toy_list, list) else []:
        if not isinstance(item, dict) or item.get("id") in (None, ""):
            continue
        toy = {key: value for key, value in item.items() if key != "nickname"}
        if item.get("nickname"):
            toy["nickName"] = item["nickname"]
        connected = online and item.get("connected") in (True, 1, "1", "true")
        toy["status"] = 1 if connected else 0
        toy["connected"] = connected
        toys[str(item["id"])] = toy
    return toys


def connection_info_from_callback(data: Mapping[str, Any]) -> dict[str, Any]:
    """Keep only the callback fields needed to reconnect to Lovense Remote."""
    return {
        key: data[key]
        for key in CONNECTION_INFO_KEYS
        if data.get(key) not in (None, "")
    }


def _int_or_zero(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def build_function_action(
    state: Mapping[str, Any], changed: Iterable[str] = ()
) -> str:
    """Build a Function action that keeps running actuators and stops changed ones.

    Stroke only shapes an active thrust, so it is never sent without Thrusting.
    """
    changed = set(changed)
    thrusting = _int_or_zero(state.get("thrusting"))
    parts: list[str] = []
    for key, action in ACTUATOR_ACTIONS:
        value = state.get(key)
        if key == "stroke_range":
            if value is not None and thrusting:
                parts.append(f"{action}:{value}")
        elif level := _int_or_zero(value):
            parts.append(f"{action}:{level}")
        elif key in changed:
            parts.append(f"{action}:0")
    return ",".join(parts)


def next_actuator_state(
    state: Mapping[str, Any], command: str, payload: Mapping[str, Any]
) -> dict[str, Any]:
    """Return the actuator levels still running after a successful command.

    Anything that cannot be modelled is forgotten: an under-reported level is only
    not re-sent, while an over-reported one would restart a stopped actuator the
    next time combined state is sent.
    """
    if command == CMD_POSITION:
        return dict(state)
    if command != CMD_FUNCTION:
        return {}
    action = str(payload.get("action", "")).strip()
    if action == "Stop":
        return {}
    parts = [part.strip().partition(":") for part in action.split(",")]
    if any(_overlaps_every_actuator(name) for name, _, _ in parts):
        return {}
    keeps_previous = payload.get("stopPrevious", 1) in (0, "0")
    next_state = dict(state) if keeps_previous else {}
    transient = (
        _int_or_zero(payload.get("timeSec")) > 0
        or _int_or_zero(payload.get("loopRunningSec")) > 0
    )
    for name, separator, value in parts:
        key = ACTION_TO_ACTUATOR.get(name)
        if key is None or not separator:
            continue
        for stale in (key, *ACTUATOR_OVERLAPS.get(key, ())):
            next_state.pop(stale, None)
        if transient:
            continue
        next_state[key] = value if key == "stroke_range" else _int_or_zero(value)
    return next_state


def parse_toy_functions(toy_info: dict[str, Any]) -> list[str]:
    """Parse available functions from toy information."""
    functions = []

    # Get short function names (v, r, p, etc.)
    short_names = toy_info.get("shortFunctionNames", [])
    full_names = toy_info.get("fullFunctionNames", [])
    if isinstance(short_names, str):
        try:
            short_names = json.loads(short_names)
        except json.JSONDecodeError:
            short_names = [name.strip() for name in short_names.split(",")]
    if isinstance(full_names, str):
        try:
            full_names = json.loads(full_names)
        except json.JSONDecodeError:
            full_names = [name.strip() for name in full_names.split(",")]

    # Map short names to standard actions
    function_map = {
        "v": "Vibrate",
        "r": "Rotate",
        "p": "Pump",
        "t": "Thrusting",
        "f": "Fingering",
        "s": "Suction",
        "d": "Depth",
        "o": "Oscillate",
        "v1": "Vibrate1",
        "v2": "Vibrate2",
        "v3": "Vibrate3",
    }
    canonical_names = {
        name.lower(): name
        for name in (
            "Vibrate",
            "Vibrate1",
            "Vibrate2",
            "Vibrate3",
            "Rotate",
            "Pump",
            "Thrusting",
            "Fingering",
            "Suction",
            "Depth",
            "Oscillate",
            "Stroke",
            "Position",
        )
    }

    # Convert short names
    for short_name in short_names if isinstance(short_names, list) else []:
        mapped = function_map.get(str(short_name).lower())
        if mapped:
            functions.append(mapped)

    # Add full names
    if isinstance(full_names, list):
        functions.extend(
            canonical_names.get(str(name).strip().lower(), str(name).strip())
            for name in full_names
            if name
        )

    if not functions:
        # The Socket API reports a toy type but no function names.
        functions.extend(_TOY_TYPE_FUNCTIONS.get(_compact(toy_info.get("toyType")), ()))

    # Remove duplicates and return
    return list(dict.fromkeys(functions))


# Functions of toys whose type alone tells them apart from a plain vibrator,
# for toys that report no function names. Other types get a vibration control.
_TOY_TYPE_FUNCTIONS: dict[str, tuple[str, ...]] = {
    "nora": ("Vibrate", "Rotate"),
    "max": ("Vibrate", "Pump"),
    "flexer": ("Vibrate", "Fingering"),
    "gravity": ("Vibrate", "Thrusting"),
    "osci": ("Vibrate", "Oscillate"),
    "tenera": ("Suction",),
    "solace": ("Thrusting",),
    "solacepro": ("Thrusting", "Stroke"),
}


def supports_position_control(toy_info: dict[str, Any]) -> bool:
    """Return whether the toy accepts the Position command.

    Lovense documents Position for the Solace Pro only, so other strokers,
    including the original Solace, are left out unless they report the
    Position function themselves.
    """
    if "Position" in parse_toy_functions(toy_info):
        return True
    return any(
        "solacepro" in _compact(toy_info.get(key)) for key in ("toyType", "name")
    )


def _compact(value: Any) -> str:
    """Lowercase letters and digits only, so "Solace Pro" matches "solace_pro"."""
    return "".join(char for char in str(value or "").lower() if char.isalnum())


def format_device_name(toy_info: dict[str, Any]) -> str:
    """Format a user-friendly device name."""
    name = str(toy_info.get("name") or "Lovense Device")
    nickname = str(toy_info.get("nickName") or "")

    return nickname or name


def is_device_connected(toy_info: dict[str, Any]) -> bool:
    """Check if device is currently connected."""
    # Check status field
    status = toy_info.get("status")
    if status is not None:
        return str(status).lower() in {"1", "true", "connected"}

    # Check connected field
    connected = toy_info.get("connected")
    if connected is not None:
        return connected is True or str(connected).lower() in {"1", "true", "connected"}

    # Default to unknown/disconnected
    return False


def get_battery_level(toy_info: dict[str, Any]) -> int | None:
    """Get battery level from toy info."""
    battery = toy_info.get("battery")
    if battery is not None:
        try:
            return max(0, min(100, int(battery)))
        except (TypeError, ValueError):
            _LOGGER.debug("Ignoring invalid Lovense battery value")

    return None


def get_device_version(toy_info: Mapping[str, Any]) -> str | None:
    """Return the toy firmware version reported by Lovense Remote, if any."""
    for key in ("version", "fVersion"):
        if (value := toy_info.get(key)) not in (None, ""):
            return str(value)
    return None
