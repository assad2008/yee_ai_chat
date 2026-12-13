"""Admin login, first-run setup, session and password endpoints."""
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
    response.set_cookie(
        key=ADMIN_COOKIE_NAME,
        value=token,
        max_age=int(settings.admin_session_ttl_s),
        httponly=True,
        samesite="lax",
        secure=_is_https(request, settings),
        path="/",
    )


def _clear_session_cookie(response: Response) -> None:
    response.delete_cookie(ADMIN_COOKIE_NAME, path="/")


async def _json_body(request: Request) -> dict:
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
    """Public bootstrap/authentication status used by the login page."""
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
    if store.has_users():
        raise HTTPException(status_code=409, detail="管理员已初始化，请直接登录")
    payload = await _json_body(request)
    client_ip = _client_ip(request)
    setup_key = store.login_key(client_ip, "#setup#")

    remaining = store.login_locked(setup_key)
    if remaining > 0:
        raise HTTPException(
            status_code=429,
            detail=f"尝试次数过多，请 {max(1, (remaining + 59) // 60)} 分钟后再试",
            headers={"Retry-After": str(remaining)},
        )

    if settings.admin_token:
        supplied = str(payload.get("admin_token") or "")
        if not supplied or not hmac.compare_digest(
            supplied.encode("utf-8"), settings.admin_token.encode("utf-8")
        ):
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
        raise HTTPException(status_code=409, detail="管理员已初始化，请直接登录")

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
    payload = await _json_body(request)
    username = str(payload.get("username") or "").strip()
    password = str(payload.get("password") or "")
    if not username or not password:
        raise HTTPException(status_code=400, detail="请输入用户名和密码")

    client_ip = _client_ip(request)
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
        raise HTTPException(status_code=401, detail="用户名或密码不正确")

    store.clear_login_failures(key)
    store.mark_login(int(user["id"]))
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
    token = request.cookies.get(ADMIN_COOKIE_NAME, "")
    if token:
        store.delete_session(token)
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
    user_id = int(admin.get("id") or 0)
    if user_id <= 0:
        raise HTTPException(status_code=400, detail="旧版 Token 不支持修改密码")
    payload = await _json_body(request)
    old_password = str(payload.get("old_password") or "")
    new_password = str(payload.get("new_password") or "")
    try:
        store.change_password(user_id, old_password, new_password)
    except AdminAuthError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    # Keep the current browser logged in, drop other sessions.
    current = request.cookies.get(ADMIN_COOKIE_NAME, "")
    store.delete_user_sessions(user_id, keep_token=current)
    store.audit(
        "password_changed",
        username=admin.get("username", ""),
        role=admin.get("role", ""),
        ip=_client_ip(request),
    )
    return {"ok": True}
