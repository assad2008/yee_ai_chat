"""Environment-noise estimation for the adaptive VAD.

Cold start is the dangerous part: a fan or a DC-biased ADC can sound like
speech for the first few hundred milliseconds.  The estimator therefore:

* observes a short calibration window (300 ms by default);
* adopts a steady low-level signal as the noise floor, but refuses to learn a
  loud signal (a user who starts talking immediately);
* afterwards follows a low quantile of trusted non-speech frames slowly, with
  fast downward and slow upward adaptation.

All levels are dBFS, so the values can be compared with the VAD thresholds
without another unit conversion.

本模块为自适应 VAD 估计环境噪声底：冷启动用一小段校准窗口定初值，之后缓慢
跟随可信的非语音帧；所有电平统一用 dBFS，可直接与 VAD 阈值比较。
"""
from __future__ import annotations

import math
from collections import deque

# 底噪估计的物理夹取范围：低于 -85 dBFS 视为静音，高于 -6 dBFS 不像环境噪声。
_ABS_MIN_DBFS = -85.0
_ABS_MAX_DBFS = -6.0


def _clamp(value: float) -> float:
    """把电平夹到底噪估计允许的上下限内。"""
    return max(_ABS_MIN_DBFS, min(_ABS_MAX_DBFS, value))


def _percentile(values: list[float], fraction: float) -> float:
    """取经验分位数；空列表返回下限值。"""
    ordered = sorted(values)
    if not ordered:
        return _ABS_MIN_DBFS
    index = int(round((len(ordered) - 1) * fraction))
    return ordered[max(0, min(len(ordered) - 1, index))]


class NoiseEstimator:
    """环境噪声底估计器，单位为 dBFS。

    冷启动阶段拒绝学习过响电平，稳定后以低分位数慢速跟随房间噪声。
    """

    def __init__(
        self,
        *,
        frame_ms: int,
        window_ms: int = 3000,
        calibration_ms: int = 300,
        initial_dbfs: float = -65.0,
        stationarity_db: float = 5.0,
        quantile: float = 0.2,
    ) -> None:
        self.frame_ms = max(1, frame_ms)
        self._window_frames = max(1, window_ms // self.frame_ms)
        self._calibration_frames = max(1, calibration_ms // self.frame_ms)
        self._initial = _clamp(initial_dbfs)
        self._stationarity_db = max(0.5, stationarity_db)
        # 默认取 20% 分位数，避开偶发的高能量帧。
        self._quantile = max(0.0, min(1.0, quantile))
        self._window: deque[float] = deque(maxlen=self._window_frames)
        self._calibration: list[float] = []
        self._calibration_levels: list[float] = []
        self._calibration_speech_hits = 0
        self._calibration_elapsed = 0
        self._floor = self._initial
        self._updates = 0
        self.calibrated = False

    @property
    def floor_dbfs(self) -> float:
        """当前噪声底估计（dBFS）。"""
        return self._floor

    def force_floor(self, dbfs: float) -> None:
        """Adopt a level as noise after a stationary candidate is rejected.

        平稳噪声被拒绝后，直接把该电平采纳为新底噪，避免同一噪声反复触发。
        """
        # Unlike the slow tracker, this may learn a loud steady fan (above the
        # normal -25 dBFS ceiling); otherwise onset would immediately retrigger.
        # 这里允许学习高于 -25 dBFS 的稳态噪声，否则起音会立刻再次触发。
        self._floor = max(_ABS_MIN_DBFS, min(-6.0, dbfs))
        self._window.clear()
        self._window.extend([self._floor] * self._window_frames)
        self.calibrated = True

    def observe(
        self, rms_db: float, *, allow: bool = True, speech_evidence: bool = False
    ) -> float:
        """Feed one frame level; returns the current floor estimate.

        输入一帧的 RMS 电平并返回当前底噪估计。校准期按实际经过帧数推进期限，
        allow=False 时不污染底噪样本但仍推进校准计时。
        """
        if not self.calibrated:
            # 区分已过帧数与可信底噪帧数，避免冷启动疑似语音一直拖住校准完成。
            self._calibration_elapsed += 1
            self._calibration_levels.append(rms_db)
            self._calibration_speech_hits += int(speech_evidence)
            if allow:
                self._calibration.append(rms_db)
            if self._calibration_elapsed >= self._calibration_frames:
                self._finish_calibration()
            return self._floor

        if not allow:
            return self._floor

        self._window.append(rms_db)
        self._updates += 1
        # Updating every frame makes a fan chase the floor too quickly during a
        # short pause.  Every 100 ms is responsive enough for room noise.
        # 约每 100 ms 更新一次底噪，兼顾跟随速度与稳定性。
        if self._updates % max(1, 100 // self.frame_ms):
            return self._floor

        # 用低分位数估计底噪，避免人声帧把底噪整体抬高。
        candidate = _clamp(_percentile(list(self._window), self._quantile))
        # Fall quickly when the room gets quieter, rise slowly when it gets
        # louder so a passing noise does not desensitise the detector.
        # 下行快（0.35）、上行慢（0.08），形成不对称跟随。
        alpha = 0.35 if candidate < self._floor else 0.08
        self._floor += alpha * (candidate - self._floor)
        self._floor = _clamp(self._floor)
        return self._floor

    def _finish_calibration(self) -> None:
        """校准窗口结束：根据均值、标准差与分位数选定初始底噪。"""
        values = self._calibration
        levels = self._calibration_levels
        # Keep an independent level history even when energy alone marked
        # every frame as a candidate. A steady room noise present throughout
        # calibration must not become a speech onset at the deadline.
        if len(levels) >= 3:
            mean_level = sum(levels) / len(levels)
            variation = math.sqrt(sum((x - mean_level) ** 2 for x in levels) / len(levels))
            if (
                variation <= min(1.5, self._stationarity_db)
                and mean_level < -25.0
                and self._calibration_speech_hits < max(3, len(levels) // 3)
            ):
                self._floor = _clamp(mean_level)
                self._window.extend(levels)
                self.calibrated = True
                return
        min_trusted = max(3, self._calibration_frames // 3)
        if len(values) < min_trusted:
            # 可信底噪样本不足时保留保守初值，避免把首句轻声当成底噪。
            self._floor = self._initial
            if values:
                self._window.extend(values)
            self.calibrated = True
            return
        mean = sum(values) / len(values)
        variance = sum((value - mean) ** 2 for value in values) / len(values)
        deviation = math.sqrt(variance)

        if mean > -38.0:
            if deviation <= self._stationarity_db and mean < -25.0:
                # A loud but steady fan/hum is still room noise.  A person
                # speaking a syllable normally varies by more than 5 dB.
                # 较响但稳定的信号判为风扇/电流声，可作为底噪。
                self._floor = _clamp(mean)
            else:
                # Clearly speech or a loud test tone, not room noise.  Keep
                # the conservative cold-start floor so the first word triggers.
                # 波动大说明是语音或测试音，保留保守初值，确保第一句话能触发。
                self._floor = self._initial
        elif deviation <= self._stationarity_db:
            # A steady fan/hum can be learned immediately.
            # 安静且稳定：直接采用均值作为底噪。
            self._floor = _clamp(mean)
        else:
            # Mixed silence and speech: use the quiet tail, never above the
            # conservative cold-start value.
            # 静音与语音混杂：取低分位数，且不高于保守初值。
            self._floor = _clamp(min(_percentile(values, 0.2), self._initial))

        self._window.extend(values)
        self.calibrated = True
