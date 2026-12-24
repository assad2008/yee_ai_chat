"""真实模型与真实天气验收用的会话驱动。

这里只提供测试夹具（假的 WebSocket / ASR / TTS），保证可以走真实的
``AgentPipeline``、``ToolRegistry`` / QWeather 与 ``OpenAICompatibleLLM``。
不复制业务规则，也不修改业务状态机；断言全部由调用方完成。
"""
from __future__ import annotations

import asyncio
import inspect
import json
import sys
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.agent.tools import ToolRegistry  # noqa: E402
from app.core.settings import Settings  # noqa: E402
from app.services.llm import OpenAICompatibleLLM  # noqa: E402
from app.services.pipeline import AgentPipeline, ConnectionSession  # noqa: E402
from app.services.voice.turn_manager import TurnState  # noqa: E402

# 与固件当前握手会声明的能力一致；text_delta_v1 决定是否走流式早播路径。
FULL_CAPABILITIES = frozenset({"turn_v1", "control_v1", "text_delta_v1"})


class EvalWS:
    """只记录 JSON 事件与音频帧数；不连接网络。"""

    def __init__(self) -> None:
        self.events: list[dict] = []
        self.frames = 0
        self.first_frame_at: float | None = None

    async def send_text(self, text: str) -> None:
        try:
            event = json.loads(text)
        except (TypeError, ValueError):
            return
        if isinstance(event, dict):
            self.events.append(event)

    async def send_bytes(self, _data: bytes) -> None:
        self.frames += 1
        if self.first_frame_at is None:
            self.first_frame_at = time.monotonic()

    async def close(self) -> None:
        return None


class EvalASR:
    """注入一句转写文本，替代云端 ASR（不测语音识别质量）。"""

    def __init__(self, text: str = "") -> None:
        self.text = text

    async def transcribe(self, _pcm: bytes, **_kwargs) -> str:
        return self.text

    async def aclose(self) -> None:
        return None


class EvalTTS:
    """不连云端、可按延迟给一帧 PCM 的 TTS 替身。

    ``first_delay_s`` 仅用于首音延迟对照(两边取相同值)；默认 0。
    需要测真实 NLS 时另行使用生产 ``NLSTTS``（本轮不做声学评估）。
    """

    def __init__(self, first_delay_s: float = 0.0) -> None:
        self.first_delay_s = float(first_delay_s)
        self.texts: list[str] = []

    async def stream(self, text: str, **_kwargs):
        self.texts.append(str(text))
        if self.first_delay_s:
            await asyncio.sleep(self.first_delay_s)
        yield bytes(640)

    async def aclose(self) -> None:
        return None


class FixedLLM:
    """无网络的确定性模型替身，只用于不考察模型措辞的活动恢复脚本。"""

    def __init__(self, reply: str = "好的。") -> None:
        self.reply = reply
        self.calls: list[list[dict]] = []

    async def chat(self, messages, **_kwargs) -> str:
        self.calls.append(messages)
        return self.reply

    async def chat_with_tools(self, messages, tools=None, *_a, **_kw):
        from app.services.llm import LLMAnswer

        self.calls.append(messages)
        return LLMAnswer(text=self.reply)

    async def aclose(self) -> None:
        return None


def eval_settings(**overrides: Any) -> Settings:
    """从真实 .env 组装配置，关闭问候和逐回合 VOICE_TRACE 噪声。

    其余（模型、天气、流式开关等）保持生产默认值，确保测的是实际路径。
    """

    base = Settings.from_env()
    base = replace(base, send_greeting=False, voice_trace=False)
    return replace(base, **overrides) if overrides else base


def _float_or_none(value: Any) -> float | None:
    return float(value) if isinstance(value, (int, float)) and value else None


