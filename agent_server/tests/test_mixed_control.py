"""Stage-1 mixed device-control + content orchestration (R06)."""
from __future__ import annotations

import asyncio
import json

import pytest

from app.agent.mixed_intent import split_control_content
from app.agent.tools import ToolRegistry
from app.core.protocol import SERVER_CONTROL_FEATURES
from app.core.settings import Settings
from app.services.pipeline import AgentPipeline, ConnectionSession


class FakeWS:
    def __init__(self) -> None:
        self.events: list[dict] = []
        self.frames = 0

    async def send_text(self, text: str) -> None:
        self.events.append(json.loads(text))

    async def send_bytes(self, _data: bytes) -> None:
        self.frames += 1

    async def close(self) -> None:
        return None


class FixedASR:
    def __init__(self, text: str) -> None:
        self.text = text

    async def transcribe(self, _pcm: bytes, **_kwargs) -> str:
        return self.text

    async def aclose(self) -> None:
        return None


class FastTTS:
    async def stream(self, _text: str, **_kwargs):
        yield bytes(640)

    async def aclose(self) -> None:
        return None


class StubWeather:
    async def get_weather(self, city=None, days=1):
        return {
            "city": city or "西安",
            "current": {"weather": "晴", "temperature_c": 12},
            "forecast": [],
        }

    async def aclose(self) -> None:
        return None


class FixedLLM:
    def __init__(self, reply: str = "从前有一只小兔子，住在月亮树下。") -> None:
        self.reply = reply
        self.calls: list[list[dict]] = []

    async def chat(self, messages, **_kwargs) -> str:
        self.calls.append(messages)
        return self.reply

    async def chat_with_tools(self, messages, tools=None, runner=None, **_kwargs):
        self.calls.append(messages)
        return self.reply

    async def aclose(self) -> None:
        return None


class FakeControlChannel:
    def __init__(self, mode: str = "success") -> None:
        self.mode = mode
        self.revision = 17
        self.muted = False
        self.calls = 0
        self.percent = 40
        self.executed: list[object] = []

    def cancel(self, _turn_id=None) -> None:
        return None

    async def execute(self, _turn, plan) -> dict:
        self.calls += 1
        self.executed.append(plan)
        if self.mode == "timeout":
            return {
                "success": False,
                "code": "timeout",
                "request_id": f"req-{self.calls}",
                "data": {},
                "persistence": "none",
            }
        if self.mode == "reject":
            return {
                "success": False,
                "code": "rejected",
                "request_id": f"req-{self.calls}",
                "data": {},
                "persistence": "none",
            }
        params = dict(plan.params or {})
        if plan.action == "set_volume":
            self.percent = int(params.get("percent", self.percent))
        elif plan.action == "adjust_volume":
            self.percent = max(0, min(100, self.percent + int(params.get("delta", 0))))
        self.revision += 1
        data = {
            "revision": self.revision,
            "percent": self.percent,
            "volume": round(self.percent * 0.8),
            "muted": self.muted,
            "on": True,
        }
        return {
            "success": True,
            "code": "ok",
            "request_id": f"req-{self.calls}",
            "data": data,
            "persistence": "pending",
        }


def make_session(text: str, mode: str = "success"):
    settings = Settings(
        default_city="西安",
        send_greeting=False,
        voice_stream_reply=False,
        voice_trace=False,
        tts_prebuffer_ms=20,
        tts_buffer_low_ms=0,
        tts_burst_ms=20,
        tts_send_tick_ms=1,
    )
    tools = ToolRegistry(settings, weather=StubWeather(), search=None)
    ws = FakeWS()
    llm = FixedLLM()
    session = ConnectionSession(
        websocket=ws,
        pipeline=AgentPipeline(
            settings,
            FixedASR(text),
            llm,
            FastTTS(),
            tools=tools,
        ),
        capabilities=frozenset({"turn_v1", "control_v1"}),
    )
    session.control_features = frozenset(SERVER_CONTROL_FEATURES)
    session.control_revision = 17
    session.control_channel = FakeControlChannel(mode=mode)
    return session, tools, ws, llm


