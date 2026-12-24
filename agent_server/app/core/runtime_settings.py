"""Runtime-adjustable agent settings.

`.env` provides the initial defaults; the admin page can override them at
runtime. Overrides are persisted to `data/agent_settings.json` so they survive
a service restart, and they are applied to the shared `Settings` object, which
the TTS/LLM clients read on every request.

NLS credentials are stored in the same file because this is a self-hosted
service.  The admin API never returns the AccessKey secret, and AccessKey ID /
AppKey are masked.

中文说明：管理页提交的覆盖项在内存中原地写入共享 ``Settings``，再序列化到
JSON 文件；启动时按“当前生效值 + 文件覆盖项”合并后整体校验。密钥与配置
同文件保存，但对外只暴露掩码与“已配置”标记。
"""
from __future__ import annotations

import json
import logging
import re
import threading
from dataclasses import replace
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from .prompt_stages import STAGE_IDS, get_stage
from .settings import Settings

logger = logging.getLogger(__name__)

# Curated voices from the Alibaba Cloud NLS voice list.  All of them support
# 16 kHz PCM, which is what the device plays.  Keep the ids in sync with the
# `voice` parameter of the TTS REST API.
# 中文补充：id 必须与 TTS REST 接口的 voice 参数逐字一致，否则合成会失败。
VOICES: tuple[dict[str, str], ...] = (
    {"id": "zhixiaobai", "name": "知小白", "desc": "普通话女声 · 对话数字人（默认）"},
    {"id": "zhixiaoxia", "name": "知小夏", "desc": "普通话女声 · 对话数字人"},
    {"id": "aixia", "name": "艾夏", "desc": "亲和女声 · 客服数字人"},
    {"id": "aimei", "name": "艾美", "desc": "甜美女声"},
    {"id": "aiqi", "name": "艾琪", "desc": "温柔女声"},
    {"id": "siqi", "name": "思琪", "desc": "温柔女声"},
    {"id": "sijia", "name": "思佳", "desc": "标准女声"},
    {"id": "siyue", "name": "思悦", "desc": "温柔女声"},
    {"id": "ruoxi", "name": "若兮", "desc": "温柔女声"},
    {"id": "sitong", "name": "思彤", "desc": "儿童音 · 童声场景"},
    {"id": "aitong", "name": "艾彤", "desc": "儿童音 · 童声场景"},
    {"id": "xiaobei", "name": "小北", "desc": "萝莉女声 · 童声场景"},
    {"id": "aibao", "name": "艾宝", "desc": "萝莉女声 · 童声场景"},
    {"id": "aiying", "name": "艾颖", "desc": "软萌童声 · 精品版"},
    {"id": "jielidou", "name": "杰力豆", "desc": "治愈童声"},
    {"id": "sicheng", "name": "思诚", "desc": "标准男声"},
    {"id": "aida", "name": "艾达", "desc": "标准男声"},
    {"id": "zhishuo", "name": "知硕", "desc": "普通话男声 · 客服数字人"},
)
# 白名单集合：校验时用于快速排除未知音色。
VOICE_IDS = frozenset(item["id"] for item in VOICES)

SECRET_FIELDS = (
    "aliyun_access_key_id",
    "aliyun_access_key_secret",
    "nls_app_key",
    "llm_api_key",
)

