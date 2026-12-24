"""Admin UI, runtime settings and TTS preview endpoints.

中文说明：管理后台的页面入口、运行时设置读写、大模型连通性测试、TTS 试听，
以及会话和审计日志查询。
"""
from __future__ import annotations

import logging
import time
from dataclasses import replace
from datetime import datetime, time as dt_time, timedelta, timezone
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, Response

from ...agent.dialogue_preview import (
    run_dialogue_preview,
    run_dialogue_preview_sequence,
)
from ...core.admin_auth import AdminStore
from ...core.audio import pcm_to_wav
from ...core.paths import WEB_DIR
from ...core.prompt_stages import (
    PROMPT_POLICY_VERSION,
    get_stage,
    stage_public_list,
)
from ...core.runtime_settings import (
    FIELD_MAP,
    VOICE_IDS,
    VOICES,
    RuntimeSettingsError,
    RuntimeSettingsStore,
    infer_llm_provider,
)
from ...core.settings import Settings
from ...core.store import SessionStore
from ...core.version import SERVICE_VERSION
from ...knowledge.content_resources import (
    RESOURCE_VERSION,
    content_resource_catalog,
)
from ...services.llm import LLMError, OpenAICompatibleLLM
from ...services.tts import TTSError
from ...services.voice.vad import webrtcvad_available
from ..dependencies import (
    get_admin_store,
    get_settings,
    get_store,
    require_admin,
    require_roles,
)

logger = logging.getLogger(__name__)

router = APIRouter()

# 敏感写操作与付费测试仅限超级管理员与运营账号；全局凭据与恢复默认仅限超级管理员。
require_settings_writer = require_roles("superadmin", "operator")
_GLOBAL_SECRET_KEYS = frozenset(
    {
        "aliyun_access_key_id",
        "aliyun_access_key_secret",
        "nls_app_key",
        "llm_api_key",
    }
)


def _is_masked_secret(value: object) -> bool:
    text = str(value or "").strip()
    return not text or "*" in text or "..." in text


def _mask(value: str) -> str:
    """对密钥类字符串做脱敏，长度不超过 8 位时整体打码。"""
    if not value:
        return ""
    if len(value) <= 8:
        return "***"
    return f"{value[:4]}...{value[-4:]}"


def _admin_timezone(name: str) -> ZoneInfo:
    """解析后台展示用时区，名称非法时回退到 Asia/Shanghai。"""
    try:
        return ZoneInfo(name)
    except Exception:
        # 时区名可能来自用户输入，解析失败时回退默认时区，避免后台页面报错。
        return ZoneInfo("Asia/Shanghai")


def _day_boundary(value: str | None, tz: ZoneInfo, *, next_day: bool = False) -> str:
    """Convert a YYYY-MM-DD filter to an ISO UTC boundary (exclusive for until).

    中文说明：按后台时区把自然日换算成 UTC 时间；``until`` 取次日零点形成
    右开区间，避免漏掉当天最后一秒的数据。
    """
    if not value:
        return ""
    try:
        day = datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError as exc:
        # 日期格式错误属于客户端问题，返回 400 而不是 500。
        raise HTTPException(
            status_code=400, detail="日期格式应为 YYYY-MM-DD"
        ) from exc
    boundary = datetime.combine(day, dt_time.min, tzinfo=tz)
    if next_day:
        # 右开区间：所选日期之后一天的零点。
        boundary += timedelta(days=1)
    return boundary.astimezone(timezone.utc).isoformat(timespec="seconds")


