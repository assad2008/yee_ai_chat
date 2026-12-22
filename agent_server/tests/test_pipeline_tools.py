from __future__ import annotations

import asyncio
import json

from app.services.llm import LLMAnswer
from app.services.pipeline import AgentPipeline, ConnectionSession
from app.core.settings import Settings
from app.services.tts import MockTTS


class FakeWebSocket:
    def __init__(self) -> None:
        self.texts: list[str] = []
        self.audio_frames: int = 0

    async def send_text(self, text: str) -> None:
        self.texts.append(text)

    async def send_bytes(self, _data: bytes) -> None:
        self.audio_frames += 1

    async def close(self) -> None:
        return None


class FixedASR:
    def __init__(self, text: str = "今天天气怎么样") -> None:
        self.text = text

    async def transcribe(self, _pcm: bytes, **_kwargs) -> str:
        return self.text

    async def aclose(self) -> None:
        return None


class FakeTools:
    def __init__(self, result: str = '{"city":"西安","current":{"weather":"晴"}}') -> None:
        self.result = result
        self.last_context = None
        self.executed: list[tuple[str, object]] = []

    def specs(self, settings=None) -> list[dict]:
        return [
            {
                "type": "function",
                "function": {
                    "name": "get_weather",
                    "description": "查询天气",
                    "parameters": {"type": "object", "properties": {}},
                },
            }
        ]

    def system_hint(self, settings=None) -> str:
        return "TOOL_HINT 今天是测试日期。"

    async def execute(self, name: str, arguments, context=None) -> str:
        self.last_context = context
        self.executed.append((name, arguments))
        return self.result

    async def aclose(self) -> None:
        return None


class CapturingLLM:
    def __init__(self, *, call_tool: bool = False) -> None:
        self.messages: list[dict] | None = None
        self.tools: list[dict] | None = None
        self.runner = None
        self.activity_callback = None
        self.chat_calls = 0
        self._call_tool = call_tool

    async def chat_with_tools(
        self, messages, tools, runner, activity_callback=None, settings=None
    ) -> LLMAnswer:
        self.messages = messages
        self.tools = tools
        self.runner = runner
        self.activity_callback = activity_callback
        if activity_callback is not None:
            await activity_callback()
        if self._call_tool and runner is not None:
            await runner("get_weather", "{}")
        return LLMAnswer(text="西安今天是晴天。", reasoning_content="需要查天气")

    async def chat(self, messages, settings=None) -> str:
        self.messages = messages
        self.chat_calls += 1
        return "西安今天是晴天。"

    async def aclose(self) -> None:
        return None


def make_session(
    text: str,
    *,
    tools: FakeTools | None = None,
    llm: CapturingLLM | None = None,
) -> tuple[ConnectionSession, CapturingLLM, FakeTools, FakeWebSocket]:
    settings = Settings()
    llm = llm or CapturingLLM()
    tools = tools or FakeTools()
    websocket = FakeWebSocket()
    pipeline = AgentPipeline(
        settings,
        FixedASR(text),
        llm,
        MockTTS(settings.sample_rate),
        tools=tools,
    )
    session = ConnectionSession(websocket=websocket, pipeline=pipeline)
    return session, llm, tools, websocket


def test_high_confidence_request_runs_the_tool_directly() -> None:
    session, llm, tools, websocket = make_session("今天天气怎么样")

    asyncio.run(session.process_utterance(b"\x00\x00" * 16000))

    # The server ran the tool itself, so the model only composes the answer.
    assert tools.executed == [("get_weather", {"days": 1})]
    assert tools.last_context.session_key == session.session_key
    assert llm.chat_calls == 1
    assert llm.tools is None
    assert llm.runner is None

    assert llm.messages is not None
    assert llm.messages[0]["role"] == "system"
    assert "get_weather" in llm.messages[0]["content"]
    assert '"weather":"晴"' in llm.messages[0]["content"]
    assert "TOOL_HINT" not in llm.messages[0]["content"]
    assert llm.messages[1] == {"role": "user", "content": "今天天气怎么样"}

    # The tool result is per-turn context, not part of the conversation.
    assert "TOOL_HINT" not in session.history[0]["content"]
    assert session.history[-1] == {
        "role": "assistant",
        "content": "西安今天是晴天。",
    }

    texts = [json.loads(text) for text in websocket.texts]
    assert any(item.get("type") == "agent.activity" for item in texts)
    assert any(item.get("type") == "reply_text" for item in texts)
    assert any(item.get("type") == "response.audio.done" for item in texts)
    assert websocket.audio_frames > 0


def test_unmatched_request_keeps_tools_for_the_model() -> None:
    llm = CapturingLLM(call_tool=True)
    session, llm, tools, websocket = make_session("你好小艾", llm=llm)

    asyncio.run(session.process_utterance(b"\x00\x00" * 16000))

    assert tools.executed == [("get_weather", {})]
    assert tools.last_context.session_key == session.session_key
    assert llm.tools and llm.tools[0]["function"]["name"] == "get_weather"
    assert llm.runner is not None
    assert llm.messages is not None
    assert "TOOL_HINT" in llm.messages[0]["content"]
    assert session.history[-1] == {
        "role": "assistant",
        "content": "西安今天是晴天。",
        "reasoning_content": "需要查天气",
    }

    texts = [json.loads(text) for text in websocket.texts]
    assert any(item.get("type") == "reply_text" for item in texts)
    assert websocket.audio_frames > 0


def test_direct_tool_error_falls_back_to_the_model() -> None:
    session, llm, tools, websocket = make_session(
        "今天天气怎么样",
        tools=FakeTools(result='{"error":"上游超时"}'),
    )

    asyncio.run(session.process_utterance(b"\x00\x00" * 16000))

    assert tools.executed == [("get_weather", {"days": 1})]
    assert llm.tools and llm.tools[0]["function"]["name"] == "get_weather"
    assert llm.runner is not None
    assert llm.messages is not None
    assert "TOOL_HINT" in llm.messages[0]["content"]
    assert "上游超时" not in llm.messages[0]["content"]

    texts = [json.loads(text) for text in websocket.texts]
    assert any(item.get("type") == "reply_text" for item in texts)
