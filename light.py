"""盈趣物联 light 平台（带调光能力的模块）。

仅当 meta.property_list 含 brightness/colorTemperature/rgb 之一时创建实体；
只有 onOff 的灯仍由 switch 平台承载，避免重复。属性换算与 intretech 2.1.7 一致：
  brightness 云端 0-100 ↔ HA 0-255；colorTemperature 500-9900K；rgb 为 JSON 字符串。
"""
from __future__ import annotations

import json
import logging
from typing import Any

from homeassistant.components.light import (
    ATTR_BRIGHTNESS,
    ATTR_COLOR_TEMP_KELVIN,
    ATTR_RGB_COLOR,
    ColorMode,
    LightEntity,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .entity import YingquEntity

_LOGGER = logging.getLogger(__name__)

KEY_ON_OFF = "onOff"
KEY_BRIGHTNESS = "brightness"
KEY_COLOR_TEMP = "colorTemperature"
KEY_RGB = "rgb"
DEFAULT_MIN_KELVIN = 500
DEFAULT_MAX_KELVIN = 9900


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    runtime = hass.data[DOMAIN][entry.entry_id]
    entities = [
        YingquLight(runtime, item)
        for item in runtime.get("light_entities", [])
    ]
    async_add_entities(entities)
    _LOGGER.info("盈趣物联 light 平台：创建 %d 个实体", len(entities))


class YingquLight(YingquEntity, LightEntity):
    """盈趣可调光灯。"""

    def __init__(self, runtime: dict, item: dict) -> None:
        meta = item.get("meta", {})
        super().__init__(
            item["device_id"], item["module_key"], item.get("name", ""), meta
        )
        self._runtime = runtime
        props = {str(p.get("propertyKey")) for p in meta.get("property_list") or []}
        modes: set[str] = set()
        if KEY_RGB in props:
            modes.add(ColorMode.RGB)
        if KEY_COLOR_TEMP in props:
            modes.add(ColorMode.COLOR_TEMP)
        if not modes:
            modes.add(ColorMode.BRIGHTNESS if KEY_BRIGHTNESS in props else ColorMode.ONOFF)
        self._attr_supported_color_modes = modes
        self._attr_min_color_temp_kelvin = DEFAULT_MIN_KELVIN
        self._attr_max_color_temp_kelvin = DEFAULT_MAX_KELVIN

    # ---------------------------------------------------------------- 状态
    def _prop(self, key: str) -> str | None:
        bridge = self._runtime.get("state_bridge")
        value = bridge.get(self._device_id, self._module_key, key) if bridge else None
        if value is not None:
            return str(value)
        for p in self._meta.get("property_list") or []:
            if str(p.get("propertyKey")) == key:
                v = p.get("propertyValue")
                return None if v is None else str(v)
        return None

    @property
    def is_on(self) -> bool:
        return str(self._prop(KEY_ON_OFF)) == "1"

    @property
    def brightness(self) -> int | None:
        raw = self._prop(KEY_BRIGHTNESS)
        if raw is None:
            return None
        try:
            return max(0, min(255, round(int(float(raw)) * 255 / 100)))
        except (TypeError, ValueError):
            return None

    @property
    def color_temp_kelvin(self) -> int | None:
        raw = self._prop(KEY_COLOR_TEMP)
        if raw is None:
            return None
        try:
            k = int(float(raw))
        except (TypeError, ValueError):
            return None
        return max(self._attr_min_color_temp_kelvin, min(self._attr_max_color_temp_kelvin, k))

    @property
    def color_mode(self) -> str:
        modes = self._attr_supported_color_modes or {ColorMode.ONOFF}
        if ColorMode.RGB in modes and self.rgb_color is not None:
            return ColorMode.RGB
        if ColorMode.COLOR_TEMP in modes:
            return ColorMode.COLOR_TEMP
        if ColorMode.BRIGHTNESS in modes:
            return ColorMode.BRIGHTNESS
        return ColorMode.ONOFF

    @property
    def rgb_color(self) -> tuple[int, int, int] | None:
        raw = self._prop(KEY_RGB)
        if raw is None:
            return None
        try:
            data = json.loads(str(raw))
        except json.JSONDecodeError:
            return None
        if not isinstance(data, dict):
            return None
        try:
            return (
                int(data.get("red", 0)),
                int(data.get("green", 0)),
                int(data.get("blue", 0)),
            )
        except (TypeError, ValueError):
            return None

    # ---------------------------------------------------------------- 控制
    async def _async_set(self, props: list[tuple[str, Any]]) -> None:
        engine = self._runtime.get("engine")
        if engine is None:
            raise RuntimeError("盈趣物联双引擎未就绪")
        await engine.async_set_properties(
            self._device_id, self._module_key, props, cloud_topic="", cloud_payload=None
        )
        bridge = self._runtime.get("state_bridge")
        if bridge is not None:
            for key, value in props:
                bridge.set(self._device_id, self._module_key, key, value)
        self.async_write_ha_state()

    async def async_turn_on(self, **kwargs: Any) -> None:
        props: list[tuple[str, Any]] = [(KEY_ON_OFF, "1")]
        brightness = kwargs.get(ATTR_BRIGHTNESS)
        if brightness is not None:
            props.append((KEY_BRIGHTNESS, max(0, min(100, round(int(brightness) * 100 / 255)))))
        kelvin = kwargs.get(ATTR_COLOR_TEMP_KELVIN)
        if kelvin is not None:
            props.append((KEY_COLOR_TEMP, int(kelvin)))
        rgb = kwargs.get(ATTR_RGB_COLOR)
        if rgb is not None:
            red, green, blue = (int(c) for c in rgb)
            props.append((KEY_RGB, json.dumps(
                {"red": red, "green": green, "blue": blue}, separators=(",", ":")
            )))
        await self._async_set(props)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._async_set([(KEY_ON_OFF, "0")])
