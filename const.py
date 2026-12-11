"""盈趣物联 —— 单一集成双引擎常量。

domain 由 intretech 迁移为 yingqu；云端协议常量逆向自 flutter_mars v5.4.20，
LAN 协议常量来自 LAN协议规格.md。
"""
from __future__ import annotations

DOMAIN = "yingqu"
MANUFACTURER = "盈趣 IntreTech"
TARGET_HA_VERSION = "2026.10.2"

# ---------------------------------------------------------------- 云端
BASE_URL = "https://mars.intreplus.com"
APP_KEY = "17EBF9D7fc68b96af943"
APP_SECURITY = (
    "97bfa4604daf11f0ab26011062aff54fef4a54641d064b47a1c05ab443ce4fcc"
    "1F04DAFAB5446E9085A4C6B08C62D70001978C6E967C71F186700BE49765E5E6"
)
APP_OS_TYPE = 1
APP_VERSION_CODE = 998
APP_VERSION_NAME = "5.4.20"
HMAC_KEY = "intre-prod"
DEVICE_MODEL = "23127PN0CC"
DEVICE_SDK = "12"
USER_AGENT = "Dart/3.9 (dart:io)"

EP_CLIENT_VERIFY = "/app/v1/client/verify"
EP_AUTHENTICATE = "/app/v1/user/authenticate"
EP_SMS_SEND = "/app/v1/user/sms-code/send"
EP_USER_INFO = "/app/v1/user/user-info/get"
EP_HOME_LIST = "/app/v1/home/list/get"
EP_FLOOR_AREA_LIST = "/app/v1/home/floor-area/list"
EP_AREA_MEMBER_LIST = "/app/v1/home/floor-area/member/list"
EP_FAVORITE_DEVICE = "/app/v1/home/favorite-device-module/list"
# 设备详情：返回 deviceDetail.deviceName（APP 设备卡片标题，设备级名称）
EP_DEVICE_DETAIL = "/app/v1/home/device/detail"
EP_SCENE_LIST = "/app/v1/scene/list"
EP_SCENE_EXECUTE_HTTP = "/app/v1/scene/execute"

AUTH_PASSWORD = 2
AUTH_SMS = 2
AUTH_TOKEN = 3

# ---------------------------------------------------------------- MQTT
TOPIC_STATE_GET = "home/{home_id}/up/device/state/get"
TOPIC_PROPERTY_SET = "home/{home_id}/up/device/property/set"
TOPIC_SCENE_EXECUTE = "home/{home_id}/up/scene/execute"
TOPIC_SERVICE_CALL = "home/{home_id}/up/device/service/call"
TOPIC_ONLINE_GET = "home/{home_id}/up/device/online/get"
TOPIC_HOME_DOWN = "home/{home_id}/down/#"
TOPIC_USER_DOWN = "user/{user_id}/down/#"
DOWN_PROPERTY_UPDATE = "/down/device/property/update"
DOWN_ONLINE_UPDATE = "/down/device/online/update"
DOWN_DEVICE_LIST_RELOAD = "/down/device-list/reload"
DOWN_FLOOR_AREA_RELOAD = "/down/floor-area-list/reload"

# ---------------------------------------------------------------- LAN
DEFAULT_LAN_DISCOVERY_ADDR = "239.1.1.1"
DEFAULT_LAN_DISCOVERY_PORT = 9999
DEFAULT_LAN_DISCOVERY_MSG = bytes.fromhex(
    "0090a5aa74b4511b1027000000"
    "c0441375b4511b"
)
DEFAULT_LAN_PORT = 5015
DEFAULT_LAN_TIMEOUT = 5.0

# ---------------------------------------------------------------- 配置项
CONF_CELLPHONE = "cellphone"
CONF_DEVICE_ID = "device_id"
CONF_USER_LOGIN_TOKEN = "user_login_token"
CONF_PASSWORD = "password"
CONF_SMS_CODE = "sms_code"
CONF_SMS_ZONE = "sms_zone"
CONF_USER_ID = "user_id"
CONF_NICKNAME = "nickname"
CONF_HOME_ID = "home_id"
CONF_HOME_NAME = "home_name"
CONF_MODULES = "modules"
CONF_SCENES = "scenes"
CONF_EXTRA_SENSORS = "extra_sensors"

CONF_ENABLE_MQTT = "enable_mqtt"
CONF_ENABLE_LAN = "enable_lan"
CONF_ENABLE_LAN_CONTROL = "enable_lan_control"
CONF_ENABLE_LAN_FALLBACK = "enable_lan_fallback"
CONF_ENABLE_LAN_SESSION_REUSE = "enable_lan_session_reuse"
CONF_LAN_HOST = "lan_host"
CONF_LAN_PORT = "lan_port"
CONF_LAN_SESSION_IDLE_TTL = "lan_session_idle_ttl"
CONF_TOKEN_REFRESH_INTERVAL = "token_refresh_interval"

DEFAULT_SCAN_INTERVAL = 300
MIN_SCAN_INTERVAL = 30
DEFAULT_ENABLE_MQTT = True
DEFAULT_EXTRA_SENSORS = False
DEFAULT_ENABLE_LAN = True
DEFAULT_ENABLE_LAN_CONTROL = True
DEFAULT_ENABLE_LAN_FALLBACK = True
DEFAULT_ENABLE_LAN_SESSION_REUSE = True
DEFAULT_LAN_HOST = ""
# 现场部署兜底：配置条目未写入 lan_host 时，使用已验证的次卧灯所属网关。
FALLBACK_LAN_HOST = "192.168.10.111"
# p13：report 主动上报需同时监听多台网关。现场实测人体传感器（motionAlarm）
# 挂在 .120，而灯/音乐等常规设备广播在 .111；两路都要监听才不漏事件。
# 去重后与主 lan_host 合并，避免对同一网关开两条连接。
LAN_REPORT_HOSTS = ("192.168.10.111", "192.168.10.120")
DEFAULT_LAN_SESSION_IDLE_TTL = 600
LAN_SESSION_MAX_FAILURES = 3
LAN_SESSION_FAILURE_WINDOW = 60.0

# token 保活（3.4）：默认 30 分钟，短于 session token 实际有效期
DEFAULT_TOKEN_REFRESH_INTERVAL = 0.5  # 小时
MIN_TOKEN_REFRESH_INTERVAL = 0.1

# 缓存文件
METADATA_CACHE_FILE = "yingqu_metadata.json"
SCENE_ALIAS_FILE = "yingqu_scene_aliases.json"
CAPABILITY_CACHE_FILE = "yingqu_capabilities.json"
