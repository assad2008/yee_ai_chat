"""Alibaba Cloud TTS (REST + streaming WebSocket, raw 16 kHz PCM)."""
from __future__ import annotations

import asyncio
import io
import json
import logging
import re
import uuid
import wave
from collections.abc import AsyncIterator
import math
import struct

import httpx
import websockets
from websockets.exceptions import WebSocketException

from .nls_token import NLSTokenProvider
from ..core.settings import Settings

logger = logging.getLogger(__name__)

MAX_TTS_CHARS = 300


class TTSError(RuntimeError):
    pass


# SSML/XML tags in model output make NLS answer 41020001 ("SSML text is not
# supported").  Only ASCII tag names are removed so maths such as "x<5" and
# ordinary angle brackets in Chinese text survive.
_TAG_RE = re.compile(r"</?[A-Za-z][A-Za-z0-9:_-]*(?: [^<>]*)?/?>")
_SPACE_RUN_RE = re.compile(r"[ \t\u3000]+")

# 41020001 covers several client-side causes; only text-shaped ones may be
# skipped.  A bad voice name ("Engine return error code: 418") must still fail.
_TEXT_ERROR_MARKERS = (
    "input text is valid",
    "illegal ssml",
    "ssml text",
    "no text specified",
    "text is empty",
)


def _text_failure(exc: TTSError) -> bool:
    message = str(exc).lower()
    return "41020001" in message and any(
        marker in message for marker in _TEXT_ERROR_MARKERS
    )


def _sanitize_text(text: str) -> str:
    value = _TAG_RE.sub("", text or "")
    return _SPACE_RUN_RE.sub(" ", value).strip()


def _speakable(text: str) -> bool:
    """Text with no letters/digits (only quotes, dots, emoji) is unspeakable."""
    return any(char.isalnum() for char in text)


def _split_text(text: str, limit: int = MAX_TTS_CHARS) -> list[str]:
    text = _sanitize_text(text)
    if not text:
        return []
    chunks: list[str] = []
    current = ""
    for char in text:
        current += char
        if len(current) >= limit:
            chunks.append(current)
            current = ""
        elif char in "。！？；\n" and len(current) >= 40:
            chunks.append(current)
            current = ""
    if current:
        chunks.append(current)
    return [chunk for chunk in chunks if _speakable(chunk)]


class AlibabaTTS:
    def __init__(self, settings: Settings, token_provider: NLSTokenProvider):
        self._settings = settings
        self._tokens = token_provider
        self._client = httpx.AsyncClient(
            timeout=settings.nls_timeout, limits=httpx.Limits(keepalive_expiry=300.0)
        )

    async def synthesize(
        self,
        text: str,
        *,
        voice: str | None = None,
        speech_rate: int | None = None,
        volume: int | None = None,
        settings: Settings | None = None,
    ) -> bytes:
        # The HTTP voice-preview endpoint still needs a complete waveform.
        return b"".join([part async for part in self.stream(
            text, voice=voice, speech_rate=speech_rate, volume=volume, settings=settings
        )])

    async def stream(self, text: str, **kwargs) -> AsyncIterator[bytes]:
        for chunk in _split_text(text):
            try:
                async for block in self._stream_chunk(chunk, **kwargs):
                    yield block
            except TTSError as exc:
                if not _text_failure(exc):
                    raise
                # Drop only this unspeakable chunk; later chunks still play.
                logger.warning(
                    "TTS skipped an invalid chunk: %r (%s)", chunk[:40], exc
                )

    async def _stream_chunk(
        self,
        text: str,
        *,
        voice: str | None = None,
        speech_rate: int | None = None,
        volume: int | None = None,
        settings: Settings | None = None,
    ) -> AsyncIterator[bytes]:
        current = settings or self._settings
        body = {
            "appkey": current.nls_app_key,
            "token": "",
            "text": text,
            "format": "pcm",
            "sample_rate": current.sample_rate,
            "voice": voice or current.nls_tts_voice,
            "volume": (
                current.nls_tts_volume
                if volume is None
                else max(0, min(100, int(volume)))
            ),
            "speech_rate": (
                current.nls_tts_speed
                if speech_rate is None
                else max(-500, min(500, int(speech_rate)))
            ),
            "pitch_rate": current.nls_tts_pitch,
        }

        for attempt in range(2):
            body["token"] = await self._tokens.get_token()
            try:
                async with self._client.stream(
                    "POST", current.nls_tts_url, json=body,
                    headers={"Content-Type": "application/json"},
                ) as response:
                    content_type = response.headers.get("content-type", "").lower()
                    if response.status_code != 200 or "json" in content_type:
                        error = (await response.aread())[:4096].lower()
                        if b"token" in error and attempt == 0:
                            self._tokens.invalidate()
                            continue
                        raise TTSError(f"TTS failed: HTTP {response.status_code}")

                    # Inspect once even if the signature spans network reads.
                    head = bytearray()
                    raw = False
                    total = 0
                    async for block in response.aiter_bytes():
                        if not raw:
                            head.extend(block)
                            if len(head) < 12:
                                continue
                            if head[:4] == b"RIFF" and head[8:12] == b"WAVE":
                                continue
                            if head[:3] == b"ID3" or head[:2] == b"\xff\xfb":
                                raise TTSError("TTS returned MP3 despite format=pcm")
                            raw = True
                            block = bytes(head)
                            head.clear()
                        total += len(block)
                        yield block

                    if not raw and head:
                        # Rare WAV fallback. Parse fmt/data instead of assuming
                        # a 44-byte header in files with extra metadata chunks.
                        try:
                            with wave.open(io.BytesIO(head), "rb") as wav:
                                if (wav.getnchannels(), wav.getsampwidth(), wav.getframerate()) != (
                                    1, 2, current.sample_rate
                                ):
                                    raise TTSError("Unexpected TTS WAV format")
                                audio = wav.readframes(wav.getnframes())
                        except (wave.Error, EOFError) as exc:
                            raise TTSError("Invalid TTS audio header") from exc
                        total = len(audio)
                        if audio:
                            yield audio
                    if not total or total % 2:
                        raise TTSError("Empty or incomplete TTS audio")
                    return
            except httpx.HTTPError as exc:
                # Never replay a partially emitted phrase after a disconnect.
                raise TTSError(f"TTS network error: {exc}") from exc

    async def aclose(self) -> None:
        await self._client.aclose()


