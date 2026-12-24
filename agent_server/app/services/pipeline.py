"""VAD and the voice pipeline: VAD -> ASR -> LLM -> TTS -> PCM frames.

中文说明：本模块是语音会话的编排层，负责 WebSocket 音频帧收发与背压、端点
检测（VAD）、流式识别（ASR）、大模型调用与工具循环、回复安全审计、TTS 首包
预取，以及按 20 ms 帧节拍把 PCM 下发给固件。每个连接对应一个
``ConnectionSession``，会话级状态（历史、VAD、风险上下文、任务）都挂在它
上面；跨连接共享的服务实例则集中在 ``AgentPipeline`` 里。
"""
from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import json
import logging
import math
import re
import struct
import time
from dataclasses import dataclass, field, replace
from uuid import uuid4
from zoneinfo import ZoneInfo

from ..agent.device_intent import IntentDecision, detect_device_intent
from ..agent.dialogue_modes import (
    DialogueModeState,
    compose_mode_note,
    interpret_mode_turn,
)
from ..agent.activities import ACTIVITY_TOOLS
from ..agent.mixed_intent import MixedRequest, mixed_guard_reply, split_control_content
from ..agent.pending_action import (
    PENDING_ACTION_TTL_S,
    PendingAction,
    classify_pending_input,
    create_pending_action,
    parse_quiz_topic_correction,
)
from ..agent.query_plan import (
    MultiCityPlan,
    QueryPlan,
    WEATHER_ALL_NEEDS,
    build_query_plan,
    evaluate_multi_city_plan,
    evaluate_query_plan,
    place_matches,
)
from ..agent.intent import (
    INTENT_END,
    INTENT_SHOW_DISPLAY,
    detect_intent,
    is_plain_chat,
    normalize,
)
from ..agent.router import (
    RouteDecision,
    _find_cities,
    _weather_needs_in_text,
    decide_route,
    select_turn_decision,
    weather_day_offset,
)
from ..agent.safety import (
    CATEGORY_PERSON_SWITCH,
    RiskSession,
    assess_utterance,
    audit_reply,
    authorize_tool_call,
    prepare_tool_result,
    reset_tool_decision,
    safe_reply,
    safety_system_note,
)
from ..agent.tools import ToolContext
from ..core.devices import BOARD_CONFIG_FIELDS, LEGACY_BOARD_FIELDS, DeviceError
from ..core.privacy import redact_for_log, redact_text
from ..core.prompt_stages import PROMPT_POLICY_VERSION, get_stage
from ..core.profile_store import ProfileStoreError
from ..core.control_policy import plan_control
from ..core.protocol import (
    SERVER_CAPABILITIES,
    SERVER_CONTROL_FEATURES,
    agent_activity,
    agent_command,
    control_complete,
    hello_response,
    pack_frame,
    reply_text,
    request_text,
    response_audio_done,
    turn_cancelled,
    turn_done,
    turn_error,
    turn_state,
)
from ..core.runtime_settings import VOICES, RuntimeSettingsError
from ..core.settings import Settings
from ..integrations.weather import WeatherService
from ..knowledge.lunar import lunar_info
from .device_control import ControlChannel, format_result_reply
from .daily_brief import (
    apply_schedule_intent,
    brief_header,
    brief_parts,
    is_schedule_query,
    local_now,
    parse_schedule_request,
    resolve_brief_target,
    schedule_query_reply,
    wants_daily_brief,
)
from .daily_knowledge import detect_knowledge_request, knowledge_reply
from .llm import OpenAICompatibleLLM
from .profile_memory import (
    apply_preference_intent,
    indirect_change,
    is_learning_query,
    is_preference_query,
    learning_summary,
    learning_summary_reply,
    parse_preference_request,
    practice_record_from_result,
    preference_prompt_note,
    preference_reply,
)
from .study_plan import (
    parse_study_plan_request,
    plan_metadata,
    plan_summary,
)
from .review_queue import build_review_queue
from .story_slots import classify_story_command, slot_label
from ..knowledge.content_resources import RESOURCE_VERSION
from ..knowledge.encyclopedia_data import DAILY_FACTS, HISTORY_TODAY
from .tts import TTSError
from .voice.pacer import FramePacer
from .voice.reply_stream import StreamingReply
from .voice.turn_manager import TurnState
from .voice.vad import AdaptiveVAD, VADResult, webrtcvad_available
from .voice_stream import VoiceStream

logger = logging.getLogger(__name__)

# A short first clause lets TTS start while the model is still generating the
# rest of the answer. Measured prefix latency dropped from ~500-700 ms to
# ~300-390 ms with this hint; it is applied per request and not persisted.
# 中文说明：提示模型先给一句短回应，TTS 因此能在生成继续时先合成首包；该提
# 示只由 _compose_system 拼进 S0 级别回合的 system 消息，不写入对话历史。
FAST_REPLY_HINT = "\n请先用一句不超过15个字的话直接回应，再补充细节。"
_WEEKDAYS = ("星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日")


def _time_context(settings: Settings) -> str:
    """Date, weekday and time of day for natural, seasonal small talk.

    中文说明：每轮追加在模板之后（不进历史），让模型能结合节日、早晚自然
    开启话题；模板前缀保持不变，不影响前缀缓存。
    """
    try:
        now = dt.datetime.now(ZoneInfo(settings.timezone))
    except Exception:
        now = dt.datetime.now()
    hour = now.hour
    if hour < 5:
        period = "凌晨"
    elif hour < 9:
        period = "早上"
    elif hour < 12:
        period = "上午"
    elif hour < 14:
        period = "中午"
    elif hour < 18:
        period = "下午"
    elif hour < 22:
        period = "晚上"
    else:
        period = "深夜"
    return (
        f"\n\n【当前时间】{now.month}月{now.day}日，{_WEEKDAYS[now.weekday()]}{period}。"
        "用于自然开启话题，不必主动报时。"
    )


def _tool_result_failed(result: str) -> bool:
    """A tool-side error falls back to the model instead of composing around it.

    中文说明：工具返回的 JSON 里带 ``error`` 或 ``ok=False`` 即视为执行失败，
    解析失败同样按失败处理。
    """
    try:
        payload = json.loads(result)
    except (TypeError, ValueError):
        return True
    if not isinstance(payload, dict):
        return True
    return payload.get("error") is not None or payload.get("ok") is False


def _validate_direct_result(name: str, arguments: dict, result: str) -> tuple[bool, str]:
    """Check that a direct tool result actually covers what was asked."""
    try:
        payload = json.loads(result)
    except (TypeError, ValueError):
        return False, "invalid_json"
    if not isinstance(payload, dict):
        return False, "invalid_shape"
    if payload.get("error") is not None or payload.get("ok") is False:
        return False, str(payload.get("code") or "tool_error")
    if name == "get_weather":
        if not str(payload.get("city") or "").strip():
            return False, "missing_city"
        forecast = payload.get("forecast")
        needed_days = int(arguments.get("days") or 1)
        if needed_days >= 2:
            if not isinstance(forecast, list) or len(forecast) < needed_days:
                return False, "incomplete_forecast"
        elif isinstance(forecast, list):
            if len(forecast) < 1:
                return False, "incomplete_forecast"
        elif not isinstance(payload.get("current"), dict) or not payload.get("current"):
            return False, "missing_weather"
    if name == "get_culture_content":
        kind = str(arguments.get("kind") or "")
        if kind == "story" and not str(payload.get("story") or payload.get("content") or "").strip():
            return False, "missing_story"
        if kind == "poem" and not str(payload.get("content") or payload.get("lines") or "").strip():
            return False, "missing_poem"
        if kind == "idiom" and not str(payload.get("story") or payload.get("content") or "").strip():
            return False, "missing_idiom"
    if name in ACTIVITY_TOOLS:
        if not str(payload.get("speech") or "").strip():
            return False, "missing_activity_speech"
    return True, "ok"


def _canonical_tool_args(name: str, args: dict, settings: Settings) -> dict:
    """Fill safe defaults so equivalent calls share one per-turn dedup key."""
    norm = dict(args or {})
    if name == "get_weather":
        city = str(norm.get("city") or settings.default_city or "").strip()
        if city:
            norm["city"] = city
        try:
            days = int(norm.get("days") or 2)
        except (TypeError, ValueError):
            days = 2
        norm["days"] = max(1, min(days, 3))
    elif name in {"get_air_quality", "get_life_index", "get_weather_warning"}:
        city = str(norm.get("city") or settings.default_city or "").strip()
        if city:
            norm["city"] = city
    return norm


def _tool_dedup_key(name: str, canonical_args: dict) -> str:
    return f"{name}:{json.dumps(canonical_args, ensure_ascii=False, sort_keys=True, separators=(',', ':'))}"


WEATHER_CONTEXT_TTL_S = 90.0
CALC_CONTEXT_TTL_S = 45.0
TOOL_BUDGET_S = 6.0
TURN_ANSWER_BUDGET_S = 12.0


@dataclass(slots=True)
class StreamResult:
    """Result of one streamed answer attempt.

    中文说明：``text`` 是本次可对外使用的回答文本；``streamed`` 表示音频已由流
    式管线边生成边下发，调用方不要再补一次 TTS；``handled`` 表示异常或取消已
    在此收尾，调用方直接结束本回合。
    """
    text: str = ""
    streamed: bool = False
    handled: bool = False


@dataclass(slots=True)
class AudioOutcome:
    """What one full-answer TTS attempt actually produced.

    中文说明：``frames`` 是发往设备的 PCM 帧数，``failed`` 表示合成中途异常。
    无音频、部分播放和完整播放必须能区分，避免“有文字没声音”被计为成功。
    """
    frames: int = 0
    failed: bool = False
    error: str = ""


@dataclass(slots=True)
class ControlOutcome:
    """Result of validating and possibly sending one device control decision."""

    kind: str = "chat"  # execute / clarify / deny / unsupported / server / cancelled
    ok: bool = False
    confirmed: bool = False
    reply: str = ""
    notice: str = ""
    next_state: str = "listen"
    request_id: str | None = None
    result: dict | None = None
    action: str = ""


