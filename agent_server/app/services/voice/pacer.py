"""Shared 20 ms downlink pacing for full-answer and streaming replies.

Both reply paths must use the same pre-buffer, low-water and burst constants;
otherwise a firmware FIFO that stays healthy on one path can underrun or drop
on the other.  This object owns only the clock and credit arithmetic: the
callers keep their own terminal/error handling.

中文说明：整段回答与分句早播共用同一个节拍器，避免两套参数逐渐分叉。节拍器
只负责“还能连续发几帧、什么时候等到低水位再补发”，不涉及协议与收尾。
"""
from __future__ import annotations

import asyncio


class FramePacer:
    def __init__(self, settings) -> None:
        loop = asyncio.get_running_loop()
        frame_ms = max(1, int(settings.frame_ms))
        self.frame_ms = frame_ms
        self.pre_roll = max(1, int(settings.tts_prebuffer_ms) // frame_ms)
        self.burst = max(1, int(settings.tts_burst_ms) // frame_ms)
        self.low = max(0, int(settings.tts_buffer_low_ms))
        self.tick = max(0.001, int(settings.tts_send_tick_ms) / 1000)
        self.queued_until = loop.time()
        self.credit = self.pre_roll

    def reset(self) -> None:
        self.queued_until = asyncio.get_running_loop().time()
        self.credit = self.pre_roll

    async def wait_for_credit(self) -> None:
        """Block until the playback clock has drained enough to burst again."""
        if self.credit:
            return
        loop = asyncio.get_running_loop()
        while (delay := self.queued_until - loop.time() - self.low / 1000) > 0:
            await asyncio.sleep(min(self.tick, delay))
        self.credit = self.burst

    def consume(self) -> None:
        """Advance the playback clock by one frame and spend one credit."""
        loop = asyncio.get_running_loop()
        self.queued_until = max(self.queued_until, loop.time()) + self.frame_ms / 1000
        self.credit -= 1