def replies(ws: FakeWS) -> list[str]:
    return [str(e.get("text") or "") for e in ws.events if e.get("type") == "reply_text"]


def test_split_control_content_guards_quotes_hypotheticals_and_negation() -> None:
    request = split_control_content("把音量调到三十，再给我讲个故事")
    assert request is not None
    assert request.control_decision.action == "set_volume"
    assert request.control_decision.params == {"percent": 30}
    assert request.content_text == "给我讲个故事"
    assert request.requires_control_success is False

    for unsafe in (
        "“把音量调到三十”，再讲个故事",
        "如果音量调到三十，再讲个故事",
        "把音量调到三十，再把亮度调到五十",
        "音量不要调大，再讲个故事",
        "别把音量调到三十，再讲个故事",
        "把‘关屏’用英语怎么说",
    ):
        assert split_control_content(unsafe) is None, unsafe

    conditional = split_control_content("调小了再讲故事，别吵醒人")
    assert conditional is not None
    assert conditional.control_decision.action == "adjust_volume"
    assert conditional.requires_control_success is True
    assert conditional.content_text == "讲故事"


@pytest.mark.parametrize("mode", ["timeout", "reject"])
def test_r06_control_failure_reported_content_still_answered_for_explicit_standalone(
    mode: str,
) -> None:
    async def run() -> None:
        session, tools, ws, llm = make_session(
            "把音量调到三十，再给我讲个故事", mode=mode
        )
        try:
            await session.process_utterance(bytes(3200))
            assert session.control_channel.calls == 1
            assert len(llm.calls) == 1
            text = replies(ws)[-1]
            assert text.endswith(llm.reply)
            assert (
                "没有收到设备确认" in text
                or "没有成功" in text
                or "没有执行" in text
                or "失败" in text
            )
            assert session.history[-1]["content"] == text
            assert session.history[-2]["content"] == "把音量调到三十，再给我讲个故事"
        finally:
            await session.cancel_tasks()
            await tools.aclose()

    asyncio.run(run())


def test_r06_control_success_sends_once_and_then_content() -> None:
    async def run() -> None:
        session, tools, ws, llm = make_session("把音量调到三十，再给我讲个故事")
        try:
            await session.process_utterance(bytes(3200))
            assert session.control_channel.calls == 1
            assert len(llm.calls) == 1
            assert "音量已调到百分之30" in replies(ws)[-1]
            assert llm.reply in replies(ws)[-1]
            assert len(replies(ws)) == 1
            assert session.control_channel.percent == 30
            assert session.history[-1]["content"] == replies(ws)[-1]
        finally:
            await session.cancel_tasks()
            await tools.aclose()

    asyncio.run(run())


@pytest.mark.parametrize("mode", ["timeout", "reject"])
def test_r06_conditional_content_waits_for_confirmed_receipt(mode: str) -> None:
    async def run() -> None:
        session, tools, ws, llm = make_session(
            "把音量调小一点再讲故事，别吵醒人", mode=mode
        )
        try:
            await session.process_utterance(bytes(3200))
            assert session.control_channel.calls == 1
            assert llm.calls == []
            text = replies(ws)[-1]
            assert "小兔子" not in text
            assert (
                "没有收到设备确认" in text
                or "没有成功" in text
                or "没有执行" in text
                or "失败" in text
            )
        finally:
            await session.cancel_tasks()
            await tools.aclose()

    asyncio.run(run())


def test_r06_conditional_content_proceeds_after_confirmed_adjustment() -> None:
    async def run() -> None:
        session, tools, ws, llm = make_session(
            "把音量调小一点再讲故事，别吵醒人", mode="success"
        )
        try:
            await session.process_utterance(bytes(3200))
            assert session.control_channel.calls == 1
            assert len(llm.calls) == 1
            assert session.control_channel.executed[0].action == "adjust_volume"
            text = replies(ws)[-1]
            assert "音量已调到百分之30" in text
            assert llm.reply in text
        finally:
            await session.cancel_tasks()
            await tools.aclose()

    asyncio.run(run())
