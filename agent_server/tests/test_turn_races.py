"""Stage A regressions R4-R6: ASR deadlines and turn isolation."""
from __future__ import annotations

import asyncio
import json
import math
import struct

import httpx
import pytest

from app.core.protocol import pack_frame
from app.core.settings import Settings
from app.services import asr as asr_module
from app.services.asr import ASRError, AlibabaStreamingASR
from app.services.llm import OpenAICompatibleLLM
from app.services.pipeline import AgentPipeline, ConnectionSession

FRAME_SAMPLES = 320


def tone_frame(amplitude: int = 8000) -> bytes:
    return struct.pack(
        f"<{FRAME_SAMPLES}h",
        *[
            int(amplitude * math.sin(2 * math.pi * 440 * i / 16000))
            for i in range(FRAME_SAMPLES)
        ],
    )


def silence_frame() -> bytes:
    return bytes(FRAME_SAMPLES * 2)


def utterance_packets(seq0: int = 0) -> list[bytes]:
    frames = [tone_frame() for _ in range(15)] + [silence_frame() for _ in range(21)]
    return [pack_frame(frame, (seq0 + index) & 0xFFFF) for index, frame in enumerate(frames)]


def residual_packets(seq0: int = 1000) -> list[bytes]:
    frames = [tone_frame() for _ in range(12)] + [silence_frame() for _ in range(20)]
    return [pack_frame(frame, (seq0 + index) & 0xFFFF) for index, frame in enumerate(frames)]


class FakeSocket:
    def __init__(self) -> None:
        self.events: list[dict] = []
        self.audio_frames = 0

    async def send_text(self, body: str) -> None:
        self.events.append(json.loads(body))

    async def send_bytes(self, _data: bytes) -> None:
        self.audio_frames += 1

    async def close(self) -> None:
        return None


class FixedASR:
    def __init__(self, text: str = "你好") -> None:
        self.text = text
        self.calls = 0

    async def transcribe(self, _pcm: bytes, **_kwargs) -> str:
        self.calls += 1
        return self.text

    async def aclose(self) -> None:
        return None


class SlowASR(FixedASR):
    def __init__(self) -> None:
        super().__init__("你好")
        self.release = asyncio.Event()
        self.blocked = asyncio.Event()

    async def transcribe(self, _pcm: bytes, **_kwargs) -> str:
        self.calls += 1
        if self.calls == 1:
            self.blocked.set()
            await self.release.wait()
        return self.text


class FixedLLM:
    async def chat(self, _messages, settings=None) -> str:
        return "回复"

    async def aclose(self) -> None:
        return None


class SlowCloseTTS:
    """Streams one frame, then spends time closing the old session."""

    def __init__(self, close_delay: float) -> None:
        self.close_delay = close_delay
        self.closed = 0

    def new_session(self, _settings) -> "SlowCloseSession":
        return SlowCloseSession(self)

    async def aclose(self) -> None:
        return None


class SlowCloseSession:
    def __init__(self, owner: SlowCloseTTS) -> None:
        self.owner = owner

    async def stream(self, _text: str, **_kwargs):
        yield bytes(640)

    async def synthesize(self, _text: str, **_kwargs) -> bytes:
        return bytes(640)

    async def close(self) -> None:
        self.owner.closed += 1
        await asyncio.sleep(self.owner.close_delay)


async def wait_until(predicate, timeout: float = 3.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.005)
    raise AssertionError("condition was not reached in time")


def make_session(asr, tts, settings: Settings | None = None) -> ConnectionSession:
    settings = settings or Settings(
        voice_trace=False,
        nls_asr_streaming=False,
        send_greeting=False,
    )
    pipeline = AgentPipeline(settings, asr, FixedLLM(), tts)
    return ConnectionSession(FakeSocket(), pipeline)


async def feed(session: ConnectionSession, packets: list[bytes]) -> None:
    for packet in packets:
        await session.on_audio(packet)


class StreamingTokens:
    async def get_token(self) -> str:
        return "token"


class HandshakeWS:
    """Minimal NLS WebSocket that answers StartTranscription."""

    def __init__(self) -> None:
        self.sent: list[str] = []
        self.audio = b""
        self.incoming: asyncio.Queue = asyncio.Queue()

    async def send(self, data) -> None:
        if isinstance(data, (bytes, bytearray)):
            self.audio += data
            return
        body = json.loads(data)
        name = body["header"]["name"]
        self.sent.append(name)
        if name == "StartTranscription":
            await self.incoming.put(
                json.dumps(
                    {"header": {"name": "TranscriptionStarted", "status": 20000000}}
                )
            )

    async def recv(self):
        return await self.incoming.get()

    async def close(self) -> None:
        return None


