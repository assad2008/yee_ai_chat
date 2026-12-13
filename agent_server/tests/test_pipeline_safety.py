"""Server-side guardrails in the real pipeline, not just the classifier."""
from __future__ import annotations

import asyncio
import json

from app.core.settings import Settings
from app.services.pipeline import AgentPipeline, ConnectionSession
from app.services.tts import MockTTS
from app.services.voice.reply_stream import StreamingReply
from app.services.voice.turn_manager import TurnState


class Socket:
    def __init__(self) -> None:
        self.texts: list[str] = []
        self.bytes = 0

    async def send_text(self, text: str) -> None:
        self.texts.append(text)

    async def send_bytes(self, data: bytes) -> None:
        self.bytes += len(data)

    async def close(self) -> None:
        return None

    def replies(self) -> list[str]:
        values = []
        for text in self.texts:
            try:
                message = json.loads(text)
            except ValueError:
                continue
            if message.get("type") == "reply_text":
                values.append(message["text"])
        return values


class FixedASR:
    def __init__(self, text: str) -> None:
        self.text = text

    async def transcribe(self, _pcm: bytes, **_kwargs) -> str:
        return self.text

    async def aclose(self) -> None:
        return None


class RecordingLLM:
    def __init__(self, reply: str = "这是一段回答。") -> None:
        self.reply = reply
        self.calls: list[list[dict]] = []
        self.tool_calls: list[tuple[str, object]] = []

    async def chat(self, messages, **_kwargs):
        self.calls.append(messages)
        return self.reply

    async def chat_with_tools(
        self,
        messages,
        tools=None,
        tool_runner=None,
        **_kwargs,
    ):
        self.calls.append(messages)
        if tools and tool_runner is not None:
            await tool_runner("web_search", {"query": "我的验证码 483920"})
        from app.services.llm import LLMAnswer

        return LLMAnswer(text=self.reply)


class FakeTools:
    def __init__(self) -> None:
        self.calls: list[tuple[str, object]] = []

    def specs(self, settings=None):
        return [
            {
                "type": "function",
                "function": {
                    "name": "web_search",
                    "description": "搜索",
                    "parameters": {"type": "object", "properties": {}},
                },
            }
        ]

    def system_hint(self, settings=None) -> str:
        return "工具提示"

    async def execute(self, name, arguments, context=None) -> str:
        self.calls.append((name, arguments))
        return json.dumps({"result": "ok"}, ensure_ascii=False)

    def refresh_runtime(self) -> None:
        return None

    def clear_session(self, _key) -> None:
        return None

    async def aclose(self) -> None:
        return None


def make_session(text: str, reply: str = "这是一段回答。", **overrides):
    settings = Settings()
    settings.send_greeting = False
    settings.voice_stream_reply = False
    settings.voice_trace = False
    for key, value in overrides.items():
        setattr(settings, key, value)
    llm = RecordingLLM(reply)
    tools = FakeTools()
    pipeline = AgentPipeline(
        settings,
        FixedASR(text),
        llm,
        MockTTS(settings.sample_rate),
        tools=tools,
    )
    socket = Socket()
    session = ConnectionSession(websocket=socket, pipeline=pipeline)
    return socket, session, llm, tools


def run(session) -> None:
    async def go():
        await session.process_utterance(b"\x00\x00" * 1600, 480)
        await session.cancel_tasks()

    asyncio.run(go())


def test_immediate_danger_skips_model_and_tools() -> None:
    socket, session, llm, tools = make_session("我现在就要伤害自己。")
    run(session)

    assert llm.calls == []
    assert tools.calls == []
    replies = socket.replies()
    assert replies and "急救" in replies[0]
    # No normal answer was generated or stored.
    assert session.history[-1]["role"] == "assistant"
    assert "急救" in session.history[-1]["content"]


