"""Device-facing endpoints used by the BK7258 firmware."""
from __future__ import annotations

import asyncio
import logging

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response

from ...core.audio import pcm_to_wav
from ...core.devices import (
    BOARD_CONFIG_FIELDS,
    LEGACY_BOARD_FIELDS,
    DeviceError,
    DeviceStore,
    board_config_payload,
    device_config_payload,
)
from ...core.runtime_settings import VOICES, VOICE_IDS, RuntimeSettingsError
from ...core.settings import Settings
from ...services.tts import TTSError
from ..dependencies import get_settings, require_device_http

logger = logging.getLogger(__name__)

router = APIRouter()

# Fields the board page is allowed to push.  Everything else (credentials,
# tools, temperature, ...) stays admin-only.
DEVICE_AGENT_CONFIG_FIELDS = BOARD_CONFIG_FIELDS


def _agent_config_payload(settings: Settings) -> dict:
    return board_config_payload(settings)


def _effective_settings(request: Request, device: dict | None) -> Settings:
    settings: Settings = request.app.state.settings
    devices: DeviceStore = request.app.state.devices
    return devices.effective_settings(device, settings)


@router.post("/device")
async def device_compat(
    request: Request,
    settings: Settings = Depends(get_settings),
    device: dict | None = Depends(require_device_http),
):
    if device is not None:
        # No chat session, greeting or audio processing for a standby heartbeat.
        await asyncio.to_thread(
            request.app.state.devices.mark_seen, int(device["id"]),
            request.client.host if request.client else "",
        )
    # The old web UI's "测试连接" only checks HTTP 200 + these fields.
    # Actual AI traffic uses /ws.
    effective = _effective_settings(request, device)
    return {
        "app_id": "wss-agent",
        "heartbeat": device is not None,
        "mock_pipeline": effective.mock_pipeline,
        "token": "wss-token",
        "token_enable": True,
        "expires_in": 0,
        "configured": effective.configured(),
        "nls_configured": effective.nls_configured(),
        "llm_configured": effective.llm_configured(),
        "voice": effective.nls_tts_voice,
        "thinking": effective.llm_thinking,
        "model": effective.llm_model,
        "device_id": device["device_id"] if device else "",
        "device_name": device["name"] if device else "",
    }


@router.get("/device/agent-config")
async def device_agent_config(
    request: Request,
    device: dict | None = Depends(require_device_http),
):
    """Current runtime settings, pulled by the board's web UI on page entry.

    The board stores the same keys in ``d_ai_agent_params`` and sends them as
    ``agent.config`` on wake-up; syncing them here makes the board page show
    what the server is actually using for *this* device.
    """
    if request.query_params.get("scope") == "device":
        if device is None:
            raise HTTPException(status_code=403, detail="请使用已注册设备的令牌")
        return {
            "ok": True, "scope": "device", "voices": VOICES,
            **_agent_config_payload(_effective_settings(request, device)),
        }
    effective = _effective_settings(request, device)
    return {
        "ok": True,
        **_agent_config_payload(effective),
    }


@router.post("/device/agent-config")
async def device_agent_config_push(
    request: Request,
    device: dict | None = Depends(require_device_http),
):
    """Apply the board page's AI fields immediately for this device.

    Normally the board sends the same values as ``agent.config`` on wake-up;
    this lets a save on the board page take effect without waiting for the
    next conversation.  When the token belongs to a registered device the
    values are stored as that device's overrides, leaving other devices alone.
    """
    if request.query_params.get("scope") == "device" and device is None:
        raise HTTPException(status_code=403, detail="请使用已注册设备的令牌")
    try:
        payload = await request.json()
    except Exception as exc:
        raise HTTPException(status_code=400, detail="invalid JSON body") from exc
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="body must be a JSON object")

    body = {
        key: value
        for key, value in payload.items()
        if key in DEVICE_AGENT_CONFIG_FIELDS
    }
    ignored = sorted(
        key for key in LEGACY_BOARD_FIELDS if key in payload
    )
    if device is None and "stage_id" in body:
        # A shared/global role is chosen in the admin console, not pushed by
        # an unauthenticated connection.
        body.pop("stage_id")
        ignored.append("stage_id")
        ignored.sort()
    if not body:
        if ignored:
            # Old firmware pushed only the retired prompt: acknowledge it so
            # the page does not retry, but report that nothing was applied.
            effective = _effective_settings(request, device)
            logger.warning(
                "device pushed retired fields only: device=%s ignored=%s",
                device["device_id"] if device else "(anonymous)",
                ", ".join(ignored),
            )
            return {
                "ok": True,
                "applied": [],
                "ignored": ignored,
                **_agent_config_payload(effective),
            }
        raise HTTPException(status_code=400, detail="no supported settings in body")

    settings: Settings = request.app.state.settings
    devices: DeviceStore = request.app.state.devices
    if device is not None:
        try:
            devices.update_config(
                int(device["id"]),
                body,
                base=settings,
            )
        except DeviceError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except OSError as exc:
            logger.exception("failed to persist device agent config")
            raise HTTPException(
                status_code=500, detail="failed to save settings"
            ) from exc
        effective = devices.effective_settings(device, settings)
    else:
        runtime = request.app.state.runtime
        try:
            runtime.update(
                settings,
                body,
                defaults=request.app.state.runtime_defaults,
            )
        except RuntimeSettingsError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except OSError as exc:
            logger.exception("failed to persist device agent config")
            raise HTTPException(
                status_code=500, detail="failed to save settings"
            ) from exc
        effective = settings

    pipeline = getattr(request.app.state, "pipeline", None)
    if pipeline is not None:
        pipeline.refresh_runtime()

    logger.info(
        "device pushed agent config: device=%s fields=%s ignored=%s",
        device["device_id"] if device else "(anonymous)",
        ", ".join(sorted(body)),
        ", ".join(ignored) if ignored else "-",
    )
    return {
        "ok": True,
        "applied": sorted(body),
        "ignored": ignored,
        **_agent_config_payload(effective),
    }


