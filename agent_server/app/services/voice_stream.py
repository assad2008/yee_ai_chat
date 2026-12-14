"""Bounded per-turn TTS prefetch and continuous 20 ms PCM framing.

中文说明：每个语音回合创建一个独立的预取流。模型还在生成文本时，先按自然
断句切出开头一小段送去合成，把首包等待提前；随后生产协程把 PCM 按
``FRAME_BYTES`` 定长分块写入有界队列（容量 32 块），播放侧连续取出 20 ms
帧下发，既限制内存占用，又让下游保持稳定节拍。
"""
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
# 中文说明：在开头 4~79 个字符内找第一个句末标点或逗号作为切分点；4 字符下限
# 避免碎片化请求，逗号后不接数字以免把小数点的分隔符当成断句。
_LEAD = re.compile(r"^.{4,79}?[。！？；!?]|^.{4,79}?(?:，|,(?![0-9]))", re.S)


class VoiceStream:
    """Only release audio matching the final answer, even after a tool round.

    中文说明：模型在工具回合之后可能改写答案，因此预取的音频只有在终稿仍以该
    前缀开头时才继续使用；否则丢弃队列重新合成，保证播出的永远是最终文本。
    """

    def __init__(self, tts, settings):
        """Bind one TTS backend and create the bounded frame queue.

        中文说明：队列按可播放毫秒数限长（默认 3 秒，640 B 一帧），合成侧比
        播放侧快时会阻塞在这里，既限制内存占用，也降低厂商侧的限流风险；后面的
        单调时间戳只用于 VOICE_TRACE 诊断。
        """
        self.tts = tts
        self.settings = settings
        self.prefix = ""
        self._producer: asyncio.Task | None = None
        self._remaining: asyncio.Future | None = None
        # Same playable-time bound as the streaming path: queue PCM by 20 ms
        # frames, not by provider block count (4 KiB × 32 was ~4.1 s).
        frame_ms = max(1, int(getattr(settings, "frame_ms", 20)))
        queue_ms = max(
            frame_ms * 10, int(getattr(settings, "tts_reply_queue_ms", 3000))
        )
        self._queue: asyncio.Queue[bytes | Exception | None] = asyncio.Queue(
            maxsize=max(8, queue_ms // frame_ms)
        )
        # Monotonic marks for the per-turn VOICE_TRACE log.
        self.first_content_at: float | None = None
        self.prefetch_at: float | None = None
        self.tts_request_at: float | None = None
        self.first_block_at: float | None = None
        self.first_yield_at: float | None = None

    def prefetch(self, text: str) -> None:
        """Kick off synthesis for the first clause as soon as it is available.

        中文说明：重复调用幂等——已有生产任务或文本不足 4 个字符时直接返回；
        命中 ``_LEAD`` 断句规则时记住前缀与时间戳，并用一个 future 等终稿余下
        的文本。
        """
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
        """Synthesize clause by clause and push PCM blocks into the queue.

        中文说明：首段是预取文本，之后每轮通过 ``remaining`` 取终稿余下的文本
        继续合成。失败以异常对象入队、正常结束以 ``None`` 入队，让消费侧能区
        分两种收尾。
        """
        try:
            while text:
                if self.tts_request_at is None:
                    self.tts_request_at = time.monotonic()
                # 优先走厂商流式接口，音频块边合成边下发；否则退化为整段合成。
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
        """Split one provider block into 20 ms frames and queue them.

        中文说明：部分代理会在一次读取里返回整段音频，按 640 B 切片可让播放侧
        尽早拿到首帧，也避免单个元素过大占满队列。
        """
        if not block:
            return
        if self.first_block_at is None:
            self.first_block_at = time.monotonic()
        # Limit memory even when a proxy delivers a whole response in one read.
        # 640 B = one 20 ms frame, matching the streaming reply queue.
        for offset in range(0, len(block), FRAME_BYTES):
            await self._queue.put(block[offset : offset + FRAME_BYTES])

    async def close(self) -> None:
        """Cancel the producer and wait for it to unwind.

        中文说明：取消后仍需 await，保证生产者不再往队列里追加；异常通过
        ``return_exceptions`` 吞掉，关闭路径不应影响调用方收尾。
        """
        if self._producer:
            self._producer.cancel()
            await asyncio.gather(self._producer, return_exceptions=True)
            self._producer = None

    async def frames(self, answer: str) -> AsyncIterator[bytes]:
        """Yield the answer as fixed 20 ms frames, starting a producer if needed.

        中文说明：若终稿不再以预取前缀开头（工具回合改写了答案），先作废预取
        结果并重建队列再重新合成；否则把余下文本交给已有任务。不足一帧的尾部
        用静音补齐，保证固件每次收到的都是完整帧。
        """
        # 终稿与预取前缀不一致：预取音频作废，丢弃队列后按终稿重新合成。
        if self._producer and not answer.startswith(self.prefix):
            await self.close()
            self._queue = asyncio.Queue(maxsize=self._queue.maxsize)
        if self._producer:
            self._remaining.set_result(answer[len(self.prefix):])
        else:
            self._producer = asyncio.create_task(self._produce(answer, None))

        pending = bytearray()
        emitted = False
        # The deadline covers the first *playable frame*. A provider can return
        # a 100 B block (first_block_at set) and then stall; waiting without a
        # deadline after the first block used to hang such a turn forever.
        first_timeout = float(
            getattr(self.settings, "tts_first_audio_timeout_s", 0) or 0
        )
        first_deadline = (
            time.monotonic() + first_timeout if first_timeout > 0 else 0.0
        )
        stall_timeout = max(
            0.05, float(getattr(self.settings, "tts_stall_timeout_s", 4.0) or 0)
        )
        while True:
            if not emitted:
                wait = (
                    max(0.0, first_deadline - time.monotonic())
                    if first_deadline
                    else None
                )
                if wait is not None and wait <= 0:
                    raise TTSError("Speech synthesis produced no first audio")
                try:
                    part = (
                        await asyncio.wait_for(self._queue.get(), timeout=wait)
                        if wait is not None
                        else await self._queue.get()
                    )
                except asyncio.TimeoutError as exc:
                    raise TTSError("Speech synthesis produced no first audio") from exc
            # While playing, the C3 times out after 5 s without a complete
            # frame. Finish a stalled stream before that watchdog fires.
            # 播放中队列见底：在固件看门狗之前主动收尾。
            elif self._queue.empty():
                try:
                    part = await asyncio.wait_for(
                        self._queue.get(), timeout=stall_timeout
                    )
                except asyncio.TimeoutError as exc:
                    raise TTSError("Audio stalled during playback") from exc
            else:
                part = await self._queue.get()
            if part is None:
                # 生产者已结束：把残余不足一帧的音频补齐后返回。
                if pending:
                    if self.first_yield_at is None:
                        self.first_yield_at = time.monotonic()
                    yield bytes(pending).ljust(FRAME_BYTES, b"\x00")
                return
            if isinstance(part, Exception):
                # 合成失败：转成 TTSError，交由上层降级为纯文本回复。
                raise TTSError("Speech synthesis failed") from part
            pending.extend(part)
            while len(pending) >= FRAME_BYTES:
                emitted = True
                if self.first_yield_at is None:
                    self.first_yield_at = time.monotonic()
                yield bytes(pending[:FRAME_BYTES])
                del pending[:FRAME_BYTES]