FIELD_MAP = {
    # Voice
    "voice": "nls_tts_voice",
    "speech_rate": "nls_tts_speed",
    "volume": "nls_tts_volume",
    "nls_tts_pitch": "nls_tts_pitch",
    # Prompt / behavior
    "stage_id": "stage_id",
    "greeting_text": "greeting_text",
    "idle_timeout_s": "idle_timeout_s",
    "max_history": "max_history",
    "tools_enabled": "tools_enabled",
    "disabled_tools": "disabled_tools",
    "query_plan_enabled": "query_plan_enabled",
    "activities_enabled": "activities_enabled",
    "dialogue_modes_enabled": "dialogue_modes_enabled",
    "dialogue_max_sentences": "dialogue_max_sentences",
    "dialogue_correction_timing": "dialogue_correction_timing",
    "dialogue_allowed_modes": "dialogue_allowed_modes",
    "profile_memory_enabled": "profile_memory_enabled",
    "learning_records_enabled": "learning_records_enabled",
    "story_saves_enabled": "story_saves_enabled",
    "story_auto_save_enabled": "story_auto_save_enabled",
    "daily_assistant_enabled": "daily_assistant_enabled",
    "profile_binding_ttl_s": "profile_binding_ttl_s",
    "profile_retention_days": "profile_retention_days",
    "default_city": "default_city",
    "timezone": "timezone",
    # Endpoint VAD (stage A).  "energy" is the legacy mean-square rollback.
    "vad_provider": "vad_provider",
    "vad_end_ms": "vad_end_ms",
    "vad_short_end_ms": "vad_short_end_ms",
    "vad_slow_end_ms": "vad_slow_end_ms",
    "vad_min_speech_ms": "vad_min_speech_ms",
    "vad_text_assist": "vad_text_assist",
    "stream_reply": "voice_stream_reply",
    "tool_routing": "tool_routing",
    # LLM
    "llm_provider": "llm_provider",
    "llm_base_url": "llm_base_url",
    "llm_model": "llm_model",
    "llm_temperature": "llm_temperature",
    "llm_api_key": "llm_api_key",
    "thinking": "llm_thinking",
    # Alibaba Cloud NLS
    "aliyun_access_key_id": "aliyun_access_key_id",
    "aliyun_access_key_secret": "aliyun_access_key_secret",
    "nls_app_key": "nls_app_key",
    "nls_region": "nls_region",
}

# 模型名：1~80 位字母数字与 . _ : / -，不允许空白和查询串，避免拼接 URL 时注入。
_MODEL_RE = re.compile(r"^[A-Za-z0-9._:/-]{1,80}$")
# NLS 区域：2~64 位小写字母、数字或连字符（如 cn-shanghai）。
_REGION_RE = re.compile(r"^[a-z0-9-]{2,64}$")
# 禁用工具名：1~80 位字母数字与 _ -，与工具注册名的字符集保持一致。
_TOOL_RE = re.compile(r"^[A-Za-z0-9_-]{1,80}$")
# 允许的 LLM 方言；mock 只用于本地/测试环境。
_LLM_PROVIDERS = frozenset({"dashscope", "deepseek", "openai", "ollama", "mock"})


class RuntimeSettingsError(ValueError):
    """管理端提交的配置非法；调用方据此返回 400 并展示具体原因。"""

    pass


def _mask(value: str) -> str:
    """遮蔽密钥：长度 ≤8 时全部隐藏，否则只保留首尾各 4 位。"""
    if not value:
        return ""
    if len(value) <= 8:
        return "***"
    return f"{value[:4]}...{value[-4:]}"


def infer_llm_provider(base_url: str, model: str) -> str:
    """Infer the thinking-parameter dialect from an OpenAI-compatible URL.

    The admin UI only exposes OpenAI-style chat/completions settings.  The
    provider name stays internal so DeepSeek/Qwen/Ollama still get the correct
    thinking payload without asking the user to pick a provider.

    按 URL/model 中的关键字推断；识别不到时按最通用的 openai 方言处理。
    """
    text = f"{base_url or ''} {model or ''}".lower()
    if "deepseek" in text:
        return "deepseek"
    if "dashscope" in text or "aliyuncs.com" in text:
        return "dashscope"
    if "ollama" in text or "11434" in text:
        return "ollama"
    return "openai"


