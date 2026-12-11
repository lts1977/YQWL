"""盈趣物联 select 平台（摄像头可写配置）。

现场实证：ezvizCamera fillLightMode='2'（rw），TSL 枚举 0=黑白夜视/1=全彩夜视/2=智能夜视。
走 yingqu 双引擎写入，状态读 StateBridge。
"""
from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.select import SelectEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .entity import YingquEntity

_LOGGER = logging.getLogger(__name__)

# 显示名 → 盈趣枚举值
FILL_LIGHT_MODES: dict[str, str] = {
    "黑白夜视": "0",
    "全彩夜视": "1",
    "智能夜视": "2",
}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    runtime = hass.data[DOMAIN][entry.entry_id]
    entities = [
        YingquSelect(runtime, item)
        for item in runtime.get("select_entities", [])
    ]
    async_add_entities(entities)
    _LOGGER.info("盈趣物联 select 平台：创建 %d 个实体", len(entities))


class YingquSelect(YingquEntity, SelectEntity):
    """盈趣摄像头夜视模式。"""

    def __init__(self, runtime: dict, item: dict) -> None:
        super().__init__(
            item["device_id"], item["module_key"], "夜视模式", item.get("meta", {})
        )
        self._runtime = runtime
        self._attr_unique_id = f"{DOMAIN}_{self._device_id}_{self._module_key}_fillLightMode"
        self._attr_options = list(FILL_LIGHT_MODES.keys())
        self._attr_name = "夜视模式"

    def _value(self) -> str | None:
        bridge = self._runtime.get("state_bridge")
        value = bridge.get(self._device_id, self._module_key, "fillLightMode") if bridge else None
        if value is None:
            for p in self._meta.get("property_list") or []:
                if str(p.get("propertyKey")) == "fillLightMode":
                    value = p.get("propertyValue")
                    break
        return None if value is None else str(value)

    @property
    def current_option(self) -> str | None:
        raw = self._value()
        if raw is None:
            return None
        reverse = {v: k for k, v in FILL_LIGHT_MODES.items()}
        return reverse.get(raw, raw)

    async def async_select_option(self, option: str) -> None:
        code = FILL_LIGHT_MODES.get(option)
        if code is None:
            return
        engine = self._runtime.get("engine")
        if engine is None:
            raise RuntimeError("盈趣物联双引擎未就绪")
        await engine.async_set_properties(
            self._device_id, self._module_key, [("fillLightMode", code)],
            cloud_topic="", cloud_payload=None,
        )
        bridge = self._runtime.get("state_bridge")
        if bridge is not None:
            bridge.set(self._device_id, self._module_key, "fillLightMode", code)
        self.async_write_ha_state()