@router.get("/admin/api/config")
async def admin_config(
    request: Request,
    settings: Settings = Depends(get_settings),
    _: None = Depends(require_admin),
):
    """返回后台总览页使用的脱敏配置快照。"""
    devices = getattr(request.app.state, "devices", None)
    # 敏感字段只回传脱敏值或“是否已配置”标记，绝不返回明文密钥。
    return {
        "ok": True,
        "service": settings.service_name,
        "mock_pipeline": settings.mock_pipeline,
        "nls": {
            "region": settings.nls_region,
            "app_key": _mask(settings.nls_app_key),
            "access_key_set": bool(settings.aliyun_access_key_id),
            "access_secret_set": bool(settings.aliyun_access_key_secret),
            "asr_url": settings.nls_asr_url,
            "tts_url": settings.nls_tts_url,
            "voice": settings.nls_tts_voice,
            "speech_rate": settings.nls_tts_speed,
            "volume": settings.nls_tts_volume,
        },
        "llm": {
            "provider": settings.llm_provider,
            "base_url": settings.llm_base_url,
            "model": settings.llm_model,
            "thinking": settings.llm_thinking,
            "api_key_set": bool(settings.llm_api_key),
        },
        "prompt": {
            "stage_id": settings.stage_id,
            "stage_name": get_stage(settings.stage_id).name,
            "policy_version": PROMPT_POLICY_VERSION,
            "editable": False,
        },
        "tools": {
            "enabled": settings.tools_enabled,
            "timezone": settings.timezone,
            "default_city": settings.default_city,
            "web_search": settings.web_search_configured(),
            "weather": "qweather" if settings.qweather_enabled else "open-meteo",
        },
        "vad": {
            "provider": settings.vad_provider,
            "webrtcvad": webrtcvad_available,
            "energy_threshold": settings.vad_energy_threshold,
            "start_ms": settings.vad_start_ms,
            "end_ms": settings.vad_end_ms,
            "short_end_ms": settings.vad_short_end_ms,
            "slow_end_ms": settings.vad_slow_end_ms,
            "min_speech_ms": settings.vad_min_speech_ms,
            "text_assist": settings.vad_text_assist,
        },
        "device": {
            "tokens_configured": len(settings.device_tokens),
            "require_token": settings.require_device_token,
            "registered": devices.count() if devices is not None else 0,
            "enabled": devices.enabled_count() if devices is not None else 0,
        },
        "phase2": {
            "query_plan_enabled": bool(settings.query_plan_enabled),
            "activities_enabled": bool(settings.activities_enabled),
            "dialogue_modes_enabled": bool(settings.dialogue_modes_enabled),
            "resource_version": RESOURCE_VERSION,
        },
        "phase3": {
            "profile_memory_enabled": bool(settings.profile_memory_enabled),
            "learning_records_enabled": bool(settings.learning_records_enabled),
            "story_saves_enabled": bool(settings.story_saves_enabled),
            "daily_assistant_enabled": bool(settings.daily_assistant_enabled),
            "profile_binding_ttl_s": int(settings.profile_binding_ttl_s),
        },
    }


@router.get("/admin/api/settings")
async def admin_settings_get(
    request: Request,
    settings: Settings = Depends(get_settings),
    _: None = Depends(require_admin),
):
    """返回当前运行时设置、默认值、可选音色与工具清单。"""
    runtime: RuntimeSettingsStore = request.app.state.runtime
    pipeline = getattr(request.app.state, "pipeline", None)
    tools = getattr(pipeline, "tools", None)
    return {
        "ok": True,
        "settings": runtime.public_snapshot(settings),
        "defaults": runtime.public_config(request.app.state.runtime_defaults),
        "voices": VOICES,
        "provider": settings.llm_provider,
        "presets": stage_public_list(),
        "stages": stage_public_list(),
        "prompt_policy_version": PROMPT_POLICY_VERSION,
        "prompt_editable": False,
        "tools": tools.catalog() if tools is not None else [],
        "tools_configured": bool(settings.tools_enabled),
        "tools_available": tools is not None and bool(settings.tools_enabled),
        "tools_registry_ready": tools is not None,
    }


@router.get("/admin/api/content/resources")
async def admin_content_resources(
    request: Request,
    kind: str = Query(default="", max_length=32),
    _: None = Depends(require_admin),
):
    """只读内容资源目录：预览、格式校验与重复/同名检查结果。"""
    catalog = content_resource_catalog()
    store = getattr(request.app.state, "content_store", None)
    if store is not None:
        catalog.update(store.catalog_overlay())
    wanted = kind.strip().lower()
    if wanted:
        catalog["resources"] = [
            item
            for item in catalog["resources"]
            if str(item.get("kind") or "").lower() == wanted
        ]
        if not catalog["resources"]:
            raise HTTPException(status_code=404, detail="未知的内容资源类型")
        catalog["summary"] = {
            "types": len(catalog["resources"]),
            "items": sum(int(item.get("count") or 0) for item in catalog["resources"]),
            "validation_ok": all(
                bool((item.get("validation") or {}).get("ok"))
                for item in catalog["resources"]
            ),
            "issue_count": sum(
                int((item.get("validation") or {}).get("issue_count") or 0)
                for item in catalog["resources"]
            ),
        }
    return {"ok": True, **catalog}


