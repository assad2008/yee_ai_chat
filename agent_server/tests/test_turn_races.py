"""Stage A regressions R4-R6: ASR deadlines and turn isolation."""
from __future__ import annotations

import asyncio
import json
import math
import struct

import pytest

from app.core.protocol import pack_frame
from app.core.settings import Settings
from app.services import asr as asr_module
from app.services.asr import ASRError, AlibabaStreamingASR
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
