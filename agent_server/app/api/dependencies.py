"""FastAPI dependencies shared by the routers."""
from __future__ import annotations

import hmac

from fastapi import Cookie, Depends, Header, HTTPException, Query, Request

from ..core.admin_auth import ADMIN_COOKIE_NAME, AdminStore
from ..core.devices import DeviceStore
from ..core.prompt_presets import PromptPresetStore
from ..core.settings import Settings
from ..core.store import SessionStore
from .security import authenticate_device, extract_token


def get_settings(request: Request) -> Settings:
    return request.app.state.settings


def get_store(request: Request) -> SessionStore:
    return request.app.state.store


def get_device_store(request: Request) -> DeviceStore:
    return request.app.state.devices


def get_admin_store(request: Request) -> AdminStore:
    return request.app.state.admin


def get_prompt_presets(request: Request) -> PromptPresetStore:
    return request.app.state.prompt_presets


async def require_device_http(
    request: Request,
    authorization: str | None = Header(default=None),
    token: str | None = Query(default=None),
) -> dict | None:
    """Authenticate a device HTTP request and attach the device row."""
    settings = request.app.state.settings
    devices: DeviceStore = request.app.state.devices
    device, error = authenticate_device(
        settings, devices, extract_token(token, authorization)
    )
    if error:
        detail = "device disabled" if error == "device_disabled" else "invalid device token"
        raise HTTPException(status_code=401, detail=detail)
    request.state.device = device
    return device


def _legacy_token_ok(settings: Settings, token: str | None) -> bool:
    if not settings.admin_token or not token:
        return False
    return hmac.compare_digest(
        token.encode("utf-8"), settings.admin_token.encode("utf-8")
    )


async def require_admin(
    request: Request,
    x_admin_token: str | None = Header(default=None),
    bk_admin_session: str | None = Cookie(default=None, alias=ADMIN_COOKIE_NAME),
) -> dict:
    """Authenticate an admin request via cookie session or legacy token.

    The browser uses the HttpOnly session cookie.  ``X-Admin-Token`` remains
    available to old scripts while users migrate to real accounts.
    """
    settings = request.app.state.settings
    store: AdminStore = request.app.state.admin

    if bk_admin_session:
        user = store.get_session(bk_admin_session)
        if user is not None:
            request.state.admin_user = user
            return user

    if _legacy_token_ok(settings, x_admin_token):
        user = {
            "id": 0,
            "username": "legacy-token",
            "role": "superadmin",
            "display_name": "旧版 Token",
            "via": "token",
        }
        request.state.admin_user = user
        return user

    if not store.has_users() and not settings.admin_token:
        raise HTTPException(status_code=403, detail="管理后台尚未初始化")
    raise HTTPException(status_code=401, detail="请先登录")


def require_roles(*roles: str):
    """Dependency factory that additionally checks the account role."""
    allowed = frozenset(roles)

    async def dependency(admin: dict = Depends(require_admin)) -> dict:
        if admin.get("role") not in allowed:
            raise HTTPException(status_code=403, detail="当前账号没有此操作权限")
        return admin

    return dependency
