"""Precise number controls for each advertised toy function."""
from __future__ import annotations

from typing import Any

from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import (
    FUNCTION_LIMITS,
    STROKE_CONTROL_BOTH,
    STROKE_CONTROL_NUMBERS,
)
from .coordinator import LovenseCoordinator, TetherConfigEntry
from .entity import EntityFactories, TetherEntity, async_setup_toy_entities
from .utils import (
    ACTION_TO_ACTUATOR,
    parse_stroke_range,
    parse_toy_functions,
    stroke_control_type,
    supports_position_control,
)

# Lovense requires stroke ranges to span at least this much of 0-100.
STROKE_MIN_SPAN = 20

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: TetherConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Create number entities for each advertised toy capability."""
    coordinator = entry.runtime_data
    stroke_numbers = stroke_control_type(entry) in {
        STROKE_CONTROL_NUMBERS,
        STROKE_CONTROL_BOTH,
    }

    def build(toy_id: str, toy_info: dict[str, Any]) -> EntityFactories:
        factories: dict[str, Any] = {}
        for function in sorted(set(parse_toy_functions(toy_info)) & FUNCTION_LIMITS.keys()):
            if function == "Stroke":
                if stroke_numbers:
                    factories["stroke_start"] = lambda: TetherStrokeNumber(
                        coordinator, toy_id, toy_info, upper=False
                    )
                    factories["stroke"] = lambda: TetherStrokeNumber(
                        coordinator, toy_id, toy_info, upper=True
                    )
                continue
            factories[function.lower()] = (
                lambda function=function: TetherFunctionNumber(
                    coordinator, toy_id, toy_info, function
                )
            )
        if supports_position_control(toy_info):
            factories["position"] = lambda: TetherPositionNumber(coordinator, toy_id, toy_info)
        return factories

    async_setup_toy_entities(entry, async_add_entities, build)


class TetherNumber(TetherEntity, NumberEntity):
    """A slider that sends its value straight to the toy."""

    _attr_mode = NumberMode.SLIDER
    _attr_native_min_value = 0
    _attr_native_step = 1


class TetherFunctionNumber(TetherNumber):
    """Level control for one Lovense function such as Vibrate1 or Rotate.

    The value is the level Tether last commanded and still assumes running, so
    stops, services and lights that change the same function are reflected.
    """

    def __init__(
        self,
        coordinator: LovenseCoordinator,
        toy_id: str,
        toy_info: dict[str, Any],
        function: str,
    ) -> None:
        super().__init__(coordinator, toy_id, toy_info, function.lower())
        self.function = function
        self._field = ACTION_TO_ACTUATOR[function]
        self._attr_native_max_value = FUNCTION_LIMITS[function]

    @property
    def native_value(self) -> int:
        try:
            return int(self.settings.get(self._field) or 0)
        except (TypeError, ValueError):
            return 0

    async def async_set_native_value(self, value: float) -> None:
        await self.coordinator.send_unified_command(
            self.toy_id, **{self._field: int(value)}
        )


class TetherStrokeNumber(TetherNumber):
    """One end of the stroke range (0-100) that shapes an active thrust.

    Lovense only accepts a ``lower-upper`` range spanning at least 20 together
    with a thrust speed, so moving one end pushes the other when needed, and a
    range set while the toy is not thrusting is applied once it starts.
    """

    _attr_native_max_value = 100

    def __init__(
        self,
        coordinator: LovenseCoordinator,
        toy_id: str,
        toy_info: dict[str, Any],
        *,
        upper: bool,
    ) -> None:
        super().__init__(coordinator, toy_id, toy_info, "stroke" if upper else "stroke_start")
        self._upper = upper
        if upper:
            self._attr_native_min_value = STROKE_MIN_SPAN
        else:
            self._attr_native_max_value = 100 - STROKE_MIN_SPAN

    @property
    def _range(self) -> tuple[int, int]:
        return parse_stroke_range(self.settings.get("stroke_range")) or (0, 100)

    @property
    def native_value(self) -> int:
        return self._range[1 if self._upper else 0]

    async def async_set_native_value(self, value: float) -> None:
        lower, upper = self._range
        if self._upper:
            upper = max(STROKE_MIN_SPAN, min(100, int(value)))
            lower = min(lower, upper - STROKE_MIN_SPAN)
        else:
            lower = max(0, min(100 - STROKE_MIN_SPAN, int(value)))
            upper = max(upper, lower + STROKE_MIN_SPAN)
        await self.coordinator.send_unified_command(
            self.toy_id, stroke_range=f"{lower}-{upper}"
        )


class TetherPositionNumber(TetherNumber):
    """Absolute stroke position (0-100) for toys that support Position."""

    _attr_native_max_value = 100
    _attr_native_value = 0

    def __init__(
        self, coordinator: LovenseCoordinator, toy_id: str, toy_info: dict[str, Any]
    ) -> None:
        super().__init__(coordinator, toy_id, toy_info, "position")

    async def async_set_native_value(self, value: float) -> None:
        await self.coordinator.send_unified_command(self.toy_id, position=int(value))
        self._attr_native_value = int(value)
        self.async_write_ha_state()