@router.post("/admin/api/settings")
async def admin_settings_post(
    request: Request,
    settings: Settings = Depends(get_settings),
    admin: dict = Depends(require_settings_writer),
    admin_store: AdminStore = Depends(get_admin_store),
):
    """更新运行时设置并写入审计日志；``reset=true`` 时恢复默认值。"""
    try:
        payload = await request.json()
    except Exception:
        # 本接口只接受 JSON 对象，解析失败按客户端错误处理。
        raise HTTPException(status_code=400, detail="invalid JSON body")
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="body must be a JSON object")
    reset = payload.get("reset")
    if reset is not None and not isinstance(reset, bool):
        # 只接受真正的布尔值，避免字符串 "false" 被当成真值触发恢复默认。
        raise HTTPException(status_code=400, detail="reset must be a boolean")

    touches_secrets = any(
        key in payload and not _is_masked_secret(payload.get(key))
        for key in _GLOBAL_SECRET_KEYS
    )
    if (reset or touches_secrets) and admin.get("role") != "superadmin":
        raise HTTPException(
            status_code=403,
            detail="只有超级管理员可以修改全局凭据或恢复全部默认设置",
        )

    runtime: RuntimeSettingsStore = request.app.state.runtime
    try:
        runtime.update(
            settings,
            payload,
            defaults=request.app.state.runtime_defaults,
        )
    except RuntimeSettingsError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except OSError as exc:
        logger.exception("failed to persist runtime settings")
        raise HTTPException(status_code=500, detail="failed to save settings") from exc

    # Some tool registries cache the timezone at construction.
    # 部分工具在构造时缓存了时区等配置，这里主动刷新管道运行时状态。
    pipeline = getattr(request.app.state, "pipeline", None)
    if pipeline is not None:
        pipeline.refresh_runtime()

    # Fresh NLS credentials/region need a new CreateToken result.
    # NLS 凭据或区域变更后旧 Token 失效，需要重新获取。
    nls_keys = {
        "aliyun_access_key_id",
        "aliyun_access_key_secret",
        "nls_app_key",
        "nls_region",
    }
    if reset or (nls_keys & set(payload.keys())):
        tokens = getattr(request.app.state, "nls_tokens", None)
        if tokens is not None:
            tokens.invalidate()

    if reset:
        detail = "恢复默认设置"
    else:
        # 审计明细只记录被修改的字段名，不记录具体值，避免泄露密钥。
        changed = sorted(key for key in payload if key in FIELD_MAP)
        detail = "修改：" + ", ".join(changed) if changed else "无变更"
    admin_store.audit(
        "settings_reset" if reset else "settings_updated",
        username=admin.get("username", ""),
        role=admin.get("role", ""),
        target="agent_settings",
        detail=detail,
        ip=request.client.host if request.client else "",
    )
    return {"ok": True, "settings": runtime.public_snapshot(settings)}


