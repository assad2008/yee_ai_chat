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
from app.services.voice.turn_manager import TurnState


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
    assert splitter.feed("你好呀！") == ["你好呀！"]
    assert splitter.feed("今天的温度是 3.14，") == []
    assert splitter.feed("记得多穿点衣服。") == ["今天的温度是 3.14，记得多穿点衣服。"]
    assert splitter.flush() is None


def test_direct_tool_routing_maps_unambiguous_requests() -> None:
    from app.agent.router import route_tool

    assert route_tool("今天天气怎么样") == ("get_weather", {"days": 1})
    assert route_tool("北京明天会下雨吗") == ("get_weather", {"city": "北京", "days": 2})
    assert route_tool("帮我查一下恐龙") == ("web_search", {"query": "恐龙"})
    assert route_tool("一加一等于几") == ("calculate", {"expression": "1+1"})
    assert route_tool("三加五再加上七") == ("calculate", {"expression": "3+5+7"})
    assert route_tool("2+4", available=set()) is None
    for text in ("2026-12-22", "音量加四", "加五个点", "一加一等于三吗", "二零二六加一"):
        assert route_tool(text) is None, text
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


def test_simple_additions_never_control_device() -> None:
    from app.agent.device_intent import detect_device_intent
    from app.agent.router import route_tool

    for a in range(101):
        for b in range(101):
            expected = ("calculate", {"expression": f"{a}+{b}"})
            for text in (f"{a}+{b}", f"{a}加{b}", f"{a}加{b}等于几？"):
                decision = detect_device_intent(text)
                assert decision.decision == "chat", (text, decision)
                assert route_tool(text) == expected, text


def test_new_client_gets_text_and_audio_before_full_answer() -> None:
    async def run() -> None:
        gate = asyncio.Event()
        lead = "今天天气真不错，"
        rest = "你想去哪里玩？"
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