def timing_snapshot(turn: TurnState, ws: EvalWS | None = None) -> dict[str, Any]:
    """按 11.2 口径记录首音延迟与 ASR / LLM / TTS 分项（单调时钟，毫秒）。"""
    committed = float(turn.committed_at or 0.0)
    first = float(getattr(turn, "first_frame_at", 0.0) or 0.0)
    if not first and ws is not None and ws.first_frame_at:
        first = float(ws.first_frame_at)
    asr_at = float(getattr(turn, "asr_at", 0.0) or 0.0)
    llm_at = float(getattr(turn, "llm_at", 0.0) or 0.0)
    answer_at = float(getattr(turn, "answer_at", 0.0) or 0.0)
    tts_request = float(getattr(turn, "tts_request_at", 0.0) or 0.0)
    duration = lambda a, b: round((a - b) * 1000) if a and b else None  # noqa: E731
    return {
        "speech_to_first_frame_ms": (
            round((first - (committed - turn.silence_ms / 1000.0)) * 1000)
            if first and committed
            else None
        ),
        "committed_to_first_frame_ms": duration(first, committed),
        "asr_ms": duration(asr_at, committed),
        "routing_ms": duration(llm_at, asr_at or committed),
        "llm_full_ms": duration(answer_at, llm_at),
        "llm_to_first_frame_ms": duration(first, llm_at),
        "tts_first_ms": duration(first, tts_request or answer_at),
        "frames": int(getattr(turn, "frames_sent", 0) or 0),
        "early_path": str(getattr(turn, "early_path", "") or ""),
        "early_blocked": str(getattr(turn, "early_blocked", "") or ""),
    }


def reply_from_events(events: list[dict], fallback: str = "") -> str:
    """从 WebSocket 事件还原本轮可说出的回复。

    流式路径发 ``response.text.delta``；直调路径发 ``reply_text``；
    控制回执可能只有 ``control.complete.notice``。优先拼完整的流式增量。
    """

    deltas = [
        str(event.get("text") or "")
        for event in events
        if event.get("type") == "response.text.delta"
    ]
    if deltas and "".join(deltas).strip():
        return "".join(deltas)
    for event in reversed(events):
        if event.get("type") == "reply_text" and event.get("text"):
            return str(event["text"])
    for event in reversed(events):
        if event.get("type") == "control.complete" and event.get("notice"):
            return str(event["notice"])
    for event in reversed(events):
        if event.get("type") == "turn.error" and event.get("message"):
            return str(event["message"])
    return str(fallback or "")


@dataclass
class TurnResult:
    text: str
    reply: str
    route_kind: str
    route_reason: str
    context_source: str
    tool_calls: list[dict] = field(default_factory=list)
    plan_needs: list[dict] = field(default_factory=list)
    timing: dict[str, Any] = field(default_factory=dict)
    events: list[dict] = field(default_factory=list)
    turn: Any = None

    @property
    def tool_names(self) -> list[str]:
        names: list[str] = []
        for item in self.tool_calls:
            name = str(item.get("tool_name") or item.get("name") or "")
            if name and name not in names:
                names.append(name)
        return names