def install_ws(monkeypatch, ws) -> None:
    async def connect(*_args, **_kwargs):
        return ws

    monkeypatch.setattr(asr_module.websockets, "connect", connect)


def test_old_stream_partial_cannot_change_new_turn_endpoint() -> None:
    class Stream:
        on_partial = None

        async def start(self):
            pass

    class StreamingASR(FixedASR):
        def new_stream(self, _settings):
            return Stream()

    async def run() -> None:
        session = make_session(StreamingASR(), SlowCloseTTS(0))
        await session._open_asr_stream()
        old = session._asr_stream
        await session._open_asr_stream()
        for _ in range(15):
            session.vad.process(tone_frame())
        session._asr_stream.on_partial("你好", False)
        old.on_partial("我想", True)
        for _ in range(11):
            result = session.vad.process(silence_frame())
        assert (result.event, result.reason) == ("end", "short_word")
        await session.cancel_tasks()

    asyncio.run(run())


def test_r4_sender_failure_does_not_hang_queue_join(monkeypatch) -> None:
    class FailingWS(HandshakeWS):
        async def send(self, data) -> None:
            if isinstance(data, (bytes, bytearray)):
                raise OSError("link down")
            await super().send(data)

    ws = FailingWS()
    install_ws(monkeypatch, ws)

    async def run() -> None:
        asr = AlibabaStreamingASR(
            Settings(asr_drain_timeout_ms=50, asr_final_timeout_ms=100),
            StreamingTokens(),
        )
        await asr.start()
        for _ in range(4):
            asr.feed(bytes(640))
        with pytest.raises(Exception):
            await asyncio.wait_for(asr.finish(), timeout=1.0)
        await asr.close()

    asyncio.run(run())


def test_r4_final_event_deadline(monkeypatch) -> None:
    class SilentStopWS(HandshakeWS):
        async def send(self, data) -> None:
            if isinstance(data, (bytes, bytearray)):
                self.audio += data
                return
            body = json.loads(data)
            name = body["header"]["name"]
            self.sent.append(name)
            if name == "StartTranscription":
                await self.incoming.put(
                    json.dumps(
                        {"header": {"name": "TranscriptionStarted", "status": 20000000}}
                    )
                )
            # StopTranscription is accepted but never answered.

    ws = SilentStopWS()
    install_ws(monkeypatch, ws)

    async def run() -> None:
        asr = AlibabaStreamingASR(
            Settings(asr_drain_timeout_ms=50, asr_final_timeout_ms=100),
            StreamingTokens(),
        )
        await asr.start()
        asr.feed(bytes(640))
        with pytest.raises(ASRError, match="did not finish"):
            await asyncio.wait_for(asr.finish(), timeout=1.0)
        await asr.close()

    asyncio.run(run())


def test_r4_full_backlog_falls_back(monkeypatch) -> None:
    class BlockingWS(HandshakeWS):
        def __init__(self) -> None:
            super().__init__()
            self.audio_gate = asyncio.Event()

        async def send(self, data) -> None:
            if isinstance(data, (bytes, bytearray)):
                await self.audio_gate.wait()
                self.audio += data
                return
            body = json.loads(data)
            name = body["header"]["name"]
            self.sent.append(name)
            if name == "StartTranscription":
                await self.incoming.put(
                    json.dumps(
                        {"header": {"name": "TranscriptionStarted", "status": 20000000}}
                    )
                )
            elif name == "StopTranscription":
                await self.incoming.put(
                    json.dumps(
                        {
                            "header": {"name": "SentenceEnd", "status": 20000000},
                            "payload": {"result": "你好"},
                        }
                    )
                )
                await self.incoming.put(
                    json.dumps(
                        {
                            "header": {
                                "name": "TranscriptionCompleted",
                                "status": 20000000,
                            }
                        }
                    )
                )

    ws = BlockingWS()
    install_ws(monkeypatch, ws)

    async def run() -> None:
        asr = AlibabaStreamingASR(
            Settings(asr_queue_ms=20, asr_drain_timeout_ms=50, asr_final_timeout_ms=100),
            StreamingTokens(),
        )
        await asr.start()
        for _ in range(3):
            asr.feed(bytes(640))
        ws.audio_gate.set()
        with pytest.raises(ASRError, match="overflow"):
            await asyncio.wait_for(asr.finish(), timeout=1.0)
        await asr.close()

    asyncio.run(run())