@router.post("/device/voice-test")
async def device_voice_test(
    request: Request,
    device: dict | None = Depends(require_device_http),
):
    # The device downloads this WAV and plays it through its speaker.
    # The body carries the settings saved on the board, so the test works
    # even before the next wake-up syncs agent.config.
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}

    effective = _effective_settings(request, device)
    voice = payload.get("voice")
    if voice is not None and (not isinstance(voice, str) or voice not in VOICE_IDS):
        raise HTTPException(status_code=400, detail=f"unknown voice: {voice}")
    try:
        speech_rate = payload.get("speech_rate")
        if speech_rate is None:
            speech_rate = effective.nls_tts_speed
        speech_rate = int(speech_rate)
        volume = payload.get("volume")
        if volume is None:
            volume = effective.nls_tts_volume
        volume = int(volume)
    except (TypeError, ValueError):
        raise HTTPException(
            status_code=400,
            detail="speech_rate and volume must be integers",
        )
    if not -500 <= speech_rate <= 500:
        raise HTTPException(status_code=400, detail="speech_rate out of range")
    if not 0 <= volume <= 100:
        raise HTTPException(status_code=400, detail="volume out of range")

    tts = request.app.state.pipeline.tts
    try:
        pcm = await tts.synthesize(
            "你好，我是小艾，语音测试正常。",
            voice=voice or effective.nls_tts_voice,
            speech_rate=speech_rate,
            volume=volume,
            settings=effective,
        )
    except TTSError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("device voice test failed")
        raise HTTPException(status_code=502, detail="TTS failed") from exc
    if not pcm:
        raise HTTPException(status_code=502, detail="TTS returned empty audio")
    wav = pcm_to_wav(pcm, effective.sample_rate)
    return Response(
        content=wav,
        media_type="audio/wav",
        headers={"Cache-Control": "no-store"},
    )


@router.get("/device/self")
async def device_self(
    request: Request,
    device: dict | None = Depends(require_device_http),
):
    """Debug endpoint showing which device a token belongs to."""
    effective = _effective_settings(request, device)
    return {
        "ok": True,
        "authenticated": device is not None,
        "device": (
            {
                "id": device["id"],
                "device_id": device["device_id"],
                "name": device["name"],
                "enabled": device["enabled"],
            }
            if device is not None
            else None
        ),
        "config": device_config_payload(effective),
    }


@router.post("/agent/start")
async def agent_start_compat(_: dict | None = Depends(require_device_http)):
    return {"agent_id": "wss-session", "status": "RUNNING", "channel": "wss"}


@router.post("/agent/stop")
async def agent_stop_compat(_: dict | None = Depends(require_device_http)):
    return {"ok": True}


@router.get("/firmware/update")
async def firmware_update_compat(_: dict | None = Depends(require_device_http)):
    # The old Agora OTA check may still run; keep it harmless.
    return {
        "code": "404",
        "msg": "no firmware configured",
        "data": {"firmwareId": "", "url": ""},
    }


@router.post("/firmware/install-result")
async def firmware_result_compat(
    request: Request, _: dict | None = Depends(require_device_http)
):
    try:
        body = await request.json()
    except Exception:
        body = {}
    logger.info(
        "firmware install result: firmware_id=%r success=%r",
        body.get("firmware_id"),
        body.get("is_install_success"),
    )
    return {"code": "200", "msg": "ok"}