class EvalSession:
    """一条 WebSocket 会话的验收驱动。"""

    def __init__(
        self,
        settings: Settings,
        *,
        llm: Any | None = None,
        weather: Any | None = None,
        search: Any | None = None,
        tools: ToolRegistry | None = None,
        capabilities: frozenset[str] = FULL_CAPABILITIES,
        profiles: Any | None = None,
        tts: Any | None = None,
        ws: EvalWS | None = None,
        asr: EvalASR | None = None,
        device_id: str = "unknown",
        control_channel: Any | None = None,
    ) -> None:
        self.settings = settings
        self.owns_llm = llm is None
        self.llm = llm if llm is not None else OpenAICompatibleLLM(settings)
        self.tools = tools if tools is not None else ToolRegistry(
            settings, weather=weather, search=search
        )
        self.ws = ws if ws is not None else EvalWS()
        self.asr = asr if asr is not None else EvalASR()
        self.tts = tts if tts is not None else EvalTTS()
        pipeline_kwargs = {"tools": self.tools}
        if "profiles" in inspect.signature(AgentPipeline).parameters:
            pipeline_kwargs["profiles"] = profiles
        elif profiles is not None:
            raise TypeError("this AgentPipeline build does not accept profiles")
        self.pipeline = AgentPipeline(
            settings,
            self.asr,
            self.llm,
            self.tts,
            **pipeline_kwargs,
        )
        self.session = ConnectionSession(
            websocket=self.ws,
            pipeline=self.pipeline,
            capabilities=capabilities,
            device_id=device_id,
        )
        if control_channel is not None:
            from app.core.protocol import SERVER_CONTROL_FEATURES

            self.session.control_features = frozenset(SERVER_CONTROL_FEATURES)
            self.session.control_revision = 17
            self.session.control_channel = control_channel
        self._turn_id = 0

    async def say(self, text: str, *, silence_ms: int = 0) -> TurnResult:
        self._turn_id += 1
        before = len(self.ws.events)
        self.ws.first_frame_at = None
        self.asr.text = text
        turn = TurnState(
            id=self._turn_id,
            owner_key=self.session.session_key,
            committed_at=time.monotonic(),
            silence_ms=silence_ms,
        )
        await self.session.process_utterance(
            bytes(3200), silence_ms=silence_ms, turn=turn
        )
        events = self.ws.events[before:]
        reply = reply_from_events(events, str(turn.pending_assistant_text or ""))
        return TurnResult(
            text=text,
            reply=reply,
            route_kind=str(turn.route_kind or ""),
            route_reason=str(turn.route_reason or ""),
            context_source=str(turn.context_source or ""),
            tool_calls=list(getattr(turn, "tool_calls", []) or []),
            plan_needs=list(getattr(turn, "plan_needs", []) or []),
            timing=timing_snapshot(turn, self.ws),
            events=events,
            turn=turn,
        )

    async def close(self) -> None:
        try:
            await self.session.cancel_tasks()
        except Exception:
            pass
        try:
            await self.tools.aclose()
        except Exception:
            pass
        if self.owns_llm:
            try:
                await self.llm.aclose()
            except Exception:
                pass


class CachedWeather:
    """Real QWeather calls, memoised per (tool, city, days/types) in one run.

    同时记录每次真实调用、耗时与命中情况，便于在报告里区分
    “真实查到了” 与 “同一进程里复用了刚查到的快照”。
    """

    def __init__(self, inner: Any) -> None:
        self.inner = inner
        self.cache: dict[str, Any] = {}
        self.calls: list[dict[str, Any]] = []

    async def _call(self, name: str, key: str, fn):
        if key in self.cache:
            self.calls.append({"name": name, "key": key, "cached": True, "ms": 0})
            return self.cache[key]
        started = time.perf_counter()
        try:
            value = await fn()
        except Exception as exc:  # 保留真实错误供断言/报告
            self.calls.append(
                {
                    "name": name,
                    "key": key,
                    "cached": False,
                    "ms": round((time.perf_counter() - started) * 1000),
                    "error": f"{type(exc).__name__}: {str(exc)[:200]}",
                }
            )
            raise
        self.cache[key] = value
        self.calls.append(
            {
                "name": name,
                "key": key,
                "cached": False,
                "ms": round((time.perf_counter() - started) * 1000),
            }
        )
        return value

    async def get_weather(self, city: str | None = None, days: int = 2):
        key = f"weather|{city}|{days}"
        return await self._call(
            "get_weather", key, lambda: self.inner.get_weather(city=city, days=days)
        )

    async def get_air_quality(self, city: str | None = None):
        key = f"air|{city}"
        return await self._call(
            "get_air_quality", key, lambda: self.inner.get_air_quality(city=city)
        )

    async def get_life_indices(self, city: str | None = None, types=None):
        key = f"life|{city}|{sorted(types or [])}"
        return await self._call(
            "get_life_index",
            key,
            lambda: self.inner.get_life_indices(city=city, types=types),
        )

    async def get_weather_warning(self, city: str | None = None):
        key = f"warning|{city}"
        return await self._call(
            "get_weather_warning",
            key,
            lambda: self.inner.get_weather_warning(city=city),
        )

    async def aclose(self) -> None:
        closer = getattr(self.inner, "aclose", None)
        if closer is not None:
            await closer()


__all__ = [
    "CachedWeather",
    "EvalASR",
    "EvalSession",
    "EvalTTS",
    "EvalWS",
    "FULL_CAPABILITIES",
    "FixedLLM",
    "TurnResult",
    "eval_settings",
    "reply_from_events",
    "timing_snapshot",
]
