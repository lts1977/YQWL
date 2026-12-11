"""盈趣物联 —— 单一集成双引擎（含 switch / scene 实体平台）。

装载顺序（设计文档 3.3）：
  1. 先读本地元数据缓存 → 立即建实体（LAN 可用）
  2. 再尝试云端登录
     ├─ 成功 → 刷新缓存 + 启动 CloudEngine
     └─ 失败 → 只提示 reauth，不阻断 LAN 引擎
"""
from __future__ import annotations

import asyncio
import logging
import time

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, callback as ha_callback
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.dispatcher import (
    async_dispatcher_connect,
    async_dispatcher_send,
)

from .api import IntreApi, IntreAuthError
from .const import (
    CONF_CELLPHONE,
    CONF_DEVICE_ID,
    CONF_ENABLE_LAN,
    CONF_ENABLE_LAN_CONTROL,
    CONF_ENABLE_LAN_FALLBACK,
    CONF_ENABLE_LAN_SESSION_REUSE,
    CONF_HOME_ID,
    CONF_LAN_HOST,
    CONF_LAN_PORT,
    CONF_LAN_SESSION_IDLE_TTL,
    CONF_MODULES,
    CONF_SCENES,
    CONF_USER_LOGIN_TOKEN,
    DEFAULT_ENABLE_LAN,
    DEFAULT_ENABLE_LAN_CONTROL,
    DEFAULT_ENABLE_LAN_FALLBACK,
    DEFAULT_ENABLE_LAN_SESSION_REUSE,
    DEFAULT_LAN_PORT,
    DEFAULT_LAN_SESSION_IDLE_TTL,
    DEFAULT_TOKEN_REFRESH_INTERVAL,
    DOMAIN,
    FALLBACK_LAN_HOST,
    LAN_REPORT_HOSTS,
)
from .const import (
    CONF_ENABLE_MQTT,
    CONF_HOME_ID,
    CONF_USER_ID,
    DEFAULT_ENABLE_MQTT,
    DOWN_PROPERTY_UPDATE,
)
from .engine import CloudFallback, DualEngine
from .lan_transport import LanTransport
from .mqtt import SIGNAL_TOPIC, IntreMqtt, is_signal
from .scene_map import SceneExecutor
from .state_bridge import StateBridge
from .storage import (
    async_load_metadata,
    async_load_motion_devices,
    async_save_metadata,
    async_save_motion_devices,
)

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [
    Platform.SWITCH,
    Platform.SCENE,
    Platform.LIGHT,
    Platform.MEDIA_PLAYER,
    Platform.COVER,
    Platform.CLIMATE,
    Platform.SENSOR,
    Platform.BINARY_SENSOR,
    Platform.SELECT,
    Platform.EVENT,
]


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """装载配置项：先缓存建实体，后云端登录。"""
    # ---- 步骤 1：先读缓存（不依赖网络）----
    cached = await async_load_metadata(hass)
    _LOGGER.info(
        "盈趣物联装载：本地缓存 %d 模块 / %d 场景",
        len(cached.get("modules") or {}),
        len(cached.get("scenes") or {}),
    )

    # ---- 步骤 2：建 API（带 token 自愈所需的凭据）----
    api = IntreApi(
        async_get_clientsession(hass),
        device_id=entry.data.get(CONF_DEVICE_ID),
        cellphone=entry.data.get(CONF_CELLPHONE, ""),
        user_login_token=entry.data.get(CONF_USER_LOGIN_TOKEN, ""),
        reauth_hook=lambda fresh, device_id: _async_persist_token(
            hass, entry, fresh, device_id
        ),
    )

    # ---- 步骤 3：建双引擎与状态桥（全部基于缓存，不依赖云端）----
    options = entry.options or {}
    data = entry.data or {}

    def _opt(name: str, default):
        return options.get(name, data.get(name, default))

    enable_lan = bool(_opt(CONF_ENABLE_LAN, DEFAULT_ENABLE_LAN))
    lan_host = str(_opt(CONF_LAN_HOST, "") or FALLBACK_LAN_HOST)
    lan_port = int(_opt(CONF_LAN_PORT, DEFAULT_LAN_PORT))
    reuse = bool(
        _opt(CONF_ENABLE_LAN_SESSION_REUSE, DEFAULT_ENABLE_LAN_SESSION_REUSE)
    )
    lan = None
    if enable_lan:
        lan = LanTransport(
            lan_host,
            lan_port,
            session_reuse=reuse,
            session_idle_ttl=float(
                _opt(CONF_LAN_SESSION_IDLE_TTL, DEFAULT_LAN_SESSION_IDLE_TTL)
            ),
        )
        _LOGGER.info("盈趣物联 LAN 通道就绪: %s:%s（会话复用=%s）", lan_host, lan_port, reuse)

    enable_mqtt = bool(_opt(CONF_ENABLE_MQTT, DEFAULT_ENABLE_MQTT))
    enable_fallback = bool(
        _opt(CONF_ENABLE_LAN_FALLBACK, DEFAULT_ENABLE_LAN_FALLBACK)
    )
    fallback = CloudFallback(None)
    engine = DualEngine(
        lan,
        fallback,
        {
            CONF_ENABLE_LAN_CONTROL: bool(
                _opt(CONF_ENABLE_LAN_CONTROL, DEFAULT_ENABLE_LAN_CONTROL)
            ),
            # 仅当 MQTT 启用且登录后注入 setter 才真正具备回退能力；
            # 登录失败/未启用时 setter=None，LAN 失败照旧报错，不伪装回退。
            CONF_ENABLE_LAN_FALLBACK: enable_fallback and enable_mqtt,
        },
    )
    bridge = StateBridge()
    # p13：从缓存恢复已知人体设备（重载后实体不消失）
    for _did, _mk in await async_load_motion_devices(hass):
        bridge.seed_motion_device(_did, _mk)
    modules_meta = cached.get("modules") or {}
    scenes_meta = cached.get("scenes") or {}

    # 设备名从盈趣同步：deviceId → APP 设备卡片标题（设备级名）。
    # 数据源：/app/v1/home/device/detail 的 deviceDetail.deviceName
    # （实证：如「盈趣智能屏Mini(HomeKit版)」「玄关」「次卧」「品酒区调光控制器2」）。
    # 优先级：①缓存 device_names（设备级，最准）→ ②module 名（旧 p9 兜底）。
    cached_device_names: dict[str, str] = {
        str(k): str(v) for k, v in (cached.get("device_names") or {}).items() if v
    }
    device_names: dict[str, str] = dict(cached_device_names)
    # 兜底：缓存未覆盖的设备，取第一个 module 名（保持 p9 行为，不出现空名）
    for raw in data.get(CONF_MODULES) or []:
        did = str(raw.get("device_id") or "")
        if not did or did in device_names:
            continue
        name = str(raw.get("module_name") or "")
        if not name:
            mk = str(raw.get("module_key") or "")
            name = str((modules_meta.get(f"{did}|{mk}") or {}).get("name") or "")
        if name:
            device_names[did] = name
    for key, meta in modules_meta.items():
        did, _, _ = str(key).partition("|")
        if did and did not in device_names:
            name = str(meta.get("name") or "")
            if name:
                device_names[did] = name

    # 用云端缓存的属性值做状态种子，实体创建即有初值。
    for key, meta in modules_meta.items():
        device_id, _, module_key = str(key).partition("|")
        if not device_id or not module_key:
            continue
        for prop in meta.get("property_list") or []:
            prop_key = str(prop.get("propertyKey") or "")
            value = prop.get("propertyValue")
            if prop_key and value is not None:
                bridge.set(device_id, module_key, prop_key, value, source="cache")

    scene_executor = SceneExecutor(
        lan.async_execute_scene if lan is not None else None,
        None,
        fallback=False,
    )

    # 从 ConfigEntry 勾选列表生成实体清单；缓存提供名称/类型/属性。
    # 按能力分流，确保同一模块只落一个平台，不重复建实体。
    # 顺序很关键：窗帘/空调都带 onOff，必须先于 switch 判定。
    #   - 窗帘(positionPercentage/tiltAngle) → cover
    #   - 空调(ACMode + settingTemperature)  → climate
    #   - 含 musicPlayState                  → media_player
    #   - 含调光属性(colorTemp/rgb/brightness) → light
    #   - 仅 onOff(switch/outlet)            → switch
    switch_entities: list[dict] = []
    light_entities: list[dict] = []
    media_entities: list[dict] = []
    cover_entities: list[dict] = []
    climate_entities: list[dict] = []
    sensor_entities: list[dict] = []
    binary_entities: list[dict] = []
    select_entities: list[dict] = []
    DIM_KEYS = {"brightness", "colorTemperature", "rgb"}
    COVER_KEYS = {"positionPercentage", "tiltAngle"}
    # 现场实证 module_code：liftCurtain_1 / positionPercentageLiftCurtain / draperyCurtain
    COVER_CODES = ("liftCurtain", "draperyCurtain", "positionPercentageLiftCurtain")
    CLIMATE_KEYS = {"ACMode", "settingTemperature"}
    # 传感器类 module_code（现场实证：environmentDetect×14 / motionDetect×22 / ezvizCamera×1）
    SENSOR_CODES = ("environmentDetect",)
    BINARY_CODES = ("motionDetect", "doorContactDetect", "fallDetect", "ezvizCamera")
    SELECT_CODES = ("ezvizCamera",)
    # 注意：不能用 startswith("airConditioner")，否则 airConditionerStateLess
    # （仅 onOff + 红外 keyCode，无模式/温度）会被误建成 climate 空壳实体。
    CLIMATE_CODES = ("airConditioner",)
    CLIMATE_EXCLUDE_CODES = ("airConditionerStateLess",)
    for raw in data.get(CONF_MODULES) or []:
        device_id = str(raw.get("device_id") or "")
        module_key = str(raw.get("module_key") or "")
        if not device_id or not module_key:
            continue
        meta = modules_meta.get(f"{device_id}|{module_key}", {})
        prop_keys = {str(p.get("propertyKey")) for p in meta.get("property_list") or []}
        code = str(meta.get("module_code") or "")
        # 设备名从盈趣同步：写入 meta 副本（不污染缓存原字典），entity.py 读取
        # 它作 DeviceInfo.name。deviceId / unique_id 均不变，仅显示名变化。
        entity_meta = dict(meta)
        entity_meta["_device_name"] = device_names.get(device_id) or f"盈趣 {device_id[-6:]}"
        item = {
            "device_id": device_id,
            "module_key": module_key,
            "name": meta.get("name") or raw.get("module_name") or module_key,
            "meta": entity_meta,
        }
        # 传感器/摄像头：先收集（与主平台不互斥，deviceId 可共用）
        if code.startswith(SENSOR_CODES):
            sensor_entities.append(item)
        if code.startswith(BINARY_CODES):
            binary_entities.append(item)
        if code.startswith(SELECT_CODES) and "fillLightMode" in prop_keys:
            select_entities.append(item)
        # 附加传感器：插座电量 / 空调环境温度（主实体已由其它平台承载）
        if code.startswith(("outlet",)) and "electricityConsumption" in prop_keys:
            sensor_entities.append(item)
        if code.startswith(CLIMATE_CODES) and "environmentTemperature" in prop_keys:
            sensor_entities.append(item)

        # 窗帘优先：按 module_code 或属性名双重判定，兼容模块名带 _1/_2 后缀
        if code.startswith(COVER_CODES) or (prop_keys & COVER_KEYS and "onOff" not in prop_keys):
            cover_entities.append(item)
            continue
        # 空调：code 命中 或 同时具备 ACMode + settingTemperature（排除无状态红外空调）
        if (
            code.startswith(CLIMATE_CODES)
            and not code.startswith(CLIMATE_EXCLUDE_CODES)
        ) or CLIMATE_KEYS.issubset(prop_keys):
            climate_entities.append(item)
            continue
        if "musicPlayState" in prop_keys:
            media_entities.append(item)
            continue
        if prop_keys & DIM_KEYS:
            light_entities.append(item)
            continue
        # 现场 module_code 常带序号后缀（switch_1/switch_2/outlet_1），
        # 必须按首段匹配，否则几十个带后缀开关会被漏掉。
        code_head = code.split("_")[0]
        if "onOff" in prop_keys and code_head in {"switch", "outlet"}:
            switch_entities.append(item)

    scene_entities: list[dict] = []
    for raw in data.get(CONF_SCENES) or []:
        scene_id = str(raw.get("scene_id") or "")
        if not scene_id:
            continue
        meta = scenes_meta.get(scene_id, {})
        scene_entities.append(
            {
                "scene_id": scene_id,
                "name": meta.get("name") or raw.get("scene_name") or f"盈趣场景 {scene_id[-6:]}",
            }
        )

    runtime = {
        "api": api,
        "cached": cached,
        "cloud_ok": False,
        "hb_task": None,
        "mqtt": None,
        "unsub_mqtt": None,
        "enable_mqtt": enable_mqtt,
        "report_stop": None,
        "report_task": None,
        "report_tasks": [],
        "report_transports": [],
        "lan": lan,
        "engine": engine,
        "state_bridge": bridge,
        "device_names": device_names,
        "scene_executor": scene_executor,
        "switch_entities": switch_entities,
        "light_entities": light_entities,
        "media_entities": media_entities,
        "cover_entities": cover_entities,
        "climate_entities": climate_entities,
        "sensor_entities": sensor_entities,
        "binary_entities": binary_entities,
        "select_entities": select_entities,
        "scene_entities": scene_entities,
    }
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = runtime
    entry.runtime_data = runtime
    _LOGGER.info(
        "盈趣物联实体清单：%d switch / %d light / %d media / %d cover / %d climate "
        "/ %d sensor / %d binary / %d select / %d scene",
        len(switch_entities),
        len(light_entities),
        len(media_entities),
        len(cover_entities),
        len(climate_entities),
        len(sensor_entities),
        len(binary_entities),
        len(select_entities),
        len(scene_entities),
    )

    # ---- 步骤 4：先转发平台建实体，再尝试云端登录（失败不阻断）----
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))

    # ---- 步骤 4.2：把盈趣设备级名（APP 卡片标题）写回 HA 设备注册表 ----
    # 必须在平台转发之后：设备是转发时才创建的。DeviceInfo.name 只在首次
    # 创建时生效，重载不会覆盖已有设备名，因此显式更新。
    # 保护用户自定义名：name_by_user 非空表示用户在 UI 手动改过，绝不覆盖。
    # 其余情况（占位名 / 旧 p9 写的 module 名 / 空名）统一同步为设备级名。
    try:
        dev_reg = dr.async_get(hass)
        renamed = 0
        for device_id, name in device_names.items():
            existing = dev_reg.async_get_device(identifiers={(DOMAIN, device_id)})
            if existing is None:
                continue
            if getattr(existing, "name_by_user", None):
                continue  # 用户手动改名：保留
            old_name = existing.name or ""
            if old_name != name:
                dev_reg.async_update_device(existing.id, name=name)
                renamed += 1
        if renamed:
            _LOGGER.info("盈趣物联设备名同步：已更新 %d 个设备名（设备级名）", renamed)
    except Exception as err:  # noqa: BLE001 - 设备名更新失败不影响功能
        _LOGGER.debug("设备名同步失败（不影响实体）: %s", err)

    # ---- 步骤 4.5：启动 LAN report 长会话监听（与云端无关，失败只记日志）----
    # p13：人体传感器走 event 帧且挂在 .120，常规设备在 .111；
    # 同时对多台网关开独立监听会话，避免漏掉跨网关事件。
    if enable_lan:
        stop = asyncio.Event()
        runtime["report_stop"] = stop

        @ha_callback
        def _on_report(obj: dict) -> None:
            msg_type = str(obj.get("msgType") or "")
            if "report-device-event" in msg_type:
                _evt_count, devices = bridge.apply_lan_event(obj)
                if devices:
                    # apply_lan_event 返回设备Id 集合；转成 (did, moduleKey) 元组
                    # 供 binary_sensor 动态建实体（模块固定 motionDetect）。
                    pairs = {
                        (d, m) for d, m in bridge.motion_devices() if d in devices
                    }
                    # 通知 binary_sensor 平台为新人体验证设备动态建实体
                    async_dispatcher_send(
                        hass, f"{DOMAIN}_motion_discovered", entry.entry_id, pairs
                    )
                    # p14：每次 motionAlarm 都发触发信号，event 平台逐条记活动
                    _ts_ms = int(time.time() * 1000)
                    for _d, _m in pairs:
                        async_dispatcher_send(
                            hass, f"{DOMAIN}_motion_triggered",
                            entry.entry_id, _d, _m, _ts_ms,
                        )
                    # 持久化到缓存（重载后实体不消失）
                    known = set(bridge.motion_devices())
                    hass.async_create_task(async_save_motion_devices(hass, known))
                async_dispatcher_send(hass, f"{DOMAIN}_state_changed", entry.entry_id)
                return
            changed = bridge.apply_lan_report(obj)
            # p15：24G 毫米波走 property 帧上报真实 motionDetect.motionState。
            # 为这类设备动态建实体 + 记有人经过活动（与红外 event 型统一处理）。
            ms_updates = bridge.motion_state_updates(obj)
            if ms_updates:
                pairs: set[tuple[str, str]] = set()
                ts_ms = int(time.time() * 1000)
                for d, m, val in ms_updates:
                    bridge.seed_motion_device(d, m)
                    pairs.add((d, m))
                    if str(val) == "1":
                        # p17：24G 实测为脉冲（1→0 同一秒），登记触发时间
                        # 以走 60s 保持窗口，避免有人闪一下立刻回无人。
                        bridge.note_motion_pulse(d, m)
                        async_dispatcher_send(
                            hass, f"{DOMAIN}_motion_triggered",
                            entry.entry_id, d, m, ts_ms,
                        )
                if pairs:
                    async_dispatcher_send(
                        hass, f"{DOMAIN}_motion_discovered", entry.entry_id, pairs
                    )
                    hass.async_create_task(async_save_motion_devices(
                        hass, set(bridge.motion_devices())
                    ))
            if changed:
                async_dispatcher_send(hass, f"{DOMAIN}_state_changed", entry.entry_id)

        # 主 lan_host 与多网关列表去重合并
        report_hosts: list[str] = []
        for h in [lan_host, *LAN_REPORT_HOSTS]:
            if h and h not in report_hosts:
                report_hosts.append(h)
        tasks: list[asyncio.Task] = []
        transports: list[LanTransport] = []
        for host in report_hosts:
            host_lan = lan if host == lan_host and lan is not None else LanTransport(
                host, lan_port, session_reuse=reuse
            )
            transports.append(host_lan)
            tasks.append(asyncio.create_task(
                host_lan.async_monitor_reports(_on_report, stop)
            ))
        runtime["report_tasks"] = tasks
        runtime["report_transports"] = transports
        _LOGGER.info("盈趣物联 LAN report 监听已启动（%d 路：%s）",
                     len(report_hosts), ", ".join(report_hosts))

    try:
        await api.client_verify()
        auth = await api.authenticate(
            entry.data[CONF_CELLPHONE],
            user_login_token=entry.data.get(CONF_USER_LOGIN_TOKEN),
        )
        runtime["cloud_ok"] = True
        # 轮转凭据落盘
        fresh = str(auth.get("userLoginToken") or "")
        if fresh and fresh != entry.data.get(CONF_USER_LOGIN_TOKEN):
            hass.config_entries.async_update_entry(
                entry,
                data={**entry.data, CONF_USER_LOGIN_TOKEN: fresh},
            )
        await _async_refresh_metadata_cache(hass, entry, api, cached)
        # 云端 MQTT：下行状态 + LAN 失败回退通道（失败不影响 LAN 引擎）
        if enable_mqtt:
            try:
                await _async_setup_mqtt(hass, entry, api, runtime, auth)
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("MQTT 装配失败（LAN 仍可用）: %s", err)
        # token 保活心跳（3.4 P2）
        runtime["hb_task"] = asyncio.create_task(_token_heartbeat(hass, entry, api))
        _LOGGER.info("盈趣物联：CloudEngine 已就绪")
    except IntreAuthError as err:
        # 永久凭据失效：提示 reauth，但 LAN 引擎仍可用（缓存维持实体）
        _LOGGER.warning("云端凭据失效（LAN 仍可用）: %s", err)
        entry.async_start_reauth(hass)
    except Exception as err:  # noqa: BLE001 - 网络抖动不阻断 LAN
        _LOGGER.warning("云端暂不可用（LAN 仍可用）: %s", err)
    return True


