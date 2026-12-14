"""Shared token checks for the device and admin APIs.

中文说明：设备接口与后台接口共用的令牌提取、校验与设备身份解析工具。
"""
from __future__ import annotations

from ..core.devices import DeviceStore
from ..core.settings import Settings


def token_ok(settings: Settings, token: str) -> bool:
    """Legacy helper kept for scripts that only check the env token list.

    中文说明：未开启强制设备令牌时直接放行，否则逐项做常量时间比较。
    """
    if not settings.require_device_token or not settings.device_tokens:
        # 开发模式：未开启强制令牌或尚未配置令牌列表，一律视为通过。
        return True
    import hmac

    return any(
        # 常量时间比较，避免通过响应耗时逐字节猜测令牌。
        hmac.compare_digest(token.encode("utf-8"), expected.encode("utf-8"))
        for expected in settings.device_tokens
    )


def extract_token(query_token: str | None, authorization: str | None) -> str:
    """从查询参数或 Authorization 头提取设备令牌，查询参数优先。"""
    if query_token:
        return query_token.strip()
    if authorization and authorization.lower().startswith("bearer "):
        # "bearer " 前缀固定 7 个字符，切片后得到令牌本体。
        return authorization[7:].strip()
    return ""


def authenticate_device(
    settings: Settings, devices: DeviceStore, token: str
) -> tuple[dict | None, str]:
    """Resolve a request token to a device row.

    Returns ``(device, error)`` where ``error`` is ``""``, ``"invalid_token"``
    or ``"device_disabled"``.  A ``None`` device with no error means the
    service is running in development mode (``REQUIRE_DEVICE_TOKEN=0`` or no
    devices configured yet), matching the old ``DEVICE_TOKENS`` behaviour.

    中文说明：先按令牌匹配已注册设备并检查启用状态；未开启强制令牌时允许
    匿名接入，此时返回 ``(None, "")``。
    """
    value = str(token or "").strip()
    if value:
        device = devices.find_by_token(value)
        if device is not None:
            # 令牌有效但设备被管理员停用时，返回专用错误码。
            if not device["enabled"]:
                return None, "device_disabled"
            return device, ""

    if not settings.require_device_token:
        # 未开启强制令牌：没有匹配设备也放行，兼容开发板调试场景。
        return None, ""
    return None, "invalid_token"


def device_id_for_session(device: dict | None, fallback: str) -> str:
    """返回会话使用的设备 ID，匿名连接回退到客户端标签。"""
    if device is not None:
        return str(device.get("device_id") or fallback)
    return fallback
