"""元数据本地缓存（设计文档 3.1/3.2）。

登录成功后把设备/场景元数据写入 .storage/yingqu_metadata.json；
reload 时先读缓存建实体，再异步刷云端 —— token 过期也不丢实体。
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from homeassistant.core import HomeAssistant

from .const import (
    CAPABILITY_CACHE_FILE,
    METADATA_CACHE_FILE,
    SCENE_ALIAS_FILE,
)

_LOGGER = logging.getLogger(__name__)


def _store_path(hass: HomeAssistant, filename: str) -> Path:
    return Path(hass.config.path(".storage", filename))


async def async_load_metadata(hass: HomeAssistant) -> dict[str, Any]:
    """读取元数据缓存；文件不存在/损坏返回空结构。"""
    path = _store_path(hass, METADATA_CACHE_FILE)
    if not path.exists():
        return _empty_metadata()
    try:
        import json

        data = json.loads(await hass.async_add_executor_job(path.read_text, "utf-8"))
        if not isinstance(data, dict):
            return _empty_metadata()
        data.setdefault("modules", {})
        data.setdefault("scenes", {})
        data.setdefault("device_names", {})
        return data
    except Exception as err:  # noqa: BLE001 - 缓存损坏不应阻断启动
        _LOGGER.warning("元数据缓存读取失败，将使用空缓存: %s", err)
        return _empty_metadata()


async def async_save_metadata(
    hass: HomeAssistant,
    modules: dict,
    scenes: dict,
    device_names: dict[str, str] | None = None,
) -> None:
    """写入元数据缓存（原子写：临时文件 + 替换）。"""
    import json
    import tempfile

    path = _store_path(hass, METADATA_CACHE_FILE)
    payload = {
        "captured_at": __import__("datetime").datetime.now().isoformat(timespec="seconds"),
        "modules": modules,
        "scenes": scenes,
        # 设备级名称（APP 设备卡片标题）；旧调用未传时保留空，不破坏兼容。
        "device_names": device_names or {},
    }
    text = json.dumps(payload, ensure_ascii=False, indent=2)

    def _write() -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix="yingqu_meta_")
        try:
            with __import__("os").fdopen(fd, "w", encoding="utf-8") as f:
                f.write(text)
            __import__("os").replace(tmp, path)
        except Exception:
            __import__("os").unlink(tmp, ignore_errors=True)
            raise

    await hass.async_add_executor_job(_write)
    _LOGGER.debug("元数据缓存已写入: %d 模块 / %d 场景", len(modules), len(scenes))


async def async_load_scene_aliases(hass: HomeAssistant) -> dict[str, str]:
    path = _store_path(hass, SCENE_ALIAS_FILE)
    if not path.exists():
        return {}
    try:
        import json

        data = json.loads(await hass.async_add_executor_job(path.read_text, "utf-8"))
        return {str(k): str(v) for k, v in data.items()} if isinstance(data, dict) else {}
    except Exception as err:  # noqa: BLE001
        _LOGGER.warning("场景别名读取失败: %s", err)
        return {}


async def async_save_scene_aliases(hass: HomeAssistant, aliases: dict[str, str]) -> None:
    import json

    path = _store_path(hass, SCENE_ALIAS_FILE)
    text = json.dumps(aliases, ensure_ascii=False, indent=2)
    await hass.async_add_executor_job(
        lambda: path.parent.mkdir(parents=True, exist_ok=True)
        or path.write_text(text, encoding="utf-8")
    )


async def async_load_capabilities(hass: HomeAssistant) -> dict[str, Any]:
    path = _store_path(hass, CAPABILITY_CACHE_FILE)
    if not path.exists():
        return {}
    try:
        import json

        data = json.loads(await hass.async_add_executor_job(path.read_text, "utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception as err:  # noqa: BLE001
        _LOGGER.warning("能力缓存读取失败: %s", err)
        return {}


async def async_save_capabilities(hass: HomeAssistant, capabilities: dict[str, Any]) -> None:
    import json

    path = _store_path(hass, CAPABILITY_CACHE_FILE)
    text = json.dumps(capabilities, ensure_ascii=False, indent=2)
    await hass.async_add_executor_job(
        lambda: path.parent.mkdir(parents=True, exist_ok=True)
        or path.write_text(text, encoding="utf-8")
    )


def _empty_metadata() -> dict[str, Any]:
    return {"captured_at": "", "modules": {}, "scenes": {}, "device_names": {}}


# ---------------------------------------------------------------- p13 人体设备持久化
async def async_load_motion_devices(hass: HomeAssistant) -> list[list[str]]:
    """读取 LAN event 已发现的人体设备 [[deviceId, moduleKey], ...]。"""
    caps = await async_load_capabilities(hass)
    devices = caps.get("motion_devices") or []
    if not isinstance(devices, list):
        return []
    out: list[list[str]] = []
    for item in devices:
        if isinstance(item, (list, tuple)) and len(item) >= 2:
            out.append([str(item[0]), str(item[1])])
    return out


async def async_save_motion_devices(
    hass: HomeAssistant, devices: set[tuple[str, str]] | list
) -> None:
    """持久化人体设备列表（重载后恢复实体）。"""
    caps = await async_load_capabilities(hass)
    if not isinstance(caps, dict):
        caps = {}
    caps["motion_devices"] = [[str(d), str(m)] for d, m in devices]
    await async_save_capabilities(hass, caps)
    _LOGGER.debug("人体设备缓存已写入: %d 个", len(caps["motion_devices"]))
