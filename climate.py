"""盈趣物联 climate 平台（空调 airConditioner / airConditionerStateLess）。

移植自 intretech 2.1.7 的 climate.py，换算保持一致：
  onOff                     0/1                     → HVAC OFF / 模式
  ACMode  1制冷/2制热/3除湿/4送风/5自动             → COOL/HEAT/DRY/FAN_ONLY/AUTO
  settingTemperature        16-30℃                  → target_temperature
  environmentTemperature    只读                    → current_temperature
  fanSpeed 101低/103中/105高/999自动                → fan_mode「低/中/高/自动」
现场 airConditioner 实际只有 11 个属性（无 swing/sleepMode），
因此 feature / hvac_modes 全部按 property_list 动态生成，不硬编码。
"""
from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.climate import (
    ClimateEntity,
    ClimateEntityFeature,
    HVACMode,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import ATTR_TEMPERATURE, UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .entity import YingquEntity

_LOGGER = logging.getLogger(__name__)

KEY_ON_OFF = "onOff"
KEY_AC_MODE = "ACMode"
KEY_TARGET_TEMP = "settingTemperature"
KEY_CURRENT_TEMP = "environmentTemperature"
KEY_FAN_SPEED = "fanSpeed"

AC_MODE_TO_HVAC: dict[str, HVACMode] = {
    "1": HVACMode.COOL,
    "2": HVACMode.HEAT,
    "3": HVACMode.DRY,
    "4": HVACMode.FAN_ONLY,
    "5": HVACMode.AUTO,
}
HVAC_TO_AC_MODE = {v: k for k, v in AC_MODE_TO_HVAC.items()}
FAN_LABELS = {"101": "低", "103": "中", "105": "高", "999": "自动"}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    runtime = hass.data[DOMAIN][entry.entry_id]
    entities = [
        YingquClimate(runtime, item)
        for item in runtime.get("climate_entities", [])
    ]
    async_add_entities(entities)
    _LOGGER.info("盈趣物联 climate 平台：创建 %d 个实体", len(entities))


class YingquClimate(YingquEntity, ClimateEntity):
    """盈趣空调。"""

    _attr_native_temperature_unit = UnitOfTemperature.CELSIUS

    def __init__(self, runtime: dict, item: dict) -> None:
        meta = item.get("meta", {})
        super().__init__(
            item["device_id"], item["module_key"], item.get("name", ""), meta
        )
        self._runtime = runtime
        self._props_meta = {
            str(p.get("propertyKey")): p for p in meta.get("property_list") or []
        }
        features = ClimateEntityFeature.TURN_ON | ClimateEntityFeature.TURN_OFF
        if KEY_TARGET_TEMP in self._props_meta:
            features |= ClimateEntityFeature.TARGET_TEMPERATURE
        if KEY_FAN_SPEED in self._props_meta:
            features |= ClimateEntityFeature.FAN_MODE
        self._attr_supported_features = features

        modes: set[HVACMode] = {HVACMode.OFF}
        ac = self._props_meta.get(KEY_AC_MODE)
        if ac is not None:
            for value in self._enum_values(ac):
                modes.add(AC_MODE_TO_HVAC.get(value, HVACMode.AUTO))
        self._attr_hvac_modes = sorted(modes, key=lambda m: m.value)

        ac_specs = (ac or {}).get("specs") or {}
        target = self._props_meta.get(KEY_TARGET_TEMP) or {}
        tspecs = target.get("specs") or {}
        self._attr_min_temp = _num(tspecs.get("min", ac_specs.get("min")), 16)
        self._attr_max_temp = _num(tspecs.get("max", ac_specs.get("max")), 30)
        self._attr_fan_modes = list(FAN_LABELS.values())
        self._attr_name = None

    @staticmethod
    def _enum_values(prop_meta: dict) -> list[str]:
        """从 specs / specsExt / defaultValue 中提取枚举值字符串。"""
        values: set[str] = set()
        for field in ("specs", "specsExt"):
            spec = prop_meta.get(field)
            if isinstance(spec, dict):
                values.update(str(k) for k in spec.keys())
            elif isinstance(spec, str) and spec.strip():
                import json
                try:
                    parsed = json.loads(spec)
                    if isinstance(parsed, dict):
                        values.update(str(k) for k in parsed.keys())
                except (ValueError, TypeError):
                    pass
        if not values:
            # 兜底：现场 ACMode 无 specs 时用标准 5 档
            values.update(AC_MODE_TO_HVAC.keys())
        return sorted(values, key=lambda v: int(v) if v.isdigit() else 999)

    # ---------------------------------------------------------------- 状态
    def _prop(self, key: str) -> str | None:
        bridge = self._runtime.get("state_bridge")
        value = bridge.get(self._device_id, self._module_key, key) if bridge else None
        if value is not None:
            return str(value)
        meta = self._props_meta.get(key)
        if meta is None:
            return None
        v = meta.get("propertyValue")
        return None if v is None else str(v)

    def _num_prop(self, key: str) -> float | None:
        raw = self._prop(key)
        if raw is None:
            return None
        try:
            return float(raw)
        except (TypeError, ValueError):
            return None

    @property
    def native_current_temperature(self) -> float | None:
        return self._num_prop(KEY_CURRENT_TEMP)

    @property
    def native_target_temperature(self) -> float | None:
        return self._num_prop(KEY_TARGET_TEMP)

    @property
    def hvac_mode(self) -> HVACMode:
        power = self._prop(KEY_ON_OFF)
        if power is None or str(power) != "1":
            return HVACMode.OFF
        ac = self._prop(KEY_AC_MODE)
        if ac is None:
            return HVACMode.AUTO
        return AC_MODE_TO_HVAC.get(str(ac), HVACMode.AUTO)

    @property
    def fan_mode(self) -> str | None:
        raw = self._prop(KEY_FAN_SPEED)
        if raw is None:
            return None
        return FAN_LABELS.get(str(raw), str(raw))

    # ---------------------------------------------------------------- 控制
    async def _async_set(self, props: list[tuple[str, Any]]) -> None:
        engine = self._runtime.get("engine")
        if engine is None:
            raise RuntimeError("盈趣物联双引擎未就绪")
        await engine.async_set_properties(
            self._device_id, self._module_key, props,
            cloud_topic="", cloud_payload=None,
        )
        bridge = self._runtime.get("state_bridge")
        if bridge is not None:
            for key, value in props:
                bridge.set(self._device_id, self._module_key, key, value)
        self.async_write_ha_state()

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        if hvac_mode == HVACMode.OFF:
            await self._async_set([(KEY_ON_OFF, 0)])
            return
        props: list[tuple[str, Any]] = []
        code = HVAC_TO_AC_MODE.get(hvac_mode)
        if code is not None:
            props.append((KEY_AC_MODE, code))
        if str(self._prop(KEY_ON_OFF)) != "1":
            props.append((KEY_ON_OFF, 1))
        if props:
            await self._async_set(props)  # 模式+开机一批提交，保持 <1s

    async def async_set_temperature(self, **kwargs: Any) -> None:
        temp = kwargs.get(ATTR_TEMPERATURE)
        if temp is None:
            return
        value = int(float(temp))
        await self._async_set([
            (KEY_TARGET_TEMP, max(int(self._attr_min_temp), min(int(self._attr_max_temp), value)))
        ])

    async def async_set_fan_mode(self, fan_mode: str) -> None:
        for code, label in FAN_LABELS.items():
            if label == fan_mode:
                await self._async_set([(KEY_FAN_SPEED, code)])
                return

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._async_set([(KEY_ON_OFF, 1)])

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._async_set([(KEY_ON_OFF, 0)])


def _num(value: Any, default: float) -> float:
    try:
        return float(str(value))
    except (TypeError, ValueError):
        return default