@pytest.mark.parametrize("close_delay", [0.12, 1.8])
def test_r5_fast_follow_up_is_not_dropped_by_old_cleanup(close_delay: float) -> None:
    async def run() -> None:
        asr = FixedASR()
        tts = SlowCloseTTS(close_delay)
        session = make_session(asr, tts)
        await feed(session, utterance_packets())
        await wait_until(
            lambda: any(event.get("type") == "response.audio.done" for event in session.websocket.events)
        )
        assert session._input_gate_open

        # The old process may still be closing its TTS session.
        await feed(session, utterance_packets(seq0=500))
        await wait_until(
            lambda: sum(
                1 for event in session.websocket.events if event.get("type") == "response.audio.done"
            )
            >= 2
        )
        assert asr.calls == 2
        await session.cancel_tasks()

    asyncio.run(run())


class Events(httpx.AsyncByteStream):
    def __init__(self, iterator) -> None:
        self.iterator = iterator

    async def __aiter__(self):
        async for block in self.iterator:
            yield block


def sse(content: str) -> bytes:
    return (
        "data: " + json.dumps({"choices": [{"delta": {"content": content}}]}) + "\n\n"
    ).encode()


class SwitchableTTS:
    """First turn fails at the requested point; later turns play one frame."""

    def __init__(self, fail_after: int) -> None:
        self.fail_after = fail_after
        self.sessions = 0

    def new_session(self, _settings):
        self.sessions += 1
        return SwitchableSession(fail=(self.sessions == 1), after=self.fail_after)

    async def aclose(self) -> None:
        return None


class SwitchableSession:
    def __init__(self, *, fail: bool, after: int) -> None:
        self.fail = fail
        self.after = after

    async def stream(self, _text: str, **_kwargs):
        if self.fail:
            for _ in range(self.after):
                yield bytes(640)
            raise RuntimeError("tts disconnected")
        yield bytes(640)

    async def close(self) -> None:
        return None


class StreamedProvider:
    async def provider(self):
        yield sse("你好呀，")
        yield sse("今天想聊什么？")
        yield b"data: [DONE]\n\n"

    async def handler(self, _request):
        return httpx.Response(200, stream=Events(self.provider()))


def streaming_session(client, tts, settings: Settings) -> ConnectionSession:
    pipeline = AgentPipeline(
        settings, FixedASR("讲个恐龙故事"), OpenAICompatibleLLM(settings, client), tts
    )
    return ConnectionSession(
        FakeSocket(),
        pipeline,
        capabilities=frozenset({"turn_v1", "text_delta_v1"}),
    )


@pytest.mark.parametrize("fail_after", [0, 1])
def test_stream_failure_ends_once_and_next_turn_is_accepted(fail_after: int) -> None:
    """A TTS failure must not keep the input gate closed for the next turn."""

    async def run() -> None:
        settings = Settings(
            voice_trace=False,
            nls_asr_streaming=False,
            send_greeting=False,
            voice_stream_reply=True,
        )
        tts = SwitchableTTS(fail_after=fail_after)
        provider = StreamedProvider()
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(provider.handler)
        ) as client:
            session = streaming_session(client, tts, settings)
            await feed(session, utterance_packets())

            await wait_until(
                lambda: any(
                    event.get("type") == "turn.error" and event.get("turn_id") == 1
                    for event in session.websocket.events
                )
            )
            errors = [
                event
                for event in session.websocket.events
                if event.get("type") == "turn.error" and event.get("turn_id") == 1
            ]
            assert len(errors) == 1
            assert not any(
                event.get("type") == "turn.done" and event.get("turn_id") == 1
                for event in session.websocket.events
            )
            # The first turn has a clear terminal state and hands the mic back.
            await wait_until(lambda: session._input_gate_open)
            first_frames = session.websocket.audio_frames

            await feed(session, utterance_packets(seq0=500))
            await wait_until(
                lambda: any(
                    event.get("type") == "turn.done" and event.get("turn_id") == 2
                    for event in session.websocket.events
                )
            )
            assert session.pipeline.asr.calls == 2
            assert session.websocket.audio_frames > first_frames
            assert session._input_gate_open
            await session.cancel_tasks()

    asyncio.run(run())


