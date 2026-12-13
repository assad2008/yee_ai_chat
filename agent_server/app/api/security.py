"""Shared token checks for the device and admin APIs."""
from __future__ import annotations

from ..core.devices import DeviceStore
from ..core.settings import Settings


def token_ok(settings: Settings, token: str) -> bool:
    """Legacy helper kept for scripts that only check the env token list."""
    if not settings.require_device_token or not settings.device_tokens:
        return True
    import hmac

    return any(
        hmac.compare_digest(token.encode("utf-8"), expected.encode("utf-8"))
        for expected in settings.device_tokens
    )


def extract_token(query_token: str | None, authorization: str | None) -> str:
    if query_token:
        return query_token.strip()
    if authorization and authorization.lower().startswith("bearer "):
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
    """
    value = str(token or "").strip()
    if value:
        device = devices.find_by_token(value)
        if device is not None:
            if not device["enabled"]:
                return None, "device_disabled"
            return device, ""

    if not settings.require_device_token:
        return None, ""
    return None, "invalid_token"


def device_id_for_session(device: dict | None, fallback: str) -> str:
    if device is not None:
        return str(device.get("device_id") or fallback)
    return fallback
