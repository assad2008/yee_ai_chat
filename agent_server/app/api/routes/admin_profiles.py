"""Admin API for phase-three authorized profiles and personal records."""
from __future__ import annotations

import logging
import math
import sqlite3
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from ...core.admin_auth import AdminStore
from ...core.profile_store import (
    PROFILE_SCOPES,
    ProfileStore,
    ProfileStoreConflict,
    ProfileStoreError,
)
from ...core.settings import Settings
from ...services.profile_memory import learning_summary
from ...services.course_table import normalize_course_metadata
from ..dependencies import get_admin_store, get_settings, require_admin, require_roles

logger = logging.getLogger(__name__)

router = APIRouter()
require_writer = require_roles("superadmin", "operator")


def _store(request: Request) -> ProfileStore:
    store = getattr(request.app.state, "profiles", None)
    if store is None:
        raise HTTPException(status_code=503, detail="个人档案存储尚未初始化")
    return store


def _profile_or_404(store: ProfileStore, profile_id: int) -> dict[str, Any]:
    profile = store.get_profile(profile_id)
    if profile is None:
        raise HTTPException(status_code=404, detail="档案不存在")
    return profile


async def _object(request: Request) -> dict[str, Any]:
    try:
        payload = await request.json()
    except Exception as exc:
        raise HTTPException(status_code=400, detail="invalid JSON body") from exc
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="body must be a JSON object")
    return payload


def _audit(
    request: Request,
    admin_store: AdminStore,
    admin: dict,
    action: str,
    target: str,
    detail: str = "",
) -> None:
    try:
        admin_store.audit(
            action,
            username=admin.get("username", ""),
            role=admin.get("role", ""),
            target=target,
            detail=detail,
            ip=request.client.host if request.client else "",
        )
    except Exception:
        logger.warning("failed to write profile audit entry", exc_info=True)


def _reset_live_sessions(
    request: Request,
    *,
    profile_id: int | None = None,
    device_id: str = "",
    session_key: str = "",
) -> int:
    """Clear in-process context immediately for local live sessions.

    Other workers still converge on the next turn because ``_sync_profile``
    resolves the authoritative SQLite binding before reading anything.
    """
    live = getattr(request.app.state, "live_sessions", {}) or {}
    cleared = 0
    for item in list(live.values()):
        session = item.get("session") if isinstance(item, dict) else None
        reset = getattr(session, "reset_profile_context", None)
        if reset is None:
            continue
        matches = False
        if profile_id is not None and getattr(session, "_profile_id", None) == profile_id:
            matches = True
        if device_id and (
            str(item.get("device_id") or "") == device_id
            or str(getattr(session, "device_id", "")) == device_id
        ):
            matches = True
        if session_key and (
            str(getattr(session, "session_key", "")) == session_key
        ):
            # Session-key rotation on a person switch can replace the key, so
            # only clear the exact current key here (never all device sessions).
            matches = str(getattr(session, "session_key", "")) == session_key
        if matches:
            try:
                reset()
                cleared += 1
            except Exception:
                logger.warning("failed to reset live profile session", exc_info=True)
    return cleared


def _store_error(exc: Exception) -> HTTPException:
    if isinstance(exc, ProfileStoreConflict):
        return HTTPException(status_code=409, detail=str(exc))
    if isinstance(exc, ProfileStoreError):
        return HTTPException(status_code=400, detail=str(exc))
    if isinstance(exc, sqlite3.Error):
        logger.error("profile storage failure", exc_info=True)
        return HTTPException(status_code=503, detail="个人档案存储暂时不可用，请稍后再试")
    logger.exception("unexpected profile operation failure")
    return HTTPException(status_code=500, detail="个人档案操作失败")


def _profile_summary(store: ProfileStore, profile_id: int) -> dict[str, Any]:
    profile = _profile_or_404(store, profile_id)
    return {
        **profile,
        "bindings": store.list_bindings(profile_id=profile_id, include_inactive=False),
        "attempts_count": len(store.list_attempts(profile_id, limit=500)),
        "saves_count": len(store.list_activities(profile_id)),
        "schedule_count": len(
            store.list_schedule_items(profile_id, status="active", limit=200)
        ),
    }


