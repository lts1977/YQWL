"""盈趣物联 switch 平台（onOff 类模块）。"""
from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .entity import YingquEntity

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    runtime = hass.data[DOMAIN][entry.entry_id]
    entities = [
        YingquSwitch(runtime, item)
        for item in runtime.get("switch_entities", [])
    ]
    async_add_entities(entities)
    _LOGGER.info("盈趣物联 switch 平台：创建 %d 个实体", len(entities))


class YingquSwitch(YingquEntity, SwitchEntity):
    """盈趣 onOff 开关/插座。"""

    def __init__(self, runtime: dict, item: dict) -> None:
        super().__init__(
            item["device_id"], item["module_key"], item.get("name", ""), item.get("meta", {})
        )
        self._runtime = runtime

    def _cached_value(self) -> str | None:
        for prop in self._meta.get("property_list") or []:
            if str(prop.get("propertyKey")) == "onOff":
                return str(prop.get("propertyValue"))
        return None

    @property
    def is_on(self) -> bool:
        bridge = self._runtime.get("state_bridge")
        value = bridge.get(self._device_id, self._module_key, "onOff") if bridge else None
        if value is None:
            value = self._cached_value()
        return str(value) == "1"

    async def _async_set(self, value: str) -> None:
        engine = self._runtime.get("engine")
        if engine is None:
            raise RuntimeError("盈趣物联双引擎未就绪")
        await engine.async_set_properties(
            self._device_id,
            self._module_key,
            [("onOff", value)],
            cloud_topic="",
            cloud_payload=None,
        )
        bridge = self._runtime.get("state_bridge")
        if bridge is not None:
            bridge.set(self._device_id, self._module_key, "onOff", value)
        self.async_write_ha_state()

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._async_set("1")

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._async_set("0")