@router.post("/admin/api/llm/test")
async def admin_llm_test(
    request: Request,
    settings: Settings = Depends(get_settings),
    _: dict = Depends(require_settings_writer),
):
    """用请求中的参数临时构造客户端，测试大模型接口是否连通。"""
    try:
        payload = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="请求体不是有效的 JSON")
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="请求体必须是 JSON 对象")

    base_url = str(payload.get("llm_base_url") or settings.llm_base_url).strip()
    parsed = urlsplit(base_url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        # 只允许 http(s)，避免测试请求被指向 file:// 等本地协议。
        raise HTTPException(status_code=400, detail="接口地址必须是 http(s) URL")
    model = str(payload.get("llm_model") or settings.llm_model).strip()
    if not model or len(model) > 80:
        raise HTTPException(status_code=400, detail="模型名称不能为空且不超过 80 字")
    provider = str(payload.get("llm_provider") or "").strip().lower()
    if not provider:
        provider = infer_llm_provider(base_url, model)
    if provider not in {"dashscope", "deepseek", "openai", "ollama", "mock"}:
        raise HTTPException(status_code=400, detail=f"不支持的接口类型：{provider}")
    try:
        temperature = float(
            payload.get("llm_temperature", settings.llm_temperature)
        )
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail="温度必须是数字") from exc
    if not 0.0 <= temperature <= 2.0:
        # 温度范围与主流 OpenAI 兼容接口一致，超出直接拒绝。
        raise HTTPException(status_code=400, detail="温度必须在 0 到 2 之间")
    thinking = payload.get("thinking", settings.llm_thinking)
    if not isinstance(thinking, bool):
        raise HTTPException(status_code=400, detail="thinking 必须是布尔值")

    api_key = str(payload.get("llm_api_key") or "").strip()
    if "*" in api_key or "..." in api_key:
        # 前端回显的是脱敏占位串（含 * 或 ...），不能当成真实密钥。
        api_key = ""
    test_settings = replace(
        settings,
        llm_provider=provider,
        llm_base_url=base_url,
        llm_model=model,
        llm_temperature=temperature,
        llm_api_key=api_key or settings.llm_api_key,
        llm_thinking=thinking,
    )
    llm = OpenAICompatibleLLM(test_settings)
    started = time.perf_counter()
    try:
        reply = await llm.chat(
            [{"role": "user", "content": "请只回复：OK"}]
        )
    except LLMError as exc:
        # 上游返回鉴权/限流等业务错误时直接透出原因，状态统一映射为 502。
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("LLM API test failed")
        raise HTTPException(status_code=502, detail="大模型 API 测试失败") from exc
    finally:
        await llm.aclose()

    # 测试耗时换算为毫秒，方便前端直接展示。
    latency_ms = int((time.perf_counter() - started) * 1000)
    return {
        "ok": True,
        "provider": provider,
        "base_url": base_url,
        "model": model,
        "temperature": temperature,
        "thinking": thinking,
        "latency_ms": latency_ms,
        # 只回传前 500 字，避免模型输出把响应体撑得过大。
        "reply": reply[:500],
        "api_key_set": bool(test_settings.llm_api_key),
    }


@router.get("/admin/api/presets")
async def admin_presets(
    _: None = Depends(require_admin),
):
    """Read-only list of the six reviewed templates.

    中文说明：返回六套审核过的角色模板，后台仅可查看、不可编辑。
    """
    return {
        "ok": True,
        "presets": stage_public_list(),
        "policy_version": PROMPT_POLICY_VERSION,
        "editable": False,
    }


@router.post("/admin/api/presets")
async def admin_preset_create(
    request: Request,
    admin: dict = Depends(require_settings_writer),
    admin_store: AdminStore = Depends(get_admin_store),
):
    """已下线的自定义提示词创建入口，明确拒绝并记录审计。"""
    # Free-form prompts are retired; keep the endpoint explicit so old pages
    # get a clear reason instead of silently storing an unused text.
    # 自由提示词已下线；保留该端点是为了让旧页面收到明确原因，而不是静默保存无效文本。
    admin_store.audit(
        "prompt_preset_rejected",
        username=admin.get("username", ""),
        role=admin.get("role", ""),
        target="prompt_presets",
        detail="拒绝创建自由提示词模板",
        ip=request.client.host if request.client else "",
    )
    raise HTTPException(
        status_code=403,
        detail="新版只提供六套审核过的角色模板，不再支持创建自定义提示词",
    )


@router.delete("/admin/api/presets/{preset_id}")
async def admin_preset_delete(
    preset_id: str,
    request: Request,
    admin: dict = Depends(require_settings_writer),
    admin_store: AdminStore = Depends(get_admin_store),
):
    """已下线的模板删除入口，统一返回 403 并记录审计。"""
    admin_store.audit(
        "prompt_preset_rejected",
        username=admin.get("username", ""),
        role=admin.get("role", ""),
        target=preset_id,
        detail="拒绝删除只读角色模板",
        ip=request.client.host if request.client else "",
    )
    raise HTTPException(status_code=403, detail="角色模板为受控只读内容，不能删除")