def _reset_all_live_sessions(request: Request) -> int:
    live = getattr(request.app.state, "live_sessions", {}) or {}
    cleared = 0
    for item in list(live.values()):
        session = item.get("session") if isinstance(item, dict) else None
        reset = getattr(session, "reset_profile_context", None)
        if reset is not None:
            try:
                reset()
                cleared += 1
            except Exception:
                logger.warning("failed to reset live profile session", exc_info=True)
    return cleared


@router.get("/admin/api/profiles/online-sessions")
async def admin_profile_online_sessions(
    request: Request,
    _: None = Depends(require_admin),
):
    """List live connections eligible for an administrator-issued binding."""
    live = getattr(request.app.state, "live_sessions", {}) or {}
    sessions: list[dict[str, Any]] = []
    for entry in list(live.values()):
        if not isinstance(entry, dict):
            continue
        session = entry.get("session")
        sessions.append(
            {
                "session_key": str(getattr(session, "session_key", "") or ""),
                "device_id": str(
                    getattr(session, "device_id", entry.get("device_id") or "")
                    or entry.get("device_id")
                    or ""
                ),
                "device_pk": entry.get("device_pk"),
                "started_at": entry.get("started_at"),
                "profile_id": getattr(session, "_profile_id", None),
            }
        )
    return {"ok": True, "sessions": sessions}


@router.post("/admin/api/profiles/cleanup")
async def admin_profiles_cleanup(
    request: Request,
    settings: Settings = Depends(get_settings),
    admin: dict = Depends(require_writer),
    admin_store: AdminStore = Depends(get_admin_store),
):
    """Run expired-grant/binding cleanup and configured retention purge now."""
    store = _store(request)
    payload: dict[str, Any] = {}
    raw_body = await request.body()
    if raw_body.strip():
        try:
            parsed = await request.json()
        except Exception as exc:
            raise HTTPException(status_code=400, detail="invalid JSON body") from exc
        if not isinstance(parsed, dict):
            raise HTTPException(status_code=400, detail="body must be a JSON object")
        payload = parsed
    days_raw = payload.get("days", settings.profile_retention_days)
    try:
        days = int(days_raw)
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail="days must be an integer") from exc
    if not 0 <= days <= 3650:
        raise HTTPException(status_code=400, detail="days must be between 0 and 3650")
    counts = store.purge_expired(retention_days=days)
    reset_count = _reset_all_live_sessions(request)
    _audit(
        request,
        admin_store,
        admin,
        "profile_cleanup_run",
        "profiles",
        f"retention_days={days};sessions_reset={reset_count}",
    )
    return {"ok": True, "days": days, "removed": counts, "sessions_reset": reset_count}


@router.get("/admin/api/profiles")
async def admin_profiles_list(
    request: Request,
    _: None = Depends(require_admin),
):
    store = _store(request)
    profiles = store.list_profiles()
    for item in profiles:
        item["bindings"] = store.list_bindings(
            profile_id=item["id"], include_inactive=False
        )
    return {
        "ok": True,
        "profiles": profiles,
        "scopes": list(PROFILE_SCOPES),
    }


@router.post("/admin/api/profiles")
async def admin_profiles_create(
    request: Request,
    admin: dict = Depends(require_writer),
    admin_store: AdminStore = Depends(get_admin_store),
):
    store = _store(request)
    payload = await _object(request)
    if "enabled" in payload and not isinstance(payload["enabled"], bool):
        raise HTTPException(status_code=400, detail="enabled must be a boolean")
    try:
        profile = store.create_profile(
            payload.get("alias"),
            str(payload.get("stage_id") or ""),
            enabled=payload.get("enabled", True),
        )
    except Exception as exc:
        raise _store_error(exc) from exc
    _audit(request, admin_store, admin, "profile_created", f"profile:{profile['id']}")
    return {"ok": True, "profile": profile}


