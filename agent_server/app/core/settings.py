"""Runtime configuration for the self-hosted WebSocket agent.

中文说明：全项目的配置入口。dataclass 字段给出默认值，``Settings.from_env``
读取进程环境变量（存在 .env 时先加载）并覆盖，下游模块只读取组装好的对象。
"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from pathlib import Path

from .prompt_stages import DEFAULT_STAGE_ID, compose_stage_prompt, normalize_stage_id

logger = logging.getLogger(__name__)

try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover
    load_dotenv = None


def _env(name: str, default: str = "") -> str:
    """读取环境变量并去除首尾空白；变量不存在时返回 ``default``，存在但为空则返回空串。"""
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip()


def _env_int(name: str, default: int) -> int:
    """读取整数；未设置或空串时用默认值，非数字内容由 ``int()`` 抛 ValueError。"""
    raw = _env(name, "")
    if raw == "":
        return default
    return int(raw)


def _env_float(name: str, default: float) -> float:
    """读取浮点数；未设置或空串时用默认值，单位由调用处字段名标注。"""
    raw = _env(name, "")
    if raw == "":
        return default
    return float(raw)


def _env_bool(name: str, default: bool = False) -> bool:
    """读取布尔值；仅 1/true/yes/on（不区分大小写）为真，其余一律为假。"""
    raw = _env(name, "")
    if raw == "":
        return default
    return raw.lower() in {"1", "true", "yes", "on"}


def _env_list(name: str) -> tuple[str, ...]:
    """按逗号分隔读取列表；丢弃空白项，返回不可变 tuple 便于安全共享。"""
    return tuple(item.strip() for item in _env(name, "").split(",") if item.strip())


# 兼容占位：旧代码可能仍从这里导入提示词，实际内容已统一由 prompt_stages 提供。
DEFAULT_SYSTEM_PROMPT = ""  # retired; the prompt comes from prompt_stages


@dataclass(slots=True)
class Settings:
    """进程级配置快照；字段默认值即“未配置”时的安全取值。

    ``from_env`` 负责组装实例；运行时覆盖由 runtime_settings 负责，
    本类只保存最终值，不做 I/O。
    """

    service_name: str = "Yee Agent Server"
    host: str = "0.0.0.0"
    port: int = 8000
    log_level: str = "INFO"
    # Optional rotating application log file. Empty means stdout only.
    log_file: Path | None = None
    data_dir: Path = field(default_factory=lambda: Path("data"))
    db_path: Path = field(default_factory=lambda: Path("data/sessions.db"))

    # Device authentication. The device appends ?token=<device token> to /ws.
    device_tokens: tuple[str, ...] = field(default_factory=tuple)
    admin_token: str = ""
    require_device_token: bool = True

    # Admin UI accounts.  ADMIN_USERNAME/ADMIN_PASSWORD are only used to create
    # the first superadmin when the user table is empty; afterwards the database
    # is authoritative.  Set both to empty to use the /admin first-run form.
    admin_username: str = ""
    admin_password: str = ""
    # 管理端登录态有效期 7 天、空闲 24 小时后失效；这两个字段的单位都是秒。
    admin_session_ttl_s: int = 7 * 24 * 3600
    admin_session_idle_s: int = 24 * 3600
    # 连续登录失败 5 次后锁定 600 秒，用于阻挡在线暴力猜解。
    admin_login_max_failures: int = 5
    admin_login_lock_s: int = 600
    # auto | always | never. "never" is a workaround for proxies that
    # incorrectly report X-Forwarded-Proto: https while the page is HTTP.
    admin_cookie_secure: str = "auto"
    # Extra origins trusted for admin POSTs when a reverse proxy rewrites Host.
    # Entries may be full origins (https://admin.example.com) or bare hostnames.
    admin_allowed_origins: tuple[str, ...] = field(default_factory=tuple)

    # Alibaba Cloud Intelligent Speech Interaction (NLS).
    aliyun_access_key_id: str = ""
    aliyun_access_key_secret: str = ""
    nls_app_key: str = ""
    nls_region: str = "cn-shanghai"
    nls_token_domain: str = "nls-meta.cn-shanghai.aliyuncs.com"
    nls_token_version: str = "2019-07-17"
    nls_asr_url: str = "https://nls-gateway-cn-shanghai.aliyuncs.com/stream/v1/asr"
    nls_asr_streaming: bool = True
    # Intermediate NLS results let the VAD consider short words and spoken
    # pauses, but the acoustic endpoint still owns the final decision.
    nls_asr_intermediate: bool = True
    nls_asr_ws_url: str = ""
    # 传给 NLS 的 max_sentence_silence：连续静音 1000 ms 判定一句结束（限制 200~2000）。
    nls_asr_silence_ms: int = 1000
    # Streaming ASR must finish in bounded time even when its sender died.
    # 中文补充：开始、排空、取最终结果、收尾与降级各段都有上界，
    # 避免上行发送端消失后整条链路永久挂起。
    asr_start_timeout_s: float = 3.0
    asr_drain_timeout_ms: int = 300
    asr_final_timeout_ms: int = 800
    asr_finish_timeout_s: float = 2.0
    asr_fallback_timeout_s: float = 1.8
    asr_queue_ms: int = 1000
    nls_tts_url: str = "https://nls-gateway-cn-shanghai.aliyuncs.com/stream/v1/tts"
    nls_tts_streaming: bool = True
    nls_tts_ws_url: str = ""
    nls_tts_voice: str = "zhixiaobai"
    # NLS 音量取值 0~100；语速与音调是 -500~500 的整数偏移，0 表示原声。
    nls_tts_volume: int = 50
    nls_tts_speed: int = 0
    nls_tts_pitch: int = 0
    nls_timeout: float = 20.0

    # LLM: Alibaba DashScope Qwen by default; also supports DeepSeek/OpenAI/Ollama.
    llm_provider: str = "dashscope"
    llm_base_url: str = "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions"
    llm_api_key: str = ""
    llm_model: str = "qwen-plus"
    llm_temperature: float = 0.7
    # 限制单次生成长度：语音播报不宜过长，过大则单轮播报时间与 token 开销都会上升。
    llm_max_tokens: int = 200
    llm_timeout: float = 20.0
    # DeepSeek/Qwen thinking mode costs latency and tokens; off by default.
    llm_thinking: bool = False
    voice_prefetch: bool = True
    # Stage B: new-protocol clients may receive separate text deltas and PCM
    # as soon as the first clause is confirmed.
    voice_stream_reply: bool = True
    tool_routing: bool = True
    # One structured VOICE_TRACE summary and timeline per turn at INFO.
    voice_trace: bool = True
    # Phase 2 observability and isolated dry-run debug toggles (independently controllable).
    turn_diagnostics_enabled: bool = True
    dialogue_preview_enabled: bool = True
    # Phase-two learning/entertainment activities can be disabled at runtime
    # without losing already committed in-memory progress until reconnect.
    query_plan_enabled: bool = True
    activities_enabled: bool = True
    dialogue_modes_enabled: bool = True
    dialogue_max_sentences: int = 3
    dialogue_correction_timing: str = "immediate"
    dialogue_allowed_modes: tuple[str, ...] = (
        "auto",
        "listen",
        "concise",
        "guided",
        "stepwise",
        "debate",
        "roleplay",
        "english",
        "bedtime",
        "explore",
    )
    # Phase-three personalization stays off by default.  Authority is never
    # inferred from a nickname or the model; only a short-lived admin binding
    # for this device/session can expose profile-owned rows.
    profile_memory_enabled: bool = False
    learning_records_enabled: bool = False
    story_saves_enabled: bool = True
    story_auto_save_enabled: bool = False
    daily_assistant_enabled: bool = True
    profile_binding_ttl_s: int = 7200
    # 0 keeps personal records until an administrator deletes them.  A
    # positive value enables periodic retention cleanup in days.
    profile_retention_days: int = 0
    # One of the six reviewed role templates.  ``system_prompt`` is derived
    # from this id and cannot be overridden by free text.
    stage_id: str = DEFAULT_STAGE_ID
    # 保留的历史对话轮数上限（每轮含用户与助手两条消息），调大会增加延迟与开销。
    max_history: int = 12
    greeting_text: str = "你好呀，我是小艾，很高兴见到你。"
    # End the conversation after this many seconds without a new utterance.
    # 0 disables the server-side idle timer (the firmware still has a fallback).
    idle_timeout_s: float = 30.0

    # Function-calling tools exposed to the LLM.
    tools_enabled: bool = True
    disabled_tools: tuple[str, ...] = field(default_factory=tuple)
    timezone: str = "Asia/Shanghai"
    default_city: str = "西安"
    # 单次工具调用 12 秒超时；同一回合最多 3 轮工具往返，防止递归调用失控。
    tool_timeout: float = 12.0
    tool_max_rounds: int = 3

    # Weather: QWeather when credentials are set, Open-Meteo otherwise.
    # Either an API Key or an Ed25519 JWT (kid + ProjectID + private key).
    qweather_api_key: str = ""
    qweather_api_host: str = "devapi.qweather.com"
    qweather_kid: str = ""
    qweather_project_id: str = ""
    qweather_private_key: str = ""
    # JWT 有效期 3600 秒：需覆盖单次请求耗时，并为时钟偏差与重试留出余量。
    qweather_token_ttl: int = 3600

    # DeepSeek Search API used by the web_search tool.
    web_search_enabled: bool = True
    web_search_url: str = "https://api.deepseek.com/v1/tools/search"
    web_search_api_key: str = ""
    web_search_timeout: float = 12.0

    # VAD / audio.
    # "energy" keeps the legacy mean-square threshold (rollback path).
    # "adaptive" removes DC, learns the noise floor and counts voiced ms.
    vad_provider: str = "adaptive"  # adaptive | energy | webrtcvad
    # 旧版 energy 模式的均方能量阈值，按 16 kHz 单声道 PCM 的实测底噪调校。
    vad_energy_threshold: float = 450.0
    vad_start_ms: int = 160
    vad_end_ms: int = 300
    vad_min_speech_ms: int = 160
    vad_max_speech_ms: int = 15000
    vad_short_end_ms: int = 220
    vad_slow_end_ms: int = 760
    vad_preroll_ms: int = 300
    vad_onset_window_ms: int = 160
    # 自适应 VAD：起音窗口内至少 5 帧命中才判定开口；起音需高出底噪 9 dB、
    # 维持语音需 4 dB；起始/维持的绝对门限为 -50/-55 dBFS，初始底噪按 -65 dBFS。
    vad_onset_hits: int = 5
    vad_onset_snr_db: float = 9.0
    vad_hold_snr_db: float = 4.0
    vad_min_onset_dbfs: float = -50.0
    vad_min_hold_dbfs: float = -55.0
    vad_initial_noise_dbfs: float = -65.0
    # 启动后先采集 300 ms 估计初始底噪，再进入正常的逐帧判定。
    vad_calibration_ms: int = 300
    # 底噪滑动窗口 3 秒，兼顾对突发噪声的鲁棒性与响应速度。
    vad_noise_window_ms: int = 3000
    # 用窗口内能量的低分位数（默认 20%）估计底噪，避免偶发响声把底噪整体抬高。
    vad_noise_quantile: float = 0.2
    # 冷启动校准窗口内能量标准差 ≤5 dB 视为平稳（风扇/电流声），可直接当底噪。
    vad_stationarity_db: float = 5.0
    # 校准完成前只有响度达到 -38 dBFS 才允许触发起音，避免吞掉第一句话。
    vad_loud_onset_dbfs: float = -38.0
    vad_text_assist: bool = True
    vad_tail_keep_ms: int = 200
    # If the device stops uploading mid-utterance, force a bounded endpoint
    # instead of treating packet loss as endless silence.
    vad_stall_timeout_s: float = 2.0
    # A steady loud level that passed onset (e.g. a fan switching on later)
    # is rejected instead of waiting for the 15 s ceiling.  0 disables it.
    vad_stationary_reject_ms: int = 3000
    # webrtcvad 的灵敏度 0~3，数值越大越激进地把音频判为语音。
    vad_aggressiveness: int = 2
    # 设备音频固定 16 kHz、20 ms 一帧（单帧 640 字节）。
    sample_rate: int = 16000
    frame_ms: int = 20
    send_greeting: bool = True

    # Development / testing.
    mock_pipeline: bool = False

    # Downlink pacing.  The device buffers WSS audio and plays it from a 20 ms
    # timer, so keep a short lead (about 250-350 ms) instead of pacing each
    # frame.  Keeping the lead below half of the firmware's 40-frame (800 ms)
    # FIFO leaves room for Wi-Fi bursts and task scheduling stalls.
    tts_prebuffer_ms: int = 200
    tts_buffer_low_ms: int = 240
    tts_burst_ms: int = 80
    # 发送节拍 20 ms，与设备播放帧长一致；每 80 ms 按 tts_burst_ms 突发一批。
    tts_send_tick_ms: int = 20
    # A reply that never produces its first PCM block must fail in bounded
    # time instead of waiting for the provider's 20 s HTTP timeout.
    tts_first_audio_timeout_s: float = 1.5
    # Streaming replies queue PCM by playback time, not by provider block count.
    # 3 s covers a slow provider plus a Wi-Fi burst while staying well below
    # the firmware's own 800 ms FIFO.
    tts_reply_queue_ms: int = 3000
    # Clauses waiting for text/TTS are bounded too; an unbounded text queue can
    # grow while a full audio queue blocks the producer.
    tts_reply_clause_limit: int = 24
    # A stall while playback already started is finished before the firmware's
    # 5 s watchdog. Kept separate from the first-frame deadline.
    tts_stall_timeout_s: float = 4.0
    # Every WebSocket write (control or PCM) gets a deadline so a stuck socket
    # cannot hold the audio lock forever.
    ws_send_timeout_s: float = 5.0

    @property
    def system_prompt(self) -> str:
        """The controlled, composed prompt for the selected stage.

        提示词完全由 ``stage_id`` 决定，管理端不能用自由文本覆盖。
        """
        return compose_stage_prompt(self.stage_id)

    @property
    def qweather_enabled(self) -> bool:
        """True when either QWeather auth style is fully configured.

        API Key 或 JWT（kid + ProjectID + 私钥）任一套完整即可调用和风天气。
        """
        if self.qweather_api_key:
            return True
        return bool(
            self.qweather_kid
            and self.qweather_project_id
            and self.qweather_private_key
        )

    @classmethod
    def from_env(cls) -> "Settings":
        """从环境变量（可选 .env）组装配置；未设置的项使用字段默认值。"""
        if load_dotenv is not None:
            load_dotenv()

        data_dir = Path(_env("DATA_DIR", "data")).expanduser()
        db_path = Path(_env("DB_PATH", str(data_dir / "sessions.db"))).expanduser()
        tokens = list(_env_list("DEVICE_TOKENS"))
        single = _env("DEVICE_TOKEN", "")
        if single and single not in tokens:
            # DEVICE_TOKEN 是单个 token 的简写：去重后放在列表首位，两种写法可混用。
            tokens.insert(0, single)

        region = _env("NLS_REGION", "cn-shanghai")
        # Mainland China uses the "nls-meta" host; international regions use
        # "nlsmeta". The API version is the same (2019-07-17).
        default_token_domain = (
            f"nls-meta.{region}.aliyuncs.com"
            if region.startswith("cn-")
            else f"nlsmeta.{region}.aliyuncs.com"
        )
        # 国内区沿用 2019-02-28 版本，海外区为 2019-07-17，以各自端点为准。
        default_token_version = (
            "2019-02-28" if region.startswith("cn-") else "2019-07-17"
        )
        provider = _env("LLM_PROVIDER", "dashscope").lower()
        # provider 只决定默认地址与模型；显式 LLM_BASE_URL/LLM_MODEL 仍然优先。
        default_llm_url = {
            "dashscope": "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions",
            "deepseek": "https://api.deepseek.com/chat/completions",
            "openai": "https://api.openai.com/v1/chat/completions",
            "ollama": "http://127.0.0.1:11434/v1/chat/completions",
        }.get(provider, "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions")
        default_model = {
            "dashscope": "qwen-plus",
            "deepseek": "deepseek-flash",
            "openai": "gpt-4o-mini",
            "ollama": "qwen2.5:7b",
        }.get(provider, "qwen-plus")
        # LLM_API_KEY 优先；未设置时回落到旧的 DASHSCOPE_API_KEY，兼容旧部署。
        llm_api_key = _env("LLM_API_KEY", _env("DASHSCOPE_API_KEY", ""))
        # The standalone DeepSeek Search API uses the same key as the DeepSeek
        # LLM.  When the LLM is proxied or another provider is used, a separate
        # search key can be configured.
        search_key = _env(
            "DEEPSEEK_SEARCH_API_KEY",
            llm_api_key if provider == "deepseek" else "",
        )
        stage_raw = _env("AGENT_STAGE", DEFAULT_STAGE_ID)
        stage_id = normalize_stage_id(stage_raw)
        if stage_raw and stage_id != stage_raw:
            # 非法 stage 只告警不阻断启动，回落到默认模板，避免服务直接起不来。
            logger.warning(
                "AGENT_STAGE=%r is not a reviewed stage id; using %s",
                stage_raw,
                stage_id,
            )
        if _env("AGENT_SYSTEM_PROMPT", ""):
            # 旧版自由提示词配置：只提示已废弃，不读取其内容。
            logger.warning(
                "AGENT_SYSTEM_PROMPT is retired and ignored; select AGENT_STAGE instead"
            )

        return cls(
            service_name=_env("SERVICE_NAME", "Yee Agent Server"),
            host=_env("HOST", "0.0.0.0"),
            port=_env_int("PORT", 8000),
            log_level=_env("LOG_LEVEL", "INFO").upper(),
            log_file=(
                Path(_env("LOG_FILE", "")).expanduser()
                if _env("LOG_FILE", "")
                else None
            ),
            data_dir=data_dir,
            db_path=db_path,
            device_tokens=tuple(tokens),
            admin_token=_env("ADMIN_TOKEN", ""),
            require_device_token=_env_bool("REQUIRE_DEVICE_TOKEN", True),
            admin_username=_env("ADMIN_USERNAME", ""),
            admin_password=_env("ADMIN_PASSWORD", ""),
            # 环境变量以小时为单位，Settings 统一存秒；168 小时即 7 天。
            admin_session_ttl_s=_env_int("ADMIN_SESSION_TTL_HOURS", 168) * 3600,
            admin_session_idle_s=_env_int("ADMIN_SESSION_IDLE_HOURS", 24) * 3600,
            admin_login_max_failures=_env_int("ADMIN_LOGIN_MAX_FAILURES", 5),
            admin_login_lock_s=_env_int("ADMIN_LOGIN_LOCK_SECONDS", 600),
            admin_cookie_secure=_env("ADMIN_COOKIE_SECURE", "auto").lower(),
            admin_allowed_origins=_env_list("ADMIN_ALLOWED_ORIGINS"),
            aliyun_access_key_id=_env("ALIYUN_ACCESS_KEY_ID", ""),
            aliyun_access_key_secret=_env("ALIYUN_ACCESS_KEY_SECRET", ""),
            nls_app_key=_env("NLS_APP_KEY", ""),
            nls_region=region,
            # 默认域名/版本/URL 均按 NLS_REGION 推导，显式环境变量优先。
            nls_token_domain=_env("NLS_TOKEN_DOMAIN", default_token_domain),
            nls_token_version=_env("NLS_TOKEN_VERSION", default_token_version),
            nls_asr_url=_env(
                "NLS_ASR_URL",
                f"https://nls-gateway-{region}.aliyuncs.com/stream/v1/asr",
            ),
            nls_asr_streaming=_env_bool("NLS_ASR_STREAMING", True),
            nls_asr_intermediate=_env_bool("NLS_ASR_INTERMEDIATE", True),
            nls_asr_ws_url=_env(
                "NLS_ASR_WS_URL",
                f"wss://nls-gateway-{region}.aliyuncs.com/ws/v1",
            ),
            nls_asr_silence_ms=_env_int("NLS_ASR_SILENCE_MS", 1000),
            asr_start_timeout_s=_env_float("ASR_START_TIMEOUT_S", 3.0),
            asr_drain_timeout_ms=_env_int("ASR_DRAIN_TIMEOUT_MS", 300),
            asr_final_timeout_ms=_env_int("ASR_FINAL_TIMEOUT_MS", 800),
            asr_finish_timeout_s=_env_float("ASR_FINISH_TIMEOUT_S", 2.0),
            asr_fallback_timeout_s=_env_float("ASR_FALLBACK_TIMEOUT_S", 1.8),
            asr_queue_ms=_env_int("ASR_QUEUE_MS", 1000),
            nls_tts_url=_env(
                "NLS_TTS_URL",
                f"https://nls-gateway-{region}.aliyuncs.com/stream/v1/tts",
            ),
            nls_tts_streaming=_env_bool("NLS_TTS_STREAMING", True),
            nls_tts_ws_url=_env(
                "NLS_TTS_WS_URL",
                f"wss://nls-gateway-{region}.aliyuncs.com/ws/v1",
            ),
            nls_tts_voice=_env("NLS_TTS_VOICE", "zhixiaobai"),
            nls_tts_volume=_env_int("NLS_TTS_VOLUME", 50),
            nls_tts_speed=_env_int("NLS_TTS_SPEED", 0),
            nls_tts_pitch=_env_int("NLS_TTS_PITCH", 0),
            nls_timeout=_env_float("NLS_TIMEOUT", 20.0),
            llm_provider=provider,
            llm_base_url=_env("LLM_BASE_URL", default_llm_url),
            llm_api_key=llm_api_key,
            llm_model=_env("LLM_MODEL", default_model),
            llm_temperature=_env_float("LLM_TEMPERATURE", 0.7),
            llm_max_tokens=_env_int("LLM_MAX_TOKENS", 200),
            llm_timeout=_env_float("LLM_TIMEOUT", 20.0),
            llm_thinking=_env_bool("LLM_THINKING", False),
            voice_prefetch=_env_bool("VOICE_PREFETCH", True),
            voice_stream_reply=_env_bool("VOICE_STREAM_REPLY", True),
            tool_routing=_env_bool("AGENT_TOOL_ROUTING", True),
            voice_trace=_env_bool("VOICE_TRACE", True),
            turn_diagnostics_enabled=_env_bool("TURN_DIAGNOSTICS_ENABLED", True),
            dialogue_preview_enabled=_env_bool("DIALOGUE_PREVIEW_ENABLED", True),
            query_plan_enabled=_env_bool("QUERY_PLAN_ENABLED", True),
            activities_enabled=_env_bool("ACTIVITIES_ENABLED", True),
            dialogue_modes_enabled=_env_bool("DIALOGUE_MODES_ENABLED", True),
            dialogue_max_sentences=_env_int("DIALOGUE_MAX_SENTENCES", 3),
            dialogue_correction_timing=_env(
                "DIALOGUE_CORRECTION_TIMING", "immediate"
            ).lower(),
            dialogue_allowed_modes=_env_list("DIALOGUE_ALLOWED_MODES")
            or (
                "auto",
                "listen",
                "concise",
                "guided",
                "stepwise",
                "debate",
                "roleplay",
                "english",
                "bedtime",
                "explore",
            ),
            profile_memory_enabled=_env_bool("PROFILE_MEMORY_ENABLED", False),
            learning_records_enabled=_env_bool("LEARNING_RECORDS_ENABLED", False),
            story_saves_enabled=_env_bool("STORY_SAVES_ENABLED", True),
            story_auto_save_enabled=_env_bool("STORY_AUTO_SAVE_ENABLED", False),
            daily_assistant_enabled=_env_bool("DAILY_ASSISTANT_ENABLED", True),
            profile_binding_ttl_s=_env_int("PROFILE_BINDING_TTL_S", 7200),
            profile_retention_days=_env_int("PROFILE_RETENTION_DAYS", 0),
            stage_id=stage_id,
            max_history=_env_int("AGENT_MAX_HISTORY", 12),
            greeting_text=_env("AGENT_GREETING", "你好呀，我是小艾，很高兴见到你。"),
            idle_timeout_s=_env_float("AGENT_IDLE_TIMEOUT", 30.0),
            tools_enabled=_env_bool("AGENT_TOOLS", True),
            disabled_tools=_env_list("AGENT_DISABLED_TOOLS"),
            timezone=_env("AGENT_TIMEZONE", "Asia/Shanghai"),
            default_city=_env("AGENT_DEFAULT_CITY", "西安"),
            tool_timeout=_env_float("AGENT_TOOL_TIMEOUT", 12.0),
            tool_max_rounds=_env_int("AGENT_TOOL_MAX_ROUNDS", 3),
            qweather_api_key=_env("QWEATHER_API_KEY", ""),
            qweather_api_host=_env("QWEATHER_API_HOST", "devapi.qweather.com"),
            qweather_kid=_env("QWEATHER_KID", ""),
            qweather_project_id=_env("QWEATHER_PROJECT_ID", ""),
            qweather_private_key=_env("QWEATHER_PRIVATE_KEY", ""),
            qweather_token_ttl=_env_int("QWEATHER_TOKEN_TTL", 3600),
            web_search_enabled=_env_bool("WEB_SEARCH", True),
            web_search_url=_env(
                "DEEPSEEK_SEARCH_URL", "https://api.deepseek.com/v1/tools/search"
            ),
            web_search_api_key=search_key,
            web_search_timeout=_env_float("WEB_SEARCH_TIMEOUT", 12.0),
            vad_provider=_env("VAD_PROVIDER", "adaptive").lower(),
            vad_energy_threshold=_env_float("VAD_ENERGY_THRESHOLD", 450.0),
            vad_start_ms=_env_int("VAD_START_MS", 160),
            vad_end_ms=_env_int("VAD_END_MS", 300),
            vad_min_speech_ms=_env_int("VAD_MIN_SPEECH_MS", 160),
            vad_max_speech_ms=_env_int("VAD_MAX_SPEECH_MS", 15000),
            vad_short_end_ms=_env_int("VAD_SHORT_END_MS", 220),
            vad_slow_end_ms=_env_int("VAD_SLOW_END_MS", 760),
            vad_preroll_ms=_env_int("VAD_PREROLL_MS", 300),
            vad_onset_window_ms=_env_int("VAD_ONSET_WINDOW_MS", 160),
            vad_onset_hits=_env_int("VAD_ONSET_HITS", 5),
            vad_onset_snr_db=_env_float("VAD_ONSET_SNR_DB", 9.0),
            vad_hold_snr_db=_env_float("VAD_HOLD_SNR_DB", 4.0),
            vad_min_onset_dbfs=_env_float("VAD_MIN_ONSET_DBFS", -50.0),
            vad_min_hold_dbfs=_env_float("VAD_MIN_HOLD_DBFS", -55.0),
            vad_initial_noise_dbfs=_env_float("VAD_INITIAL_NOISE_DBFS", -65.0),
            vad_calibration_ms=_env_int("VAD_CALIBRATION_MS", 300),
            vad_noise_window_ms=_env_int("VAD_NOISE_WINDOW_MS", 3000),
            vad_noise_quantile=_env_float("VAD_NOISE_QUANTILE", 0.2),
            vad_stationarity_db=_env_float("VAD_STATIONARITY_DB", 5.0),
            vad_loud_onset_dbfs=_env_float("VAD_LOUD_ONSET_DBFS", -38.0),
            vad_text_assist=_env_bool("VAD_TEXT_ASSIST", True),
            vad_tail_keep_ms=_env_int("VAD_TAIL_KEEP_MS", 200),
            vad_stall_timeout_s=_env_float("VAD_STALL_TIMEOUT_S", 2.0),
            vad_stationary_reject_ms=_env_int("VAD_STATIONARY_REJECT_MS", 3000),
            vad_aggressiveness=_env_int("VAD_AGGRESSIVENESS", 2),
            sample_rate=_env_int("SAMPLE_RATE", 16000),
            frame_ms=_env_int("FRAME_MS", 20),
            send_greeting=_env_bool("SEND_GREETING", True),
            mock_pipeline=_env_bool("MOCK_PIPELINE", False),
            tts_prebuffer_ms=_env_int("TTS_PREBUFFER_MS", 200),
            tts_buffer_low_ms=_env_int("TTS_BUFFER_LOW_MS", 240),
            tts_burst_ms=_env_int("TTS_BURST_MS", 80),
            tts_send_tick_ms=_env_int("TTS_SEND_TICK_MS", 20),
            tts_first_audio_timeout_s=_env_float("TTS_FIRST_AUDIO_TIMEOUT_S", 1.5),
            tts_reply_queue_ms=_env_int("TTS_REPLY_QUEUE_MS", 3000),
            tts_reply_clause_limit=_env_int("TTS_REPLY_CLAUSE_LIMIT", 24),
            tts_stall_timeout_s=_env_float("TTS_STALL_TIMEOUT_S", 4.0),
            ws_send_timeout_s=_env_float("WS_SEND_TIMEOUT_S", 5.0),
        )

    def nls_configured(self) -> bool:
        """NLS 语音链路是否配置齐全：AccessKey ID、Secret 与 AppKey 缺一不可。"""
        return bool(
            self.aliyun_access_key_id
            and self.aliyun_access_key_secret
            and self.nls_app_key
        )

    def llm_configured(self) -> bool:
        """LLM 是否可用；ollama/mock 是本地实现，不要求 API Key。"""
        if self.llm_provider in {"ollama", "mock"}:
            return True
        return bool(self.llm_api_key)

    def web_search_configured(self) -> bool:
        """联网搜索是否同时满足“已启用”与“已配置密钥”两个条件。"""
        return bool(self.web_search_enabled and self.web_search_api_key)

    def configured(self) -> bool:
        """服务能否完整跑通：mock 模式恒真，否则要求 NLS 与 LLM 都就绪。"""
        if self.mock_pipeline:
            return True
        return self.nls_configured() and self.llm_configured()

    def ensure_dirs(self) -> None:
        """创建数据目录与数据库父目录；可重复调用，已存在时无副作用。"""
        self.data_dir.mkdir(parents=True, exist_ok=True)
        if self.db_path.parent and not self.db_path.parent.exists():
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
