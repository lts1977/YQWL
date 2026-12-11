"""网格映射（设计文档 P3）：按 deviceId 匹配云端设备表与 LAN 子设备表。

三分类：
  lan_cloud_both —— 两端都有：LanEngine 主 + CloudEngine 回退
  lan_only       —— 仅 LAN 有：LanEngine + TSL/ID 兜底命名
  cloud_only     —— 仅云端有：CloudEngine（摄像头/红外/485/远程）

关键假设（已实证）：云端 deviceId 与 LAN deviceId 是同一值 —— 历史记录中
deviceId=1968552927065063424 同时出现在 LAN 网关与云端 MQTT 下发主题。

匹配键统一字符串化，避免 number/string 类型差异导致漏配。
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Iterable

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

CLASS_BOTH = "lan_cloud_both"
CLASS_LAN_ONLY = "lan_only"
CLASS_CLOUD_ONLY = "cloud_only"
VALID_CLASSES = {CLASS_BOTH, CLASS_LAN_ONLY, CLASS_CLOUD_ONLY}


@dataclass
class GridItem:
    """一个映射后的设备条目。"""

    device_id: str
    classification: str
    name: str
    area_name: str = ""
    module_code: str = ""
    modules: list[str] = field(default_factory=list)
    gateway_host: str = ""
    engine: str = ""  # lan / cloud / both

    @property
    def label(self) -> str:
        where = f"（{self.area_name}）" if self.area_name else ""
        return f"{self.name}{where} · {self.device_id[-6:]}"

    @property
    def unique_id(self) -> str:
        return f"{DOMAIN}_{self.classification}_{self.device_id}"


def _did(value: Any) -> str:
    """deviceId 统一字符串化。"""
    if value is None:
        return ""
    s = str(value).strip()
    # 大整数可能被 JSON 解析成 float 科学计数，这里尽量还原
    if "e" in s.lower():
        try:
            return str(int(float(s)))
        except (ValueError, OverflowError):
            return s
    return s


def _friendly_from_lan(device_id: str, modules: Iterable[str]) -> str:
    """LAN-only 设备无云端元数据，用 deviceId 后六位 + 主模块兜底命名。"""
    mod = ", ".join(sorted(set(modules))[:2]) if modules else "设备"
    return f"盈趣{mod} {device_id[-6:]}"


def build_grid(
    cloud_modules: Iterable[dict[str, Any]],
    lan_devices: Iterable[dict[str, Any]] | Iterable[Any],
    lan_host_by_device: dict[str, str] | None = None,
) -> list[GridItem]:
    """构建网格映射。

    cloud_modules: 云端 member/list 拉到的 deviceModuleList（元素含 moduleId/deviceId/moduleCode/moduleName/areaName）
    lan_devices:   LAN get-sub-device-list 的 deviceList 元素（dict 含 deviceId/online/parentDeviceId）
                   也兼容 LanGateway 对象列表（用 .sub_devices）
    lan_host_by_device: deviceId → 网关 host（可选，用于标注设备所属网关）
    """
    host_map = lan_host_by_device or {}

    # --- 归一化云端：deviceId → 聚合信息 ---
    cloud: dict[str, dict[str, Any]] = {}
    for raw in cloud_modules:
        if not isinstance(raw, dict):
            continue
        did = _did(raw.get("deviceId"))
        if not did:
            continue
        entry = cloud.setdefault(
            did,
            {
                "name": str(raw.get("moduleName") or raw.get("deviceName") or ""),
                "area": str(raw.get("areaName") or raw.get("floorName") or ""),
                "code": str(raw.get("moduleCode") or ""),
                "modules": [],
            },
        )
        mk = str(raw.get("moduleKey") or "")
        if mk and mk not in entry["modules"]:
            entry["modules"].append(mk)
        if not entry["name"]:
            entry["name"] = str(raw.get("moduleName") or "")

    # --- 归一化 LAN：兼容 dict 列表与 LanGateway 对象列表 ---
    lan: dict[str, dict[str, Any]] = {}
    lan_items: list[dict[str, Any]] = []
    for item in lan_devices:
        if hasattr(item, "sub_devices"):  # LanGateway 对象
            host = getattr(item, "host", "")
            for sub in item.sub_devices:
                if isinstance(sub, dict):
                    d = dict(sub)
                    d.setdefault("gateway_host", host)
                    lan_items.append(d)
        elif isinstance(item, dict):
            if "deviceList" in item:  # 整个 rsp 结构
                for sub in item.get("deviceList") or []:
                    lan_items.append(dict(sub))
            else:
                lan_items.append(dict(item))
    for raw in lan_items:
        did = _did(raw.get("deviceId"))
        if not did:
            continue
        lan[did] = {
            "online": raw.get("online"),
            "host": str(raw.get("gateway_host") or host_map.get(did, "")),
            "modules": [str(m) for m in (raw.get("moduleList") or []) if m],
        }

    # --- 三分类 ---
    cloud_ids = set(cloud)
    lan_ids = set(lan)
    result: list[GridItem] = []

    for did in sorted(cloud_ids & lan_ids):
        c = cloud[did]
        l = lan[did]
        result.append(
            GridItem(
                device_id=did,
                classification=CLASS_BOTH,
                name=c["name"] or _friendly_from_lan(did, c["modules"]),
                area_name=c["area"],
                module_code=c["code"],
                modules=c["modules"],
                gateway_host=l["host"],
                engine="both",
            )
        )

    for did in sorted(lan_ids - cloud_ids):
        l = lan[did]
        result.append(
            GridItem(
                device_id=did,
                classification=CLASS_LAN_ONLY,
                name=_friendly_from_lan(did, l["modules"]),
                modules=l["modules"],
                gateway_host=l["host"],
                engine="lan",
            )
        )

    for did in sorted(cloud_ids - lan_ids):
        c = cloud[did]
        result.append(
            GridItem(
                device_id=did,
                classification=CLASS_CLOUD_ONLY,
                name=c["name"] or f"云端设备 {did[-6:]}",
                area_name=c["area"],
                module_code=c["code"],
                modules=c["modules"],
                engine="cloud",
            )
        )

    _LOGGER.debug(
        "网格映射完成：both=%d lan_only=%d cloud_only=%d",
        len(cloud_ids & lan_ids),
        len(lan_ids - cloud_ids),
        len(cloud_ids - lan_ids),
    )
    return result


def classify_counts(items: Iterable[GridItem]) -> dict[str, int]:
    counts = {c: 0 for c in VALID_CLASSES}
    for item in items:
        if item.classification in counts:
            counts[item.classification] += 1
    return counts


def item_options(items: Iterable[GridItem]) -> list[dict[str, str]]:
    """转成 HA SelectSelector 选项（value=unique_id, label=可读标签）。"""
    return [{"value": i.unique_id, "label": i.label} for i in items]