@router.patch("/admin/api/profiles/{profile_id}")
async def admin_profiles_update(
    profile_id: int,
    request: Request,
    admin: dict = Depends(require_writer),
    admin_store: AdminStore = Depends(get_admin_store),
):
    store = _store(request)
    _profile_or_404(store, profile_id)
    payload = await _object(request)
    kwargs: dict[str, Any] = {}
    if "alias" in payload:
        kwargs["alias"] = payload.get("alias")
    if "stage_id" in payload:
        kwargs["stage_id"] = str(payload.get("stage_id") or "")
    if "enabled" in payload:
        if not isinstance(payload["enabled"], bool):
            raise HTTPException(status_code=400, detail="enabled must be a boolean")
        kwargs["enabled"] = payload["enabled"]
    try:
        updated = store.update_profile(profile_id, **kwargs)
    except Exception as exc:
        raise _store_error(exc) from exc
    _reset_live_sessions(request, profile_id=profile_id)
    _audit(
        request,
        admin_store,
        admin,
        "profile_updated",
        f"profile:{profile_id}",
        "fields=" + ",".join(sorted(kwargs)),
    )
    return {"ok": True, "profile": updated}


@router.delete("/admin/api/profiles/{profile_id}")
async def admin_profiles_delete(
    profile_id: int,
    request: Request,
    admin: dict = Depends(require_writer),
    admin_store: AdminStore = Depends(get_admin_store),
):
    store = _store(request)
    _profile_or_404(store, profile_id)
    try:
        deleted = store.delete_profile(profile_id)
    except Exception as exc:
        raise _store_error(exc) from exc
    _reset_live_sessions(request, profile_id=profile_id)
    _audit(request, admin_store, admin, "profile_deleted", f"profile:{profile_id}")
    return {"ok": deleted}


@router.post("/admin/api/profiles/{profile_id}/permissions")
async def admin_profiles_permissions(
    profile_id: int,
    request: Request,
    admin: dict = Depends(require_writer),
    admin_store: AdminStore = Depends(get_admin_store),
):
    store = _store(request)
    _profile_or_404(store, profile_id)
    payload = await _object(request)
    scopes: list[str] = []
    if "scope" in payload:
        scopes.append(str(payload.get("scope") or ""))
    raw_scopes = payload.get("scopes")
    if isinstance(raw_scopes, list):
        scopes.extend(str(item) for item in raw_scopes)
    if not scopes:
        raise HTTPException(status_code=400, detail="需要 scope 或 scopes")
    enabled = payload.get("enabled", True)
    if not isinstance(enabled, bool):
        raise HTTPException(status_code=400, detail="enabled must be a boolean")
    expires_at = payload.get("expires_at")
    applied: dict[str, bool] = {}
    try:
        for scope in dict.fromkeys(scopes):
            applied[scope] = store.set_permission(
                profile_id, scope, enabled=enabled, expires_at=expires_at
            )
    except Exception as exc:
        raise _store_error(exc) from exc
    _reset_live_sessions(request, profile_id=profile_id)
    _audit(
        request,
        admin_store,
        admin,
        "profile_permissions_updated",
        f"profile:{profile_id}",
        "scopes=" + ",".join(applied) + f";enabled={enabled}",
    )
    return {
        "ok": True,
        "profile_id": profile_id,
        "permissions": store.permissions(profile_id),
        "denied": sorted(k for k, ok in applied.items() if not ok),
    }


