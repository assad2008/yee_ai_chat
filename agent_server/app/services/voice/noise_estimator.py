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
"""
from __future__ import annotations

import math
from collections import deque

_ABS_MIN_DBFS = -85.0
_ABS_MAX_DBFS = -6.0


def _clamp(value: float) -> float:
    return max(_ABS_MIN_DBFS, min(_ABS_MAX_DBFS, value))


def _percentile(values: list[float], fraction: float) -> float:
    ordered = sorted(values)
    if not ordered:
        return _ABS_MIN_DBFS
    index = int(round((len(ordered) - 1) * fraction))
    return ordered[max(0, min(len(ordered) - 1, index))]


class NoiseEstimator:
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
        self._quantile = max(0.0, min(1.0, quantile))
        self._window: deque[float] = deque(maxlen=self._window_frames)
        self._calibration: list[float] = []
        self._floor = self._initial
        self._updates = 0
        self.calibrated = False

    @property
    def floor_dbfs(self) -> float:
        return self._floor

    def force_floor(self, dbfs: float) -> None:
        """Adopt a level as noise after a stationary candidate is rejected."""
        # Unlike the slow tracker, this may learn a loud steady fan (above the
        # normal -25 dBFS ceiling); otherwise onset would immediately retrigger.
        self._floor = max(_ABS_MIN_DBFS, min(-6.0, dbfs))
        self._window.clear()
        self._window.extend([self._floor] * self._window_frames)
        self.calibrated = True

    def observe(self, rms_db: float, *, allow: bool = True) -> float:
        """Feed one frame level; returns the current floor estimate."""
        if not allow:
            return self._floor

        if not self.calibrated:
            self._calibration.append(rms_db)
            if len(self._calibration) >= self._calibration_frames:
                self._finish_calibration()
            return self._floor

        self._window.append(rms_db)
        self._updates += 1
        # Updating every frame makes a fan chase the floor too quickly during a
        # short pause.  Every 100 ms is responsive enough for room noise.
        if self._updates % max(1, 100 // self.frame_ms):
            return self._floor

        candidate = _clamp(_percentile(list(self._window), self._quantile))
        # Fall quickly when the room gets quieter, rise slowly when it gets
        # louder so a passing noise does not desensitise the detector.
        alpha = 0.35 if candidate < self._floor else 0.08
        self._floor += alpha * (candidate - self._floor)
        self._floor = _clamp(self._floor)
        return self._floor

    def _finish_calibration(self) -> None:
        values = self._calibration
        mean = sum(values) / len(values)
        variance = sum((value - mean) ** 2 for value in values) / len(values)
        deviation = math.sqrt(variance)

        if mean > -38.0:
            if deviation <= self._stationarity_db and mean < -25.0:
                # A loud but steady fan/hum is still room noise.  A person
                # speaking a syllable normally varies by more than 5 dB.
                self._floor = _clamp(mean)
            else:
                # Clearly speech or a loud test tone, not room noise.  Keep
                # the conservative cold-start floor so the first word triggers.
                self._floor = self._initial
        elif deviation <= self._stationarity_db:
            # A steady fan/hum can be learned immediately.
            self._floor = _clamp(mean)
        else:
            # Mixed silence and speech: use the quiet tail, never above the
            # conservative cold-start value.
            self._floor = _clamp(min(_percentile(values, 0.2), self._initial))

        self._window.extend(values)
        self.calibrated = True
