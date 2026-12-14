"""FastAPI dependencies shared by the routers.

中文说明：各路由共享的依赖注入，负责从 app.state 取共享实例并完成设备与
管理员鉴权。
"""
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
    # 以下依赖都直接取 app.state 中启动时创建的对象，避免每次请求重新初始化。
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
    """Authenticate a device HTTP request and attach the device row.

    中文说明：从 ``?token=`` 或 ``Authorization`` 头提取设备令牌，鉴权成功后
    把设备记录挂到 ``request.state.device`` 供后续处理函数复用。
    """
    settings = request.app.state.settings
    devices: DeviceStore = request.app.state.devices
    device, error = authenticate_device(
        settings, devices, extract_token(token, authorization)
    )
    if error:
        # 设备被停用与令牌无效都返回 401，仅通过提示文案区分原因。
        detail = "device disabled" if error == "device_disabled" else "invalid device token"
        raise HTTPException(status_code=401, detail=detail)
    request.state.device = device
    return device


def _legacy_token_ok(settings: Settings, token: str | None) -> bool:
    """旧版管理 Token 校验：两端都配置时才比较，空值一律拒绝。"""
    if not settings.admin_token or not token:
        return False
    # 常量时间比较，避免通过响应耗时逐字节猜测管理令牌。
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

    中文说明：优先用 HttpOnly 会话 Cookie 识别登录用户，其次回退到旧版
    ``X-Admin-Token``；两者都不可用时按初始化状态区分 401 与 403。
    """
    settings = request.app.state.settings
    store: AdminStore = request.app.state.admin

    if bk_admin_session:
        # 浏览器登录态：Cookie 中是服务端生成的随机会话令牌。
        user = store.get_session(bk_admin_session)
        if user is not None:
            request.state.admin_user = user
            return user

    if _legacy_token_ok(settings, x_admin_token):
        # 旧版 Token 没有真实账号，用 id=0 标记并按超级管理员处理。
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
        # 从未初始化账号且未配置旧 Token 时，引导调用方先完成初始化。
        raise HTTPException(status_code=403, detail="管理后台尚未初始化")
    raise HTTPException(status_code=401, detail="请先登录")


def require_roles(*roles: str):
    """Dependency factory that additionally checks the account role.

    中文说明：先复用 require_admin 完成登录鉴权，再校验角色白名单，
    不满足时返回 403。
    """
    allowed = frozenset(roles)

    async def dependency(admin: dict = Depends(require_admin)) -> dict:
        # 角色不在白名单内视为越权，提示文案不暴露具体角色。
        if admin.get("role") not in allowed:
            raise HTTPException(status_code=403, detail="当前账号没有此操作权限")
        return admin

    return dependency