@router.post("/admin/api/profiles/{profile_id}/bind")
async def admin_profiles_bind(
    profile_id: int,
    request: Request,
    settings: Settings = Depends(get_settings),
    admin: dict = Depends(require_writer),
    admin_store: AdminStore = Depends(get_admin_store),
):
    store = _store(request)
    _profile_or_404(store, profile_id)
    payload = await _object(request)
    device_id = str(payload.get("device_id") or "").strip()
    session_key = str(payload.get("session_key") or "").strip()
    if not device_id and not session_key:
        raise HTTPException(status_code=400, detail="需要 device_id 或 session_key")
    try:
        ttl_s = float(
            payload.get("ttl_s")
            if payload.get("ttl_s") is not None
            else settings.profile_binding_ttl_s
        )
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail="ttl_s must be a number") from exc
    if not math.isfinite(ttl_s) or not 1.0 <= ttl_s <= 86400.0:
        raise HTTPException(status_code=400, detail="ttl_s must be between 1 and 86400")
    try:
        binding = store.activate_binding(
            profile_id,
            device_id=device_id,
            session_key=session_key,
            ttl_s=ttl_s,
            created_by=str(admin.get("username") or ""),
        )
    except Exception as exc:
        raise _store_error(exc) from exc
    _reset_live_sessions(
        request,
        device_id=device_id,
        session_key=session_key,
    )
    _audit(
        request,
        admin_store,
        admin,
        "profile_bound",
        f"profile:{profile_id}",
        f"binding:{binding['id']}",
    )
    return {"ok": True, "binding": binding}


@router.post("/admin/api/profiles/{profile_id}/unbind")
async def admin_profiles_unbind(
    profile_id: int,
    request: Request,
    admin: dict = Depends(require_writer),
    admin_store: AdminStore = Depends(get_admin_store),
):
    store = _store(request)
    _profile_or_404(store, profile_id)
    try:
        count = store.revoke_bindings(profile_id=profile_id)
    except Exception as exc:
        raise _store_error(exc) from exc
    _reset_live_sessions(request, profile_id=profile_id)
    _audit(request, admin_store, admin, "profile_unbound", f"profile:{profile_id}")
    return {"ok": True, "revoked": count}


@router.post("/admin/api/profile-bindings/{binding_id}/revoke")
async def admin_binding_revoke(
    binding_id: int,
    request: Request,
    admin: dict = Depends(require_writer),
    admin_store: AdminStore = Depends(get_admin_store),
):
    store = _store(request)
    matches = [item for item in store.list_bindings(include_inactive=True) if item["id"] == binding_id]
    if not matches:
        raise HTTPException(status_code=404, detail="绑定不存在")
    binding = matches[0]
    try:
        count = store.revoke_bindings(binding_id=binding_id)
    except Exception as exc:
        raise _store_error(exc) from exc
    _reset_live_sessions(
        request,
        profile_id=binding["profile_id"],
        device_id=binding.get("device_id") or "",
        session_key=binding.get("session_key") or "",
    )
    _audit(
        request,
        admin_store,
        admin,
        "profile_binding_revoked",
        f"binding:{binding_id}",
    )
    return {"ok": True, "revoked": count}


@router.get("/admin/api/profiles/{profile_id}/memory")
async def admin_profile_memory(
    profile_id: int,
    request: Request,
    settings: Settings = Depends(get_settings),
    _: None = Depends(require_admin),
):
    store = _store(request)
    profile = _profile_or_404(store, profile_id)
    attempts = store.list_attempts(profile_id, limit=100)
    schedules = store.list_schedule_items(profile_id, status=None, limit=200)
    return {
        "ok": True,
        "profile": profile,
        "bindings": store.list_bindings(profile_id=profile_id, include_inactive=False),
        "preferences": store.list_preferences(profile_id),
        "learning": {
            "attempts_count": len(attempts),
            "attempts": attempts,
            "summary": learning_summary(
                store, profile_id, timezone_name=settings.timezone
            ),
        },
        "stories": store.list_activities(profile_id),
        "schedule": schedules,
        "retention_note": "原始录音、完整对话和未授权内容不在本档案存储中。",
    }


@router.get("/admin/api/profiles/{profile_id}/export")
async def admin_profile_export(
    profile_id: int,
    request: Request,
    admin: dict = Depends(require_admin),
    admin_store: AdminStore = Depends(get_admin_store),
):
    store = _store(request)
    _profile_or_404(store, profile_id)
    exported = store.export_profile(profile_id)
    if exported is None:
        raise HTTPException(status_code=404, detail="档案不存在")
    _audit(
        request,
        admin_store,
        admin,
        "profile_exported",
        f"profile:{profile_id}",
    )
    return {"ok": True, **exported}


