"""盈趣云端 REST 客户端（含请求层 token 自愈 —— 设计文档 3.4）。

签名严格照搬 flutter_mars：sign = HMAC-SHA1(intre-prod, token+msgId+timestamp+body)。

token 自愈要点：
- session token（client_verify 换）短效，免密凭据（authenticate 下发）长效。
- 业务请求遇 {401,4001,4002,4003} 时，自动 client_verify + 重登一次并重试原请求。
- asyncio.Lock 串行化重登，避免并发请求重复重登。
- 重登失败才抛 IntreAuthError（永久失效，走 reauth）；重登成功则上层无感。
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import time
import uuid
from typing import Any, Callable, Iterable

from aiohttp import ClientSession

from .const import (
    APP_KEY,
    APP_OS_TYPE,
    APP_SECURITY,
    APP_VERSION_CODE,
    APP_VERSION_NAME,
    AUTH_PASSWORD,
    AUTH_SMS,
    AUTH_TOKEN,
    BASE_URL,
    DEVICE_MODEL,
    DEVICE_SDK,
    EP_AREA_MEMBER_LIST,
    EP_AUTHENTICATE,
    EP_CLIENT_VERIFY,
    EP_DEVICE_DETAIL,
    EP_FAVORITE_DEVICE,
    EP_FLOOR_AREA_LIST,
    EP_HOME_LIST,
    EP_SCENE_LIST,
    EP_SMS_SEND,
    EP_USER_INFO,
    HMAC_KEY,
    USER_AGENT,
)

_LOGGER = logging.getLogger(__name__)

SUCCESS_CODE = 1
AUTH_CODES = {401, 4001, 4002, 4003}


class IntreApiError(Exception):
    def __init__(self, message: str, *, code: int | None = None) -> None:
        super().__init__(message)
        self.code = code


class IntreAuthError(IntreApiError):
    """永久凭据失效 —— 只有重登也失败才抛，触发 reauth。"""


class SessionTokenExpired(IntreApiError):
    """短效 session token 过期 —— 内部信号，触发自愈重登。"""


def _dump(payload: Any) -> str:
    return json.dumps(payload, separators=(",", ":"), ensure_ascii=False)


def _md5(text: str) -> str:
    return hashlib.md5(text.encode("utf-8")).hexdigest()


class IntreApi:
    """REST 客户端（aiohttp），带请求层 token 自愈。"""

    def __init__(
        self,
        session: ClientSession,
        device_id: str | None = None,
        *,
        cellphone: str = "",
        user_login_token: str = "",
        reauth_hook: Callable[[str, str], Any] | None = None,
    ) -> None:
        self._session = session
        self._device_id = device_id or str(uuid.uuid4())
        self.token: str = ""
        self.client_id: str = ""
        self.server_time: str = ""
        # 自愈所需：手机号 + 免密凭据 + 成功后回写新凭据的钩子
        self.cellphone = cellphone
        self.user_login_token = user_login_token
        self._reauth_hook = reauth_hook
        # 重登串行锁 + 代际：避免并发请求重复重登，且只重登一次
        self._reauth_lock = asyncio.Lock()
        self._token_age = 0.0
        self._last_reauth_mono = 0.0

    @property
    def device_id(self) -> str:
        return self._device_id

    def _sign(self, msg_id: str, timestamp: str, body: str) -> str:
        message = f"{self.token}{msg_id}{timestamp}{body}"
        return hmac.new(
            HMAC_KEY.encode("utf-8"), message.encode("utf-8"), hashlib.sha1
        ).hexdigest()

    async def _post_once(self, path: str, payload: Any) -> dict[str, Any]:
        """单次 POST + 解信封。auth code 抛 SessionTokenExpired。"""
        body = _dump(payload) if not isinstance(payload, str) else payload
        msg_id = str(uuid.uuid4())
        timestamp = str(int(time.time() * 1000))
        headers = {
            "timestamp": timestamp,
            "msgid": msg_id,
            "token": self.token,
            "privateserverid": "",
            "sign": self._sign(msg_id, timestamp, body),
            "user-agent": USER_AGENT,
            "content-type": "application/json",
        }
        resp = await self._session.post(
            BASE_URL + path, data=body.encode("utf-8"), headers=headers
        )
        resp.raise_for_status()
        text = await resp.text("utf-8")
        try:
            decoded = json.loads(text)
        except json.JSONDecodeError as err:
            raise IntreApiError(f"非 JSON 响应：{text[:120]}") from err
        if not isinstance(decoded, dict):
            raise IntreApiError("响应结构异常")
        code = decoded.get("code")
        if code == SUCCESS_CODE:
            return decoded.get("data")
        if isinstance(code, int) and code in AUTH_CODES:
            raise SessionTokenExpired(str(decoded.get("msg") or "会话过期"), code=code)
        raise IntreApiError(
            str(decoded.get("msg") or "请求失败"),
            code=code if isinstance(code, int) else None,
        )

    async def post(self, path: str, payload: Any) -> Any:
        """POST，遇短效 token 过期自动重登并重试一次。"""
        try:
            return await self._post_once(path, payload)
        except SessionTokenExpired:
            pass
        # 自愈：串行化重登
        await self._heal_session()
        # 用新 token 重试原请求一次
        return await self._post_once(path, payload)

    async def _heal_session(self) -> None:
        """重登一次。多个并发请求只重登一次（Lock + 代际判断）。"""
        async with self._reauth_lock:
            if time.monotonic() - self._last_reauth_mono < 1.0:
                # 刚刚已有请求重登过，直接复用新 token
                return
            if not self.cellphone or not self.user_login_token:
                raise IntreAuthError("缺少免密凭据，无法自动重登")
            try:
                await self.client_verify()
                auth = await self.authenticate(
                    self.cellphone,
                    user_login_token=self.user_login_token,
                    _no_heal=True,  # 避免递归回到 _heal_session
                )
            except IntreApiError as err:
                raise IntreAuthError(f"凭据已永久失效：{err}") from err
            fresh = str(auth.get("userLoginToken") or "")
            if fresh:
                self.user_login_token = fresh
                if self._reauth_hook is not None:
                    result = self._reauth_hook(fresh, self.device_id)
                    if asyncio.iscoroutine(result):
                        await result
            self._last_reauth_mono = time.monotonic()
            self._token_age = time.monotonic()
            _LOGGER.info("token 自愈成功：session token 与免密凭据已刷新（上层无感）")

    # ---------------------------------------------------------------- 认证

    async def client_verify(self) -> dict[str, Any]:
        data = await self._post_once(
            EP_CLIENT_VERIFY,
            {
                "appKey": APP_KEY,
                "appSecurity": APP_SECURITY,
                "appOsType": APP_OS_TYPE,
                "appVersionCode": APP_VERSION_CODE,
                "appVersionName": APP_VERSION_NAME,
                "deviceId": self._device_id,
                "deviceModel": DEVICE_MODEL,
                "deviceSdk": DEVICE_SDK,
            },
        )
        self.token = str(data.get("token") or "")
        self.client_id = str(data.get("clientId") or "")
        self.server_time = str(data.get("serverTime") or "")
        self._token_age = time.monotonic()
        if not self.token:
            raise IntreApiError("client/verify 未返回 token")
        return data

    async def send_sms_code(self, cellphone: str) -> None:
        await self.post(EP_SMS_SEND, {"cellphone": cellphone, "templateCode": None})

    async def authenticate(
        self,
        cellphone: str,
        *,
        password: str | None = None,
        sms_code: str | None = None,
        sms_zone: str = "86",
        user_login_token: str | None = None,
        _no_heal: bool = False,
    ) -> dict[str, Any]:
        """body 字段顺序与原 App 一致，参与签名不可调整。

        _no_heal: 仅供 _heal_session 内部调用，避免自愈递归。
        """
        if user_login_token:
            auth_type = AUTH_TOKEN
        elif password is not None:
            auth_type = AUTH_PASSWORD
        elif sms_code is not None:
            auth_type = AUTH_SMS
        else:
            raise ValueError("必须提供 password / sms_code / user_login_token 之一")
        body = {
            "authType": auth_type,
            "cellphone": cellphone,
            "email": None,
            "password": _md5(password) if password is not None else None,
            "userLoginToken": user_login_token,
            "smsPhone": cellphone if sms_code is not None else None,
            "smsZone": sms_zone if sms_code is not None else None,
            "smsCode": sms_code,
            "oauthType": None,
            "oauthOpenId": None,
            "oauthCode": None,
            "accessToken": None,
            "opToken": None,
            "operator": None,
        }
        if _no_heal:
            return await self._post_once(EP_AUTHENTICATE, body)
        return await self.post(EP_AUTHENTICATE, body)

    # ---------------------------------------------------------------- 业务

    async def get_user_info(self) -> dict[str, Any]:
        return await self.post(EP_USER_INFO, {})

    async def get_homes(self) -> list[dict[str, Any]]:
        data = await self.post(EP_HOME_LIST, {})
        return [dict(x) for x in _list(data, "homeList")]

    async def get_floor_area(self, home_id: str) -> list[dict[str, Any]]:
        data = await self.post(
            EP_FLOOR_AREA_LIST,
            {
                "homeId": home_id,
                "hideFlag": 0,
                "returnUndistributedSelect": None,
                "returnAreaAllSelect": None,
                "filterAreaId": None,
            },
        )
        return [dict(x) for x in _list(data, "floorList")]

    async def get_area_members(self, home_id: str, area_id: str) -> dict[str, Any]:
        data = await self.post(
            EP_AREA_MEMBER_LIST, {"areaId": area_id, "homeId": home_id, "hideFlag": 0}
        )
        return data if isinstance(data, dict) else {}

    async def get_device_detail(
        self, home_id: str, device_id: str
    ) -> dict[str, Any]:
        """设备详情：返回 deviceDetail，其中 deviceName 是 APP 设备卡片标题。"""
        data = await self.post(
            EP_DEVICE_DETAIL, {"homeId": home_id, "deviceId": device_id}
        )
        if not isinstance(data, dict):
            return {}
        detail = data.get("deviceDetail")
        return dict(detail) if isinstance(detail, dict) else {}

    async def get_device_names(
        self, home_id: str, device_ids: Iterable[str]
    ) -> dict[str, str]:
        """批量取 deviceId → deviceName（设备级名称）。单个失败不影响其它。"""
        result: dict[str, str] = {}
        for did in dict.fromkeys(str(x) for x in device_ids if x):
            try:
                detail = await self.get_device_detail(home_id, did)
                name = str(detail.get("deviceName") or "")
                if name:
                    result[did] = name
            except Exception as err:  # noqa: BLE001 - 单设备失败不影响整体
                _LOGGER.debug("设备名读取失败 %s: %s", did, err)
        return result

    async def get_home_scenes(self, home_id: str) -> list[dict[str, Any]]:
        """实测 /app/v1/home/scene/list 恒 500，改用 /app/v1/scene/list。"""
        data = await self.post(EP_SCENE_LIST, {"homeId": home_id, "hideFlag": 0})
        if not isinstance(data, dict):
            return []
        scenes: list[dict[str, Any]] = []
        for key in ("manualList", "autoList"):
            for item in data.get(key) or []:
                if isinstance(item, dict):
                    scenes.append(dict(item))
        return scenes

    async def get_favorite_modules(self, home_id: str) -> list[dict[str, Any]]:
        data = await self.post(EP_FAVORITE_DEVICE, {"homeId": home_id})
        out: list[dict[str, Any]] = []
        for group in _list(data, "deviceModuleGroupList"):
            out.extend(dict(x) for x in _list(group, "deviceModuleList"))
        return out

    async def proactive_refresh(self) -> None:
        """P3 主动续期：token 年龄超阈值时主动重登。预留接口，P1 不启用。"""
        if self.cellphone and self.user_login_token:
            await self._heal_session()


def _list(data: Any, key: str) -> list[Any]:
    return data.get(key) if isinstance(data, dict) and isinstance(data.get(key), list) else []
