"""Per-frame PCM statistics used by the adaptive VAD.

The upload path still forwards the original s16le payload unchanged.  Only the
detection branch removes the DC offset, so a biased microphone or ADC does not
look like continuous speech.
"""
from __future__ import annotations

import math
import struct
from dataclasses import dataclass


@dataclass(slots=True)
class FrameStats:
    samples: int
    dc: float
    rms: float
    rms_db: float
    peak: int
    clip_ratio: float


def analyze_frame(frame: bytes, *, clip_level: int = 32700) -> FrameStats | None:
    """Return DC/RMS/peak/clipping for one s16le mono frame."""
    count = len(frame) // 2
    if count <= 0:
        return None
    samples = struct.unpack_from(f"<{count}h", frame)
    total = 0
    square_total = 0
    peak = 0
    clipped = 0
    for sample in samples:
        total += sample
        square_total += sample * sample
        magnitude = sample if sample >= 0 else -sample
        if magnitude > peak:
            peak = magnitude
        if magnitude >= clip_level:
            clipped += 1
    mean = total / count
    variance = max(0.0, square_total / count - mean * mean)
    rms = math.sqrt(variance)
    # dBFS: full scale is +/-32768.  Silence maps to -120 dB instead of -inf.
    rms_db = 20.0 * math.log10(rms / 32768.0) if rms > 0 else -120.0
    return FrameStats(
        samples=count,
        dc=mean,
        rms=rms,
        rms_db=rms_db,
        peak=peak,
        clip_ratio=clipped / count,
    )
