"""Runtime configuration for the self-hosted WebSocket agent."""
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
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip()


def _env_int(name: str, default: int) -> int:
    raw = _env(name, "")
    if raw == "":
        return default
    return int(raw)


def _env_float(name: str, default: float) -> float:
    raw = _env(name, "")
    if raw == "":
        return default
    return float(raw)


def _env_bool(name: str, default: bool = False) -> bool:
    raw = _env(name, "")
    if raw == "":
        return default
    return raw.lower() in {"1", "true", "yes", "on"}


def _env_list(name: str) -> tuple[str, ...]:
    return tuple(item.strip() for item in _env(name, "").split(",") if item.strip())


DEFAULT_SYSTEM_PROMPT = ""  # retired; the prompt comes from prompt_stages


@dataclass(slots=True)
class Settings:
    service_name: str = "bk7258-wss-agent"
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
    admin_session_ttl_s: int = 7 * 24 * 3600
    admin_session_idle_s: int = 24 * 3600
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
    nls_asr_intermediate: bool = False
    nls_asr_ws_url: str = ""
    nls_asr_silence_ms: int = 1000
    # Streaming ASR must finish in bounded time even when its sender died.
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
    # One of the six reviewed role templates.  ``system_prompt`` is derived
    # from this id and cannot be overridden by free text.
    stage_id: str = DEFAULT_STAGE_ID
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
    tool_timeout: float = 12.0
    tool_max_rounds: int = 3

    # Weather: QWeather when credentials are set, Open-Meteo otherwise.
    # Either an API Key or an Ed25519 JWT (kid + ProjectID + private key).
    qweather_api_key: str = ""
    qweather_api_host: str = "devapi.qweather.com"
    qweather_kid: str = ""
    qweather_project_id: str = ""
    qweather_private_key: str = ""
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
    vad_energy_threshold: float = 450.0
    vad_start_ms: int = 160
    vad_end_ms: int = 400
    vad_min_speech_ms: int = 160
    vad_max_speech_ms: int = 15000
    vad_short_end_ms: int = 300
    vad_slow_end_ms: int = 760
    vad_preroll_ms: int = 300
    vad_onset_window_ms: int = 160
    vad_onset_hits: int = 5
    vad_onset_snr_db: float = 9.0
    vad_hold_snr_db: float = 4.0
    vad_min_onset_dbfs: float = -50.0
    vad_min_hold_dbfs: float = -55.0
    vad_initial_noise_dbfs: float = -65.0
    vad_calibration_ms: int = 300
    vad_noise_window_ms: int = 3000
    vad_noise_quantile: float = 0.2
    vad_stationarity_db: float = 5.0
    vad_loud_onset_dbfs: float = -38.0
    vad_text_assist: bool = True
    vad_tail_keep_ms: int = 200
    # If the device stops uploading mid-utterance, force a bounded endpoint
    # instead of treating packet loss as endless silence.
    vad_stall_timeout_s: float = 2.0
    # A steady loud level that passed onset (e.g. a fan switching on later)
    # is rejected instead of waiting for the 15 s ceiling.  0 disables it.
    vad_stationary_reject_ms: int = 3000
    vad_aggressiveness: int = 2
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
    tts_send_tick_ms: int = 20
    # A reply that never produces its first PCM block must fail in bounded
    # time instead of waiting for the provider's 20 s HTTP timeout.
    tts_first_audio_timeout_s: float = 1.5

    @property
    def system_prompt(self) -> str:
        """The controlled, composed prompt for the selected stage."""
        return compose_stage_prompt(self.stage_id)

    @property
    def qweather_enabled(self) -> bool:
        """True when either QWeather auth style is fully configured."""
        if self.qweather_api_key:
            return True
        return bool(
            self.qweather_kid
            and self.qweather_project_id
            and self.qweather_private_key
        )

    @classmethod
    def from_env(cls) -> "Settings":
        if load_dotenv is not None:
            load_dotenv()

        data_dir = Path(_env("DATA_DIR", "data")).expanduser()
        db_path = Path(_env("DB_PATH", str(data_dir / "sessions.db"))).expanduser()
        tokens = list(_env_list("DEVICE_TOKENS"))
        single = _env("DEVICE_TOKEN", "")
        if single and single not in tokens:
            tokens.insert(0, single)

        region = _env("NLS_REGION", "cn-shanghai")
        # Mainland China uses the "nls-meta" host; international regions use
        # "nlsmeta". The API version is the same (2019-07-17).
        default_token_domain = (
            f"nls-meta.{region}.aliyuncs.com"
            if region.startswith("cn-")
            else f"nlsmeta.{region}.aliyuncs.com"
        )
        default_token_version = (
            "2019-02-28" if region.startswith("cn-") else "2019-07-17"
        )
        provider = _env("LLM_PROVIDER", "dashscope").lower()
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
            logger.warning(
                "AGENT_STAGE=%r is not a reviewed stage id; using %s",
                stage_raw,
                stage_id,
            )
        if _env("AGENT_SYSTEM_PROMPT", ""):
            logger.warning(
                "AGENT_SYSTEM_PROMPT is retired and ignored; select AGENT_STAGE instead"
            )

        return cls(
            service_name=_env("SERVICE_NAME", "bk7258-wss-agent"),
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
            nls_token_domain=_env("NLS_TOKEN_DOMAIN", default_token_domain),
            nls_token_version=_env("NLS_TOKEN_VERSION", default_token_version),
            nls_asr_url=_env(
                "NLS_ASR_URL",
                f"https://nls-gateway-{region}.aliyuncs.com/stream/v1/asr",
            ),
            nls_asr_streaming=_env_bool("NLS_ASR_STREAMING", True),
            nls_asr_intermediate=_env_bool("NLS_ASR_INTERMEDIATE", False),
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
            vad_end_ms=_env_int("VAD_END_MS", 400),
            vad_min_speech_ms=_env_int("VAD_MIN_SPEECH_MS", 160),
            vad_max_speech_ms=_env_int("VAD_MAX_SPEECH_MS", 15000),
            vad_short_end_ms=_env_int("VAD_SHORT_END_MS", 300),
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
        )

    def nls_configured(self) -> bool:
        return bool(
            self.aliyun_access_key_id
            and self.aliyun_access_key_secret
            and self.nls_app_key
        )

    def llm_configured(self) -> bool:
        if self.llm_provider in {"ollama", "mock"}:
            return True
        return bool(self.llm_api_key)

    def web_search_configured(self) -> bool:
        return bool(self.web_search_enabled and self.web_search_api_key)

    def configured(self) -> bool:
        if self.mock_pipeline:
            return True
        return self.nls_configured() and self.llm_configured()

    def ensure_dirs(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        if self.db_path.parent and not self.db_path.parent.exists():
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
