from __future__ import annotations

import asyncio
import json

from app.services.asr import MockASR
from app.services.llm import MockLLM
from app.services.pipeline import AgentPipeline, ConnectionSession
from app.core.settings import Settings
from app.services.tts import MockTTS


class FakeWebSocket:
    def __init__(self) -> None:
        self.texts: list[str] = []
        self.bytes = 0
        self.closed = False

    async def send_text(self, text: str) -> None:
        self.texts.append(text)

    async def send_bytes(self, data: bytes) -> None:
        self.bytes += len(data)

    async def close(self) -> None:
        self.closed = True


def make_session(websocket: FakeWebSocket) -> ConnectionSession:
    settings = Settings()
    pipeline = AgentPipeline(
        settings,
        MockASR(),
        MockLLM(),
        MockTTS(settings.sample_rate),
    )
    return ConnectionSession(websocket=websocket, pipeline=pipeline)


def test_end_session_sends_device_command() -> None:
    websocket = FakeWebSocket()
    session = make_session(websocket)

    async def run() -> None:
        await session.end_session("idle_timeout", silent=True)
        messages = [json.loads(text) for text in websocket.texts]
        assert messages[-1] == {
            "type": "agent.command",
            "action": "end_session",
            "reason": "idle_timeout",
            "silent": True,
        }
        await session.cancel_tasks()

    asyncio.run(run())


def test_show_weather_command() -> None:
    websocket = FakeWebSocket()
    session = make_session(websocket)

    async def run() -> None:
        await session.end_session(
            "user_show_display",
            silent=True,
            action="show_weather",
        )
        messages = [json.loads(text) for text in websocket.texts]
        assert messages[-1]["type"] == "agent.command"
        assert messages[-1]["action"] == "show_weather"
        assert messages[-1]["silent"] is True
        await session.cancel_tasks()

    asyncio.run(run())


class FixedASR:
    def __init__(self, text: str) -> None:
        self._text = text

    async def transcribe(self, _pcm: bytes, **_kwargs) -> str:
        return self._text

    async def aclose(self) -> None:
        return None


def make_intent_session(websocket: FakeWebSocket, text: str) -> ConnectionSession:
    settings = Settings()
    pipeline = AgentPipeline(
        settings,
        FixedASR(text),
        MockLLM(),
        MockTTS(settings.sample_rate),
    )
    return ConnectionSession(websocket=websocket, pipeline=pipeline)


def test_show_display_utterance_sends_show_weather() -> None:
    websocket = FakeWebSocket()
    session = make_intent_session(websocket, "屏幕显示")

    async def run() -> None:
        await session.process_utterance(b"\x00\x00" * 16000)
        messages = [json.loads(text) for text in websocket.texts]
        assert messages[-1]["type"] == "agent.command"
        assert messages[-1]["action"] == "show_weather"
        await session.cancel_tasks()

    asyncio.run(run())


def test_end_utterance_sends_end_session() -> None:
    websocket = FakeWebSocket()
    session = make_intent_session(websocket, "不想对话了")

    async def run() -> None:
        await session.process_utterance(b"\x00\x00" * 16000)
        messages = [json.loads(text) for text in websocket.texts]
        assert messages[-1]["type"] == "agent.command"
        assert messages[-1]["action"] == "end_session"
        assert messages[-1]["silent"] is False
        await session.cancel_tasks()

    asyncio.run(run())


class EmptyASR:
    async def transcribe(self, _pcm: bytes, **_kwargs) -> str:
        return ""

    async def aclose(self) -> None:
        return None


def test_empty_asr_speaks_fallback() -> None:
    websocket = FakeWebSocket()
    settings = Settings()
    pipeline = AgentPipeline(
        settings,
        EmptyASR(),
        MockLLM(),
        MockTTS(settings.sample_rate),
    )
    session = ConnectionSession(websocket=websocket, pipeline=pipeline)

    async def run() -> None:
        await session.process_utterance(b"\x00\x00" * 16000, 480)
        messages = [json.loads(text) for text in websocket.texts]
        types = [message["type"] for message in messages]
        assert "reply_text" in types
        assert types[-1] == "response.audio.done"
        assert websocket.bytes > 0  # the prompt is spoken, not just displayed
        await session.cancel_tasks()

    asyncio.run(run())