@router.post("/admin/api/tts/preview")
async def admin_tts_preview(
    request: Request,
    settings: Settings = Depends(get_settings),
    _: dict = Depends(require_settings_writer),
):
    """合成一段短语音供后台试听，成功时返回 WAV 音频流。"""
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}

    text = str(payload.get("text") or "你好呀，我是小艾，很高兴见到你。").strip()
    if not text:
        raise HTTPException(status_code=400, detail="text must not be empty")
    # 限制 100 字：试听只需要短句，同时避免一次合成过长文本拖慢后台。
    text = text[:100]

    voice = str(payload.get("voice") or settings.nls_tts_voice)
    if voice not in VOICE_IDS:
        # 音色必须在受支持列表中，不能把任意字符串透传给上游 TTS。
        raise HTTPException(status_code=400, detail=f"unknown voice: {voice}")
    try:
        speech_rate = int(payload.get("speech_rate", settings.nls_tts_speed))
        volume = int(payload.get("volume", settings.nls_tts_volume))
    except (TypeError, ValueError):
        raise HTTPException(
            status_code=400,
            detail="speech_rate and volume must be integers",
        )
    # 语速与音量的取值范围与阿里云 TTS 接口的约定保持一致。
    if not -500 <= speech_rate <= 500:
        raise HTTPException(status_code=400, detail="speech_rate out of range")
    if not 0 <= volume <= 100:
        raise HTTPException(status_code=400, detail="volume out of range")

    tts = request.app.state.pipeline.tts
    # 复用与服务相同的 TTS 实例，保证试听效果和真实对话一致。
    try:
        pcm = await tts.synthesize(
            text,
            voice=voice,
            speech_rate=speech_rate,
            volume=volume,
        )
    except TTSError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("TTS preview failed")
        raise HTTPException(status_code=502, detail="TTS preview failed") from exc
    if not pcm:
        raise HTTPException(status_code=502, detail="TTS returned empty audio")

    wav = pcm_to_wav(pcm, settings.sample_rate)
    # 试听音频不允许缓存，每次请求都重新合成。
    return Response(
        content=wav,
        media_type="audio/wav",
        headers={"Cache-Control": "no-store"},
    )


# Views served by the single-page admin console. Each one is a real URL so
# refresh, deep links and browser back/forward all work. The JSON API lives
# under /admin/api/* and is registered before these routes.
# 后台单页应用的视图白名单：每个视图对应独立 URL，刷新与浏览器前进后退都可用。
ADMIN_PAGE_VIEWS = frozenset(
    {
        "overview",
        "devices",
        "llm",
        "voice",
        "prompt",
        "content",
        "sessions",
        "dialogue",
        "audit",
        "account",
    }
)


def _render_admin_page() -> HTMLResponse:
    """读取后台单页 HTML；文件缺失时返回 500 而不是抛出内部异常。"""
    page = WEB_DIR / "index.html"
    try:
        html = page.read_text(encoding="utf-8")
    except OSError:
        logger.exception("admin page is missing: %s", page)
        raise HTTPException(status_code=500, detail="admin page is missing")
    return HTMLResponse(html, headers={"Cache-Control": "no-store"})


@router.get("/admin", response_class=HTMLResponse, include_in_schema=False)
async def admin_page():
    """后台单页应用入口。"""
    return _render_admin_page()


@router.get(
    "/admin/sessions/{session_id}",
    response_class=HTMLResponse,
    include_in_schema=False,
)
async def admin_session_page(session_id: str):
    """会话详情页入口：校验路径参数后返回同一个单页应用。"""
    if not session_id.isdigit():
        # 会话 ID 必须为数字，其余路径一律当作页面不存在。
        raise HTTPException(status_code=404, detail="页面不存在")
    return _render_admin_page()


@router.get(
    "/admin/{view}",
    response_class=HTMLResponse,
    include_in_schema=False,
)
async def admin_view_page(view: str):
    """后台各视图页入口，仅放行白名单内的视图名。"""
    if view not in ADMIN_PAGE_VIEWS:
        raise HTTPException(status_code=404, detail="页面不存在")
    return _render_admin_page()



