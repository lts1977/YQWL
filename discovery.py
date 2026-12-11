"""盈趣网关 LAN 发现器（设计文档 2.2 / P2）。

三种发现方式，按优先级：
1. UDP 组播 239.1.1.1:9999 —— 收时间窗口内**所有**应答，去重（对比旧实现只收第一个）
2. /24 扫描 TCP 5015 —— 组播被隔离时 fallback，并发 + 串行握手保护会话
3. 手工指定 host:port —— 最终兜底

应答格式（规格第十一节）：偏移 0x00 起 ASCII IP（NUL 结尾），0x10 起 2 字节小端端口。
"""
from __future__ import annotations

import asyncio
import ipaddress
import logging
import socket
import struct
from dataclasses import dataclass, field
from typing import Any

from .const import (
    DEFAULT_LAN_DISCOVERY_ADDR,
    DEFAULT_LAN_DISCOVERY_MSG,
    DEFAULT_LAN_DISCOVERY_PORT,
    DEFAULT_LAN_PORT,
    DEFAULT_LAN_TIMEOUT,
)

_LOGGER = logging.getLogger(__name__)


@dataclass
class LanGateway:
    """一台被发现的网关。"""

    host: str
    port: int = DEFAULT_LAN_PORT
    gateway_device_id: str = ""
    sub_devices: list[dict[str, Any]] = field(default_factory=list)
    source: str = ""  # multicast / scan / manual

    @property
    def key(self) -> tuple[str, int]:
        return (self.host, self.port)


def parse_discovery_response(data: bytes) -> tuple[str, int] | None:
    """解析 UDP 发现应答 → (host, port)。纯函数，便于离线自测。"""
    if len(data) < 18:
        return None
    raw_ip = data[:15].split(b"\x00", 1)[0]
    try:
        host = raw_ip.decode("ascii").strip()
    except UnicodeDecodeError:
        return None
    if not host:
        return None
    # 校验是合法 IP，避免脏数据
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return None
    port = struct.unpack_from("<H", data, 0x10)[0] or DEFAULT_LAN_PORT
    return host, port


async def async_discover_multicast(
    timeout: float = DEFAULT_LAN_TIMEOUT,
    window: float = 3.0,
    sock_factory: Any = None,
) -> list[LanGateway]:
    """UDP 组播发现，收集 window 秒内所有应答并去重。

    sock_factory: 测试注入点，返回非阻塞 socket；生产用默认 socket。
    """
    loop = asyncio.get_running_loop()
    make_sock = sock_factory or _default_sock
    sock = make_sock()
    found: dict[tuple[str, int], LanGateway] = {}
    try:
        # 绑定本地出口 IP（多播必需，否则收不到应答）
        local_ip = _local_outbound_ip()
        try:
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(local_ip))
        except OSError as err:
            _LOGGER.debug("设置多播接口失败（继续尝试）: %s", err)

        await loop.sock_sendto(
            sock,
            DEFAULT_LAN_DISCOVERY_MSG,
            (DEFAULT_LAN_DISCOVERY_ADDR, DEFAULT_LAN_DISCOVERY_PORT),
        )

        deadline = loop.time() + window
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                break
            try:
                data, _ = await asyncio.wait_for(
                    loop.sock_recvfrom(sock, 2048), timeout=min(remaining, window)
                )
            except asyncio.TimeoutError:
                break
            parsed = parse_discovery_response(data)
            if parsed is None:
                continue
            host, port = parsed
            gateway = LanGateway(host=host, port=port, source="multicast")
            found.setdefault(gateway.key, gateway)
    except (OSError, ValueError) as err:
        _LOGGER.debug("组播发现失败: %s", err)
    finally:
        sock.close()
    return list(found.values())


async def async_scan_subnet(
    local_ip: str,
    *,
    port: int = DEFAULT_LAN_PORT,
    concurrency: int = 16,
    connect_timeout: float = 0.3,
    probe: Any = None,
) -> list[LanGateway]:
    """并发扫描 /24 网段的 TCP 端口，连通者加入候选。

    probe: 测试注入点，async (host, port, timeout) -> bool；生产用 TCP connect。
    """
    net = ipaddress.ip_network(f"{local_ip}/24", strict=False)
    hosts = [str(h) for h in net.hosts() if str(h) != local_ip]
    sem = asyncio.Semaphore(concurrency)
    do_probe = probe or _tcp_probe
    found: list[LanGateway] = []

    async def check(host: str) -> None:
        async with sem:
            try:
                ok = await do_probe(host, port, connect_timeout)
            except Exception:  # noqa: BLE001 - 单主机失败不影响整体
                ok = False
            if ok:
                found.append(LanGateway(host=host, port=port, source="scan"))

    await asyncio.gather(*(check(h) for h in hosts))
    return sorted(found, key=lambda g: ipaddress.ip_address(g.host))


async def async_discover(
    *,
    manual_host: str = "",
    manual_port: int = DEFAULT_LAN_PORT,
    scan_fallback: bool = True,
    scan_subnets: list[str] | None = None,
    multicast_window: float = 3.0,
    sock_factory: Any = None,
    probe: Any = None,
    local_ip_override: str = "",
) -> list[LanGateway]:
    """总入口：组播 → （可选）网段扫描 → 手工指定，合并去重。

    scan_subnets: 额外要扫的网段（如跨网段 "192.168.10.0/24"）。
    组播无结果时才扫描；本机 /24 + scan_subnets 都扫。
    """
    merged: dict[tuple[str, int], LanGateway] = {}

    # 1. 组播
    mc = await async_discover_multicast(window=multicast_window, sock_factory=sock_factory)
    for g in mc:
        merged.setdefault(g.key, g)

    # 2. 网段扫描 fallback（组播无结果时）
    if not merged and scan_fallback:
        # 本机 /24（用网段内任一代表 IP 传给 async_scan_subnet）
        local_ip = local_ip_override or _local_outbound_ip()
        targets = [local_ip]
        # 额外网段：转成网段内一个代表 IP
        for subnet in scan_subnets or []:
            try:
                net = ipaddress.ip_network(subnet, strict=False)
                targets.append(str(next(net.hosts())))
            except ValueError:
                _LOGGER.warning("忽略非法扫描网段: %s", subnet)
        for target in targets:
            scanned = await async_scan_subnet(target, probe=probe)
            for g in scanned:
                merged.setdefault(g.key, g)

    # 3. 手工指定（始终加入，作为明确意图）
    if manual_host:
        g = LanGateway(host=manual_host, port=manual_port, source="manual")
        merged[g.key] = g  # 手工优先覆盖

    return sorted(merged.values(), key=lambda g: ipaddress.ip_address(g.host))


# ---------------------------------------------------------------- 生产实现
def _default_sock() -> socket.socket:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.setblocking(False)
    return sock


def _local_outbound_ip() -> str:
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.connect((DEFAULT_LAN_DISCOVERY_ADDR, DEFAULT_LAN_DISCOVERY_PORT))
        return probe.getsockname()[0]
    finally:
        probe.close()


async def _tcp_probe(host: str, port: int, timeout: float) -> bool:
    """TCP connect 探测端口是否开放。"""
    try:
        _, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port), timeout=timeout
        )
        writer.close()
        await writer.wait_closed()
        return True
    except (OSError, asyncio.TimeoutError):
        return False