@router.delete("/admin/api/profiles/{profile_id}/memory")
async def admin_profile_memory_clear(
    profile_id: int,
    request: Request,
    scope: str = Query(default="", max_length=120),
    admin: dict = Depends(require_writer),
    admin_store: AdminStore = Depends(get_admin_store),
):
    store = _store(request)
    _profile_or_404(store, profile_id)
    raw = [item.strip() for item in scope.split(",") if item.strip()]
    if not raw or raw == ["all"]:
        scopes: tuple[str, ...] = PROFILE_SCOPES
    else:
        scopes = tuple(raw)
    try:
        removed = store.clear_profile_data(profile_id, scopes=scopes)
    except Exception as exc:
        raise _store_error(exc) from exc
    _reset_live_sessions(request, profile_id=profile_id)
    _audit(
        request,
        admin_store,
        admin,
        "profile_memory_cleared",
        f"profile:{profile_id}",
        "scopes=" + ",".join(scopes),
    )
    return {"ok": True, "profile_id": profile_id, "removed": removed}


@router.put("/admin/api/profiles/{profile_id}/preferences/{key}")
async def admin_preference_set(
    profile_id: int,
    key: str,
    request: Request,
    admin: dict = Depends(require_writer),
    admin_store: AdminStore = Depends(get_admin_store),
):
    store = _store(request)
    _profile_or_404(store, profile_id)
    payload = await _object(request)
    if "value" not in payload:
        raise HTTPException(status_code=400, detail="缺少 value")
    try:
        result = store.set_preference(
            profile_id,
            key,
            payload.get("value"),
            expires_at=payload.get("expires_at"),
        )
    except Exception as exc:
        raise _store_error(exc) from exc
    _reset_live_sessions(request, profile_id=profile_id)
    _audit(
        request,
        admin_store,
        admin,
        "profile_preference_updated",
        f"profile:{profile_id}",
        f"key={key}",
    )
    return {"ok": True, "preference": result}


@router.delete("/admin/api/profiles/{profile_id}/preferences/{key}")
async def admin_preference_delete(
    profile_id: int,
    key: str,
    request: Request,
    admin: dict = Depends(require_writer),
    admin_store: AdminStore = Depends(get_admin_store),
):
    store = _store(request)
    _profile_or_404(store, profile_id)
    try:
        deleted = store.delete_preference(profile_id, key)
    except Exception as exc:
        raise _store_error(exc) from exc
    _reset_live_sessions(request, profile_id=profile_id)
    _audit(
        request,
        admin_store,
        admin,
        "profile_preference_deleted",
        f"profile:{profile_id}",
        f"key={key}",
    )
    return {"ok": True, "deleted": deleted}


@router.get("/admin/api/profiles/{profile_id}/schedule")
async def admin_schedule_list(
    profile_id: int,
    request: Request,
    kind: str = Query(default="", max_length=32),
    status: str = Query(default="active", max_length=16),
    _: None = Depends(require_admin),
):
    store = _store(request)
    _profile_or_404(store, profile_id)
    items = store.list_schedule_items(
        profile_id,
        kind=kind.strip() or None,
        status=None if status.strip().lower() == "all" else (status.strip() or "active"),
    )
    return {"ok": True, "profile_id": profile_id, "items": items}


