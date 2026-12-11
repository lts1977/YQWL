"""盈趣物联 cover 平台（窗帘：liftCurtain / draperyCurtain / positionPercentageLiftCurtain）。

移植自 intretech 2.1.7 的 cover.py，换算规则保持一致：
  positionPercentage  0-100（step 5）→ HA current_cover_position，0=全关/100=全开
  tiltAngle           0-90°          → HA current_cover_tilt_position（×100/90）
  服务 open/close/pause 优先，否则写 position=100/0
写入走 yingqu 双引擎（LAN 优先，失败回退 MQTT），状态读 StateBridge。
"""
from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.cover import (
    ATTR_POSITION,
    ATTR_TILT_POSITION,
    CoverEntity,
    CoverEntityFeature,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .entity import YingquEntity

_LOGGER = logging.getLogger(__name__)

KEY_POSITION = "positionPercentage"
KEY_TILT = "tiltAngle"
STEP = 5


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    runtime = hass.data[DOMAIN][entry.entry_id]
    entities = [
        YingquCover(runtime, item)
        for item in runtime.get("cover_entities", [])
    ]
    async_add_entities(entities)
    _LOGGER.info("盈趣物联 cover 平台：创建 %d 个实体", len(entities))


class YingquCover(YingquEntity, CoverEntity):
    """盈趣窗帘。"""

    def __init__(self, runtime: dict, item: dict) -> None:
        meta = item.get("meta", {})
        super().__init__(
            item["device_id"], item["module_key"], item.get("name", ""), meta
        )
        self._runtime = runtime
        props = {str(p.get("propertyKey")) for p in meta.get("property_list") or []}
        features = (
            CoverEntityFeature.OPEN
            | CoverEntityFeature.CLOSE
            | CoverEntityFeature.STOP
            | CoverEntityFeature.SET_POSITION
        )
        if KEY_TILT in props:
            features |= CoverEntityFeature.SET_TILT_POSITION
        self._attr_supported_features = features
        self._attr_name = None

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

    def _int_prop(self, key: str) -> int | None:
        raw = self._prop(key)
        if raw is None:
            return None
        try:
            return int(float(raw))
        except (TypeError, ValueError):
            return None

    @property
    def current_cover_position(self) -> int | None:
        value = self._int_prop(KEY_POSITION)
        return None if value is None else max(0, min(100, value))

    @property
    def current_cover_tilt_position(self) -> int | None:
        """HA 倾角 0-100，盈趣是 0-90 度。"""
        value = self._int_prop(KEY_TILT)
        if value is None:
            return None
        return max(0, min(100, round(value * 100 / 90)))

    @property
    def is_closed(self) -> bool | None:
        pos = self.current_cover_position
        return None if pos is None else pos == 0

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

    async def _async_call(self, service_key: str) -> None:
        engine = self._runtime.get("engine")
        if engine is None:
            raise RuntimeError("盈趣物联双引擎未就绪")
        if getattr(engine, "lan", None) is not None:
            await engine.lan.async_call_service(
                self._device_id, self._module_key, service_key
            )

    def _service_keys(self) -> set[str]:
        return {
            str(s.get("serviceKey"))
            for s in self._meta.get("service_list") or []
        }

    async def _act(self, service_key: str, prop_key: str, value: int) -> None:
        if service_key in self._service_keys():
            await self._async_call(service_key)
            # 服务型控制后乐观更新位置，避免 UI 长时间停在旧值
            await self._async_set([(prop_key, value)])
            return
        await self._async_set([(prop_key, value)])

    async def async_open_cover(self, **kwargs: Any) -> None:
        await self._act("open", KEY_POSITION, 100)

    async def async_close_cover(self, **kwargs: Any) -> None:
        await self._act("close", KEY_POSITION, 0)

    async def async_stop_cover(self, **kwargs: Any) -> None:
        if "pause" in self._service_keys():
            await self._async_call("pause")

    async def async_set_cover_position(self, **kwargs: Any) -> None:
        position = int(kwargs.get(ATTR_POSITION, 0))
        snapped = max(0, min(100, round(position / STEP) * STEP))
        await self._async_set([(KEY_POSITION, snapped)])

    async def async_set_cover_tilt_position(self, **kwargs: Any) -> None:
        tilt = int(kwargs.get(ATTR_TILT_POSITION, 0))
        degrees = max(0, min(90, round(tilt * 90 / 100)))
        await self._async_set([(KEY_TILT, degrees)])
