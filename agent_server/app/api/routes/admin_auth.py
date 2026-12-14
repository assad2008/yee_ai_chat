"""Admin login, first-run setup, session and password endpoints.

中文说明：管理后台的首次初始化、登录/登出、登录态查询、会话 Cookie 写入
与密码修改。
"""
from __future__ import annotations

import hmac
import logging
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Request, Response

from ...core.admin_auth import (
    ADMIN_COOKIE_NAME,
    AdminAuthError,
    AdminStore,
)
from ...core.settings import Settings
from ...core.version import SERVICE_VERSION
from ..dependencies import get_admin_store, get_settings, require_admin

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/admin/auth", tags=["admin-auth"])


def _client_ip(request: Request) -> str:
    """取客户端 IP：部署在反向代理后时使用 X-Forwarded-For 的首个地址。"""
    forwarded = request.headers.get("x-forwarded-for", "")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else ""


def _is_https(request: Request, settings: Settings) -> bool:
    """Decide whether the browser itself is on HTTPS.

    A proxy may set ``X-Forwarded-Proto: https`` while the page is actually
    served over HTTP; browsers reject ``Secure`` cookies in that case, so the
    login would not stick.  The browser's own Origin header is the most
    reliable signal.  ``ADMIN_COOKIE_SECURE`` can override the decision.

    中文说明：优先看浏览器自带 Origin 的协议；没有 Origin 时才参考
    ``X-Forwarded-Proto``。代理声明 https 而页面实际是 http 时，浏览器会
    丢弃 Secure Cookie，导致登录状态无法保存。
    """
    mode = (settings.admin_cookie_secure or "auto").strip().lower()
    if mode in {"always", "true", "1", "yes", "on"}:
        return True
    if mode in {"never", "false", "0", "no", "off"}:
        return False

    origin = request.headers.get("origin")
    if origin:
        try:
            parsed = urlsplit(origin)
            if parsed.scheme in {"http", "https"}:
                return parsed.scheme == "https"
        except ValueError:
            pass

    proto = request.headers.get("x-forwarded-proto", "")
    if proto:
        return proto.split(",")[0].strip().lower() == "https"
    return request.url.scheme == "https"


def _set_session_cookie(
    response: Response,
    token: str,
    settings: Settings,
    request: Request,
) -> None:
    """写入 HttpOnly 会话 Cookie，SameSite=Lax，HTTPS 下附加 Secure。"""
    response.set_cookie(
        key=ADMIN_COOKIE_NAME,
        value=token,
        # Cookie 有效期与会话 TTL 一致，单位由配置统一为秒。
        max_age=int(settings.admin_session_ttl_s),
        # HttpOnly 阻止脚本读取令牌，SameSite=Lax 缓解跨站请求伪造。
        httponly=True,
        samesite="lax",
        # 是否加 Secure 取决于浏览器实际协议，避免 HTTP 页面写不进 Cookie。
        secure=_is_https(request, settings),
        path="/",
    )


def _clear_session_cookie(response: Response) -> None:
    response.delete_cookie(ADMIN_COOKIE_NAME, path="/")


async def _json_body(request: Request) -> dict:
    """解析 JSON 请求体，要求顶层必须是对象。"""
    try:
        payload = await request.json()
    except Exception as exc:
        raise HTTPException(status_code=400, detail="请求体不是有效的 JSON") from exc
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="请求体必须是 JSON 对象")
    return payload


async def _new_session(
    request: Request,
    response: Response,
    store: AdminStore,
    settings: Settings,
    user: dict,
) -> str:
    """创建服务端会话、写入 Cookie 并返回会话令牌。"""
    token = store.create_session(
        int(user["id"]),
        ttl_s=settings.admin_session_ttl_s,
        idle_s=settings.admin_session_idle_s,
        ip=_client_ip(request),
        user_agent=request.headers.get("user-agent", ""),
    )
    _set_session_cookie(response, token, settings, request)
    return token