@router.post("/admin/api/profiles/{profile_id}/schedule")
async def admin_schedule_create(
    profile_id: int,
    request: Request,
    settings: Settings = Depends(get_settings),
    admin: dict = Depends(require_writer),
    admin_store: AdminStore = Depends(get_admin_store),
):
    store = _store(request)
    _profile_or_404(store, profile_id)
    payload = await _object(request)
    try:
        result = store.add_schedule_item(
            profile_id,
            str(payload.get("kind") or "todo"),
            payload.get("summary"),
            local_date=str(payload.get("local_date") or ""),
            local_time=str(payload.get("local_time") or ""),
            timezone=str(payload.get("timezone") or settings.timezone),
            repeat_rule=str(payload.get("repeat_rule") or ""),
            metadata=payload.get("metadata"),
            operation_id=str(payload.get("operation_id") or ""),
            operation_type=str(payload.get("operation_type") or "schedule_create"),
        )
    except Exception as exc:
        raise _store_error(exc) from exc
    _reset_live_sessions(request, profile_id=profile_id)
    _audit(
        request,
        admin_store,
        admin,
        "profile_schedule_created",
        f"profile:{profile_id}",
        f"kind={result['item']['kind']};duplicate={result['duplicate']}",
    )
    return result


@router.post("/admin/api/profiles/{profile_id}/schedule/batch")
async def admin_schedule_batch(
    profile_id: int,
    request: Request,
    settings: Settings = Depends(get_settings),
    admin: dict = Depends(require_writer),
    admin_store: AdminStore = Depends(get_admin_store),
):
    store = _store(request)
    _profile_or_404(store, profile_id)
    payload = await _object(request)
    raw_items = payload.get("items")
    if not isinstance(raw_items, list) or not raw_items:
        raise HTTPException(status_code=400, detail="items must be a non-empty list")
    items = []
    for raw in raw_items[:20]:
        if not isinstance(raw, dict):
            raise HTTPException(status_code=400, detail="每个 item 必须是对象")
        item = dict(raw)
        item.setdefault("timezone", settings.timezone)
        items.append(item)
    results = store.add_schedule_items(
        profile_id,
        items,
        operation_id_prefix=str(payload.get("operation_id_prefix") or ""),
    )
    _audit(
        request,
        admin_store,
        admin,
        "profile_schedule_batch",
        f"profile:{profile_id}",
        f"requested={len(results)};saved={sum(1 for row in results if row.get('ok'))}",
    )
    return {"ok": True, "profile_id": profile_id, "results": results}


@router.post("/admin/api/profiles/{profile_id}/courses/import")
async def admin_courses_import(
    profile_id: int,
    request: Request,
    admin: dict = Depends(require_writer),
    admin_store: AdminStore = Depends(get_admin_store),
):
    """Import a reviewed weekly timetable into one authorized profile."""
    store = _store(request)
    _profile_or_404(store, profile_id)
    payload = await _object(request)
    raw_items = payload.get("items")
    if not isinstance(raw_items, list) or not raw_items:
        raise HTTPException(status_code=400, detail="items must be a non-empty list")
    term_start = str(payload.get("term_start") or "").strip()
    term_end = str(payload.get("term_end") or "").strip()
    rows: list[dict[str, Any]] = []
    for raw in raw_items[:80]:
        if not isinstance(raw, dict):
            rows.append({"ok": False, "error": "每个课程条目必须是对象"})
            continue
        try:
            meta = normalize_course_metadata(
                {
                    **dict(raw),
                    "term_start": raw.get("term_start") or term_start,
                    "term_end": raw.get("term_end") or term_end,
                }
            )
            weekday = meta.get("weekday")
            if weekday is None:
                raise ValueError("缺少 weekday")
            summary = str(raw.get("summary") or raw.get("subject") or "").strip()
            rows.append(
                {
                    "ok": True,
                    "kind": "course",
                    "summary": summary,
                    "repeat_rule": f"weekly:{int(weekday)}",
                    "local_date": "",
                    "local_time": str(raw.get("local_time") or ""),
                    "metadata": meta,
                }
            )
        except (TypeError, ValueError) as exc:
            rows.append({"ok": False, "error": str(exc)})
    if not all(row.get("ok") for row in rows):
        return {
            "ok": False,
            "profile_id": profile_id,
            "results": rows,
            "message": "有课程条目格式不正确，整批没有写入。",
        }
    # Validate the whole batch before writing: malformed schedule fields raise
    # during each item's transaction; per-item results remain truthful.
    results = store.add_schedule_items(
        profile_id,
        rows,
        operation_id_prefix=str(payload.get("operation_id_prefix") or ""),
    )
    _audit(
        request,
        admin_store,
        admin,
        "profile_courses_imported",
        f"profile:{profile_id}",
        f"requested={len(rows)};saved={sum(1 for row in results if row.get('ok'))}",
    )
    return {"ok": True, "profile_id": profile_id, "results": results}


