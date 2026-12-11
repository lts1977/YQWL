"""盈趣物联实体公共基类。"""
from __future__ import annotations

from homeassistant.core import callback as ha_callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import DeviceInfo, Entity

from .const import DOMAIN, MANUFACTURER

SIGNAL_STATE_CHANGED = f"{DOMAIN}_state_changed"


class YingquEntity(Entity):
    """按 deviceId 归属分组的实体基类。"""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(
        self,
        device_id: str,
        module_key: str,
        name: str,
        meta: dict,
    ) -> None:
        self._device_id = str(device_id)
        self._module_key = str(module_key)
        self._meta = meta or {}
        self._attr_name = name or module_key
        self._attr_unique_id = f"{DOMAIN}_{self._device_id}_{self._module_key}"
        area = self._meta.get("area_name") or self._meta.get("floor_name") or ""
        suggested_area = area if area and area != "一楼" else None
        # 设备名从盈趣同步：_device_name 由 __init__.py 从 module_name 注入；
        # 缺失时回退到旧的 deviceId 后 6 位占位名。identifiers 保持不变，
        # 因此实体的 device 归属和 unique_id 都不变，仅显示名变化。
        device_name = (
            self._meta.get("_device_name") or f"盈趣 {self._device_id[-6:]}"
        )
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, self._device_id)},
            name=device_name,
            manufacturer=MANUFACTURER,
            suggested_area=suggested_area,
        )

    async def async_added_to_hass(self) -> None:
        """订阅状态变更信号：LAN report / MQTT 下行到达时刷新实体。"""

        @ha_callback
        def _on_state_changed(entry_id: str) -> None:
            if self.hass is not None and self.platform is not None:
                self.async_write_ha_state()

        self.async_on_remove(
            async_dispatcher_connect(self.hass, SIGNAL_STATE_CHANGED, _on_state_changed)
        )
        await super().async_added_to_hass()