@router.get("/status")
async def auth_status(
    request: Request,
    settings: Settings = Depends(get_settings),
    store: AdminStore = Depends(get_admin_store),
):
    """Public bootstrap/authentication status used by the login page.

    中文说明：登录页据此判断是否需要初始化、是否已登录，以及旧版 Token
    是否可作为初始化凭据。
    """
    token = request.cookies.get(ADMIN_COOKIE_NAME, "")
    user = store.get_session(token) if token else None
    return {
        "ok": True,
        "initialized": store.has_users(),
        "authenticated": user is not None,
        "setup_requires_token": bool(settings.admin_token),
        "legacy_token_enabled": bool(settings.admin_token),
        "version": SERVICE_VERSION,
    }


@router.post("/setup")
async def setup(
    request: Request,
    response: Response,
    settings: Settings = Depends(get_settings),
    store: AdminStore = Depends(get_admin_store),
):
    """首次初始化超级管理员；已初始化时返回 409。"""
    if store.has_users():
        # 初始化只允许一次，避免重复调用覆盖已有账号体系。
        raise HTTPException(status_code=409, detail="管理员已初始化，请直接登录")
    payload = await _json_body(request)
    client_ip = _client_ip(request)
    # 初始化尝试与登录共用限流表，用特殊用户名隔离出独立的计数键。
    setup_key = store.login_key(client_ip, "#setup#")

    remaining = store.login_locked(setup_key)
    if remaining > 0:
        # 剩余秒数向上取整到分钟，避免提示“请 0 分钟后再试”。
        raise HTTPException(
            status_code=429,
            detail=f"尝试次数过多，请 {max(1, (remaining + 59) // 60)} 分钟后再试",
            headers={"Retry-After": str(remaining)},
        )

    if settings.admin_token:
        # 配置了旧管理 Token 时，初始化也必须提供完全一致的 Token。
        supplied = str(payload.get("admin_token") or "")
        if not supplied or not hmac.compare_digest(
            supplied.encode("utf-8"), settings.admin_token.encode("utf-8")
        ):
            # 记录一次失败；达到阈值后本次响应直接返回 429 与剩余锁定时长。
            locked_for = store.record_login_failure(
                setup_key,
                max_failures=settings.admin_login_max_failures,
                lock_s=settings.admin_login_lock_s,
            )
            store.audit(
                "setup_failed",
                username=str(payload.get("username") or "")[:64],
                detail="旧管理 Token 不正确",
                ip=client_ip,
            )
            if locked_for > 0:
                raise HTTPException(
                    status_code=429,
                    detail=f"尝试次数过多，请 {max(1, (locked_for + 59) // 60)} 分钟后再试",
                    headers={"Retry-After": str(locked_for)},
                )
            raise HTTPException(status_code=403, detail="旧管理 Token 不正确")

    username = str(payload.get("username") or "").strip()
    password = str(payload.get("password") or "")
    try:
        user = store.bootstrap(username, password)
    except AdminAuthError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if user is None:
        # 并发初始化时，其他请求可能已抢先创建管理员。
        raise HTTPException(status_code=409, detail="管理员已初始化，请直接登录")

    # 初始化成功后清除该来源的失败计数。
    store.clear_login_failures(setup_key)
    await _new_session(request, response, store, settings, user)
    logger.info(
        "admin setup ok: user=%s secure_cookie=%s host=%r origin=%r",
        user["username"],
        _is_https(request, settings),
        request.headers.get("host", ""),
        request.headers.get("origin", ""),
    )
    store.audit(
        "setup",
        username=user["username"],
        role=user["role"],
        detail="初始化超级管理员",
        ip=client_ip,
    )
    logger.info("admin initialized via web setup: %s", user["username"])
    return {"ok": True, "user": user}


