"""Admin content workflow: draft → validation → review → publish → rollback."""
from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from ...core.admin_auth import AdminStore
from ...knowledge.content_resources import content_resource_catalog
from ...knowledge.content_store import (
    RESOURCE_KINDS,
    RESOURCE_LABELS,
    ContentResourceError,
    ContentResourceStore,
)
from ..dependencies import get_admin_store, require_admin, require_roles

logger = logging.getLogger(__name__)
router = APIRouter()
require_writer = require_roles("superadmin", "operator")


def _store(request: Request) -> ContentResourceStore:
    store = getattr(request.app.state, "content_store", None)
    if store is None:
        raise HTTPException(status_code=503, detail="内容资源库尚未初始化")
    return store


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
        logger.warning("failed to write content audit entry", exc_info=True)


@router.get("/admin/api/content/resources/management")
async def content_management(
    request: Request,
    _: None = Depends(require_admin),
):
    store = _store(request)
    catalog = content_resource_catalog()
    catalog.update(store.catalog_overlay())
    return {
        "ok": True,
        "kinds": [
            {"kind": kind, "label": RESOURCE_LABELS[kind]}
            for kind in RESOURCE_KINDS
        ],
        "builtin": catalog,
        "drafts": store.list_drafts(),
        "published": store.list_published(),
        "versions": store.list_versions(),
    }


@router.get("/admin/api/content/resources/drafts")
async def content_drafts_list(
    request: Request,
    kind: str = Query(default="", max_length=32),
    status: str = Query(default="", max_length=32),
    _: None = Depends(require_admin),
):
    store = _store(request)
    return {
        "ok": True,
        "drafts": store.list_drafts(kind=kind.strip(), status=status.strip()),
    }


@router.post("/admin/api/content/resources/drafts")
async def content_draft_save(
    request: Request,
    admin: dict = Depends(require_writer),
    admin_store: AdminStore = Depends(get_admin_store),
):
    store = _store(request)
    payload = await _object(request)
    kind = str(payload.get("kind") or "").strip().lower()
    data = payload.get("data")
    if kind not in RESOURCE_KINDS:
        raise HTTPException(status_code=400, detail="不支持的内容资源类型")
    if not isinstance(data, dict):
        raise HTTPException(status_code=400, detail="data 必须是对象")
    try:
        draft = store.save_draft(
            kind,
            data,
            resource_id=str(payload.get("id") or ""),
            note=str(payload.get("note") or ""),
            username=str(admin.get("username") or ""),
        )
    except ContentResourceError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    _audit(
        request,
        admin_store,
        admin,
        "content_draft_saved",
        f"content:{draft['kind']}:{draft['id']}",
        f"validation_ok={draft['validation']['ok']}",
    )
    return {"ok": True, "draft": draft}


@router.post("/admin/api/content/resources/drafts/validate")
async def content_draft_validate(
    request: Request,
    _: None = Depends(require_writer),
):
    store = _store(request)
    payload = await _object(request)
    kind = str(payload.get("kind") or "").strip().lower()
    data = payload.get("data")
    if kind not in RESOURCE_KINDS:
        raise HTTPException(status_code=400, detail="不支持的内容资源类型")
    if not isinstance(data, dict):
        raise HTTPException(status_code=400, detail="data 必须是对象")
    result = store.validate_draft(
        kind, data, str(payload.get("id") or "")
    )
    preview = {
        "kind": kind,
        "id": data.get("id") or "",
        "title": data.get("title") or data.get("idiom") or data.get("word")
        or data.get("question") or data.get("clue") or "",
    }
    return {"ok": True, "validation": result, "preview": preview}


@router.delete("/admin/api/content/resources/drafts/{resource_id}")
async def content_draft_delete(
    resource_id: str,
    request: Request,
    admin: dict = Depends(require_writer),
    admin_store: AdminStore = Depends(get_admin_store),
):
    store = _store(request)
    deleted = store.delete_draft(resource_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="草稿不存在")
    _audit(
        request,
        admin_store,
        admin,
        "content_draft_deleted",
        "content_draft:" + resource_id,
    )
    return {"ok": True, "deleted": True}


@router.post("/admin/api/content/resources/drafts/{resource_id}/review")
async def content_draft_review(
    resource_id: str,
    request: Request,
    admin: dict = Depends(require_writer),
    admin_store: AdminStore = Depends(get_admin_store),
):
    store = _store(request)
    payload = await _object(request)
    approved = payload.get("approved", True)
    if not isinstance(approved, bool):
        raise HTTPException(status_code=400, detail="approved must be a boolean")
    try:
        draft = store.review_draft(
            resource_id,
            approved=approved,
            username=str(admin.get("username") or ""),
            note=str(payload.get("note") or ""),
        )
    except ContentResourceError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    _audit(
        request,
        admin_store,
        admin,
        "content_reviewed",
        f"content:{draft['kind']}:{draft['id']}",
        f"approved={approved}",
    )
    return {"ok": True, "draft": draft}


@router.post("/admin/api/content/resources/drafts/{resource_id}/publish")
async def content_draft_publish(
    resource_id: str,
    request: Request,
    admin: dict = Depends(require_writer),
    admin_store: AdminStore = Depends(get_admin_store),
):
    store = _store(request)
    try:
        version = store.publish_draft(
            resource_id, username=str(admin.get("username") or "")
        )
    except ContentResourceError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    _audit(
        request,
        admin_store,
        admin,
        "content_published",
        f"content:{resource_id}",
        f"version={version['version']}",
    )
    return {"ok": True, "version": version}


@router.get("/admin/api/content/resources/published")
async def content_published_list(
    request: Request,
    kind: str = Query(default="", max_length=32),
    _: None = Depends(require_admin),
):
    return {"ok": True, "published": _store(request).list_published(kind.strip())}


@router.get("/admin/api/content/resources/versions")
async def content_versions(
    request: Request,
    kind: str = Query(default="", max_length=32),
    _: None = Depends(require_admin),
):
    return {"ok": True, "versions": _store(request).list_versions(kind.strip())}


@router.post("/admin/api/content/resources/rollback")
async def content_rollback(
    request: Request,
    admin: dict = Depends(require_writer),
    admin_store: AdminStore = Depends(get_admin_store),
):
    store = _store(request)
    payload = await _object(request)
    kind = str(payload.get("kind") or "").strip().lower()
    if kind not in RESOURCE_KINDS:
        raise HTTPException(status_code=400, detail="不支持的内容资源类型")
    try:
        version = int(payload.get("version"))
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail="version must be an integer") from exc
    try:
        entry = store.rollback(
            kind,
            version,
            username=str(admin.get("username") or ""),
            note=str(payload.get("note") or ""),
        )
    except ContentResourceError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    _audit(
        request,
        admin_store,
        admin,
        "content_rolled_back",
        f"content:{kind}",
        f"from={version};new={entry['version']}",
    )
    return {"ok": True, "version": entry}