async def _async_setup_mqtt(
    hass: HomeAssistant,
    entry: ConfigEntry,
    api: IntreApi,
    runtime: dict,
    auth: dict,
) -> None:
    """登录成功后装配 MQTT：下行喂 StateBridge，并把 setter 注入 CloudFallback。"""
    home_id = str(entry.data.get(CONF_HOME_ID, ""))
    if not home_id:
        _LOGGER.debug("未配置 home_id，跳过 MQTT 装配")
        return
    mqtt = IntreMqtt(
        hass,
        home_id=home_id,
        user_id=str(auth.get("userId") or entry.data.get(CONF_USER_ID, "")),
        host=str(auth.get("mqttHost") or auth.get("mqttDomainName") or ""),
        port=int(auth.get("mqttPort") or 8883),
        username=str(auth.get("mqttUserName") or ""),
        password=str(auth.get("mqttPassword") or ""),
        client_id=str(auth.get("mqttClientId") or ""),
        get_token=lambda: api.token,
    )
    if not mqtt._host:
        _LOGGER.debug("鉴权未返回 MQTT 地址，跳过 MQTT 装配")
        return

    @ha_callback
    def _on_message(message: dict) -> None:
        _handle_mqtt_message(hass, entry, runtime, message)

    runtime["unsub_mqtt"] = async_dispatcher_connect(hass, SIGNAL_TOPIC, _on_message)
    await mqtt.async_start()
    runtime["mqtt"] = mqtt
    # 注入结构化回退：LAN 失败时 DualEngine 走 mqtt.async_set_property
    engine: DualEngine = runtime["engine"]
    engine.cloud._setter = mqtt
    _LOGGER.info("盈趣物联 MQTT 就绪：下行状态 + LAN 失败回退已启用")