class _TTSRetry(Exception):
    pass


def _tts_request(task_id: str, appkey: str, name: str, payload: dict | None = None) -> str:
    body = {
        "header": {
            "message_id": uuid.uuid4().hex,
            "task_id": task_id,
            "namespace": "FlowingSpeechSynthesizer",
            "name": name,
            "appkey": appkey,
        }
    }
    if payload is not None:
        body["payload"] = payload
    return json.dumps(body, ensure_ascii=False)


def _tts_failure(event: dict) -> Exception:
    header = event.get("header") or {}
    status = header.get("status")
    detail = str(header.get("status_text") or "")
    if status in {40000001, 40000002} or "token" in detail.lower():
        return _TTSRetry(detail)
    return TTSError(f"TTS failed: status={status} {detail}")


class StreamingTTSSession:
    """One reusable NLS WebSocket connection for a single voice reply.

    StartSynthesis is per clause, but the TCP/TLS/WebSocket handshake is paid
    once. Measured first PCM is ~250 ms after RunSynthesis; the REST endpoint
    waits for the whole clause (~600 ms). The connection is opened while ASR
    runs, so the first clause does not pay the handshake either.
    """

    def __init__(self, settings: Settings, token_provider: NLSTokenProvider):
        self._settings = settings
        self._tokens = token_provider
        self._ws = None
        self._lock = asyncio.Lock()

    async def open(self) -> None:
        if self._ws is not None:
            return
        async with self._lock:
            if self._ws is not None:
                return
            current = self._settings
            token = await self._tokens.get_token()
            base = current.nls_tts_ws_url or (
                f"wss://nls-gateway-{current.nls_region}.aliyuncs.com/ws/v1"
            )
            separator = "&" if "?" in base else "?"
            self._ws = await websockets.connect(
                f"{base}{separator}token={token}",
                open_timeout=current.nls_timeout,
                close_timeout=2,
            )

    async def close(self) -> None:
        async with self._lock:
            ws, self._ws = self._ws, None
        if ws is not None:
            try:
                await ws.close()
            except Exception:
                pass

    async def stream(self, text: str, **kwargs) -> AsyncIterator[bytes]:
        for chunk in _split_text(text):
            try:
                async for block in self._stream_chunk(chunk, **kwargs):
                    yield block
            except TTSError as exc:
                if not _text_failure(exc):
                    raise
                # The failed task may leave the socket unusable; reconnect for
                # the next chunk instead of losing the rest of the reply.
                await self.close()
                logger.warning(
                    "TTS skipped an invalid chunk: %r (%s)", chunk[:40], exc
                )

    async def _stream_chunk(
        self,
        text: str,
        *,
        voice: str | None = None,
        speech_rate: int | None = None,
        volume: int | None = None,
        settings: Settings | None = None,
    ) -> AsyncIterator[bytes]:
        current = settings or self._settings
        emitted = False
        for attempt in range(2):
            try:
                await self.open()
                async for block in self._task(
                    current,
                    text,
                    voice=voice or current.nls_tts_voice,
                    speech_rate=(
                        current.nls_tts_speed
                        if speech_rate is None
                        else max(-500, min(500, int(speech_rate)))
                    ),
                    volume=(
                        current.nls_tts_volume
                        if volume is None
                        else max(0, min(100, int(volume)))
                    ),
                ):
                    emitted = True
                    yield block
                return
            except asyncio.CancelledError:
                await self.close()
                raise
            except _TTSRetry:
                # Never replay a partially emitted phrase after a token error.
                if emitted or attempt:
                    raise TTSError("TTS token rejected") from None
                self._tokens.invalidate()
                await self.close()
            except TTSError:
                raise
            except (OSError, asyncio.TimeoutError, WebSocketException) as exc:
                await self.close()
                if emitted or attempt:
                    raise TTSError(f"TTS network error: {exc}") from exc
        raise TTSError("TTS failed")

    async def _task(
        self,
        current: Settings,
        text: str,
        *,
        voice: str,
        speech_rate: int,
        volume: int,
    ) -> AsyncIterator[bytes]:
        ws = self._ws
        if ws is None:
            raise TTSError("TTS connection is not open")
        task_id = uuid.uuid4().hex
        await ws.send(
            _tts_request(
                task_id,
                current.nls_app_key,
                "StartSynthesis",
                {
                    "voice": voice,
                    "format": "pcm",
                    "sample_rate": current.sample_rate,
                    "volume": volume,
                    "speech_rate": speech_rate,
                    "pitch_rate": current.nls_tts_pitch,
                },
            )
        )
        while True:
            message = await asyncio.wait_for(ws.recv(), timeout=current.nls_timeout)
            if isinstance(message, (bytes, bytearray)):
                continue
            event = json.loads(message)
            name = (event.get("header") or {}).get("name")
            if name == "SynthesisStarted":
                break
            if name == "TaskFailed":
                raise _tts_failure(event)
        await ws.send(
            _tts_request(task_id, current.nls_app_key, "RunSynthesis", {"text": text})
        )
        await ws.send(_tts_request(task_id, current.nls_app_key, "StopSynthesis"))
        total = 0
        while True:
            message = await asyncio.wait_for(ws.recv(), timeout=current.nls_timeout)
            if isinstance(message, (bytes, bytearray)):
                if message:
                    total += len(message)
                    yield bytes(message)
                continue
            event = json.loads(message)
            name = (event.get("header") or {}).get("name")
            if name == "SynthesisCompleted":
                break
            if name == "TaskFailed":
                raise _tts_failure(event)
        if not total:
            raise TTSError("Empty TTS audio")