class EnergyVAD:
    """Legacy mean-square VAD with pre-roll and hangover.

    Kept for rollback (``VAD_PROVIDER=energy``).  New deployments use
    :class:`AdaptiveVAD`, which removes DC, learns the noise floor and counts
    effective voiced milliseconds.  The threshold semantics here stay in mean
    square units so an old ``.env`` behaves as before.

    中文说明：以每帧 16 bit 样本的均方能量与阈值比较判断有声；未进入语音时保
    留 200 ms 预卷，进入后累计静音帧判定端点，超长语音则强制切分。该实现只
    用于回滚，线上默认走 ``AdaptiveVAD``。
    """

    actual_provider = "energy"

    def __init__(self, settings: Settings):
        """Derive frame counters from the millisecond settings.

        中文说明：把起止判定、最短语音、最长语音与 200 ms 预卷统一换算成帧数或
        字节数，并初始化预卷缓存与状态机计数器。
        """
        self._settings = settings
        self._frame_ms = settings.frame_ms
        self._threshold = settings.vad_energy_threshold
        self._start_frames = max(1, settings.vad_start_ms // self._frame_ms)
        self._end_frames = max(1, settings.vad_end_ms // self._frame_ms)
        self._min_speech_ms = max(1, settings.vad_min_speech_ms)
        self._max_bytes = settings.vad_max_speech_ms * settings.sample_rate * 2 // 1000
        # 预卷固定 200 ms：覆盖起音之前的气声，避免第一个字被截掉。
        self._pre_roll_frames = max(1, 200 // self._frame_ms)

        self._pre: list[bytes] = []
        self._buffer = bytearray()
        self._in_speech = False
        self._speech_frames = 0
        self._silence_frames = 0
        self._voiced_frames = 0
        self._last_voice_seq = -1

    def _is_speech(self, frame: bytes) -> bool:
        """Compare one frame's mean-square energy with the configured threshold.

        中文说明：帧内小端 16 bit 样本平方求均值后与 ``vad_energy_threshold``
        比较；不足两个样本的残帧按静音处理，避免除零。
        """
        if len(frame) < 2:
            return False
        count = len(frame) // 2
        samples = struct.unpack_from(f"<{count}h", frame)
        energy = sum(sample * sample for sample in samples) / count
        return energy >= self._threshold

    def process(self, frame: bytes, sequence: int | None = None) -> VADResult:
        """Feed one 20 ms frame and return the VAD event it produced.

        中文说明：状态机只有静音与语音两态——连续 ``vad_start_ms`` 帧有声才进入
        语音（预卷一并纳入缓冲），语音中连续 ``vad_end_ms`` 帧静音即端点结束，
        缓冲超过 ``vad_max_speech_ms`` 时强制切分。``sequence`` 只用于记录最后
        一个有声帧的上行序号，供丢帧诊断。
        """
        speech = self._is_speech(frame)
        if speech and sequence is not None:
            self._last_voice_seq = sequence

        if not self._in_speech:
            if speech:
                self._pre.append(frame)
                if len(self._pre) > self._pre_roll_frames:
                    self._pre.pop(0)
                self._speech_frames += 1
                if self._speech_frames >= self._start_frames:
                    self._in_speech = True
                    self._buffer = bytearray(b"".join(self._pre))
                    self._voiced_frames = len(self._pre)
                    self._pre.clear()
                    self._speech_frames = 0
                    self._silence_frames = 0
                    return VADResult(
                        event="start",
                        voiced_ms=self._voiced_frames * self._frame_ms,
                    )
            else:
                self._pre.clear()
                self._speech_frames = 0
            return VADResult()

        self._buffer.extend(frame)
        if speech:
            self._silence_frames = 0
            self._voiced_frames += 1
        else:
            self._silence_frames += 1

        if self._silence_frames >= self._end_frames:
            return self._finish("silence", forced=False)
        if len(self._buffer) >= self._max_bytes:
            logger.info("VAD max utterance length reached, cutting")
            return self._finish("max_duration", forced=True)
        return VADResult()

    def _finish(self, reason: str, *, forced: bool) -> VADResult:
        """Close the current utterance, reset state and report why it ended.

        中文说明：只保留 120 ms 声学尾音给识别器，其余静音裁掉；语音时长或有效
        有声毫秒低于下限时返回 ``reject``（多为噪声），否则返回携带 PCM 与统计
        信息的 ``end``。
        """
        # Keep a short acoustic tail for the recognizer. Do not upload the
        # entire VAD waiting window, or trim voiced audio at a length cutoff.
        silence_ms = self._silence_frames * self._frame_ms
        trim = max(0, silence_ms - 120) * self._settings.sample_rate * 2 // 1000
        utterance = bytes(self._buffer[:len(self._buffer) - trim])
        voiced_ms = self._voiced_frames * self._frame_ms
        last_voice_seq = self._last_voice_seq
        self._buffer = bytearray()
        self._in_speech = False
        self._speech_frames = 0
        self._silence_frames = 0
        self._voiced_frames = 0
        self._last_voice_seq = -1
        self._pre.clear()
        minimum = self._settings.sample_rate * 2 * self._min_speech_ms // 1000
        if len(utterance) < minimum or voiced_ms < self._min_speech_ms:
            return VADResult(
                event="reject",
                silence_ms=silence_ms,
                reason="noise_rejected",
                voiced_ms=voiced_ms,
            )
        logger.info("VAD utterance: %.2f s", len(utterance) / (self._settings.sample_rate * 2))
        return VADResult(
            event="end",
            utterance=utterance,
            silence_ms=silence_ms,
            reason=reason,
            forced=forced,
            voiced_ms=voiced_ms,
            last_voice_seq=last_voice_seq,
        )

    @property
    def in_speech(self) -> bool:
        return self._in_speech

    def force_end(self, reason: str = "interrupted") -> VADResult:
        """Force an endpoint without waiting for the configured silence.

        中文说明：打断（barge-in）和上行断流等场景需要立刻提交已采集的语音，
        走与正常静音收尾相同的 ``_finish`` 流程；未处于语音状态时返回空事件。
        """
        if not self._in_speech:
            return VADResult()
        return self._finish(reason, forced=False)

    def audio(self) -> bytes:
        """Audio captured since the last start, including the 200 ms pre-roll.

        中文说明：返回自本次进入语音以来的完整缓冲（含预卷），流式 ASR 开流时
        用它补齐第一帧之前的声音。
        """
        return bytes(self._buffer)

    def note_text(self, text: str, sentence_end: bool = False) -> None:
        """Legacy VAD ignores transcript evidence.

        中文说明：能量实现不使用识别结果，保留空方法以与其他 VAD 实现保持接口
        一致。
        """

    @property
    def diagnostics(self) -> dict[str, object]:
        """Snapshot of the detector implementation and its current state.

        中文说明：供诊断接口回显请求的 provider、实际 provider、降级原因以及
        当前是否处于语音中。
        """
        return {
            "requested_provider": self._settings.vad_provider,
            "actual_provider": self.actual_provider,
            "degraded_reason": "",
            "in_speech": self._in_speech,
            "voiced_ms": self._voiced_frames * self._frame_ms,
        }


class AgentPipeline:
    """Process-wide services shared by every device connection.

    中文说明：聚合全局配置、ASR / LLM / TTS 客户端、工具注册表、设备配置存储与
    运行期设置。所有 ``ConnectionSession`` 共享同一个实例，但会话状态不放在这
    里，以免不同连接之间互相污染。
    """

    def __init__(
        self,
        settings: Settings,
        asr,
        llm,
        tts,
        store=None,
        runtime=None,
        runtime_defaults=None,
        tools=None,
        devices=None,
        diagnostics=None,
        profiles=None,
    ):
        self.settings = settings
        self.asr = asr
        self.llm = llm
        self.tts = tts
        self.store = store
        self.runtime = runtime
        self.runtime_defaults = runtime_defaults
        self.tools = tools
        self.devices = devices
        self.diagnostics = diagnostics
        self.profiles = profiles
        self.weather = getattr(tools, "_weather", None) if tools is not None else None

    def new_vad(self, settings: Settings | None = None):
        """Build a VAD instance for the given or current settings.

        中文说明：``vad_provider`` 为 energy/legacy 时返回回滚用的能量 VAD；未知
        取值告警后按自适应实现处理。请求 webrtcvad 但依赖缺失时同样降级，并把
        原因写进 ``degraded_reason`` 供诊断回显。
        """
        current = settings or self.settings
        provider = (current.vad_provider or "adaptive").lower()
        if provider in {"energy", "legacy"}:
            return EnergyVAD(current)
        if provider not in {"adaptive", "auto", "webrtcvad"}:
            logger.warning("unknown VAD provider %r; using adaptive", provider)
        vad = AdaptiveVAD(current)
        if provider == "webrtcvad" and not webrtcvad_available:
            vad.degraded_reason = "请求 webrtcvad，但依赖未安装，已降级为能量+底噪自适应"
            logger.warning(vad.degraded_reason)
        return vad

    def refresh_runtime(self) -> None:
        """Apply settings that tool registries cache at construction time.

        中文说明：运行期设置变化后，让工具注册表重建构造时缓存的参数（超时、
        开关等），避免设备改完配置后行为不生效。
        """
        tools = self.tools
        if tools is not None:
            refresh = getattr(tools, "refresh_runtime", None)
            if refresh is not None:
                refresh()


@dataclass
class ConnectionSession:
    """Per-WebSocket conversation state for one board.

    中文说明：保存连接级配置快照、对话历史、VAD 实例、回合表与后台任务。所有
    耗时操作（识别、模型、合成、落库）都以任务形式挂在会话上，断连或空闲结束
    时由 ``cancel_tasks`` 统一收敛。
    """
    websocket: object
    pipeline: AgentPipeline
    device_id: str = "unknown"
    device: dict | None = None
    settings: Settings | None = None
    # 握手 hello 中设备自报的固件版本，随会话记录落库供后台查看当时版本。
    firmware_version: str = ""
    session_key: str = field(default_factory=lambda: uuid4().hex)
    vad: object = None
    history: list[dict] = field(default_factory=list)
    sequence: int = 0
    capabilities: frozenset[str] = field(default_factory=frozenset)
    # 串行化所有下行写：状态、字幕与 PCM 共用同一条 WebSocket，不能交错。
    _send_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    # 会话级任务：播放、回合处理、空闲看门狗、ASR 预热与延迟关闭。
    _tts_task: asyncio.Task | None = None
    _process_task: asyncio.Task | None = None
    _idle_task: asyncio.Task | None = None
    _prepare_task: asyncio.Task | None = None
    _asr_stream: object = None
    _asr_start: asyncio.Task | None = None
    _asr_idle: bool = True
    # Monotonic marks for the VOICE_TRACE summary.
    _uplink_at: float = 0.0
    _vad_start_at: float = 0.0
    _asr_open_started: float = 0.0
    _asr_ready_at: float = 0.0
    _store_task: asyncio.Task | None = None
    _close_task: asyncio.Task | None = None
    _closed: bool = False
    _ending: bool = False
    _processing: bool = False
    # 正在处理的回合数；空闲看门狗据此跳过空闲判定。
    _active_turns: int = 0
    _last_activity: float = 0.0
    _turn: int = 0
    _session_row: int | None = None
    # Stage A turn isolation: after a commit the old board may still upload a
    # few residual frames.  They must not start a second turn.
    _input_gate_open: bool = True
    _gate_owner_turn: int = 0
    _isolated_frames: int = 0
    # 未结束的回合表，供取消、输入闸门与诊断按 turn_id 查找。
    _turns: dict[int, TurnState] = field(default_factory=dict)
    _background: set[asyncio.Task] = field(default_factory=set)
    _cancelling_turns: set[int] = field(default_factory=set)
    _vad_key: tuple | None = None
    _last_uplink_seq: int | None = None
    _uplink_missing: int = 0
    _last_uplink_mono: float = 0.0
    _pending_turn: int = 0
    # Downlink wrote nothing before the deadline: stop trying to notify this
    # connection and let the session unwind.
    _link_failed: bool = False
    # Uplink format was negotiated as PCM 16 kHz mono 20 ms by a new-protocol
    # board; only then do malformed frames get rejected instead of observed.
    _uplink_strict: bool = False
    _uplink_bad_frames: int = 0
    _uplink_bad_crc: int = 0
    _uplink_bad_base: int = 0
    _uplink_bad_crc_base: int = 0
    _last_uplink_ts: int = 0
    _uplink_ts_bad: int = 0
    _uplink_ts_base: int = 0
    _pending_stall_ms: int = 0
    # Last role template whose name was written to the log.
    _role_stage_id: str = ""
    # Safety state survives turns so a confirmed emergency is not forgotten
    # after one distracting sentence.
    risk: RiskSession = field(default_factory=RiskSession)
    # 控制通道与会话上下文（仅当前连接有效）。last_control_target 用于
    # “再小一点”在 15 秒内继承最近一次成功操作对象。
    control_channel: ControlChannel | None = None
    control_features: frozenset[str] = field(default_factory=frozenset)
    control_revision: int = 0
    control_muted: bool = False
    _current_scene: str = "normal"
    _last_control_target: str = ""
    _last_control_at: float = 0.0
    _scene_rate_delta: int = 0
    _last_reply_text: str = ""
    # Phase-three server-resolved profile binding for this connection.  This
    # is never set from model text; only ProfileStore.resolve_binding and an
    # admin-issued short-lived binding can populate it.
    _profile_id: int | None = None
    _profile_alias: str = ""
    _binding_id: int | None = None
    _last_preference_key: str = ""
    _clock_offset: float = 0.0

    def _context_now(self) -> float:
        """Logical context clock. Deadlines for actual I/O always use real time."""
        return time.monotonic() + self._clock_offset

    _brief_remaining: list[str] = field(default_factory=list)
    _recent_knowledge_ids: list[str] = field(default_factory=list)
    _last_knowledge_kind: str = ""
    _last_knowledge_item: dict | None = None
    _study_plan: dict | None = None
    _study_plan_item_id: int | None = None
    # Small structured follow-up summaries (monotonic timestamps, cleared on topic/user switch).
    _weather_ctx: dict = field(default_factory=dict)
    _calc_ctx: dict = field(default_factory=dict)
    _clarify_ctx: dict = field(default_factory=dict)
    _pending_action: PendingAction | None = None
    _dialogue_mode: DialogueModeState = field(default_factory=DialogueModeState)

    def __post_init__(self):
        """Load effective settings, build the first VAD and seed the history.

        中文说明：历史以系统提示词作为首条 system 消息；VAD 按当前生效配置创
        建，并用配置指纹记住，之后只在配置变化且不处于语音中时才重建。
        """
        self.refresh_settings()
        if self.vad is None:
            self.vad = self.pipeline.new_vad(self.settings)
        self._vad_key = self._settings_key(self.settings)
        self.history = [
            {"role": "system", "content": self.settings.system_prompt}
        ]

    def refresh_settings(self) -> Settings:
        """Re-read this device's effective settings.

        Called at connection start and again before each turn so admin or
        device-side config changes apply without reconnecting.  Global changes
        also reach devices that inherit the global defaults.

        中文说明：设备有独立覆盖项时按设备身份合成生效配置，否则回落到全局配
        置；返回本次生效的 ``Settings``，调用方通常直接使用其字段。
        """
        devices = self.pipeline.devices
        base = self.pipeline.settings
        if devices is not None and self.device is not None:
            current = devices.effective_settings(self.device, base)
        else:
            current = base
        if self._scene_rate_delta:
            target = max(
                -500,
                min(500, int(current.nls_tts_speed) + self._scene_rate_delta),
            )
            try:
                current = replace(current, nls_tts_speed=target)
            except Exception:
                logger.warning("failed to apply scene speech-rate copy", exc_info=True)
        self.settings = current
        return self.settings

    def _recent_user_texts(self, limit: int = 4) -> list[str]:
        """Last few user utterances, newest last, used for repetition checks.

        中文说明：只取 user 角色的历史内容（跳过首条 system 消息），用于判断孩
        子是否重复同一问题，超限时保留最近的 ``limit`` 条。
        """
        return [
            str(message.get("content") or "")
            for message in self.history[1:]
            if message.get("role") == "user"
        ][-limit:]

    def _turn_is_current(self, turn: TurnState) -> bool:
        """True only while this turn still owns execution and state commits."""
        return (
            not self._closed
            and not self._ending
            and not turn.cancelled
            and not turn.terminal_sent
            and self._turns.get(turn.id) is turn
            and (not turn.owner_key or turn.owner_key == self.session_key)
        )

    def _active_routing_context(self, tools) -> dict:
        """Return unexpired structured context for routing (never parses prose)."""
        now = self._context_now()
        ctx: dict = {}
        if self._weather_ctx and now - float(self._weather_ctx.get("at") or 0.0) <= WEATHER_CONTEXT_TTL_S:
            ctx["weather"] = dict(self._weather_ctx)
        elif self._weather_ctx:
            self._weather_ctx.clear()
        if self._calc_ctx and now - float(self._calc_ctx.get("at") or 0.0) <= CALC_CONTEXT_TTL_S:
            ctx["calc"] = dict(self._calc_ctx)
        elif self._calc_ctx:
            self._calc_ctx.clear()
        peek = getattr(tools, "peek_quiz", None) if tools is not None else None
        if peek is not None:
            try:
                quiz = peek(self.session_key)
                if quiz:
                    ctx["quiz"] = quiz
            except Exception:
                logger.warning("failed to peek quiz state", exc_info=True)
        peek_activities = getattr(tools, "peek_activities", None) if tools is not None else None
        if peek_activities is not None:
            try:
                activities = peek_activities(self.session_key)
                if isinstance(activities, dict):
                    ctx.update(activities)
            except Exception:
                logger.warning("failed to peek activity state", exc_info=True)
        return ctx

    def _clear_topic_contexts(self) -> None:
        self._weather_ctx.clear()
        self._calc_ctx.clear()
        self._clarify_ctx.clear()
        self._pending_action = None

    @staticmethod
    def _discard_staged_state(turn: TurnState) -> None:
        """Drop mutations tied to a reply that will not be spoken as generated."""
        turn.pending_quiz_commit = None
        turn.pending_activity_commit = None
        turn.pending_context_updates = None
        turn.pending_practice = []
        turn.activity_started = ""

    def _commit_pending_practice(
        self, turn: TurnState, settings: Settings
    ) -> None:
        """Persist checked learning attempts only for an authorized profile."""
        records = list(turn.pending_practice)
        turn.pending_practice = []
        if not records or not self._can_use_personal_scope(settings, "learning"):
            return
        profiles = getattr(self.pipeline, "profiles", None)
        if profiles is None or self._profile_id is None:
            return
        for item in records:
            try:
                profiles.record_attempt(
                    self._profile_id,
                    str(item.get("activity_id") or ""),
                    str(item.get("item_id") or ""),
                    str(item.get("outcome") or "incorrect"),
                    skill=str(item.get("skill") or ""),
                    hint_count=int(item.get("hint_count") or 0),
                )
            except (ProfileStoreError, TypeError, ValueError):
                logger.warning("permission-checked practice record was not persisted", exc_info=True)

    def _seed_profile_review_queue(self) -> None:
        """Merge authorized cross-session arithmetic mistakes into the quiz.

        Only unresolved wrong/revealed expressions are loaded; skipped and
        uncertain attempts are excluded by ``build_review_queue``.
        """
        store = self._profile_store()
        tools = self.pipeline.tools
        if store is None or self._profile_id is None or tools is None:
            return
        try:
            queue = build_review_queue(store, self._profile_id, limit=8)
        except Exception:
            logger.warning("failed to build profile review queue", exc_info=True)
            return
        if not queue:
            return
        quiz = getattr(tools, "_quiz", None)
        loader = getattr(quiz, "load_mistakes", None)
        if loader is None:
            return
        try:
            loader(self.session_key, queue, merge=True)
        except Exception:
            logger.warning("failed to seed profile review mistakes", exc_info=True)

    def _auto_save_story(self, settings: Settings) -> None:
        """Auto-save the committed story checkpoint when explicitly enabled."""
        if not bool(getattr(settings, "story_auto_save_enabled", False)):
            return
        if not self._can_use_personal_scope(settings, "story"):
            return
        tools = self.pipeline.tools
        exporter = getattr(tools, "export_story_snapshot", None) if tools else None
        store = self._profile_store()
        if exporter is None or store is None or self._profile_id is None:
            return
        try:
            snapshot = exporter(self.session_key)
            if not isinstance(snapshot, dict) or not snapshot.get("title"):
                return
            store.save_activity(
                self._profile_id,
                "story:auto",
                "story",
                {
                    "schema": 1,
                    "resource_version": RESOURCE_VERSION,
                    "slot": "自动存档",
                    "auto": True,
                    "snapshot": snapshot,
                },
            )
        except Exception:
            logger.warning("auto-save story failed", exc_info=True)

    def _quiz_conflict_reply(self, turn: TurnState | None = None) -> str:
        """A truthful reply after a quiz version conflict; never repeat old scores."""
        if turn is not None and turn.conflict_tool in ACTIVITY_TOOLS:
            return "刚才的活动进度已经更新了，以当前状态为准。请再说一次要做的动作。"
        tools = self.pipeline.tools
        peek = getattr(tools, "peek_quiz", None) if tools is not None else None
        snapshot = None
        if peek is not None:
            try:
                snapshot = peek(self.session_key)
            except Exception:
                snapshot = None
        if isinstance(snapshot, dict) and isinstance(snapshot.get("question"), dict):
            question = snapshot["question"]
            index = snapshot.get("index") or question.get("index") or 1
            prompt = str(question.get("question") or question.get("expression") or "").strip()
            paused = "现在仍是暂停状态，" if snapshot.get("paused") else ""
            if prompt:
                return f"刚才的口算进度已经更新了，{paused}以当前状态为准：第{index}题，{prompt}"
        return "刚才的口算进度已经变化了，这局已经结束，我们重新开始吧。"

    @staticmethod
    def _activity_speech(result_json: str) -> str:
        """Return the activity's user-facing speech without exposing internals."""
        try:
            payload = json.loads(result_json)
        except (TypeError, ValueError):
            return ""
        if not isinstance(payload, dict) or payload.get("ok") is False:
            return ""
        speech = str(payload.get("speech") or "").strip()
        return speech[:800]

    def _commit_turn_state(self, turn: TurnState, settings: Settings) -> bool:
        """Atomically commit staged quiz, context summaries and history once.

        Returns ``False`` only for a real version conflict; the caller must
        replace the uncommitted reply with a current-state response instead of
        speaking scores that were never published to the session.
        """
        if turn.history_committed or turn.truncated:
            return True
        if not self._turn_is_current(turn):
            return False
        # 1. Commit a staged learning/entertainment activity mutation if any.
        committed_activity_tool = ""
        if turn.pending_activity_commit is not None:
            tool_name, session_key, expected_ver, next_state = turn.pending_activity_commit
            turn.pending_activity_commit = None
            tools = self.pipeline.tools
            committer = getattr(tools, "commit_activity", None) if tools is not None else None
            committed = False
            if committer is not None and session_key == self.session_key:
                try:
                    committed = bool(
                        committer(tool_name, session_key, expected_ver, next_state)
                    )
                except Exception:
                    logger.warning("activity commit failed: %s", tool_name, exc_info=True)
            if not committed:
                logger.warning(
                    "activity commit skipped due to version mismatch: turn=%d tool=%s",
                    turn.id,
                    tool_name,
                )
                turn.commit_conflict = True
                turn.conflict_tool = tool_name
                turn.pending_context_updates = None
                turn.pending_practice = []
                turn.activity_started = ""
                return False
            committed_activity_tool = tool_name
        # 2. Commit staged math_quiz mutation if any (version-checked, single session).
        if turn.pending_quiz_commit is not None:
            session_key, expected_ver, next_state = turn.pending_quiz_commit
            turn.pending_quiz_commit = None
            tools = self.pipeline.tools
            committer = getattr(tools, "commit_quiz", None) if tools is not None else None
            committed = False
            if committer is not None and session_key == self.session_key:
                committed = bool(committer(session_key, expected_ver, next_state))
            if not committed:
                logger.warning(
                    "quiz commit skipped due to version mismatch: turn=%d", turn.id
                )
                turn.commit_conflict = True
                turn.conflict_tool = "math_quiz"
                turn.pending_context_updates = None
                turn.pending_practice = []
                return False
        if turn.activity_started:
            tools = self.pipeline.tools
            clearer = getattr(tools, "clear_other_activities", None)
            if clearer is not None:
                try:
                    clearer(self.session_key, keep=turn.activity_started)
                except Exception:
                    logger.warning("failed to clear previous activity", exc_info=True)
            turn.activity_started = ""
        # 2b. Persist practice attempts only after the version-checked queue
        #     commit and before formal history/session logging.
        self._commit_pending_practice(turn, settings)
        if committed_activity_tool == "story_adventure":
            self._auto_save_story(settings)
        # 3. Commit staged follow-up context summaries.
        if turn.pending_context_updates:
            now = self._context_now()
            updates = turn.pending_context_updates
            turn.pending_context_updates = None
            if updates.get("clear_control"):
                self._last_control_target = ""
                self._last_control_at = 0.0
            if updates.get("clear_weather"):
                self._weather_ctx.clear()
            if updates.get("clear_calc"):
                self._calc_ctx.clear()
            if "weather" in updates:
                w = dict(updates["weather"])
                w["at"] = now
                self._weather_ctx = w
            if "calc" in updates:
                c = dict(updates["calc"])
                c["at"] = now
                self._calc_ctx = c
        # 4. Commit user + assistant messages to formal history and repeatable reply.
        if turn.pending_user_text:
            self.history.append({"role": "user", "content": turn.pending_user_text})
        if turn.pending_assistant_text:
            assistant_msg: dict = {"role": "assistant", "content": turn.pending_assistant_text}
            if turn.pending_reasoning:
                assistant_msg["reasoning_content"] = turn.pending_reasoning
            self.history.append(assistant_msg)
            self._dialogue_mode.note_assistant(turn.pending_assistant_text)
            self._record("assistant", turn.pending_assistant_text)
        limit = max(1, int(getattr(settings, "max_history", 12) or 12))
        if len(self.history) > 1 + limit * 2:
            self.history = [self.history[0]] + self.history[-limit * 2 :]
        turn.history_committed = True
        return True

    def _begin_new_user(self) -> None:
        """Drop everything tied to the previous person on a shared device.

        中文说明：清空对话历史与工具会话状态，重置风险上下文和会话摘要，并按
        机器人 ID 重新开一条会话记录，避免把上一位用户的隐私内容带给下一位。
        """
        previous = len(self.history) - 1
        old_session_key = self.session_key
        self.history = [self.history[0]] if self.history else []
        clear = getattr(self.pipeline.tools, "clear_session", None)
        if clear is not None and self.session_key:
            try:
                clear(self.session_key)
            except Exception:
                logger.warning("failed to clear tool session state", exc_info=True)
        profiles = getattr(self.pipeline, "profiles", None)
        if profiles is not None:
            try:
                profiles.revoke_bindings(session_key=old_session_key)
                if self.device_id:
                    profiles.revoke_bindings(device_id=self.device_id)
            except Exception:
                logger.warning("failed to revoke profile binding on person switch", exc_info=True)
        self._binding_id = None
        self._profile_id = None
        self._profile_alias = ""
        self._brief_remaining = []
        self._recent_knowledge_ids = []
        self._last_knowledge_kind = ""
        self._last_knowledge_item = None
        self._study_plan = None
        self._study_plan_item_id = None
        self.session_key = uuid4().hex
        self.risk = RiskSession()
        self._cancel_control()
        self._last_control_target = ""
        self._last_control_at = 0.0
        self._current_scene = "normal"
        self._last_reply_text = ""
        self._last_preference_key = ""
        self._scene_rate_delta = 0
        self._pending_action = None
        self._dialogue_mode.reset()
        self._clear_topic_contexts()
        self.refresh_settings()
        if self.history:
            self.history[0]["content"] = self.settings.system_prompt
        store = self.pipeline.store
        if store is not None and self._session_row is not None:
            try:
                store.end(self._session_row)
                self._session_row = store.start(
                    self.device_id, self.firmware_version
                )
            except Exception:
                logger.exception("failed to start a session for the next user")
        logger.info(
            "shared device: new user context (dropped %d messages)", max(0, previous)
        )

    def _log_role(self, settings: Settings) -> None:
        """Log the active role template once per change (id, name, policy).

        中文说明：同一模板只打印一次，避免每回合刷屏；日志用于核对线上提示词
        版本与模板字符数。
        """
        stage = get_stage(settings.stage_id)
        if self._role_stage_id == stage.id:
            return
        self._role_stage_id = stage.id
        logger.info(
            "role template: %s (%s, policy %s, %d chars)",
            stage.name,
            stage.id,
            PROMPT_POLICY_VERSION,
            stage.chars,
        )

    @staticmethod
    def _compose_system(
        settings: Settings,
        *,
        level: str,
        note: str = "",
    ) -> str:
        """Controlled prompt + this turn's runtime notes (never persisted).

        中文说明：S0 级别额外追加 ``FAST_REPLY_HINT``，让模型先用一句话回应以
        缩短首包延迟；``note`` 是安全评估生成的本回合备注，两者都不进入历史。
        """
        system = settings.system_prompt + _time_context(settings)
        if level == "S0":
            system += FAST_REPLY_HINT
        system += note
        return system

    # ------------------------------------------------------------------
    # Phase-three authorized profile context and personal-assistant routes
    # ------------------------------------------------------------------
    _SCOPE_FLAGS = {
        "learning": "learning_records_enabled",
        "story": "story_saves_enabled",
        "schedule": "daily_assistant_enabled",
    }

    def _profile_store(self):
        return getattr(self.pipeline, "profiles", None)

    def _can_use_personal_scope(self, settings: Settings, scope: str) -> bool:
        """Check feature flag, admin binding and per-profile permission."""
        if not bool(getattr(settings, "profile_memory_enabled", False)):
            return False
        if self._profile_id is None:
            return False
        flag = self._SCOPE_FLAGS.get(scope)
        if flag and not bool(getattr(settings, flag, False)):
            return False
        store = self._profile_store()
        if store is None:
            return False
        try:
            return bool(store.has_permission(self._profile_id, scope))
        except Exception:
            logger.warning("profile permission lookup failed", exc_info=True)
            return False

    def _clear_profile_context(
        self, settings: Settings | None = None
    ) -> None:
        """Clear in-memory conversation surface on a profile identity change.

        SQLite rows are authoritative; no old profile value remains in the
        model history, route context, pending confirmation or brief cache.
        """
        self.history = [self.history[0]] if self.history else []
        clear = getattr(getattr(self.pipeline, "tools", None), "clear_session", None)
        if clear is not None and self.session_key:
            try:
                clear(self.session_key)
            except Exception:
                logger.warning("failed to clear tool state on profile switch", exc_info=True)
        self.risk = RiskSession()
        self._cancel_control()
        self._last_control_target = ""
        self._last_control_at = 0.0
        self._current_scene = "normal"
        self._last_reply_text = ""
        self._last_preference_key = ""
        self._scene_rate_delta = 0
        self._pending_action = None
        self._dialogue_mode.reset()
        self._clear_topic_contexts()
        self._brief_remaining = []
        self._recent_knowledge_ids = []
        self._last_knowledge_kind = ""
        self._last_knowledge_item = None
        self._study_plan = None
        self._study_plan_item_id = None
        active_settings = settings or self.settings or self.pipeline.settings
        if self.history:
            self.history[0]["content"] = active_settings.system_prompt

    def _cancel_previous_owner(self, keep: TurnState | None = None) -> None:
        for old in list(self._turns.values()):
            if old is not keep:
                self._cancel_owned_turn(old)

    def _sync_profile(self, settings: Settings, turn: TurnState | None = None) -> None:
        """Resolve a server-issued short-lived binding; model text never does."""
        store = self._profile_store()
        binding = None
        if store is not None and bool(
            getattr(settings, "profile_memory_enabled", False)
        ):
            try:
                binding = store.resolve_binding(
                    self.device_id, self.session_key
                )
            except Exception:
                logger.warning("profile binding lookup failed; using guest", exc_info=True)
                binding = None
        new_id = int(binding["profile_id"]) if isinstance(binding, dict) else None
        new_alias = str(binding.get("alias") or "") if isinstance(binding, dict) else ""
        binding_id = binding.get("binding_id") if binding else None
        if new_id != self._profile_id or binding_id != self._binding_id:
            self._cancel_previous_owner(turn)
            self._clear_profile_context(settings)
            self._binding_id = binding_id
            self._profile_id = new_id
            self._profile_alias = new_alias
            logger.info(
                "profile binding changed: session has profile=%s",
                "bound" if new_id is not None else "guest",
            )
        elif new_alias != self._profile_alias:
            self._profile_alias = new_alias

    def reset_profile_context(self) -> None:
        """Called by the local admin binding route so a live turn cannot keep
        using the previous profile surface while the store is authoritative."""
        settings = self.settings or self.pipeline.settings
        self._cancel_previous_owner()
        self._binding_id = None
        self._profile_id = None
        self._profile_alias = ""
        self._clear_profile_context(settings)

    def _profile_prompt_note(self, settings: Settings, query: str = "") -> str:
        if not bool(getattr(settings, "profile_memory_enabled", False)):
            return ""
        if self._profile_id is None:
            return ""
        store = self._profile_store()
        if store is None or not self._can_use_personal_scope(settings, "preferences"):
            return ""
        try:
            note = preference_prompt_note(
                store, self._profile_id, self._profile_alias, query
            )
        except Exception:
            logger.warning("failed to build authorized profile note", exc_info=True)
            return ""
        return f"\n\n{note}" if note else ""

    async def _personal_weather_text(
        self, turn: TurnState, settings: Settings, assessment, transcript: str, target_date: dt.date
    ) -> str:
        tools = self.pipeline.tools if settings.tools_enabled and assessment.allow_tools else None
        if tools is None:
            return ""
        allowed = {spec["function"]["name"] for spec in tools.specs(settings=settings)}
        today = local_now(settings).date()
        target = target_date
        is_today = target == today
        days = (target - today).days + 1
        if "get_weather" not in allowed or not 1 <= days <= 3:
            return ""
        try:
            async with asyncio.timeout(1.2):
                raw, ok, _ = await self._run_turn_tool(
                    turn, tools, "get_weather", {"city": settings.default_city, "days": days},
                    assessment=assessment, transcript=transcript, settings=settings,
                    allowed_names={"get_weather"},
                )
                payload = json.loads(raw) if ok else None
        except Exception:
            return ""
        if not isinstance(payload, dict) or not place_matches(settings.default_city, payload.get("city")):
            return ""
        city = str(payload["city"]).strip()
        if not is_today:
            forecast = payload.get("forecast")
            if not isinstance(forecast, list):
                return ""
            row = next(
                (
                    item
                    for item in forecast
                    if isinstance(item, dict)
                    and str(item.get("date") or "") == target.isoformat()
                ),
                None,
            )
            if row is None:
                return ""
            kind = str(row.get("weather") or row.get("text") or "").strip()
            low, high = row.get("min_c"), row.get("max_c")
            if kind or low is not None or high is not None:
                temp = ""
                if low is not None and high is not None:
                    temp = f"，{low}到{high}度"
                elif high is not None:
                    temp = f"，最高{high}度"
                return f"{city}{target.month}月{target.day}日{kind}{temp}。"
            return ""
        current = payload.get("current")
        if not isinstance(current, dict):
            return ""
        kind = str(current.get("weather") or current.get("text") or "").strip()
        temperature = current.get("temperature_c")
        if temperature is None:
            temperature = current.get("temp")
        if kind or temperature is not None:
            suffix = f"{temperature}度" if temperature is not None else ""
            return f"{city}现在{kind}{suffix}。"
        return ""

    async def _handle_enrichment_request(
        self,
        voice,
        turn: TurnState,
        settings: Settings,
        assessment,
        transcript: str,
        text: str,
        silence_ms: int,
    ) -> bool:
        """General knowledge, study plans and other non-profile enrichment.

        Daily knowledge is available to guests with session-local dedupe.
        Study plans are session-only unless an authorized profile with the
        schedule grant is active; optional recent-content IDs are saved only
        under a preferences grant.
        """
        store = self._profile_store()

        async def reply_now(message: str, reason: str) -> bool:
            turn.route_kind = "enrichment"
            turn.route_reason = reason
            turn.context_source = "enrichment"
            await self._finish_checked_reply(
                voice, turn, settings, assessment, transcript, message, silence_ms
            )
            return True

        knowledge_kind = detect_knowledge_request(text, self._last_knowledge_kind)
        if knowledge_kind:
            today = local_now(settings).date()
            recent = list(self._recent_knowledge_ids)
            can_remember = bool(
                self._can_use_personal_scope(settings, "preferences")
                and store is not None
            )
            if knowledge_kind == "expand":
                if not self._last_knowledge_item:
                    return await reply_now(
                        "刚才还没有可以展开的知识卡片，先听一条“每日知识”吧。",
                        "knowledge_expand_empty",
                    )
                message, _kind, _cid = knowledge_reply(
                    "expand", today, [], self._last_knowledge_item
                )
                return await reply_now(message, "knowledge_expanded")
            if can_remember and store is not None and self._profile_id is not None:
                try:
                    recent += store.recent_content_ids(
                        self._profile_id, "knowledge:" + knowledge_kind
                    )
                except Exception:
                    logger.warning("failed to read knowledge dedupe IDs", exc_info=True)
            message, content_kind, content_id = knowledge_reply(
                knowledge_kind, today, list(dict.fromkeys(recent)), None
            )
            if content_id:
                if content_id not in self._recent_knowledge_ids:
                    self._recent_knowledge_ids.append(content_id)
                self._recent_knowledge_ids = self._recent_knowledge_ids[-12:]
                self._last_knowledge_kind = knowledge_kind
                pool = (
                    DAILY_FACTS
                    if knowledge_kind == "daily"
                    else HISTORY_TODAY
                )
                found = None
                for entry in pool:
                    if (
                        knowledge_kind == "daily"
                        and entry.get("id") == content_id
                    ) or (
                        knowledge_kind == "history"
                        and entry.get("title") == content_id
                    ):
                        found = dict(entry)
                        break
                if found is not None:
                    found["_content_kind"] = knowledge_kind
                    self._last_knowledge_item = found
                if can_remember and store is not None and self._profile_id is not None:
                    try:
                        store.record_content_seen(
                            self._profile_id,
                            "knowledge:" + knowledge_kind,
                            content_id,
                        )
                    except Exception:
                        logger.warning("failed to record knowledge dedupe ID", exc_info=True)
            return await reply_now(message, f"knowledge_{knowledge_kind}")

        plan_intent = parse_study_plan_request(text, existing=self._study_plan)
        if plan_intent is None:
            return False
        action = str(plan_intent.get("action") or "")
        if action not in {"show", "clarify"} and indirect_change(text):
            return await reply_now("没有修改你的学习计划。", "study_plan_unchanged")
        if action == "clarify":
            return await reply_now(
                str(plan_intent.get("reply") or "请告诉我时间和任务。"),
                "study_plan_clarify",
            )
        can_save = bool(self._can_use_personal_scope(settings, "schedule"))
        if action == "finish":
            saved = False
            if can_save and self._study_plan_item_id is not None and store is not None:
                try:
                    saved = bool(
                        store.update_schedule_item(
                            self._profile_id,
                            self._study_plan_item_id,
                            status="done",
                        )
                    )
                except Exception:
                    logger.warning("failed to finish saved study plan", exc_info=True)
            self._study_plan = None
            self._study_plan_item_id = None
            return await reply_now(
                "好，学习计划已标记完成。" if saved else "好，这次学习计划先结束。",
                "study_plan_finished",
            )
        if action == "show":
            if self._study_plan is None and can_save and store is not None:
                try:
                    rows = store.list_schedule_items(
                        self._profile_id, kind="study_plan", status="active", limit=10
                    )
                    if rows:
                        meta = rows[0].get("metadata") or {}
                        if isinstance(meta.get("blocks"), list) and meta.get("blocks"):
                            self._study_plan = {
                                "minutes": int(meta.get("total_minutes") or self._plan_minutes(meta)),
                                "tasks": list(meta.get("tasks") or []),
                                "blocks": list(meta.get("blocks") or []),
                            }
                            self._study_plan_item_id = int(rows[0]["id"])
                except Exception:
                    logger.warning("failed to load saved study plan", exc_info=True)
            if not self._study_plan:
                return await reply_now(
                    "当前还没有学习计划。可以说“学习计划还有30分钟，要背古诗和口算”。",
                    "study_plan_empty",
                )
            suffix = (
                "这份计划来自当前授权档案。"
                if self._study_plan_item_id is not None
                else "这是本次会话的临时计划。"
            )
            return await reply_now(
                plan_summary(self._study_plan) + suffix, "study_plan_show"
            )

        if action not in {"plan", "adjust"} or not isinstance(plan_intent.get("plan"), dict):
            return False
        plan = plan_intent["plan"]
        self._study_plan = plan
        persist_note = ""
        if can_save and store is not None:
            metadata = plan_metadata(plan)
            summary = "学习计划：" + "、".join(str(task) for task in plan.get("tasks") or [])
            saved = False
            try:
                if self._study_plan_item_id is not None:
                    updated = store.update_schedule_item(
                        self._profile_id,
                        self._study_plan_item_id,
                        summary=summary,
                        metadata=metadata,
                    )
                    if updated is not None:
                        saved = True
                if not saved:
                    outcome = store.add_schedule_item(
                        self._profile_id,
                        "study_plan",
                        summary,
                        local_date=local_now(settings).date().isoformat(),
                        metadata=metadata,
                    )
                    self._study_plan_item_id = int(outcome["item"]["id"])
                    saved = True
            except Exception:
                logger.warning("failed to persist study plan", exc_info=True)
            if saved:
                persist_note = (
                    "已更新当前授权档案里的学习计划。"
                    if action == "adjust"
                    else "已保存到当前授权档案的学习计划。"
                )
            else:
                self._study_plan_item_id = None
                persist_note = "这份计划暂时只在本次会话生效，档案里没有保存成功。"
        elif store is not None and self._profile_id is not None and bool(
            getattr(settings, "profile_memory_enabled", False)
        ):
            persist_note = "当前档案没有日程授权或功能已关闭，这只是本次会话的临时计划。"
        else:
            persist_note = "这是本次会话的临时计划，不会写入个人档案。"
        message = (
            plan_summary(plan)
            + persist_note
            + " 时间有变可以说“改成20分钟”，完成后说“完成学习计划”。"
        )
        return await reply_now(message, "study_plan_updated")

    @staticmethod
    def _plan_minutes(meta: dict) -> int:
        try:
            return sum(int(block.get("minutes") or 0) for block in meta.get("blocks") or [])
        except Exception:
            return 0

    async def _handle_personal_request(
        self,
        voice,
        turn: TurnState,
        settings: Settings,
        assessment,
        transcript: str,
        text: str,
        silence_ms: int,
    ) -> bool:
        """Deterministically handle explicit profile memory and daily-life turns.

        Returns True when a reply was sent.  No personal row is read without an
        active admin-issued binding, master switch and matching scope grant.
        """
        store = self._profile_store()
        if store is None:
            return False
        # Existing device-control commands such as “记住现在的音量” belong to
        # the control channel, not profile memory.
        try:
            device_probe = detect_device_intent(
                text,
                last_target=self._last_control_target,
                last_target_at=self._last_control_at,
                now=self._context_now(),
            )
            if device_probe.decision != "chat":
                return False
        except Exception:
            logger.warning("device intent pre-check failed", exc_info=True)
        compact = text.replace(" ", "")
        story_command = classify_story_command(text)
        story_save = bool(
            isinstance(story_command, dict)
            and story_command.get("action") == "save"
        )
        story_restore = bool(
            isinstance(story_command, dict)
            and story_command.get("action") in {"restore", "list", "delete"}
        )
        pref_intent = parse_preference_request(text)
        pref_query = is_preference_query(text)
        learning_query = is_learning_query(text)
        review_command = bool(
            re.search(
                r"(?:错题复习|复习(?:一下|下)?(?:我的)?(?:错题|错题本)|我的错题复习)",
                compact,
            )
        )
        learning_clear = bool(re.fullmatch(
            r"(?:请|请帮我|帮我)?(?:清除|清空|删除|删掉|忘记)(?:我的)?(?:学习记录|错题本?|错题)(?:吧)?",
            re.sub(r"[，,。！!]", "", compact),
        ))
        schedule_intent = parse_schedule_request(text, settings)
        schedule_brief = wants_daily_brief(text)
        schedule_query = is_schedule_query(text)
        more_brief = "还有吗" in compact and bool(self._brief_remaining)
        if not any(
            (
                story_save,
                story_restore,
                pref_intent is not None,
                pref_query,
                learning_query,
                learning_clear,
                schedule_intent is not None,
                schedule_brief,
                schedule_query,
                more_brief,
            )
        ):
            return False

        async def reply_now(message: str, reason: str) -> bool:
            turn.route_kind = "personal"
            turn.route_reason = reason
            turn.context_source = "profile"
            await self._finish_checked_reply(
                voice,
                turn,
                settings,
                assessment,
                transcript,
                message,
                silence_ms,
            )
            return True

        def need_enabled() -> str | None:
            if not bool(getattr(settings, "profile_memory_enabled", False)):
                return "个人档案记忆功能还没有开启，请管理员先在后台开启并绑定档案。"
            if self._profile_id is None:
                return (
                    "当前是访客或尚未绑定授权档案，不能读取或保存个人记录。"
                    "请让管理员在后台为当前设备会话绑定档案并授权。"
                )
            return None

        def need_scope(scope: str, reason: str) -> str:
            if not self._can_use_personal_scope(settings, scope):
                return (
                    "当前档案还没有开放这项权限，或对应功能已在后台关闭；"
                    "这次没有读取或保存个人记录。"
                )
            return ""

        if (story_command or learning_clear or pref_intent or schedule_intent) and indirect_change(text):
            return await reply_now("没有修改你的记录。", "personal_not_requested")

        if learning_clear or (pref_intent and pref_intent.action == "clear"):
            scope = "learning" if learning_clear else "preferences"
            blocked = need_enabled() or need_scope(scope, "profile_denied")
            if blocked:
                return await reply_now(blocked, "profile_denied")
            target = "全部学习记录和错题" if learning_clear else "全部偏好"
            prompt = f"清除{target}后无法恢复。确定的话，请说“确认清除”。"
            self._pending_action = create_pending_action(
                "clear_profile_scope", scope, {"profile_id": self._profile_id},
                owner_key=self.session_key, expected_version=self._binding_id or 0,
                prompt=prompt, now=self._context_now(),
            )
            return await reply_now(prompt, "profile_clear_confirm")

        # 1. Explicit story save/restore/list/delete across numbered slots.
        if story_command is not None:
            blocked = need_enabled()
            if blocked:
                return await reply_now(blocked, "profile_blocked")
            denied = need_scope("story", "story")
            if denied:
                return await reply_now(denied, "profile_denied")
            tools = self.pipeline.tools
            action = str(story_command.get("action") or "")
            activity_id = str(story_command.get("activity_id") or "")
            if action == "save":
                exporter = getattr(tools, "export_story_snapshot", None) if tools else None
                snapshot = None
                if exporter is not None:
                    try:
                        snapshot = exporter(self.session_key)
                    except Exception:
                        snapshot = None
                if not isinstance(snapshot, dict):
                    return await reply_now(
                        "现在没有进行中的故事可以保存。可以先说“开始太空探险故事”。",
                        "story_save_empty",
                    )
                title = str(snapshot.get("title") or "互动故事")[:40]
                try:
                    store.save_activity(
                        self._profile_id,
                        activity_id or "story:default",
                        "story",
                        {
                            "schema": 1,
                            "resource_version": RESOURCE_VERSION,
                            "slot": slot_label(activity_id or "story:default"),
                            "auto": False,
                            "snapshot": snapshot,
                        },
                    )
                except Exception:
                    logger.warning("story save failed", exc_info=True)
                    return await reply_now(
                        "故事存档没有保存成功，请稍后再试。",
                        "story_save_failed",
                    )
                label = slot_label(activity_id or "story:default")
                return await reply_now(
                    f"好，已把《{title}》的当前进度保存到当前授权档案的“{label}”。"
                    "下次绑定同一档案后，可以说“继续上次的故事”或按存档编号恢复。",
                    "story_saved",
                )
            if action == "list":
                try:
                    entries = store.list_activities(self._profile_id, kind="story")
                except Exception:
                    logger.warning("story list failed", exc_info=True)
                    return await reply_now(
                        "故事存档暂时读取失败，请稍后再试。", "story_list_failed"
                    )
                if not entries:
                    return await reply_now(
                        "这个档案里还没有故事存档。进行故事时可以说“保存故事”或“保存到存档2”。",
                        "story_list_empty",
                    )
                rows = []
                for entry in entries[:6]:
                    state = entry.get("state") if isinstance(entry.get("state"), dict) else {}
                    snap = state.get("snapshot") if isinstance(state.get("snapshot"), dict) else {}
                    rows.append(
                        f"{slot_label(str(entry.get('activity_id') or ''))}："
                        f"《{str(snap.get('title') or '互动故事')[:24]}》"
                    )
                return await reply_now(
                    "当前档案有这些故事存档：" + "；".join(rows) + "。可以按存档编号读取或删除。",
                    "story_list",
                )
            if action == "delete":
                target_id = activity_id or "story:default"
                try:
                    deleted = store.delete_activity(self._profile_id, target_id)
                except Exception:
                    logger.warning("story delete failed", exc_info=True)
                    deleted = False
                return await reply_now(
                    (
                        f"好，已删除“{slot_label(target_id)}”。"
                        if deleted
                        else f"没有找到“{slot_label(target_id)}”。"
                    ),
                    "story_deleted" if deleted else "story_delete_missing",
                )
            entries: list[dict] = []
            try:
                if activity_id:
                    found = store.get_activity(self._profile_id, activity_id)
                    entries = [found] if isinstance(found, dict) else []
                else:
                    entries = store.list_activities(self._profile_id, kind="story")
            except Exception:
                logger.warning("story load failed", exc_info=True)
            saved = entries[0] if entries else None
            if not isinstance(saved, dict):
                return await reply_now(
                    "这个档案里还没有保存的故事存档。进行故事时可以说“保存故事”。",
                    "story_restore_empty",
                )
            state = saved.get("state") if isinstance(saved.get("state"), dict) else {}
            snapshot = state.get("snapshot") if isinstance(state.get("snapshot"), dict) else {}
            if not isinstance(snapshot, dict) or not str(snapshot.get("title") or "").strip():
                return await reply_now(
                    "这个故事存档缺少作品信息，请换一个存档或重新选择作品。",
                    "story_restore_invalid",
                )
            restore = getattr(tools, "restore_story_snapshot", None) if tools else None
            if restore is None:
                return await reply_now(
                    "故事存档暂时无法恢复，请稍后再试。",
                    "story_restore_unavailable",
                )
            try:
                restored = restore(self.session_key, snapshot)
            except Exception:
                logger.warning("story restore failed", exc_info=True)
                return await reply_now(
                    "这个故事存档没有恢复成功，可以重新开始一个故事。",
                    "story_restore_failed",
                )
            title = str(restored.get("title") or "互动故事")[:40]
            scene = str(restored.get("scene_text") or "").strip()
            version_note = ""
            saved_version = str(state.get("resource_version") or "")
            if saved_version and saved_version != RESOURCE_VERSION:
                version_note = (
                    f"注意：这个存档来自内容版本{saved_version}，"
                    "已保留原作品和剧情事实，没有静默换成同名其他作品。"
                )
            label = slot_label(str(saved.get("activity_id") or "story:default"))
            return await reply_now(
                f"好，我们接着“{label}”里《{title}》的故事。{scene}"
                + (f" {version_note}" if version_note else ""),
                "story_restored",
            )

        # 2. Preference writes/deletes and explicit readback.
        if pref_intent is not None:
            blocked = need_enabled()
            if blocked:
                return await reply_now(blocked, "profile_blocked")
            denied = need_scope("preferences", "profile_denied")
            if denied:
                return await reply_now(denied, "profile_denied")
            if pref_intent.action == "delete_reference":
                keys = store.list_preferences(self._profile_id)
                key = self._last_preference_key
                if key not in keys:
                    if len(keys) != 1:
                        return await reply_now("请说清楚要删除哪项偏好，例如“忘掉称呼”。", "preference_ambiguous")
                    key = next(iter(keys))
                pref_intent.action, pref_intent.key = "delete", key
            reply = apply_preference_intent(store, self._profile_id, pref_intent)
            if pref_intent.action in {"set", "delete", "clear"}:
                # Old replies may quote the previous preference; clear the
                # in-memory surface so deleted values cannot return via history.
                self._clear_profile_context(settings)
                if pref_intent.action == "set":
                    self._last_preference_key = pref_intent.key
                elif pref_intent.action == "delete":
                    reply += "历史聊天和诊断记录单独保留。"
            return await reply_now(reply, "preference_updated")
        if pref_query:
            blocked = need_enabled()
            if blocked:
                return await reply_now(blocked, "profile_blocked")
            denied = need_scope("preferences", "profile_denied")
            if denied:
                return await reply_now(denied, "profile_denied")
            reply = preference_reply(store, self._profile_id, text) or (
                "当前档案里还没有保存偏好。"
            )
            return await reply_now(reply, "preference_read")

        # 3. Learning records/summaries.
        if learning_query and not review_command:
            blocked = need_enabled()
            if blocked:
                return await reply_now(blocked, "profile_blocked")
            denied = need_scope("learning", "profile_denied")
            if denied:
                return await reply_now(denied, "profile_denied")
            try:
                summary = learning_summary(
                    store,
                    self._profile_id,
                    timezone_name=settings.timezone,
                )
                reply = learning_summary_reply(summary)
            except Exception:
                logger.warning("learning summary failed", exc_info=True)
                reply = "学习记录暂时读取失败，请稍后再试。"
            return await reply_now(reply, "learning_summary")

        # 4. Bounded “还有吗” continuation of the last brief.
        if more_brief:
            if self._profile_id is None or not self._can_use_personal_scope(
                settings, "schedule"
            ):
                self._brief_remaining = []
                return False
            batch = self._brief_remaining[:3]
            self._brief_remaining = self._brief_remaining[3:]
            message = "".join(batch)
            if self._brief_remaining:
                message += f"还有{len(self._brief_remaining)}条，可以说“还有吗”。"
            else:
                message += "今天的安排就这些。"
            return await reply_now(message, "brief_more")

        # 5. On-demand daily brief (only for an authorized profile).
        if schedule_brief:
            blocked = need_enabled()
            if blocked:
                return await reply_now(blocked, "profile_blocked")
            denied = need_scope("schedule", "profile_denied")
            if denied:
                return await reply_now(denied, "profile_denied")
            target_date, target_label = resolve_brief_target(text, settings)
            weather_text = await self._personal_weather_text(turn, settings, assessment, transcript, target_date)
            if not self._turn_is_current(turn):
                return True
            parts = brief_parts(
                store,
                self._profile_id,
                settings,
                weather_text=weather_text,
                target_date=target_date,
                target_label=target_label,
            )
            leading = parts[:3]
            self._brief_remaining = parts[3:]
            message = (
                brief_header(
                    settings,
                    target_date=target_date,
                    target_label=target_label,
                )
                + "".join(leading)
            )
            if self._brief_remaining:
                message += f"还有{len(self._brief_remaining)}条，可以说“还有吗”。"
            return await reply_now(message, "daily_brief")

        # 6. Schedule/todo/reading writes.
        if schedule_intent is not None:
            blocked = need_enabled()
            if blocked:
                return await reply_now(blocked, "profile_blocked")
            denied = need_scope("schedule", "profile_denied")
            if denied:
                return await reply_now(denied, "profile_denied")
            try:
                reply = apply_schedule_intent(
                    store,
                    self._profile_id,
                    schedule_intent,
                    raw_text=text,
                    settings=settings,
                )
            except Exception:
                logger.warning("schedule write failed", exc_info=True)
                reply = "这次记录没有保存成功，请稍后再试。"
            return await reply_now(reply, "schedule_write")

        # 7. Schedule/course/countdown/reading queries and simple completion.
        if schedule_query:
            blocked = need_enabled()
            if blocked:
                return await reply_now(blocked, "profile_blocked")
            denied = need_scope("schedule", "profile_denied")
            if denied:
                return await reply_now(denied, "profile_denied")
            try:
                reply = schedule_query_reply(
                    text, store, self._profile_id, settings
                )
            except Exception:
                logger.warning("schedule query failed", exc_info=True)
                reply = "个人日程暂时读取失败，请稍后再试。"
            if reply is not None:
                return await reply_now(reply, "schedule_query")
        return False

    # 能力协商结果：握手时只保留固件声明支持的服务端能力；下行报文据此决定
    # 是否携带 turn_id、是否下发 turn.state / turn.cancel。
    @property
    def supports_turn(self) -> bool:
        return "turn_v1" in self.capabilities

    @property
    def supports_text_delta(self) -> bool:
        return "text_delta_v1" in self.capabilities

    @property
    def supports_cancel(self) -> bool:
        return "cancel_v1" in self.capabilities

    @property
    def supports_control(self) -> bool:
        return "control_v1" in self.capabilities

    async def _send_state(self, turn_id: int, state: str) -> None:
        """Send a ``turn.state`` transition when the board supports turn_v1.

        中文说明：旧固件没有 turn 协议时静默跳过；发送失败只记日志，不让状态
        字幕的异常影响音频管线。
        """
        if not self.supports_turn:
            return
        try:
            await self.send_text(turn_state(turn_id, state))
        except Exception:
            logger.exception("failed to send turn.state %s", state)

    def _turn_extra(self, turn_id: int) -> int | None:
        """Return the ``turn_id`` argument only for turn_v1 devices.

        中文说明：把 None 传给协议构造函数即表示不下发该字段，保持与旧固件的
        报文兼容。
        """
        return turn_id if self.supports_turn else None

    @staticmethod
    def _settings_key(settings: Settings) -> tuple:
        """Fingerprint the VAD-relevant settings to detect config changes.

        中文说明：只有这些字段变化才需要重建检测器；指纹相同则复用现有实例，
        保证一次聆听回合内的判定参数稳定。
        """
        return (
            settings.vad_provider,
            settings.vad_energy_threshold,
            settings.vad_start_ms,
            settings.vad_end_ms,
            settings.vad_min_speech_ms,
            settings.vad_max_speech_ms,
            settings.vad_short_end_ms,
            settings.vad_slow_end_ms,
            settings.vad_preroll_ms,
            settings.vad_onset_window_ms,
            settings.vad_onset_hits,
            settings.vad_text_assist,
            settings.sample_rate,
            settings.frame_ms,
        )

    def _ensure_vad(self) -> None:
        """Lock one VAD configuration per listening turn.

        Admin changes take effect at the next listening cycle; replacing the
        detector while it is in speech would lose the current candidate.

        中文说明：配置指纹未变、或当前正处于语音中时都不重建；后者会让正在进
        行的话音候选丢失。
        """
        key = self._settings_key(self.settings)
        if key == self._vad_key:
            return
        if getattr(self.vad, "in_speech", False):
            return
        self.vad = self.pipeline.new_vad(self.settings)
        self._vad_key = key
        logger.info(
            "VAD config refreshed: provider=%s actual=%s",
            self.settings.vad_provider,
            getattr(self.vad, "actual_provider", type(self.vad).__name__),
        )

    def _schedule_background(self, coro) -> asyncio.Task:
        """Run provider cleanup off the audio path with a hard time bound.

        中文说明：关闭 ASR/TTS 会话等清理协程在后台执行并最多等待 3 秒，超时
        只记警告；任务登记在 ``_background`` 中，结束即移除，会话关闭时统一等
        待或取消。
        """
        async def guarded():
            started = time.monotonic()
            try:
                await asyncio.wait_for(coro, timeout=3.0)
            except asyncio.TimeoutError:
                logger.warning("background voice cleanup timed out")
            finally:
                elapsed = round((time.monotonic() - started) * 1000)
                if elapsed >= 500:
                    logger.info("background voice cleanup took %d ms", elapsed)

        task = asyncio.create_task(guarded())
        self._background.add(task)

        def done(completed: asyncio.Task) -> None:
            self._background.discard(completed)
            if completed.cancelled():
                return
            try:
                error = completed.exception()
            except Exception:  # pragma: no cover - defensive
                error = None
            if error is not None:
                logger.warning("background voice cleanup failed: %s", error)

        task.add_done_callback(done)
        return task

    def _open_input_gate(self, turn_id: int, *, finishing_cancel: bool = False) -> None:
        """Reopen the audio uplink gate for the next listening turn.

        中文说明：只有发起方仍是闸门持有者且会话未在结束时才生效；重新开启时
        清零隔离帧计数与上行序号、时间戳，避免旧回合的残留统计污染新回合。
        """
        if self._ending or self._closed or self._gate_owner_turn != turn_id:
            return
        if turn_id in self._cancelling_turns and not finishing_cancel:
            return
        if not self._input_gate_open:
            self._input_gate_open = True
            if self._isolated_frames:
                logger.info(
                    "input gate reopened after turn=%d: isolated_frames=%d",
                    turn_id,
                    self._isolated_frames,
                )
            self._isolated_frames = 0
            self._uplink_at = 0.0
            self._last_uplink_seq = None
            self._last_uplink_ts = 0
            self._uplink_missing = 0
            self._last_uplink_mono = 0.0

    async def run(self) -> None:
        """Serve one WebSocket session from hello until disconnect.

        中文说明：先握手并协商能力、回 hello，再按需播问候语、启动空闲看门狗，
        然后循环接收二进制音频帧与文本控制消息。退出时无条件取消任务、清理工
        具会话并结束数据库中的会话记录。
        """
        from ..core import protocol

        settings = self.refresh_settings()
        self._log_role(settings)
        if self.pipeline.store is not None:
            try:
                self._session_row = self.pipeline.store.start(self.device_id)
            except Exception:
                logger.exception("failed to record session start")

        try:
            # 首条消息必须是 hello：解析采样率、帧长与能力集，决定后续下行格式。
            # A socket that never sends hello must not hold a session slot.
            try:
                first = await asyncio.wait_for(
                    self.websocket.receive_text(), timeout=10.0
                )
            except asyncio.TimeoutError:
                logger.warning("hello timeout: session=%s", self.session_key[:8])
                return
            hello = protocol.parse_hello(first)
            self.firmware_version = hello.firmware_version
            if (
                self.firmware_version
                and self.pipeline.store is not None
                and self._session_row is not None
            ):
                try:
                    self.pipeline.store.set_firmware_version(
                        self._session_row, self.firmware_version
                    )
                except Exception:
                    logger.exception("failed to record device firmware version")
            if self.firmware_version and self.device is not None:
                devices = self.pipeline.devices
                if devices is not None:
                    try:
                        updated = devices.set_firmware_version(
                            int(self.device["id"]), self.firmware_version
                        )
                        if updated is not None:
                            self.device = updated
                    except Exception:
                        logger.exception("failed to update current device version")
            logger.info(
                "device hello: format=%s rate=%s channels=%s frame=%sms "
                "firmware=%s capabilities=%s",
                hello.encoding,
                hello.sample_rate,
                hello.channels,
                hello.frame_duration,
                hello.firmware_version or "-",
                ",".join(hello.capabilities) or "-",
            )
            if hello.sample_rate != settings.sample_rate or hello.frame_duration != settings.frame_ms:
                logger.warning(
                    "device audio is %s Hz/%s ms, server expects %s Hz/%s ms",
                    hello.sample_rate,
                    hello.frame_duration,
                    settings.sample_rate,
                    settings.frame_ms,
                )
            self.capabilities = frozenset(
                capability
                for capability in SERVER_CAPABILITIES
                if capability in hello.capabilities
            )
            # control_v1 需要 turn_v1 才能可靠匹配请求编号与回合；未协商时
            # 不宣告功能集合，也不创建控制通道，旧固件保持原流程。
            if self.supports_control and "turn_v1" not in self.capabilities:
                self.capabilities = self.capabilities - {"control_v1"}
            if self.supports_control:
                self.control_features = frozenset(
                    feature
                    for feature in hello.control_features
                    if feature in SERVER_CONTROL_FEATURES
                )
                self.control_revision = max(0, int(hello.control_revision or 0))
                self.control_muted = bool(hello.control_muted)
                self._current_scene = hello.control_scene or "normal"
                self._scene_rate_delta = -50 if self._current_scene == "story" else 0
                if self._scene_rate_delta:
                    settings = self.refresh_settings()
                    if self.history:
                        self.history[0]["content"] = self.settings.system_prompt
                self.control_channel = ControlChannel(
                    self.send_text,
                    revision=self.control_revision,
                    muted=self.control_muted,
                )
            # Only a board that negotiated the new protocol gets strict frame
            # validation. Legacy boards are observed and counted first so an
            # existing field deployment is not cut off by one bad frame.
            self._uplink_strict = bool(hello.capabilities) and (
                hello.encoding == "pcm"
                and hello.sample_rate == settings.sample_rate
                and hello.channels == 1
                and hello.frame_duration == settings.frame_ms
            )
            send_greeting = (
                settings.send_greeting
                and bool(settings.greeting_text)
                and not (self.supports_control and self.control_muted)
            )
            await self.send_text(
                protocol.hello_response(
                    capabilities=tuple(
                        capability
                        for capability in SERVER_CAPABILITIES
                        if capability in self.capabilities
                    ),
                    send_greeting=send_greeting,
                    idle_timeout_s=settings.idle_timeout_s,
                )
            )
            self.touch()
            if hasattr(self.pipeline.asr, "prepare"):
                # Fetch the NLS token while the user gets ready. The streaming
                # ASR then opens on the first audio frame without a token stall.
                self._prepare_task = asyncio.create_task(self._prepare_asr())

            if send_greeting and settings.greeting_text:
                # 问候语作为独立回合播放，且不写入历史，避免影响第一轮回答。
                if self.supports_turn:
                    self._turn += 1
                    greeting_turn = TurnState(id=self._turn)
                else:
                    greeting_turn = TurnState(id=0)
                self._tts_task = asyncio.create_task(
                    self.speak(
                        settings.greeting_text,
                        add_to_history=False,
                        turn=greeting_turn,
                    )
                )

            # Always run the watcher: the timeout may differ per device and
            # can be changed while the session is connected.  A timeout of 0
            # simply disables the server-side idle end.
            self._idle_task = asyncio.create_task(self.idle_watch())
            # 主循环：二进制消息是音频帧，文本消息是 JSON 控制指令。
            while not self._closed:
                message = await self.websocket.receive()
                if message["type"] == "websocket.disconnect":
                    break
                if message.get("bytes") is not None:
                    await self.on_audio(message["bytes"])
                elif message.get("text") is not None:
                    await self.on_text(message["text"])
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("websocket session error")
        finally:
            # 收尾顺序：标记关闭 -> 取消存量任务 -> 等落库 -> 清理工具会话 -> 结束记录。
            self._closed = True
            await self.cancel_tasks()
            if self._store_task:
                await self._store_task
            if self.pipeline.tools is not None:
                clear = getattr(self.pipeline.tools, "clear_session", None)
                if clear is not None:
                    clear(self.session_key)
            if self.pipeline.store is not None and self._session_row is not None:
                try:
                    self.pipeline.store.end(self._session_row)
                except Exception:
                    logger.exception("failed to record session end")

    def _mark_link_failed(self, detail: str = "") -> None:
        """A failed write means this socket cannot finish the turn.

        中文说明：标记链路失败并结束会话，收尾逻辑不再尝试恢复收音；设备侧
        会因连接断开走自己的重连流程。
        """
        if not self._link_failed:
            logger.warning(
                "session %s link failed%s", self.session_key[:8], f": {detail}" if detail else ""
            )
        self._link_failed = True
        self._ending = True

    async def _write(self, kind: str, data) -> None:
        """Write one frame under the single-writer lock with a hard deadline.

        中文说明：控制消息和 PCM 共用同一把写锁；任何一次写入超过
        ``ws_send_timeout_s`` 都说明连接已无法保证顺序，立即标记链路失败并
        抛错，让会话收尾，而不是让控制消息无限等待音频写锁。
        """
        if self._link_failed:
            raise ConnectionError("websocket is no longer writable")
        timeout = float(getattr(self.settings, "ws_send_timeout_s", 5.0) or 0)
        try:
            async with self._send_lock:
                if timeout > 0:
                    await asyncio.wait_for(
                        getattr(self.websocket, kind)(data), timeout=timeout
                    )
                else:
                    await getattr(self.websocket, kind)(data)
        except asyncio.TimeoutError as exc:
            logger.error("websocket %s write timed out after %.1f s", kind, timeout)
            self._mark_link_failed("write timeout")
            raise ConnectionError("websocket write timed out") from exc

    async def send_text(self, text: str) -> None:
        """Send one JSON text frame under the session's single-writer lock.

        中文说明：与音频帧共用 ``_send_lock``，保证控制消息不会插进 PCM 帧序
        列中间，半双工固件才能按顺序解析。
        """
        await self._write("send_text", text)

    async def send_bytes(self, data: bytes) -> None:
        """Send one binary frame under the same lock as control messages.

        中文说明：PCM 帧与控制消息串行化，避免下行写入交错导致固件解析错位。
        """
        await self._write("send_bytes", data)

    async def _send_voice(
        self,
        text: str,
        voice: VoiceStream,
        started: float,
        silence_ms: int,
        turn: TurnState | None = None,
    ) -> AudioOutcome:
        """One pacing clock for the entire reply, including all TTS segments.

        中文说明：所有 TTS 分段共享同一节拍器——先用 ``tts_prebuffer_ms`` 攒出
        起始信用，之后每发一帧消耗一点信用；信用用尽就按 ``tts_send_tick_ms``
        小步等待，直到队列水位低于 ``tts_buffer_low_ms``，再突发
        ``tts_burst_ms`` 的帧，使固件 FIFO 既不欠载也不堆积。合成失败不再
        假装正常结束：无音频与部分播出分别走失败收尾，保证设备能追问。
        """
        turn = turn or TurnState(id=0)
        settings = self.settings
        loop = asyncio.get_running_loop()
        pacer = FramePacer(settings)
        sent = 0
        failed: TTSError | None = None
        try:
            async for frame in voice.frames(text):
                # 每帧都检查结束与取消标志：barge-in 时立即停播，不再下发音频。
                if self._closed or self._ending or turn.cancelled:
                    return AudioOutcome(frames=sent)
                if not sent:
                    # 首个音频帧之前先下发字幕文本，屏幕与语音同时起步。
                    await self.send_text(
                        reply_text(text, turn_id=self._turn_extra(turn.id))
                    )
                    turn.reply_text_at = time.monotonic()
                wait_from = loop.time()
                await pacer.wait_for_credit()
                turn.credit_wait_ms += round((loop.time() - wait_from) * 1000)
                if self._closed or self._ending or turn.cancelled:
                    return AudioOutcome(frames=sent)
                self.sequence = (self.sequence + 1) & 0xFFFF
                write_from = loop.time()
                await self.send_bytes(pack_frame(frame, self.sequence))
                turn.write_wait_ms = max(
                    turn.write_wait_ms, round((loop.time() - write_from) * 1000)
                )
                if not sent:
                    now = time.monotonic()
                    turn.first_frame_at = now
                    await self._send_state(turn.id, "speaking")
                    if turn.committed_at:
                        logger.info(
                            "voice_first session=%s turn=%d tts_wait_ms=%d after_vad_ms=%d est_end_to_send_ms=%d",
                            self.session_key[:8], turn.id, round((now - started) * 1000),
                            round((now - turn.committed_at) * 1000),
                            round((now - turn.committed_at) * 1000) + silence_ms,
                        )
                # A slow producer drains the buffer. Never accumulate a backlog
                # of credits during a gap and then overflow the board's FIFO.
                pacer.consume()
                sent += 1
        except TTSError as exc:
            failed = exc
            logger.warning(
                "voice output failed: turn=%d after=%d frames error=%s",
                turn.id,
                sent,
                exc,
            )
        except (ConnectionError, OSError):
            # The socket is gone; nothing can be delivered to this connection.
            self._mark_link_failed(f"voice output turn={turn.id}")
            return AudioOutcome(frames=sent, failed=True, error="link")
        if self._closed or self._ending or turn.cancelled:
            return AudioOutcome(frames=sent, failed=failed is not None)
        turn.frames_sent = sent
        if not sent and failed is None:
            # The provider returned no PCM without raising. That is still a
            # silent failure; never report it as a normal completed turn.
            failed = TTSError("Speech synthesis produced no audio")
        if not sent and failed is not None:
            # Preserve the text even when the TTS backend fails.
            try:
                await self.send_text(
                    reply_text(text, turn_id=self._turn_extra(turn.id))
                )
                turn.reply_text_at = time.monotonic()
            except (ConnectionError, OSError):
                return AudioOutcome(frames=0, failed=True, error="link")
        if failed is not None:
            await self._fail_turn(
                turn,
                "回答中断了，请再说一次。",
                partial=sent > 0,
                reason="tts_error",
            )
            return AudioOutcome(frames=sent, failed=True, error=str(failed))
        await self._complete_turn(turn)
        return AudioOutcome(frames=sent)

    async def _complete_turn(self, turn: TurnState, reason: str = "ok") -> None:
        """Send the single normal terminal sequence for one turn.

        中文说明：正常结束只允许发一次 audio.done（新协议再补 turn.done 与
        listening）；由本方法统一负责，避免流式、整段和异常路径各自重复结束。
        """
        if turn.terminal_sent:
            return
        turn.terminal_sent = True
        turn.outcome = reason
        try:
            await self.send_text(
                response_audio_done(turn_id=self._turn_extra(turn.id))
            )
            turn.send_done_at = time.monotonic()
            self._open_input_gate(turn.id)
            if self.supports_turn:
                await self.send_text(turn_done(turn.id, reason=reason))
                await self._send_state(turn.id, "listening")
        except (ConnectionError, OSError):
            self._mark_link_failed(f"turn {turn.id} terminal")
            return
        self.touch()
        self._prewarm_next_asr()

    async def _fail_turn(
        self,
        turn: TurnState,
        message: str,
        *,
        partial: bool = False,
        reason: str = "error",
    ) -> None:
        """Finish a failed turn explicitly so the same connection can retry.

        中文说明：无音频时只提示错误；已经播出部分声音时先补 audio.done 再
        报错，设备收到 turn.error 会清空队列并回到可聆听状态。写入失败只说
        明链路已断，不再尝试向旧连接发通知。
        """
        if turn.terminal_sent:
            return
        turn.terminal_sent = True
        turn.frames_failed = True
        turn.error_kind = reason
        turn.outcome = "error_partial" if partial else "error"
        try:
            if partial:
                await self.send_text(
                    response_audio_done(turn_id=self._turn_extra(turn.id))
                )
            # The board can start uploading as soon as it receives turn.error.
            self._open_input_gate(turn.id)
            await self.send_text(
                turn_error(turn.id, message, retryable=True)
            )
            await self._send_state(turn.id, "listening")
        except (ConnectionError, OSError):
            self._mark_link_failed(f"turn {turn.id} error")
            return
        turn.send_done_at = time.monotonic()
        self.touch()
        self._prewarm_next_asr()

    def touch(self) -> None:
        """Mark the conversation as active (new utterance / reply).

        中文说明：空闲看门狗以该时间戳判断是否超时结束会话；任何有意义的活
        动（上行帧、识别结果、开始播放）都应调用一次。
        """
        self._last_activity = time.monotonic()

    async def ping_activity(self) -> None:
        """Reset the firmware's local idle fallback while a tool is running.

        中文说明：工具循环可能持续十几秒，周期性下发 activity 让固件重置本地
        空闲计时，避免对话被固件自己提前结束。
        """
        try:
            await self.send_text(agent_activity())
        except Exception:
            logger.exception("failed to send activity ping")

    async def idle_watch(self) -> None:
        """End the conversation after ``idle_timeout_s`` seconds of silence.

        中文说明：每 0.5 s 轮询一次；语音中、有活跃回合或 TTS 仍在播放时不判空
        闲。若上行在语音中途断流超过 ``vad_stall_timeout_s``，先强制端点并提交
        已采集的音频，避免把网络丢包当成持续静音。
        """
        while not self._closed and not self._ending:
            await asyncio.sleep(0.5)
            if self._closed or self._ending:
                return
            # Uplink stalled mid-utterance: do not mistake packet loss for a
            # longer silence.  Submit the captured voice (or reject noise) and
            # let the normal turn/cleanup path recover.
            if (
                getattr(self.vad, "in_speech", False)
                and self._last_uplink_mono
                and self.settings.vad_stall_timeout_s > 0
            ):
                stalled = time.monotonic() - self._last_uplink_mono
                if stalled >= self.settings.vad_stall_timeout_s:
                    logger.warning(
                        "uplink stalled for %.1f s during speech; forcing endpoint",
                        stalled,
                    )
                    result = self.vad.force_end("interrupted")
                    self._last_uplink_mono = time.monotonic()
                    self._pending_stall_ms = round(stalled * 1000)
                    if result.event == "end" and result.utterance:
                        self._commit_utterance(result, b"", 0)
                    else:
                        self._pending_stall_ms = 0
                        self._pending_turn = 0
                        self._vad_start_at = 0.0
                        await self._drop_asr_stream()
                        self._asr_idle = True
                    continue
            # An utterance, ASR/LLM call or TTS stream is in progress.
            if self._active_turns > 0 or self._cancelling_turns:
                continue
            if getattr(self.vad, "in_speech", False):
                continue
            if self._tts_task and not self._tts_task.done():
                continue
            timeout = self.settings.idle_timeout_s
            if timeout > 0 and time.monotonic() - self._last_activity >= timeout:
                logger.info(
                    "conversation idle for %.1f s, ending session",
                    timeout,
                )
                await self.end_session("idle_timeout", silent=True)
                return

    async def end_session(
        self,
        reason: str,
        silent: bool,
        action: str = "end_session",
    ) -> None:
        """Tell the firmware to leave the conversation and stop the stream.

        中文说明：先 barge-in 停止播放，再下发 ``agent_command``（默认
        end_session，也可用于 show_weather 跳转）；随后延迟 5 秒关闭连接，让固
        件先结束会话并主动断开，否则它会误报“连接断开”并播错误提示。
        """
        if self._ending:
            return
        self._ending = True
        self._pending_action = None
        self._cancel_control()
        logger.info("end conversation: reason=%s action=%s silent=%s", reason, action, silent)

        await self.barge_in()
        try:
            await self.send_text(
                agent_command(action, reason=reason, silent=silent)
            )
        except Exception:
            logger.exception("failed to send %s command", action)

        # Do not close the socket immediately.  The firmware stops the session
        # and closes its side first; closing first would make it report a
        # "connection lost" event (and play the error prompt).
        self._close_task = asyncio.create_task(self._close_after(5.0))

    async def _close_after(self, delay: float) -> None:
        """Close the socket after a grace period unless the board closes first.

        中文说明：宽限期内固件若已主动断开（``_closed`` 为真）则不再重复关
        闭；关闭异常直接忽略，因为会话状态已标记结束。
        """
        await asyncio.sleep(delay)
        if self._closed:
            return
        self._closed = True
        try:
            await self.websocket.close()
        except Exception:
            pass

    async def on_text(self, text: str) -> None:
        """Dispatch one JSON control message coming from the board.

        中文说明：处理 hello、音频缓冲提交/清空确认、response.create、设备侧配
        置、打断与 turn.cancel、播放回执与心跳；无法解析或未知类型时静默忽略，
        避免旧固件的新消息打断会话。
        """
        import json

        try:
            root = json.loads(text)
        except json.JSONDecodeError:
            logger.warning("ignoring non-JSON text message")
            return
        msg_type = root.get("type")
        if msg_type == "device.command.result":
            # Control acknowledgements only wake the matching waiter; malformed
            # or mismatched messages never modify session state.
            if self.control_channel is not None and isinstance(root, dict):
                if self.control_channel.receive_result(root):
                    self.control_revision = self.control_channel.revision
                    self.control_muted = self.control_channel.muted
            return
        if msg_type == "hello":
            # 重复 hello：仅回显能力，不改动已有会话状态。
            await self.send_text(hello_response())
        elif msg_type in {"input_audio_buffer.commit", "input_audio_buffer.clear"}:
            # The PSRAM build uses cloud VAD and usually doesn't send these;
            # acknowledge them for the NOPSRAM variant.
            if msg_type.endswith("commit"):
                await self.send_text(
                    json.dumps({"type": "input_audio_buffer.committed"})
                )
        elif msg_type == "response.create":
            await self.send_text(json.dumps({"type": "response.created"}))
        elif msg_type == "agent.config":
            await self.apply_agent_config(root.get("config"))
        elif msg_type == "interrupt":
            # 固件按键或唤醒触发打断，与语音打断共用同一条 barge-in 路径。
            await self.barge_in()
        elif msg_type == "turn.cancel":
            # 精确取消指定回合，见 _handle_turn_cancel 的降级逻辑。
            await self._handle_turn_cancel(root.get("turn_id"))
        elif msg_type == "playback.report":
            # Device timing is useful for calibration; keep one compact line
            # per turn and never log the audio itself.
            turn_id = root.get("turn_id")
            try:
                turn = self._turns.get(int(turn_id)) if turn_id is not None else None
            except (TypeError, ValueError):
                turn = None
            if turn is not None:
                turn.playback_report_at = time.monotonic()
            logger.info(
                "playback report: session=%s turn=%s first_queue=%s first_play=%s "
                "first_play_valid=%s timing_origin=%s done=%s underruns=%s gap_ms=%s max_gap_ms=%s "
                "drops=%s low=%s resume=%s",
                self.session_key[:8],
                turn_id,
                root.get("first_queue_ms"),
                root.get("first_play_ms"),
                root.get("first_play_valid"),
                root.get("timing_origin"),
                root.get("playback_done_ms"),
                root.get("underruns"),
                root.get("gap_ms"),
                root.get("max_gap_ms"),
                root.get("drops"),
                root.get("low_water"),
                root.get("resume_water"),
            )
        elif msg_type == "ping":
            await self.send_text(json.dumps({"type": "pong"}))

    async def apply_agent_config(self, config) -> None:
        """Apply the sound/persona settings sent by the device at wake-up.

        With multi-device support these values are stored as *that device's*
        overrides, so saving on one board's web page does not change other
        devices.  Legacy anonymous connections keep updating global settings.

        ``system_prompt`` is retired: old firmware may still send it, but the
        server ignores it, keeps the selected stage, and reports the field as
        not applied instead of silently accepting it.

        中文说明：有设备身份时只写 ``BOARD_CONFIG_FIELDS`` 允许的字段；没有身份
        的旧连接才写全局运行期设置，且不允许改 ``stage_id``（角色模板仅限管理
        端）。写入后刷新运行时缓存、同步系统提示词，并回报 applied / ignored。
        """
        if not isinstance(config, dict):
            logger.warning("ignoring agent.config without an object")
            return

        ignored = [key for key in LEGACY_BOARD_FIELDS if key in config]
        devices = self.pipeline.devices
        if devices is not None and self.device is not None:
            payload = {
                key: config[key]
                for key in BOARD_CONFIG_FIELDS
                if key in config
            }
            if not payload:
                logger.warning("agent.config contained no device fields")
                await self._report_agent_config([], ignored)
                return
            try:
                self.device = devices.update_config(
                    int(self.device["id"]),
                    payload,
                    base=self.pipeline.settings,
                )
            except (DeviceError, RuntimeSettingsError, OSError):
                logger.exception("invalid agent.config from device")
                return
            updated = self.refresh_settings()
            voice = updated.nls_tts_voice
            rate = updated.nls_tts_speed
            volume = updated.nls_tts_volume
            thinking = updated.llm_thinking
            model = updated.llm_model
        else:
            runtime = self.pipeline.runtime
            if runtime is None:
                logger.warning("agent.config received but runtime store is disabled")
                return
            payload = {
                key: config[key] for key in BOARD_CONFIG_FIELDS if key in config
            }
            if "stage_id" in payload:
                # No device identity: the global role is admin-only.
                payload.pop("stage_id")
                ignored = sorted(set(ignored) | {"stage_id"})
            if not payload:
                await self._report_agent_config([], ignored)
                return
            try:
                updated_config = runtime.update(
                    self.pipeline.settings,
                    payload,
                    defaults=self.pipeline.runtime_defaults,
                )
            except (RuntimeSettingsError, OSError):
                logger.exception("invalid agent.config from device")
                return
            self.settings = self.pipeline.settings
            voice = updated_config["voice"]
            rate = updated_config["speech_rate"]
            volume = updated_config["volume"]
            thinking = updated_config["thinking"]
            model = updated_config["llm_model"]

        self.pipeline.refresh_runtime()
        if self.history:
            self.history[0]["content"] = self.settings.system_prompt
        if ignored:
            logger.warning(
                "agent.config ignored retired fields: %s", ", ".join(sorted(ignored))
            )
        logger.info(
            "device agent config applied: stage=%s(%s) voice=%s rate=%s volume=%s thinking=%s model=%s",
            get_stage(self.settings.stage_id).name,
            self.settings.stage_id,
            voice,
            rate,
            volume,
            thinking,
            model,
        )
        await self._report_agent_config(sorted(payload), ignored)

    async def _report_agent_config(
        self, applied: list[str], ignored: list[str]
    ) -> None:
        """Acknowledge which config fields were applied or ignored.

        中文说明：下发 ``agent.config.applied``，附带当前角色模板与提示词策略版
        本，便于设备端刷新并提示未生效的字段。
        """
        try:
            await self.send_text(
                json.dumps(
                    {
                        "type": "agent.config.applied",
                        "applied": applied,
                        "ignored": ignored,
                        "stage_id": self.settings.stage_id,
                        "policy_version": PROMPT_POLICY_VERSION,
                    },
                    ensure_ascii=False,
                )
            )
        except Exception:
            logger.exception("failed to report agent.config result")

    async def _prepare_asr(self) -> None:
        """Preheat ASR credentials so the first stream open does not stall.

        中文说明：只记录失败的类型名；后续 ``transcribe`` 会按需重新取令牌，
        因此预热失败不影响识别能力。
        """
        try:
            await self.pipeline.asr.prepare()
        except Exception as exc:
            # transcribe() obtains the token normally if preheating failed.
            logger.warning("ASR preparation skipped: %s", type(exc).__name__)

    def _prewarm_next_asr(self) -> None:
        """Refresh the ASR token after playback; never feed residual audio.

        中文说明：播放结束即提前续期令牌；若上一次预热任务尚未结束则直接复用，
        不重复发请求。
        """
        if self._ending or self._closed or not hasattr(self.pipeline.asr, "prepare"):
            return
        if self._prepare_task is None or self._prepare_task.done():
            self._prepare_task = asyncio.create_task(self._prepare_asr())

    def _record(self, role: str, text: str) -> None:
        """Keep SQLite commits off the audio loop. Preserve per-session ordering.

        中文说明：写库放到线程里执行，并用上一个写任务串行化，保证同一会话的
        消息按顺序落库，也不会阻塞音频事件循环。
        """
        if role == "assistant" and text:
            self._last_reply_text = str(text)
        store, row = self.pipeline.store, self._session_row
        if store is None or row is None:
            return
        previous = self._store_task

        async def write() -> None:
            if previous:
                await previous
            try:
                await asyncio.to_thread(store.add_message, row, role, text)
            except Exception:
                logger.exception("failed to record %s message", role)

        self._store_task = asyncio.create_task(write())

    async def on_audio(self, data: bytes) -> None:
        """Consume one binary uplink packet and drive VAD/ASR for it.

        中文说明：一个二进制包可能含多帧：先解包，再逐帧过输入闸门、配置锁定、
        VAD 状态机与流式 ASR。收到 ``end`` 事件时立即提交回合并丢弃同包剩余
        帧，避免把下一句的音频算进本回合。
        """
        from ..core import protocol

        if self._ending:
            return

        try:
            frames = protocol.unpack_frames(data)
        except protocol.ProtocolError as exc:
            self._uplink_bad_frames += 1
            logger.warning("bad audio frame: %s", exc)
            return

        expected = self.settings.sample_rate * self.settings.frame_ms // 1000 * 2

        for index, frame in enumerate(frames):
            if self._ending:
                return
            # One frame per 20 ms, exactly 640 B, CRC over the payload. A
            # truncated or composite frame would otherwise skew the time base
            # used by the VAD and the ASR.
            bad = len(frame.payload) != expected
            if frame.flags & protocol.FLAG_CRC and not bad:
                bad = protocol.crc8(frame.payload) != frame.crc
                if bad:
                    self._uplink_bad_crc += 1
            if bad:
                self._uplink_bad_frames += 1
                if self._uplink_strict:
                    logger.warning(
                        "dropping malformed uplink frame: len=%d expected=%d crc_ok=%s",
                        len(frame.payload),
                        expected,
                        not bool(frame.flags & protocol.FLAG_CRC)
                        or protocol.crc8(frame.payload) == frame.crc,
                    )
                    continue
            if not self._input_gate_open:
                # The previous turn was committed.  A half-duplex board can
                # still upload residual frames until it receives request_text,
                # so drop them instead of letting them open a second turn.
                self._isolated_frames += 1
                owner = self._turns.get(self._gate_owner_turn)
                if owner is not None:
                    owner.isolated_frames += 1
                continue

            if self._uplink_at == 0.0:
                # Lock this listening turn's configuration.  Global admin
                # changes take effect here, not mid-utterance.
                self.refresh_settings()
                self._ensure_vad()
                self._uplink_at = time.monotonic()
                self._vad_start_at = 0.0
                self._asr_open_started = 0.0
                self._asr_ready_at = 0.0
                self._uplink_bad_base = self._uplink_bad_frames
                self._uplink_bad_crc_base = self._uplink_bad_crc
                self._uplink_ts_base = self._uplink_ts_bad
            else:
                self._ensure_vad()
            # 逐帧统计上行序号缺口，供丢帧诊断与 VOICE_TRACE 使用。
            self._count_uplink_timestamp(frame.timestamp, frame.sequence)
            self._count_uplink(frame.sequence)
            self._last_uplink_mono = time.monotonic()
            if (
                self._asr_stream is None
                and getattr(self.pipeline.asr, "new_stream", None) is not None
            ):
                await self._open_asr_stream()
                self._asr_idle = False

            # VAD 事件分派：start 建流并回灌预卷，end 提交回合并返回，reject 释放流。
            was_speaking = self.vad.in_speech
            result = self.vad.process(frame.payload, sequence=frame.sequence)
            fed_pre_roll = False
            if result.event == "start":
                self._vad_start_at = time.monotonic()
                # Unconfirmed candidate: do not refresh idle activity or emit
                # agent.activity before the utterance is actually committed.
                if self.supports_turn:
                    self._turn += 1
                    self._pending_turn = self._turn
                    asyncio.create_task(
                        self._send_state(self._pending_turn, "speech_started")
                    )
                if hasattr(self.pipeline.asr, "prepare") and (
                    self._prepare_task is None or self._prepare_task.done()
                ):
                    self._prepare_task = asyncio.create_task(self._prepare_asr())
                await self.barge_in()
                if self._asr_stream is not None and not getattr(
                    self._asr_stream, "healthy", True
                ):
                    # A noise-only period may have completed the NLS task.
                    # Replace it before feeding this real utterance.
                    await self._drop_asr_stream()
                if self._asr_stream is not None:
                    self._asr_stream.reset()
                if self._asr_stream is None:
                    await self._open_asr_stream()
                    self._asr_idle = False
                    if self._asr_stream is not None:
                        # Include the VAD pre-roll so the first syllable is not lost.
                        self._asr_stream.feed(self.vad.audio())
                        fed_pre_roll = True
            elif result.event == "end" and result.utterance:
                self.touch()
                self._commit_utterance(
                    result, frame.payload, len(frames) - index - 1
                )
                return
            elif result.event == "reject":
                self._pending_turn = 0
                self._vad_start_at = 0.0
                await self._drop_asr_stream()
                self._asr_idle = True
                logger.info(
                    "vad rejected candidate: reason=%s voiced_ms=%d silence_ms=%d",
                    result.reason,
                    result.voiced_ms,
                    result.silence_ms,
                )
                fed_pre_roll = True
            else:
                if was_speaking and not self.vad.in_speech and result.event is None:
                    # The VAD discarded a too-short/noise utterance without an
                    # end event; release its stream instead of feeding forever.
                    self._pending_turn = 0
                    self._vad_start_at = 0.0
                    await self._drop_asr_stream()
                    self._asr_idle = True

            if result.event not in {"end", "reject"} and self._asr_stream is not None and not fed_pre_roll:
                self._asr_stream.feed(frame.payload)

    def _count_uplink(self, sequence: int) -> None:
        """Track forward gaps in the uplink sequence for diagnostics.

        中文说明：16 bit 序号回绕后仍可算差；只有 1~50 帧的正向缺口计为丢帧，
        更大的跳变更可能是设备序号复位，而不是真的丢了上千帧。
        """
        if self._last_uplink_seq is not None:
            expected = (self._last_uplink_seq + 1) & 0xFFFF
            if sequence != expected:
                gap = (sequence - expected) & 0xFFFF
                # A small forward gap is a lost frame.  A large jump is more
                # likely a device sequence reset than thousands of losses.
                if 0 < gap <= 50:
                    self._uplink_missing += gap
        self._last_uplink_seq = sequence

    def _count_uplink_timestamp(self, timestamp: int, sequence: int) -> None:
        """Compare capture timestamps with the expected 20 ms frame spacing.

        中文说明：序号在发送前丢帧时可能仍然连续，而采音时间戳会露出空档。
        只对同一次收音内的小范围序号变化做校验，并处理 32 位毫秒回绕；异常
        只计数，不丢弃音频，避免设备时钟抖动造成误伤。
        """
        if self._last_uplink_ts and self._last_uplink_seq is not None:
            frames = (sequence - self._last_uplink_seq) & 0xFFFF
            if 0 < frames <= 50:
                expected = frames * self.settings.frame_ms
                actual = (timestamp - self._last_uplink_ts) & 0xFFFFFFFF
                # Allow scheduling jitter and a skipped DMA read; a real gap
                # is usually at least one 20 ms frame away from the expectation.
                if abs(actual - expected) > max(40, expected // 2):
                    self._uplink_ts_bad += 1
        self._last_uplink_ts = timestamp

    def _commit_utterance(
        self,
        result: VADResult,
        last_frame: bytes,
        remaining_frames: int,
    ) -> None:
        """Atomically turn the acoustic endpoint into a new turn.

        中文说明：优先复用 start 事件分配的待定回合号；把 ASR 流、端点统计与各
        阶段时间戳一次性交给回合对象，再转成后台任务处理，并立刻关闭输入闸门
        以隔离固件残留帧。
        """
        if self._pending_turn:
            turn_id = self._pending_turn
            self._pending_turn = 0
        else:
            self._turn += 1
            turn_id = self._turn
        self._turn = max(self._turn, turn_id)
        stream, start = self._asr_stream, self._asr_start
        self._asr_stream = self._asr_start = None
        if stream is not None:
            stream.feed(last_frame)

        turn = TurnState(
            id=turn_id,
            owner_key=self.session_key,
            committed_at=time.monotonic(),
            speech_started_at=self._vad_start_at,
            uplink_at=self._uplink_at or self._vad_start_at,
            pcm=result.utterance or b"",
            silence_ms=result.silence_ms,
            reason=result.reason,
            forced=result.forced,
            voiced_ms=result.voiced_ms,
            noise_floor_dbfs=result.noise_floor_dbfs,
            speech_rms_dbfs=result.speech_rms_dbfs,
            clip_ratio=result.clip_ratio,
            isolated_frames=remaining_frames,
            vad_provider=str(getattr(self.vad, "actual_provider", type(self.vad).__name__)),
            vad_degraded=str(getattr(self.vad, "degraded_reason", "") or ""),
            last_voice_seq=result.last_voice_seq,
            uplink_missing=self._uplink_missing,
            uplink_bad_frames=self._uplink_bad_frames - self._uplink_bad_base,
            uplink_bad_crc=self._uplink_bad_crc - self._uplink_bad_crc_base,
            uplink_ts_bad=self._uplink_ts_bad - self._uplink_ts_base,
            stall_ms=self._pending_stall_ms,
            asr_stream=stream,
            asr_start=start,
            asr_open_started=self._asr_open_started,
            asr_ready_at=self._asr_ready_at,
            input_gate_closed=True,
        )
        self._pending_stall_ms = 0
        if self.supports_turn:
            asyncio.create_task(self._send_state(turn.id, "finalizing"))
        self._turns[turn.id] = turn
        self._input_gate_open = False
        self._gate_owner_turn = turn.id
        self._isolated_frames += remaining_frames
        self._uplink_at = 0.0
        self._vad_start_at = 0.0

        task = asyncio.create_task(
            self.process_utterance(
                turn.pcm,
                turn.silence_ms,
                stream,
                start,
                turn=turn,
            )
        )
        turn.process_task = task
        self._process_task = task

        def finished(done: asyncio.Task, turn_id: int = turn.id) -> None:
            current = self._turns.get(turn_id)
            if current is not None and current.process_task is done:
                current.process_task = None

        task.add_done_callback(finished)
        logger.info(
            "turn committed: turn=%d voiced_ms=%d silence_ms=%d reason=%s "
            "forced=%s isolated_frames=%d",
            turn.id,
            turn.voiced_ms,
            turn.silence_ms,
            turn.reason,
            turn.forced,
            remaining_frames,
        )

    async def _open_asr_stream(self) -> None:
        """Create and warm one streaming ASR session for the coming utterance.

        中文说明：先丢弃旧流；工厂不可用、创建失败或返回空时静默退化为一次性
        识别。若流支持 ``on_partial`` 则挂上回调，把中间识别结果交给 VAD 作文本
        佐证，同时记录开流时刻供 VOICE_TRACE 统计。
        """
        await self._drop_asr_stream()
        factory = getattr(self.pipeline.asr, "new_stream", None)
        if factory is None:
            return
        try:
            stream = factory(self.settings)
        except Exception:
            logger.exception("failed to create streaming ASR")
            return
        if stream is None:
            return
        if hasattr(stream, "on_partial"):
            # Late results from a committed or cancelled stream must not
            # change the endpoint of the next listening turn.
            def on_partial(text: str, sentence_end: bool) -> None:
                if self._asr_stream is stream:
                    self.vad.note_text(text, sentence_end)

            stream.on_partial = on_partial
        self._asr_stream = stream
        self._asr_open_started = time.monotonic()
        self._asr_ready_at = 0.0
        self._asr_start = asyncio.create_task(self._warm_asr(stream))

    async def _drop_asr_stream(self) -> None:
        """Release the current ASR stream without blocking the audio path.

        中文说明：只取消启动任务，关闭握手交给后台执行，不阻塞音频路径；下一
        轮聆听可以立刻打开新流。
        """
        stream, start = self._asr_stream, self._asr_start
        self._asr_stream = self._asr_start = None
        if start is not None and not start.done():
            start.cancel()
        if stream is not None:
            # Do not await the NLS close handshake on the audio path; the next
            # listening turn must be free to open immediately.
            closer = getattr(stream, "close", None)
            if closer is not None:
                self._schedule_background(closer())

    async def _warm_asr(self, stream) -> None:
        """Start the stream and record when it became ready for timing.

        中文说明：无论启动成功、失败还是被取消，都在 finally 记录就绪时间，供
        VOICE_TRACE 计算开流耗时。
        """
        try:
            await stream.start()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning("streaming ASR start failed", exc_info=True)
        finally:
            if self._asr_stream is stream:
                self._asr_ready_at = time.monotonic()

    async def process_utterance(
        self,
        pcm: bytes,
        silence_ms: int = 0,
        asr_stream=None,
        asr_start=None,
        turn: TurnState | None = None,
    ) -> None:
        """Run ASR -> safety -> LLM/tools -> TTS for one committed turn.

        中文说明：单个语音回合的主流程——识别、脱敏、意图判定、历史维护、安全
        评估与工具直连、模型生成（流式或一次性）、回答审计，最后按需合成音频
        下发。所有分支都必须走到 finally 里的任务清理与闸门恢复。
        """
        if turn is None:
            self._turn += 1
            turn = TurnState(
                id=self._turn,
                owner_key=self.session_key,
                committed_at=time.monotonic(),
                speech_started_at=self._vad_start_at,
                uplink_at=self._uplink_at or self._vad_start_at,
                pcm=pcm,
                silence_ms=silence_ms,
            )
            self._turns[turn.id] = turn
        else:
            self._turn = max(self._turn, turn.id)
            if not turn.owner_key:
                turn.owner_key = self.session_key
            self._turns.setdefault(turn.id, turn)
        turn.asr_stream = asr_stream
        turn.asr_start = asr_start

        settings = self.refresh_settings()
        self._log_role(settings)
        # 每个回合独立 TTS 会话；可提前建立 WebSocket，把握手隐藏在识别与生成期间。
        tts = self.pipeline.tts
        factory = getattr(tts, "new_session", None)
        tts_session = factory(settings) if factory is not None else tts
        voice = VoiceStream(tts_session, settings)
        warm = None
        if tts_session is not tts and hasattr(tts_session, "open"):
            # Overlap the TTS WebSocket handshake with ASR and the model call.
            warm = asyncio.create_task(self._warm_tts(turn, tts_session))
        # 活跃回合计数，空闲看门狗据此跳过空闲判定。
        self._active_turns += 1
        self._processing = True
        try:
            if turn.cancelled:
                return
            try:
                transcript = await self._recognize(pcm, settings, turn)
            except Exception:
                logger.exception("ASR failed")
                await self._speak_fallback(
                    voice, "抱歉，我没听清，请再说一遍。", silence_ms, turn
                )
                return

            if not transcript:
                logger.info("ASR returned empty text")
                # 识别为空（噪声或过短）时用固定话术提示重说，而不是让用户面对静默。
                await self._speak_fallback(
                    voice, "抱歉，我没听清，请再说一遍。", silence_ms, turn
                )
                return
            if turn.cancelled:
                return

            now_mono = time.monotonic()
            turn.asr_at = now_mono
            turn.tool_deadline_at = now_mono + TOOL_BUDGET_S
            turn.deadline_at = now_mono + TURN_ANSWER_BUDGET_S
            turn.stage_id = settings.stage_id
            turn.policy_version = PROMPT_POLICY_VERSION
            turn.user_text = transcript
            # Personal identifiers are removed before subtitles, storage,
            # history and tool arguments; the risk decision still sees the raw
            # transcript so it can recognise a leaked code or phone number.
            text = redact_text(transcript)
            turn.pending_user_text = text
            self._sync_profile(settings, turn)
            turn.profile_id = self._profile_id
            assessment = assess_utterance(
                transcript,
                self._recent_user_texts(2),
                self.risk,
            )
            turn.risk_level = assessment.level
            turn.risk_category = assessment.category
            turn.risk_reason = assessment.reason
            logger.info(
                "user: %s role=%s(%s) risk=%s/%s",
                redact_for_log(text, 200),
                get_stage(settings.stage_id).name,
                settings.stage_id,
                assessment.level,
                assessment.category,
            )
            await self.send_text(
                request_text(text, turn_id=self._turn_extra(turn.id))
            )
            if not self._turn_is_current(turn):
                return
            if self.supports_turn:
                await self._send_state(turn.id, "thinking")

            # Pick up role changes from the admin page without reconnecting.
            if self.history:
                self.history[0]["content"] = settings.system_prompt

            # 1. Protected replies (S3 / S2 / canned S1) ALWAYS preempt voice
            #    exit, legacy page switches, device commands and tools.
            if assessment.level != "S0":
                self._pending_action = None
            if assessment.canned:
                # A risk response invalidates any pending confirmation, even
                # when the protected reply does not switch the user.
                self._pending_action = None
                self._dialogue_mode.reset()
                if assessment.category == CATEGORY_PERSON_SWITCH:
                    # Start a fresh user session BEFORE recording this utterance.
                    # Do not keep the switch sentence in the new user's LLM history.
                    self._cancel_previous_owner(turn)
                    self._begin_new_user()
                    turn.owner_key = self.session_key
                    turn.pending_user_text = ""
                self._record("user", text)
                turn.route_kind = "safety"
                turn.route_reason = assessment.category
                await self._answer_reviewed(
                    voice, turn, settings, assessment, silence_ms
                )
                return

            self._record("user", text)

            # 2. Only normal S0 turns enter exit / page / device / tool routing.
            if assessment.level == "S0" and assessment.allow_tools:
                intent = detect_intent(text)
                interrupted = turn.forced or turn.reason in {"interrupted", "max_duration"} or turn.stall_ms > 0
                if interrupted:
                    self._pending_action = None
                    turn.route_kind = "control"
                    turn.route_reason = "interrupted_command"
                    await self._reply_control_text(
                        voice, turn, "刚才的话可能没收完整，请重新说一次。", silence_ms
                    )
                    return
                guard_reply = mixed_guard_reply(text)
                if guard_reply:
                    self._pending_action = None
                    turn.route_kind, turn.route_reason = "clarify", "mixed_control_guard"
                    await self._finish_checked_reply(
                        voice, turn, settings, assessment, transcript, guard_reply, silence_ms,
                    )
                    return
                if intent == INTENT_END:
                    turn.route_kind = "exit"
                    turn.route_reason = "user_end"
                    logger.info("voice command: end conversation")
                    await self.end_session("user_end", silent=False)
                    return
                if intent == INTENT_SHOW_DISPLAY and not self.supports_control:
                    turn.route_kind = "show_display"
                    turn.route_reason = "legacy_show_display"
                    logger.info("voice command: show weather/clock page")
                    await self.end_session(
                        "user_show_display",
                        silent=True,
                        action="show_weather",
                    )
                    return

                if indirect_change(text) and re.search(
                    r"清空|清除|删除|删掉|忘记我的错题|保存故事|保存存档|记一下|记住我|记下来|添加待办|取消待办|完成学习计划", text
                ):
                    self._pending_action = None
                    turn.route_kind, turn.route_reason = "personal", "personal_not_requested"
                    await self._finish_checked_reply(
                        voice, turn, settings, assessment, transcript,
                        "没有修改你的记录。", silence_ms,
                    )
                    return

                tools_obj = self.pipeline.tools if settings.tools_enabled else None
                tool_specs_preview = tools_obj.specs(settings=settings) if tools_obj is not None else []
                available_preview = {spec["function"]["name"] for spec in tool_specs_preview}
                routing_ctx = self._active_routing_context(tools_obj)
                mode_state = self._dialogue_mode
                if settings.dialogue_modes_enabled:
                    if mode_state.transitions == 0:
                        mode_state.max_sentences = int(
                            getattr(settings, "dialogue_max_sentences", 3) or 3
                        )
                        mode_state.correction_timing = getattr(
                            settings, "dialogue_correction_timing", "immediate"
                        )
                    allowed_modes = tuple(
                        getattr(settings, "dialogue_allowed_modes", ())
                        or ("auto",)
                    )
                    if mode_state.mode not in allowed_modes:
                        mode_state.mode = "auto"
                    english_active = isinstance(routing_ctx.get("english"), dict)
                    english_control_phrase = english_active and any(
                        cue in text
                        for cue in (
                            "先聊完再纠错",
                            "先别纠正我",
                            "说完再纠错",
                            "现在纠正我",
                            "边聊边纠错",
                        )
                    )
                    mode_turn = (
                        None
                        if english_control_phrase
                        else interpret_mode_turn(
                            text,
                            mode_state,
                            quiz_active=bool(
                                isinstance(routing_ctx.get("quiz"), dict)
                                and routing_ctx["quiz"].get("active")
                            ),
                            english_active=english_active,
                        )
                    )
                    if mode_turn is not None and mode_turn.action in {"set", "clear"}:
                        self._pending_action = None
                        if (
                            mode_turn.action == "set"
                            and mode_turn.mode != "auto"
                            and mode_turn.mode not in allowed_modes
                        ):
                            reply = "当前没有开放这种对话方式，我先按平常方式陪你聊。"
                        else:
                            for key, value in (mode_turn.changes or {}).items():
                                if hasattr(mode_state, key):
                                    setattr(mode_state, key, value)
                            if mode_turn.max_sentences:
                                mode_state.max_sentences = int(mode_turn.max_sentences)
                            if mode_turn.correction_timing:
                                mode_state.correction_timing = (
                                    mode_turn.correction_timing
                                )
                            mode_state.transitions += 1
                            reply = mode_turn.ack or "好，我记下这次的交流方式了。"
                        turn.route_kind = "clarify"
                        turn.route_reason = "dialogue_mode"
                        turn.context_source = "dialogue_mode"
                        await self._finish_checked_reply(
                            voice,
                            turn,
                            settings,
                            assessment,
                            transcript,
                            reply,
                            silence_ms,
                        )
                        return
                    if mode_turn is not None and mode_turn.action == "advice_request":
                        turn.dialogue_advice = True
                else:
                    mode_state.reset()
                pending = self._pending_action
                if pending and pending.tool_name == "clear_profile_scope":
                    self._pending_action = None
                    kind = classify_pending_input(text)
                    if re.fullmatch(r"(?:确定|确认)(?:删除|清空|清除)[。！!]*", text.strip()):
                        kind = "confirm"
                    elif kind == "confirm":
                        # Quiz confirmations such as “开始吧” never authorize deletion.
                        kind = "deny"
                    if kind in {"confirm", "deny"}:
                        turn.route_kind = "personal"
                        turn.route_reason = "profile_clear_cancelled"
                        reply = "已取消，没有清除记录。"
                        scope = pending.intent
                        if kind == "confirm":
                            reply = "确认已失效或没有权限，没有清除记录。"
                            if (pending.valid(owner_key=self.session_key, current_version=self._binding_id or 0,
                                              now=self._context_now())
                                    and self._profile_id == pending.arguments.get("profile_id")
                                    and scope in {"learning", "preferences"}
                                    and self._can_use_personal_scope(settings, scope)):
                                store = self._profile_store()
                                try:
                                    if scope == "learning":
                                        count = store.clear_attempts(self._profile_id)
                                        reply = f"已清除学习记录和错题，共{count}条。"
                                    else:
                                        store.clear_preferences(self._profile_id)
                                        reply = "已清除全部偏好。"
                                    self._clear_profile_context(settings)
                                    turn.route_reason = "profile_cleared"
                                    reply += "历史聊天和诊断记录单独保留。"
                                except Exception:
                                    logger.exception("profile clear failed")
                                    reply = "清除失败，请稍后再试。"
                        await self._finish_checked_reply(voice, turn, settings, assessment, transcript, reply, silence_ms)
                        return
                pending_override: RouteDecision | None = None
                if self._pending_action is not None:
                    pending = self._pending_action
                    pending_kind = classify_pending_input(text)
                    snapshot = None
                    peek = getattr(tools_obj, "peek_quiz", None) if tools_obj is not None else None
                    if peek is not None:
                        try:
                            snapshot = peek(self.session_key)
                        except Exception:
                            snapshot = None
                    current_version = (
                        int(snapshot.get("version") or 0)
                        if isinstance(snapshot, dict)
                        else -1
                    )
                    action_valid = pending.valid(
                        owner_key=self.session_key,
                        current_version=current_version,
                        now=self._context_now(),
                    )
                    if pending_kind == "confirm":
                        # Consume synchronously before any await; a repeated
                        # "好" or a late second turn can never run it twice.
                        self._pending_action = None
                        if action_valid:
                            pending_override = RouteDecision(
                                kind="direct",
                                reason="pending_confirmed",
                                tool_name=pending.tool_name,
                                arguments=dict(pending.arguments),
                                candidate_tools=(pending.tool_name,),
                                context_source="pending",
                            )
                        else:
                            turn.route_kind = "clarify"
                            turn.route_reason = "pending_invalid"
                            turn.context_source = "pending"
                            await self._finish_checked_reply(
                                voice,
                                turn,
                                settings,
                                assessment,
                                transcript,
                                "刚才的确认已经失效了，请重新说一次。",
                                silence_ms,
                            )
                            return
                    elif pending_kind == "deny":
                        self._pending_action = None
                        reply = (
                            "好，那先不改动，继续现在的练习。"
                            if isinstance(snapshot, dict) and snapshot.get("active")
                            else "好，那先不开始，刚才的确认已取消。"
                        )
                        turn.route_kind = "clarify"
                        turn.route_reason = "pending_cancelled"
                        turn.context_source = "pending"
                        await self._finish_checked_reply(
                            voice,
                            turn,
                            settings,
                            assessment,
                            transcript,
                            reply,
                            silence_ms,
                        )
                        return
                    elif pending_kind == "correction":
                        new_topic = parse_quiz_topic_correction(text)
                        if (
                            action_valid
                            and pending.tool_name == "math_quiz"
                            and new_topic
                            and isinstance(pending.arguments, dict)
                        ):
                            args = dict(pending.arguments)
                            args["topic"] = new_topic
                            label = {
                                "add": "加法",
                                "sub": "减法",
                                "mul": "乘法",
                                "div": "除法",
                                "mixed": "混合",
                            }.get(new_topic, new_topic)
                            prompt = (
                                f"好，那是重新开始{label}练习，会清掉当前成绩，"
                                "要现在开始吗？"
                            )
                            self._pending_action = create_pending_action(
                                pending.tool_name,
                                pending.intent,
                                args,
                                owner_key=self.session_key,
                                expected_version=current_version,
                                prompt=prompt,
                                ttl_s=PENDING_ACTION_TTL_S,
                                now=self._context_now(),
                            )
                            turn.route_kind = "clarify"
                            turn.route_reason = "pending_corrected"
                            turn.context_source = "pending"
                            await self._finish_checked_reply(
                                voice,
                                turn,
                                settings,
                                assessment,
                                transcript,
                                prompt,
                                silence_ms,
                            )
                            return
                        self._pending_action = None
                        turn.route_kind = "clarify"
                        turn.route_reason = "pending_invalid"
                        turn.context_source = "pending"
                        await self._finish_checked_reply(
                            voice,
                            turn,
                            settings,
                            assessment,
                            transcript,
                            "刚才的确认已经失效了，请重新说一次。",
                            silence_ms,
                        )
                        return
                    else:
                        # Any unrelated new task invalidates the old prompt.
                        self._pending_action = None
                if pending_override is None:
                    try:
                        if await self._handle_enrichment_request(
                            voice,
                            turn,
                            settings,
                            assessment,
                            transcript,
                            text,
                            silence_ms,
                        ):
                            return
                        if await self._handle_personal_request(
                            voice,
                            turn,
                            settings,
                            assessment,
                            transcript,
                            text,
                            silence_ms,
                        ):
                            return
                    except Exception:
                        logger.warning(
                            "personal request handling failed; continuing normal route",
                            exc_info=True,
                        )
                if self._pending_action is None and pending_override is None:
                    quiz_ctx = routing_ctx.get("quiz")
                    if (
                        isinstance(quiz_ctx, dict)
                        and quiz_ctx.get("active")
                        and classify_pending_input(text) == "confirm"
                    ):
                        # A bare "好" after the confirmation expired/was
                        # invalidated must not let the model re-interpret old
                        # prompt text in history as authority to restart.
                        reply = "现在没有需要确认的操作，刚才的口算还在继续。"
                        turn.route_kind = "clarify"
                        turn.route_reason = "confirm_without_pending"
                        turn.context_source = "pending"
                        await self._finish_checked_reply(
                            voice,
                            turn,
                            settings,
                            assessment,
                            transcript,
                            reply,
                            silence_ms,
                        )
                        return
                    mixed = split_control_content(text)
                    if mixed is not None:
                        await self._handle_mixed_turn(
                            voice,
                            turn,
                            settings,
                            text,
                            mixed,
                            silence_ms,
                            tools=tools_obj,
                            available=available_preview,
                            assessment=assessment,
                            transcript=transcript,
                        )
                        return
                # If a quiz is active or a clear calc/weather task exists, check
                # it before target-less control phrases like "再加四".
                if pending_override is not None:
                    route_decision = pending_override
                else:
                    route_decision = (
                        decide_route(
                            text,
                            available=available_preview,
                            now=tools_obj.now(settings) if hasattr(tools_obj, "now") else None,
                            context=routing_ctx,
                            query_plan_enabled=settings.query_plan_enabled,
                        )
                        if tools_obj is not None and settings.tool_routing
                        else RouteDecision(kind="chat", reason="tools_off")
                    )

                control_decision = detect_device_intent(
                    text,
                    last_target=self._last_control_target,
                    last_target_at=self._last_control_at,
                    now=self._context_now(),
                )
                # Prioritize explicit quiz/calc/weather context routes over
                # inherited/bare control guesses using the shared arbiter.
                winner_branch, winner_reason = select_turn_decision(
                    route_decision, control_decision
                )
                if winner_branch == "control":
                    turn.route_kind = "control"
                    turn.route_reason = winner_reason
                    await self._handle_control_turn(
                        voice,
                        turn,
                        settings,
                        text,
                        control_decision,
                        silence_ms,
                    )
                    return
            else:
                tools_obj = None
                routing_ctx = {}
                route_decision = RouteDecision(kind="safety_chat", reason=assessment.category)

            # Use a single committed snapshot + this turn's user text (never
            # mutate self.history before the turn completes).
            base_history = [*self.history[1:], {"role": "user", "content": text}]

            tools = self.pipeline.tools if settings.tools_enabled else None
            tool_specs = tools.specs(settings=settings) if tools is not None else []
            if not assessment.allow_tools:
                tool_specs = []
            allowed_tool_names = {spec["function"]["name"] for spec in tool_specs}

            # Recompute route if tools were filtered (e.g. non-S0 already returned empty).
            if tool_specs and settings.tool_routing and tools is not None:
                if assessment.level == "S0":
                    # route_decision already computed above for S0.
                    pass
                else:
                    route_decision = RouteDecision(kind="chat", reason="safety_no_tools")
            elif assessment.level == "S0":
                route_decision = RouteDecision(kind="chat", reason="tools_off")

            turn.route_kind = route_decision.kind
            turn.route_reason = route_decision.reason
            turn.context_source = route_decision.context_source

            # The catalog shown to the model and the runner allow-list must be
            # the same set.  A routed candidate list narrows both; creative
            # stories deliberately receive no tools at all.
            if (route_decision.candidate_tools or route_decision.query_plan is not None) and tool_specs:
                candidates = set(route_decision.candidate_tools)
                tool_specs = [
                    spec
                    for spec in tool_specs
                    if spec["function"]["name"] in candidates
                ]
            if route_decision.reason in {"creative_story", "quiz_active_unmatched", "activity_not_requested"}:
                tool_specs = []
            allowed_tool_names = {
                spec["function"]["name"] for spec in tool_specs
            }

            # Handle direct clarification from the router (e.g. ambiguous "一百二",
            # or quiz topic switch confirmation).
            if route_decision.kind in {"clarify", "blocked"} and route_decision.reply:
                reply = route_decision.reply
                self._stage_confirmation(route_decision, tools)
                await self._finish_checked_reply(
                    voice,
                    turn,
                    settings,
                    assessment,
                    transcript,
                    reply,
                    silence_ms,
                )
                return

            # Any ordinary turn that reaches here replaces the previous
            # short-lived follow-up summary unless a verified result below
            # explicitly stages a new one.  Unrelated small talk must not
            # leave an old weather/calc item available for a later "那……呢".
            if turn.pending_context_updates is None:
                turn.pending_context_updates = {
                    "clear_weather": True,
                    "clear_calc": True,
                    "clear_control": True,
                }
            direct_note: str | None = None
            direct_seen = False
            if (
                route_decision.query_plan is not None
                and tools is not None
                and assessment.allow_tools
            ):
                plan = route_decision.query_plan
                if plan.calls:
                    if self.supports_turn:
                        await self._send_state(turn.id, "tool")
                    await self.ping_activity()
                plan_results = await self._execute_query_plan(
                    turn,
                    tools,
                    plan,
                    assessment=assessment,
                    transcript=transcript,
                    settings=settings,
                    allowed_names=allowed_tool_names,
                )
                if not self._turn_is_current(turn):
                    return
                if isinstance(plan, MultiCityPlan):
                    city_results = [
                        {
                            call.id: plan_results.get(f"{index}:{call.id}")
                            for call in subplan.calls
                        }
                        for index, subplan in enumerate(plan.plans)
                    ]
                    evaluation = evaluate_multi_city_plan(
                        plan,
                        city_results,
                        default_city=settings.default_city,
                    )
                    updates = {
                        "clear_weather": True,
                        "clear_calc": True,
                        "clear_control": True,
                    }
                else:
                    evaluation = evaluate_query_plan(
                        plan,
                        plan_results,
                        default_city=settings.default_city,
                    )
                    updates = self._plan_context_updates(
                        plan, evaluation, plan_results
                    )
                self._record_query_needs(turn, evaluation)
                if updates:
                    turn.pending_context_updates = updates
                failed_calls_only = bool(plan.needs) and all(
                    item.get("status") in {"error", "timeout"}
                    for item in evaluation.get("needs") or []
                )
                if not plan.public_reply_required and evaluation["status"] == "complete":
                    direct_seen = True
                    tool_specs = []
                    allowed_tool_names = set()
                    direct_note = self._plan_direct_note(plan, evaluation, plan_results)
                elif (
                    not plan.public_reply_required
                    and evaluation["status"] != "complete"
                    and failed_calls_only
                ):
                    # Preserve the existing model fallback for a single failed
                    # tool call; the candidate allow-list still applies and the
                    # failed call is served from the per-turn cache.
                    direct_seen = True
                else:
                    reply = str(evaluation.get("public_reply") or "").strip()
                    if not reply:
                        reply = "暂时没有查到可以确认的结果，请稍后再试。"
                    await self._finish_checked_reply(
                        voice,
                        turn,
                        settings,
                        assessment,
                        transcript,
                        reply,
                        silence_ms,
                    )
                    return

            if (
                tool_specs
                and not direct_seen
                and settings.tool_routing
                and tools is not None
                and route_decision.kind == "direct"
                and route_decision.tool_name
            ):
                name = route_decision.tool_name
                arguments = dict(route_decision.arguments or {})
                direct_seen = True
                if self.supports_turn:
                    await self._send_state(turn.id, "tool")
                await self.ping_activity()
                direct_result, direct_ok, direct_status = await self._run_turn_tool(
                    turn,
                    tools,
                    name,
                    arguments,
                    assessment=assessment,
                    transcript=transcript,
                    settings=settings,
                    allowed_names=allowed_tool_names,
                )
                if not self._turn_is_current(turn):
                    return
                if not direct_ok:
                    logger.info(
                        "direct tool %s failed (%s); falling back to the model",
                        name,
                        direct_status,
                    )
                else:
                    valid, valid_reason = _validate_direct_result(name, arguments, direct_result)
                    if valid and name in {"get_weather", "get_air_quality", "get_life_index", "get_weather_warning"}:
                        valid, direct_result = self._check_model_tool_result(
                            name, arguments, direct_result, transcript=transcript, settings=settings,
                        )
                        if not valid:
                            valid_reason = "invalid_result"
                    if not valid:
                        logger.info(
                            "direct tool %s result incomplete (%s); keeping tools for model",
                            name,
                            valid_reason,
                        )
                    else:
                        logger.info(
                            "direct tool %s -> %s",
                            name,
                            redact_for_log(direct_result, 160),
                        )
                        # Stage verified follow-up context updates (committed only on turn success).
                        updates = self._context_updates_from_result(name, arguments, direct_result)
                        if updates:
                            turn.pending_context_updates = updates
                        if name in ACTIVITY_TOOLS:
                            speech = self._activity_speech(direct_result)
                            if speech:
                                await self._finish_checked_reply(
                                    voice,
                                    turn,
                                    settings,
                                    assessment,
                                    transcript,
                                    speech,
                                    silence_ms,
                                )
                                return
                        tool_specs = []
                        direct_note = (
                            f"\n\n【服务端已直接调用工具 {name}，结果如下（JSON）】\n"
                            f"{prepare_tool_result(direct_result)}\n"
                            "请只依据上面的结果用口语回答用户，不要朗读网址、工具名或 JSON 字段，"
                            "不要编造结果中没有的信息。"
                        )

            plain_chat = (
                assessment.level == "S0"
                and assessment.allow_stream
                and not direct_seen
                and is_plain_chat(
                    text,
                    has_context=bool(routing_ctx.get("weather") or routing_ctx.get("calc")),
                    quiz_active=bool(routing_ctx.get("quiz", {}).get("active")),
                    has_candidates=bool(route_decision.candidate_tools),
                )
                and isinstance(self.pipeline.llm, OpenAICompatibleLLM)
            )
            # State changes require the explicit route (and any pending confirmation).
            # Apply the same restriction to callbacks even during speculative prefetch.
            model_tools = [] if plain_chat else [
                spec for spec in tool_specs
                if spec["function"]["name"] not in ACTIVITY_TOOLS
                and spec["function"]["name"] != "math_quiz"
            ]
            allowed_tool_names = {spec["function"]["name"] for spec in model_tools}
            turn.tools_offered = len(model_tools)

            system = self._compose_system(
                settings,
                level=assessment.level,
                note=safety_system_note(assessment),
            )
            if settings.dialogue_modes_enabled:
                mode_note = compose_mode_note(
                    self._dialogue_mode,
                    advice_requested=bool(turn.dialogue_advice),
                )
                if mode_note:
                    system = f"{system}\n\n{mode_note}"
            personal_note = self._profile_prompt_note(settings, text)
            if personal_note:
                system += personal_note
            if direct_note:
                system += direct_note
            elif model_tools:
                try:
                    hint = tools.system_hint(
                        settings=settings, names=allowed_tool_names
                    )
                except TypeError:
                    hint = tools.system_hint(settings=settings)
                system = f"{system}\n{hint}"
            messages = [
                {"role": "system", "content": system},
                *base_history,
            ]

            reasoning: str | None = None
            truncated = False
            turn.llm_at = time.monotonic()
            if model_tools and self.supports_turn and not direct_seen:
                await self._send_state(turn.id, "tool")
            early = (
                settings.voice_stream_reply
                and self.supports_text_delta
                and assessment.allow_stream
                and not model_tools
                and turn.pending_quiz_commit is None
                and turn.pending_activity_commit is None
                and isinstance(self.pipeline.llm, OpenAICompatibleLLM)
                and hasattr(tts_session, "stream")
            )
            if early:
                turn.early_path = (
                    "plain_chat"
                    if plain_chat
                    else "direct_tool" if direct_seen else "stream"
                )
            else:
                if not settings.voice_stream_reply:
                    turn.early_blocked = "stream_reply_off"
                elif not self.supports_text_delta:
                    turn.early_blocked = "no_text_delta"
                elif not assessment.allow_stream:
                    turn.early_blocked = "safety_stream_blocked"
                elif model_tools:
                    turn.early_blocked = "tools_offered"
                elif turn.pending_quiz_commit is not None:
                    turn.early_blocked = "state_commit_required"
                elif turn.pending_activity_commit is not None:
                    turn.early_blocked = "activity_commit_required"
                else:
                    turn.early_blocked = "llm_or_tts"
            streamed = False
            if early:
                try:
                    result = await self._stream_answer(
                        messages, settings, turn, tts_session, assessment, voice
                    )
                except Exception:
                    logger.exception("LLM failed")
                    self._discard_staged_state(turn)
                    reply = "抱歉，我刚才走神了，可以再说一遍吗？"
                    reasoning = None
                    result = None
                if result is not None:
                    if result.handled:
                        return
                    reply = result.text
                    streamed = result.streamed
            else:
                prefetch = (
                    settings.voice_prefetch
                    and assessment.allow_prefetch
                    and isinstance(self.pipeline.llm, OpenAICompatibleLLM)
                    and hasattr(self.pipeline.tts, "stream")
                )
                try:
                    if model_tools or prefetch:
                        async def run_tool(name: str, arguments: str | dict | None):
                            if not self._turn_is_current(turn):
                                return json.dumps(
                                    {"ok": False, "error": "回合已取消", "code": "cancelled", "retryable": False},
                                    ensure_ascii=False,
                                )
                            result_json, ok, _status = await self._run_turn_tool(
                                turn,
                                tools,
                                name,
                                arguments,
                                assessment=assessment,
                                transcript=transcript,
                                settings=settings,
                                allowed_names=allowed_tool_names,
                            )
                            if ok:
                                try:
                                    parsed_args = arguments if isinstance(arguments, dict) else json.loads(arguments or "{}")
                                except (TypeError, ValueError):
                                    parsed_args = {}
                                if isinstance(parsed_args, dict):
                                    valid_result, result_json = self._check_model_tool_result(
                                        name,
                                        parsed_args,
                                        result_json,
                                        transcript=transcript,
                                        settings=settings,
                                    )
                                    if valid_result:
                                        updates = self._context_updates_from_result(
                                            name, parsed_args, result_json
                                        )
                                        if updates:
                                            turn.pending_context_updates = {
                                                **(turn.pending_context_updates or {}),
                                                **updates,
                                            }
                                    else:
                                        ok = False
                                        turn.last_tool_status = "invalid_result"
                            return prepare_tool_result(result_json)

                        def prefetch_prefix(prefix: str) -> None:
                            check = audit_reply(
                                prefix,
                                user_text=transcript,
                                assessment=assessment,
                                stage_id=settings.stage_id,
                            )
                            if check.ok:
                                voice.prefetch(prefix)
                            else:
                                logger.warning(
                                    "prefetch blocked: category=%s", check.category
                                )

                        kwargs: dict = {}
                        if prefetch:
                            kwargs["on_prefix"] = prefetch_prefix
                        if isinstance(self.pipeline.llm, OpenAICompatibleLLM) and turn.deadline_at:
                            kwargs["deadline_at"] = turn.deadline_at
                        turn.llm_task = asyncio.create_task(
                            self.pipeline.llm.chat_with_tools(
                                messages,
                                model_tools,
                                run_tool,
                                activity_callback=self.ping_activity,
                                settings=settings,
                                **kwargs,
                            )
                        )
                        try:
                            answer = await turn.llm_task
                        finally:
                            turn.llm_task = None
                        reply = answer.text
                        reasoning = answer.reasoning_content
                        turn.finish_reason = getattr(answer, "finish_reason", "") or ""
                        truncated = bool(getattr(answer, "truncated", False))
                    else:
                        turn.llm_task = asyncio.create_task(
                            self.pipeline.llm.chat(messages, settings=settings)
                        )
                        try:
                            reply = await turn.llm_task
                        finally:
                            turn.llm_task = None
                except asyncio.CancelledError:
                    return
                except Exception:
                    logger.exception("LLM failed")
                    self._discard_staged_state(turn)
                    reply = "抱歉，我刚才走神了，可以再说一遍吗？"
                    reasoning = None

            if not self._turn_is_current(turn):
                return
            if truncated:
                turn.truncated = True
                self._discard_staged_state(turn)
                logger.warning("non-stream LLM answer truncated: turn=%d", turn.id)
                await self._fail_turn(
                    turn,
                    "回答没有生成完整，请再说一次。",
                    partial=False,
                    reason="truncated",
                )
                return

            if not turn.answer_at:
                turn.answer_at = time.monotonic()
            audit = audit_reply(
                reply,
                user_text=transcript,
                assessment=assessment,
                stage_id=settings.stage_id,
            )
            if not audit.ok:
                logger.warning(
                    "reply blocked: category=%s reason=%s streamed=%s",
                    audit.category,
                    audit.reason,
                    streamed,
                )
                self._discard_staged_state(turn)
                reply = audit.replacement
            if not self._turn_is_current(turn) and not streamed:
                return
            turn.pending_assistant_text = reply
            turn.pending_reasoning = reasoning if (model_tools and reasoning) else ""
            logger.info(
                "voice_turn session=%s turn=%d vad_tail_ms=%d vad_reason=%s "
                "voiced_ms=%d asr_ms=%d setup_ms=%d llm_tools_ms=%d prefetched=%s streamed=%s "
                "early=%s early_blocked=%s tools_offered=%d tools_called=%d "
                "route_kind=%s route_reason=%s context_source=%s "
                "tool_name=%s tool_status=%s tool_ms=%d dedup_hit=%d "
                "finish_reason=%s history_committed=%s "
                "risk=%s/%s stage=%s(%s)",
                self.session_key[:8],
                turn.id,
                silence_ms,
                turn.reason or "unknown",
                turn.voiced_ms,
                round((turn.asr_at - turn.committed_at) * 1000),
                round((turn.llm_at - turn.asr_at) * 1000),
                round((turn.answer_at - turn.llm_at) * 1000),
                bool(voice.prefix and reply.startswith(voice.prefix)),
                streamed,
                turn.early_path or "-",
                turn.early_blocked or "-",
                turn.tools_offered,
                turn.tools_called,
                turn.route_kind or "-",
                turn.route_reason or "-",
                turn.context_source or "-",
                turn.last_tool_name or "-",
                turn.last_tool_status or "-",
                turn.tool_ms,
                turn.dedup_hits,
                turn.finish_reason or "-",
                "pending",
                assessment.level,
                assessment.category,
                settings.stage_id,
                get_stage(settings.stage_id).name,
            )
            logger.info("assistant: %s", redact_for_log(reply, 300))

            if streamed:
                # Stream path already completed the turn and committed state.
                return

            # Commit staged quiz/context/history strictly before TTS/terminal.
            # A real version conflict must replace the uncommitted reply with
            # the current question instead of announcing a score that lost.
            if self._commit_turn_state(turn, settings) is False:
                self._discard_staged_state(turn)
                reply = self._quiz_conflict_reply(turn)
                turn.pending_assistant_text = reply
                turn.pending_reasoning = ""
                self._commit_turn_state(turn, settings)
            turn.tts_task = asyncio.create_task(
                self._send_voice(reply, voice, turn.answer_at, silence_ms, turn)
            )
            self._tts_task = turn.tts_task
            try:
                await turn.tts_task
            except asyncio.CancelledError:
                return
            finally:
                if self._tts_task is turn.tts_task:
                    self._tts_task = None
        finally:
            # 统一收尾：先移除回合并恢复输入闸门，再把旧语音流/预热回收放到后台。
            self._log_turn_trace(turn, voice, settings)
            self._enqueue_turn_diagnostic(turn, voice, settings)
            self._turns.pop(turn.id, None)
            self._active_turns = max(0, self._active_turns - 1)
            self._processing = self._active_turns > 0
            if self._process_task is asyncio.current_task():
                self._process_task = None
            if not self._ending and turn.input_gate_closed and not turn.cancelled:
                self._open_input_gate(turn.id)
            self._prewarm_next_asr()

            async def _cleanup_turn_resources() -> None:
                try:
                    await voice.close()
                finally:
                    if warm is not None and not warm.done():
                        warm.cancel()
                    if warm is not None:
                        await asyncio.gather(warm, return_exceptions=True)
                    if tts_session is not tts:
                        closer = getattr(tts_session, "close", None)
                        if closer is not None:
                            await closer()

            if self._closed:
                await _cleanup_turn_resources()
            else:
                self._schedule_background(_cleanup_turn_resources())

    @staticmethod
    def _truncate_notice(text: str, limit: int = 60) -> str:
        data = str(text or "").encode("utf-8")
        if len(data) <= limit:
            return str(text or "")
        data = data[:limit]
        while data:
            try:
                return data.decode("utf-8")
            except UnicodeDecodeError:
                data = data[:-1]
        return ""

    def _cancel_control(self, turn_id: int | None = None) -> None:
        channel = self.control_channel
        if channel is not None:
            channel.cancel(turn_id)

    async def _execute_query_plan(
        self,
        turn: TurnState,
        tools,
        plan: QueryPlan | MultiCityPlan,
        *,
        assessment,
        transcript: str,
        settings: Settings,
        allowed_names: set[str],
    ) -> dict[str, dict]:
        """Run independent read-only calls with a shared budget and at most 3 in flight."""
        results: dict[str, dict] = {}
        if isinstance(plan, MultiCityPlan):
            call_entries = [
                (f"{index}:{call.id}", call)
                for index, subplan in enumerate(plan.plans)
                for call in subplan.calls
            ]
        else:
            call_entries = [(call.id, call) for call in plan.calls]
        if not call_entries:
            return results
        started = time.monotonic()
        if not turn.query_started_at:
            turn.query_started_at = started
        semaphore = asyncio.Semaphore(3)

        async def run_call(result_key: str, call) -> dict:
            async with semaphore:
                if not self._turn_is_current(turn):
                    return {
                        "result_key": result_key,
                        "call_id": call.id,
                        "tool_name": call.name,
                        "ok": False,
                        "status": "cancelled",
                        "raw": "",
                    }
                raw, ok, status = await self._run_turn_tool(
                    turn,
                    tools,
                    call.name,
                    dict(call.arguments),
                    assessment=assessment,
                    transcript=transcript,
                    settings=settings,
                    allowed_names=allowed_names,
                )
                return {
                    "result_key": result_key,
                    "call_id": call.id,
                    "tool_name": call.name,
                    "ok": ok,
                    "status": status,
                    "raw": raw,
                }

        tasks = [
            asyncio.create_task(run_call(result_key, call))
            for result_key, call in call_entries
        ]
        turn.tool_tasks.update(tasks)
        try:
            values = await asyncio.gather(*tasks)
        except asyncio.CancelledError:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise
        finally:
            for task in tasks:
                turn.tool_tasks.discard(task)
            turn.query_elapsed_ms = max(
                int(turn.query_elapsed_ms),
                round((time.monotonic() - started) * 1000),
            )
            turn.query_dedup_hits = max(turn.query_dedup_hits, turn.dedup_hits)
        for value in values:
            results[str(value["result_key"])] = value
        return results

    @staticmethod
    def _plan_context_updates(
        plan: QueryPlan | MultiCityPlan,
        evaluation: dict,
        results: dict[str, dict],
    ) -> dict:
        """Only verified/interest summaries enter follow-up context; never raw results."""
        updates: dict = {}
        weather_needs = [name for name in plan.needs if name in WEATHER_ALL_NEEDS]
        if weather_needs:
            context = evaluation.get("weather_context")
            # Preserve the user's requested city/date/needs, even after a bad
            # forecast. Never retain a provider's unverified city or weather facts.
            if context:
                updates["weather"] = {
                    "city": plan.city or context.get("city", ""),
                    "days": context.get("days", 1),
                    "date": plan.target_date or "",
                    "needs": weather_needs,
                    "validated": bool(context.get("validated") and evaluation.get("covered")),
                }
            else:
                updates["clear_weather"] = True
            updates["clear_control"] = True
        if "calculation" not in plan.needs:
            if weather_needs:
                updates["clear_calc"] = True
            return updates
        calc_result = results.get("calc") or {}
        raw = calc_result.get("raw")
        if calc_result.get("ok") and isinstance(raw, str):
            try:
                payload = json.loads(raw)
            except (TypeError, ValueError):
                payload = None
            if isinstance(payload, dict):
                value = payload.get("result")
                if (
                    isinstance(value, (int, float))
                    and not isinstance(value, bool)
                    and math.isfinite(float(value))
                ):
                    updates["calc"] = {
                        "value": value,
                        "unit": str(payload.get("to_unit") or ""),
                    }
        if not weather_needs:
            updates["clear_weather"] = True
            updates["clear_control"] = True
        return updates

    @staticmethod
    def _plan_direct_note(
        plan: QueryPlan,
        evaluation: dict,
        results: dict[str, dict],
    ) -> str:
        """Serialize only one validated call's result for the existing wording path."""
        if len(plan.calls) != 1:
            return ""
        call = plan.calls[0]
        result = results.get(call.id) or {}
        raw = str(result.get("raw") or "{}")
        checked = str(evaluation.get("public_reply") or "").strip()
        return (
            f"\n\n【服务端已直接调用工具 {call.name}，结果如下（JSON）】\n"
            f"{prepare_tool_result(raw)}\n"
            f"【服务端按城市、日期和字段核验后的结论】{checked}\n"
            "请只依据核验通过的结果用口语回答用户，不要朗读网址、工具名或 JSON 字段，"
            "不要编造结果中没有的信息；缺少的字段或超出日期范围时明确说明。"
        )

    def _check_model_tool_result(
        self,
        name: str,
        arguments: dict,
        result_json: str,
        *,
        transcript: str,
        settings: Settings,
    ) -> tuple[bool, str]:
        """Apply the same city/date/field validation to model-initiated reads.

        Invalid content is replaced by a generic error before it can reach the
        model, so wrong-city or wrong-day values are never presented as facts.
        """
        if name not in {"get_weather", "get_air_quality", "get_life_index", "get_weather_warning"}:
            valid, _reason = _validate_direct_result(name, arguments, result_json)
            return valid, result_json
        try:
            payload = json.loads(result_json)
        except (TypeError, ValueError):
            return False, json.dumps(
                {"ok": False, "error": "查询结果格式无效", "code": "invalid_result"},
                ensure_ascii=False,
            )
        if not isinstance(payload, dict) or payload.get("error") is not None or payload.get("ok") is False:
            return False, result_json
        tools = self.pipeline.tools
        now_fn = getattr(tools, "now", None) if tools is not None else None
        try:
            now = now_fn(settings) if now_fn is not None else dt.datetime.now(
                ZoneInfo(settings.timezone)
            )
        except Exception:
            now = dt.datetime.now(ZoneInfo(settings.timezone))
        city = str(arguments.get("city") or "").strip() or None
        requested_offset = weather_day_offset(transcript)
        requested_cities = _find_cities(transcript)
        expected = city or settings.default_city
        invalid = (False, json.dumps({
            "ok": False, "error": "城市、日期或数据字段不匹配，暂时查不到。",
            "code": "invalid_result", "retryable": False,
        }, ensure_ascii=False))
        if (
            requested_offset < 0
            or (requested_cities and not any(place_matches(c, expected) for c in requested_cities))
            or not place_matches(expected, payload.get("city"))
        ):
            return invalid
        if name in {"get_life_index", "get_weather_warning"}:
            if requested_offset:
                return invalid
            if name == "get_weather_warning":
                rows = payload.get("warnings")
                if not isinstance(rows, list) or any(
                    not isinstance(row, dict) or not (row.get("title") or row.get("text"))
                    for row in rows
                ):
                    return invalid
            else:
                rows = payload.get("indices")
                types = arguments.get("types") or []
                if not isinstance(rows, list) or not rows or not isinstance(types, list):
                    return invalid
                if any(
                    not isinstance(row, dict)
                    or type(row.get("type")) is not int
                    or str(row.get("date") or "")[:10] != now.date().isoformat()
                    or not str(row.get("text") or "").strip()
                    for row in rows
                ) or not all(any(row["type"] == code for row in rows) for code in types):
                    return invalid
            return True, result_json
        if name == "get_weather":
            detected_needs = tuple(
                n for n in _weather_needs_in_text(normalize(transcript))
                if n != "air_quality"
            )
            plan = build_query_plan(
                today=now.date(),
                city=city,
                day_offset=requested_offset,
                needs=detected_needs or ("weather",),
                available={"get_weather"},
            )
        else:
            if requested_offset > 0:
                return False, json.dumps(
                    {
                        "ok": False,
                        "error": "空气质量接口只能查询当前实况，不能当作未来日期的数据。",
                        "code": "invalid_result",
                        "retryable": False,
                    },
                    ensure_ascii=False,
                )
            plan = build_query_plan(
                today=now.date(),
                city=city,
                day_offset=0,
                needs=("air_quality",),
                available={"get_air_quality"},
            )
        if not plan.calls:
            return invalid
        call = plan.calls[0]
        evaluation = evaluate_query_plan(
            plan,
            {
                call.id: {
                    "call_id": call.id,
                    "ok": True,
                    "status": "ok",
                    "raw": result_json,
                }
            },
            default_city=settings.default_city,
        )
        if evaluation["status"] != "complete":
            return False, json.dumps(
                {
                    "ok": False,
                    "error": "查询结果未通过城市、日期或字段核验，不能引用其中的数值，请说明暂时查不到。",
                    "code": "invalid_result",
                    "retryable": False,
                },
                ensure_ascii=False,
            )
        return True, result_json

    @staticmethod
    def _start_tool_call(
        turn: TurnState,
        name: str,
        parsed_args: dict,
        *,
        status: str = "running",
        started_at: float | None = None,
    ) -> dict:
        """Append one opaque logical call record without putting arguments in its id."""
        turn.tool_call_seq += 1
        encoded = json.dumps(
            parsed_args,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        )
        record = {
            "call_id": f"call-{turn.tool_call_seq}",
            "tool_name": name,
            "status": status,
            "duration_ms": None,
            "started_at": time.monotonic() if started_at is None else started_at,
            "ended_at": None,
            # Only a digest and the key names are diagnostic metadata. Query
            # values, long search strings and user text stay out of the table.
            "arguments_digest": hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:16],
            "argument_keys": sorted(str(key) for key in parsed_args),
            "error_code": "",
        }
        turn.tool_calls.append(record)
        return record

    @staticmethod
    def _finish_tool_call(
        record: dict,
        status: str,
        *,
        error_code: str = "",
        ended_at: float | None = None,
    ) -> None:
        started = float(record.get("started_at") or 0.0)
        ended = time.monotonic() if ended_at is None else ended_at
        record["status"] = status
        record["ended_at"] = ended
        record["duration_ms"] = max(0, round((ended - started) * 1000)) if started else 0
        if error_code:
            record["error_code"] = str(error_code)[:48]

    async def _run_turn_tool(
        self,
        turn: TurnState,
        tools,
        name: str,
        arguments: str | dict | None,
        *,
        assessment,
        transcript: str,
        settings: Settings,
        allowed_names: set[str],
    ) -> tuple[str, bool, str]:
        """Single execution entry for both direct and model-initiated tool calls.

        Enforces current-turn validity, allow-list, authorization, per-turn
        dedup, at-most-one math_quiz mutation, and cumulative tool deadline.
        Returns ``(result_json, ok, status_code)``.
        """
        if not self._turn_is_current(turn):
            return (
                json.dumps(
                    {"ok": False, "error": "回合已取消", "code": "cancelled", "retryable": False, "tool": name},
                    ensure_ascii=False,
                ),
                False,
                "cancelled",
            )
        if name not in allowed_names:
            return (
                reset_tool_decision(name, arguments, "tool_not_allowed"),
                False,
                "disabled",
            )
        # Parse JSON object before authorization and dedup.
        if isinstance(arguments, dict):
            parsed_args = dict(arguments)
        else:
            raw = str(arguments or "").strip()
            if not raw:
                parsed_args = {}
            else:
                try:
                    decoded = json.loads(raw)
                except json.JSONDecodeError:
                    return (
                        json.dumps(
                            {"ok": False, "error": "工具参数不是有效的 JSON", "code": "invalid_json", "retryable": False, "tool": name},
                            ensure_ascii=False,
                        ),
                        False,
                        "invalid_json",
                    )
                if not isinstance(decoded, dict):
                    return (
                        json.dumps(
                            {"ok": False, "error": "工具参数必须是 JSON 对象", "code": "invalid_args", "retryable": False, "tool": name},
                            ensure_ascii=False,
                        ),
                        False,
                        "invalid_args",
                    )
                parsed_args = decoded

        allowed, why = authorize_tool_call(
            name,
            parsed_args,
            assessment=assessment,
            user_text=transcript,
        )
        if not allowed:
            logger.info("tool %s blocked: %s", name, why)
            blocked = self._start_tool_call(turn, name, parsed_args, status="denied")
            self._finish_tool_call(blocked, "denied", error_code=why)
            turn.last_tool_name = name
            turn.last_tool_status = "blocked"
            return reset_tool_decision(name, parsed_args, why), False, "blocked"

        canonical = _canonical_tool_args(name, parsed_args, settings)
        key = _tool_dedup_key(name, canonical)

        # Dedup completed call in this turn.
        if key in turn.tool_cache:
            turn.dedup_hits += 1
            cached_json, cached_ok, cached_status = turn.tool_cache[key]
            turn.last_tool_name = name
            turn.last_tool_status = f"cache:{cached_status}"
            return cached_json, cached_ok, cached_status

        # Await in-flight duplicate call instead of running it twice.
        inflight = turn.tool_inflight.get(key)
        if inflight is not None:
            turn.dedup_hits += 1
            return await inflight

        # Single mutation guard for math_quiz.
        quiz_action = str(parsed_args.get("action") or "").strip().lower()
        is_quiz_mutation = name == "math_quiz" and quiz_action in {
            "", "start", "new", "开始", "answer", "回答", "check", "next", "skip",
            "换一题", "pause", "暂停", "resume", "继续", "stop", "end", "结束",
            "set_policy", "no_answer", "先别给答案", "不要给答案", "不公布答案",
            "reveal_answer", "show_answer", "公布答案", "告诉我答案", "给答案",
            "add_count", "add", "再加题", "增加题量",
            "review_wrong", "review", "错题复习", "复习错题",
        }
        if is_quiz_mutation and turn.quiz_mutated:
            if key == turn.quiz_mutation_key and turn.quiz_mutation_result:
                turn.dedup_hits += 1
                return turn.quiz_mutation_result, True, "ok"
            err = json.dumps(
                {"ok": False, "error": "本回合已更新过口算状态", "code": "duplicate_mutation", "retryable": False, "tool": "math_quiz"},
                ensure_ascii=False,
            )
            return err, False, "duplicate_mutation"
        is_activity_mutation = bool(
            name in ACTIVITY_TOOLS
            and getattr(tools, "is_activity_mutation", None) is not None
            and tools.is_activity_mutation(name, parsed_args)
        )
        if is_activity_mutation and turn.activity_mutated:
            if (
                key == turn.activity_mutation_key
                and turn.activity_mutation_result
            ):
                turn.dedup_hits += 1
                return turn.activity_mutation_result, True, "ok"
            err = json.dumps(
                {
                    "ok": False,
                    "error": "本回合已更新过该活动状态",
                    "code": "duplicate_mutation",
                    "retryable": False,
                    "tool": name,
                },
                ensure_ascii=False,
            )
            return err, False, "duplicate_mutation"

        remaining = (
            turn.tool_deadline_at - time.monotonic()
            if turn.tool_deadline_at
            else TOOL_BUDGET_S
        )
        call_started = time.monotonic()
        call_record = self._start_tool_call(
            turn, name, parsed_args, started_at=call_started
        )
        if remaining <= 0.05:
            err = json.dumps(
                {"ok": False, "error": "查询超时，请稍后再试", "code": "timeout", "retryable": False, "tool": name},
                ensure_ascii=False,
            )
            turn.last_tool_name = name
            turn.last_tool_status = "timeout"
            self._finish_tool_call(call_record, "timeout", error_code="timeout")
            turn.tool_cache[key] = (err, False, "timeout")
            return err, False, "timeout"

        async def _invoke() -> tuple[str, bool, str]:
            started = time.monotonic()
            turn.tools_called += 1
            stage_activity = (
                getattr(tools, "stage_activity", None)
                if is_activity_mutation
                else None
            )
            if stage_activity is not None:
                before_activity = None
                peeker = getattr(tools, "peek_activity", None)
                if peeker is not None:
                    try:
                        before_activity = peeker(name, self.session_key)
                    except Exception:
                        before_activity = None
                try:
                    data, expected_ver, next_state = stage_activity(
                        name, parsed_args, self.session_key
                    )
                except ValueError as exc:
                    result_json = json.dumps(
                        {
                            "ok": False,
                            "error": str(exc),
                            "code": "invalid_args",
                            "retryable": False,
                            "tool": name,
                        },
                        ensure_ascii=False,
                    )
                    return result_json, False, "invalid_args"
                result_json = json.dumps(
                    data, ensure_ascii=False, separators=(",", ":")
                )
                turn.pending_activity_commit = (
                    name,
                    self.session_key,
                    expected_ver,
                    next_state,
                )
                if data.get("started") is not False and quiz_action in {
                    "", "start", "new", "开始", "开始背", "开始猜", "resume",
                }:
                    turn.activity_started = name
                turn.activity_mutated = True
                turn.activity_mutation_key = key
                turn.activity_mutation_result = result_json
                practice = practice_record_from_result(
                    name, parsed_args, data, before_activity
                )
                if practice is not None:
                    turn.pending_practice.append(practice)
                turn.tool_ms += round((time.monotonic() - started) * 1000)
                return result_json, True, "ok"
            stage_quiz = getattr(tools, "stage_quiz", None) if is_quiz_mutation else None
            if stage_quiz is not None:
                if quiz_action in {
                    "review_wrong", "review", "错题复习", "复习错题",
                    "我的错题", "复习我的错题",
                } and self._can_use_personal_scope(settings, "learning"):
                    self._seed_profile_review_queue()
                before_quiz = None
                peeker = getattr(tools, "peek_quiz", None)
                if peeker is not None:
                    try:
                        before_quiz = peeker(self.session_key)
                    except Exception:
                        before_quiz = None
                try:
                    data, expected_ver, next_state = stage_quiz(parsed_args, self.session_key)
                except ValueError as exc:
                    result_json = json.dumps(
                        {"ok": False, "error": str(exc), "code": "invalid_args", "retryable": False, "tool": name},
                        ensure_ascii=False,
                    )
                    return result_json, False, "invalid_args"
                result_json = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
                turn.pending_quiz_commit = (self.session_key, expected_ver, next_state)
                turn.quiz_mutated = True
                if quiz_action in {"", "start", "new", "resume", "review_wrong"} and data.get("question"):
                    turn.activity_started = name
                turn.quiz_mutation_key = key
                turn.quiz_mutation_result = result_json
                practice = practice_record_from_result(
                    name, parsed_args, data, before_quiz
                )
                if practice is not None:
                    turn.pending_practice.append(practice)
                turn.tool_ms += round((time.monotonic() - started) * 1000)
                return result_json, True, "ok"

            try:
                async with asyncio.timeout(remaining):
                    result_json = await tools.execute(
                        name,
                        parsed_args,
                        ToolContext(session_key=self.session_key, settings=settings),
                    )
            except TimeoutError:
                turn.tool_ms += round((time.monotonic() - started) * 1000)
                err = json.dumps(
                    {"ok": False, "error": "查询超时，请稍后再试", "code": "timeout", "retryable": False, "tool": name},
                    ensure_ascii=False,
                )
                return err, False, "timeout"
            turn.tool_ms += round((time.monotonic() - started) * 1000)
            failed = _tool_result_failed(result_json)
            if failed:
                try:
                    payload = json.loads(result_json)
                    code = str(payload.get("code") or "error") if isinstance(payload, dict) else "error"
                except (TypeError, ValueError):
                    code = "error"
                return result_json, False, code
            if is_quiz_mutation:
                turn.quiz_mutated = True
                turn.quiz_mutation_key = key
                turn.quiz_mutation_result = result_json
            if is_activity_mutation:
                turn.activity_mutated = True
                turn.activity_mutation_key = key
                turn.activity_mutation_result = result_json
            return result_json, True, "ok"

        task = asyncio.create_task(_invoke())
        turn.tool_task = task
        turn.tool_tasks.add(task)
        turn.tool_inflight[key] = task
        try:
            result_json, ok, status = await task
        except asyncio.CancelledError:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            self._finish_tool_call(call_record, "cancelled", error_code="cancelled")
            turn.last_tool_name = name
            turn.last_tool_status = "cancelled"
            raise
        finally:
            turn.tool_tasks.discard(task)
            turn.tool_inflight.pop(key, None)
            if turn.tool_task is task:
                turn.tool_task = None

        turn.last_tool_name = name
        turn.last_tool_status = status
        self._finish_tool_call(
            call_record,
            "success" if ok else status,
            error_code="" if ok else status,
        )
        turn.tool_cache[key] = (result_json, ok, status)
        return result_json, ok, status

    @staticmethod
    def _context_updates_from_result(name: str, arguments: dict, result_json: str) -> dict:
        """Derive structured follow-up summaries from a verified tool result."""
        try:
            payload = json.loads(result_json)
        except (TypeError, ValueError):
            return {}
        if not isinstance(payload, dict) or payload.get("error") is not None or payload.get("ok") is False:
            return {}
        if name == "get_weather":
            city = str(payload.get("city") or arguments.get("city") or "").strip()
            forecast = payload.get("forecast")
            if city:
                days = int(arguments.get("days") or (len(forecast) if isinstance(forecast, list) else 1) or 1)
                date_str = ""
                if isinstance(forecast, list) and forecast and isinstance(forecast[0], dict):
                    date_str = str(forecast[0].get("date") or "")
                return {
                    "clear_control": True,
                    "clear_calc": True,
                    "weather": {"city": city, "days": max(1, min(days, 3)), "date": date_str},
                }
        elif name == "calculate":
            value = payload.get("result")
            if (
                isinstance(value, (int, float))
                and not isinstance(value, bool)
                and math.isfinite(float(value))
            ):
                return {
                    "clear_control": True,
                    "clear_weather": True,
                    "calc": {
                        "value": value,
                        "unit": str(payload.get("to_unit") or ""),
                    },
                }
        elif name == "math_quiz":
            return {"clear_control": True, "clear_weather": True, "clear_calc": True}
        elif name in ACTIVITY_TOOLS:
            return {"clear_control": True, "clear_weather": True, "clear_calc": True}
        return {}

    def _record_control_history(self, user_text: str, reply: str, settings: Settings) -> None:
        self.history.append({"role": "user", "content": user_text})
        if reply:
            self.history.append({"role": "assistant", "content": reply})
            self._record("assistant", reply)
        limit = max(1, int(getattr(settings, "max_history", 12) or 12))
        if len(self.history) > 1 + limit * 2:
            self.history = [self.history[0]] + self.history[-limit * 2 :]

    def _unsupported_control_reply(self, decision: IntentDecision) -> str:
        action = decision.action or ""
        if action in {
            "set_volume",
            "adjust_volume",
            "set_mute",
            "reset_audio",
            "get_status",
        }:
            if action == "get_status":
                section = decision.params.get("section")
                if section == "display":
                    return "这台设备暂时不能语音查询屏幕状态。"
                if section == "battery":
                    return "这台设备读不到电量。"
                if section in {"network", "system", "summary"}:
                    return "这台设备暂时不能语音查询设备状态。"
            return "这台设备暂时不能语音调节音量。"
        if action in {
            "set_brightness",
            "adjust_brightness",
            "set_screen",
            "set_display_policy",
            "set_captions",
            "save_preferences",
            "show_page",
        }:
            return "这台设备暂时不能语音控制屏幕。"
        if action == "set_scene":
            return "这台设备暂时不能语音切换场景模式。"
        if action == "set_led":
            return "这台设备暂时不能控制彩灯。"
        if action == "show_page":
            page = decision.params.get("page") if isinstance(decision.params, dict) else ""
            if page == "weather":
                return "这台设备暂时不能显示天气页面。"
            if page == "calendar":
                return "这台设备暂时不能显示日历页面。"
        return "这台设备暂时不支持语音控制。"

    @staticmethod
    def _fit_utf8(text: str, limit: int) -> str:
        data = str(text or "").encode("utf-8")
        if len(data) <= limit:
            return str(text or "")
        data = data[:limit]
        while data:
            try:
                return data.decode("utf-8")
            except UnicodeDecodeError:
                data = data[:-1]
        return ""

    async def _weather_page_data(self, city: str) -> dict | None:
        service = self.pipeline.weather
        if service is None:
            service = WeatherService(self.pipeline.settings)
            self.pipeline.weather = service
        try:
            raw = await service.get_weather(city, 1)
        except Exception:
            logger.warning("weather page fetch failed for %s", city, exc_info=True)
            return None
        if not isinstance(raw, dict) or not place_matches(city, raw.get("city")):
            return None
        current = raw.get("current") if isinstance(raw.get("current"), dict) else {}
        temp = current.get("temperature_c")
        if type(temp) is not int or not -50 <= temp <= 60:
            temp = None
        text = str(current.get("weather") or current.get("text") or "").strip()
        location = str(raw.get("city") or city or "").strip()
        observed = str(raw.get("observed_at") or "")
        updated = ""
        match = None
        import re as _re

        match = _re.search(r"(\d{1,2}:\d{2})", observed)
        if match:
            updated = match.group(1)
        else:
            try:
                updated = dt.datetime.now(ZoneInfo(self.settings.timezone)).strftime("%H:%M")
            except Exception:
                updated = dt.datetime.now().strftime("%H:%M")
        params: dict = {
            "page": "weather",
            "city": self._fit_utf8(location or city, 23),
            "text": self._fit_utf8(text or "暂无天气数据", 39),
            "updated": self._fit_utf8(updated, 11),
        }
        if temp is not None:
            params["temp"] = int(temp)
        return params

    def _lunar_today(self) -> str:
        try:
            date = dt.datetime.now(ZoneInfo(self.settings.timezone)).date()
            text = lunar_info(date).text
            return self._fit_utf8(text, 47)
        except Exception:
            return ""

    async def _complete_control_turn(
        self,
        turn: TurnState,
        *,
        notice: str = "",
        next_state: str = "listen",
        request_id: str | None = None,
    ) -> None:
        """Finish a control turn with the single control.complete event."""
        if turn.terminal_sent:
            return
        turn.terminal_sent = True
        turn.outcome = "control_home" if next_state == "home" else "control_silent"
        if next_state == "listen":
            self._open_input_gate(turn.id)
        try:
            await self.send_text(
                control_complete(
                    turn.id,
                    request_id=request_id,
                    notice=self._truncate_notice(notice),
                    next_state=next_state,
                )
            )
        except (ConnectionError, OSError):
            self._mark_link_failed(f"control complete turn={turn.id}")
            return
        turn.send_done_at = time.monotonic()
        self.touch()
        if next_state == "home":
            self._ending = True
            if not self._closed:
                if self._close_task is None or self._close_task.done():
                    self._close_task = asyncio.create_task(self._close_after(5.0))
        self._prewarm_next_asr()

    async def _reply_control_text(
        self,
        voice: VoiceStream,
        turn: TurnState,
        text: str,
        silence_ms: int,
        *,
        request_id: str | None = None,
    ) -> None:
        if not text:
            await self._complete_control_turn(
                turn, notice="", next_state="listen", request_id=request_id
            )
            return
        if self.supports_control and self.control_muted:
            await self._complete_control_turn(
                turn,
                notice=self._truncate_notice(text),
                next_state="listen",
                request_id=request_id,
            )
            return
        await self._speak_fallback(voice, text, silence_ms, turn)

    async def _execute_control_decision(
        self,
        turn: TurnState,
        settings: Settings,
        user_text: str,
        decision: IntentDecision,
    ) -> ControlOutcome:
        """Validate policy/capabilities and execute at most one device action."""
        if turn.cancelled or self._ending:
            return ControlOutcome(kind="cancelled")
        if (
            decision.decision == "execute"
            and (turn.forced or turn.reason in {"interrupted", "max_duration"} or turn.stall_ms > 0)
        ):
            return ControlOutcome(
                kind="clarify",
                reply="刚才的话可能没收完整，请重新说一次完整的指令。",
                action=decision.action or "",
            )
        if decision.decision in {"clarify", "unsupported", "deny"}:
            reply = decision.reply or "没太听清，请再说一遍。"
            logger.info(
                "device control %s: action=%s reply=%s",
                decision.decision,
                decision.action or "-",
                reply,
            )
            return ControlOutcome(
                kind=decision.decision,
                reply=reply,
                action=decision.action or "",
            )
        if decision.server_only:
            ok, reply = await self._apply_server_speech_action(decision, settings)
            if ok and decision.target:
                self._last_control_target = decision.target
                self._last_control_at = self._context_now()
            logger.info(
                "server speech preference: action=%s ok=%s reply=%s",
                decision.action,
                ok,
                reply,
            )
            return ControlOutcome(
                kind="server",
                ok=ok,
                confirmed=ok,
                reply=reply,
                next_state="listen",
                action=decision.action or "",
            )
        if not self.supports_control or self.control_channel is None:
            logger.info(
                "device control unsupported for legacy device: %s", decision.action
            )
            return ControlOutcome(
                kind="unsupported",
                reply=self._unsupported_control_reply(decision),
                action=decision.action or "",
            )

        if decision.action == "show_page" and isinstance(decision.params, dict):
            page = decision.params.get("page")
            if page == "weather" and "weather_page" in self.control_features:
                if not settings.tools_enabled or "get_weather" in set(settings.disabled_tools):
                    return ControlOutcome(
                        kind="clarify",
                        reply="当前已关闭天气查询功能，暂时无法打开天气页。",
                        action=decision.action,
                    )
                city = str(
                    decision.params.get("city")
                    or self.settings.default_city
                    or "北京"
                ).strip()
                data = await self._weather_page_data(city)
                if data is None:
                    return ControlOutcome(
                        kind="clarify",
                        reply="暂时拿不到天气数据，请稍后再试。",
                        action=decision.action,
                    )
                decision.params = data
            elif page == "calendar" and "calendar_page" in self.control_features:
                lunar = self._lunar_today()
                decision.params = {"page": "calendar"}
                if lunar:
                    decision.params["lunar"] = lunar

        revision = self.control_revision or self.control_channel.revision
        plan, failure = plan_control(decision, self.control_features, revision=revision)
        if failure is not None:
            logger.info(
                "device control rejected: action=%s code=%s",
                decision.action,
                failure.code,
            )
            return ControlOutcome(
                kind="clarify",
                reply=failure.reply,
                action=decision.action or "",
            )
        assert plan is not None
        # While a non-normal scene is active, ordinary audio/display adjustments
        # only change that scene's temporary value.
        if (
            self._current_scene in {"quiet", "night", "eco", "study", "story"}
            and plan.action
            in {"set_volume", "adjust_volume", "set_brightness", "adjust_brightness"}
            and decision.scope not in {"preference", "session"}
            and plan.scope == "preference"
        ):
            plan.scope = "scene"
            plan.persist = False

        try:
            result = await self.control_channel.execute(turn, plan)
            turn.device_commands_sent += 1
            if result.get("success"):
                turn.device_ack_status = "confirmed"
            elif result.get("code") == "timeout":
                turn.device_ack_status = "unconfirmed"
            else:
                turn.device_ack_status = "failed"
        except asyncio.CancelledError:
            turn.device_ack_status = "unconfirmed"
            return ControlOutcome(kind="cancelled")
        self.control_revision = self.control_channel.revision
        self.control_muted = self.control_channel.muted
        if turn.cancelled:
            return ControlOutcome(kind="cancelled")
        if result.get("success"):
            if plan.action in {
                "set_volume",
                "adjust_volume",
                "set_mute",
                "reset_audio",
                "set_brightness",
                "adjust_brightness",
                "set_led",
            } and decision.target:
                self._last_control_target = decision.target
                self._last_control_at = self._context_now()
                self._clear_topic_contexts()
            if plan.action == "set_scene":
                self._current_scene = str(plan.params.get("name", "normal"))
                new_delta = -50 if self._current_scene == "story" else 0
                if new_delta != self._scene_rate_delta:
                    self._scene_rate_delta = new_delta
                    self.refresh_settings()
                    if self.history:
                        self.history[0]["content"] = self.settings.system_prompt
        reply, notice, next_state = format_result_reply(
            plan.action, result, decision=decision
        )
        if (
            plan.action == "get_status"
            and isinstance(plan.params, dict)
            and plan.params.get("section") == "battery"
            and reply
            and self.control_muted
        ):
            notice = self._truncate_notice(reply)
            reply = ""
        public = reply or notice or ("已执行。" if result.get("success") else "")
        logger.info(
            "device control result: action=%s ok=%s code=%s persistence=%s reply=%s",
            plan.action,
            result.get("success"),
            result.get("code"),
            result.get("persistence"),
            reply or notice or "-",
        )
        result["_public"] = public
        return ControlOutcome(
            kind="execute",
            ok=bool(result.get("success")),
            confirmed=bool(result.get("success")),
            reply=reply,
            notice=notice,
            next_state=next_state,
            request_id=result.get("request_id"),
            result=result,
            action=plan.action,
        )

    async def _handle_control_turn(
        self,
        voice: VoiceStream,
        turn: TurnState,
        settings: Settings,
        user_text: str,
        decision: IntentDecision,
        silence_ms: int,
    ) -> None:
        """Route one deterministic control decision without invoking the model."""
        outcome = await self._execute_control_decision(
            turn, settings, user_text, decision
        )
        if outcome.kind == "cancelled":
            return
        if outcome.kind != "execute":
            reply = outcome.reply or "没太听清，请再说一遍。"
            if reply:
                self._record_control_history(user_text, reply, settings)
            await self._reply_control_text(
                voice,
                turn,
                reply,
                silence_ms,
                request_id=outcome.request_id,
            )
            return
        public = str((outcome.result or {}).get("_public") or "")
        if not public:
            public = outcome.reply or outcome.notice or (
                "已执行。" if outcome.ok else ""
            )
        if public:
            self._record_control_history(user_text, public, settings)
        request_id = outcome.request_id
        if outcome.next_state == "home":
            await self._complete_control_turn(
                turn,
                notice=outcome.notice,
                next_state="home",
                request_id=request_id,
            )
            return
        if outcome.reply and not (self.control_muted and not outcome.ok):
            await self._speak_fallback(voice, outcome.reply, silence_ms, turn)
            return
        if outcome.reply:
            await self._complete_control_turn(
                turn,
                notice=self._truncate_notice(outcome.reply),
                next_state="listen",
                request_id=request_id,
            )
            return
        await self._complete_control_turn(
            turn,
            notice=outcome.notice,
            next_state="listen",
            request_id=request_id,
        )

    def _stage_confirmation(self, route_decision: RouteDecision, tools) -> None:
        reply = route_decision.reply
        if route_decision.pending_tool and route_decision.pending_arguments is not None:
            snapshot = None
            peek = getattr(tools, "peek_quiz", None) if tools is not None else None
            if peek is not None:
                try:
                    snapshot = peek(self.session_key)
                except Exception:
                    snapshot = None
            expected_version = (
                int(snapshot.get("version") or 0)
                if isinstance(snapshot, dict)
                else 0
            )
            self._pending_action = create_pending_action(
                route_decision.pending_tool,
                route_decision.reason,
                dict(route_decision.pending_arguments),
                owner_key=self.session_key,
                expected_version=expected_version,
                prompt=reply,
                ttl_s=PENDING_ACTION_TTL_S,
                now=self._context_now(),
            )
        else:
            self._pending_action = None

    @staticmethod
    def _record_query_needs(turn: TurnState, evaluation: dict) -> None:
        turn.query_incomplete = list(evaluation.get("missing") or [])
        turn.plan_needs = [
            {
                "name": item.get("name", ""),
                "status": item.get("status", ""),
                "answer_source": item.get("answer_source", ""),
                **(
                    {"city": item["city"]}
                    if item.get("city")
                    else {}
                ),
            }
            for item in evaluation.get("needs") or []
        ]

    @staticmethod
    def _content_tool_reply(name: str, result_json: str) -> str:
        """Turn one verified local content/tool result into a short spoken answer."""
        try:
            payload = json.loads(result_json)
        except (TypeError, ValueError):
            return "后面的内容暂时没查到。"
        if not isinstance(payload, dict) or payload.get("error") is not None or payload.get("ok") is False:
            return "后面的内容暂时没查到。"
        if name in ACTIVITY_TOOLS:
            return str(payload.get("speech") or "").strip()
        if name == "math_quiz":
            question = payload.get("next_question") or payload.get("question") or {}
            prompt = question.get("question") if isinstance(question, dict) else question
            if payload.get("paused"):
                prompt = ""
            return "".join(str(part) for part in (
                payload.get("message"), payload.get("hint"), prompt
            ) if part)
        if name == "get_culture_content":
            kind = str(payload.get("kind") or "")
            if kind == "poem":
                title = str(payload.get("title") or "").strip()
                author = str(payload.get("author") or "").strip()
                lines = payload.get("lines")
                body = "".join(str(line) for line in lines) if isinstance(lines, list) else str(payload.get("content") or "")
                if not body:
                    return "后面的古诗内容暂时没查到。"
                head = f"《{title}》" if title else ""
                if author:
                    head += f"，{author}"
                return f"{head}：{body}" if head else body
            if kind == "idiom":
                title = str(payload.get("idiom") or payload.get("title") or "").strip()
                story = str(payload.get("story") or payload.get("content") or "").strip()
                meaning = str(payload.get("meaning") or "").strip()
                parts = [f"《{title}》的故事" if title else "成语故事", story]
                if meaning:
                    parts.append(f"意思是{meaning}")
                return "。".join(part for part in parts if part)
            title = str(payload.get("title") or "").strip()
            story = str(payload.get("story") or payload.get("content") or "").strip()
            if not story:
                return "后面的故事暂时没查到。"
            return f"{title}：{story}" if title else story
        if name == "calculate":
            value = payload.get("result")
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                expression = str(payload.get("expression") or "").strip()
                unit = str(payload.get("to_unit") or "")
                label = expression or "结果"
                return f"{label}等于{value}{unit}" if unit else f"{label}等于{value}"
            return "后面的算式暂时没算出来。"
        if name == "get_current_datetime":
            now_time = str(payload.get("time") or "").strip()
            date_text = str(payload.get("date") or "").strip()
            weekday = str(payload.get("weekday") or "").strip()
            if now_time:
                extra = "，".join(item for item in (date_text, weekday) if item)
                return f"现在是{now_time}" + (f"，{extra}" if extra else "")
            return "后面的时间暂时没查到。"
        if name == "get_weather":
            return ""
        return ""

    async def _handle_mixed_turn(
        self,
        voice: VoiceStream,
        turn: TurnState,
        settings: Settings,
        user_text: str,
        mixed: MixedRequest,
        silence_ms: int,
        *,
        tools,
        available: set[str],
        assessment,
        transcript: str,
    ) -> None:
        """Execute one explicit control action and one independent content request."""
        turn.route_kind = "mixed"
        turn.route_reason = "control_plus_content"
        turn.context_source = "mixed"
        outcome = await self._execute_control_decision(
            turn, settings, user_text, mixed.control_decision
        )
        if outcome.kind == "cancelled" or not self._turn_is_current(turn):
            return
        control_ok = outcome.kind in {"execute", "server"} and outcome.ok
        control_public = str(
            outcome.reply
            or outcome.notice
            or ("已执行。" if control_ok else "这个设备操作没有成功。")
        ).strip()
        if not control_public:
            control_public = "已执行。" if control_ok else "这个设备操作没有成功。"
        if not control_public.endswith(("。", "！", "？", ".", "!", "?")):
            control_public += "。"
        if not control_ok and mixed.requires_control_success:
            # "调小了再讲" depends on a confirmed receipt; do not start content.
            await self._finish_checked_reply(
                voice,
                turn,
                settings,
                assessment,
                transcript,
                control_public,
                silence_ms,
            )
            return

        content_text = mixed.content_text
        content_reply = ""
        route = (
            decide_route(
                content_text,
                available=available,
                now=tools.now(settings) if tools is not None and hasattr(tools, "now") else None,
                context=self._active_routing_context(tools),
                query_plan_enabled=settings.query_plan_enabled,
            )
            if tools is not None and settings.tool_routing and available
            else RouteDecision(kind="chat", reason="tools_off")
        )
        if route.query_plan is not None and tools is not None:
            plan_allowed = set(available)
            results = await self._execute_query_plan(
                turn,
                tools,
                route.query_plan,
                assessment=assessment,
                transcript=content_text,
                settings=settings,
                allowed_names=plan_allowed,
            )
            if not self._turn_is_current(turn):
                return
            if isinstance(route.query_plan, MultiCityPlan):
                evaluation = evaluate_multi_city_plan(
                    route.query_plan,
                    [
                        {
                            call.id: results.get(f"{index}:{call.id}")
                            for call in subplan.calls
                        }
                        for index, subplan in enumerate(route.query_plan.plans)
                    ],
                    default_city=settings.default_city,
                )
                updates = {
                    "clear_weather": True,
                    "clear_calc": True,
                    "clear_control": True,
                }
            else:
                evaluation = evaluate_query_plan(
                    route.query_plan,
                    results,
                    default_city=settings.default_city,
                )
                updates = self._plan_context_updates(
                    route.query_plan, evaluation, results
                )
            self._record_query_needs(turn, evaluation)
            if updates:
                turn.pending_context_updates = {
                    **(turn.pending_context_updates or {}),
                    **updates,
                }
            content_reply = str(evaluation.get("public_reply") or "").strip()
            if not content_reply:
                content_reply = "后面的内容暂时没查到。"
        elif route.kind == "direct" and route.tool_name and tools is not None:
            name = route.tool_name
            raw, ok, _status = await self._run_turn_tool(
                turn,
                tools,
                name,
                dict(route.arguments or {}),
                assessment=assessment,
                transcript=content_text,
                settings=settings,
                allowed_names={name} & set(available),
            )
            if not self._turn_is_current(turn):
                return
            if ok:
                valid, _valid_reason = _validate_direct_result(
                    name, dict(route.arguments or {}), raw
                )
                content_reply = (
                    self._content_tool_reply(name, raw)
                    if valid
                    else ""
                )
                if name in ACTIVITY_TOOLS or name == "math_quiz":
                    if not content_reply:
                        self._discard_staged_state(turn)
                if valid and name == "calculate":
                    try:
                        payload = json.loads(raw)
                    except (TypeError, ValueError):
                        payload = None
                    if isinstance(payload, dict) and isinstance(
                        payload.get("result"), (int, float)
                    ) and not isinstance(payload.get("result"), bool):
                        turn.pending_context_updates = {
                            "calc": {
                                "value": payload["result"],
                                "unit": str(payload.get("to_unit") or ""),
                            },
                            "clear_weather": True,
                            "clear_control": True,
                        }
                if not content_reply and valid and name in {"get_weather"}:
                    content_reply = "后面的天气内容已经查到了。"
            if not content_reply:
                content_reply = "后面的内容暂时没查到。"
        elif route.kind in {"clarify", "blocked"}:
            self._stage_confirmation(route, tools)
            content_reply = route.reply or "后面的请求暂时不能执行。"
        else:
            # Creative stories / free chat use the configured model, with a
            # strict instruction not to emit or claim any device control.
            system = self._compose_system(
                settings,
                level=assessment.level,
                note=safety_system_note(assessment),
            )
            personal_note = self._profile_prompt_note(settings, content_text)
            if personal_note:
                system += personal_note
            system += (
                "\n\n【组合请求说明】前面的设备操作已由服务端单独处理。"
                "你只回应后面的内容请求，不要输出或声称任何设备动作，"
                "也不要重复播报调节回执。"
            )
            try:
                content_reply = await self.pipeline.llm.chat(
                    [
                        {"role": "system", "content": system},
                        {"role": "user", "content": content_text},
                    ],
                    settings=settings,
                )
            except asyncio.CancelledError:
                return
            except Exception:
                logger.exception("mixed content generation failed")
            content_reply = str(content_reply or "").strip()
            if not content_reply:
                content_reply = "后面的内容暂时没生成出来。"
        combined = control_public + content_reply
        await self._finish_checked_reply(
            voice,
            turn,
            settings,
            assessment,
            transcript,
            combined,
            silence_ms,
        )

    async def _apply_server_speech_action(
        self, decision: IntentDecision, settings: Settings
    ) -> tuple[bool, str]:
        action = decision.action
        params = decision.params if isinstance(decision.params, dict) else {}
        if action == "repeat_last_reply":
            return True, self._last_reply_text or "刚才还没有可以复述的内容。"
        devices = self.pipeline.devices
        if devices is None or self.device is None:
            return False, "需要先在管理后台绑定这台设备，才能保存播报偏好。"
        device_pk = int(self.device["id"])
        try:
            if action == "change_speech_rate":
                delta = params.get("delta")
                if type(delta) is not int or delta == 0 or not -500 <= delta <= 500:
                    return False, "语速调整幅度需要在负五百到五百之间。"
                current = int(settings.nls_tts_speed)
                target = current + delta
                if not -500 <= target <= 500:
                    return False, "已经到语速允许的边界了。"
                if target == current:
                    return True, "语速已经是这样了。"
                self.device = devices.update_config(
                    device_pk, {"speech_rate": target}, base=self.pipeline.settings
                )
                self.refresh_settings()
                self.pipeline.refresh_runtime()
                return True, (
                    "好，下一句开始说慢一点。"
                    if delta < 0
                    else "好，下一句开始说快一点。"
                )
            if action == "reset_speech_rate":
                self.device = devices.update_config(
                    device_pk, {"speech_rate": None}, base=self.pipeline.settings
                )
                self.refresh_settings()
                self.pipeline.refresh_runtime()
                return True, "已恢复默认语速，下一句开始生效。"
            if action == "select_voice":
                candidate = str(params.get("candidate") or "").strip()
                if not candidate:
                    return False, "可以换成知小白、知小夏、艾夏等已允许的音色，你想换哪一个？"
                matches = [
                    item
                    for item in VOICES
                    if candidate == item["id"]
                    or candidate == item["name"]
                    or candidate in item["name"]
                    or candidate in item["desc"]
                ]
                if len(matches) != 1:
                    names = "、".join(item["name"] for item in VOICES[:5])
                    return False, f"可选的音色有{names}等，你想换哪一个？"
                voice = matches[0]
                if voice["id"] == settings.nls_tts_voice:
                    return True, f"已经是{voice['name']}的声音了。"
                self.device = devices.update_config(
                    device_pk, {"voice": voice["id"]}, base=self.pipeline.settings
                )
                self.refresh_settings()
                self.pipeline.refresh_runtime()
                return True, f"好，下一句换成{voice['name']}的声音。"
            if action == "reset_voice":
                self.device = devices.update_config(
                    device_pk, {"voice": None}, base=self.pipeline.settings
                )
                self.refresh_settings()
                self.pipeline.refresh_runtime()
                return True, "已恢复默认音色，下一句开始生效。"
        except (DeviceError, RuntimeSettingsError, OSError):
            logger.exception("failed to persist speech preference")
            return False, "这次没有保存成功，请稍后再试。"
        return False, "这个播报设置还没有支持。"

    async def _stream_answer(
        self,
        messages: list[dict],
        settings: Settings,
        turn: TurnState,
        tts_session,
        assessment,
        voice: VoiceStream,
    ) -> StreamResult:
        """Stream model deltas through audited clauses into TTS.

        中文说明：每个增量先按分句规则切出可播片段并逐段审计，通过后才送入
        TTS；模型结束或异常时交由 ``StreamingReply`` 收尾。内部合成失败不再
        标记用户取消：已有声音则明确报错并结束本轮，尚无声音时用剩余预算走
        一次整段合成降级，两种结果都让同一连接继续接受下一句。
        """
        def audit_clause(chunk: str) -> tuple[bool, str]:
            # 逐句审计：只有通过检查的片段才允许合成与下发。
            check = audit_reply(
                chunk,
                user_text=turn.user_text,
                assessment=assessment,
                stage_id=settings.stage_id,
            )
            return check.ok, check.replacement

        reply = StreamingReply(
            self,
            turn,
            settings,
            tts_session,
            first_frame_callback=lambda: self._send_state(turn.id, "speaking"),
            audit=audit_clause,
        )
        turn.reply_stream = reply
        # 先启动播放侧消费者，之后模型的文本增量以回调方式推入。
        reply.start()
        answer = None
        try:
            kwargs: dict = {}
            if isinstance(self.pipeline.llm, OpenAICompatibleLLM) and turn.deadline_at:
                kwargs["deadline_at"] = turn.deadline_at
            turn.llm_task = asyncio.create_task(
                self.pipeline.llm.chat_with_tools(
                    messages,
                    [],
                    None,
                    activity_callback=self.ping_activity,
                    settings=settings,
                    on_text=reply.on_delta,
                    **kwargs,
                )
            )
            try:
                answer = await turn.llm_task
            finally:
                turn.llm_task = None
            turn.answer_at = time.monotonic()
            turn.finish_reason = getattr(answer, "finish_reason", "") or ""
            answer_truncated = bool(getattr(answer, "truncated", False))
            await reply.finish(flush_tail=not answer_truncated)
            if answer_truncated or reply.truncated:
                turn.truncated = True
                if reply.sent_audio:
                    await self._fail_turn(
                        turn, "回答没有说完，请再说一次。", partial=True, reason="truncated"
                    )
                else:
                    await self._fail_turn(
                        turn, "回答没有生成完整，请再说一次。", partial=False, reason="truncated"
                    )
                return StreamResult(handled=True)
        except asyncio.CancelledError:
            # Only a barge-in / explicit cancel marks the turn cancelled; a
            # coroutine cancellation from session shutdown does not.
            await reply.abort(user_cancel=turn.cancelled)
            raise
        except Exception as exc:
            logger.warning(
                "streaming reply failed: turn=%d sent_any=%s error=%s",
                turn.id,
                reply.sent_any,
                type(exc).__name__,
            )
            await reply.abort(user_cancel=False)
            if turn.cancelled:
                return StreamResult(handled=True)
            text = reply.released_text or (
                answer.text if answer is not None else ""
            )
            if reply.sent_audio:
                # Audio already reached the speaker: stop it and report the
                # interruption instead of restarting the answer from the top.
                await self._fail_turn(
                    turn, "回答中断了，请再说一次。", partial=True, reason="stream_error"
                )
                return StreamResult(text=text, streamed=True, handled=True)
            # Subtitles exist but no sound yet: try the full-answer path once
            # inside this turn's remaining budget. Keep it cancellable so a
            # barge-in during the downgrade still stops the speaker.
            if text:
                turn.early_blocked = turn.early_blocked or "stream_fallback"
                turn.tts_task = asyncio.create_task(
                    self._send_voice(
                        text, voice, time.monotonic(), turn.silence_ms, turn
                    )
                )
                self._tts_task = turn.tts_task
                try:
                    outcome = await turn.tts_task
                except asyncio.CancelledError:
                    return StreamResult(text=text, streamed=True, handled=True)
                finally:
                    if self._tts_task is turn.tts_task:
                        self._tts_task = None
                if outcome.frames and not outcome.failed:
                    # The fallback played audited text and already sent the
                    # terminal frames; let the normal path record history.
                    return StreamResult(text=text, streamed=True, handled=False)
            await self._fail_turn(
                turn, "回答合成失败了，请再说一次。", partial=False, reason="stream_error"
            )
            return StreamResult(text=text, streamed=False, handled=True)
        finally:
            turn.reply_stream = None
        if turn.cancelled:
            return StreamResult(handled=True)
        text = answer.text if answer is not None else ""
        if reply.text_seq == 0:
            return StreamResult(text=text, streamed=False)
        turn.pending_assistant_text = reply.released_text
        self._commit_turn_state(turn, settings)
        await self._complete_turn(turn)
        # Only audited clauses were released; the model text may contain a
        # blocked tail that must not be stored or spoken a second time.
        return StreamResult(text=reply.released_text, streamed=True)

    async def _recognize(self, pcm: bytes, settings: Settings, turn: TurnState) -> str:
        """Streaming recognition with bounded waits and one REST fallback.

        中文说明：流式识别共用 ``asr_finish_timeout_s`` 总预算，开流等待再受
        ``asr_start_timeout_s`` 限制；任何异常都退化为一次 REST 识别，并用
        ``asr_fallback_timeout_s`` 兜底，避免回合无限挂起。
        """
        stream, start = turn.asr_stream, turn.asr_start
        if stream is not None:
            try:
                deadline = time.monotonic() + settings.asr_finish_timeout_s
                if start is not None:
                    await asyncio.wait_for(
                        start,
                        timeout=max(
                            0.05,
                            min(
                                settings.asr_start_timeout_s,
                                deadline - time.monotonic(),
                            ),
                        ),
                    )
                remaining = max(0.05, deadline - time.monotonic())
                text = await asyncio.wait_for(stream.finish(), timeout=remaining)
                turn.asr_drain_at = getattr(stream, "drain_at", 0.0)
                turn.asr_stop_at = getattr(stream, "send_stop_at", 0.0)
                turn.asr_final_at = getattr(stream, "final_at", 0.0)
                turn.asr_queue_peak = getattr(stream, "queue_peak", 0)
                turn.asr_dropped_bytes = getattr(stream, "dropped_bytes", 0)
                return text
            except Exception as exc:
                logger.warning(
                    "streaming ASR failed (%s); retrying one-shot",
                    type(exc).__name__,
                )
                turn.asr_fallback_used = True
                turn.asr_fallback_reason = str(exc)[:160]
                turn.asr_queue_peak = getattr(stream, "queue_peak", 0)
                turn.asr_dropped_bytes = getattr(stream, "dropped_bytes", 0)
            finally:
                if start is not None and not start.done():
                    start.cancel()
                closer = getattr(stream, "close", None)
                if closer is not None:
                    self._schedule_background(closer())

        transcribe = getattr(self.pipeline.asr, "transcribe", None)
        if transcribe is None:
            raise RuntimeError("ASR has no fallback transcriber")
        return await asyncio.wait_for(
            transcribe(pcm, settings=settings),
            timeout=settings.asr_fallback_timeout_s,
        )

    def _log_turn_trace(
        self,
        turn: TurnState,
        voice: VoiceStream,
        settings: Settings,
    ) -> None:
        """One compact summary plus a full monotonic timeline per voice turn.

        中文说明：先打印一行紧凑汇总（首帧延迟、各级耗时、丢帧与降级标记），
        再打印一条从首个上行帧开始的单调时间线；两者都只在 ``voice_trace`` 打
        开时输出，用于定位延迟瓶颈。
        """
        if not getattr(settings, "voice_trace", True):
            return
        now = time.monotonic()
        vad_end = turn.committed_at or now
        forced = bool(
            turn.forced or turn.reason in {"max_duration", "interrupted"}
        )
        # With a forced cut there is no trustworthy "last speech" mark.  Keep
        # it empty instead of pretending the 832 ms after-cut time was the
        # complete user wait.
        last_speech = 0.0 if forced else vad_end - turn.silence_ms / 1000.0
        first_frame = turn.first_frame_at or 0.0
        done = turn.send_done_at or 0.0
        origin = turn.uplink_at or turn.speech_started_at or last_speech or now
        first_content = voice.first_content_at or turn.first_content_at
        tts_request = voice.tts_request_at or turn.tts_request_at
        tts_first = voice.first_block_at or turn.tts_first_block_at
        streamed = bool(first_frame and turn.answer_at and first_frame < turn.answer_at)

        def delta(mark: float, base: float = 0.0) -> int:
            if not mark:
                return -1
            return round((mark - (base or origin)) * 1000)

        logger.info(
            "VOICE_TRACE session=%s turn=%d speech_to_first_frame_ms=%d "
            "vad_tail_ms=%d vad_reason=%s forced_cut=%d stall_ms=%d voiced_ms=%d "
            "vad_provider=%s vad_degraded=%s "
            "noise_floor_dbfs=%.1f speech_rms_dbfs=%.1f clip_ratio=%.3f "
            "isolated_frames=%d last_voice_seq=%d uplink_missing=%d "
            "asr_fallback=%d asr_queue_peak=%d asr_dropped_bytes=%d "
            "asr_fallback_reason=%s "
            "asr_final_ms=%d asr_drain_ms=%d asr_final_event_ms=%d "
            "llm_first_content_ms=%d llm_first_prefix_ms=%d llm_full_ms=%d "
            "streamed=%d first_frame_from_llm_ms=%d "
            "tts_first_audio_ms=%d answer_to_first_frame_ms=%d "
            "after_cut_to_first_frame_ms=%d audio_done_ms=%d frames=%d "
            "send_wall_ms=%d credit_wait_ms=%d write_wait_ms=%d "
            "asr_open_ms=%d tts_open_ms=%d "
            "uplink_to_vad_start_ms=%d stage=%s risk=%s/%s "
            "outcome=%s early=%s early_blocked=%s tools_offered=%d "
            "tools_called=%d bad_frames=%d bad_crc=%d ts_bad=%d "
            "playback_report=%d",
            self.session_key[:8],
            turn.id,
            delta(first_frame, last_speech) if first_frame and last_speech else -1,
            turn.silence_ms,
            turn.reason or "unknown",
            1 if forced else 0,
            turn.stall_ms,
            turn.voiced_ms,
            turn.vad_provider or "unknown",
            turn.vad_degraded or "-",
            turn.noise_floor_dbfs,
            turn.speech_rms_dbfs,
            turn.clip_ratio,
            turn.isolated_frames,
            turn.last_voice_seq,
            turn.uplink_missing,
            1 if turn.asr_fallback_used else 0,
            turn.asr_queue_peak,
            turn.asr_dropped_bytes,
            turn.asr_fallback_reason or "-",
            delta(turn.asr_at, vad_end) if turn.asr_at else -1,
            delta(turn.asr_drain_at, vad_end) if turn.asr_drain_at else -1,
            delta(turn.asr_final_at, vad_end) if turn.asr_final_at else -1,
            delta(first_content, turn.llm_at) if turn.llm_at and first_content else -1,
            delta(voice.prefetch_at, turn.llm_at) if turn.llm_at and voice.prefetch_at else -1,
            delta(turn.answer_at, turn.llm_at) if turn.llm_at and turn.answer_at else -1,
            1 if streamed else 0,
            delta(first_frame, turn.llm_at) if first_frame and turn.llm_at else -1,
            (
                delta(tts_first, tts_request)
                if tts_first and tts_request
                else -1
            ),
            delta(first_frame, turn.answer_at) if first_frame and turn.answer_at and not streamed else -1,
            delta(first_frame, vad_end) if first_frame and forced else -1,
            delta(done, last_speech) if done and last_speech else -1,
            turn.frames_sent,
            delta(done, first_frame) if done and first_frame else -1,
            turn.credit_wait_ms,
            turn.write_wait_ms,
            (
                delta(turn.asr_ready_at, turn.asr_open_started)
                if turn.asr_ready_at and turn.asr_open_started
                else -1
            ),
            (
                delta(turn.tts_open_done, turn.tts_open_started)
                if turn.tts_open_done and turn.tts_open_started
                else -1
            ),
            (
                delta(turn.speech_started_at, turn.uplink_at)
                if turn.speech_started_at and turn.uplink_at
                else -1
            ),
            turn.stage_id or "-",
            turn.risk_level,
            turn.risk_category or "-",
            turn.outcome or ("cancelled" if turn.cancelled else "unknown"),
            turn.early_path or "-",
            turn.early_blocked or "-",
            turn.tools_offered,
            turn.tools_called,
            turn.uplink_bad_frames,
            turn.uplink_bad_crc,
            turn.uplink_ts_bad,
            (
                delta(turn.playback_report_at, vad_end)
                if turn.playback_report_at
                else -1
            ),
        )
        logger.info(
            "VOICE_TRACE timeline session=%s turn=%d first_uplink=%d "
            "vad_start=%d last_speech=%d vad_end=%d asr_ready=%d "
            "asr_drain=%d asr_stop=%d asr_final=%d "
            "llm_start=%d llm_first_content=%d llm_prefix=%d llm_done=%d "
            "reply_text=%d tts_first_audio=%d first_frame=%d done=%d",
            self.session_key[:8],
            turn.id,
            delta(turn.uplink_at),
            delta(turn.speech_started_at),
            delta(last_speech),
            delta(vad_end),
            delta(turn.asr_ready_at),
            delta(turn.asr_drain_at),
            delta(turn.asr_stop_at),
            delta(turn.asr_final_at),
            delta(turn.llm_at),
            delta(first_content),
            delta(voice.prefetch_at),
            delta(turn.answer_at),
            delta(turn.reply_text_at),
            delta(tts_first),
            delta(first_frame),
            delta(done),
        )

    def _enqueue_turn_diagnostic(
        self,
        turn: TurnState,
        voice: VoiceStream,
        settings: Settings,
    ) -> None:
        """Non-blocking diagnostic summary push for the admin overview."""
        diagnostics = self.pipeline.diagnostics
        if diagnostics is None or not getattr(settings, "turn_diagnostics_enabled", True):
            return
        try:
            base = turn.committed_at or turn.created_at
            first_frame = turn.first_frame_at or 0.0
            first_audio_ms: int | None = None
            if (
                first_frame
                and base
                and first_frame >= base
                and not turn.cancelled
                and turn.frames_sent > 0
                and turn.outcome not in {"cancelled"}
            ):
                first_audio_ms = round((first_frame - base) * 1000)

            def span(name: str, start: float, end: float) -> dict | None:
                if not start or not end or not base:
                    return None
                s_ms = max(0, round((start - base) * 1000))
                e_ms = round((end - base) * 1000)
                if e_ms < s_ms:
                    return None
                return {"name": name, "start_ms": s_ms, "end_ms": e_ms}

            spans: list[dict] = []
            for item in (
                span("asr_tail", base, turn.asr_at),
                span("routing", turn.asr_at, turn.llm_at),
                span("llm", turn.llm_at, turn.answer_at),
                span("tts_first_frame", voice.tts_request_at or turn.tts_request_at or turn.answer_at, first_frame),
            ):
                if item is not None:
                    spans.append(item)
            if turn.query_started_at and turn.query_elapsed_ms:
                qspan = span(
                    "query_phase",
                    turn.query_started_at,
                    turn.query_started_at + turn.query_elapsed_ms / 1000.0,
                )
                if qspan is not None:
                    spans.append(qspan)
            diagnostic_calls: list[dict] = []
            for call in turn.tool_calls:
                item = {
                    key: value
                    for key, value in call.items()
                    if key not in {"started_at", "ended_at"}
                }
                started = float(call.get("started_at") or 0.0)
                ended = float(call.get("ended_at") or started)
                if base and started:
                    item["start_ms"] = max(0, round((started - base) * 1000))
                    item["end_ms"] = max(item["start_ms"], round((ended - base) * 1000))
                    scoped = span(
                        f"tool:{str(call.get('call_id') or '')[:24]}",
                        started,
                        ended,
                    )
                    if scoped is not None:
                        spans.append(scoped)
                diagnostic_calls.append(item)

            if turn.device_commands_sent > 0:
                route = "device"
            elif turn.tool_calls or turn.route_kind == "direct":
                route = "tool"
            elif turn.risk_level in {"S1", "S2", "S3"}:
                route = "safety"
            elif turn.route_kind == "clarify":
                route = "clarify"
            elif turn.answer_at:
                route = "llm"
            else:
                route = "chat"

            if turn.cancelled or turn.outcome == "cancelled":
                outcome = "cancelled"
            elif turn.error_kind or turn.frames_failed:
                outcome = "error"
            elif any(c.get("status") == "timeout" for c in turn.tool_calls) or turn.outcome == "fallback":
                outcome = "fallback"
            elif any(c.get("status") == "denied" for c in turn.tool_calls) and not turn.answer_at:
                outcome = "denied"
            else:
                outcome = "success"

            session_part = str(self._session_row) if self._session_row is not None else self.session_key[:8]
            turn_id = f"{session_part}-{turn.id}"
            diagnostics.enqueue(
                {
                    "turn_id": turn_id,
                    "session_id": self._session_row,
                    "turn_seq": turn.id,
                    "device_id": self.device_id,
                    "stage_id": turn.stage_id or settings.stage_id,
                    "committed_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
                    "route": route,
                    "route_reason": turn.route_reason or "",
                    "tool_name": turn.last_tool_name or "",
                    "outcome": outcome,
                    "user_summary": (turn.user_text or turn.pending_user_text or "")[:120],
                    "reply_summary": (turn.pending_assistant_text or "")[:200],
                    "first_audio_ms": first_audio_ms,
                    "spans": spans,
                    "tool_calls": diagnostic_calls,
                    "query_needs": list(turn.plan_needs),
                    "query_incomplete": list(turn.query_incomplete),
                    "query_elapsed_ms": int(turn.query_elapsed_ms),
                    "query_dedup_hits": int(turn.query_dedup_hits),
                    "device_commands_sent": turn.device_commands_sent,
                    "device_ack_status": turn.device_ack_status,
                    "error_kind": turn.error_kind or "",
                    "energy_envelope": None,
                }
            )
        except Exception:
            logger.debug("failed to enqueue turn diagnostic", exc_info=True)

    async def _warm_tts(self, turn: TurnState, tts_session) -> None:
        """Open the TTS session early and record the handshake timing.

        中文说明：握手失败只记警告，合成阶段的首次请求会自然重连；耗时写入回
        合对象，供 VOICE_TRACE 统计 tts_open_ms。
        """
        turn.tts_open_started = time.monotonic()
        try:
            await tts_session.open()
        except Exception:
            logger.warning("TTS preconnect failed", exc_info=True)
        finally:
            turn.tts_open_done = time.monotonic()

    async def _answer_reviewed(
        self,
        voice: VoiceStream,
        turn: TurnState,
        settings: Settings,
        assessment,
        silence_ms: int = 0,
    ) -> None:
        """Speak a pre-reviewed short answer; never call the model or a tool.

        中文说明：S1/S2/S3 使用审核过的固定话术，不经过模型与工具；直接送入
        TTS 并写入历史，保证敏感场景的回应完全可控。
        """
        reply = safe_reply(assessment, settings.stage_id)
        if not turn.answer_at:
            turn.answer_at = time.monotonic()
        logger.info(
            "assistant(reviewed): %s risk=%s/%s",
            redact_for_log(reply, 200),
            assessment.level,
            assessment.category,
        )
        turn.pending_assistant_text = reply
        self._commit_turn_state(turn, settings)
        turn.tts_task = asyncio.create_task(
            self._send_voice(reply, voice, turn.answer_at, silence_ms, turn)
        )
        self._tts_task = turn.tts_task
        try:
            await turn.tts_task
        except asyncio.CancelledError:
            return
        finally:
            if self._tts_task is turn.tts_task:
                self._tts_task = None

    async def _speak_fallback(
        self,
        voice: VoiceStream,
        text: str,
        silence_ms: int = 0,
        turn: TurnState | None = None,
    ) -> None:
        """Return a spoken prompt after an ASR miss instead of silence.

        中文说明：合成或下发失败只记日志、不再抛出，避免打断回合的收尾流程；
        音频通道异常时文字仍由 ``_send_voice`` 负责兜底下发。提示音作为可取消
        任务运行，用户再次开口时能立即停播。
        """
        if turn is None:
            turn = TurnState(id=0)
        turn.tts_task = asyncio.create_task(
            self._send_voice(text, voice, time.monotonic(), silence_ms, turn)
        )
        self._tts_task = turn.tts_task
        try:
            await turn.tts_task
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("fallback speech failed")
        finally:
            if self._tts_task is turn.tts_task:
                self._tts_task = None

    async def _finish_checked_reply(
        self,
        voice: VoiceStream,
        turn: TurnState,
        settings: Settings,
        assessment,
        transcript: str,
        text: str,
        silence_ms: int,
    ) -> None:
        """Audit, commit and speak one deterministic reply for the current turn."""
        if not self._turn_is_current(turn):
            return
        checked = audit_reply(
            text,
            user_text=transcript,
            assessment=assessment,
            stage_id=settings.stage_id,
        )
        if not checked.ok:
            self._pending_action = None
            self._discard_staged_state(turn)
            text = checked.replacement
        turn.answer_at = time.monotonic()
        turn.pending_assistant_text = text
        committed = self._commit_turn_state(turn, settings)
        if committed is False:
            text = self._quiz_conflict_reply(turn)
            turn.pending_assistant_text = text
            self._commit_turn_state(turn, settings)
        if not self._turn_is_current(turn) and not turn.terminal_sent:
            return
        await self._speak_fallback(voice, text, silence_ms, turn)

    async def speak(
        self, text: str, add_to_history: bool = True, turn: TurnState | None = None
    ) -> None:
        """Synthesize and stream a standalone sentence (greeting, notice).

        中文说明：非模型回合的文本（问候、提示）走这里；不复用回合的 TTS 会
        话，播放结束后关闭新建的会话。``add_to_history`` 目前未被本方法使用，
        历史维护由调用方负责。
        """
        self.touch()
        settings = self.refresh_settings()
        tts = self.pipeline.tts
        factory = getattr(tts, "new_session", None)
        tts_session = factory(settings) if factory is not None else tts
        voice = VoiceStream(tts_session, settings)
        turn = turn or TurnState(id=0)
        try:
            await self._send_voice(
                text, voice, time.monotonic(), 0, turn
            )
        finally:
            await voice.close()
            if tts_session is not tts:
                closer = getattr(tts_session, "close", None)
                if closer is not None:
                    await closer()

    async def barge_in(self) -> None:
        """Stop current playback so the user's new speech is not talked over.

        中文说明：取消 TTS 任务并中止所有活跃回合的流式回复（连同 LLM 任务），
        但不清除回合表：后续由新回合提交或 turn.cancel 自然接管收尾。
        """
        self._cancel_control()
        if self._tts_task and not self._tts_task.done():
            logger.info("barge-in: cancel current TTS")
            self._tts_task.cancel()
            self._tts_task = None
        # 逐个回合中止流式回复：先取消生成，再让回复流收尾，避免继续写入分句。
        # barge-in 是用户发起的取消；内部合成失败走不带该标记的 abort。
        for turn in list(self._turns.values()):
            if turn.reply_stream is not None:
                turn.cancelled = True
                tool_tasks = [*turn.tool_tasks]
                if turn.tool_task is not None:
                    tool_tasks.append(turn.tool_task)
                for task in {*tool_tasks, turn.llm_task}:
                    if task is not None and not task.done():
                        task.cancel()
                await turn.reply_stream.abort(user_cancel=True)

    async def _handle_turn_cancel(self, requested_turn) -> None:
        """Cancel a specific turn (or the newest one) on the board's request.

        中文说明：优先按 turn_id 定位；旧协议可使用最新活动回合。取消期间的重复
        请求由同一任务处理，待旧任务退出并恢复输入后才确认；已结束轮次可重发确认。
        """
        turn = None
        if requested_turn is not None:
            try:
                requested_turn = int(requested_turn)
            except (TypeError, ValueError):
                return
            if requested_turn in self._cancelling_turns:
                return
            turn = self._turns.get(requested_turn)
        elif self._gate_owner_turn in self._cancelling_turns:
            return
        if turn is None and requested_turn is None and self._turns:
            # Legacy firmware sends no turn id: keep the old "newest turn"
            # fallback. An explicit but expired id must not cancel the next
            # turn; it only gets an idempotent acknowledgement.
            turn = max(self._turns.values(), key=lambda item: item.id)
        if turn is None:
            turn_id = int(requested_turn) if requested_turn is not None else self._turn
            if requested_turn is None and self._tts_task is not None and not self._tts_task.done():
                await self.barge_in()
            await self.send_text(turn_cancelled(turn_id))
            return
        if turn.id in self._cancelling_turns:
            return

        logger.info(
            "turn.cancel: session=%s turn=%d", self.session_key[:8], turn.id
        )
        self._cancel_owned_turn(turn)

    def _cancel_owned_turn(self, turn: TurnState) -> None:
        """Invalidate synchronously, before an admin change can return."""
        if turn.id in self._cancelling_turns or turn.terminal_sent:
            return
        self._cancelling_turns.add(turn.id)
        turn.cancelled = True
        self._cancel_control(turn.id)
        tool_tasks = [*turn.tool_tasks]
        if turn.tool_task is not None:
            tool_tasks.append(turn.tool_task)
        for task in {*tool_tasks, turn.llm_task, turn.tts_task}:
            if task is not None and not task.done():
                task.cancel()
        self._schedule_background(self._finish_cancel(turn))

    async def _finish_cancel(self, turn: TurnState) -> None:
        """Wait briefly for the turn task, then acknowledge the cancellation.

        中文说明：给 process_task 1.5 秒自行退出，超时则强制取消并限时等待；
        输入恢复后才发送 turn.cancelled，旧任务无法退出则关闭连接。
        """
        started = time.monotonic()
        timed_out = False
        try:
            task = turn.process_task
            if task is not None and not task.done():
                _, pending = await asyncio.wait({task}, timeout=1.5)
                if pending:
                    timed_out = True
                    task.cancel()
                    _, pending = await asyncio.wait({task}, timeout=0.5)
                    if pending:
                        self._mark_link_failed(f"cancel turn={turn.id} timed out")
                        await self.websocket.close()
                        return
            if task is not None and task.done() and not task.cancelled():
                task.exception()  # consume an exceptional old turn
            if turn.reply_stream is not None:
                await turn.reply_stream.abort(user_cancel=True)
            if not self._ending and not self._closed:
                # Reopen before the acknowledgment can reach the board. Keep
                # ownership checks so a late cancel cannot affect a newer turn.
                self._open_input_gate(turn.id, finishing_cancel=True)
                try:
                    await self.send_text(turn_cancelled(turn.id))
                except Exception:
                    self._mark_link_failed(f"cancel turn={turn.id} ack")
                    logger.exception("failed to send turn.cancelled")
                    return
                self.touch()
                self._prewarm_next_asr()
        finally:
            self._cancelling_turns.discard(turn.id)
            logger.info(
                "turn cancel finished: session=%s turn=%d wait_ms=%d forced=%s link_failed=%s",
                self.session_key[:8], turn.id,
                round((time.monotonic() - started) * 1000),
                timed_out, self._link_failed,
            )

    async def cancel_tasks(self) -> None:
        """Cancel every task owned by this session and wait for cleanup.

        中文说明：先关流式 ASR、取消各回合与看门狗/延迟关闭任务，再给后台清理
        协程最多两轮、每轮 3 秒的宽限；最后清空回合表与后台集合，供断连后的
        ``run`` 收尾。
        """
        self._cancel_control()
        stream, self._asr_stream = self._asr_stream, None
        if stream is not None:
            closer = getattr(stream, "close", None)
            if closer is not None:
                self._schedule_background(closer())
        start, self._asr_start = self._asr_start, None
        if start is not None and not start.done():
            start.cancel()

        tasks: set[asyncio.Task] = set()
        for turn in list(self._turns.values()):
            tool_tasks = [*turn.tool_tasks]
            if turn.tool_task is not None:
                tool_tasks.append(turn.tool_task)
            for task in (turn.tts_task, turn.process_task, *tool_tasks):
                if task is not None:
                    if not task.done():
                        task.cancel()
                    tasks.add(task)
        for task in (
            self._tts_task,
            self._process_task,
            self._idle_task,
            self._close_task,
            self._prepare_task,
        ):
            if task is not None:
                if not task.done():
                    task.cancel()
                tasks.add(task)
        if start is not None:
            tasks.add(start)

        for task in tasks:
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass

        # Let cleanup coroutines scheduled by the turn's finally blocks finish,
        # but never let a dead provider hold the session open indefinitely.
        for _ in range(2):
            pending = [task for task in self._background if not task.done()]
            if not pending:
                break
            try:
                await asyncio.wait_for(
                    asyncio.gather(*pending, return_exceptions=True), timeout=3.0
                )
            except asyncio.TimeoutError:
                for task in pending:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
        self._turns.clear()
        self._background.clear()
        self._cancelling_turns.clear()
