"""盈趣网关 LAN 直连传输（状态读取 + 免云端本地控制）。

协议完全由逆向得出，见工作区《LAN协议规格.md》第 15/16/23/24/25 节：
  - UDP 发现 239.1.1.1:9999（可选；显式 host 时跳过）
  - TCP 5015：4 字节小端长度前缀 + 加密 SmartMsg
  - 握手：20007 客户端公钥 → 20008 服务端公钥 → 20009 RSA 加密整个 SmartMsg 提交 AES key
  - 加密态：AES-128-CBC(key 16B, IV 全零, PKCS7)，密文前 8 字节填帧头
  - 业务：外层 msg_type=0x4E2B，内层 JSON msgType 决定语义

边界（务必遵守）：
  1. 只读方法用于状态修正；控制方法走批量入口 set-device-property-service-req，
     网关按 deviceId 归属走 local 分支真实写入，并自行上报云端，客户端不双写。
  2. **timestamp 必须是字符串**：MsgPropertyInfo / MsgServiceInputInfoWithTimestamp
     的 timestamp 都是 std::string；传 number 会导致网关反序列化崩溃重启。
  3. 默认不登录（不发包 20005），避免同 deviceId 顶掉真实对端会话。
  4. controlType 仅透传，固化为 2（实测可进入 local 写入分支）。

所有网络 I/O 均为 asyncio，加解密为短时 CPU 操作（<10ms）直接同步执行。
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import struct
import time
from typing import Any

from cryptography.hazmat.primitives import padding as sym_padding
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import padding as asym_padding
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from .const import (
    DEFAULT_LAN_PORT,
    DEFAULT_LAN_SESSION_IDLE_TTL,
    DEFAULT_LAN_TIMEOUT,
    LAN_SESSION_FAILURE_WINDOW,
    LAN_SESSION_MAX_FAILURES,
)

_LOGGER = logging.getLogger(__name__)

# 消息类型（SmartMsgHeader.msg_type）
MSG_LOGIN_REQ = 0x4E25
MSG_LOGIN_RSP = 0x4E26
MSG_PUBKEY_REQ = 0x4E27
MSG_PUBKEY_RSP = 0x4E28
MSG_AESKEY_REQ = 0x4E29
MSG_AESKEY_RSP = 0x4E2A
MSG_BUSINESS = 0x4E2B

# LAN 业务 WS 连接的默认 deviceId 前缀（仅日志标识，不登录时不参与握手身份）
CLIENT_DEVICE_ID = 0x5A5B5C5D5E5F6001

IV_ZERO = bytes(16)

# 属性写通常没有业务回包；0.2s 短窗口仅用于"顺带收一下"，无回包视为成功。
# 网关写入是幂等绝对目标值，且写入后自行上报状态；失败检测交给网络异常与状态回读。
SET_RESPONSE_TIMEOUT = 0.2
# 20010 只是握手确认帧，实测到达很快；无需为它等满 3s。
HANDSHAKE_ACK_TIMEOUT = 1.2


class LanError(Exception):
    """LAN 会话/协议异常。"""


class LanSession:
    """长会话状态对象（灰度功能，默认不启用）。

    state: DISCONNECTED / HANDSHAKING / READY / STALE
    generation: 每次重建 +1，避免旧会话迟到回包被误用；用 (generation) 标签隔离。
    """

    __slots__ = (
        "reader", "writer", "aes_key", "state", "generation",
        "last_used", "pending",
    )

    def __init__(self) -> None:
        self.reader: asyncio.StreamReader | None = None
        self.writer: asyncio.StreamWriter | None = None
        self.aes_key: bytes | None = None
        self.state = "DISCONNECTED"
        self.generation = 0
        self.last_used = 0.0
        self.pending: set[asyncio.Future] = set()


def _plain_frame(msg_type: int, body: bytes) -> bytes:
    """明文帧：total_len(4) | msg_size(4) | msg_type(4) | body。"""
    msg_size = 8 + len(body)
    return struct.pack("<II", 4 + msg_size, msg_size) + struct.pack("<I", msg_type) + body


def _encrypted_frame(msg_type: int, body: bytes, key: bytes) -> bytes:
    """加密帧：整个 SmartMsg(msg_size|msg_type|body) 加密后，密文前 8 字节填帧头。

    与 20009 golden sample 同构（见规格 13.2 / 15.2）。
    """
    inner = struct.pack("<II", 8 + len(body), msg_type) + body
    padder = sym_padding.PKCS7(128).padder()
    plaintext = padder.update(inner) + padder.finalize()
    encryptor = Cipher(algorithms.AES(key), modes.CBC(IV_ZERO)).encryptor()
    ciphertext = encryptor.update(plaintext) + encryptor.finalize()
    return struct.pack("<I", 4 + len(ciphertext)) + ciphertext[:8] + ciphertext[8:]


def _decrypt_frame(raw: bytes, key: bytes) -> tuple[int, bytes]:
    """把帧头 8 字节与 body 拼回密文解密，返回 (msg_type, body)。"""
    total = struct.unpack_from("<I", raw, 0)[0]
    ciphertext = raw[4:4 + total - 4]
    if not ciphertext or len(ciphertext) % 16:
        raise LanError(f"非法密文长度 {len(ciphertext)}")
    decryptor = Cipher(algorithms.AES(key), modes.CBC(IV_ZERO)).decryptor()
    padded = decryptor.update(ciphertext) + decryptor.finalize()
    unpadder = sym_padding.PKCS7(128).unpadder()
    plaintext = unpadder.update(padded) + unpadder.finalize()
    if len(plaintext) < 8:
        raise LanError("解密后 SmartMsg 过短")
    msg_size, msg_type = struct.unpack_from("<II", plaintext, 0)
    return msg_type, plaintext[8:msg_size]


def _split_frames(data: bytes) -> list[bytes]:
    """按 uint32 小端长度拆帧。"""
    out: list[bytes] = []
    off = 0
    while off + 12 <= len(data):
        total = struct.unpack_from("<I", data, off)[0]
        if total < 12 or off + total > len(data):
            break
        out.append(data[off:off + total])
        off += total
    return out


def _parse_pubkey(body: bytes) -> rsa.RSAPublicKey:
    if b"BEGIN PUBLIC KEY" not in body:
        raise LanError("20008 响应不是 PEM 公钥")
    key = serialization.load_pem_public_key(body)
    if not isinstance(key, rsa.RSAPublicKey):
        raise LanError("20008 公钥不是 RSA")
    return key


# 网关发现统一由 discovery.py 负责（多应答 + 跨网段扫描）；此处只保留 LAN 会话与业务。


class LanTransport:
    """盈趣网关 LAN 只读会话。每次查询新建短连接，避免长连接状态漂移。"""

    def __init__(self, host: str, port: int = DEFAULT_LAN_PORT,
                 timeout: float = DEFAULT_LAN_TIMEOUT,
                 session_reuse: bool = False,
                 session_idle_ttl: float = DEFAULT_LAN_SESSION_IDLE_TTL) -> None:
        self.host = host
        self.port = port
        self.timeout = timeout
        # 网关对并发 RSA 握手不友好：同一传输实例内串行化所有会话，
        # 避免批量控制时多个 20007/20009 竞争导致 20008 丢失。
        self._lock = asyncio.Lock()
        # ---- 长会话复用（灰度，默认关闭）----
        self._reuse = bool(session_reuse)
        self._idle_ttl = float(session_idle_ttl)
        # 注意：长会话对象必须用 _lan_session 命名，不能叫 _session，
        # 否则会遮蔽同名的握手方法 _session()，导致所有查询崩溃。
        self._lan_session: LanSession | None = None
        # 连续失效计数：60s 内 >= N 次则自动切回短会话自愈
        self._fail_times: list[float] = []
        self._reuse_disabled = False
        # ---- report 监听（独立长会话）----
        self._report_stop: asyncio.Event | None = None
        self._report_task: asyncio.Task | None = None

    def stop_report_monitor(self) -> None:
        """请求 report 监听优雅退出（幂等）。"""
        if self._report_stop is not None:
            self._report_stop.set()
        task = self._report_task
        if task is not None:
            task.cancel()
            self._report_task = None
        self._report_stop = None

    async def _recv_frames(
        self,
        reader: asyncio.StreamReader,
        seconds: float,
        grace: float = 0.2,
    ) -> list[bytes]:
        """读取并拆帧；收到完整帧后立即返回，不再空等到超时。

        grace 是收到首帧后额外收集同批帧的窗口，默认 0.2s。
        握手阶段（20008/20010）与属性写只需单帧，传 grace=0 可省掉
        每阶段 0.2s 纯等待；只读查询仍保留默认窗口以收集多帧属性。
        """
        data = bytearray()
        end = asyncio.get_running_loop().time() + seconds
        while True:
            remaining = end - asyncio.get_running_loop().time()
            if remaining <= 0:
                break
            try:
                chunk = await asyncio.wait_for(reader.read(8192), remaining)
            except asyncio.TimeoutError:
                break
            if not chunk:
                break
            data.extend(chunk)
            if _split_frames(bytes(data)):
                if grace > 0:
                    try:
                        extra = await asyncio.wait_for(reader.read(8192), grace)
                        if extra:
                            data.extend(extra)
                    except asyncio.TimeoutError:
                        pass
                break
        return _split_frames(bytes(data))

    async def _handshake_once(self) -> tuple[asyncio.StreamReader, asyncio.StreamWriter, bytes]:
        """执行一次 TCP + RSA/AES 握手，返回 (reader, writer, aes_key)。

        调用方必须在 finally 中关闭 writer。
        """
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(self.host, self.port), self.timeout
        )
        try:
            # 客户端 RSA 密钥对（每次会话独立生成，网关 20008 也每会话轮换）
            private = rsa.generate_private_key(public_exponent=65537, key_size=1024)
            public_pem = private.public_key().public_bytes(
                serialization.Encoding.PEM,
                serialization.PublicFormat.SubjectPublicKeyInfo,
            )

            # 20007 -> 20008
            writer.write(_plain_frame(MSG_PUBKEY_REQ, public_pem))
            await writer.drain()
            frames = await self._recv_frames(reader, self.timeout, grace=0)
            server_pub: rsa.RSAPublicKey | None = None
            for raw in frames:
                total = struct.unpack_from("<I", raw, 0)[0]
                msg_type = struct.unpack_from("<I", raw, 8)[0]
                if msg_type == MSG_PUBKEY_RSP:
                    server_pub = _parse_pubkey(raw[12:total])
                    break
            if server_pub is None:
                raise LanError("未收到 20008 服务端公钥")

            # 20009：RSA 加密整个 SmartMsg 提交 AES key（根因见规格 13.2）
            aes_key = os.urandom(16)
            inner = struct.pack("<II", 8 + len(aes_key), MSG_AESKEY_REQ) + aes_key
            ciphertext = server_pub.encrypt(inner, asym_padding.PKCS1v15())
            writer.write(struct.pack("<I", 4 + len(ciphertext)) + ciphertext[:8] + ciphertext[8:])
            await writer.drain()
            # 等待 20010（RSA 加密确认），确保握手完成后再发业务
            await self._recv_frames(
                reader, min(self.timeout * 0.3, HANDSHAKE_ACK_TIMEOUT), grace=0
            )
            return reader, writer, aes_key
        except Exception:
            writer.close()
            raise

    async def _session(self) -> tuple[asyncio.StreamReader, asyncio.StreamWriter, bytes]:
        """建立会话；对握手瞬态失败做有限重试。

        网关在 20007 并发或短时繁忙时可能不返回 20008。此处最多重试 3 次，
        每次失败都关闭 socket，避免脏会话污染下一次握手。
        """
        last_err: Exception | None = None
        for attempt in range(3):
            try:
                return await self._handshake_once()
            except (LanError, OSError, asyncio.TimeoutError) as err:
                last_err = err
                if attempt < 2:
                    _LOGGER.debug(
                        "LAN 握手失败，重试 %s/3: %s", attempt + 1, err
                    )
                    await asyncio.sleep(0.15 * (attempt + 1))
        if last_err is not None:
            raise last_err
        raise LanError("LAN 握手失败")

    async def _query(
        self,
        msg_type: str,
        body: dict[str, Any] | None,
        response_timeout: float | None = None,
        grace: float = 0.2,
    ) -> list[dict[str, Any]]:
        """串行执行 LAN 查询，避免批量控制时握手竞争。"""
        async with self._lock:
            return await self._query_locked(msg_type, body, response_timeout, grace)

    @staticmethod
    def _decode_business(frames: list[bytes], aes_key: bytes) -> list[dict[str, Any]]:
        """把密文帧解成业务 JSON 列表（外层 msg_type=0）。"""
        results: list[dict[str, Any]] = []
        for raw in frames:
            try:
                mtype, plaintext = _decrypt_frame(raw, aes_key)
                if mtype == 0:
                    results.append(json.loads(plaintext))
            except (LanError, ValueError, json.JSONDecodeError) as err:
                _LOGGER.debug("LAN 响应解密失败: %s", err)
        return results

    @staticmethod
    def _build_payload(msg_type: str, body: dict[str, Any] | None) -> bytes:
        payload = {
            "msgCategory": 1,
            "msgId": f"HA{os.urandom(2).hex()}",
            "msgSrc": "device",
            "msgType": msg_type,
        }
        if body is not None:
            payload["msgBody"] = body
        return json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode()

    async def _query_locked(
        self,
        msg_type: str,
        body: dict[str, Any] | None,
        response_timeout: float | None = None,
        grace: float = 0.2,
    ) -> list[dict[str, Any]]:
        if self._reuse and not self._reuse_disabled:
            try:
                return await self._query_reused(msg_type, body, response_timeout, grace)
            except Exception as err:  # noqa: BLE001 - 复用失效回退短会话
                self._record_session_failure(err)
                if self._reuse_disabled:
                    _LOGGER.warning(
                        "LAN 长会话连续失效，已自动切回短会话: %s", err
                    )
                else:
                    _LOGGER.debug("LAN 长会话失效，本次回退短会话: %s", err)
                await self._invalidate_session()
                # 短会话兜底：幂等写可安全重发；场景由上层决定是否重试
                return await self._query_short(msg_type, body, response_timeout, grace)
        return await self._query_short(msg_type, body, response_timeout, grace)

    async def _query_short(
        self,
        msg_type: str,
        body: dict[str, Any] | None,
        response_timeout: float | None = None,
        grace: float = 0.2,
    ) -> list[dict[str, Any]]:
        """原短会话路径：每次新建 TCP + RSA 握手，用完即关。"""
        reader, writer, aes_key = await self._session()
        try:
            writer.write(_encrypted_frame(
                MSG_BUSINESS, self._build_payload(msg_type, body), aes_key))
            await writer.drain()
            frames = await self._recv_frames(
                reader,
                response_timeout if response_timeout is not None else self.timeout,
                grace=grace,
            )
            return self._decode_business(frames, aes_key)
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except (OSError, ConnectionError):
                pass

    def _record_session_failure(self, err: Exception) -> None:
        """60s 滑动窗口内连续失效 >= N 次则自愈关闭复用。"""
        now = time.monotonic()
        self._fail_times = [
            t for t in self._fail_times if now - t < LAN_SESSION_FAILURE_WINDOW
        ]
        self._fail_times.append(now)
        if len(self._fail_times) >= LAN_SESSION_MAX_FAILURES:
            self._reuse_disabled = True
            self._fail_times.clear()

    async def _get_reusable_session(self) -> LanSession:
        """取就绪会话；失效/空闲超时则重建（惰性，不主动定时握手）。"""
        now = time.monotonic()
        s = self._lan_session
        if (
            s is not None
            and s.state == "READY"
            and s.writer is not None
            and not s.writer.is_closing()
            and (now - s.last_used) < self._idle_ttl
        ):
            return s
        # 关闭旧会话（若存在）
        if s is not None and s.writer is not None:
            s.writer.close()
            try:
                await s.writer.wait_closed()
            except (OSError, ConnectionError):
                pass
        reader, writer, aes_key = await self._session()  # 短握手（带重试）
        new = LanSession()
        new.reader = reader
        new.writer = writer
        new.aes_key = aes_key
        new.state = "READY"
        new.generation = (s.generation + 1) if s is not None else 1
        new.last_used = now
        self._lan_session = new
        return new

    async def _invalidate_session(self) -> None:
        """标记失效、关闭 writer、把该 generation 的 pending future 全部置异常。"""
        s = self._lan_session
        self._lan_session = None
        if s is None:
            return
        s.state = "STALE"
        if s.writer is not None:
            s.writer.close()
            try:
                await s.writer.wait_closed()
            except (OSError, ConnectionError):
                pass
        err = LanError("LAN 会话已失效")
        for fut in list(s.pending):
            if not fut.done():
                fut.set_exception(err)
        s.pending.clear()

    async def _query_reused(
        self,
        msg_type: str,
        body: dict[str, Any] | None,
        response_timeout: float | None = None,
        grace: float = 0.2,
    ) -> list[dict[str, Any]]:
        """复用会话：单会话串行，generation 隔离，EOF/解密失败触发失效。"""
        s = await self._get_reusable_session()
        gen = s.generation
        fut = asyncio.get_running_loop().create_future()
        s.pending.add(fut)
        try:
            assert s.writer is not None and s.aes_key is not None and s.reader is not None
            s.writer.write(_encrypted_frame(
                MSG_BUSINESS, self._build_payload(msg_type, body), s.aes_key))
            await s.writer.drain()
            frames = await self._recv_frames(
                s.reader,
                response_timeout if response_timeout is not None else self.timeout,
                grace=grace,
            )
            results = self._decode_business(frames, s.aes_key)
            if self._lan_session is s and s.generation == gen:
                s.last_used = time.monotonic()
                s.state = "READY"
            return results
        except (LanError, OSError, ConnectionError, asyncio.TimeoutError) as err:
            if self._lan_session is s:
                await self._invalidate_session()
            raise err
        finally:
            s.pending.discard(fut)
            if not fut.done():
                fut.cancel()

    async def async_close(self) -> None:
        """关闭长会话与 report 监听（供 coordinator shutdown 调用）。"""
        self.stop_report_monitor()
        await self._invalidate_session()

    # ---------------------------------------------------------------- report 长会话监听
    # 网关握手后主动推送 report-device-property-req（历史探针证实）。
    # 这条会话与控制会话完全独立：独立 TCP、独立 AES key、不受 _lock 约束，
    # 避免长监听占住控制通道导致开关灯变慢。generation 隔离防旧会话迟到帧倒灌。

    async def async_monitor_reports(
        self,
        on_report: Any,
        stop_event: asyncio.Event,
    ) -> None:
        """持续监听网关主动推送的 report 帧，逐帧解密后回调 on_report(dict)。

        on_report: 同步或异步 callable，入参是解密后的业务 JSON dict。
        stop_event: set 后优雅退出（关闭 writer、结束循环）。
        断线/握手失败按 1s→3s→5s 退避重连，直到 stop_event 置位。
        """
        gen = 0
        backoff = 1.0
        while not stop_event.is_set():
            gen += 1
            reader: asyncio.StreamReader | None = None
            writer: asyncio.StreamWriter | None = None
            try:
                reader, writer, aes_key = await self._handshake_once()
                backoff = 1.0  # 握手成功即复位退避
                _LOGGER.debug("report 监听会话建立 gen=%d", gen)
                while not stop_event.is_set():
                    # 长等待读推送帧；收到完整帧立即返回，grace 归零不空等
                    frames = await self._recv_frames(reader, 30.0, grace=0.05)
                    if not frames:
                        # 关键修复：gateway 关闭 report 连接后，reader.read() 会立即
                        # 返回 b''。若不区分 EOF 与 30s 超时，这里会变成无 await 的
                        # 紧循环，把 HA 事件循环主线程吃到 100%，进而触发 watchdog。
                        if reader.at_eof():
                            raise LanError("report 连接已关闭")
                        # 防御性让出事件循环，避免任何“立即空读”场景形成忙循环。
                        await asyncio.sleep(0.1)
                        continue  # 30s 无推送，继续等（网关心跳间隔更长）
                    # 不复用 _decode_business（它只认外层 mtype==0 的查询响应）；
                    # 主动推送帧外层类型可能不同，这里对所有可解密 JSON 帧做语义过滤。
                    for raw in frames:
                        try:
                            _mtype, plaintext = _decrypt_frame(raw, aes_key)
                            obj = json.loads(plaintext)
                        except (LanError, ValueError, json.JSONDecodeError):
                            continue
                        if not isinstance(obj, dict):
                            continue
                        msg_type = str(obj.get("msgType") or "")
                        # p13：人体传感器走 event 帧（motionAlarm），不是 property。
                        # 两类主动上报都交给上层，由 StateBridge 按 msgType 分流。
                        if ("report-device-property" not in msg_type
                                and "report-device-event" not in msg_type):
                            continue
                        try:
                            result = on_report(obj)
                            if asyncio.iscoroutine(result):
                                await result
                        except Exception as err:  # noqa: BLE001 - 单帧回调失败不影响监听
                            _LOGGER.debug("report 回调失败: %s", err)
            except asyncio.CancelledError:
                raise
            except Exception as err:  # noqa: BLE001 - 任何断线都重连
                _LOGGER.debug("report 监听断开(gen=%d): %s", gen, err)
            finally:
                if writer is not None:
                    try:
                        writer.close()
                    except Exception:  # noqa: BLE001
                        pass
            if not stop_event.is_set():
                try:
                    await asyncio.wait_for(stop_event.wait(), backoff)
                except asyncio.TimeoutError:
                    backoff = min(backoff + 2.0, 5.0)
        _LOGGER.debug("report 监听已停止（末代 gen=%d）", gen)

    # ---------------------------------------------------------------- 控制（免云端本地直控）

    @staticmethod
    def _ts() -> str:
        """毫秒时间戳字符串。必须为 string，绝不能是 number。"""
        return str(int(time.time() * 1000))

    @classmethod
    def _build_set_body(
        cls,
        device_id: str,
        modules: dict[str, list[tuple[str, Any]]],
        control_type: int = 2,
    ) -> dict[str, Any]:
        """构造 set-device-property-service-req 的 msgBody。

        字段结构由固件 ForEachField 描述符钉死，见《LAN协议规格.md》第 21/23/25 节：
          controlType:int, deviceId:string, deviceModuleList:[{
            moduleKey:string, propertyList:[{propertyKey,propertyValue,timestamp(string)}],
            serviceList:[]
          }]
        timestamp 必须是字符串，否则网关反序列化崩溃。
        """
        device_module_list: list[dict[str, Any]] = []
        for module_key, properties in modules.items():
            property_list = [
                {
                    "propertyKey": str(key),
                    "propertyValue": str(value),
                    "timestamp": cls._ts(),
                }
                for key, value in properties
            ]
            device_module_list.append({
                "moduleKey": str(module_key),
                "propertyList": property_list,
                "serviceList": [],
            })
        return {
            "controlType": int(control_type),
            "deviceId": str(device_id),
            "deviceModuleList": device_module_list,
        }

    async def _query_set_once(
        self, device_id: str, modules: dict[str, list[tuple[str, Any]]],
        control_type: int = 2,
    ) -> list[dict[str, Any]]:
        body = self._build_set_body(device_id, modules, control_type)
        # 属性写是幂等绝对目标值：发送成功即视为生效，网关自行上报状态。
        # 旧实现无 rsp 时 sleep 0.3s 再重试一次，既多等 1.5s 又重复写入；
        # 网关本来就经常不回业务 rsp，重试并不能提升成功率。
        return await self._query(
            "lan/device/set-device-property-service-req",
            body,
            response_timeout=SET_RESPONSE_TIMEOUT,
            grace=0,
        )

    async def async_set_properties(
        self,
        device_id: str,
        module_key: str,
        properties: list[tuple[str, Any]],
        control_type: int = 2,
    ) -> list[dict[str, Any]]:
        """单设备单模块写属性（保留给直接调用方）。"""
        return await self._query_set_once(
            device_id, {str(module_key): properties}, control_type
        )

    async def async_set_properties_batch(
        self,
        batches: dict[str, dict[str, list[tuple[str, Any]]]],
        control_type: int = 2,
    ) -> dict[str, list[dict[str, Any]]]:
        """按 deviceId 聚合写属性：一个 deviceId 一次 LAN 会话。

        batches 形如：
          {device_id: {module_key: [(property_key, value), ...]}}

        协议 msgBody 只支持单个 deviceId，因此不同 deviceId 仍需分开请求；
        但同一 deviceId 下的多个模块/属性会合并为一次请求，显著减少批量控制会话数。
        """
        responses: dict[str, list[dict[str, Any]]] = {}
        first_error: Exception | None = None
        for device_id, modules in batches.items():
            try:
                responses[str(device_id)] = await self._query_set_once(
                    str(device_id), modules, control_type
                )
            except Exception as err:  # noqa: BLE001 - 继续尝试其他 deviceId
                if first_error is None:
                    first_error = err
        if first_error is not None:
            raise first_error
        return responses

    async def async_call_service(
        self,
        device_id: str,
        module_key: str,
        service_key: str,
        service_input: dict[str, Any] | None = None,
        control_type: int = 2,
    ) -> list[dict[str, Any]]:
        """通过批量入口调用设备服务（serviceList，时间字段同样为 string）。

        MsgServiceInputInfoWithTimestamp 字段：
          serviceKey:string, serviceInputValue:string, timestamp:string。
        service_input 会被序列化为紧凑 JSON 字符串放入 serviceInputValue。
        """
        input_value = (
            json.dumps(service_input, separators=(",", ":"), ensure_ascii=False)
            if service_input
            else ""
        )
        service_list = [{
            "serviceKey": str(service_key),
            "serviceInputValue": input_value,
            "timestamp": self._ts(),
        }]
        body = {
            "controlType": int(control_type),
            "deviceId": str(device_id),
            "deviceModuleList": [{
                "moduleKey": str(module_key),
                "propertyList": [],
                "serviceList": service_list,
            }],
        }
        return await self._query("lan/device/set-device-property-service-req", body)

    async def async_execute_scene(self, scene_id: str) -> list[dict[str, Any]]:
        """通过 LAN 执行场景（免云端）。

        协议见《LAN协议规格.md》第 31/34 节，msgBody 只有一个字段：
          sceneId:string —— 静态由 MsgDeviceExecuteSceneReqData 字段表钉死，
          无 timestamp/controlType，因此不存在属性写那类字段类型崩溃风险。

        响应 execute-scene-rsp 的 code=1 只表示"已接收"（场景存在性检查是异步的），
        因此不在此处判定执行成功与否，交由调用方结合场景类型决定是否走 LAN。
        仅适用于已实测通过的通用场景（ID 前缀 196855/196856）；
        氛围场景（211399/212525）走云端，由 coordinator 层分流。
        """
        body = {"sceneId": str(scene_id)}
        return await self._query("lan/device/execute-scene-req", body)

    async def async_get_properties(
        self, device_id: str, module_keys: list[str] | None = None
    ) -> dict[str, dict[str, dict[str, str]]]:
        """只读查询设备属性，返回 {device_id: {module_key: {property_key: value}}}。

        实测 LAN 只能读网关自身模块；子设备返回空属正常（需走云端）。
        以响应中的 deviceId 作为 key，便于 coordinator 精确匹配，避免多个设备
        使用相同 module_key（如多个 music）时互相误伤。空属性模块不写入结果。
        """
        modules = [
            {"moduleKey": key, "propertyList": []}
            for key in (module_keys or [
                "music", "switch_1", "switch_2", "deviceInfo",
                "voicePlay", "gateway", "RS485",
            ])
        ]
        body = {
            "deviceList": [{
                "deviceId": str(device_id),
                "deviceModuleList": modules,
            }]
        }
        responses = await self._query("lan/device/get-device-property-req", body)
        result: dict[str, dict[str, dict[str, str]]] = {}
        for resp in responses:
            if str(resp.get("msgType")) != "lan/device/get-device-property-rsp":
                continue
            msg_body = resp.get("msgBody") or {}
            if msg_body.get("code") != 1:
                continue
            for device in msg_body.get("deviceList") or []:
                did = str(device.get("deviceId") or device_id)
                per_module = result.setdefault(did, {})
                for module in device.get("deviceModuleList") or []:
                    key = str(module.get("moduleKey") or "")
                    if not key:
                        continue
                    props: dict[str, str] = {}
                    for prop in module.get("propertyList") or []:
                        pkey = str(prop.get("propertyKey") or "")
                        if pkey:
                            props[pkey] = str(prop.get("propertyValue") or "")
                    if props:
                        per_module[key] = props
        return result

    async def async_get_sub_devices(self) -> list[str]:
        """只读查询网关子设备列表（实测通常只返回网关自身）。"""
        responses = await self._query("lan/device/get-sub-device-list-req", None)
        devices: list[str] = []
        for resp in responses:
            if str(resp.get("msgType")) != "lan/device/get-sub-device-list-rsp":
                continue
            for device in (resp.get("msgBody") or {}).get("deviceList") or []:
                did = str(device.get("deviceId") or "")
                if did:
                    devices.append(did)
        return devices
