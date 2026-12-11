"""双引擎控制路由（设计文档第 1/4 节，P4）。

LanEngine 主控（<1s），失败回退 CloudEngine MQTT。
同一集成内单一协调器调度，无跨集成会话争抢。
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any, Awaitable, Callable

from .const import (
    CONF_ENABLE_LAN_CONTROL,
    CONF_ENABLE_LAN_FALLBACK,
    DEFAULT_ENABLE_LAN_CONTROL,
    DEFAULT_ENABLE_LAN_FALLBACK,
)
from .lan_transport import LanTransport

_LOGGER = logging.getLogger(__name__)

# 批量聚合窗口：复用模式 0.01s，短会话 0.08s
LAN_BATCH_WINDOW_REUSE = 0.01
LAN_BATCH_WINDOW_SHORT = 0.08


class CloudFallback:
    """云端回退协议抽象。

    两种注入方式：
    - raw sender: ``send(topic, payload)`` —— 兼容 P4 自测与通用 topic 回退。
    - structured sender: ``set_properties(...) / execute_scene(...)`` —— 生产注入
      mqtt.py 的 IntreMqtt，无需调用方拼 topic/payload。
    """

    def __init__(
        self,
        sender: Callable[[str, dict[str, Any]], Awaitable[None]] | None = None,
        *,
        setter: Any | None = None,
    ) -> None:
        self._sender = sender
        self._setter = setter  # IntreMqtt 实例（有 async_set_property / async_execute_scene）

    async def send(self, topic: str, payload: dict[str, Any]) -> None:
        if self._sender is None:
            raise RuntimeError("云端回退未配置发送器")
        await self._sender(topic, payload)

    @property
    def available(self) -> bool:
        """生产可用性：raw sender 或 structured setter 至少其一。"""
        return self._sender is not None or self._setter is not None

    async def set_properties(
        self, device_id: str, module_key: str, properties: list[tuple[str, Any]]
    ) -> None:
        """结构化回退写属性：逐条走 MQTT 上行。"""
        if self._setter is not None:
            for key, value in properties:
                await self._setter.async_set_property(device_id, module_key, key, value)
            return
        if self._sender is not None:
            await self._sender(
                "property/set",
                {
                    "deviceId": device_id,
                    "deviceModuleList": [
                        {
                            "moduleKey": module_key,
                            "propertyList": [
                                {"propertyKey": key, "propertyValue": value}
                                for key, value in properties
                            ],
                        }
                    ],
                },
            )
            return
        raise RuntimeError("云端回退未配置发送器")

    async def execute_scene(self, scene_id: str) -> None:
        if self._setter is not None:
            await self._setter.async_execute_scene(scene_id)
            return
        if self._sender is not None:
            await self._sender("scene/execute", {"sceneId": scene_id})
            return
        raise RuntimeError("云端回退未配置发送器")


class DualEngine:
    """LAN 优先 + 云端回退的控制路由。"""

    def __init__(
        self,
        lan: LanTransport | None,
        cloud: CloudFallback,
        options: dict[str, Any],
    ) -> None:
        self.lan = lan
        self.cloud = cloud
        self._lan_control = bool(
            options.get(CONF_ENABLE_LAN_CONTROL, DEFAULT_ENABLE_LAN_CONTROL)
        )
        self._fallback = bool(
            options.get(CONF_ENABLE_LAN_FALLBACK, DEFAULT_ENABLE_LAN_FALLBACK)
        )
        self._pending: dict[str, dict[str, list[tuple[str, Any]]]] = {}
        self._batch_task: asyncio.Task | None = None
        self._flush_lock = asyncio.Lock()

    async def async_set_properties(
        self,
        device_id: str,
        module_key: str,
        properties: list[tuple[str, Any]],
        cloud_topic: str = "",
        cloud_payload: dict[str, Any] | None = None,
    ) -> str:
        """写属性：LAN 优先，失败按配置回退云端。

        返回 "lan" / "cloud" 表明实际通道。
        """
        if self._lan_control and self.lan is not None:
            try:
                await self.lan.async_set_properties(device_id, module_key, properties)
                _LOGGER.debug("LAN 直控生效: device=%s module=%s props=%d",
                              device_id, module_key, len(properties))
                return "lan"
            except Exception as err:  # noqa: BLE001 - LAN 失败走回退
                _LOGGER.warning("LAN 控制失败: %s", err)
                if not self._fallback:
                    raise

        if self._fallback:
            if cloud_topic:
                await self.cloud.send(cloud_topic, cloud_payload or {})
            else:
                # 结构化回退：实体层无需拼 topic，由注入的 IntreMqtt 负责
                await self.cloud.set_properties(device_id, module_key, properties)
            _LOGGER.info("云端回退生效: device=%s", device_id)
            return "cloud"

        raise RuntimeError("LAN 不可用且无云端回退通道")

    async def async_execute_scene(
        self,
        scene_id: str,
        cloud_topic: str = "",
        cloud_payload: dict[str, Any] | None = None,
    ) -> str:
        """执行场景：LAN 优先，失败回退云端。"""
        if self._lan_control and self.lan is not None:
            try:
                await self.lan.async_execute_scene(scene_id)
                _LOGGER.debug("LAN 场景执行生效: scene=%s", scene_id)
                return "lan"
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("LAN 场景失败: %s", err)
                if not self._fallback:
                    raise

        if self._fallback:
            if cloud_topic:
                await self.cloud.send(cloud_topic, cloud_payload or {})
            else:
                await self.cloud.execute_scene(scene_id)
            return "cloud"
        raise RuntimeError("LAN 不可用且无云端回退通道")

    async def async_set_properties_batch(
        self,
        batches: dict[str, dict[str, list[tuple[str, Any]]]],
        cloud_sender: Callable[[str, dict[str, Any]], Awaitable[None]] | None = None,
        cloud_topic: str = "",
    ) -> dict[str, str]:
        """批量写：按 deviceId 聚合，一次 LAN 会话多属性。

        返回 {device_id: "lan"/"cloud"}。
        """
        results: dict[str, str] = {}
        if self._lan_control and self.lan is not None:
            try:
                await self.lan.async_set_properties_batch(batches)
                for did in batches:
                    results[str(did)] = "lan"
                return results
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("LAN 批量写失败: %s", err)
                if not self._fallback:
                    raise
        # 回退：逐设备走云端
        if not self._fallback:
            raise RuntimeError("LAN 不可用且未启用回退")
        for did, modules in batches.items():
            if cloud_sender is not None and cloud_topic:
                await cloud_sender(cloud_topic, {"deviceId": str(did), "modules": modules})
            results[str(did)] = "cloud"
        return results

    async def async_close(self) -> None:
        if self._batch_task is not None:
            self._batch_task.cancel()
            self._batch_task = None
        if self.lan is not None:
            try:
                await self.lan.async_close()
            except Exception:  # noqa: BLE001
                pass
            self.lan = None