@ha_callback
def _handle_mqtt_message(
    hass: HomeAssistant, entry: ConfigEntry, runtime: dict, message: dict
) -> None:
    """处理 MQTT 下行：property/update 喂 StateBridge 并通知实体刷新。"""
    topic = str(message.get("topic") or "")
    payload = message.get("payload") or {}
    bridge: StateBridge = runtime.get("state_bridge")
    if bridge is None or not is_signal(topic, DOWN_PROPERTY_UPDATE):
        return
    changed = bridge.apply_mqtt(payload)
    if changed:
        async_dispatcher_send(hass, f"{DOMAIN}_state_changed", entry.entry_id)


async def _async_refresh_metadata_cache(
    hass: HomeAssistant, entry: ConfigEntry, api: IntreApi, cached: dict
) -> None:
    """登录成功后异步刷新元数据缓存；失败保留旧缓存。"""
    try:
        home_id = entry.data[CONF_HOME_ID]
        floors = await api.get_floor_area(home_id)
        modules_meta: dict = {}
        for floor in floors:
            for area in floor.get("floorAreaList") or []:
                data = await api.get_area_members(home_id, str(area.get("areaId")))
                for group in data.get("deviceModuleGroupList") or []:
                    for raw in group.get("deviceModuleList") or []:
                        key = f"{raw.get('deviceId', '')}|{raw.get('moduleKey', '')}"
                        modules_meta[key] = {
                            "module_code": str(raw.get("moduleCode") or ""),
                            "module_id": str(raw.get("moduleId") or ""),
                            "name": str(raw.get("moduleName") or ""),
                            "floor_name": str(floor.get("floorName") or ""),
                            "area_name": str(raw.get("areaName") or ""),
                            "property_list": raw.get("propertyList") or [],
                            "service_list": [
                                {"serviceKey": str(s.get("serviceKey") or "")}
                                for s in (raw.get("serviceList") or [])
                                if isinstance(s, dict)
                            ],
                        }
        scenes = await api.get_home_scenes(home_id)
        scenes_meta = {
            str(s.get("sceneId")): {
                "name": str(s.get("sceneName") or ""),
                "area_name": str(s.get("areaName") or ""),
            }
            for s in scenes
        }
        # 设备级名称（APP 设备卡片标题）：deviceDetail.deviceName。
        # 按本次刷新到的 deviceId 拉取，供实体分组名使用。
        # 以旧缓存为底：拉取失败时保留已有设备名，避免空结果覆盖
        cached_names: dict[str, str] = {
            str(k): str(v) for k, v in (cached.get("device_names") or {}).items() if v
        }
        device_names: dict[str, str] = dict(cached_names)
        try:
            # modules_meta 的 key 形如 "deviceId|moduleKey"，从中提取全部 deviceId
            dev_ids = list(dict.fromkeys(
                str(key).partition("|")[0]
                for key in modules_meta
                if str(key).partition("|")[0]
            ))
            fresh_names = await api.get_device_names(home_id, dev_ids)
            if fresh_names:
                device_names.update(fresh_names)
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("设备名刷新失败，保留旧值: %s", err)
        if modules_meta or scenes_meta or device_names:
            await async_save_metadata(hass, modules_meta, scenes_meta, device_names)
    except Exception as err:  # noqa: BLE001 - 刷新失败保留旧缓存
        _LOGGER.debug("元数据刷新失败，保留旧缓存: %s", err)


