"""WebSocket audio endpoint for the device.

中文说明：设备通过 /ws 建立长连接，令牌在握手阶段校验；连接内完成音频
收发、会话生命周期与在线状态维护。
"""
from __future__ import annotations

import asyncio
import logging
import time

from fastapi import APIRouter, WebSocket

from ...core.devices import DeviceStore
from ...services.pipeline import ConnectionSession
from ..security import (
    authenticate_device,
    device_id_for_session,
    extract_token,
)

router = APIRouter()
logger = logging.getLogger(__name__)


async def _report_active(devices: DeviceStore, pk: int, ip: str) -> None:
    """Keep a long conversation visible to dashboards served by another worker.

    中文说明：长连接期间每 20 秒刷新一次设备活跃时间，避免多 worker 部署
    时其他实例的后台看板把设备误判为离线。
    """
    while True:
        # 20 秒刷新一次，明显短于 65 秒的在线判定窗口，跨 worker 看板不会掉线。
        await asyncio.sleep(20)
        try:
            await asyncio.to_thread(devices.mark_seen, pk, ip)
        except Exception:
            logger.warning("Unable to refresh presence for device %s", pk, exc_info=True)


@router.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    """设备 WebSocket 入口：握手鉴权通过后进入音频会话循环。"""
    settings = websocket.app.state.settings
    devices: DeviceStore = websocket.app.state.devices
    # 握手令牌与 HTTP 接口一致，支持 ?token= 与 Authorization: Bearer 两种来源。
    token = extract_token(
        websocket.query_params.get("token"),
        websocket.headers.get("authorization"),
    )
    device, error = authenticate_device(settings, devices, token)
    if error:
        # 1008 表示策略违规：设备被停用或令牌无效，直接关闭且不进入会话循环。
        await websocket.close(
            code=1008,
            reason="device disabled" if error == "device_disabled" else "invalid token",
        )
        return

    await websocket.accept()
    app = websocket.app
    # 记录当前并发连接数，供后台看板与健康检查展示。
    app.state.active_sessions = getattr(app.state, "active_sessions", 0) + 1
    client = websocket.client
    # 没有 peer 信息时用固定标签，作为匿名连接的会话键回退值。
    client_label = f"{client.host}:{client.port}" if client else "unknown"
    device_id = device_id_for_session(device, client_label)
    ip = client.host if client else ""

    if device is not None:
        try:
            devices.mark_connected(int(device["id"]), ip)
        except Exception:
            pass

    session = ConnectionSession(
        websocket=websocket,
        pipeline=app.state.pipeline,
        device=device,
        device_id=device_id,
    )
    live_sessions = getattr(app.state, "live_sessions", None)
    connection_key = session.session_key  # 换人会轮换会话键，连接登记键保持不变。
    if live_sessions is not None:
        # 登记到进程内在线表，让后台看板实时看到正在进行的会话。
        live_sessions[connection_key] = {
            "device_pk": int(device["id"]) if device else None,
            "device_id": device_id,
            "started_at": time.time(),
            "session": session,
        }
    reporter = (
        # 已注册设备才需要周期心跳；匿名连接没有设备记录可刷新。
        asyncio.create_task(_report_active(devices, int(device["id"]), ip))
        if device is not None else None
    )
    try:
        await session.run()
    finally:
        # 会话无论正常结束还是异常，都要清理在线登记并归还并发计数。
        if live_sessions is not None:
            live_sessions.pop(connection_key, None)
        if device is not None:
            try:
                # 断开时再刷新一次活跃时间，避免设备刚下线就被判离线。
                devices.mark_seen(int(device["id"]), ip)
            except Exception:
                pass
        app.state.active_sessions = max(0, getattr(app.state, "active_sessions", 0) - 1)
        profiles = getattr(app.state, "profiles", None)
        if profiles is not None:
            try:
                profiles.revoke_bindings(session_key=session.session_key)
                if session.device_id:
                    profiles.revoke_bindings(device_id=session.device_id)
            except Exception:
                pass
        if reporter is not None:
            # 取消并等待心跳任务结束，避免协程泄漏。
            reporter.cancel()
            await asyncio.gather(reporter, return_exceptions=True)
