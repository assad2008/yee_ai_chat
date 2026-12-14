"""Latency invariants with deterministic provider and transport gates."""
import asyncio
import json

import httpx
import pytest

from app.core.protocol import FRAME_BYTES, crc8, unpack_frames
from app.core.settings import Settings
from app.services.asr import MockASR
from app.services.llm import MockLLM, OpenAICompatibleLLM
from app.services.pipeline import AgentPipeline, ConnectionSession, EnergyVAD
from app.services.tts import AlibabaTTS, MockTTS, TTSError
from app.services.voice.reply_stream import StreamingReply
from app.services.voice.turn_manager import TurnState
from app.services.voice_stream import VoiceStream


class Socket:
    def __init__(self):
        self.events = []
        self.started = asyncio.Event()

    async def send_text(self, body):
        self.events.append(json.loads(body))

    async def send_bytes(self, data):
        self.events.extend(unpack_frames(data))
        self.started.set()


class Events(httpx.AsyncByteStream):
    def __init__(self, iterator):
        self.iterator = iterator

    async def __aiter__(self):
        async for block in self.iterator:
            yield block


def event(**delta):
    return ("data: " + json.dumps({"choices": [{"delta": delta}]}) + "\n\n").encode()


def test_voice_prefetch_overlaps_model_and_pcm_precedes_tts_completion(caplog):
    async def run():
        settings = Settings()
        socket = Socket()
        synthesized = asyncio.Event()
        lead = "今天天气很不错。"
        rest = "出去走一走吧！"
        spoken = []

        async def provider():
            yield event(reasoning_content="这段思考绝不能朗读。")
            yield event(content=lead[:3])
            yield event(content=lead[3:])
            await synthesized.wait()
            assert not socket.started.is_set()
            yield event(content=rest)
            yield b"data: [DONE]\n\n"

        async def handler(request):
            assert json.loads(request.content)["stream"]
            return httpx.Response(200, stream=Events(provider()))

        class TTS:
            async def stream(self, text, **kwargs):
                spoken.append(text)
                if text == lead:
                    yield b"a" * 700
                    synthesized.set()
                else:
                    await socket.started.wait()
                    yield b"b" * 600

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            pipeline = AgentPipeline(settings, MockASR(), OpenAICompatibleLLM(settings, client), TTS())
            session = ConnectionSession(socket, pipeline, sequence=65534)
            await asyncio.wait_for(session.process_utterance(bytes(16000), 480), 2)
        assert spoken == [lead, rest]
        assert socket.events[1] == {"type": "reply_text", "text": lead + rest}
        frames = socket.events[2:-1]
        assert [f.sequence for f in frames] == [65535, 0, 1]
        assert all(crc8(f.payload) == f.crc for f in frames)
        assert b"".join(f.payload for f in frames) == (b"a"*700+b"b"*600).ljust(1920, b"\0")
        assert socket.events[-1]["type"] == "response.audio.done"
        assert session.history[-1]["content"] == lead + rest

    caplog.set_level("INFO")
    asyncio.run(run())
    assert "prefetched=True" in caplog.text
    assert "est_end_to_send_ms=" in caplog.text


def test_tool_stream_reassembles_arguments_and_discards_wrong_prefix():
    async def run():
        requests = []
        calls = []
        settings = Settings()
        initial = "这段暂定回答将被替换。"

        async def handler(request):
            requests.append(json.loads(request.content))
            if len(requests) == 1:
                data = event(content=initial, reasoning_content="reason")
                data += event(tool_calls=[{"index": 0, "id": "a", "function": {
                    "name": "weather", "arguments": '{"city":'}}])
                data += event(tool_calls=[{"index": 0, "function": {"arguments": '"西安"}'}}])
            else:
                data = event(content="西安是晴天。")
            return httpx.Response(200, content=data + b"data: [DONE]\n\n")

        async def tool(name, args):
            calls.append((name, json.loads(args)))
            return "晴天"

        class TTS:
            async def stream(self, text, **kwargs):
                yield b"x"*640 if text == initial else b"y"*640

        audio = VoiceStream(TTS(), settings)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            llm = OpenAICompatibleLLM(settings, client)
            answer = await llm.chat_with_tools([], [{"type":"function"}], tool, on_prefix=audio.prefetch)
            assert calls == [("weather", {"city": "西安"})]
            assert requests[1]["messages"][0]["reasoning_content"] == "reason"
            assert requests[1]["messages"][1]["tool_call_id"] == "a"
            assert [f async for f in audio.frames(answer.text)] == [b"y"*640]
            await audio.close()
    asyncio.run(run())