class AlibabaStreamingTTS:
    """NLS FlowingSpeechSynthesizer (WebSocket) factory.

    ``new_session`` gives the voice pipeline one connection per reply so the
    handshake overlaps ASR and every clause reuses the same socket.
    """

    def __init__(self, settings: Settings, token_provider: NLSTokenProvider):
        self._settings = settings
        self._tokens = token_provider

    def new_session(self, settings: Settings | None = None) -> StreamingTTSSession:
        return StreamingTTSSession(settings or self._settings, self._tokens)

    async def synthesize(
        self,
        text: str,
        *,
        voice: str | None = None,
        speech_rate: int | None = None,
        volume: int | None = None,
        settings: Settings | None = None,
    ) -> bytes:
        session = self.new_session(settings)
        try:
            return b"".join(
                [
                    part
                    async for part in session.stream(
                        text,
                        voice=voice,
                        speech_rate=speech_rate,
                        volume=volume,
                    )
                ]
            )
        finally:
            await session.close()

    async def stream(self, text: str, **kwargs) -> AsyncIterator[bytes]:
        settings = kwargs.get("settings") or self._settings
        session = self.new_session(settings)
        try:
            async for block in session.stream(text, **kwargs):
                yield block
        finally:
            await session.close()

    async def aclose(self) -> None:
        return None



class MockTTS:
    """Generate a short beep so the protocol/playback path can be tested."""

    def __init__(self, sample_rate: int = 16000):
        self._rate = sample_rate

    async def synthesize(self, text: str, **_kwargs) -> bytes:
        # 0.5 s 660 Hz + 0.2 s silence; enough to verify speaker playback.
        duration = 0.5 + 0.2
        total = int(self._rate * duration)
        samples = bytearray()
        beep_samples = int(self._rate * 0.5)
        for index in range(total):
            if index < beep_samples:
                value = int(8000 * math.sin(2 * math.pi * 660 * index / self._rate))
            else:
                value = 0
            samples.extend(struct.pack("<h", value))
        return bytes(samples)

    async def aclose(self) -> None:
        return None