def _snapshot(settings: Settings) -> dict[str, Any]:
    """把共享 Settings 摊平成管理端使用的扁平字段字典（含真实密钥，仅限内部）。"""
    return {
        "voice": settings.nls_tts_voice,
        "speech_rate": int(settings.nls_tts_speed),
        "volume": int(settings.nls_tts_volume),
        "nls_tts_pitch": int(settings.nls_tts_pitch),
        "stage_id": settings.stage_id,
        "greeting_text": settings.greeting_text,
        "idle_timeout_s": int(settings.idle_timeout_s),
        "max_history": int(settings.max_history),
        "tools_enabled": bool(settings.tools_enabled),
        "disabled_tools": list(settings.disabled_tools),
        "query_plan_enabled": bool(settings.query_plan_enabled),
        "activities_enabled": bool(settings.activities_enabled),
        "dialogue_modes_enabled": bool(settings.dialogue_modes_enabled),
        "dialogue_max_sentences": int(settings.dialogue_max_sentences),
        "dialogue_correction_timing": settings.dialogue_correction_timing,
        "dialogue_allowed_modes": list(settings.dialogue_allowed_modes),
        "profile_memory_enabled": bool(settings.profile_memory_enabled),
        "learning_records_enabled": bool(settings.learning_records_enabled),
        "story_saves_enabled": bool(settings.story_saves_enabled),
        "story_auto_save_enabled": bool(settings.story_auto_save_enabled),
        "daily_assistant_enabled": bool(settings.daily_assistant_enabled),
        "profile_binding_ttl_s": int(settings.profile_binding_ttl_s),
        "profile_retention_days": int(settings.profile_retention_days),
        "default_city": settings.default_city,
        "timezone": settings.timezone,
        "vad_provider": settings.vad_provider,
        "vad_end_ms": int(settings.vad_end_ms),
        "vad_short_end_ms": int(settings.vad_short_end_ms),
        "vad_slow_end_ms": int(settings.vad_slow_end_ms),
        "vad_min_speech_ms": int(settings.vad_min_speech_ms),
        "vad_text_assist": bool(settings.vad_text_assist),
        "stream_reply": bool(settings.voice_stream_reply),
        "tool_routing": bool(settings.tool_routing),
        "llm_provider": settings.llm_provider,
        "llm_base_url": settings.llm_base_url,
        "llm_model": settings.llm_model,
        "llm_temperature": float(settings.llm_temperature),
        "llm_api_key": settings.llm_api_key,
        "thinking": bool(settings.llm_thinking),
        "aliyun_access_key_id": settings.aliyun_access_key_id,
        "aliyun_access_key_secret": settings.aliyun_access_key_secret,
        "nls_app_key": settings.nls_app_key,
        "nls_region": settings.nls_region,
    }


def _public(config: dict[str, Any]) -> dict[str, Any]:
    """Mask credentials before returning config to the browser.

    对外视图：AccessKey ID / AppKey 保留首尾各 4 位，secret 与 LLM Key 直接置空，
    并用 ``*_set`` 标记该项是否已配置，前端据此显示“已配置/未配置”。
    """
    data = dict(config)
    for key in ("aliyun_access_key_id", "nls_app_key"):
        value = str(data.get(key) or "")
        data[f"{key}_set"] = bool(value)
        data[key] = _mask(value)
    for key in ("aliyun_access_key_secret", "llm_api_key"):
        value = str(data.get(key) or "")
        data[f"{key}_set"] = bool(value)
        data[key] = ""
    data["disabled_tools"] = list(data.get("disabled_tools") or [])
    return data


def _validate_tools(value: Any) -> list[str]:
    """规范化禁用工具列表：兼容逗号分隔字符串，去重并校验命名与数量上限。"""
    if isinstance(value, str):
        value = value.split(",")
    if not isinstance(value, (list, tuple)):
        raise RuntimeSettingsError("disabled_tools must be a list")
    result: list[str] = []
    for item in value:
        name = str(item or "").strip()
        if not name:
            continue
        if not _TOOL_RE.match(name):
            raise RuntimeSettingsError(f"invalid tool name: {name!r}")
        if name not in result:
            result.append(name)
    if len(result) > 80:
        raise RuntimeSettingsError("too many disabled tools")
    return result


