"""Admin API for per-device tokens and configuration."""
from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request

from ...core.admin_auth import AdminStore
from ...core.devices import (
    PRESENCE_TTL_S,
    DeviceConflict,
    DeviceError,
    DeviceNotFound,
    DeviceStore,
    build_device_settings,
    device_config_payload,
    mask_token,
)
from ...core.prompt_presets import PromptPresetStore
from ...core.prompt_stages import PROMPT_POLICY_VERSION
from ...core.runtime_settings import VOICES
from ...core.settings import Settings
from ..dependencies import (
    get_admin_store,
    get_device_store,
    get_prompt_presets,
    get_settings,
    require_admin,
    require_roles,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/admin/api/devices", tags=["admin-devices"])

# Creating, editing, rotating or deleting a device is an operator action.
require_device_writer = require_roles("superadmin", "operator")


def _presence(request: Request) -> dict[int, str]:
    state = request.app.state
    return state.devices.presence(getattr(state, "live_sessions", {}))


@router.get("/presence")
async def device_presence(request: Request, _: None = Depends(require_admin)):
    state = request.app.state
    seen = _presence(request)
    return {
        "online": len(seen), "total": state.devices.count(), "seen": seen,
        "active": state.active_sessions, "expires_s": PRESENCE_TTL_S,
    }


def _public_device(
    request: Request,
    device: dict[str, Any],
    settings: Settings,
    seen: dict[int, str] | None = None,
) -> dict[str, Any]:
    effective = build_device_settings(settings, device.get("config") or {})
    data = dict(device)
    data["token_masked"] = mask_token(device["token"])
    data["online"] = int(device["id"]) in (_presence(request) if seen is None else seen)
    data["overrides"] = dict(device.get("config") or {})
    data["override_count"] = len(device.get("config") or {})
    data["legacy_prompt_ignored"] = bool(device.get("legacy_prompt_ignored"))
    data["effective"] = device_config_payload(effective)
    return data


def _get_or_404(devices: DeviceStore, device_pk: int) -> dict[str, Any]:
    device = devices.get(device_pk)
    if device is None:
        raise HTTPException(status_code=404, detail="设备不存在")
    return device


def _audit(
    store: AdminStore,
    admin: dict,
    request: Request,
    action: str,
    target: str,
    detail: str,
) -> None:
    store.audit(
        action,
        username=admin.get("username", ""),
        role=admin.get("role", ""),
        target=target,
        detail=detail,
        ip=request.client.host if request.client else "",
    )


async def _json_body(request: Request) -> dict:
    try:
        payload = await request.json()
    except Exception as exc:
        raise HTTPException(status_code=400, detail="请求体不是有效的 JSON") from exc
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="请求体必须是 JSON 对象")
    return payload


@router.get("")
async def list_devices(
    request: Request,
    settings: Settings = Depends(get_settings),
    devices: DeviceStore = Depends(get_device_store),
    _: None = Depends(require_admin),
):
    rows = devices.list()
    seen = _presence(request)
    items = [_public_device(request, row, settings, seen) for row in rows]
    return {
        "ok": True,
        "count": len(items),
        "devices": items,
        "online": sum(1 for item in items if item["online"]),
    }


@router.post("")
async def create_device(
    request: Request,
    settings: Settings = Depends(get_settings),
    devices: DeviceStore = Depends(get_device_store),
    admin: dict = Depends(require_device_writer),
    admin_store: AdminStore = Depends(get_admin_store),
):
    payload = await _json_body(request)
    config = payload.get("config")
    if config is not None and not isinstance(config, dict):
        raise HTTPException(status_code=400, detail="config 必须是 JSON 对象")
    try:
        device = devices.create(
            payload.get("name"),
            device_id=payload.get("device_id") or None,
            config=config,
            base=settings,
        )
    except DeviceConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except DeviceError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    _audit(
        admin_store,
        admin,
        request,
        "device_created",
        device["device_id"],
        f"新增设备：{device['name']}",
    )
    return {"ok": True, "device": _public_device(request, device, settings)}