class DummyTools:
    """Tool registry that is enabled but must not run for plain chat."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def specs(self, settings=None):  # noqa: ANN001
        return [
            {
                "type": "function",
                "function": {
                    "name": f"tool_{index}",
                    "description": "test tool",
                    "parameters": {"type": "object", "properties": {}},
                },
            }
            for index in range(8)
        ]

    def system_hint(self, settings=None) -> str:  # noqa: ANN001
        return "可用的实时工具。"

    async def execute(self, name, arguments, context):  # noqa: ANN001
        self.calls.append(name)
        return "{}"

    def clear_session(self, _key: str) -> None:
        return None


def test_plain_chat_classifier_keeps_tool_needed_turns() -> None:
    from app.agent.intent import is_plain_chat

    assert is_plain_chat("讲个恐龙故事")
    assert is_plain_chat("你好小艾")
    assert is_plain_chat("给我讲个笑话")
    assert not is_plain_chat("今天天气怎么样")
    assert not is_plain_chat("那明天呢")
    assert not is_plain_chat("帮我算一下三十七加四十八")
    assert not is_plain_chat("现在几点")


def test_tools_enabled_but_unused_still_starts_early() -> None:
    async def run() -> None:
        gate = asyncio.Event()
        requests: list[dict] = []
        settings = Settings(
            voice_trace=False,
            nls_asr_streaming=False,
            send_greeting=False,
            voice_stream_reply=True,
            tool_routing=True,
        )

        async def provider():
            yield event("小猫推开门走了出去，")
            await gate.wait()
            yield event("然后呢？")
            yield b"data: [DONE]\n\n"

        async def handler(request):
            requests.append(json.loads(request.content))
            return httpx.Response(200, stream=Events(provider()))

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            socket = EventSocket()
            tools = DummyTools()
            pipeline = make_pipeline(settings, client, TTS())
            pipeline.tools = tools
            session = ConnectionSession(
                socket,
                pipeline,
                capabilities=frozenset({"turn_v1", "text_delta_v1"}),
            )
            async def recognize(_pcm, _settings, _turn):
                return "讲个恐龙故事"

            session._recognize = recognize  # type: ignore[method-assign]
            task = asyncio.create_task(session.process_utterance(b"pcm", 400))
            await asyncio.wait_for(socket.first_audio.wait(), timeout=2.0)
            assert not gate.is_set()
            assert requests and "tools" not in requests[0]
            assert "tool_0" not in json.dumps(requests[0])
            gate.set()
            await asyncio.wait_for(task, timeout=3.0)
            assert tools.calls == []
            assert "response.audio.done" in types(socket)
            await session.cancel_tasks()

    asyncio.run(run())


def test_tool_needed_request_keeps_full_list_and_waits() -> None:
    async def run() -> None:
        gate = asyncio.Event()
        requests: list[dict] = []
        settings = Settings(
            voice_trace=False,
            nls_asr_streaming=False,
            send_greeting=False,
            voice_stream_reply=True,
            tool_routing=True,
        )

        async def provider():
            yield event("我看看，")
            await gate.wait()
            yield event("今天适合出门。")
            yield b"data: [DONE]\n\n"

        async def handler(request):
            requests.append(json.loads(request.content))
            return httpx.Response(200, stream=Events(provider()))

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            socket = EventSocket()
            tools = DummyTools()
            pipeline = make_pipeline(settings, client, TTS())
            pipeline.tools = tools
            session = ConnectionSession(
                socket,
                pipeline,
                capabilities=frozenset({"turn_v1", "text_delta_v1"}),
            )

            async def recognize(_pcm, _settings, _turn):
                return "今天天气怎么样"

            session._recognize = recognize  # type: ignore[method-assign]
            task = asyncio.create_task(session.process_utterance(b"pcm", 400))
            for _ in range(100):
                if requests:
                    break
                await asyncio.sleep(0.01)
            assert requests and requests[0].get("tools")
            assert "tool_0" in json.dumps(requests[0])
            # No early audio: the answer waits for generation to finish.
            await asyncio.sleep(0.1)
            assert not socket.first_audio.is_set()
            gate.set()
            await asyncio.wait_for(task, timeout=3.0)
            assert socket.frames >= 1
            await session.cancel_tasks()

    asyncio.run(run())


def test_stale_explicit_turn_cancel_does_not_cancel_newest() -> None:
    async def run() -> None:
        settings = Settings(
            voice_trace=False,
            nls_asr_streaming=False,
            send_greeting=False,
        )
        socket = EventSocket()
        session = ConnectionSession(
            socket,
            AgentPipeline(settings, MockASR(), MockLLM(), MockTTS(settings.sample_rate)),
            capabilities=frozenset({"turn_v1", "cancel_v1"}),
        )
        newest = session._turns[2] = TurnState(id=2)
        await session.on_text(json.dumps({"type": "turn.cancel", "turn_id": 1}))
        assert not newest.cancelled
        assert any(
            event.get("type") == "turn.cancelled" and event.get("turn_id") == 1
            for event in socket.events
        )
        # Without an explicit id the legacy fallback still cancels the newest.
        await session.on_text(json.dumps({"type": "turn.cancel"}))
        assert newest.cancelled

    asyncio.run(run())


def test_malformed_uplink_frame_is_counted_and_rejected_for_new_protocol() -> None:
    async def run() -> None:
        settings = Settings(
            voice_trace=False,
            nls_asr_streaming=False,
            send_greeting=False,
        )
        pipeline = AgentPipeline(settings, MockASR(), MockLLM(), MockTTS(settings.sample_rate))
        session = ConnectionSession(EventSocket(), pipeline)
        session._uplink_strict = True
        from app.core.protocol import HEADER, MAGIC

        payload = bytes(320)
        packet = HEADER.pack(
            MAGIC, 1, 0, 1, len(payload), 0, b"\x00\x00\x00"
        ) + payload
        await session.on_audio(packet)
        assert session._uplink_bad_frames == 1
        assert not session.vad.in_speech
        # A full-size frame with a flipped payload byte is caught by CRC.
        from app.core.protocol import crc8

        payload = bytes(640)
        packet = HEADER.pack(
            MAGIC, 1, 20, 2, len(payload), (crc8(payload) ^ 0xFF), b"\x00\x00\x00"
        ) + payload
        await session.on_audio(packet)
        assert session._uplink_bad_crc == 1
        assert not session.vad.in_speech
        # Cleanup must not leave tasks behind.
        await session.cancel_tasks()

    asyncio.run(run())


def test_uplink_timestamp_gap_is_counted_across_wrap() -> None:
    settings = Settings(voice_trace=False, nls_asr_streaming=False, send_greeting=False)
    session = ConnectionSession(
        EventSocket(),
        AgentPipeline(settings, MockASR(), MockLLM(), MockTTS(settings.sample_rate)),
    )
    session._count_uplink_timestamp(1000, 1)
    session._count_uplink(1)
    session._count_uplink_timestamp(1020, 2)
    session._count_uplink(2)
    assert session._uplink_ts_bad == 0
    # Sequence is contiguous but the capture timestamp skipped 60 ms.
    session._count_uplink_timestamp(1100, 3)
    assert session._uplink_ts_bad == 1
    # 32-bit millisecond wrap is not a gap.
    session._last_uplink_ts = 0xFFFFFFF0
    session._last_uplink_seq = 3
    session._count_uplink_timestamp(16, 4)
    assert session._uplink_ts_bad == 1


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