def test_sse_unsupported_uses_normal_json():
    async def run():
        modes = []

        async def handler(request):
            modes.append(json.loads(request.content)["stream"])
            if modes[-1]:
                return httpx.Response(422)
            return httpx.Response(200, json={"choices":[{"message":{"content":"你好"}}]})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            llm = OpenAICompatibleLLM(Settings(), client)
            answer = await llm.chat_with_tools([], on_prefix=lambda _: None)
            assert answer.text == "你好"
            assert modes == [True, False]
    asyncio.run(run())


def test_http_tts_streams_before_eof_and_retries_invalid_token():
    async def run():
        gate = asyncio.Event()
        class Tokens:
            invalid = False

            def invalidate(self):
                self.invalid = True

            async def get_token(self):
                return "new" if self.invalid else "old"

        async def blocks():
            yield b"a"
            yield b"a"*639
            await gate.wait()
            yield b"b"*640

        async def handler(request):
            if json.loads(request.content)["token"] == "old":
                return httpx.Response(400, json={"error":"invalid token"})
            return httpx.Response(200, stream=Events(blocks()))

        tts = AlibabaTTS(Settings(), Tokens())
        await tts.aclose()
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            tts._client = client
            emitted = bytearray()
            async for part in tts.stream("你好"):
                emitted.extend(part)
                if len(emitted) >= 640:
                    gate.set()
            assert emitted == b"a"*640 + b"b"*640
            assert await tts.synthesize("预览") == emitted

    asyncio.run(asyncio.wait_for(run(), 3))


def test_short_pause_and_vad_tail():
    # Legacy energy mode respects an explicit 480 ms hangover.
    settings = Settings(vad_end_ms=480)
    vad = EnergyVAD(settings)
    tone = b"\x00\x20"*320
    silence = bytes(FRAME_BYTES)
    for frame in [tone]*15 + [silence]*22 + [tone]*10:
        assert vad.process(frame).event != "end"
    for _ in range(23):
        assert vad.process(silence).event is None
    end = vad.process(silence)
    assert end.event == "end" and end.silence_ms == 480
    assert end.utterance == tone*15 + silence*22 + tone*10 + silence*6


def test_cancelled_prefetch_shuts_down_producer():
    async def run():
        stopped = asyncio.Event()
        producing = asyncio.Event()

        class TTS:
            async def stream(self, text, **kwargs):
                try:
                    producing.set()
                    yield b"a" * 400000
                finally:
                    stopped.set()

        stream = VoiceStream(TTS(), Settings())
        stream.prefetch("这是一个很长的回答。")
        await producing.wait()
        await stream.close()
        await stopped.wait()

    asyncio.run(asyncio.wait_for(run(), 2))


def test_streaming_asr_feeds_audio_and_returns_final(monkeypatch):
    from app.services import asr as asr_module

    class Tokens:
        async def get_token(self):
            return "token"

    class FakeWS:
        def __init__(self):
            self.sent = []
            self.audio = b""
            self.incoming = asyncio.Queue()

        async def send(self, data):
            if isinstance(data, (bytes, bytearray)):
                self.audio += data
                return
            body = json.loads(data)
            name = body["header"]["name"]
            self.sent.append(name)
            if name == "StartTranscription":
                assert body["payload"]["enable_intermediate_result"] is True
                await self.incoming.put(json.dumps({
                    "header": {"name": "TranscriptionStarted", "status": 20000000}
                }))
            elif name == "StopTranscription":
                await self.incoming.put(json.dumps({
                    "header": {"name": "SentenceEnd", "status": 20000000},
                    "payload": {"result": "你好"},
                }))
                await self.incoming.put(json.dumps({
                    "header": {"name": "TranscriptionCompleted", "status": 20000000}
                }))

        async def recv(self):
            return await self.incoming.get()

        async def close(self):
            return None

    ws = FakeWS()

    async def connect(*args, **kwargs):
        return ws

    monkeypatch.setattr(asr_module.websockets, "connect", connect)

    async def run():
        asr = asr_module.AlibabaStreamingASR(Settings(), Tokens())
        await asr.start()
        asr.feed(bytes(6400))
        assert await asr.finish() == "你好"
        assert ws.audio == bytes(6400)
        assert ws.sent == ["StartTranscription", "StopTranscription"]
        await asr.close()

    asyncio.run(run())


