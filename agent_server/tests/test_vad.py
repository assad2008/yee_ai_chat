from __future__ import annotations

import math
import struct

from app.services.pipeline import EnergyVAD
from app.core.settings import Settings

FRAME_SAMPLES = 320


def tone_frame(amplitude: int = 8000, frequency: float = 440.0, index: int = 0) -> bytes:
    samples = [
        int(amplitude * math.sin(2 * math.pi * frequency * (index + i) / 16000))
        for i in range(FRAME_SAMPLES)
    ]
    return struct.pack(f"<{FRAME_SAMPLES}h", *samples)


def silence_frame() -> bytes:
    return b"\x00\x00" * FRAME_SAMPLES


def test_vad_detects_utterance() -> None:
    settings = Settings(vad_energy_threshold=300)
    vad = EnergyVAD(settings)

    events = []
    utterance = None
    for i in range(50):  # 1 s tone
        result = vad.process(tone_frame(index=i * FRAME_SAMPLES))
        if result.event:
            events.append(result.event)
    for _ in range(40):  # 0.8 s silence, longer than VAD_END_MS
        result = vad.process(silence_frame())
        if result.event:
            events.append(result.event)
            utterance = result.utterance

    assert "start" in events
    assert "end" in events
    assert utterance is not None
    assert len(utterance) >= 16000 * 2 * 0.8


def test_vad_ignores_silence() -> None:
    settings = Settings(vad_energy_threshold=300)
    vad = EnergyVAD(settings)
    for _ in range(100):
        assert vad.process(silence_frame()).event is None
