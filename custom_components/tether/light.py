"""Vibration, pump and stroke intensity exposed as dimmable lights."""
from __future__ import annotations

from typing import Any, ClassVar

from homeassistant.components.light import (
    ATTR_BRIGHTNESS,
    ATTR_EFFECT,
    ColorMode,
    LightEntity,
    LightEntityFeature,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import (
    CMD_FUNCTION,
    CMD_PRESET,
    PRESETS,
    PUMP_MAX,
    STROKE_CONTROL_BOTH,
    STROKE_CONTROL_LIGHTS,
    VIBRATE_MAX,
)
from .coordinator import LovenseCoordinator, TetherConfigEntry
from .entity import EntityFactories, TetherEntity, async_setup_toy_entities
from .utils import parse_toy_functions, stroke_control_type

STROKE_MAX = 20
VIBRATE_FUNCTIONS = frozenset({"Vibrate", "Vibrate1", "Vibrate2", "Vibrate3"})

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: TetherConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Create light controls as toys and their capabilities appear."""
    coordinator = entry.runtime_data
    stroke_lights = stroke_control_type(entry) in {STROKE_CONTROL_LIGHTS, STROKE_CONTROL_BOTH}

    def build(toy_id: str, toy_info: dict[str, Any]) -> EntityFactories:
        # Toys that do not report capabilities are treated as plain vibrators.
        functions = parse_toy_functions(toy_info) or ["Vibrate"]
        factories: dict[str, Any] = {}
        # Vibrate drives every motor, so toys that only list their motors
        # (Vibrate1, Vibrate2, ...) get the vibration light too.
        if any(function in VIBRATE_FUNCTIONS for function in functions):
            factories["vibration"] = lambda: TetherVibrationLight(coordinator, toy_id, toy_info)
        if "Pump" in functions:
            factories["pump"] = lambda: TetherLevelLight(
                coordinator, toy_id, toy_info, "pump", PUMP_MAX
            )
        if "Stroke" in functions and stroke_lights:
            factories["stroke"] = lambda: TetherLevelLight(
                coordinator, toy_id, toy_info, "stroke", STROKE_MAX
            )
        return factories

    async_setup_toy_entities(entry, async_add_entities, build)


class TetherLight(TetherEntity, LightEntity):
    """A toy actuator whose commanded level is mapped onto light brightness.

    State comes from the coordinator's record of what is running, so stops,
    services and sliders that change the same actuator are reflected here.
    """

    _attr_color_mode = ColorMode.BRIGHTNESS
    _attr_supported_color_modes: ClassVar[set[ColorMode]] = {ColorMode.BRIGHTNESS}
    _field: str
    _maximum: int
    _default_brightness = 128

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._last_brightness: int | None = None

    @property
    def _level(self) -> int:
        try:
            return max(0, int(self.settings.get(self._field) or 0))
        except (TypeError, ValueError):
            return 0

    @property
    def brightness(self) -> int:
        level = self._level
        if not level:
            return 0
        return max(1, min(255, round(level * 255 / self._maximum)))

    @property
    def is_on(self) -> bool:
        return self._level > 0

    def _requested_level(self, kwargs: dict[str, Any]) -> int:
        brightness = kwargs.get(
            ATTR_BRIGHTNESS, self._last_brightness or self._default_brightness
        )
        self._last_brightness = max(1, int(brightness))
        return max(1, round(self._last_brightness * self._maximum / 255))

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.coordinator.send_unified_command(
            self.toy_id, **{self._field: self._requested_level(kwargs)}
        )

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.coordinator.send_unified_command(self.toy_id, **{self._field: 0})


class TetherVibrationLight(TetherLight):
    """Vibration intensity (0-20) with Lovense presets as light effects."""

    _attr_supported_features = LightEntityFeature.EFFECT
    _attr_effect_list = PRESETS
    _field = "vibration"
    _maximum = VIBRATE_MAX
    _default_brightness = 64

    def __init__(
        self, coordinator: LovenseCoordinator, toy_id: str, toy_info: dict[str, Any]
    ) -> None:
        super().__init__(coordinator, toy_id, toy_info, "vibration")

    @property
    def effect(self) -> str | None:
        return self.coordinator.toy_presets.get(self.toy_id)

    @property
    def is_on(self) -> bool:
        return super().is_on or self.effect is not None

    @property
    def brightness(self) -> int:
        if self.effect is not None and not self._level:
            return self._last_brightness or 255
        return super().brightness

    async def async_turn_on(self, **kwargs: Any) -> None:
        effect = kwargs.get(ATTR_EFFECT)
        if effect in PRESETS:
            await self.coordinator.send_command(
                CMD_PRESET, name=effect, timeSec=0, toy=self.toy_id
            )
            return
        await super().async_turn_on(**kwargs)

    async def async_turn_off(self, **kwargs: Any) -> None:
        if self.effect is not None and not self._level:
            # A preset is not an actuator level, so stop the toy outright.
            await self.coordinator.send_command(
                CMD_FUNCTION, action="Stop", timeSec=0, toy=self.toy_id, apiVer=1
            )
            return
        await super().async_turn_off(**kwargs)


class TetherLevelLight(TetherLight):
    """Pump (0-3) or thrust speed (0-20, the "stroke" light) mapped onto brightness."""

    _COMMAND_FIELDS: ClassVar[dict[str, str]] = {"pump": "pump", "stroke": "thrusting"}

    def __init__(
        self,
        coordinator: LovenseCoordinator,
        toy_id: str,
        toy_info: dict[str, Any],
        key: str,
        maximum: int,
    ) -> None:
        super().__init__(coordinator, toy_id, toy_info, key)
        self._field = self._COMMAND_FIELDS[key]
        self._maximum = maximum
