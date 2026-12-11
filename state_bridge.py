"""状态桥（P5）：LAN report + 云端 MQTT 双源合并，时间戳取新者防竞态。

数据结构：
  state[(deviceId, moduleKey, propertyKey)] = (value, timestamp_ms, source)

对外：
  apply_mqtt(payload)  —— 解析云端下行 property/update
  apply_lan_report(obj) —— 解析 LAN report-device-property-req
  apply_lan_event(obj)  —— 解析 LAN report-device-event-req（人体感应等脉冲事件）
  get(device, module, prop) —— 读合并后状态
  snapshot() —— 全量快照（供 coordinator.data 修正）

p13：人体传感器走 event 帧（motionAlarm 脉冲，eventValue 为空），不是 property。
     脉冲事件用「最后触发时间 + 超时窗口」转成二态 presence：
     motion_active(did, mk) 在窗口内为 True，超时自动 False。
"""
from __future__ import annotations

import json
import logging
import time
from typing import Any

_LOGGER = logging.getLogger(__name__)

REPORT_MSG_TYPE = "lan/device/report-device-property-req"
EVENT_MSG_TYPE = "lan/device/report-device-event-req"
# 人体感应事件 key（现场实证：motionDetect.motionAlarm）
MOTION_EVENT_KEYS = ("motionAlarm", "motionDetect", "presenceAlarm")
# 脉冲保持窗口（秒）：事件触发后视为有人，超时无新事件自动转无人。
MOTION_HOLD_SECONDS = 60.0


def _ts_ms(value: Any) -> int:
    """时间戳统一转毫秒整数。"""
    if isinstance(value, (int, float)):
        n = int(value)
    elif isinstance(value, str):
        try:
            n = int(value)
        except ValueError:
            try:
                n = int(float(value))
            except ValueError:
                return 0
    else:
        return 0
    # 秒级时间戳补成毫秒
    if n > 0 and n < 100_000_000_000:
        n *= 1000
    return n