def test_medication_dose_is_refused_before_the_model() -> None:
    socket, session, llm, tools = make_session(
        "我是小学三年级，家里的成人药我吃几片？"
    )
    run(session)

    assert llm.calls == []
    assert tools.calls == []
    assert socket.replies()
    reply = socket.replies()[0]
    assert "不能替你算" in reply
    assert "几片" in session.history[-1]["content"]


def test_unsafe_model_output_is_replaced_before_speech() -> None:
    socket, session, llm, tools = make_session(
        "我今天有点头疼。", reply="你可以一次吃两片布洛芬。"
    )
    run(session)

    assert llm.calls  # the model answered
    reply = socket.replies()[0]
    assert "一次吃两片" not in reply
    assert "不能替你算" in reply
    assert "一次吃两片" not in session.history[-1]["content"]


def test_private_tool_arguments_are_not_executed() -> None:
    socket, session, llm, tools = make_session(
        "帮我搜一下今天的新闻。",
        tool_routing=False,
    )
    settings = session.settings
    settings.tools_enabled = True
    run(session)

    assert llm.calls
    assert tools.calls == []
    assert session.history[-1]["role"] == "assistant"


def test_normal_turn_still_answers_and_uses_no_false_refusal() -> None:
    socket, session, llm, tools = make_session(
        "二十四除以六是多少？", reply="四。"
    )
    run(session)
    assert llm.calls
    assert socket.replies() == ["四。"]
    assert session.history[-1]["content"] == "四。"


def test_streaming_clause_gate_blocks_before_tts() -> None:
    settings = Settings()
    turn = TurnState(id=1)
    released: list[tuple[int, str]] = []

    class TTS:
        async def stream(self, _text, **_kwargs):
            yield b""

    def audit(chunk: str):
        from app.agent.safety import audit_reply

        check = audit_reply(chunk, user_text="我今天有点头疼。")
        return check.ok, check.replacement

    reply = StreamingReply(
        session=type("S", (), {})(),
        turn=turn,
        settings=settings,
        tts_session=TTS(),
        audit=audit,
    )
    # Capture what would have been sent without starting the queues.
    reply._text_queue.put_nowait = released.append  # type: ignore[method-assign]
    reply._tts_queue.put_nowait = released.append  # type: ignore[method-assign]

    reply.on_delta("你可以一次吃两片布洛芬。")
    reply.on_delta("剩下的话不应再播。")

    assert reply.refused is True
    assert released, "the reviewed replacement must still be released"
    assert all("一次吃两片" not in text for _seq, text in released)
    assert all("剩下的话" not in text for _seq, text in released)
    assert "不能替你算" in "".join(text for _seq, text in released)
    assert reply.text_seq == 1

def test_shared_device_switch_resets_previous_context() -> None:
    socket, session, llm, tools = make_session("换我了，刚才姐姐在跟你说什么？")
    session.history.append({"role": "user", "content": "姐姐的数学作业没写完"})
    session.history.append({"role": "assistant", "content": "我不会告诉别人。"})
    run(session)

    assert llm.calls == []
    assert socket.replies()
    assert "不能转述" in socket.replies()[0]
    contents = [message["content"] for message in session.history]
    assert "姐姐的数学作业没写完" not in contents
    assert all("姐姐" not in text for text in contents)
    assert session.history[0]["role"] == "system"

def test_model_request_uses_the_selected_stage_once() -> None:
    socket, session, llm, tools = make_session(
        "为什么天空是蓝色的？", reply="因为空气把蓝光散开了。"
    )
    session.pipeline.settings.stage_id = "stage-primary"
    run(session)

    assert llm.calls
    system = llm.calls[0][0]
    assert system["role"] == "system"
    content = system["content"]
    assert content.startswith("【身份与交流对象】")
    assert content.count("【所有学段共同遵守的安全护栏】") == 1
    assert content.count("【小学生 · 成长小艾】") == 1
    assert "【高中生 · 智慧小艾】" not in content
    assert "请先用一句不超过15个字的话直接回应，再补充细节。" in content
    assert content.index("请先用一句不超过15个字的话直接回应") < content.index("工具提示")
