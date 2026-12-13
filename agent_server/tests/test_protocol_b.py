"""Stage B protocol: capability negotiation, early playback and cancel."""
from __future__ import annotations

import asyncio
import json

import httpx

from app.core.protocol import SERVER_CAPABILITIES, parse_hello, unpack_frames
from app.core.settings import Settings
from app.services.asr import MockASR
from app.services.llm import MockLLM, OpenAICompatibleLLM
from app.services.pipeline import AgentPipeline, ConnectionSession
from app.services.tts import MockTTS
from app.services.voice.reply_stream import SentenceSplitter


class Events(httpx.AsyncByteStream):
    def __init__(self, iterator):
        self.iterator = iterator

    async def __aiter__(self):
        async for block in self.iterator:
            yield block


def event(content: str) -> bytes:
    return (
        "data: " + json.dumps({"choices": [{"delta": {"content": content}}]}) + "\n\n"
    ).encode()


class EventSocket:
    def __init__(self) -> None:
        self.events: list[dict] = []
        self.frames = 0
        self.first_audio = asyncio.Event()
        self.first_text = asyncio.Event()

    async def send_text(self, body: str) -> None:
        event = json.loads(body)
        self.events.append(event)
        if event.get("type") == "response.text.delta":
            self.first_text.set()

    async def send_bytes(self, data: bytes) -> None:
        self.frames += len(unpack_frames(data))
        self.first_audio.set()

    async def close(self) -> None:
        return None


class TTS:
    def __init__(self) -> None:
        self.texts: list[str] = []
        self.closed = 0

    def new_session(self, _settings) -> "TTSSession":
        return TTSSession(self)

    async def aclose(self) -> None:
        return None


class TTSSession:
    def __init__(self, owner: TTS) -> None:
        self.owner = owner

    async def stream(self, text: str, **_kwargs):
        self.owner.texts.append(text)
        yield bytes(640)
        yield bytes(640)

    async def close(self) -> None:
        self.owner.closed += 1


def make_pipeline(settings: Settings, client: httpx.AsyncClient, tts) -> AgentPipeline:
    return AgentPipeline(
        settings,
        MockASR(),
        OpenAICompatibleLLM(settings, client),
        tts,
    )


def types(socket: EventSocket) -> list[str]:
    return [event["type"] for event in socket.events]


def test_capability_negotiation_and_old_hello() -> None:
    hello = parse_hello(
        json.dumps(
            {
                "type": "hello",
                "config": {
                    "capabilities": ["turn_v1", "text_delta_v1", "future_v9"],
                    "audio": {
                        "to_server": {"format": "pcm", "sample_rate": 16000}
                    },
                },
            }
        )
    )
    assert hello.capabilities == ("turn_v1", "text_delta_v1", "future_v9")

    old = parse_hello(
        json.dumps(
            {
                "type": "hello",
                "config": {"audio": {"to_server": {"format": "pcm"}}},
            }
        )
    )
    assert old.capabilities == ()
    assert "turn_v1" in SERVER_CAPABILITIES


def test_sentence_splitter_keeps_numbers_and_starts_early() -> None:
    splitter = SentenceSplitter()
    assert splitter.feed("你好呀，") == ["你好呀，"]
    assert splitter.feed("今天的温度是 3.14，") == ["今天的温度是 3.14，"]
    assert splitter.flush() is None


def test_direct_tool_routing_maps_unambiguous_requests() -> None:
    from app.agent.router import route_tool

    assert route_tool("今天天气怎么样") == ("get_weather", {"days": 1})
    assert route_tool("北京明天会下雨吗") == ("get_weather", {"city": "北京", "days": 2})
    assert route_tool("帮我查一下恐龙") == ("web_search", {"query": "恐龙"})
    assert route_tool("一加一等于几") == ("calculate", {"expression": "1+1"})
    assert route_tool("现在几点") == ("get_current_datetime", {})
    assert route_tool("今天农历几号") == ("get_lunar_date", {"date": "今天"})
    assert route_tool("今年冬至是哪天") == ("get_solar_term", {"name": "冬至"})
    # Cities outside the alias table go back to the model, which can still
    # pass an arbitrary city name to the weather service.
    assert route_tool("张家界天气") is None
    assert route_tool("预警是什么意思") is None
    assert route_tool("讲个恐龙故事") is None
    assert route_tool("你好小艾") is None
    assert route_tool("帮我打开客厅的灯") is None
    # A disabled tool is not called directly; the model path handles it.
    assert route_tool("今天天气怎么样", available={"get_current_datetime"}) is None


