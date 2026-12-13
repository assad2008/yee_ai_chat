"""Incremental first-sentence playback for the stage-B protocol.

The LLM callback only appends text and splits it into short clauses.  A
separate sender task emits ``response.text.delta`` immediately, while a serial
TTS producer feeds a bounded PCM queue and the audio sender keeps the existing
20 ms pacing clock.  No task waits for the complete answer before the first
clause is spoken.
"""
from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable

from ...core.protocol import (
    FRAME_BYTES,
    pack_frame,
    response_audio_done,
    response_text_delta,
    response_text_done,
    turn_done,
)
from ...core.settings import Settings
from ..tts import TTSError

_SENTENCE_END = "。！？!?；;\n"
_COMMA = "，,"
_PAUSE = "、…—：:"


class SentenceSplitter:
    """Split streamed text into speakable clauses without cutting numbers."""

    def __init__(self, max_chars: int = 60) -> None:
        self.max_chars = max(20, int(max_chars))
        self.buffer = ""
        self.first = True

    def feed(self, delta: str) -> list[str]:
        self.buffer += delta
        segments: list[str] = []
        while True:
            cut = self._boundary()
            if cut < 0:
                break
            segment = self.buffer[: cut + 1].strip()
            self.buffer = self.buffer[cut + 1 :]
            if segment:
                segments.append(segment)
                self.first = False
        # A model that ignores punctuation must still start speaking.
        while len(self.buffer) >= self.max_chars:
            cut = self._hard_cut()
            segment = self.buffer[:cut].strip()
            self.buffer = self.buffer[cut:]
            if segment:
                segments.append(segment)
                self.first = False
        return segments

    def flush(self) -> str | None:
        value = self.buffer.strip()
        self.buffer = ""
        return value or None

    def _boundary(self) -> int:
        for index, char in enumerate(self.buffer):
            if char in _SENTENCE_END:
                if char == "." and self._decimal(index):
                    continue
                return index
            if char in _COMMA or char in _PAUSE:
                minimum = 2 if self.first else 12
                if index + 1 >= minimum and not self._decimal(index):
                    return index
        return -1

    def _decimal(self, index: int) -> bool:
        before = self.buffer[index - 1] if index > 0 else ""
        after = self.buffer[index + 1] if index + 1 < len(self.buffer) else ""
        return before.isdigit() and after.isdigit()

    def _hard_cut(self) -> int:
        window = self.buffer[: self.max_chars]
        for index in range(len(window) - 1, 7, -1):
            if window[index] in _COMMA + _PAUSE + " ":
                return index + 1
        return self.max_chars


