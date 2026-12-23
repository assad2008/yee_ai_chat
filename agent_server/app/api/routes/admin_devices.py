"""Admin API for per-device tokens and configuration.

中文说明：后台设备管理接口，负责设备清单、在线状态、增删改、设备级配置
覆盖与令牌轮换。
"""
from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request

from ...core.admin_auth import AdminStore
from ...core.devices import (
    DEVICE_CONFIG_FIELDS,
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
# 新增、编辑、轮换令牌与删除属于运维写操作，仅超级管理员与运维角色可用。
require_device_writer = require_roles("superadmin", "operator")


def _presence(request: Request) -> dict[int, str]:
    """计算各设备最近活跃时间，供设备清单与详情共用。"""
    state = request.app.state
    return state.devices.presence(getattr(state, "live_sessions", {}))


@router.get("/presence")
async def device_presence(request: Request, _: None = Depends(require_admin)):
    """返回设备在线数量、总数与最近活跃时间。"""
    state = request.app.state
    seen = _presence(request)
    return {
        "online": len(seen), "total": state.devices.count(), "seen": seen,
        "active": state.active_sessions, "expires_s": PRESENCE_TTL_S,
    }


# 对外设备响应字段白名单：默认不返回明文 token，仅在新增、轮换或授权查看时显式附带。
_PUBLIC_DEVICE_FIELDS: tuple[str, ...] = (
    "id",
    "device_id",
    "name",
    "enabled",
    "config",
    "legacy_prompt_ignored",
    "created_at",
    "updated_at",
    "last_seen_at",
    "last_connected_at",
    "last_ip",
    "connect_count",
    "firmware_version",
)


def _public_device(
    request: Request,
    device: dict[str, Any],
    settings: Settings,
    seen: dict[int, str] | None = None,
    *,
    include_token: bool = False,
) -> dict[str, Any]:
    """构造对外设备视图：白名单字段、脱敏令牌、在线状态与最终生效配置。"""
    effective = build_device_settings(settings, device.get("config") or {})
    data = {key: device.get(key) for key in _PUBLIC_DEVICE_FIELDS}
    # 确保 config 为独立副本，避免调用方修改影响原始字典。
    data["config"] = dict(device.get("config") or {})
    # 额外提供令牌掩码，常规列表与详情绝不携带明文令牌。
    data["token_masked"] = mask_token(device["token"])
    if include_token:
        data["token"] = device["token"]
    data["online"] = int(device["id"]) in (_presence(request) if seen is None else seen)
    data["overrides"] = dict(device.get("config") or {})
    data["override_count"] = len(device.get("config") or {})
    # 旧固件上报的自由提示词已被忽略，这里把标记透出给前端提示。
    data["legacy_prompt_ignored"] = bool(device.get("legacy_prompt_ignored"))
    # effective 是“全局默认 + 设备覆盖”合并后的最终生效配置。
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
    """写入管理员操作审计，自动填充操作者与来源 IP。"""
    store.audit(
        action,
        username=admin.get("username", ""),
        role=admin.get("role", ""),
        target=target,
        detail=detail,
        ip=request.client.host if request.client else "",
    )


async def _json_body(request: Request) -> dict:
    """解析 JSON 请求体，要求顶层必须是对象。"""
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
    """返回全部设备及其在线状态。"""
    rows = devices.list()
    # 只遍历一次连接表，避免每台设备都重复计算在线状态。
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
    """新增设备并生成设备令牌。"""
    payload = await _json_body(request)
    config = payload.get("config")
    if config is not None and not isinstance(config, dict):
        # 设备级覆盖项必须是 JSON 对象，否则无法逐字段校验。
        raise HTTPException(status_code=400, detail="config 必须是 JSON 对象")
    try:
        device = devices.create(
            payload.get("name"),
            device_id=payload.get("device_id") or None,
            config=config,
            # 传入全局设置作为基准，用于校验覆盖项取值范围。
            base=settings,
        )
    except DeviceConflict as exc:
        # device_id 重复属于资源冲突，返回 409 与其他校验错误区分。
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
    return {
        "ok": True,
        "device": _public_device(request, device, settings, include_token=True),
    }


@router.get("/{device_pk}")
async def device_detail(
    device_pk: int,
    request: Request,
    settings: Settings = Depends(get_settings),
    devices: DeviceStore = Depends(get_device_store),
    presets: PromptPresetStore = Depends(get_prompt_presets),
    _: None = Depends(require_admin),
):
    """返回单台设备的详情、全局默认值、音色与工具清单。"""
    device = _get_or_404(devices, device_pk)
    pipeline = getattr(request.app.state, "pipeline", None)
    tools = getattr(pipeline, "tools", None)
    return {
        "ok": True,
        "device": _public_device(request, device, settings),
        # defaults 供前端展示“未覆盖时继承的全局取值”。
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
    """更新设备名称或启用状态。"""
    payload = await _json_body(request)
    name = payload.get("name")
    enabled = payload.get("enabled")
    if name is not None and not isinstance(name, str):
        raise HTTPException(status_code=400, detail="name 必须是字符串")
    if enabled is not None and not isinstance(enabled, bool):
        raise HTTPException(status_code=400, detail="enabled 必须是布尔值")
    if name is None and enabled is None:
        # 只支持 name 与 enabled，两个字段都缺省时视为空请求。
        raise HTTPException(status_code=400, detail="没有可更新的字段")
    try:
        device = devices.update(device_pk, name=name, enabled=enabled)
    except DeviceNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except DeviceError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    changes = []
    # 审计明细只记录本次真正发生的变更。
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
    """更新设备级配置覆盖；``reset=true`` 时清空覆盖、恢复继承全局。"""
    payload = await _json_body(request)
    config = payload.get("config")
    if isinstance(config, dict):
        # 兼容两种提交格式：嵌套 config 对象与直接平铺字段。
        payload = {**payload, **config}
    reset_raw = payload.get("reset")
    if reset_raw is not None and not isinstance(reset_raw, bool):
        raise HTTPException(status_code=400, detail="reset 必须是布尔值")
    try:
        device = devices.update_config(device_pk, payload, base=settings)
    except DeviceNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except DeviceError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    reset = bool(reset_raw)
    changed_fields = sorted(key for key in payload if key in DEVICE_CONFIG_FIELDS)
    _audit(
        admin_store,
        admin,
        request,
        "device_config_reset" if reset else "device_config_updated",
        device["device_id"],
        "恢复继承全局" if reset else (
            "修改：" + ", ".join(changed_fields) if changed_fields else "无变更"
        ),
    )
    return {"ok": True, "device": _public_device(request, device, settings)}


@router.post("/{device_pk}/token/reveal")
async def reveal_device_token(
    device_pk: int,
    request: Request,
    devices: DeviceStore = Depends(get_device_store),
    admin: dict = Depends(require_device_writer),
    admin_store: AdminStore = Depends(get_admin_store),
):
    """受控查看单台设备完整令牌，写入审计日志，仅限有写权限的管理角色。"""
    device = _get_or_404(devices, device_pk)
    _audit(
        admin_store,
        admin,
        request,
        "device_token_revealed",
        device["device_id"],
        "受控查看设备 Token",
    )
    return {
        "ok": True,
        "device_id": device["device_id"],
        "token": device["token"],
        "token_masked": mask_token(device["token"]),
    }


@router.post("/{device_pk}/token")
async def regenerate_device_token(
    device_pk: int,
    request: Request,
    settings: Settings = Depends(get_settings),
    devices: DeviceStore = Depends(get_device_store),
    admin: dict = Depends(require_device_writer),
    admin_store: AdminStore = Depends(get_admin_store),
):
    """重新生成设备令牌，旧令牌立即失效。"""
    # 轮换后旧令牌无法再通过鉴权，需要重新烧录到设备。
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
    return {
        "ok": True,
        "device": _public_device(request, device, settings, include_token=True),
    }


@router.delete("/{device_pk}")
async def delete_device(
    device_pk: int,
    request: Request,
    devices: DeviceStore = Depends(get_device_store),
    admin: dict = Depends(require_device_writer),
    admin_store: AdminStore = Depends(get_admin_store),
):
    """删除设备及其配置。"""
    # 先读一次记录，便于审计日志保留被删设备的名称与 device_id。
    device = _get_or_404(devices, device_pk)
    if not devices.delete(device_pk):
        # 并发删除时记录可能已被其他请求删掉，按不存在处理。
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