@router.post("/admin/api/profiles/{profile_id}/schedule/{item_id}/exceptions")
async def admin_schedule_exception(
    profile_id: int,
    item_id: int,
    request: Request,
    admin: dict = Depends(require_writer),
    admin_store: AdminStore = Depends(get_admin_store),
):
    """Add or remove one date exception from a recurring course entry."""
    store = _store(request)
    _profile_or_404(store, profile_id)
    item = store.get_schedule_item(profile_id, item_id)
    if item is None:
        raise HTTPException(status_code=404, detail="日程条目不存在")
    payload = await _object(request)
    date_text = str(payload.get("date") or "").strip()
    try:
        datetime.strptime(date_text, "%Y-%m-%d")
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail="date 应为 YYYY-MM-DD") from exc
    meta = dict(item.get("metadata") or {})
    exceptions = {
        str(value).strip()
        for value in list(meta.get("exceptions") or [])
        if str(value).strip()
    }
    if payload.get("remove") is True:
        exceptions.discard(date_text)
    else:
        exceptions.add(date_text)
    meta["exceptions"] = sorted(exceptions)
    try:
        updated = store.update_schedule_item(
            profile_id,
            item_id,
            metadata=meta,
            expected_revision=item["revision"],
        )
    except Exception as exc:
        raise _store_error(exc) from exc
    _reset_live_sessions(request, profile_id=profile_id)
    _audit(
        request,
        admin_store,
        admin,
        "profile_course_exception_updated",
        f"profile:{profile_id}",
        f"item={item_id};date={date_text}",
    )
    return {"ok": True, "item": updated}


@router.patch("/admin/api/profiles/{profile_id}/schedule/{item_id}")
async def admin_schedule_update(
    profile_id: int,
    item_id: int,
    request: Request,
    admin: dict = Depends(require_writer),
    admin_store: AdminStore = Depends(get_admin_store),
):
    store = _store(request)
    _profile_or_404(store, profile_id)
    if store.get_schedule_item(profile_id, item_id) is None:
        raise HTTPException(status_code=404, detail="日程条目不存在")
    payload = await _object(request)
    allowed = {
        "summary",
        "local_date",
        "local_time",
        "repeat_rule",
        "status",
        "metadata",
        "expected_revision",
    }
    kwargs = {key: payload[key] for key in allowed if key in payload}
    try:
        updated = store.update_schedule_item(profile_id, item_id, **kwargs)
    except Exception as exc:
        raise _store_error(exc) from exc
    _reset_live_sessions(request, profile_id=profile_id)
    _audit(
        request,
        admin_store,
        admin,
        "profile_schedule_updated",
        f"profile:{profile_id}",
        f"item={item_id}",
    )
    return {"ok": True, "item": updated}


@router.delete("/admin/api/profiles/{profile_id}/schedule/{item_id}")
async def admin_schedule_cancel(
    profile_id: int,
    item_id: int,
    request: Request,
    admin: dict = Depends(require_writer),
    admin_store: AdminStore = Depends(get_admin_store),
):
    store = _store(request)
    _profile_or_404(store, profile_id)
    if store.get_schedule_item(profile_id, item_id) is None:
        raise HTTPException(status_code=404, detail="日程条目不存在")
    ok = store.cancel_schedule_item(profile_id, item_id)
    _reset_live_sessions(request, profile_id=profile_id)
    _audit(
        request,
        admin_store,
        admin,
        "profile_schedule_cancelled",
        f"profile:{profile_id}",
        f"item={item_id}",
    )
    return {"ok": ok}
