"""MQTT 通道（云端回退上行 + 下行实时状态）。

从 intretech 2.1.7 移植，常量与签名保持一致：

    sign = HMAC-SHA1("intre-prod", topic + timestamp + msgId + token)
    body = {token, msgId, timestamp, sign, data}

下行订阅 `home/{homeId}/down/#`，property/update 的 data 形如：
    {deviceId, deviceModuleList: [{moduleKey, propertyList: [{propertyKey, propertyValue}]}]}

在 yingqu 中 MQTT 有两个职责：
  1. LAN 控制失败时的云端回退发送器（注入 DualEngine）
  2. 下行状态实时推送（喂 StateBridge，触发实体刷新）
"""
from __future__ import annotations

import json
import logging
import ssl
import time
import uuid
from typing import Any, Callable

from homeassistant.core import HomeAssistant, callback as ha_callback
from homeassistant.helpers.dispatcher import async_dispatcher_send

from .const import (
    DOMAIN,
    DOWN_ONLINE_UPDATE,
    DOWN_PROPERTY_UPDATE,
    HMAC_KEY,
    TOPIC_HOME_DOWN,
    TOPIC_ONLINE_GET,
    TOPIC_PROPERTY_SET,
    TOPIC_SCENE_EXECUTE,
    TOPIC_SERVICE_CALL,
    TOPIC_STATE_GET,
    TOPIC_USER_DOWN,
)

_LOGGER = logging.getLogger(__name__)

SIGNAL_TOPIC = f"{DOMAIN}_mqtt_message"


def _sign(topic: str, timestamp: str, msg_id: str, token: str) -> str:
    import hashlib
    import hmac

    message = f"{topic}{timestamp}{msg_id}{token}"
    return hmac.new(HMAC_KEY.encode(), message.encode(), hashlib.sha1).hexdigest()