def test_partial_tts_error_finishes_once_without_repeating():
    class TTS:
        async def stream(self, text, **kwargs):
            yield bytes(640)
            raise RuntimeError("disconnected")

    socket = Socket()
    session = ConnectionSession(socket, AgentPipeline(Settings(), None, None, TTS()))
    asyncio.run(session.speak("测试"))
    kinds = [event["type"] for event in socket.events if isinstance(event, dict)]
    # Partial audio keeps its frame, then closes with audio.done + one
    # retryable error. It must not claim a normal turn.done.
    assert kinds.count("response.audio.done") == 1
    assert kinds.count("turn.error") == 1
    assert "turn.done" not in kinds
    assert kinds[-1] == "turn.error"


class ReplySocket:
    """Transport stub that can fail after a fixed number of PCM writes."""

    def __init__(self, fail_after: int | None = None) -> None:
        self.sequence = 0
        self.frames = 0
        self.fail_after = fail_after

    async def send_text(self, _body: str) -> None:
        return None

    async def send_bytes(self, _data: bytes) -> None:
        if self.fail_after is not None and self.frames >= self.fail_after:
            raise OSError("link down")
        self.frames += 1


class EndlessTTS:
    async def stream(self, _text: str, **_kwargs):
        for _ in range(200):
            yield bytes(4096)


def test_full_audio_queue_cancel_returns_promptly() -> None:
    async def run() -> None:
        settings = Settings(
            voice_trace=False,
            tts_reply_queue_ms=600,
            tts_prebuffer_ms=20,
        )
        reply = StreamingReply(ReplySocket(), TurnState(id=1), settings, EndlessTTS())
        reply.start()
        # Long clauses keep the producer busy while the sender paces at 20 ms.
        reply.on_delta(("这是一段很长的话，" * 40))
        for _ in range(200):
            if reply._audio_queue.full():
                break
            await asyncio.sleep(0.01)
        assert reply._audio_queue.full()
        await asyncio.wait_for(reply.abort(), timeout=1.0)
        assert all(task.done() for task in reply._tasks)
        assert reply._audio_queue.empty()

    asyncio.run(run())


def test_sender_failure_stops_producer_in_bounded_time() -> None:
    async def run() -> None:
        settings = Settings(
            voice_trace=False,
            tts_reply_queue_ms=3000,
            tts_prebuffer_ms=200,
        )
        reply = StreamingReply(
            ReplySocket(fail_after=1), TurnState(id=1), settings, EndlessTTS()
        )
        reply.start()
        reply.on_delta("很长的回答，没有标点" * 40)
        with pytest.raises((OSError, TTSError)):
            await asyncio.wait_for(reply.finish(), timeout=2.0)
        assert all(task.done() for task in reply._tasks)

    asyncio.run(run())


def test_first_block_shorter_than_one_frame_has_a_deadline() -> None:
    class ShortThenStall:
        async def stream(self, _text: str, **_kwargs):
            yield b"x" * 100
            await asyncio.Event().wait()

    settings = Settings(
        voice_trace=False,
        tts_first_audio_timeout_s=0.15,
        tts_stall_timeout_s=0.2,
    )

    async def reply_case() -> None:
        reply = StreamingReply(ReplySocket(), TurnState(id=1), settings, ShortThenStall())
        reply.start()
        reply.on_delta("你好呀，")
        with pytest.raises(TTSError):
            await asyncio.wait_for(reply.finish(), timeout=1.5)
        assert all(task.done() for task in reply._tasks)

    asyncio.run(reply_case())

    async def full_case() -> None:
        stream = VoiceStream(ShortThenStall(), settings)
        with pytest.raises(TTSError):
            async for _frame in stream.frames("你好呀，"):
                pass
        await stream.close()

    asyncio.run(full_case())


