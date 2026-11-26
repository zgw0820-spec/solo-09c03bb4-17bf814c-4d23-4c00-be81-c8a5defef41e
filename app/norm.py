"""地址字段规范化：MAC / ESI / VNI / VTEP IP。

所有进入存储层的标识都先变成统一的规范字符串，避免
``aaaa-bbbb-cccc`` 与 ``aa:aa:...`` 被当成两个对象。
"""
from __future__ import annotations

import ipaddress
import re

_HEX = re.compile(r"^[0-9a-f]+$")
MAC_LEN = 12
ESI_BYTES = 10
ESI_LEN = ESI_BYTES * 2  # 20 个十六进制字符


class NormalizeError(ValueError):
    """输入标识无法解析。"""


def normalize_mac(value: object) -> str:
    if not isinstance(value, str):
        raise NormalizeError(f"MAC 必须是字符串，收到 {type(value).__name__}")
    raw = value.strip().lower()
    if not raw:
        raise NormalizeError("MAC 为空")

    # Cisco 风格：xxxx.xxxx.xxxx
    dotted = raw.split(".")
    if len(dotted) == 3 and all(len(p) == 4 for p in dotted):
        hexpart = "".join(dotted)
    else:
        hexpart = raw.replace(":", "").replace("-", "").replace(".", "")

    if len(hexpart) != MAC_LEN or not _HEX.fullmatch(hexpart):
        raise NormalizeError(f"非法 MAC 地址: {value!r}")
    return ":".join(hexpart[i : i + 2] for i in range(0, MAC_LEN, 2))


def normalize_esi(value: object) -> str:
    if isinstance(value, int):
        value = str(value)
    if not isinstance(value, str):
        raise NormalizeError(f"ESI 必须是字符串，收到 {type(value).__name__}")
    raw = value.strip().lower()
    if raw in {"0", "zero", "0x0"}:
        return ":".join(["00"] * ESI_BYTES)

    raw = raw.replace("-", ":")
    parts = raw.split(":")
    if len(parts) == 1:
        hexpart = parts[0]
        if len(hexpart) != ESI_LEN or not _HEX.fullmatch(hexpart):
            raise NormalizeError(f"非法 ESI（需要 {ESI_BYTES} 字节）: {value!r}")
        byte_parts = [hexpart[i : i + 2] for i in range(0, ESI_LEN, 2)]
    else:
        if len(parts) != ESI_BYTES or any(
            len(p) != 2 or not _HEX.fullmatch(p) for p in parts
        ):
            raise NormalizeError(f"非法 ESI（需要 {ESI_BYTES} 个冒号分隔字节）: {value!r}")
        byte_parts = parts

    return ":".join(byte_parts)


def normalize_vni(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        # 不静默把 "abc" 转成 int；数字字符串由 pydantic 处理
        raise NormalizeError(f"VNI 必须是整数，收到 {value!r}")
    if not 0 <= value <= 0xFFFFFF:
        raise NormalizeError(f"VNI 超出 24-bit 范围: {value}")
    return value


def normalize_ip(value: object) -> str:
    if not isinstance(value, str):
        raise NormalizeError(f"VTEP 地址必须是字符串，收到 {type(value).__name__}")
    raw = value.strip()
    try:
        return ipaddress.ip_address(raw).compressed
    except ValueError as exc:
        raise NormalizeError(f"非法 IP 地址: {value!r}") from exc


def normalize_ipv4(value: object) -> str:
    """规范代理 ARP 目标 / Type-2 携带的终端 IPv4 地址。

    只接受 IPv4；EVPN Type-2 的 IPv6 部分不在本演练范围，显式拒收。
    返回规范点分字符串（例如把 ``10.00.0.1`` 归一为 ``10.0.0.1``）。
    """
    if not isinstance(value, str):
        raise NormalizeError(f"IPv4 地址必须是字符串，收到 {type(value).__name__}")
    raw = value.strip()
    try:
        addr = ipaddress.IPv4Address(raw)
    except ValueError as exc:
        raise NormalizeError(f"非法 IPv4 地址（不支持 IPv6）: {value!r}") from exc
    return str(addr)
