"""Incremental first-sentence playback for the stage-B protocol.

The LLM callback only appends text and splits it into short clauses.  A
separate sender task emits ``response.text.delta`` immediately, while a serial
TTS producer feeds a bounded PCM queue and the audio sender keeps the existing
20 ms pacing clock.  No task waits for the complete answer before the first
clause is spoken.

本模块负责边生成边播报：模型回调只追加文本并按标点切成短句，文本发送、
串行 TTS 与音频发送三个任务通过有界队列解耦，首句合成完成即可开口，无需
等待整段回答。队列按“可播放时长”而不是厂商块数设限；取消时不再向没有
消费者的队列写入结束标记，避免满队列取消把生产者卡死。
"""
from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable

from ...core.protocol import (
    FRAME_BYTES,
    pack_frame,
    response_text_delta,
    response_text_done,
)
from ...core.settings import Settings
from ..tts import TTSError
from .pacer import FramePacer

logger = logging.getLogger(__name__)

_SENTENCE_END = "。！？!?；;\n"
_COMMA = "，,"
_PAUSE = "、…—：:"

# Sentinel returned by the audio consumer when the producer has finished and
# the queue is drained.  A plain None cannot be queued because a full queue
# would block the producer's finally block during cancellation.
_END = object()


class SentenceSplitter:
    """Split streamed text into speakable clauses without cutting numbers.

    把流式文本切成可单独朗读的短句，并避免在数字的小数点或千分位处切断。
    """

    def __init__(self, max_chars: int = 60) -> None:
        # 下限 20 字符，避免切得过碎导致 TTS 请求过密。
        self.max_chars = max(20, int(max_chars))
        self.buffer = ""
        self.first = True

    def feed(self, delta: str) -> list[str]:
        """追加一段模型输出，返回本次可立即朗读的短句列表。"""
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
        # 没有标点时按 max_chars 硬切，保证首句不会无限等待。
        while len(self.buffer) >= self.max_chars:
            cut = self._hard_cut()
            segment = self.buffer[:cut].strip()
            self.buffer = self.buffer[cut:]
            if segment:
                segments.append(segment)
                self.first = False
        return segments

    def flush(self) -> str | None:
        """把缓冲区剩余文本作为最后一段返回；没有内容时返回 None。"""
        value = self.buffer.strip()
        self.buffer = ""
        return value or None

    def _boundary(self) -> int:
        """返回下一个可切分位置；找不到时返回 -1。"""
        for index, char in enumerate(self.buffer):
            if char in _SENTENCE_END:
                if char == "." and self._decimal(index):
                    continue
                return index
            if char in _COMMA or char in _PAUSE:
                # 首句允许在第 2 个字符后切分，之后要求至少 12 个字符再切。
                minimum = 2 if self.first else 12
                if index + 1 >= minimum and not self._decimal(index):
                    return index
        return -1

    def _decimal(self, index: int) -> bool:
        """前后字符都是数字时，判定该标点属于数字（如 3.5）。"""
        before = self.buffer[index - 1] if index > 0 else ""
        after = self.buffer[index + 1] if index + 1 < len(self.buffer) else ""
        return before.isdigit() and after.isdigit()

    def _hard_cut(self) -> int:
        """在 max_chars 窗口内尽量靠后的标点或空格处硬切。"""
        window = self.buffer[: self.max_chars]
        # 从窗口末尾向前找，最多回退到下标 8 的位置，尽量保持语义完整。
        for index in range(len(window) - 1, 7, -1):
            if window[index] in _COMMA + _PAUSE + " ":
                return index + 1
        return self.max_chars


