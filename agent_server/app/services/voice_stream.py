"""Bounded per-turn TTS prefetch and continuous 20 ms PCM framing."""
from __future__ import annotations

import asyncio
import re
import time
from collections.abc import AsyncIterator

from ..core.protocol import FRAME_BYTES
from .tts import TTSError

# Wait for a natural boundary. Never split a number on a decimal point.
# Short Chinese greetings ("你好呀！") are complete phrases; waiting for 15
# characters before starting TTS delayed the first audio by hundreds of ms.
_LEAD = re.compile(r"^.{4,79}?[。！？；!?]|^.{4,79}?(?:，|,(?![0-9]))", re.S)


class VoiceStream:
    """Only release audio matching the final answer, even after a tool round."""

    def __init__(self, tts, settings):
        self.tts = tts
        self.settings = settings
        self.prefix = ""
        self._producer: asyncio.Task | None = None
        self._remaining: asyncio.Future | None = None
        self._queue: asyncio.Queue[bytes | Exception | None] = asyncio.Queue(maxsize=32)
        # Monotonic marks for the per-turn VOICE_TRACE log.
        self.first_content_at: float | None = None
        self.prefetch_at: float | None = None
        self.tts_request_at: float | None = None
        self.first_block_at: float | None = None
        self.first_yield_at: float | None = None

    def prefetch(self, text: str) -> None:
        now = time.monotonic()
        if self.first_content_at is None:
            self.first_content_at = now
        if self._producer or len(text) < 4:
            return
        match = _LEAD.match(text)
        if match:
            self.prefix = match.group()
            self.prefetch_at = now
            self._remaining = asyncio.get_running_loop().create_future()
            self._producer = asyncio.create_task(self._produce(self.prefix, self._remaining))

    async def _produce(self, text: str, remaining: asyncio.Future | None) -> None:
        try:
            while text:
                if self.tts_request_at is None:
                    self.tts_request_at = time.monotonic()
                if hasattr(self.tts, "stream"):
                    async for block in self.tts.stream(text, settings=self.settings):
                        await self._enqueue(block)
                else:
                    await self._enqueue(await self.tts.synthesize(text, settings=self.settings))
                text = (await remaining).lstrip() if remaining is not None else ""
                remaining = None
        except Exception as exc:
            await self._queue.put(exc)
        else:
            await self._queue.put(None)

    async def _enqueue(self, block: bytes) -> None:
        if not block:
            return
        if self.first_block_at is None:
            self.first_block_at = time.monotonic()
        # Limit memory even when a proxy delivers a whole response in one read.
        for offset in range(0, len(block), 4096):
            await self._queue.put(block[offset:offset + 4096])

    async def close(self) -> None:
        if self._producer:
            self._producer.cancel()
            await asyncio.gather(self._producer, return_exceptions=True)
            self._producer = None

    async def frames(self, answer: str) -> AsyncIterator[bytes]:
        if self._producer and not answer.startswith(self.prefix):
            await self.close()
            self._queue = asyncio.Queue(maxsize=32)
        if self._producer:
            self._remaining.set_result(answer[len(self.prefix):])
        else:
            self._producer = asyncio.create_task(self._produce(answer, None))

        pending = bytearray()
        emitted = False
        while True:
            # A reply that never produces its first PCM block must fail in
            # bounded time instead of waiting for the provider timeout.
            if not emitted and self.first_block_at is None:
                timeout = float(getattr(self.settings, "tts_first_audio_timeout_s", 0) or 0)
                try:
                    if timeout > 0:
                        part = await asyncio.wait_for(self._queue.get(), timeout=timeout)
                    else:
                        part = await self._queue.get()
                except asyncio.TimeoutError as exc:
                    raise TTSError("Speech synthesis produced no first audio") from exc
            # While playing, the C3 times out after 5 s without a complete
            # frame. Finish a stalled stream before that watchdog fires.
            elif emitted and self._queue.empty():
                try:
                    part = await asyncio.wait_for(self._queue.get(), timeout=4.0)
                except asyncio.TimeoutError as exc:
                    raise TTSError("Audio stalled during playback") from exc
            else:
                part = await self._queue.get()
            if part is None:
                if pending:
                    if self.first_yield_at is None:
                        self.first_yield_at = time.monotonic()
                    yield bytes(pending).ljust(FRAME_BYTES, b"\x00")
                return
            if isinstance(part, Exception):
                raise TTSError("Speech synthesis failed") from part
            pending.extend(part)
            while len(pending) >= FRAME_BYTES:
                emitted = True
                if self.first_yield_at is None:
                    self.first_yield_at = time.monotonic()
                yield bytes(pending[:FRAME_BYTES])
                del pending[:FRAME_BYTES]
