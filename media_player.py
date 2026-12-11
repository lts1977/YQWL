"""盈趣物联 media_player 平台（背景音乐 music 模块）。

仅当 meta.property_list 含 musicPlayState 时创建实体。
属性/服务 key 与 intretech 2.1.7 一致：
  musicPlayState(1播放/2暂停/3停止)、mute(0/1)、playVolume(0-100)、
  playMode(1列表循环/2顺序/3单曲/4随机)、服务 playNext/playPrevious。
"""
from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.media_player import (
    MediaPlayerEntity,
    MediaPlayerEntityFeature,
    MediaPlayerState,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .entity import YingquEntity

_LOGGER = logging.getLogger(__name__)

KEY_STATE = "musicPlayState"
KEY_MUTE = "mute"
KEY_VOLUME = "playVolume"
KEY_PLAY_MODE = "playMode"
STATE_MAP = {
    "1": MediaPlayerState.PLAYING,
    "2": MediaPlayerState.PAUSED,
    "3": MediaPlayerState.IDLE,
}
PLAY_MODE_LABELS = {"1": "列表循环", "2": "顺序播放", "3": "单曲循环", "4": "随机播放"}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    runtime = hass.data[DOMAIN][entry.entry_id]
    entities = [
        YingquMediaPlayer(runtime, item)
        for item in runtime.get("media_entities", [])
    ]
    async_add_entities(entities)
    _LOGGER.info("盈趣物联 media_player 平台：创建 %d 个实体", len(entities))


class YingquMediaPlayer(YingquEntity, MediaPlayerEntity):
    """盈趣背景音乐。"""

    def __init__(self, runtime: dict, item: dict) -> None:
        meta = item.get("meta", {})
        super().__init__(
            item["device_id"], item["module_key"], item.get("name", ""), meta
        )
        self._runtime = runtime
        services = {
            str(s.get("serviceKey")) for s in meta.get("service_list") or []
        }
        features = (
            MediaPlayerEntityFeature.VOLUME_SET
            | MediaPlayerEntityFeature.VOLUME_MUTE
            | MediaPlayerEntityFeature.PLAY
            | MediaPlayerEntityFeature.PAUSE
            | MediaPlayerEntityFeature.STOP
        )
        if "playNext" in services:
            features |= MediaPlayerEntityFeature.NEXT_TRACK
        if "playPrevious" in services:
            features |= MediaPlayerEntityFeature.PREVIOUS_TRACK
        self._attr_supported_features = features
        self._attr_name = None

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
    def state(self) -> MediaPlayerState | None:
        raw = self._prop(KEY_STATE)
        return STATE_MAP.get(str(raw), MediaPlayerState.IDLE) if raw is not None else None

    @property
    def volume_level(self) -> float | None:
        raw = self._prop(KEY_VOLUME)
        if raw is None:
            return None
        try:
            return max(0.0, min(1.0, int(float(raw)) / 100))
        except (TypeError, ValueError):
            return None

    @property
    def is_volume_muted(self) -> bool | None:
        raw = self._prop(KEY_MUTE)
        return str(raw) == "1" if raw is not None else None

    @property
    def repeat(self) -> str | None:
        raw = self._prop(KEY_PLAY_MODE)
        if raw is None:
            return None
        label = PLAY_MODE_LABELS.get(str(raw))
        if label == "单曲循环":
            return "one"
        if label in ("列表循环", "顺序播放", "随机播放"):
            return "all"
        return "off"

    @property
    def shuffle(self) -> bool | None:
        raw = self._prop(KEY_PLAY_MODE)
        return None if raw is None else str(raw) == "4"

    # ---------------------------------------------------------------- 控制
    async def _async_set(self, key: str, value: Any) -> None:
        engine = self._runtime.get("engine")
        if engine is None:
            raise RuntimeError("盈趣物联双引擎未就绪")
        await engine.async_set_properties(
            self._device_id, self._module_key, [(key, value)],
            cloud_topic="", cloud_payload=None,
        )
        bridge = self._runtime.get("state_bridge")
        if bridge is not None:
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

    async def async_media_play(self) -> None:
        await self._async_set(KEY_STATE, "1")

    async def async_media_pause(self) -> None:
        await self._async_set(KEY_STATE, "2")

    async def async_media_stop(self) -> None:
        await self._async_set(KEY_STATE, "3")

    async def async_set_volume_level(self, volume: float) -> None:
        await self._async_set(KEY_VOLUME, max(0, min(100, round(volume * 100))))

    async def async_mute_volume(self, mute: bool) -> None:
        await self._async_set(KEY_MUTE, "1" if mute else "0")

    async def async_media_next_track(self) -> None:
        await self._async_call("playNext")

    async def async_media_previous_track(self) -> None:
        await self._async_call("playPrevious")
