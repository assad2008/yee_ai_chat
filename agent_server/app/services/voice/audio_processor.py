"""Per-frame PCM statistics used by the adaptive VAD.

The upload path still forwards the original s16le payload unchanged.  Only the
detection branch removes the DC offset, so a biased microphone or ADC does not
look like continuous speech.

本模块计算自适应 VAD 所需的单帧 PCM 统计：上传路径仍原样转发 s16le 数据，
只有检测分支在算能量前去除直流偏置，避免偏置麦克风被误判为持续语音。
"""
from __future__ import annotations

import math
import struct
from dataclasses import dataclass


@dataclass(slots=True)
class FrameStats:
    """单帧 PCM 的统计结果，字段对应 DC、RMS、dBFS、峰值与削波比例。"""

    samples: int
    dc: float
    rms: float
    rms_db: float
    peak: int
    clip_ratio: float


def analyze_frame(frame: bytes, *, clip_level: int = 32700) -> FrameStats | None:
    """Return DC/RMS/peak/clipping for one s16le mono frame.

    解析一帧 s16le 单声道 PCM 并返回统计结果；空帧或长度不足一个样本时
    返回 None。clip_level 是判定削波的幅度阈值。
    """
    count = len(frame) // 2
    if count <= 0:
        return None
    # s16le 单声道：每 2 字节一个样本，按小端有符号 16 位解析。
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
    # 先去直流再算方差，偏置麦克风不会表现为持续语音；方差取 0 下界。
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