class StreamingReply:
    """One early-playback reply; all methods run on the session event loop."""

    def __init__(
        self,
        session,
        turn,
        settings: Settings,
        tts_session,
        *,
        first_frame_callback: Callable[[], Awaitable[None]] | None = None,
        audit: Callable[[str], tuple[bool, str]] | None = None,
    ) -> None:
        self.session = session
        self.turn = turn
        self.settings = settings
        self.tts = tts_session
        self._first_frame_callback = first_frame_callback
        self._audit = audit
        self._audit_tail = ""
        self._released: list[str] = []
        self.refused = False
        self._splitter = SentenceSplitter()
        self._text_queue: asyncio.Queue[tuple[int, str] | None] = asyncio.Queue()
        self._tts_queue: asyncio.Queue[tuple[int, str] | None] = asyncio.Queue()
        self._audio_queue: asyncio.Queue[bytes | Exception | None] = asyncio.Queue(
            maxsize=32
        )
        self._tasks: list[asyncio.Task] = []
        self._text_seq = 0
        self._sent_text = False
        self._sent_audio = False
        self._closed = False

    @property
    def text_seq(self) -> int:
        return self._text_seq

    @property
    def released_text(self) -> str:
        """Exactly what passed the audit and may have reached the user."""
        return "".join(self._released)

    @property
    def sent_any(self) -> bool:
        return self._sent_text or self._sent_audio

    def on_delta(self, delta: str) -> None:
        if self._closed or self.turn.cancelled or self.refused:
            # After a blocked clause the rest of this generation is discarded;
            # nothing un-audited may reach subtitles, TTS or the audio queue.
            return
        if not self.turn.first_content_at:
            self.turn.first_content_at = time.monotonic()
        for segment in self._splitter.feed(delta):
            self._enqueue(segment)

    def start(self) -> None:
        if self._tasks:
            return
        self._tasks = [
            asyncio.create_task(self._send_texts()),
            asyncio.create_task(self._synthesize()),
            asyncio.create_task(self._send_audio()),
        ]

    async def finish(self) -> None:
        if self._closed:
            return
        tail = None if self.refused else self._splitter.flush()
        if tail:
            self._enqueue(tail)
        self._text_queue.put_nowait(None)
        self._tts_queue.put_nowait(None)
        results = await asyncio.gather(*self._tasks, return_exceptions=True)
        self._closed = True
        for result in results:
            if isinstance(result, Exception):
                raise result
        if self.turn.cancelled:
            return
        if not self._text_seq:
            # Streaming was unavailable and no clause was released.  The
            # caller must use the full-answer path instead.
            return
        await self.session.send_text(response_audio_done(turn_id=self.turn.id))
        await self.session.send_text(turn_done(self.turn.id))
        self.turn.send_done_at = time.monotonic()
        if self.turn.input_gate_closed:
            opener = getattr(self.session, "_open_input_gate", None)
            if opener is not None:
                opener(self.turn.id)
        prewarm = getattr(self.session, "_prewarm_next_asr", None)
        if prewarm is not None:
            prewarm()

    async def abort(self) -> None:
        self._closed = True
        self.turn.cancelled = True
        for task in self._tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        for queue in (self._text_queue, self._tts_queue, self._audio_queue):
            while not queue.empty():
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    break

    def _enqueue(self, segment: str) -> None:
        value = segment.strip()
        if not value:
            return
        if self._audit is not None:
            # Audit the new clause with a short overlap from the previous one
            # so a sentence split across deltas ("一次吃" / "两片") is still
            # judged as one instruction.
            ok, replacement = self._audit((self._audit_tail + value)[-80:])
            if not ok:
                self.refused = True
                value = replacement.strip()
                self._audit_tail = ""
            else:
                self._audit_tail = (self._audit_tail + value)[-40:]
        if not value:
            return
        self._released.append(value)
        self._text_seq += 1
        self._text_queue.put_nowait((self._text_seq, value))
        self._tts_queue.put_nowait((self._text_seq, value))

    async def _send_texts(self) -> None:
        while True:
            item = await self._text_queue.get()
            if item is None:
                break
            seq, text = item
            if self.turn.cancelled:
                return
            await self.session.send_text(
                response_text_delta(self.turn.id, seq, text)
            )
            self._sent_text = True
            if not self.turn.reply_text_at:
                self.turn.reply_text_at = time.monotonic()
        if self._text_seq and not self.turn.cancelled:
            await self.session.send_text(
                response_text_done(self.turn.id, self._text_seq)
            )

    async def _synthesize(self) -> None:
        try:
            while True:
                item = await self._tts_queue.get()
                if item is None:
                    break
                seq, text = item
                if self.turn.cancelled:
                    break
                if not self.turn.tts_request_at:
                    self.turn.tts_request_at = time.monotonic()
                iterator = self.tts.stream(text, settings=self.settings).__aiter__()
                first = True
                while True:
                    try:
                        if first:
                            block = await asyncio.wait_for(
                                iterator.__anext__(),
                                timeout=max(
                                    0.05, self.settings.tts_first_audio_timeout_s
                                ),
                            )
                        else:
                            block = await asyncio.wait_for(
                                iterator.__anext__(), timeout=4.0
                            )
                    except StopAsyncIteration:
                        break
                    except asyncio.TimeoutError as exc:
                        raise TTSError("Speech synthesis stalled") from exc
                    if self.turn.cancelled:
                        break
                    if not self.turn.tts_first_block_at:
                        self.turn.tts_first_block_at = time.monotonic()
                    first = False
                    await self._audio_queue.put(block)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            await self._audio_queue.put(exc)
        finally:
            await self._audio_queue.put(None)

    async def _send_audio(self) -> None:
        loop = asyncio.get_running_loop()
        frame_ms = self.settings.frame_ms
        pre_roll = max(1, self.settings.tts_prebuffer_ms // frame_ms)
        burst = max(1, self.settings.tts_burst_ms // frame_ms)
        low = max(0, self.settings.tts_buffer_low_ms)
        tick = max(0.001, self.settings.tts_send_tick_ms / 1000)
        pending = bytearray()
        sent = 0
        queued_until = loop.time()
        credit = pre_roll
        while True:
            item = await self._audio_queue.get()
            if item is None:
                break
            if isinstance(item, Exception):
                raise TTSError("Speech synthesis failed") from item
            pending.extend(item)
            while len(pending) >= FRAME_BYTES:
                frame = bytes(pending[:FRAME_BYTES])
                del pending[:FRAME_BYTES]
                if self.turn.cancelled:
                    return
                if not credit:
                    while (delay := queued_until - loop.time() - low / 1000) > 0:
                        await asyncio.sleep(min(tick, delay))
                    credit = burst
                self.session.sequence = (self.session.sequence + 1) & 0xFFFF
                await self.session.send_bytes(
                    pack_frame(frame, self.session.sequence)
                )
                if not sent:
                    self.turn.first_frame_at = time.monotonic()
                    self._sent_audio = True
                    await self._speak_state()
                queued_until = max(queued_until, loop.time()) + frame_ms / 1000
                sent += 1
                credit -= 1
        if pending and not self.turn.cancelled:
            frame = bytes(pending).ljust(FRAME_BYTES, b"\x00")
            if not credit:
                while (delay := queued_until - loop.time() - low / 1000) > 0:
                    await asyncio.sleep(min(tick, delay))
            self.session.sequence = (self.session.sequence + 1) & 0xFFFF
            await self.session.send_bytes(pack_frame(frame, self.session.sequence))
            if not sent:
                self.turn.first_frame_at = time.monotonic()
                self._sent_audio = True
                await self._speak_state()
            sent += 1
        self.turn.frames_sent = sent

    async def _speak_state(self) -> None:
        if self._first_frame_callback is not None:
            await self._first_frame_callback()
