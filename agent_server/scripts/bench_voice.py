"""Offline A/B of the serial and overlapped pipelines. No cloud, microphone or device."""
from __future__ import annotations

import asyncio
import json
import statistics
import time

import httpx

from app.core.protocol import unpack_frames
from app.core.settings import Settings
from app.services.llm import OpenAICompatibleLLM
from app.services.pipeline import AgentPipeline, ConnectionSession, EnergyVAD

LEAD = "我有一个小故事。"
TAIL = "山坡上住着一只喜欢唱歌的小兔子。"


class ModelStream(httpx.AsyncByteStream):
    async def __aiter__(self):
        for delay, text in [(0.2, LEAD), (0.3, TAIL)]:
            await asyncio.sleep(delay)
            event = {"choices": [{"delta": {"content": text}}]}
            yield ("data: " + json.dumps(event) + "\n\n").encode()
        yield b"data: [DONE]\n\n"


async def model(request):
    if json.loads(request.content)["stream"]:
        return httpx.Response(200, stream=ModelStream())
    await asyncio.sleep(0.5)
    return httpx.Response(200, json={"choices": [{"message": {"content": LEAD + TAIL}}]})


class ASR:
    async def transcribe(self, pcm, **kwargs):
        await asyncio.sleep(0.15)
        return "请讲一个故事。"


class TTS:
    async def stream(self, text, **kwargs):
        # Same cost per character in both variants. First block after 100 ms.
        await asyncio.sleep(0.1)
        yield bytes(640 * 5)
        await asyncio.sleep(0.01 * len(text))
        yield bytes(640 * (len(text) - 5))


class BufferedTTS:
    async def synthesize(self, text, **kwargs):
        return b"".join([part async for part in TTS().stream(text)])


class Device:
    def __init__(self):
        self.first = None
        self.playable = None
        self.frames = 0

    async def send_text(self, text):
        pass

    async def send_bytes(self, packet):
        self.frames += len(unpack_frames(packet))
        if self.frames == 1:
            self.first = time.perf_counter()
        if self.frames == 4:
            self.playable = time.perf_counter()


async def trial(llm, optimized):
    cfg = Settings(vad_end_ms=480 if optimized else 600, voice_prefetch=optimized)
    device = Device()
    pipeline = AgentPipeline(cfg, ASR(), llm, TTS() if optimized else BufferedTTS())
    session = ConnectionSession(device, pipeline)
    vad = EnergyVAD(cfg)
    for _ in range(50):
        vad.process(b"\x00\x20" * 320)
    start = time.perf_counter()
    for i in range(1, 41):
        await asyncio.sleep(max(0, start + i * 0.02 - time.perf_counter()))
        event = vad.process(bytes(640))
        if event.event == "end":
            await session.process_utterance(event.utterance, event.silence_ms)
            break
    assert device.frames == len(LEAD + TAIL)
    return (device.first - start) * 1000, (device.playable - start) * 1000


async def main():
    print("Simulated providers: ASR 150 ms, LLM 200+300 ms, TTS 100 ms + 10 ms/char.")
    print("No device, network, cloud inference or acoustic delay is measured.")
    async with httpx.AsyncClient(transport=httpx.MockTransport(model)) as client:
        llm = OpenAICompatibleLLM(Settings(), client)
        for optimized in (False, True):
            samples = [await trial(llm, optimized) for _ in range(5)]
            first, ready = map(statistics.median, zip(*samples))
            mode = "prefetch" if optimized else "serial"
            print(f"{mode} n=5 median first_frame={first:.0f} ms four_frames={ready:.0f} ms")


if __name__ == "__main__":
    asyncio.run(main())
