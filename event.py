"""盈趣物联 event 平台（p14：人体经过逐条活动记录）。

背景：p13 的 binary_sensor 在 60s 保持窗口内多次触发状态一直是 on，
HA recorder 只在状态变化时记录，导致连续经过被合并成一条。
本平台用 HA 标准 EventEntity：每次 LAN motionAlarm 事件都调用 _trigger_event，
生成一次新的 event state（含序列号），活动记录逐条、即时，与 APP 设备日志一致。

与 binary_sensor 分工：
  - event.有人经过  → 活动记录（每次经过一条，及时）
  - binary_sensor.有人 → 当前二态（供自动化，60s 超时复位）
"""
from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.event import EventEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback as ha_callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .entity import YingquEntity

_LOGGER = logging.getLogger(__name__)

MOTION_TRIGGERED_SIGNAL = f"{DOMAIN}_motion_triggered"
MOTION_EVENT_TYPE = "有人经过"


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    runtime = hass.data[DOMAIN][entry.entry_id]
    bridge = runtime.get("state_bridge")

    # 从缓存恢复已知人体设备（重载后 event 实体仍在）
    known: set[tuple[str, str]] = set()
    if bridge is not None:
        known.update(bridge.motion_devices())
    entities = [_make_motion_event(runtime, did, mk) for did, mk in sorted(known)]
    if entities:
        async_add_entities(entities)
    _LOGGER.info("盈趣物联 event 平台：创建 %d 个人体经过事件实体", len(entities))

    # 运行期动态发现 + 逐条触发
    @ha_callback
    def _on_triggered(entry_id: str, did: str, mk: str, ts_ms: int) -> None:
        if entry_id != entry.entry_id:
            return
        key = (str(did), str(mk))
        if key not in known:
            known.add(key)
            async_add_entities([_make_motion_event(runtime, str(did), str(mk))])
        # 找到实体并触发（实体可能刚 add 还没进 hass，用延迟触发兜底）
        for ent in hass.data[DOMAIN][entry.entry_id].setdefault(
            "_motion_event_entities", {}
        ).values():
            if (ent._device_id, ent._module_key) == key:
                ent.trigger(ts_ms)
                return

    entry.async_on_unload(
        async_dispatcher_connect(hass, MOTION_TRIGGERED_SIGNAL, _on_triggered)
    )


def _make_motion_event(
    runtime: dict, device_id: str, module_key: str
) -> "YingquMotionEvent":
    device_names: dict[str, str] = runtime.get("device_names") or {}
    meta = {
        "_device_name": device_names.get(device_id) or f"人体存在传感器 {device_id[-4:]}",
        "name": "有人经过",
    }
    ent = YingquMotionEvent(runtime, device_id, module_key, meta)
    # 创建即登记，避免首次触发早于 async_added_to_hass 而丢失
    runtime.setdefault("_motion_event_entities", {})[(device_id, module_key)] = ent
    return ent


class YingquMotionEvent(YingquEntity, EventEntity):
    """人体经过事件：每次 LAN motionAlarm 记一条活动。"""

    _attr_event_types = [MOTION_EVENT_TYPE]
    _attr_should_poll = False

    def __init__(self, runtime: dict, device_id: str, module_key: str, meta: dict) -> None:
        super().__init__(device_id, module_key, MOTION_EVENT_TYPE, meta)
        self._runtime = runtime
        self._attr_unique_id = f"{DOMAIN}_{device_id}_{module_key}_motionEvent"
        self._attr_name = MOTION_EVENT_TYPE
        self._attr_icon = "mdi:run-fast"

    async def async_added_to_hass(self) -> None:
        # 注册到 runtime 映射，供信号回调按 (did,mk) 找到实体触发
        registry = self._runtime.setdefault("_motion_event_entities", {})
        registry[(self._device_id, self._module_key)] = self
        await super().async_added_to_hass()

    async def async_will_remove_from_hass(self) -> None:
        registry = self._runtime.get("_motion_event_entities") or {}
        registry.pop((self._device_id, self._module_key), None)
        await super().async_will_remove_from_hass()

    def trigger(self, ts_ms: int = 0) -> None:
        """由 signal 回调触发一次事件（记录活动）。"""
        if self.hass is None:
            return  # 实体尚未加入 hass，跳过这一次（后续正常）
        self._trigger_event(MOTION_EVENT_TYPE, {"触发时间": ts_ms} if ts_ms else None)