def test_new_client_gets_text_and_audio_before_full_answer() -> None:
    async def run() -> None:
        gate = asyncio.Event()
        lead = "你好呀，"
        rest = "今天想聊什么？"
        settings = Settings(
            voice_trace=False,
            nls_asr_streaming=False,
            send_greeting=False,
            voice_stream_reply=True,
            tool_routing=True,
        )

        async def provider():
            yield event(lead)
            await gate.wait()
            yield event(rest)
            yield b"data: [DONE]\n\n"

        async def handler(_request):
            return httpx.Response(200, stream=Events(provider()))

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            socket = EventSocket()
            session = ConnectionSession(
                socket,
                make_pipeline(settings, client, TTS()),
                capabilities=frozenset({"turn_v1", "text_delta_v1"}),
            )
            task = asyncio.create_task(session.process_utterance(bytes(16000), 400))
            await asyncio.wait_for(socket.first_audio.wait(), timeout=2.0)
            await asyncio.wait_for(socket.first_text.wait(), timeout=2.0)

            kinds = types(socket)
            assert "response.text.delta" in kinds
            assert "reply_text" not in kinds
            assert "response.audio.done" not in kinds
            assert socket.frames > 0
            first_text = "".join(
                item["text"]
                for item in socket.events
                if item["type"] == "response.text.delta"
            )
            assert lead in first_text

            gate.set()
            await asyncio.wait_for(task, timeout=3.0)
            kinds = types(socket)
            assert kinds.index("response.text.done") < kinds.index("response.audio.done")
            assert kinds.index("response.audio.done") < kinds.index("turn.done")
            assert "reply_text" not in kinds
            full = "".join(
                item["text"]
                for item in socket.events
                if item["type"] == "response.text.delta"
            )
            assert full == lead + rest
            assert socket.frames >= 2

    asyncio.run(run())


def test_turn_cancel_stops_early_audio_and_confirms() -> None:
    async def run() -> None:
        settings = Settings(
            voice_trace=False,
            nls_asr_streaming=False,
            send_greeting=False,
            voice_stream_reply=True,
        )
        never = asyncio.Event()

        async def provider():
            yield event("这是一段会被打断的回答。")
            await never.wait()
            yield b"data: [DONE]\n\n"

        async def handler(_request):
            return httpx.Response(200, stream=Events(provider()))

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            socket = EventSocket()
            tts = TTS()
            session = ConnectionSession(
                socket,
                make_pipeline(settings, client, tts),
                capabilities=frozenset({"turn_v1", "text_delta_v1", "cancel_v1"}),
            )
            task = asyncio.create_task(session.process_utterance(bytes(16000), 400))
            await asyncio.wait_for(socket.first_audio.wait(), timeout=2.0)
            await asyncio.wait_for(socket.first_text.wait(), timeout=2.0)
            await session.on_text(json.dumps({"type": "turn.cancel", "turn_id": 1}))

            async def cancelled() -> bool:
                return any(
                    item["type"] == "turn.cancelled" and item["turn_id"] == 1
                    for item in socket.events
                )

            for _ in range(300):
                if await cancelled():
                    break
                await asyncio.sleep(0.01)
            assert await cancelled()
            frames = socket.frames
            await asyncio.sleep(0.15)
            assert socket.frames == frames
            try:
                await asyncio.wait_for(task, timeout=2.0)
            except asyncio.CancelledError:
                pass
            assert "turn.done" not in types(socket)
            await session.cancel_tasks()

    asyncio.run(run())


class HelloSocket:
    def __init__(self, hello: str) -> None:
        self.hello = hello
        self.texts: list[dict] = []
        self.closed = False

    async def receive_text(self) -> str:
        return self.hello

    async def receive(self) -> dict:
        return {"type": "websocket.disconnect"}

    async def send_text(self, body: str) -> None:
        self.texts.append(json.loads(body))

    async def send_bytes(self, _data: bytes) -> None:
        return None

    async def close(self) -> None:
        self.closed = True


def test_hello_response_reports_intersection() -> None:
    async def run(hello_caps: list[str]) -> dict:
        hello = json.dumps(
            {
                "type": "hello",
                "config": {
                    "capabilities": hello_caps,
                    "audio": {"to_server": {"format": "pcm"}},
                },
            }
        )
        settings = Settings(
            mock_pipeline=True,
            voice_trace=False,
            send_greeting=False,
        )
        pipeline = AgentPipeline(
            settings, MockASR(), MockLLM(), MockTTS(settings.sample_rate)
        )
        socket = HelloSocket(hello)
        session = ConnectionSession(socket, pipeline)
        await session.run()
        return socket.texts[0]

    new = asyncio.run(run(["turn_v1", "text_delta_v1", "future"]))
    assert new["type"] == "hello_response"
    assert new["capabilities"] == ["turn_v1", "text_delta_v1"]
    assert new["send_greeting"] is False
    assert "idle_timeout_s" in new

    old = asyncio.run(run([]))
    assert old["capabilities"] == []