def _validate(config: dict[str, Any]) -> dict[str, Any]:
    """校验并规范化完整配置；任一字段非法都抛 ``RuntimeSettingsError``。

    返回的是只含已知字段的新 dict，调用方可直接用于落盘或写回 Settings。
    """
    voice = str(config.get("voice", "")).strip()
    if voice not in VOICE_IDS:
        raise RuntimeSettingsError(f"unknown voice: {voice!r}")

    try:
        speech_rate = int(config.get("speech_rate"))
    except (TypeError, ValueError) as exc:
        raise RuntimeSettingsError("speech_rate must be an integer") from exc
    if not -500 <= speech_rate <= 500:
        raise RuntimeSettingsError("speech_rate must be between -500 and 500")

    try:
        volume = int(config.get("volume"))
    except (TypeError, ValueError) as exc:
        raise RuntimeSettingsError("volume must be an integer") from exc
    if not 0 <= volume <= 100:
        raise RuntimeSettingsError("volume must be between 0 and 100")

    try:
        pitch = int(config.get("nls_tts_pitch"))
    except (TypeError, ValueError) as exc:
        raise RuntimeSettingsError("nls_tts_pitch must be an integer") from exc
    if not -500 <= pitch <= 500:
        raise RuntimeSettingsError("nls_tts_pitch must be between -500 and 500")

    if "system_prompt" in config:
        # 自由提示词已退役：出现该字段直接拒绝，提示用户改选 stage_id。
        raise RuntimeSettingsError(
            "新版不再接受自由提示词，请选择 stage_id（六套审核模板之一）"
        )
    stage_id = str(config.get("stage_id", "")).strip()
    if stage_id not in STAGE_IDS:
        raise RuntimeSettingsError(f"unknown stage_id: {stage_id!r}")

    greeting_text = str(config.get("greeting_text", "")).strip()
    if len(greeting_text) > 200:
        raise RuntimeSettingsError("greeting_text is too long (max 200 chars)")

    try:
        idle_timeout_s = int(config.get("idle_timeout_s"))
    except (TypeError, ValueError) as exc:
        raise RuntimeSettingsError("idle_timeout_s must be an integer") from exc
    if not 0 <= idle_timeout_s <= 600:
        raise RuntimeSettingsError("idle_timeout_s must be between 0 and 600")

    try:
        max_history = int(config.get("max_history"))
    except (TypeError, ValueError) as exc:
        raise RuntimeSettingsError("max_history must be an integer") from exc
    if not 1 <= max_history <= 50:
        raise RuntimeSettingsError("max_history must be between 1 and 50")

    vad_provider = str(config.get("vad_provider", "adaptive")).strip().lower()
    if vad_provider not in {"adaptive", "energy", "webrtcvad", "auto"}:
        raise RuntimeSettingsError(f"unknown VAD provider: {vad_provider!r}")

    def _range_int(key: str, low: int, high: int) -> int:
        # 闭区间校验；错误信息带上字段名，便于管理页原样展示。
        try:
            value = int(config.get(key))
        except (TypeError, ValueError) as exc:
            raise RuntimeSettingsError(f"{key} must be an integer") from exc
        if not low <= value <= high:
            raise RuntimeSettingsError(f"{key} must be between {low} and {high}")
        return value

    vad_end_ms = _range_int("vad_end_ms", 150, 2000)
    vad_short_end_ms = _range_int("vad_short_end_ms", 100, 1000)
    vad_slow_end_ms = _range_int("vad_slow_end_ms", 300, 3000)
    vad_min_speech_ms = _range_int("vad_min_speech_ms", 40, 2000)
    if vad_short_end_ms > vad_end_ms:
        # 短句端点必须不晚于常规端点，否则“短句优先”策略永远不会命中。
        raise RuntimeSettingsError("vad_short_end_ms must not exceed vad_end_ms")
    if vad_slow_end_ms < vad_end_ms:
        # 慢速端点必须不早于常规端点，用于语速慢、拖音长的场景。
        raise RuntimeSettingsError("vad_slow_end_ms must be at least vad_end_ms")
    vad_text_assist = config.get("vad_text_assist")
    if not isinstance(vad_text_assist, bool):
        raise RuntimeSettingsError("vad_text_assist must be a boolean")
    stream_reply = config.get("stream_reply")
    if not isinstance(stream_reply, bool):
        raise RuntimeSettingsError("stream_reply must be a boolean")
    tool_routing = config.get("tool_routing")
    if not isinstance(tool_routing, bool):
        raise RuntimeSettingsError("tool_routing must be a boolean")

    tools_enabled = config.get("tools_enabled")
    if not isinstance(tools_enabled, bool):
        raise RuntimeSettingsError("tools_enabled must be a boolean")
    disabled_tools = _validate_tools(config.get("disabled_tools"))
    query_plan_enabled = config.get("query_plan_enabled", True)
    if not isinstance(query_plan_enabled, bool):
        raise RuntimeSettingsError("query_plan_enabled must be a boolean")
    activities_enabled = config.get("activities_enabled")
    if not isinstance(activities_enabled, bool):
        raise RuntimeSettingsError("activities_enabled must be a boolean")
    dialogue_modes_enabled = config.get("dialogue_modes_enabled")
    if not isinstance(dialogue_modes_enabled, bool):
        raise RuntimeSettingsError("dialogue_modes_enabled must be a boolean")
    max_sentences = _range_int("dialogue_max_sentences", 1, 8)
    correction_timing = str(
        config.get("dialogue_correction_timing", "immediate")
    ).strip().lower()
    if correction_timing not in {"immediate", "end"}:
        raise RuntimeSettingsError(
            "dialogue_correction_timing must be immediate or end"
        )
    allowed_modes_raw = config.get("dialogue_allowed_modes")
    if not isinstance(allowed_modes_raw, (list, tuple)) or not allowed_modes_raw:
        raise RuntimeSettingsError("dialogue_allowed_modes must be a non-empty list")
    known_modes = {
        "auto", "listen", "concise", "guided", "stepwise",
        "debate", "roleplay", "english", "bedtime", "explore",
    }
    allowed_modes: list[str] = []
    for item in allowed_modes_raw:
        name = str(item or "").strip().lower()
        if not name or name not in known_modes:
            raise RuntimeSettingsError(f"unknown dialogue mode: {item!r}")
        if name not in allowed_modes:
            allowed_modes.append(name)
    if "auto" not in allowed_modes:
        allowed_modes.insert(0, "auto")
    for flag in (
        "profile_memory_enabled",
        "learning_records_enabled",
        "story_saves_enabled",
        "story_auto_save_enabled",
        "daily_assistant_enabled",
    ):
        if not isinstance(config.get(flag), bool):
            raise RuntimeSettingsError(f"{flag} must be a boolean")
    binding_ttl_s = _range_int("profile_binding_ttl_s", 30, 86400)
    retention_days = _range_int("profile_retention_days", 0, 3650)

    default_city = str(config.get("default_city", "")).strip()
    if not default_city:
        raise RuntimeSettingsError("default_city must not be empty")
    if len(default_city) > 40:
        raise RuntimeSettingsError("default_city is too long (max 40 chars)")

    timezone = str(config.get("timezone", "")).strip()
    if not timezone or len(timezone) > 64:
        raise RuntimeSettingsError("timezone must be 1-64 chars")
    try:
        ZoneInfo(timezone)
    except Exception as exc:
        raise RuntimeSettingsError(f"unknown timezone: {timezone}") from exc

    llm_provider = str(config.get("llm_provider", "")).strip().lower()
    if llm_provider not in _LLM_PROVIDERS:
        raise RuntimeSettingsError(f"unknown llm provider: {llm_provider!r}")

    llm_base_url = str(config.get("llm_base_url", "")).strip()
    if not llm_base_url or len(llm_base_url) > 400:
        raise RuntimeSettingsError("llm_base_url must be 1-400 chars")
    parsed = urlsplit(llm_base_url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise RuntimeSettingsError("llm_base_url must be an http(s) URL")

    llm_model = str(config.get("llm_model", "")).strip()
    if not _MODEL_RE.match(llm_model):
        raise RuntimeSettingsError(
            "llm_model must be 1-80 chars of letters, digits, . _ : / -"
        )

    try:
        llm_temperature = float(config.get("llm_temperature"))
    except (TypeError, ValueError) as exc:
        raise RuntimeSettingsError("llm_temperature must be a number") from exc
    if not 0.0 <= llm_temperature <= 2.0:
        raise RuntimeSettingsError("llm_temperature must be between 0 and 2")

    thinking = config.get("thinking")
    if not isinstance(thinking, bool):
        raise RuntimeSettingsError("thinking must be a boolean")

    llm_api_key = str(config.get("llm_api_key", "")).strip()
    if len(llm_api_key) > 400:
        raise RuntimeSettingsError("llm_api_key is too long")

    access_key_id = str(config.get("aliyun_access_key_id", "")).strip()
    if len(access_key_id) > 128:
        raise RuntimeSettingsError("aliyun_access_key_id is too long")
    access_key_secret = str(config.get("aliyun_access_key_secret", "")).strip()
    if len(access_key_secret) > 256:
        raise RuntimeSettingsError("aliyun_access_key_secret is too long")
    nls_app_key = str(config.get("nls_app_key", "")).strip()
    if len(nls_app_key) > 128:
        raise RuntimeSettingsError("nls_app_key is too long")

    nls_region = str(config.get("nls_region", "")).strip()
    if not _REGION_RE.match(nls_region):
        raise RuntimeSettingsError("nls_region must be 2-64 lowercase letters/digits/-")

    return {
        "voice": voice,
        "speech_rate": speech_rate,
        "volume": volume,
        "nls_tts_pitch": pitch,
        "stage_id": stage_id,
        "greeting_text": greeting_text,
        "idle_timeout_s": idle_timeout_s,
        "max_history": max_history,
        "tools_enabled": tools_enabled,
        "disabled_tools": disabled_tools,
        "query_plan_enabled": query_plan_enabled,
        "activities_enabled": activities_enabled,
        "dialogue_modes_enabled": dialogue_modes_enabled,
        "dialogue_max_sentences": max_sentences,
        "dialogue_correction_timing": correction_timing,
        "dialogue_allowed_modes": allowed_modes,
        "profile_memory_enabled": config["profile_memory_enabled"],
        "learning_records_enabled": config["learning_records_enabled"],
        "story_saves_enabled": config["story_saves_enabled"],
        "story_auto_save_enabled": config["story_auto_save_enabled"],
        "daily_assistant_enabled": config["daily_assistant_enabled"],
        "profile_binding_ttl_s": binding_ttl_s,
        "profile_retention_days": retention_days,
        "default_city": default_city,
        "timezone": timezone,
        "vad_provider": vad_provider,
        "vad_end_ms": vad_end_ms,
        "vad_short_end_ms": vad_short_end_ms,
        "vad_slow_end_ms": vad_slow_end_ms,
        "vad_min_speech_ms": vad_min_speech_ms,
        "vad_text_assist": vad_text_assist,
        "stream_reply": stream_reply,
        "tool_routing": tool_routing,
        "llm_provider": llm_provider,
        "llm_base_url": llm_base_url,
        "llm_model": llm_model,
        "llm_temperature": llm_temperature,
        "llm_api_key": llm_api_key,
        "thinking": thinking,
        "aliyun_access_key_id": access_key_id,
        "aliyun_access_key_secret": access_key_secret,
        "nls_app_key": nls_app_key,
        "nls_region": nls_region,
    }


def _apply_nls_region(settings: Settings, old_region: str) -> None:
    """Update derived NLS endpoints when the region changes at runtime.

    域名与协议版本按新区域重新推导；ASR/TTS 地址只在“为空或仍是旧区域默认值”
    时才替换，管理员手工填写的自定义地址保持不变。
    """
    region = settings.nls_region
    if region.startswith("cn-"):
        settings.nls_token_domain = f"nls-meta.{region}.aliyuncs.com"
        settings.nls_token_version = "2019-02-28"
    else:
        settings.nls_token_domain = f"nlsmeta.{region}.aliyuncs.com"
        settings.nls_token_version = "2019-07-17"

    old_asr = f"https://nls-gateway-{old_region}.aliyuncs.com/stream/v1/asr"
    new_asr = f"https://nls-gateway-{region}.aliyuncs.com/stream/v1/asr"
    if not settings.nls_asr_url or settings.nls_asr_url == old_asr:
        settings.nls_asr_url = new_asr

    old_tts = f"https://nls-gateway-{old_region}.aliyuncs.com/stream/v1/tts"
    new_tts = f"https://nls-gateway-{region}.aliyuncs.com/stream/v1/tts"
    if not settings.nls_tts_url or settings.nls_tts_url == old_tts:
        settings.nls_tts_url = new_tts


def _apply(settings: Settings, config: dict[str, Any]) -> None:
    """把已校验的扁平配置写回共享 Settings；disabled_tools 转回 tuple。"""
    old_region = settings.nls_region
    for key, attr in FIELD_MAP.items():
        value = config[key]
        if attr in {"disabled_tools", "dialogue_allowed_modes"}:
            value = tuple(value)
        setattr(settings, attr, value)
    if settings.nls_region != old_region:
        _apply_nls_region(settings, old_region)


def snapshot_settings(settings: Settings) -> dict[str, Any]:
    """Full runtime config currently applied to ``settings``.

    含真实密钥，只用于持久化与内部比较，不能直接返回给浏览器。
    """
    return _snapshot(settings)


def validate_settings_config(config: dict[str, Any]) -> dict[str, Any]:
    """Validate a complete runtime config dict.

    管理 API 在写库前的统一入口；非法配置抛 ``RuntimeSettingsError``。
    """
    return _validate(config)


def copy_with_config(settings: Settings, config: dict[str, Any]) -> Settings:
    """Return a copy of ``settings`` with a validated config applied.

    Device sessions use this to get their own ``Settings`` snapshot without
    mutating the shared global object.

    用 ``dataclasses.replace`` 生成新实例，共享对象不被修改；区域字段的变更
    不会触发派生地址重算，需要时由调用方另行处理。
    """
    attrs: dict[str, Any] = {}
    for key, attr in FIELD_MAP.items():
        value = config[key]
        attrs[attr] = (
            tuple(value)
            if attr in {"disabled_tools", "dialogue_allowed_modes"}
            else value
        )
    return replace(settings, **attrs)


def _clean_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Ignore blank/masked credential fields so a form save keeps secrets.

    空值、含 ``*`` 或 ``...`` 的掩码值都视为“未修改”，直接从载荷中删除，
    避免管理页回显掩码后原样提交、把真实密钥清空。
    """
    clean = dict(payload)
    for key in SECRET_FIELDS:
        if key not in clean:
            continue
        raw = clean.get(key)
        value = "" if raw is None else str(raw).strip()
        if not value or "*" in value or "..." in value:
            clean.pop(key, None)
        else:
            clean[key] = value
    return clean


class RuntimeSettingsStore:
    """Load/save overrides and apply them to the live `Settings` object.

    读写都在同一把线程锁内完成，保证“校验 → 应用 → 落盘”不会被并发保存打断。
    """

    def __init__(self, path: Path):
        self.path = Path(path)
        # 串行化 load/update，避免两个管理请求并发改写同一 JSON 文件。
        self._lock = threading.Lock()

    def defaults(self, settings: Settings) -> dict[str, Any]:
        """返回当前生效值的完整快照，作为“重置为默认”的基线。"""
        return _snapshot(settings)

    def _persisted_secret_keys(self) -> set[str]:
        """Secret fields already overridden in the settings file.

        文件缺失或损坏时按“未持久化”处理，让密钥继续由 .env 提供。
        """
        if not self.path.exists():
            return set()
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return set()
        if not isinstance(raw, dict):
            return set()
        return {key for key in SECRET_FIELDS if key in raw}

    def _write_file(self, config: dict[str, Any], keep_secrets: set[str]) -> None:
        """原子落盘：先写临时文件再 replace，进程中断不会留下半截 JSON。"""
        # 只保留允许持久化的字段：未覆盖过的密钥不复制进 JSON，仍由 .env 提供。
        persisted = {
            key: value
            for key, value in config.items()
            if key not in SECRET_FIELDS or key in keep_secrets
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(
            json.dumps(persisted, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        tmp.replace(self.path)

    def load(self, settings: Settings) -> dict[str, Any]:
        """Apply persisted overrides if the file exists. Invalid files are ignored.

        合并策略为“当前生效值 + 文件中出现的可运行字段”，随后整体校验；
        校验失败时整体忽略该文件，内存配置保持启动时的值。
        """
        if not self.path.exists():
            return _snapshot(settings)
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raise ValueError("root is not an object")
            # 旧文件可能仍带自由提示词字段：忽略它，并标记需要回写迁移。
            migrated = "system_prompt" in raw
            if migrated:
                logger.warning(
                    "retired system_prompt in %s is ignored; stage_id is authoritative",
                    self.path,
                )
            raw_stage = raw.get("stage_id")
            if raw_stage is not None and str(raw_stage).strip() not in STAGE_IDS:
                # 旧文件里的非法 stage 直接丢弃，保留当前模板，同时标记迁移。
                logger.warning(
                    "invalid stage_id %r in %s; keeping the current stage",
                    raw_stage,
                    self.path,
                )
                raw = dict(raw)
                raw.pop("stage_id", None)
                migrated = True
            # 以当前生效值为底，只覆盖文件中存在的已知字段；多余/未知键被忽略。
            merged = _snapshot(settings)
            merged.update({key: raw[key] for key in FIELD_MAP if key in raw})
            config = _validate(merged)
        except (OSError, ValueError, TypeError, RuntimeSettingsError) as exc:
            logger.warning("ignoring invalid runtime settings %s: %s", self.path, exc)
            return _snapshot(settings)

        _apply(settings, config)
        if migrated:
            # Rewrite once so the next startup is a no-op.  Missing secrets
            # stay in .env instead of being copied into this file.
            # 中文补充：迁移后回写一次，使下次启动不再进入迁移分支。
            self._write_file(config, self._persisted_secret_keys())
            logger.info("runtime settings migrated to stage_id=%s", config["stage_id"])
        logger.info(
            "runtime settings loaded: stage=%s(%s) voice=%s rate=%d volume=%d thinking=%s "
            "model=%s tools=%s idle=%ss history=%s vad=%s",
            get_stage(config["stage_id"]).name,
            config["stage_id"],
            config["voice"],
            config["speech_rate"],
            config["volume"],
            config["thinking"],
            config["llm_model"],
            config["tools_enabled"],
            config["idle_timeout_s"],
            config["max_history"],
            config["vad_provider"],
        )
        return config

    def update(
        self,
        settings: Settings,
        payload: dict[str, Any],
        *,
        defaults: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Validate and persist a partial update (or reset to defaults).

        部分更新按“当前值 + 提交值”合并后再整体校验；``reset=true`` 时用
        ``defaults`` 覆盖可调项，但不会把密钥写进 JSON。
        """
        if isinstance(payload, dict) and "system_prompt" in payload:
            # 双保险：即使调用方绕过 _validate，也在加锁前拒绝旧版字段。
            raise RuntimeSettingsError(
                "新版不再接受自由提示词，请选择 stage_id（六套审核模板之一）"
            )
        with self._lock:
            if payload.get("reset"):
                if defaults is None:
                    raise RuntimeSettingsError("defaults are not available")
                config = _validate({**_snapshot(settings), **defaults})
                # 重置按“清空覆盖”处理：JSON 只写回非密钥字段，密钥回到 .env 来源。
                persist_secrets: set[str] = set()
            else:
                clean = _clean_payload(payload)
                merged = _snapshot(settings)
                merged.update({key: clean[key] for key in FIELD_MAP if key in clean})
                # The UI no longer exposes a provider dropdown.  Infer the
                # thinking dialect whenever the OpenAI-style URL/model changes.
                if "llm_provider" not in clean and (
                    "llm_base_url" in clean or "llm_model" in clean
                ):
                    # 推断失败时回落到 openai 方言，不因识别不到而阻断保存。
                    merged["llm_provider"] = infer_llm_provider(
                        str(merged.get("llm_base_url") or ""),
                        str(merged.get("llm_model") or ""),
                    )
                config = _validate(merged)
                # Only write secrets the admin explicitly set; otherwise the
                # .env values stay in .env instead of being copied into JSON.
                # 中文补充：已有持久化密钥保持原样，本次显式提交的密钥才新增。
                persist_secrets = self._persisted_secret_keys() | {
                    key for key in SECRET_FIELDS if key in clean
                }

            _apply(settings, config)
            self._write_file(config, persist_secrets)
        logger.info(
            "runtime settings updated: stage=%s(%s) voice=%s rate=%d volume=%d thinking=%s "
            "model=%s tools=%s idle=%ss history=%s vad=%s",
            get_stage(config["stage_id"]).name,
            config["stage_id"],
            config["voice"],
            config["speech_rate"],
            config["volume"],
            config["thinking"],
            config["llm_model"],
            config["tools_enabled"],
            config["idle_timeout_s"],
            config["max_history"],
            config["vad_provider"],
        )
        return config

    def snapshot(self, settings: Settings) -> dict[str, Any]:
        """当前生效值的内部快照（含真实密钥），供持久化与比较使用。"""
        return _snapshot(settings)

    def public_snapshot(self, settings: Settings) -> dict[str, Any]:
        """管理页可安全展示的配置视图：密钥已掩码或清空。"""
        return _public(_snapshot(settings))

    def public_config(self, config: dict[str, Any]) -> dict[str, Any]:
        """把任意配置 dict 转成可下发的公开视图。"""
        return _public(config)