@router.get("/{device_pk}")
async def device_detail(
    device_pk: int,
    request: Request,
    settings: Settings = Depends(get_settings),
    devices: DeviceStore = Depends(get_device_store),
    presets: PromptPresetStore = Depends(get_prompt_presets),
    _: None = Depends(require_admin),
):
    device = _get_or_404(devices, device_pk)
    pipeline = getattr(request.app.state, "pipeline", None)
    tools = getattr(pipeline, "tools", None)
    return {
        "ok": True,
        "device": _public_device(request, device, settings),
        "defaults": device_config_payload(settings),
        "voices": VOICES,
        "tools": tools.catalog() if tools is not None else [],
        "tools_available": tools is not None,
        "presets": presets.list(),
        "stages": presets.list(),
        "prompt_policy_version": PROMPT_POLICY_VERSION,
    }


@router.post("/{device_pk}")
async def update_device(
    device_pk: int,
    request: Request,
    settings: Settings = Depends(get_settings),
    devices: DeviceStore = Depends(get_device_store),
    admin: dict = Depends(require_device_writer),
    admin_store: AdminStore = Depends(get_admin_store),
):
    payload = await _json_body(request)
    name = payload.get("name")
    enabled = payload.get("enabled")
    if name is not None and not isinstance(name, str):
        raise HTTPException(status_code=400, detail="name 必须是字符串")
    if enabled is not None and not isinstance(enabled, bool):
        raise HTTPException(status_code=400, detail="enabled 必须是布尔值")
    if name is None and enabled is None:
        raise HTTPException(status_code=400, detail="没有可更新的字段")
    try:
        device = devices.update(device_pk, name=name, enabled=enabled)
    except DeviceNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except DeviceError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    changes = []
    if name is not None:
        changes.append(f"名称={name}")
    if enabled is not None:
        changes.append("启用" if enabled else "停用")
    _audit(
        admin_store,
        admin,
        request,
        "device_updated",
        device["device_id"],
        "，".join(changes),
    )
    return {"ok": True, "device": _public_device(request, device, settings)}


@router.post("/{device_pk}/config")
async def update_device_config(
    device_pk: int,
    request: Request,
    settings: Settings = Depends(get_settings),
    devices: DeviceStore = Depends(get_device_store),
    admin: dict = Depends(require_device_writer),
    admin_store: AdminStore = Depends(get_admin_store),
):
    payload = await _json_body(request)
    config = payload.get("config")
    if isinstance(config, dict):
        payload = {**payload, **config}
    try:
        device = devices.update_config(device_pk, payload, base=settings)
    except DeviceNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except DeviceError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    reset = bool(payload.get("reset"))
    _audit(
        admin_store,
        admin,
        request,
        "device_config_reset" if reset else "device_config_updated",
        device["device_id"],
        "恢复继承全局" if reset else (
            "修改：" + ", ".join(sorted(device["config"]))
        ),
    )
    return {"ok": True, "device": _public_device(request, device, settings)}


@router.post("/{device_pk}/token")
async def regenerate_device_token(
    device_pk: int,
    request: Request,
    settings: Settings = Depends(get_settings),
    devices: DeviceStore = Depends(get_device_store),
    admin: dict = Depends(require_device_writer),
    admin_store: AdminStore = Depends(get_admin_store),
):
    try:
        device = devices.regenerate_token(device_pk)
    except DeviceNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    _audit(
        admin_store,
        admin,
        request,
        "device_token_regenerated",
        device["device_id"],
        "重新生成设备 Token，旧 Token 已失效",
    )
    return {"ok": True, "device": _public_device(request, device, settings)}


@router.delete("/{device_pk}")
async def delete_device(
    device_pk: int,
    request: Request,
    devices: DeviceStore = Depends(get_device_store),
    admin: dict = Depends(require_device_writer),
    admin_store: AdminStore = Depends(get_admin_store),
):
    device = _get_or_404(devices, device_pk)
    if not devices.delete(device_pk):
        raise HTTPException(status_code=404, detail="设备不存在")
    _audit(
        admin_store,
        admin,
        request,
        "device_deleted",
        device["device_id"],
        f"删除设备：{device['name']}",
    )
    return {"ok": True}
