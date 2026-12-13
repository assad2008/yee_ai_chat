"""WebSocket audio endpoint for the device."""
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
    """Keep a long conversation visible to dashboards served by another worker."""
    while True:
        await asyncio.sleep(20)
        try:
            await asyncio.to_thread(devices.mark_seen, pk, ip)
        except Exception:
            logger.warning("Unable to refresh presence for device %s", pk, exc_info=True)


@router.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    settings = websocket.app.state.settings
    devices: DeviceStore = websocket.app.state.devices
    token = extract_token(
        websocket.query_params.get("token"),
        websocket.headers.get("authorization"),
    )
    device, error = authenticate_device(settings, devices, token)
    if error:
        await websocket.close(
            code=1008,
            reason="device disabled" if error == "device_disabled" else "invalid token",
        )
        return

    await websocket.accept()
    app = websocket.app
    app.state.active_sessions = getattr(app.state, "active_sessions", 0) + 1
    client = websocket.client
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
    if live_sessions is not None:
        live_sessions[session.session_key] = {
            "device_pk": int(device["id"]) if device else None,
            "device_id": device_id,
            "started_at": time.time(),
        }
    reporter = (
        asyncio.create_task(_report_active(devices, int(device["id"]), ip))
        if device is not None else None
    )
    try:
        await session.run()
    finally:
        if live_sessions is not None:
            live_sessions.pop(session.session_key, None)
        if device is not None:
            try:
                devices.mark_seen(int(device["id"]), ip)
            except Exception:
                pass
        app.state.active_sessions = max(0, getattr(app.state, "active_sessions", 0) - 1)
        if reporter is not None:
            reporter.cancel()
            await asyncio.gather(reporter, return_exceptions=True)