async def _async_persist_token(
    hass: HomeAssistant, entry: ConfigEntry, fresh: str, device_id: str
) -> None:
    """token 自愈成功后回写新凭据。"""
    hass.config_entries.async_update_entry(
        entry,
        data={
            **entry.data,
            CONF_USER_LOGIN_TOKEN: fresh,
            CONF_DEVICE_ID: device_id,
        },
    )


async def _token_heartbeat(hass: HomeAssistant, entry: ConfigEntry, api: IntreApi) -> None:
    """token 保活（3.4 P2）：间隔可配，失败立即重试一次。"""
    interval = float(
        entry.options.get("token_refresh_interval", DEFAULT_TOKEN_REFRESH_INTERVAL)
    )
    if interval <= 0:
        return
    while True:
        try:
            await asyncio.sleep(interval * 3600)
        except asyncio.CancelledError:
            raise
        for attempt in range(2):  # 失败重试一次
            try:
                await api.client_verify()
                auth = await api.authenticate(
                    entry.data[CONF_CELLPHONE],
                    user_login_token=entry.data.get(CONF_USER_LOGIN_TOKEN),
                    _no_heal=True,
                )
                fresh = str(auth.get("userLoginToken") or "")
                if fresh:
                    hass.config_entries.async_update_entry(
                        entry,
                        data={**entry.data, CONF_USER_LOGIN_TOKEN: fresh},
                    )
                _LOGGER.debug("token 心跳刷新成功")
                break
            except asyncio.CancelledError:
                raise
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("token 心跳失败（第 %d 次）: %s", attempt + 1, err)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    runtime = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    if runtime is not None:
        task = runtime.get("hb_task")
        if task is not None:
            task.cancel()
        report_stop = runtime.get("report_stop")
        if report_stop is not None:
            report_stop.set()
        report_task = runtime.get("report_task")
        if report_task is not None:
            report_task.cancel()
            runtime["report_task"] = None
        # p13：多网关多任务
        for task in runtime.get("report_tasks") or []:
            task.cancel()
        runtime["report_tasks"] = []
        for t in runtime.get("report_transports") or []:
            try:
                await t.async_close()
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("关闭 report 会话失败: %s", err)
        runtime["report_transports"] = []
        unsub = runtime.get("unsub_mqtt")
        if unsub is not None:
            unsub()
            runtime["unsub_mqtt"] = None
        mqtt = runtime.get("mqtt")
        if mqtt is not None:
            await mqtt.async_stop()
            runtime["mqtt"] = None
        lan = runtime.get("lan")
        if lan is not None:
            try:
                await lan.async_close()
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("关闭 yingqu LAN 会话失败: %s", err)
    unload_ok = True
    if PLATFORMS:
        unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    hass.data.get(DOMAIN, {}).pop(entry.entry_id, None)
    return unload_ok


async def _async_update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)
