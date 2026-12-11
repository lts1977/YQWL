"""盈趣物联 scene 平台。"""
from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.scene import Scene
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    runtime = hass.data[DOMAIN][entry.entry_id]
    entities = [
        YingquScene(runtime, item)
        for item in runtime.get("scene_entities", [])
    ]
    async_add_entities(entities)
    _LOGGER.info("盈趣物联 scene 平台：创建 %d 个实体", len(entities))


class YingquScene(Scene):
    """盈趣场景：LAN 优先执行，自动处理氛围场景 ID 映射。"""

    _attr_has_entity_name = True

    def __init__(self, runtime: dict, item: dict) -> None:
        self._runtime = runtime
        self._scene_id = str(item["scene_id"])
        self._attr_name = item.get("name") or f"盈趣场景 {self._scene_id[-6:]}"
        self._attr_unique_id = f"{DOMAIN}_scene_{self._scene_id}"

    async def async_activate(self, **kwargs: Any) -> None:
        executor = self._runtime.get("scene_executor")
        if executor is None:
            raise RuntimeError("盈趣物联场景执行器未就绪")
        await executor.async_activate(self._scene_id)
