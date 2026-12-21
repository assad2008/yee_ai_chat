"""Device-facing endpoints used by the BK7258 firmware.

中文说明：面向 BK7258 设备固件的兼容接口，涵盖旧版启动/心跳、板载页面
读取与下发 AI 配置、语音测试，以及旧 Agora 生命周期的兼容实现。
"""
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
from ...core.version import SERVICE_VERSION
from ...services.tts import TTSError
from ..dependencies import get_settings, require_device_http

logger = logging.getLogger(__name__)

router = APIRouter()

# Fields the board page is allowed to push.  Everything else (credentials,
# tools, temperature, ...) stays admin-only.
# 板载页面只允许推送这些字段；凭据、工具、温度等仍然只能由后台修改。
DEVICE_AGENT_CONFIG_FIELDS = BOARD_CONFIG_FIELDS


def _agent_config_payload(settings: Settings) -> dict:
    """把服务端设置裁剪成板载页面可展示的配置字段。"""
    return board_config_payload(settings)


def _effective_settings(request: Request, device: dict | None) -> Settings:
    """返回该设备合并覆盖后的生效设置；匿名连接回落到全局设置。"""
    settings: Settings = request.app.state.settings
    devices: DeviceStore = request.app.state.devices
    return devices.effective_settings(device, settings)


@router.post("/device")
async def device_compat(
    request: Request,
    settings: Settings = Depends(get_settings),
    device: dict | None = Depends(require_device_http),
):
    """旧固件启动/心跳入口：返回兼容字段并刷新设备在线状态。"""
    if device is not None:
        # No chat session, greeting or audio processing for a standby heartbeat.
        # 心跳不创建会话、不主动打招呼、不做音频处理，只刷新最近活跃时间。
        firmware_version = request.headers.get("x-yee-firmware-version", "")
        pk = int(device["id"])
        ip = request.client.host if request.client else ""

        def _heartbeat() -> None:
            devices = request.app.state.devices
            devices.mark_seen(pk, ip)
            if firmware_version:
                devices.set_firmware_version(pk, firmware_version)

        await asyncio.to_thread(_heartbeat)
    # The old web UI's "测试连接" only checks HTTP 200 + these fields.
    # Actual AI traffic uses /ws.
    # 旧版页面“测试连接”只检查 HTTP 200 与这些字段；真正的 AI 交互走 /ws。
    effective = _effective_settings(request, device)
    # token/token_enable 等是旧固件要求的占位字段，真实鉴权依赖设备令牌。
    return {
        "app_id": "wss-agent",
        "version": SERVICE_VERSION,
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

    中文说明：板载页面进入时拉取当前运行设置；带 ``scope=device`` 时只返回
    该设备合并覆盖后的生效配置。
    """
    if request.query_params.get("scope") == "device":
        if device is None:
            # 设备级作用域要求令牌对应已注册设备，匿名连接不能读取设备配置。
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

    中文说明：板载页面保存后立即生效，无需等待下次唤醒；令牌属于已注册
    设备时写入该设备的覆盖项，不影响其他设备。
    """
    if request.query_params.get("scope") == "device" and device is None:
        raise HTTPException(status_code=403, detail="请使用已注册设备的令牌")
    try:
        payload = await request.json()
    except Exception as exc:
        raise HTTPException(status_code=400, detail="invalid JSON body") from exc
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="body must be a JSON object")

    # 只保留板载页面允许推送的字段，其余字段静默丢弃。
    body = {
        key: value
        for key, value in payload.items()
        if key in DEVICE_AGENT_CONFIG_FIELDS
    }
    # 旧固件可能仍带已下线的提示词字段，单独记录以便回传给页面提示。
    ignored = sorted(
        key for key in LEGACY_BOARD_FIELDS if key in payload
    )
    if device is None and "stage_id" in body:
        # A shared/global role is chosen in the admin console, not pushed by
        # an unauthenticated connection.
        # 共享/全局角色只能在后台选择，不接受匿名连接下发的 stage_id。
        body.pop("stage_id")
        ignored.append("stage_id")
        ignored.sort()
    if not body:
        if ignored:
            # Old firmware pushed only the retired prompt: acknowledge it so
            # the page does not retry, but report that nothing was applied.
            # 旧固件只推送已下线字段时仍返回 200，避免页面反复重试；
            # 同时明确说明本次没有应用任何设置。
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
            # 已注册设备：把字段存成该设备的覆盖项，不影响其他设备。
            devices.update_config(
                int(device["id"]),
                body,
                base=settings,
            )
        except DeviceError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except OSError as exc:
            logger.exception("failed to persist device agent config")
            # 持久化失败按服务端错误处理，参数错误则由 DeviceError 映射为 400。
            raise HTTPException(
                status_code=500, detail="failed to save settings"
            ) from exc
        effective = devices.effective_settings(device, settings)
    else:
        # 匿名连接：只能修改全局运行时设置。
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
        # 配置变更后刷新管道缓存的工具、时区等运行时状态。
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
    """按板载页面保存的参数合成测试语音，返回 WAV 供设备播放。"""
    # The device downloads this WAV and plays it through its speaker.
    # The body carries the settings saved on the board, so the test works
    # even before the next wake-up syncs agent.config.
    # 设备会下载该 WAV 并通过扬声器播放；请求体携带板载页面已保存的参数，
    # 因此即使尚未完成下次唤醒同步也能试听。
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
        # 未传语速/音量时回落到该设备的生效配置。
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
    # 取值范围与后台试听接口保持一致，避免两处校验规则漂移。
    if not -500 <= speech_rate <= 500:
        raise HTTPException(status_code=400, detail="speech_rate out of range")
    if not 0 <= volume <= 100:
        raise HTTPException(status_code=400, detail="volume out of range")

    tts = request.app.state.pipeline.tts
    try:
        # 未指定音色时使用设备生效配置中的音色。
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
    """Debug endpoint showing which device a token belongs to.

    中文说明：调试用接口，返回令牌对应的设备信息与生效配置。
    """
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
    """旧版 Agora 启动接口的兼容实现，不会真正创建会话。"""
    # 返回旧固件期望的固定字段，真实会话由 /ws 建立。
    return {"agent_id": "wss-session", "status": "RUNNING", "channel": "wss"}


@router.post("/agent/stop")
async def agent_stop_compat(_: dict | None = Depends(require_device_http)):
    """旧版 Agora 停止接口的兼容实现，直接返回成功。"""
    return {"ok": True}


@router.get("/firmware/update")
async def firmware_update_compat(_: dict | None = Depends(require_device_http)):
    """旧版 OTA 检查的兼容实现，始终告知没有固件可更新。"""
    # The old Agora OTA check may still run; keep it harmless.
    # 旧版 Agora OTA 检查可能仍会调用，保留无害的空响应。
    return {
        # 旧固件按字符串状态码判断，这里沿用其约定。
        "code": "404",
        "msg": "no firmware configured",
        "data": {"firmwareId": "", "url": ""},
    }


@router.post("/firmware/install-result")
async def firmware_result_compat(
    request: Request, _: dict | None = Depends(require_device_http)
):
    """接收旧固件的安装结果上报，仅记录日志。"""
    try:
        body = await request.json()
    except Exception:
        body = {}
    logger.info(
        "firmware install result: firmware_id=%r success=%r",
        body.get("firmware_id"),
        body.get("is_install_success"),
    )
    # 结果只写日志供排查，接口始终返回成功，避免设备反复重试。
    return {"code": "200", "msg": "ok"}
