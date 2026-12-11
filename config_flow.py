"""盈趣物联配置流（P0：登录 + 选家庭 + 勾选 + 元数据落盘）。

步骤：
1. user      —— 选择登录方式（密码 / 短信 / 免密令牌）
2. password / sms / token —— 登录
3. home      —— 云端拉家庭列表，选择
4. select    —— 拉设备/场景勾选
5. 提交      —— 写 ConfigEntry + 元数据缓存
reauth       —— 凭据永久失效时重登
"""
from __future__ import annotations

import logging
import uuid
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import ConfigFlow, ConfigFlowResult
from homeassistant.const import CONF_SCAN_INTERVAL
from homeassistant.helpers import selector
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import IntreApi, IntreApiError, IntreAuthError
from .const import (
    CONF_CELLPHONE,
    CONF_DEVICE_ID,
    CONF_ENABLE_LAN,
    CONF_HOME_ID,
    CONF_HOME_NAME,
    CONF_LAN_HOST,
    CONF_LAN_PORT,
    CONF_MODULES,
    CONF_PASSWORD,
    CONF_SCENES,
    CONF_SMS_CODE,
    CONF_USER_ID,
    CONF_USER_LOGIN_TOKEN,
    DEFAULT_ENABLE_LAN,
    DEFAULT_LAN_PORT,
    DOMAIN,
    MIN_SCAN_INTERVAL,
)
from .discovery import LanGateway, async_discover
from .grid_map import GridItem, build_grid, classify_counts, item_options
from .storage import async_save_metadata

_LOGGER = logging.getLogger(__name__)

METHOD_PASSWORD = "password"
METHOD_SMS = "sms"
METHOD_TOKEN = "token"


def _login_schema() -> vol.Schema:
    return vol.Schema(
        {
            vol.Required(CONF_CELLPHONE): str,
            vol.Required(CONF_PASSWORD): str,
        }
    )


def _sms_schema() -> vol.Schema:
    return vol.Schema({vol.Required(CONF_CELLPHONE): str})


def _code_schema() -> vol.Schema:
    return vol.Schema({vol.Required(CONF_SMS_CODE): str})


def _token_schema() -> vol.Schema:
    return vol.Schema(
        {
            vol.Required(CONF_CELLPHONE): str,
            vol.Required(CONF_USER_LOGIN_TOKEN): str,
        }
    )


class YingquConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1

    def __init__(self) -> None:
        super().__init__()
        self._method = METHOD_PASSWORD
        self._cellphone = ""
        self._device_id = str(uuid.uuid4()).replace("-", "")
        self._auth: dict[str, Any] = {}
        self._api_obj: IntreApi | None = None
        self._homes: list[dict[str, Any]] = []
        self._home_id = ""
        self._modules: list[dict[str, Any]] = []
        self._scenes: list[dict[str, Any]] = []
        self._reauth_entry = None
        # P3 网格映射状态
        self._gateways: list[LanGateway] = []
        self._grid_items: list[GridItem] = []
        self._grid_by_id: dict[str, GridItem] = {}
        self._selected_grid: set[str] = set()

    def _api(self) -> IntreApi:
        if self._api_obj is None:
            self._api_obj = IntreApi(
                async_get_clientsession(self.hass), device_id=self._device_id
            )
        return self._api_obj

    async def _do_login(self, **kwargs: Any) -> dict[str, Any]:
        api = self._api()
        await api.client_verify()
        auth = await api.authenticate(self._cellphone, **kwargs)
        # 登录凭据回填到 api，供后续请求 token 自愈使用
        api.cellphone = self._cellphone
        api.user_login_token = str(auth.get("userLoginToken") or "")
        self._device_id = api.device_id
        return auth

    # ---------------------------------------------------------------- step 1
    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            self._method = user_input["method"]
            if self._method == METHOD_PASSWORD:
                return await self.async_step_password()
            if self._method == METHOD_TOKEN:
                return await self.async_step_token()
            return await self.async_step_sms()
        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Required("method", default=METHOD_PASSWORD): (
                        selector.SelectSelector(
                            selector.SelectSelectorConfig(
                                options=[
                                    selector.SelectOptionDict(
                                        value=METHOD_PASSWORD, label="账号密码登录"
                                    ),
                                    selector.SelectOptionDict(
                                        value=METHOD_SMS, label="手机短信登录"
                                    ),
                                    selector.SelectOptionDict(
                                        value=METHOD_TOKEN, label="免密令牌登录"
                                    ),
                                ]
                            )
                        )
                    )
                }
            ),
        )

    # ---------------------------------------------------------------- step 2
    async def async_step_password(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            self._cellphone = user_input[CONF_CELLPHONE].strip()
            try:
                self._auth = await self._do_login(password=user_input[CONF_PASSWORD])
                return await self.async_step_home()
            except IntreAuthError:
                errors["base"] = "invalid_auth"
            except IntreApiError:
                errors["base"] = "cannot_connect"
            except Exception:  # noqa: BLE001
                _LOGGER.exception("登录异常")
                errors["base"] = "unknown"
        return self.async_show_form(
            step_id="password", data_schema=_login_schema(), errors=errors
        )

    async def async_step_sms(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is None:
            return self.async_show_form(step_id="sms", data_schema=_sms_schema())
        self._cellphone = user_input[CONF_CELLPHONE].strip()
        try:
            api = self._api()
            await api.client_verify()
            await api.send_sms_code(self._cellphone)
        except IntreApiError:
            errors["base"] = "sms_failed"
            return self.async_show_form(
                step_id="sms", data_schema=_sms_schema(), errors=errors
            )
        return await self.async_step_sms_code()

    async def async_step_sms_code(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                self._auth = await self._do_login(
                    sms_code=user_input[CONF_SMS_CODE].strip()
                )
                return await self.async_step_home()
            except IntreAuthError:
                errors["base"] = "invalid_code"
            except IntreApiError:
                errors["base"] = "cannot_connect"
            except Exception:  # noqa: BLE001
                _LOGGER.exception("验证码登录异常")
                errors["base"] = "unknown"
        return self.async_show_form(
            step_id="sms_code",
            data_schema=_code_schema(),
            errors=errors,
            description_placeholders={"phone": self._cellphone},
        )

    async def async_step_token(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            self._cellphone = user_input[CONF_CELLPHONE].strip()
            try:
                self._auth = await self._do_login(
                    user_login_token=user_input[CONF_USER_LOGIN_TOKEN].strip()
                )
                return await self.async_step_home()
            except IntreAuthError:
                errors["base"] = "invalid_auth"
            except IntreApiError:
                errors["base"] = "cannot_connect"
            except Exception:  # noqa: BLE001
                _LOGGER.exception("免密登录异常")
                errors["base"] = "unknown"
        return self.async_show_form(
            step_id="token", data_schema=_token_schema(), errors=errors
        )

    # ---------------------------------------------------------------- step 3
    async def async_step_home(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        api = self._api()
        try:
            self._homes = await api.get_homes()
        except IntreApiError:
            errors["base"] = "cannot_connect"

        if self._reauth_entry is not None:
            self._home_id = self._reauth_entry.data[CONF_HOME_ID]
            return await self._async_finish(self._reauth_entry)

        if not self._homes:
            errors["base"] = "no_homes"
            return self.async_show_form(step_id="home", errors=errors)

        if user_input is not None:
            self._home_id = user_input[CONF_HOME_ID]
            return await self.async_step_gateway()

        options = [
            selector.SelectOptionDict(
                value=str(h.get("homeId")),
                label=str(h.get("homeName") or h.get("homeId")),
            )
            for h in self._homes
        ]
        return self.async_show_form(
            step_id="home",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_HOME_ID, default=options[0]["value"]): (
                        selector.SelectSelector(selector.SelectSelectorConfig(options=options))
                    )
                }
            ),
            errors=errors,
        )

    # ---------------------------------------------------------------- step 4 网关发现
    async def async_step_gateway(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """发现局域网盈趣网关（组播 + 跨网段扫描 + 手工）。"""
        errors: dict[str, str] = {}
        if user_input is not None:
            manual = str(user_input.get(CONF_LAN_HOST) or "").strip()
            # 用发现到的网关列表；若用户填了手工 host，加入
            self._gateways = await async_discover(
                manual_host=manual,
                manual_port=int(user_input.get(CONF_LAN_PORT) or DEFAULT_LAN_PORT),
                scan_subnets=self.hass.data.get(DOMAIN, {}).get("scan_subnets"),
            )
            if not self._gateways:
                errors["base"] = "no_gateway"
            else:
                return await self.async_step_grid()

        # 预扫描一次展示（不阻塞用户确认）
        if not self._gateways:
            self._gateways = await async_discover(
                scan_subnets=self.hass.data.get(DOMAIN, {}).get("scan_subnets"),
            )
        options = [
            selector.SelectOptionDict(
                value=f"{g.host}:{g.port}",
                label=f"{g.host}:{g.port}（{g.source}）",
            )
            for g in self._gateways
        ]
        schema = vol.Schema(
            {
                vol.Optional(CONF_LAN_HOST, default=""): str,
                vol.Optional(CONF_LAN_PORT, default=DEFAULT_LAN_PORT): int,
            }
        )
        return self.async_show_form(
            step_id="gateway",
            data_schema=schema,
            errors=errors,
            description_placeholders={
                "found": str(len(self._gateways)),
                "list": ", ".join(f"{g.host}:{g.port}" for g in self._gateways) or "无",
            },
        )

    # ---------------------------------------------------------------- step 5 网格映射
    async def async_step_grid(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """按 deviceId 匹配云端/LAN，三分类展示并勾选。"""
        errors: dict[str, str] = {}
        if not self._grid_items:
            # 汇总所有网关的子设备
            lan_devices: list[dict[str, Any]] = []
            host_map: dict[str, str] = {}
            for gw in self._gateways:
                for sub in gw.sub_devices:
                    if isinstance(sub, dict):
                        did = str(sub.get("deviceId") or "")
                        if did:
                            host_map[did] = gw.host
                        lan_devices.append(sub)
            # 若网关对象还没拉子设备（P2 发现器只做端口探测），跳过：走云端全量
            self._grid_items = build_grid(self._modules, lan_devices, host_map)
            self._grid_by_id = {i.unique_id: i for i in self._grid_items}

        if user_input is not None:
            selected = set(user_input.get(CONF_MODULES) or [])
            self._selected_grid = selected
            return await self.async_step_select()

        counts = classify_counts(self._grid_items)
        opts = item_options(self._grid_items)
        if opts:
            key = vol.Required(CONF_MODULES, default=[o["value"] for o in opts])
        else:
            key = vol.Optional(CONF_MODULES, default=[])
        field = selector.SelectSelector(
            selector.SelectSelectorConfig(options=opts, multiple=True)
        )
        schema = vol.Schema({key: field})
        return self.async_show_form(
            step_id="grid",
            data_schema=schema,
            errors=errors,
            description_placeholders={
                "both": str(counts.get("lan_cloud_both", 0)),
                "lan_only": str(counts.get("lan_only", 0)),
                "cloud_only": str(counts.get("cloud_only", 0)),
            },
        )

    # ---------------------------------------------------------------- step 6 设备/场景勾选（原 select）
    async def async_step_select(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        api = self._api()
        try:
            self._modules, self._scenes = await self._async_inventory(api, self._home_id)
        except IntreApiError:
            errors["base"] = "cannot_connect"
            return self.async_show_form(step_id="select", errors=errors)

        if user_input is not None:
            return await self._async_create_entry(
                user_input.get(CONF_MODULES) or [], user_input.get(CONF_SCENES) or []
            )

        module_options = self._module_options()
        scene_options = self._scene_options()
        schema = vol.Schema(
            {
                vol.Required(
                    CONF_MODULES, default=[o["value"] for o in module_options]
                ): selector.SelectSelector(
                    selector.SelectSelectorConfig(options=module_options, multiple=True)
                ),
                vol.Optional(
                    CONF_SCENES, default=[o["value"] for o in scene_options]
                ): selector.SelectSelector(
                    selector.SelectSelectorConfig(options=scene_options, multiple=True)
                ),
            }
        )
        return self.async_show_form(
            step_id="select",
            data_schema=schema,
            errors=errors,
            description_placeholders={
                "devices": str(len(module_options)),
                "scenes": str(len(scene_options)),
            },
        )

    def _module_options(self) -> list[dict[str, str]]:
        options: list[dict[str, str]] = []
        seen: set[str] = set()
        for m in self._modules:
            mid = str(m.get("moduleId") or "")
            if not mid or mid in seen:
                continue
            seen.add(mid)
            where = " · ".join(
                x
                for x in (str(m.get("floorName") or ""), str(m.get("areaName") or ""))
                if x
            )
            label = f"{m.get('moduleName')}（{where}）" if where else str(m.get("moduleName"))
            options.append({"value": mid, "label": label})
        return options

    def _scene_options(self) -> list[dict[str, str]]:
        options: list[dict[str, str]] = []
        seen: set[str] = set()
        for s in self._scenes:
            sid = str(s.get("sceneId") or "")
            if not sid or sid in seen:
                continue
            seen.add(sid)
            options.append({"value": sid, "label": str(s.get("sceneName") or sid)})
        return options

    async def _async_inventory(
        self, api: IntreApi, home_id: str
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        floors = await api.get_floor_area(home_id)
        modules: list[dict[str, Any]] = []
        seen: set[str] = set()
        for floor in floors:
            for area in floor.get("floorAreaList") or []:
                data = await api.get_area_members(home_id, str(area.get("areaId")))
                for group in data.get("deviceModuleGroupList") or []:
                    for raw in group.get("deviceModuleList") or []:
                        raw = dict(raw)
                        key = str(raw.get("moduleId") or "")
                        if not key or key in seen:
                            continue
                        seen.add(key)
                        raw.setdefault("floorName", floor.get("floorName"))
                        modules.append(raw)
        scenes = await api.get_home_scenes(home_id)
        return modules, scenes

    async def _async_create_entry(
        self, module_ids: list[str], scene_ids: list[str]
    ) -> ConfigFlowResult:
        module_lookup = {str(m.get("moduleId")): m for m in self._modules}
        scene_lookup = {str(s.get("sceneId")): s for s in self._scenes}
        home_name = next(
            (
                str(h.get("homeName"))
                for h in self._homes
                if str(h.get("homeId")) == self._home_id
            ),
            "盈趣家庭",
        )

        # 构建元数据缓存字典（deviceId|moduleKey → 元数据）
        modules_meta: dict[str, Any] = {}
        for mid in module_ids:
            raw = module_lookup.get(mid, {})
            key = f"{raw.get('deviceId', '')}|{raw.get('moduleKey', '')}"
            modules_meta[key] = {
                "module_code": str(raw.get("moduleCode") or ""),
                "module_id": mid,
                "name": str(raw.get("moduleName") or ""),
                "floor_name": str(raw.get("floorName") or ""),
                "area_name": str(raw.get("areaName") or ""),
                "icon": str(raw.get("moduleIconResource") or ""),
                "property_list": raw.get("propertyList") or [],
            }
        scenes_meta: dict[str, Any] = {}
        for sid in scene_ids:
            raw = scene_lookup.get(sid, {})
            scenes_meta[sid] = {
                "name": str(raw.get("sceneName") or ""),
                "area_name": str(raw.get("areaName") or ""),
                "icon": str(raw.get("iconResource") or ""),
            }
        # 设备级名称（APP 设备卡片标题）：/home/device/detail 的 deviceName。
        # 按勾选模块涉及的 deviceId 逐个拉取；失败留空，运行期刷新会补齐。
        device_names: dict[str, str] = {}
        try:
            dev_ids = list(
                dict.fromkeys(
                    str(module_lookup.get(mid, {}).get("deviceId") or "")
                    for mid in module_ids
                )
            )
            dev_ids = [x for x in dev_ids if x]
            device_names = await self._api().get_device_names(self._home_id, dev_ids)
        except Exception:  # noqa: BLE001 - 设备名非关键，失败不影响配置
            device_names = {}
        # 登录成功即落盘（3.1 数据源优先级 ①）
        await async_save_metadata(self.hass, modules_meta, scenes_meta, device_names)

        data = {
            CONF_CELLPHONE: self._cellphone,
            CONF_USER_LOGIN_TOKEN: str(self._auth.get("userLoginToken") or ""),
            CONF_USER_ID: str(self._auth.get("userId") or ""),
            CONF_HOME_ID: self._home_id,
            CONF_HOME_NAME: home_name,
            CONF_DEVICE_ID: self._device_id,
            CONF_MODULES: [
                {
                    "module_id": mid,
                    "module_name": str(module_lookup.get(mid, {}).get("moduleName") or ""),
                    "module_key": str(module_lookup.get(mid, {}).get("moduleKey") or ""),
                    "device_id": str(module_lookup.get(mid, {}).get("deviceId") or ""),
                }
                for mid in module_ids
            ],
            CONF_SCENES: [
                {"scene_id": sid, "scene_name": str(scene_lookup.get(sid, {}).get("sceneName") or "")}
                for sid in scene_ids
            ],
            CONF_ENABLE_LAN: self.hass.data.get(DOMAIN, {}).get("enable_lan", DEFAULT_ENABLE_LAN),
            CONF_LAN_HOST: next(
                (g.host for g in self._gateways if g.sub_devices), ""
            ),
            "grid": [
                {
                    "device_id": item.device_id,
                    "classification": item.classification,
                    "engine": item.engine,
                    "gateway_host": item.gateway_host,
                    "name": item.name,
                }
                for uid, item in self._grid_by_id.items()
                if uid in self._selected_grid
            ],
        }
        return self.async_create_entry(title=home_name, data=data)

    # ---------------------------------------------------------------- reauth
    async def async_step_reauth(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        self._reauth_entry = self.hass.config_entries.async_get_entry(
            self.context["entry_id"]
        )
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            self._cellphone = user_input[CONF_CELLPHONE]
            try:
                self._auth = await self._do_login(password=user_input[CONF_PASSWORD])
                return await self._async_finish(self._reauth_entry)
            except IntreAuthError:
                errors["base"] = "invalid_auth"
            except IntreApiError:
                errors["base"] = "cannot_connect"
        return self.async_show_form(
            step_id="reauth_confirm", data_schema=_login_schema(), errors=errors
        )

    async def _async_finish(self, entry) -> ConfigFlowResult:
        """reauth 完成：更新凭据，保留原 home/设备/场景配置。"""
        updates = {
            CONF_USER_LOGIN_TOKEN: str(self._auth.get("userLoginToken") or ""),
            CONF_DEVICE_ID: self._device_id,
        }
        self.hass.config_entries.async_update_entry(entry, data={**entry.data, **updates})
        await self.hass.config_entries.async_reload(entry.entry_id)
        return self.async_abort(reason="reauth_successful")