@router.get("/admin/api/dashboard")
async def admin_dashboard(
    request: Request,
    settings: Settings = Depends(get_settings),
    store: SessionStore = Depends(get_store),
    admin_store: AdminStore = Depends(get_admin_store),
    admin: dict = Depends(require_admin),
):
    """后台总览数据：服务状态、配置、会话、设备与当前管理员信息。"""
    tz = _admin_timezone(settings.timezone)
    # 按后台配置的时区取“今天”零点，再换算成 UTC 查询当天统计。
    today_start = (
        datetime.now(tz)
        .replace(hour=0, minute=0, second=0, microsecond=0)
        .astimezone(timezone.utc)
        .isoformat(timespec="seconds")
    )
    today = store.stats_since(today_start)
    # 启动时间缺失时以当前时间兜底，保证 uptime 恒为非负整数。
    started_at = float(getattr(request.app.state, "started_at", time.time()))
    uptime = max(0, int(time.time() - started_at))
    tools = getattr(getattr(request.app.state, "pipeline", None), "tools", None)
    devices = request.app.state.devices
    live = getattr(request.app.state, "live_sessions", {})
    # 在线设备由实时 WebSocket 连接与设备最近活跃时间共同判定。
    online_devices = devices.presence(live)
    stage_name = get_stage(settings.stage_id).name

    diagnostics = getattr(request.app.state, "diagnostics", None)
    turns_enabled = bool(
        getattr(settings, "turn_diagnostics_enabled", True) and diagnostics is not None
    )
    quality = diagnostics.stats_since(today_start, tz=tz) if turns_enabled else None

    return {
        "ok": True,
        "service": {
            "name": settings.service_name,
            "version": SERVICE_VERSION,
            "started_at": datetime.fromtimestamp(
                started_at, tz=timezone.utc
            ).isoformat(timespec="seconds"),
            "uptime_s": uptime,
            "mock_pipeline": settings.mock_pipeline,
        },
        "config": {
            "configured": settings.configured(),
            "nls_configured": settings.nls_configured(),
            "llm_configured": settings.llm_configured(),
            "llm_provider": settings.llm_provider,
            "llm_model": settings.llm_model,
            "weather": "qweather" if settings.qweather_enabled else "open-meteo",
            "web_search": settings.web_search_configured(),
            "tools_available": bool(tools),
            "tools_enabled": bool(settings.tools_enabled),
            "device_token_required": settings.require_device_token,
        },
        "sessions": {
            "active": int(getattr(request.app.state, "active_sessions", 0)),
            "total": store.count(),
            "today_sessions": today["sessions"],
            "today_turns": today["turns"],
        },
        "devices": {
            "total": devices.count(),
            "enabled": devices.enabled_count(),
            "online": len(online_devices),
        },
        "runtime": {
            "voice": settings.nls_tts_voice,
            "speech_rate": settings.nls_tts_speed,
            "volume": settings.nls_tts_volume,
            "thinking": settings.llm_thinking,
            "model": settings.llm_model,
            "llm_base_url": settings.llm_base_url,
            "llm_temperature": settings.llm_temperature,
            "nls_region": settings.nls_region,
            "disabled_tools": list(settings.disabled_tools),
            "greeting_text": settings.greeting_text,
            "idle_timeout_s": settings.idle_timeout_s,
            "max_history": settings.max_history,
            "default_city": settings.default_city,
            "timezone": settings.timezone,
            "stage_id": settings.stage_id,
            "stage_name": stage_name,
            "policy_version": PROMPT_POLICY_VERSION,
        },
        "admin": {
            "current": admin.get("username", ""),
            "role": admin.get("role", ""),
            "user_count": admin_store.user_count(),
        },
        "capabilities": {
            "turns": turns_enabled,
            "dialogue_preview": bool(getattr(settings, "dialogue_preview_enabled", True)),
            "device_token_reveal": admin.get("role") in {"superadmin", "operator"},
        },
        "quality": quality,
    }