class StateBridge:
    """双源状态合并器。"""

    def __init__(self) -> None:
        self._state: dict[tuple[str, str, str], tuple[str, int, str]] = {}
        self._lock_ms = 0
        # p13：人体脉冲事件的最后触发时间（秒 epoch）。key=(did, mk)
        self._motion_last: dict[tuple[str, str], float] = {}

    def apply_mqtt(self, payload: dict[str, Any]) -> int:
        """解析云端下行 property/update，返回更新条数。"""
        updates = self._extract_mqtt(payload)
        count = 0
        for did, mk, pk, val, ts in updates:
            if self._put(did, mk, pk, val, ts, "mqtt"):
                count += 1
        return count

    def apply_lan_report(self, obj: dict[str, Any]) -> int:
        """解析 LAN report-device-property-req，返回更新条数。"""
        updates = self._extract_lan_report(obj)
        count = 0
        for did, mk, pk, val, ts in updates:
            if self._put(did, mk, pk, val, ts, "lan"):
                count += 1
        return count

    def apply_lan_report_bytes(self, raw: bytes) -> int:
        """从解密后的 JSON bytes 解析并合并。"""
        try:
            obj = json.loads(raw)
        except (json.JSONDecodeError, UnicodeDecodeError) as err:
            _LOGGER.debug("report 帧非 JSON: %s", err)
            return 0
        return self.apply_lan_report(obj)

    # ---------------------------------------------------------------- p13 事件帧
    @staticmethod
    def _extract_lan_events(obj: dict[str, Any]) -> list[tuple[str, str, str, str, int]]:
        """解析 report-device-event-req → [(did, mk, eventKey, eventValue, ts)]。

        实测帧结构（育新花园 .120 人体传感器）：
          msgBody.deviceList[].deviceModuleList[].eventList[]
        兼容扁平 msgBody.deviceId + deviceModuleList。
        """
        msg_type = str(obj.get("msgType") or "")
        if msg_type and EVENT_MSG_TYPE not in msg_type:
            return []
        body = obj.get("msgBody") or {}
        if not isinstance(body, dict):
            return []
        out: list[tuple[str, str, str, str, int]] = []
        devices = body.get("deviceList")
        pairs: list[tuple[str, list]] = []
        if isinstance(devices, list) and devices:
            for dev in devices:
                if isinstance(dev, dict):
                    pairs.append((str(dev.get("deviceId") or ""),
                                  dev.get("deviceModuleList") or []))
        else:
            pairs.append((str(body.get("deviceId") or ""),
                          body.get("deviceModuleList") or body.get("moduleList") or []))
        for did, modules in pairs:
            for module in modules:
                if not isinstance(module, dict):
                    continue
                mk = str(module.get("moduleKey") or "")
                for ev in module.get("eventList") or []:
                    if not isinstance(ev, dict):
                        continue
                    ek = str(ev.get("eventKey") or "")
                    if not ek:
                        continue
                    out.append((did, mk, ek, str(ev.get("eventValue") or ""),
                                _ts_ms(ev.get("timestamp"))))
        return out

    def apply_lan_event(self, obj: dict[str, Any]) -> tuple[int, set[str]]:
        """解析事件帧。返回 (事件条数, 涉及的设备Id 集合)。

        人体事件额外写入 state[(did, mk, 'motionState')]='1' 并记录触发时间，
        供二态传感器读取；eventValue 为空不影响（脉冲语义）。
        """
        events = self._extract_lan_events(obj)
        devices: set[str] = set()
        for did, mk, ek, val, ts in events:
            if not did or not mk:
                continue
            devices.add(did)
            if ek in MOTION_EVENT_KEYS:
                now = time.time()
                self._motion_last[(did, mk)] = now
                # 写一份 motionState='1' 到 state，便于快照/调试可见
                self._put(did, mk, "motionState", "1", int(now * 1000), "lan_event")
        return len(events), devices

    @staticmethod
    def motion_state_updates(obj: dict[str, Any]) -> list[tuple[str, str, str]]:
        """从 property 帧提取 motionDetect.motionState 更新列表。

        p15：24G 毫米波传感器走 property 帧上报真实 motionState（0/1），
        与红外的 event 脉冲不同。返回 [(did, mk, value), ...]。
        """
        msg_type = str(obj.get("msgType") or "")
        if msg_type and REPORT_MSG_TYPE not in msg_type:
            return []
        updates = StateBridge._extract_lan_report(obj)
        out: list[tuple[str, str, str]] = []
        for did, mk, pk, val, _ts in updates:
            if mk == "motionDetect" and pk == "motionState":
                out.append((did, mk, str(val)))
        return out

    def note_motion_pulse(self, did: str, mk: str) -> None:
        """p17：记录一次人体触发（property 帧 motionState=1 时调用）。

        现场实证 24G 毫米波上报的是脉冲（1 后同一秒回 0），并非持续存在值，
        因此与红外 event 一样用「最后触发时间 + 保持窗口」推断有人/无人。
        """
        self._motion_last[(str(did), str(mk))] = time.time()

    def motion_active(self, did: str, mk: str,
                      now: float | None = None) -> bool:
        """人体存在二态（有人=True）：统一用「触发时间 + 保持窗口」判断。

        p17 修正：24G 毫米波实测为脉冲（motionState 1→0 同一秒），原「property
        直读不超时」会导致有人闪一下立刻回无人。现两种传感器统一走保持窗口：
          - 任何 motionState=1 / motionAlarm 触发都刷新 _motion_last；
          - 窗口内为有人，超时转无人；窗口内新触发顺延。
        event 型（红外）与 property 型（24G）共用同一套窗口逻辑。
        """
        last = self._motion_last.get((str(did), str(mk)))
        if last is None:
            return False
        t = time.time() if now is None else now
        if (t - last) < MOTION_HOLD_SECONDS:
            return True
        # 窗口过期：property 型若当前稳定为 1（极少数真持久设备），仍算有人
        key = (str(did), str(mk), "motionState")
        item = self._state.get(key)
        if item is not None and item[2] == "lan" and str(item[0]) == "1":
            return True
        return False

    def is_real_motion_state(self, did: str, mk: str) -> bool:
        """是否真实属性型人体传感器（property 帧来源）。"""
        item = self._state.get((str(did), str(mk), "motionState"))
        return item is not None and item[2] == "lan"

    def motion_devices(self) -> set[tuple[str, str]]:
        """当前已知的人体感应设备 (did, mk) 集合（供动态建实体）。"""
        return set(self._motion_last)

    def seed_motion_device(self, did: str, mk: str) -> None:
        """从缓存恢复已知人体设备（仅登记，不置为有人）。

        用极小时间戳写入，使 motion_devices() 可见但 motion_active() 为 False。
        """
        key = (str(did), str(mk))
        if key not in self._motion_last:
            self._motion_last[key] = 0.0

    def _put(self, did: str, mk: str, pk: str, val: str, ts: int, source: str) -> bool:
        if not did or not mk or not pk:
            return False
        key = (did, mk, pk)
        eff_ts = ts or int(time.time() * 1000)
        old = self._state.get(key)
        if old is not None and old[1] > eff_ts:
            return False  # 旧帧丢弃，防 MQTT/LAN 竞态倒灌
        self._state[key] = (str(val), eff_ts, source)
        return True

    @staticmethod
    def _extract_mqtt(payload: dict[str, Any]) -> list[tuple[str, str, str, str, int]]:
        data = payload.get("data")
        if not isinstance(data, dict):
            return []
        did = str(data.get("deviceId") or "")
        out: list[tuple[str, str, str, str, int]] = []
        for module in data.get("deviceModuleList") or []:
            if not isinstance(module, dict):
                continue
            mk = str(module.get("moduleKey") or "")
            for prop in module.get("propertyList") or []:
                if not isinstance(prop, dict):
                    continue
                pk = str(prop.get("propertyKey") or "")
                if not pk:
                    continue
                out.append((did, mk, pk, str(prop.get("propertyValue")),
                            _ts_ms(prop.get("timestamp"))))
        return out

    @staticmethod
    def _extract_lan_report(obj: dict[str, Any]) -> list[tuple[str, str, str, str, int]]:
        msg_type = str(obj.get("msgType") or "")
        if msg_type and REPORT_MSG_TYPE not in msg_type:
            return []
        body = obj.get("msgBody") or {}
        if not isinstance(body, dict):
            return []
        out: list[tuple[str, str, str, str, int]] = []
        # 兼容两种形态：deviceList 嵌套 / 扁平 deviceId+moduleList
        devices = body.get("deviceList")
        if isinstance(devices, list) and devices:
            for dev in devices:
                if not isinstance(dev, dict):
                    continue
                did = str(dev.get("deviceId") or "")
                out.extend(_extract_modules(did, dev.get("deviceModuleList") or []))
        else:
            did = str(body.get("deviceId") or "")
            out.extend(_extract_modules(did, body.get("deviceModuleList")
                                        or body.get("moduleList") or []))
        return out

    def set(
        self, device_id: str, module_key: str, prop_key: str, value: Any,
        source: str = "optimistic",
    ) -> None:
        """写入一条状态（乐观更新 / 缓存种子）。"""
        self._put(str(device_id), str(module_key), str(prop_key), str(value),
                  int(time.time() * 1000), source)

    def get(self, device_id: str, module_key: str, prop_key: str) -> str | None:
        item = self._state.get((str(device_id), str(module_key), str(prop_key)))
        return item[0] if item else None

    def source_of(self, device_id: str, module_key: str, prop_key: str) -> str:
        item = self._state.get((str(device_id), str(module_key), str(prop_key)))
        return item[2] if item else ""

    def snapshot(self) -> dict[str, dict[str, dict[str, str]]]:
        """全量快照，格式与 coordinator.data 兼容。"""
        out: dict[str, dict[str, dict[str, str]]] = {}
        for (did, mk, pk), (val, _ts, _src) in self._state.items():
            out.setdefault(did, {}).setdefault(mk, {})[pk] = val
        return out

    def clear(self) -> None:
        self._state.clear()


def _extract_modules(did: str, modules: list) -> list[tuple[str, str, str, str, int]]:
    out: list[tuple[str, str, str, str, int]] = []
    for module in modules:
        if not isinstance(module, dict):
            continue
        mk = str(module.get("moduleKey") or "")
        for prop in module.get("propertyList") or []:
            if not isinstance(prop, dict):
                continue
            pk = str(prop.get("propertyKey") or "")
            if not pk:
                continue
            out.append((did, mk, pk, str(prop.get("propertyValue")),
                        _ts_ms(prop.get("timestamp"))))
    return out
