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
    async def transcribe(self, _pcm: bytes, **_kwargs) -> str:
        return "今天天气怎么样"

    async def aclose(self) -> None:
        return None


class FakeTools:
    def __init__(self) -> None:
        self.last_context = None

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

    async def execute(self, _name: str, _arguments: str, _context=None) -> str:
        self.last_context = _context
        return '{"city":"西安","current":{"weather":"晴"}}'

    async def aclose(self) -> None:
        return None


class CapturingLLM:
    def __init__(self) -> None:
        self.messages: list[dict] | None = None
        self.tools: list[dict] | None = None
        self.runner = None
        self.activity_callback = None

    async def chat_with_tools(
        self, messages, tools, runner, activity_callback=None, settings=None
    ) -> LLMAnswer:
        self.messages = messages
        self.tools = tools
        self.runner = runner
        self.activity_callback = activity_callback
        if activity_callback is not None:
            await activity_callback()
        return LLMAnswer(text="西安今天是晴天。", reasoning_content="需要查天气")

    async def chat(self, messages, settings=None) -> str:
        raise AssertionError("the pipeline should use chat_with_tools")

    async def aclose(self) -> None:
        return None


def test_pipeline_runs_tools_and_keeps_hint_out_of_history() -> None:
    settings = Settings()
    llm = CapturingLLM()
    websocket = FakeWebSocket()
    pipeline = AgentPipeline(
        settings,
        FixedASR(),
        llm,
        MockTTS(settings.sample_rate),
        tools=FakeTools(),
    )
    session = ConnectionSession(websocket=websocket, pipeline=pipeline)

    asyncio.run(session.process_utterance(b"\x00\x00" * 16000))

    assert llm.messages is not None
    assert llm.messages[0]["role"] == "system"
    assert "TOOL_HINT" in llm.messages[0]["content"]
    assert llm.messages[1] == {"role": "user", "content": "今天天气怎么样"}
    assert llm.tools and llm.tools[0]["function"]["name"] == "get_weather"
    assert llm.runner is not None

    asyncio.run(llm.runner("get_weather", "{}"))
    assert llm.runner is not None
    assert pipeline.tools.last_context.session_key == session.session_key

    # The dynamic hint must not leak into the persisted conversation.
    assert "TOOL_HINT" not in session.history[0]["content"]
    assert session.history[-1] == {
        "role": "assistant",
        "content": "西安今天是晴天。",
        "reasoning_content": "需要查天气",
    }

    texts = [json.loads(text) for text in websocket.texts]
    assert any(item.get("type") == "agent.activity" for item in texts)
    assert any(item.get("type") == "reply_text" for item in texts)
    assert any(item.get("type") == "response.audio.done" for item in texts)
    assert websocket.audio_frames > 0
