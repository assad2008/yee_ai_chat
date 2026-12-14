"""Latency invariants with deterministic provider and transport gates."""
import asyncio
import json

import httpx

from app.core.protocol import FRAME_BYTES, crc8, unpack_frames
from app.core.settings import Settings
from app.services.asr import MockASR
from app.services.llm import MockLLM, OpenAICompatibleLLM
from app.services.pipeline import AgentPipeline, ConnectionSession, EnergyVAD
from app.services.tts import AlibabaTTS, MockTTS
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
    assert len(socket.events) == 3
    assert socket.events[-1]["type"] == "response.audio.done"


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
