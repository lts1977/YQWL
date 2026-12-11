"""场景 LAN 执行与氛围场景映射（P5）。

23 个通用场景：HA scene_id 与网关 sceneId 一致，直接执行。
12 个氛围场景：HA 211399 前缀 → 网关 212525 前缀，按历史实测映射表转换。

映射来源：scene_id_mapping_candidate.json（雪花ID按创建序号对齐，已做无害执行验证）。
"""
from __future__ import annotations

import logging
from typing import Any, Awaitable, Callable

_LOGGER = logging.getLogger(__name__)

# HA 211399 前缀（氛围场景，云端创建）→ 网关 212525 前缀（本地场景）
AMBIENT_SCENE_MAP: dict[str, str] = {
    "2113990554566369280": "2125255551642050560",  # 次卧 梦幻黄昏
    "2113990556593377280": "2125255553319395328",  # 次卧 金秋
    "2113990558241820672": "2125255555081379840",  # 次卧 Singapore
    "2113990560320954368": "2125255556733935616",  # 次卧 十一月薄雾
    "2113990562065784832": "2125255558306422784",  # 次卧 乳白色
    "2113990564443955200": "2125255560328077312",  # 次卧 烛光
    "2113990566306226176": "2125255562115227648",  # 次卧 森林红蘑菇
    "2113990567825805312": "2125255563968733184",  # 次卧 壁炉
    "2113990569381810176": "2125255565604511744",  # 次卧 黄色
    "2113990571109945344": "2125255567173558272",  # 次卧 光芒
    "2113990572962586624": "2125255568884834304",  # 次卧 棱镜
    "2113990574595411968": "2125255570553790464",  # 次卧 海边夜色
}


def resolve_scene_id(ha_scene_id: str) -> tuple[str, bool]:
    """把 HA scene_id 解析为网关可执行的 sceneId。

    返回 (gateway_scene_id, was_mapped)。
    """
    sid = str(ha_scene_id).strip()
    mapped = AMBIENT_SCENE_MAP.get(sid)
    if mapped:
        return mapped, True
    # 通用场景 ID 直接执行
    return sid, False


class SceneExecutor:
    """场景执行：LAN 优先 + 云端回退，自动处理氛围映射。"""

    def __init__(
        self,
        lan_execute: Callable[[str], Awaitable[Any]] | None,
        cloud_execute: Callable[[str], Awaitable[Any]] | None,
        *,
        fallback: bool = True,
    ) -> None:
        self._lan_execute = lan_execute
        self._cloud_execute = cloud_execute
        self._fallback = fallback

    async def async_activate(self, ha_scene_id: str) -> str:
        """执行场景，返回 'lan' / 'cloud' 通道。"""
        gateway_id, mapped = resolve_scene_id(ha_scene_id)
        if mapped:
            _LOGGER.debug("氛围场景映射: %s → %s", ha_scene_id, gateway_id)

        if self._lan_execute is not None:
            try:
                await self._lan_execute(gateway_id)
                _LOGGER.debug("LAN 场景执行生效: scene=%s", gateway_id)
                return "lan"
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("LAN 场景失败: %s", err)
                if not self._fallback:
                    raise

        if self._fallback and self._cloud_execute is not None:
            # 云端执行用原始 HA scene_id（云端认识 211399 前缀）
            await self._cloud_execute(ha_scene_id)
            return "cloud"
        raise RuntimeError("场景执行不可用：LAN 失败且无云端回退")