@router.post("/login")
async def login(
    request: Request,
    response: Response,
    settings: Settings = Depends(get_settings),
    store: AdminStore = Depends(get_admin_store),
):
    """账号密码登录，成功后写入会话 Cookie。"""
    payload = await _json_body(request)
    username = str(payload.get("username") or "").strip()
    password = str(payload.get("password") or "")
    if not username or not password:
        raise HTTPException(status_code=400, detail="请输入用户名和密码")

    client_ip = _client_ip(request)
    # 限流键由客户端 IP 与用户名共同组成，锁定仅影响这一组合。
    key = store.login_key(client_ip, username)
    remaining = store.login_locked(key)
    if remaining > 0:
        raise HTTPException(
            status_code=429,
            detail=f"尝试次数过多，请 {max(1, (remaining + 59) // 60)} 分钟后再试",
            headers={"Retry-After": str(remaining)},
        )

    user = store.verify_credentials(username, password)
    if user is None:
        # 失败次数达到阈值时，本次响应转为 429 并附带 Retry-After 头。
        locked_for = store.record_login_failure(
            key,
            max_failures=settings.admin_login_max_failures,
            lock_s=settings.admin_login_lock_s,
        )
        store.audit(
            "login_failed",
            username=username,
            detail="用户名或密码不正确",
            ip=client_ip,
        )
        if locked_for > 0:
            raise HTTPException(
                status_code=429,
                detail=f"尝试次数过多，请 {max(1, (locked_for + 59) // 60)} 分钟后再试",
                headers={"Retry-After": str(locked_for)},
            )
        # 普通失败统一返回 401，不区分“用户不存在”与“密码错误”。
        raise HTTPException(status_code=401, detail="用户名或密码不正确")

    # 登录成功后清除失败计数，并更新最近登录时间。
    store.clear_login_failures(key)
    store.mark_login(int(user["id"]))
    # 重新读取用户，确保返回的资料字段是最新的。
    user = store.get_user(int(user["id"])) or user
    await _new_session(request, response, store, settings, user)
    logger.info(
        "admin login ok: user=%s secure_cookie=%s host=%r origin=%r",
        user["username"],
        _is_https(request, settings),
        request.headers.get("host", ""),
        request.headers.get("origin", ""),
    )
    store.audit(
        "login_success",
        username=user["username"],
        role=user["role"],
        ip=client_ip,
    )
    return {"ok": True, "user": user}


@router.post("/logout")
async def logout(
    request: Request,
    response: Response,
    admin: dict = Depends(require_admin),
    store: AdminStore = Depends(get_admin_store),
):
    """登出：删除服务端会话并清除浏览器 Cookie。"""
    token = request.cookies.get(ADMIN_COOKIE_NAME, "")
    if token:
        store.delete_session(token)
    # 即使 Cookie 缺失也清除浏览器端残留，保证登出幂等。
    _clear_session_cookie(response)
    store.audit(
        "logout",
        username=admin.get("username", ""),
        role=admin.get("role", ""),
        ip=_client_ip(request),
    )
    return {"ok": True}


@router.get("/me")
async def me(
    admin: dict = Depends(require_admin),
    store: AdminStore = Depends(get_admin_store),
):
    """返回当前登录管理员信息，不含服务端内部字段。"""
    # session_hash 属于服务端内部字段，不下发给前端。
    user = {key: value for key, value in admin.items() if key != "session_hash"}
    return {
        "ok": True,
        "initialized": store.has_users(),
        "legacy_token": admin.get("via") == "token",
        "user": user,
    }


@router.post("/password")
async def change_password(
    request: Request,
    admin: dict = Depends(require_admin),
    store: AdminStore = Depends(get_admin_store),
):
    """修改当前账号密码，成功后保留当前会话、使其他会话失效。"""
    user_id = int(admin.get("id") or 0)
    if user_id <= 0:
        # 旧版 Token 没有账号实体，无法走账号改密流程。
        raise HTTPException(status_code=400, detail="旧版 Token 不支持修改密码")
    payload = await _json_body(request)
    old_password = str(payload.get("old_password") or "")
    new_password = str(payload.get("new_password") or "")
    try:
        store.change_password(user_id, old_password, new_password)
    except AdminAuthError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    # Keep the current browser logged in, drop other sessions.
    # 改密后保留当前浏览器会话，其他设备上的会话全部失效。
    current = request.cookies.get(ADMIN_COOKIE_NAME, "")
    store.delete_user_sessions(user_id, keep_token=current)
    store.audit(
        "password_changed",
        username=admin.get("username", ""),
        role=admin.get("role", ""),
        ip=_client_ip(request),
    )
    return {"ok": True}