def test_interrupted_submit_is_not_reported_as_normal_first_audio(caplog) -> None:
    caplog.set_level("INFO")
    settings = Settings(voice_trace=True)
    session = ConnectionSession(
        Socket(), AgentPipeline(settings, None, None, None)
    )
    voice = VoiceStream(None, settings)
    turn = TurnState(
        id=1,
        committed_at=10.0,
        speech_started_at=8.0,
        uplink_at=8.0,
        reason="interrupted",
        silence_ms=0,
        first_frame_at=10.2,
        frames_sent=2,
    )
    session._log_turn_trace(turn, voice, settings)
    assert "speech_to_first_frame_ms=-1" in caplog.text
    assert "forced_cut=1" in caplog.text
    assert "outcome=unknown" in caplog.text


def test_zero_audio_is_reported_not_counted_as_success():
    class SilentTTS:
        async def stream(self, _text, **_kwargs):
            return
            yield b""  # pragma: no cover

    socket = Socket()
    session = ConnectionSession(
        socket, AgentPipeline(Settings(), None, None, SilentTTS())
    )
    asyncio.run(session.speak("测试"))
    kinds = [event["type"] for event in socket.events if isinstance(event, dict)]
    assert "reply_text" in kinds
    assert "turn.error" in kinds
    assert "response.audio.done" not in kinds
    assert "turn.done" not in kinds


def test_streaming_asr_failure_falls_back_to_rest():
    class BadStream:
        async def finish(self):
            raise RuntimeError("stream failed")

        async def close(self):
            return None

    settings = Settings()
    socket = Socket()
    session = ConnectionSession(
        socket,
        AgentPipeline(
            settings, MockASR(), MockLLM(), MockTTS(settings.sample_rate)
        ),
    )

    async def run():
        await session.process_utterance(bytes(16000), 0, BadStream(), None)
        await session.cancel_tasks()

    asyncio.run(run())
    kinds = [event["type"] for event in socket.events if isinstance(event, dict)]
    assert "request_text" in kinds
    assert "reply_text" in kinds
    assert kinds[-1] == "response.audio.done"


def test_streaming_tts_sends_run_and_stop_and_yields_pcm(monkeypatch):
    from app.services import tts as tts_module

    class Tokens:
        def __init__(self):
            self.invalid = False

        def invalidate(self):
            self.invalid = True

        async def get_token(self):
            return "token"

    class FakeWS:
        def __init__(self):
            self.sent = []
            self.incoming = asyncio.Queue()
            self.task_id = ""

        async def send(self, text):
            body = json.loads(text)
            header = body["header"]
            self.sent.append(header["name"])
            self.task_id = header["task_id"]
            if header["name"] == "StartSynthesis":
                await self.incoming.put(json.dumps({
                    "header": {"name": "SynthesisStarted", "status": 20000000}
                }))
            elif header["name"] == "RunSynthesis":
                await self.incoming.put(bytes(6400))
                await self.incoming.put(json.dumps({
                    "header": {"name": "SynthesisCompleted", "status": 20000000}
                }))

        async def recv(self):
            return await self.incoming.get()

        async def close(self):
            return None

    ws = FakeWS()

    async def connect(*args, **kwargs):
        return ws

    monkeypatch.setattr(tts_module.websockets, "connect", connect)

    async def run():
        tts = tts_module.AlibabaStreamingTTS(Settings(), Tokens())
        audio = b"".join([part async for part in tts.stream("你好")])
        assert audio == bytes(6400)
        assert ws.sent == ["StartSynthesis", "RunSynthesis", "StopSynthesis"]
        await tts.aclose()

    asyncio.run(run())