def test_r6_residual_noise_after_commit_does_not_start_a_second_turn() -> None:
    async def run() -> None:
        asr = SlowASR()
        session = make_session(asr, SlowCloseTTS(0.0))
        await feed(session, utterance_packets())
        await asyncio.wait_for(asr.blocked.wait(), timeout=1.0)
        assert not session._input_gate_open

        # The half-duplex board keeps uploading for a moment after the VAD
        # commit.  This used to start a second, entirely noise-driven turn.
        await feed(session, residual_packets())
        assert asr.calls == 1
        assert session._isolated_frames > 0
        assert not any(
            event.get("type") == "request_text" for event in session.websocket.events
        )

        asr.release.set()
        await wait_until(
            lambda: any(event.get("type") == "response.audio.done" for event in session.websocket.events)
        )
        assert session._input_gate_open

        await feed(session, utterance_packets(seq0=2000))
        await wait_until(
            lambda: asr.calls == 2
            and sum(
                1 for event in session.websocket.events if event.get("type") == "response.audio.done"
            )
            >= 2
        )
        await session.cancel_tasks()

    asyncio.run(run())


def test_hung_tts_warm_does_not_block_input_gate_reopen() -> None:
    """Section 2.2 repro: a hanging TTS preconnect must not isolate next frames."""

    class HungWarmTTS:
        def __init__(self) -> None:
            self.release = asyncio.Event()
            self.started = asyncio.Event()

        def new_session(self, _settings):
            return HungWarmSession(self)

        async def aclose(self) -> None:
            return None

    class HungWarmSession:
        def __init__(self, owner: HungWarmTTS) -> None:
            self.owner = owner

        async def open(self) -> None:
            self.owner.started.set()
            await self.owner.release.wait()

        async def stream(self, _text: str, **_kwargs):
            yield bytes(640)

        async def close(self) -> None:
            return None

    async def run() -> None:
        tts = HungWarmTTS()
        session = make_session(FixedASR(), tts)
        session.capabilities = frozenset({"turn_v1"})
        await feed(session, utterance_packets())
        await wait_until(
            lambda: any(
                event.get("type") == "turn.done" for event in session.websocket.events
            )
        )
        await asyncio.wait_for(tts.started.wait(), timeout=1.0)
        # Gate must already be open even though TTS open() is still hung.
        await wait_until(lambda: session._input_gate_open, timeout=0.5)
        before_isolated = session._isolated_frames
        await feed(session, [pack_frame(tone_frame(), 900 + i) for i in range(5)])
        assert session._isolated_frames == before_isolated
        tts.release.set()
        await session.cancel_tasks()

    asyncio.run(run())


def test_old_turn_cannot_open_new_turn_gate() -> None:
    session = make_session(FixedASR(), SlowCloseTTS(0.0))
    session._input_gate_open = False
    session._gate_owner_turn = 2
    session._open_input_gate(1)
    assert not session._input_gate_open
    session._open_input_gate(2)
    assert session._input_gate_open


def test_stale_warm_asr_does_not_overwrite_new_stream_ready_time() -> None:
    class SlowStream:
        def __init__(self) -> None:
            self.release = asyncio.Event()
            self.started = asyncio.Event()

        async def start(self) -> None:
            self.started.set()
            await self.release.wait()

    async def run() -> None:
        session = make_session(FixedASR(), SlowCloseTTS(0.0))
        old_stream = SlowStream()
        new_stream = SlowStream()
        session._asr_stream = old_stream
        task = asyncio.create_task(session._warm_asr(old_stream))
        await asyncio.wait_for(old_stream.started.wait(), timeout=1.0)
        session._asr_stream = new_stream
        session._asr_ready_at = 123.45
        old_stream.release.set()
        await task
        assert session._asr_ready_at == 123.45
        await session.cancel_tasks()

    asyncio.run(run())


def test_review_duplicate_cancel_waits_until_input_reopens():
    async def run():
        asr = SlowASR()
        session = make_session(asr, SlowCloseTTS(0))
        session.capabilities = frozenset({"turn_v1", "cancel_v1"})
        await feed(session, utterance_packets()[:30])
        await asyncio.wait_for(asr.blocked.wait(), timeout=2)
        await session.on_text('{"type":"turn.cancel","turn_id":1}')
        await session.on_text('{"type":"turn.cancel","turn_id":1}')
        assert not session._input_gate_open
        session._open_input_gate(1)
        assert not session._input_gate_open  # old normal cleanup cannot win the cancel race
        assert not any(m["type"] == "turn.cancelled" for m in session.websocket.events)
        asr.release.set()
        await wait_until(lambda: any(m["type"] == "turn.cancelled" for m in session.websocket.events))
        assert session._input_gate_open
        await feed(session, utterance_packets(500)[:5])
        assert session._isolated_frames == 0
        assert sum(m["type"] == "turn.cancelled" for m in session.websocket.events) == 1
        await session.cancel_tasks()

    asyncio.run(run())
