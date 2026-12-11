"""盈趣物联 sensor 平台（只读数值：温湿度 / 电量 / 环境温度）。

现场实证：
  environmentDetect ×14 → temperature('21.0') / humidity('19')，字符串需转数值
  outlet             ×4  → electricityConsumption（附加传感器）
  airConditioner     ×36 → environmentTemperature（附加传感器，主实体已是 climate）

按「属性」粒度建实体：unique_id = domain_deviceId_moduleKey_propertyKey，
同一物理设备（deviceId 相同、含多个模块）自动归入同一 HA Device。
"""
from __future__ import annotations

import datetime
import logging
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import PERCENTAGE, UnitOfTemperature
from homeassistant.core import HomeAssistant, callback as ha_callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_track_time_interval

from .const import DOMAIN
from .entity import YingquEntity
from .state_bridge import StateBridge

_LOGGER = logging.getLogger(__name__)

# p16：人体存在「有人/无人」文本状态（binary_sensor 固定显示已触发/未触发，无法自定义文字）
MOTION_DISCOVERED_SIGNAL = f"{DOMAIN}_motion_discovered"
PRESENCE_REFRESH_INTERVAL = datetime.timedelta(seconds=10)
PRESENT_LABEL = "有人"
ABSENT_LABEL = "无人"

# 主平台已占用或纯配置类属性，不建传感器
_RESERVED = {
    "onOff", "brightness", "colorTemperature", "rgb",
    "positionPercentage", "tiltAngle", "zigbeeGroupSupport", "zigbeeSceneSupport",
}

# 属性 → (device_class, state_class, unit, 显示名)
SENSOR_DEFS: dict[str, tuple[Any, Any, str | None, str]] = {
    "temperature": (SensorDeviceClass.TEMPERATURE, SensorStateClass.MEASUREMENT, UnitOfTemperature.CELSIUS, "温度"),
    "humidity": (SensorDeviceClass.HUMIDITY, SensorStateClass.MEASUREMENT, PERCENTAGE, "湿度"),
    "environmentTemperature": (SensorDeviceClass.TEMPERATURE, SensorStateClass.MEASUREMENT, UnitOfTemperature.CELSIUS, "环境温度"),
    "electricityConsumption": (SensorDeviceClass.ENERGY, SensorStateClass.TOTAL_INCREASING, "kWh", "电量"),
    "illuminance": (SensorDeviceClass.ILLUMINANCE, SensorStateClass.MEASUREMENT, "lx", "照度"),
    "batteryPercentage": (SensorDeviceClass.BATTERY, SensorStateClass.MEASUREMENT, PERCENTAGE, "电池电量"),
    "co2": (SensorDeviceClass.CO2, SensorStateClass.MEASUREMENT, "ppm", "CO2"),
    "pm25": (SensorDeviceClass.PM25, SensorStateClass.MEASUREMENT, "µg/m³", "PM2.5"),
}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    runtime = hass.data[DOMAIN][entry.entry_id]
    bridge: StateBridge | None = runtime.get("state_bridge")
    entities: list[SensorEntity] = []
    for item in runtime.get("sensor_entities", []):
        meta = item.get("meta", {})
        for prop in meta.get("property_list") or []:
            key = str(prop.get("propertyKey") or "")
            if key in _RESERVED or key not in SENSOR_DEFS:
                continue
            entities.append(YingquSensor(runtime, item, key, SENSOR_DEFS[key]))

    # p16：为已知人体设备建「存在状态」文本传感器（有人/无人）
    known_presence: set[tuple[str, str]] = set()
    if bridge is not None:
        known_presence.update(bridge.motion_devices())
    for did, mk in sorted(known_presence):
        entities.append(_make_presence_sensor(runtime, did, mk))
    async_add_entities(entities)
    _LOGGER.info("盈趣物联 sensor 平台：创建 %d 个实体（含 %d 存在状态）",
                 len(entities), len(known_presence))

    # 运行期新人体设备 → 动态补建「存在状态」
    @ha_callback
    def _on_discovered(entry_id: str, devices: set[tuple[str, str]]) -> None:
        if entry_id != entry.entry_id:
            return
        new: list[SensorEntity] = []
        for did, mk in devices:
            key = (str(did), str(mk))
            if key in known_presence:
                continue
            known_presence.add(key)
            new.append(_make_presence_sensor(runtime, str(did), str(mk)))
        if new:
            _LOGGER.info("盈趣物联动态新增 %d 个存在状态传感器", len(new))
            async_add_entities(new)

    entry.async_on_unload(
        async_dispatcher_connect(hass, MOTION_DISCOVERED_SIGNAL, _on_discovered)
    )


