"""盈趣物联 binary_sensor 平台（状态位）。

现场实证：
  motionDetect ×22 → 云端仅 lowBattery('0')，但 LAN report-event 会推 motionAlarm
                     脉冲事件（p13）：动态建「有人/无人」实体，60s 无新事件自动复位。
  ezvizCamera  ×1  → personMotionDetection('1') / smartDetection('0') /
                      audibleDetection('0')，映射为对应的状态传感器。
  outlet       ×4  → overProtection（过载保护）。

按「属性」粒度建实体：unique_id = domain_deviceId_moduleKey_propertyKey。
"""
from __future__ import annotations

import datetime
import logging
from typing import Any

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback as ha_callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_track_time_interval

from .const import DOMAIN
from .entity import YingquEntity
from .state_bridge import StateBridge

_LOGGER = logging.getLogger(__name__)

MOTION_DISCOVERED_SIGNAL = f"{DOMAIN}_motion_discovered"
MOTION_REFRESH_INTERVAL = datetime.timedelta(seconds=10)

# 属性 → (device_class, 显示名, on_values)
BINARY_DEFS: dict[str, tuple[Any, str, set[str]]] = {
    "lowBattery": (BinarySensorDeviceClass.BATTERY, "低电量", {"1"}),
    "motionState": (BinarySensorDeviceClass.MOTION, "有人", {"1"}),
    "contactState": (BinarySensorDeviceClass.DOOR, "门窗开", {"1"}),
    "overProtection": (BinarySensorDeviceClass.PROBLEM, "过载保护", {"1"}),
    "personMotionDetection": (BinarySensorDeviceClass.MOTION, "人形侦测", {"1"}),
    "audibleDetection": (BinarySensorDeviceClass.SOUND, "声音报警", {"1"}),
    "smartDetection": (BinarySensorDeviceClass.PROBLEM, "智能检测", {"1"}),
    "pictureMotionDetection": (BinarySensorDeviceClass.MOTION, "画面变化", {"1"}),
    "videoShade": (BinarySensorDeviceClass.PROBLEM, "摄像头遮挡", {"1"}),
}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    runtime = hass.data[DOMAIN][entry.entry_id]
    bridge: StateBridge | None = runtime.get("state_bridge")
    entities: list[BinarySensorEntity] = []
    for item in runtime.get("binary_entities", []):
        meta = item.get("meta", {})
        for prop in meta.get("property_list") or []:
            key = str(prop.get("propertyKey") or "")
            if key not in BINARY_DEFS:
                continue
            entities.append(YingquBinarySensor(runtime, item, key, BINARY_DEFS[key]))

    # p13：为 LAN event 已发现的人体设备建实体（重载后从 bridge 快照恢复）
    motion_devices: set[tuple[str, str]] = set()
    if bridge is not None:
        motion_devices.update(bridge.motion_devices())
    known_motion = {(e._device_id, e._module_key) for e in entities
                    if isinstance(e, YingquBinarySensor) and e._prop_key == "motionState"}
    for did, mk in sorted(motion_devices):
        if (did, mk) not in known_motion:
            entities.append(_make_motion_sensor(runtime, did, mk))
            known_motion.add((did, mk))

    async_add_entities(entities)
    _LOGGER.info("盈趣物联 binary_sensor 平台：创建 %d 个实体（含 %d 人体存在）",
                 len(entities), len(known_motion))

    # p13：运行期 report-event 发现新人体设备 → 动态补建实体
    @ha_callback
    def _on_discovered(entry_id: str, devices: set[tuple[str, str]]) -> None:
        if entry_id != entry.entry_id or bridge is None:
            return
        new_entities: list[BinarySensorEntity] = []
        for did, mk in devices:
            if (did, mk) in known_motion:
                continue
            known_motion.add((did, mk))
            new_entities.append(_make_motion_sensor(runtime, str(did), str(mk)))
        if new_entities:
            _LOGGER.info("盈趣物联动态新增 %d 个人体存在传感器", len(new_entities))
            async_add_entities(new_entities)

    entry.async_on_unload(
        async_dispatcher_connect(hass, MOTION_DISCOVERED_SIGNAL, _on_discovered)
    )


def _make_motion_sensor(runtime: dict, device_id: str, module_key: str) -> "YingquMotionSensor":
    """构造一个人体存在二态传感器（设备名沿用 deviceId 映射）。"""
    device_names: dict[str, str] = runtime.get("device_names") or {}
    meta = {
        "_device_name": device_names.get(device_id) or f"人体存在传感器 {device_id[-4:]}",
        "name": "人体存在",
    }
    return YingquMotionSensor(runtime, device_id, module_key, meta)


class YingquMotionSensor(YingquEntity, BinarySensorEntity):
    """人体存在传感器（LAN motionAlarm 脉冲 + 超时复位）。"""

    _attr_device_class = BinarySensorDeviceClass.MOTION

    def __init__(self, runtime: dict, device_id: str, module_key: str, meta: dict) -> None:
        super().__init__(device_id, module_key, "有人", meta)
        self._runtime = runtime
        self._attr_unique_id = f"{DOMAIN}_{device_id}_{module_key}_motionState"
        self._attr_name = "有人"

    @property
    def is_on(self) -> bool | None:
        bridge: StateBridge | None = self._runtime.get("state_bridge")
        if bridge is None:
            return None
        return bridge.motion_active(self._device_id, self._module_key)

    @ha_callback
    def _refresh_state(self, _now: object = None) -> None:
        """定时器回调：强制切回事件循环写状态，避免 core 重启边界的跨线程报错。"""
        loop = self.hass.loop
        loop.call_soon_threadsafe(self.async_write_ha_state)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        # 脉冲超时后需主动刷新：每 10s 重写状态，过 60s 窗口自动变无人。
        self.async_on_remove(
            async_track_time_interval(
                self.hass, self._refresh_state, MOTION_REFRESH_INTERVAL,
            )
        )


class YingquBinarySensor(YingquEntity, BinarySensorEntity):
    """盈趣状态位传感器（按属性粒度）。"""

    def __init__(
        self,
        runtime: dict,
        item: dict,
        prop_key: str,
        definition: tuple[Any, str, set[str]],
    ) -> None:
        super().__init__(
            item["device_id"], item["module_key"], definition[1], item.get("meta", {})
        )
        self._runtime = runtime
        self._prop_key = prop_key
        self._attr_unique_id = (
            f"{DOMAIN}_{self._device_id}_{self._module_key}_{prop_key}"
        )
        self._attr_device_class = definition[0]
        self._on_values = definition[2]
        self._attr_name = definition[1]

    @property
    def is_on(self) -> bool | None:
        bridge = self._runtime.get("state_bridge")
        value = bridge.get(self._device_id, self._module_key, self._prop_key) if bridge else None
        if value is None:
            for p in self._meta.get("property_list") or []:
                if str(p.get("propertyKey")) == self._prop_key:
                    value = p.get("propertyValue")
                    break
        if value is None:
            return None
        return str(value) in self._on_values