class StreamingReply:
    """One early-playback reply; all methods run on the session event loop.

    一轮回复的边生成边播报上下文；所有方法都运行在会话事件循环中。
    终止帧（audio.done / turn.done / turn.error）不在这里发送：回合只有一个
    收尾负责人，由 ``_stream_answer`` 统一决定成功、降级还是失败。
    """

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

        # 文本、TTS 与音频三级队列。音频队列按可播放毫秒数限长，统一成
        # 640 B 的 20 ms 帧，避免把“32 个厂商块（最多 4.1 秒）”误当缓存。
        frame_ms = max(1, int(settings.frame_ms))
        queue_ms = max(frame_ms * 10, int(getattr(settings, "tts_reply_queue_ms", 3000)))
        self._audio_queue: asyncio.Queue[bytes] = asyncio.Queue(
            maxsize=max(8, queue_ms // frame_ms)
        )
        clause_limit = max(4, int(getattr(settings, "tts_reply_clause_limit", 24)))
        self._text_queue: asyncio.Queue[tuple[int, str] | None] = asyncio.Queue(
            maxsize=clause_limit
        )
        self._tts_queue: asyncio.Queue[tuple[int, str] | None] = asyncio.Queue(
            maxsize=clause_limit
        )
        self._tasks: list[asyncio.Task] = []
        self._text_seq = 0
        self._sent_text = False
        self._sent_audio = False
        self._closed = False
        self._accepting = True
        self._no_more_text = False
        self._no_more_tts = False
        self._audio_done = asyncio.Event()
        self._producer_error: Exception | None = None
        self._producer_task: asyncio.Task | None = None

    @property
    def text_seq(self) -> int:
        """已进入发送队列的文本段序号。"""
        return self._text_seq

    @property
    def released_text(self) -> str:
        """Exactly what passed the audit and may have reached the user.

        通过安全审核、可能已经送达用户的那部分文本。
        """
        return "".join(self._released)

    @property
    def sent_any(self) -> bool:
        """是否已向客户端发送过文本或音频。"""
        return self._sent_text or self._sent_audio

    @property
    def sent_audio(self) -> bool:
        """Whether a playable PCM frame already reached the device."""
        return self._sent_audio

    def on_delta(self, delta: str) -> None:
        """接收 LLM 文本增量；已取消或已拒绝时直接丢弃。"""
        if self._closed or not self._accepting or self.turn.cancelled or self.refused:
            # After a blocked clause the rest of this generation is discarded;
            # nothing un-audited may reach subtitles, TTS or the audio queue.
            return
        if not self.turn.first_content_at:
            self.turn.first_content_at = time.monotonic()
        for segment in self._splitter.feed(delta):
            self._enqueue(segment)

    def start(self) -> None:
        """启动文本、TTS 与音频三个后台发送任务。"""
        if self._tasks:
            return
        self._tasks = [
            asyncio.create_task(self._send_texts()),
            asyncio.create_task(self._synthesize()),
            asyncio.create_task(self._send_audio()),
        ]
        self._producer_task = self._tasks[1]

    async def finish(self) -> bool:
        """Flush the tail, wait for the workers and report whether text was sent.

        Audio/text terminal frames are sent by the turn owner, not here, so an
        internal failure can be reported once with a single owner.
        """
        if self._closed:
            return self._text_seq > 0
        tail = None if self.refused else self._splitter.flush()
        if tail:
            self._enqueue(tail)
        self._no_more_text = True
        self._no_more_tts = True
        # The sentinels are only a wake-up hint. If a queue is full the
        # consumer drains it and observes the flag, so this never blocks.
        try:
            self._text_queue.put_nowait(None)
        except asyncio.QueueFull:
            pass
        try:
            self._tts_queue.put_nowait(None)
        except asyncio.QueueFull:
            pass
        error = await self._wait_tasks()
        self._closed = True
        if error is not None:
            raise error
        return self._text_seq > 0

    async def abort(self, *, user_cancel: bool = False) -> None:
        """Stop this reply without blocking on any queue.

        ``turn.cancelled`` is reserved for an explicit user/barge-in cancel.
        An internal TTS/LLM failure calls ``abort()`` without the flag so the
        normal turn cleanup still reopens the input gate.
        """
        self._closed = True
        self._accepting = False
        if user_cancel:
            self.turn.cancelled = True
        self._no_more_text = self._no_more_tts = True
        self._audio_done.set()
        for task in self._tasks:
            if not task.done():
                task.cancel()
        if self._tasks:
            # Cancellation is immediate; gather only collects the results.
            await asyncio.gather(*self._tasks, return_exceptions=True)
        for queue in (self._text_queue, self._tts_queue, self._audio_queue):
            while not queue.empty():
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    break

    async def _wait_tasks(self) -> BaseException | None:
        """Wait for the workers; cancel siblings as soon as one fails."""
        tasks = list(self._tasks)
        if not tasks:
            return None
        error: BaseException | None = None
        try:
            done, _pending = await asyncio.wait(
                tasks, return_when=asyncio.FIRST_EXCEPTION
            )
        except asyncio.CancelledError:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise
        for task in done:
            if task.cancelled():
                continue
            exc = task.exception()
            if exc is not None and error is None:
                error = exc
        if error is not None:
            for task in tasks:
                if not task.done():
                    task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        return error

    def _enqueue(self, segment: str) -> None:
        """审核一个短句，通过后同时加入文本队列与 TTS 队列。"""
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
        if self._text_queue.full() or self._tts_queue.full():
            # The answer is far longer than the model token limit; truncate
            # instead of growing memory while the audio queue applies backpressure.
            logger.warning(
                "streaming reply clause queue full: turn=%d seq=%d",
                self.turn.id,
                self._text_seq,
            )
            self._accepting = False
            self.turn.early_blocked = "clause_queue_full"
            return
        self._released.append(value)
        self._text_seq += 1
        self._text_queue.put_nowait((self._text_seq, value))
        self._tts_queue.put_nowait((self._text_seq, value))

    async def _next_clause(self, queue, done_flag: str):
        """取一个短句；队列为空且生产结束时返回 None。"""
        while True:
            try:
                return queue.get_nowait()
            except asyncio.QueueEmpty:
                if getattr(self, done_flag):
                    return None
            item = await queue.get()
            return item

    async def _send_texts(self) -> None:
        """按队列顺序发送文本增量，最后补发 text.done。"""
        while True:
            item = await self._next_clause(self._text_queue, "_no_more_text")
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
        # 只有确实发送过文本才补发结束帧，避免空回复也发 done。
        if self._text_seq and not self.turn.cancelled:
            await self.session.send_text(
                response_text_done(self.turn.id, self._text_seq)
            )

    async def _synthesize(self) -> None:
        """串行调用 TTS，把合成的音频按 20 ms 帧送入有界音频队列。"""
        try:
            while True:
                item = await self._next_clause(self._tts_queue, "_no_more_tts")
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
                            # 首块用较短的超时，尽快开播；后续块给 4 秒。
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
                    for offset in range(0, len(block), FRAME_BYTES):
                        chunk = block[offset : offset + FRAME_BYTES]
                        if chunk:
                            await self._audio_queue.put(chunk)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # The consumer watches this field; never block in finally to
            # publish it. A cancelled sender must not leave us stuck on put().
            self._producer_error = exc
            logger.warning(
                "streaming TTS failed: turn=%d error=%s",
                self.turn.id,
                type(exc).__name__,
            )
        finally:
            self._audio_done.set()

    async def _next_audio(self, timeout: float | None):
        """Wait for one PCM frame, the producer end, or a deadline."""
        if not self._audio_queue.empty():
            return self._audio_queue.get_nowait()
        if self._audio_done.is_set():
            return self._finish_audio()
        getter = asyncio.ensure_future(self._audio_queue.get())
        finished = asyncio.ensure_future(self._audio_done.wait())
        try:
            done, _pending = await asyncio.wait(
                {getter, finished},
                timeout=timeout,
                return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            for future in (getter, finished):
                if not future.done():
                    future.cancel()
        # A future can complete between wait() returning and this check.
        if getter.done() and not getter.cancelled():
            return getter.result()
        if finished.done():
            if not self._audio_queue.empty():
                return self._audio_queue.get_nowait()
            return self._finish_audio()
        raise asyncio.TimeoutError

    def _finish_audio(self):
        if self._producer_error is not None:
            raise TTSError("Speech synthesis failed") from self._producer_error
        return _END

    async def _send_audio(self) -> None:
        """按 20 ms 帧节奏发送 PCM，配合预缓冲与突发额度控制节流。"""
        loop = asyncio.get_running_loop()
        pacer = FramePacer(self.settings)
        first_timeout = max(
            0.05, float(getattr(self.settings, "tts_first_audio_timeout_s", 0) or 0)
        )
        stall_timeout = max(
            0.05, float(getattr(self.settings, "tts_stall_timeout_s", 4.0) or 0)
        )
        pending = bytearray()
        sent = 0
        first_deadline = 0.0
        while True:
            if not sent:
                # The deadline starts when the first clause is handed to TTS,
                # not when the sender task starts: model generation time must
                # not be counted as a TTS stall.
                if not self.turn.tts_request_at:
                    timeout = None
                else:
                    # Bound the wait for the *first playable frame*: a provider
                    # can deliver a 100 B block and then stall, which used to
                    # wait forever because "first block" was already true.
                    if not first_deadline:
                        first_deadline = loop.time() + first_timeout
                    timeout = first_deadline - loop.time()
                    if timeout <= 0:
                        raise TTSError("Speech synthesis produced no first audio")
            elif self._audio_queue.empty():
                timeout = stall_timeout
            else:
                timeout = None
            try:
                item = await self._next_audio(timeout)
            except asyncio.TimeoutError as exc:
                if not sent:
                    raise TTSError("Speech synthesis produced no first audio") from exc
                raise TTSError("Audio stalled during playback") from exc
            if item is _END:
                break
            pending.extend(item)
            while len(pending) >= FRAME_BYTES:
                frame = bytes(pending[:FRAME_BYTES])
                del pending[:FRAME_BYTES]
                if self.turn.cancelled:
                    return
                wait_from = loop.time()
                await pacer.wait_for_credit()
                self.turn.credit_wait_ms += round((loop.time() - wait_from) * 1000)
                self.session.sequence = (self.session.sequence + 1) & 0xFFFF
                write_from = loop.time()
                await self.session.send_bytes(
                    pack_frame(frame, self.session.sequence)
                )
                self.turn.write_wait_ms = max(
                    self.turn.write_wait_ms, round((loop.time() - write_from) * 1000)
                )
                if not sent:
                    # 首帧发出后记录时间并回调，用于上报“已开口”状态。
                    self.turn.first_frame_at = time.monotonic()
                    self._sent_audio = True
                    if self._first_frame_callback is not None:
                        await self._first_frame_callback()
                # 以“已排到未来”的播放时钟为基准，保证长期发送节奏不漂移。
                pacer.consume()
                sent += 1
        if pending and not self.turn.cancelled:
            # 末尾不足一帧的 PCM 补零，保证设备收到完整帧。
            frame = bytes(pending).ljust(FRAME_BYTES, b"\x00")
            await pacer.wait_for_credit()
            self.session.sequence = (self.session.sequence + 1) & 0xFFFF
            await self.session.send_bytes(pack_frame(frame, self.session.sequence))
            if not sent:
                self.turn.first_frame_at = time.monotonic()
                self._sent_audio = True
                if self._first_frame_callback is not None:
                    await self._first_frame_callback()
            sent += 1
        self.turn.frames_sent = sent
        if self._producer_error is not None:
            raise TTSError("Speech synthesis failed") from self._producer_error
        if not sent and self._text_seq and not self.turn.cancelled:
            # Text was released but no playable frame arrived: report a
            # synthetic failure instead of a silent "successful" turn.
            raise TTSError("Speech synthesis produced no audio")