def _make_presence_sensor(
    runtime: dict, device_id: str, module_key: str
) -> "YingquPresenceSensor":
    device_names: dict[str, str] = runtime.get("device_names") or {}
    meta = {
        "_device_name": device_names.get(device_id) or f"人体存在传感器 {device_id[-4:]}",
        "name": "存在状态",
    }
    return YingquPresenceSensor(runtime, device_id, module_key, meta)


class YingquPresenceSensor(YingquEntity, SensorEntity):
    """人体存在文本状态：明确显示「有人」/「无人」。

    binary_sensor device_class=motion 只能显示「已触发/未触发」，无法自定义文字；
    本实体无 device_class，native_value 直接输出中文语义，设备卡片与活动记录均可见。
    """

    _attr_icon = "mdi:motion-sensor"
    _attr_should_poll = False

    def __init__(self, runtime: dict, device_id: str, module_key: str, meta: dict) -> None:
        super().__init__(device_id, module_key, "存在状态", meta)
        self._runtime = runtime
        self._attr_unique_id = f"{DOMAIN}_{device_id}_{module_key}_motionStateText"
        self._attr_name = "存在状态"

    @property
    def native_value(self) -> str | None:
        bridge: StateBridge | None = self._runtime.get("state_bridge")
        if bridge is None:
            return None
        return PRESENT_LABEL if bridge.motion_active(self._device_id, self._module_key) else ABSENT_LABEL

    @ha_callback
    def _refresh_state(self, _now: object = None) -> None:
        """定时刷新：红外脉冲过 60s 窗口后需切回「无人」。"""
        loop = self.hass.loop
        loop.call_soon_threadsafe(self.async_write_ha_state)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(
            async_track_time_interval(
                self.hass, self._refresh_state, PRESENCE_REFRESH_INTERVAL,
            )
        )


class YingquSensor(YingquEntity, SensorEntity):
    """盈趣只读数值传感器（按属性粒度）。"""

    def __init__(
        self,
        runtime: dict,
        item: dict,
        prop_key: str,
        definition: tuple[Any, Any, str | None, str],
    ) -> None:
        super().__init__(
            item["device_id"], item["module_key"], definition[3], item.get("meta", {})
        )
        self._runtime = runtime
        self._prop_key = prop_key
        # 覆盖基类 unique_id：加属性后缀，避免同模块多属性冲突
        self._attr_unique_id = (
            f"{DOMAIN}_{self._device_id}_{self._module_key}_{prop_key}"
        )
        self._attr_device_class = definition[0]
        self._attr_state_class = definition[1]
        self._attr_native_unit_of_measurement = definition[2]
        self._attr_name = definition[3]

    @property
    def native_value(self) -> float | int | None:
        bridge = self._runtime.get("state_bridge")
        value = bridge.get(self._device_id, self._module_key, self._prop_key) if bridge else None
        if value is None:
            for p in self._meta.get("property_list") or []:
                if str(p.get("propertyKey")) == self._prop_key:
                    value = p.get("propertyValue")
                    break
        if value is None:
            return None
        try:
            num = float(str(value))
        except (TypeError, ValueError):
            return None
        return int(num) if num.is_integer() else num