class IntreMqtt:
    """paho-mqtt 封装：连接 / 订阅 / 上行下发。"""

    def __init__(
        self,
        hass: HomeAssistant,
        *,
        home_id: str,
        user_id: str,
        host: str,
        port: int,
        username: str,
        password: str,
        client_id: str,
        get_token: Callable[[], str],
    ) -> None:
        self._hass = hass
        self._home_id = home_id
        self._user_id = user_id
        self._host = host
        self._port = port
        self._username = username
        self._password = password
        self._client_id = client_id
        self._get_token = get_token
        self._client: Any | None = None
        self.connected = False

    # ---------------------------------------------------------------- 生命周期

    async def async_start(self) -> None:
        if self._client is not None:
            return
        await self._hass.async_add_executor_job(self._connect)

    def _connect(self) -> None:
        from paho.mqtt.client import CallbackAPIVersion, Client

        client = Client(
            callback_api_version=CallbackAPIVersion.VERSION2,
            client_id=self._client_id,
            transport="tcp",
        )
        client.username_pw_set(self._username, self._password)
        client.tls_set(cert_reqs=ssl.CERT_NONE)
        client.tls_insecure_set(True)
        client.on_connect = self._on_connect
        client.on_disconnect = self._on_disconnect
        client.on_message = self._on_message
        try:
            client.connect_async(self._host, self._port, keepalive=30)
            client.loop_start()
            self._client = client
        except Exception as err:  # noqa: BLE001 - paho 异常类型不固定
            _LOGGER.error("MQTT 连接失败: %s", err)

    def _on_connect(self, client, userdata, flags, rc, properties=None) -> None:
        if int(getattr(rc, "value", rc)) != 0:
            _LOGGER.error("MQTT 连接返回码异常: %s", rc)
            return
        self.connected = True
        home_topic = TOPIC_HOME_DOWN.format(home_id=self._home_id)
        client.subscribe(home_topic, qos=1)
        if self._user_id:
            user_topic = TOPIC_USER_DOWN.format(user_id=self._user_id)
            client.subscribe(user_topic, qos=1)
        self._request_state()

    def _on_disconnect(self, client, userdata, flags, rc=None, properties=None) -> None:
        self.connected = False

    def _on_message(self, client, userdata, message) -> None:
        topic = str(message.topic)
        try:
            payload = json.loads(message.payload.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return

        @ha_callback
        def _dispatch() -> None:
            async_dispatcher_send(
                self._hass, SIGNAL_TOPIC, {"topic": topic, "payload": payload}
            )

        self._hass.loop.call_soon_threadsafe(_dispatch)

    async def async_stop(self) -> None:
        client = self._client
        if client is None:
            return
        self._client = None
        await self._hass.async_add_executor_job(self._disconnect_blocking, client)

    @staticmethod
    def _disconnect_blocking(client: Any) -> None:
        try:
            client.loop_stop()
            client.disconnect()
        except Exception:  # noqa: BLE001
            pass

    # ---------------------------------------------------------------- 上行

    def _publish(self, topic: str, data: dict[str, Any]) -> None:
        client = self._client
        if client is None or not self.connected:
            raise RuntimeError("MQTT 未连接，无法下发")
        token = self._get_token()
        msg_id = str(uuid.uuid4())
        timestamp = str(int(time.time() * 1000))
        body = {
            "token": token,
            "msgId": msg_id,
            "timestamp": timestamp,
            "sign": _sign(topic, timestamp, msg_id, token),
            "data": data,
        }
        client.publish(topic, json.dumps(body, separators=(",", ":")), qos=1)

    async def async_set_property(
        self, device_id: str, module_key: str, property_key: str, value: Any
    ) -> None:
        await self._hass.async_add_executor_job(
            self._publish,
            TOPIC_PROPERTY_SET.format(home_id=self._home_id),
            {
                "deviceId": device_id,
                "deviceModuleList": [
                    {
                        "moduleKey": module_key,
                        "propertyList": [{"propertyKey": property_key, "propertyValue": value}],
                    }
                ],
            },
        )

    async def async_execute_scene(self, scene_id: str) -> None:
        await self._hass.async_add_executor_job(
            self._publish,
            TOPIC_SCENE_EXECUTE.format(home_id=self._home_id),
            {"sceneId": scene_id},
        )

    async def async_call_service(
        self, device_id: str, module_key: str, service_key: str
    ) -> None:
        await self._hass.async_add_executor_job(
            self._publish,
            TOPIC_SERVICE_CALL.format(home_id=self._home_id),
            {
                "deviceId": device_id,
                "module": {"moduleKey": module_key, "service": {"serviceKey": service_key}},
            },
        )

    def _request_state(self) -> None:
        try:
            self._publish(
                TOPIC_STATE_GET.format(home_id=self._home_id),
                {"includeSubDevice": 1, "allDeviceSelect": 1},
            )
            self._publish(
                TOPIC_ONLINE_GET.format(home_id=self._home_id),
                {"homeId": self._home_id, "includeSubDevice": 1, "allDeviceSelect": 1},
            )
        except RuntimeError:
            pass

    async def async_request_state(self) -> None:
        await self._hass.async_add_executor_job(self._request_state)


def extract_property_updates(payload: dict[str, Any]) -> list[dict[str, str]]:
    """从下行报文提取属性变更列表。"""
    data = payload.get("data")
    if not isinstance(data, dict):
        return []
    device_id = str(data.get("deviceId") or "")
    out: list[dict[str, str]] = []
    for module in data.get("deviceModuleList") or []:
        if not isinstance(module, dict):
            continue
        module_key = str(module.get("moduleKey") or "")
        for prop in module.get("propertyList") or []:
            if not isinstance(prop, dict):
                continue
            out.append(
                {
                    "device_id": device_id,
                    "module_key": module_key,
                    "property_key": str(prop.get("propertyKey") or ""),
                    "property_value": str(prop.get("propertyValue")),
                }
            )
    return out


def is_signal(topic: str, suffix: str) -> bool:
    return topic.endswith(suffix)