@router.get("/admin/api/turns")
async def admin_turns(
    request: Request,
    limit: int = Query(default=7, ge=1, le=50),
    device_id: str = Query(default="", max_length=80),
    before: str = Query(default="", max_length=160),
    settings: Settings = Depends(get_settings),
    _: dict = Depends(require_admin),
):
    """分页返回最近真实语音轮次摘要（受 ``turn_diagnostics_enabled`` 控制）。"""
    diagnostics = getattr(request.app.state, "diagnostics", None)
    if diagnostics is None or not getattr(settings, "turn_diagnostics_enabled", True):
        raise HTTPException(status_code=404, detail="轮次诊断采集未启用")
    turns, next_cursor = diagnostics.list_turns(
        limit=limit,
        device_id=device_id.strip(),
        before=before.strip(),
    )
    return {
        "ok": True,
        "count": len(turns),
        "turns": turns,
        "next_cursor": next_cursor,
        "devices_seen": diagnostics.list_devices_seen(),
        "dropped_count": diagnostics.dropped_count,
    }


@router.get("/admin/api/turns/{turn_id}")
async def admin_turn_detail(
    turn_id: str,
    request: Request,
    settings: Settings = Depends(get_settings),
    _: dict = Depends(require_admin),
):
    """返回单轮详情，含时间区间、逻辑工具终态和设备回执状态。"""
    diagnostics = getattr(request.app.state, "diagnostics", None)
    if diagnostics is None or not getattr(settings, "turn_diagnostics_enabled", True):
        raise HTTPException(status_code=404, detail="轮次诊断采集未启用")
    turn = diagnostics.get_turn(turn_id)
    if turn is None:
        raise HTTPException(status_code=404, detail="轮次记录不存在")
    return {"ok": True, "turn": turn}


@router.post("/admin/api/dialogue/preview")
async def admin_dialogue_preview(
    request: Request,
    settings: Settings = Depends(get_settings),
    admin: dict = Depends(require_settings_writer),
    admin_store: AdminStore = Depends(get_admin_store),
):
    """隔离对话预演接口：仅接受 ``dry_run=true``，零真实副作用。"""
    if not getattr(settings, "dialogue_preview_enabled", True):
        raise HTTPException(status_code=403, detail="对话调试预演功能已关闭")
    try:
        payload = await request.json()
    except Exception as exc:
        raise HTTPException(status_code=400, detail="请求体不是有效的 JSON") from exc
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="请求体必须是 JSON 对象")

    dry_run = payload.get("dry_run", True)
    if dry_run is not True:
        raise HTTPException(status_code=400, detail="当前版本只支持 dry_run=true 隔离预演")
    for forbidden in ("device_id", "target_url", "execute", "callback"):
        if payload.get(forbidden):
            raise HTTPException(status_code=400, detail=f"隔离预演不允许指定 {forbidden}")

    text = str(payload.get("text") or "").strip()
    stage_id = str(payload.get("stage_id") or "").strip() or None
    tools = getattr(getattr(request.app.state, "pipeline", None), "tools", None)
    catalog_names = [item["name"] for item in tools.catalog()] if tools is not None else None

    try:
        result = run_dialogue_preview(
            text,
            settings,
            stage_id=stage_id,
            catalog_names=catalog_names,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    # 审计仅记录操作者、测试 ID 与结果代码，不保存原始测试文本。
    admin_store.audit(
        "dialogue_preview",
        username=admin.get("username", ""),
        role=admin.get("role", ""),
        target=result["preview_id"],
        detail=f"{result['decision']} / {result['reason_code']}",
        ip=request.client.host if request.client else "",
    )
    return {"ok": True, **result}


@router.post("/admin/api/dialogue/preview-sequence")
async def admin_dialogue_preview_sequence(
    request: Request,
    settings: Settings = Depends(get_settings),
    admin: dict = Depends(require_settings_writer),
    admin_store: AdminStore = Depends(get_admin_store),
):
    """多轮隔离预演：每批使用全新内存会话，不访问真实设备、网络或会话库。"""
    if not getattr(settings, "dialogue_preview_enabled", True):
        raise HTTPException(status_code=403, detail="对话调试预演功能已关闭")
    try:
        payload = await request.json()
    except Exception as exc:
        raise HTTPException(status_code=400, detail="请求体不是有效的 JSON") from exc
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="请求体必须是 JSON 对象")
    if payload.get("dry_run", True) is not True:
        raise HTTPException(status_code=400, detail="当前版本只支持 dry_run=true 隔离预演")
    for forbidden in ("device_id", "target_url", "execute", "callback"):
        if payload.get(forbidden):
            raise HTTPException(status_code=400, detail=f"隔离预演不允许指定 {forbidden}")
    turns = payload.get("turns")
    if not isinstance(turns, list):
        raise HTTPException(status_code=400, detail="turns 必须是数组")
    if len(turns) > 12:
        raise HTTPException(status_code=400, detail="一次最多预演 12 轮")
    for item in turns:
        if not isinstance(item, (str, dict)):
            raise HTTPException(status_code=400, detail="每轮输入必须是文本或对象")
        if isinstance(item, dict):
            for forbidden in ("device_id", "target_url", "execute", "callback"):
                if item.get(forbidden):
                    raise HTTPException(
                        status_code=400,
                        detail=f"隔离预演不允许指定 {forbidden}",
                    )
    stage_id = str(payload.get("stage_id") or "").strip() or None
    fixture = str(payload.get("fixture") or "standard").strip() or "standard"
    tools = getattr(getattr(request.app.state, "pipeline", None), "tools", None)
    catalog_names = [item["name"] for item in tools.catalog()] if tools is not None else None
    try:
        result = await run_dialogue_preview_sequence(
            turns,
            settings,
            stage_id=stage_id,
            fixture=fixture,
            catalog_names=catalog_names,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("dialogue preview sequence failed")
        raise HTTPException(status_code=500, detail="隔离预演执行失败") from exc

    admin_store.audit(
        "dialogue_preview",
        username=admin.get("username", ""),
        role=admin.get("role", ""),
        target=result["preview_id"],
        detail=(
            f"sequence / {result['fixture']} / {result['summary']['turn_count']} turns / "
            + ",".join(str(item["decision"]) for item in result["turns"])
        ),
        ip=request.client.host if request.client else "",
    )
    return {"ok": True, **result}


@router.get("/admin/api/sessions")
async def admin_sessions(
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    device_id: str = Query(default="", max_length=80),
    since: str | None = Query(default=None),
    until: str | None = Query(default=None),
    settings: Settings = Depends(get_settings),
    store: SessionStore = Depends(get_store),
    _: None = Depends(require_admin),
):
    """分页查询会话列表，支持按设备与日期区间筛选。"""
    tz = _admin_timezone(settings.timezone)
    # 日期筛选按后台时区换算成 UTC 边界；until 取次日零点形成右开区间。
    since_iso = _day_boundary(since, tz)
    until_iso = _day_boundary(until, tz, next_day=True)
    # 设备 ID 去除首尾空白，空串表示不按设备过滤。
    sessions = store.list(
        limit,
        offset,
        device_id=device_id.strip(),
        since=since_iso,
        until=until_iso,
    )
    total = store.count(
        device_id=device_id.strip(),
        since=since_iso,
        until=until_iso,
    )
    return {
        "ok": True,
        "count": len(sessions),
        "total": total,
        "offset": offset,
        "limit": limit,
        "sessions": sessions,
    }


@router.get("/admin/api/sessions/{session_id}")
async def admin_session_detail(
    session_id: int,
    store: SessionStore = Depends(get_store),
    _: None = Depends(require_admin),
):
    """返回单个会话及其消息记录。"""
    session = store.get(session_id)
    if session is None:
        raise HTTPException(status_code=404, detail="会话不存在")
    messages = store.messages(session_id)
    return {
        "ok": True,
        "session": session,
        "message_count": len(messages),
        "messages": messages,
    }


@router.get("/admin/api/audit")
async def admin_audit(
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    action: str = Query(default="", max_length=64),
    username: str = Query(default="", max_length=64),
    admin_store: AdminStore = Depends(get_admin_store),
    _: None = Depends(require_admin),
):
    """分页查询管理员审计日志，支持按动作与用户名过滤。"""
    # 分页参数已由 Query 校验（limit≤500、offset≥0）；过滤条件去除首尾空白。
    entries = admin_store.list_audit(
        limit,
        offset,
        action=action.strip(),
        username=username.strip(),
    )
    total = admin_store.count_audit(
        action=action.strip(),
        username=username.strip(),
    )
    return {
        "ok": True,
        "count": len(entries),
        "total": total,
        "offset": offset,
        "limit": limit,
        "entries": entries,
    }
