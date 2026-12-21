"""Adaptive endpoint VAD for 16-bit mono 20 ms frames.

Design goals (stage A of the latency plan):

* remove the DC offset before measuring energy;
* learn the room noise floor and require a signal-to-noise margin;
* keep a 300 ms pre-roll so a soft onset is not lost;
* count *effective voiced milliseconds*, not frames or raw buffer length;
* ignore isolated high-energy spikes when deciding the endpoint;
* expose the reason (silence / short word / max duration / noise) for logs.

本模块实现 16-bit 单声道 20 ms 帧的自适应端点 VAD：先去除直流再计算能量，
在线估计房间底噪并保留信噪比余量，用 300 ms 预卷避免轻声起音被截掉，统计
“有效语音毫秒数”而不是帧数或缓冲长度，并在日志中暴露收尾原因。
"""
from __future__ import annotations

import logging
import math
import time
from collections import deque
from dataclasses import dataclass

from ...core.settings import Settings
from .audio_processor import FrameStats, analyze_frame
from .endpoint_detector import decide_end, normalize_text
from .noise_estimator import NoiseEstimator

logger = logging.getLogger(__name__)

try:  # Optional: the server keeps working with energy-only detection.
    import webrtcvad as _webrtcvad
except Exception:  # pragma: no cover - depends on the deployment image
    _webrtcvad = None

webrtcvad_available = _webrtcvad is not None


@dataclass(slots=True)
class VADResult:
    """一次 VAD 处理的结果；服务端据此判断起音、收尾或噪声拒绝。

    event 为空表示本帧没有状态变化；utterance 仅在正常收尾时携带音频。
    """

    event: str | None = None  # "start" | "end" | "reject"
    utterance: bytes | None = None
    silence_ms: int = 0
    reason: str = ""
    forced: bool = False
    voiced_ms: int = 0
    noise_floor_dbfs: float = -120.0
    onset_dbfs: float = -120.0
    speech_rms_dbfs: float = -120.0
    peak: int = 0
    clip_ratio: float = 0.0
    last_voice_seq: int = -1


class AdaptiveVAD:
    """Energy + adaptive noise floor (+ optional WebRTC voice evidence).

    以帧能量为主、可选融合 WebRTC 语音证据，并根据房间底噪动态抬高阈值。
    """

    actual_provider = "adaptive"

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self.requested_provider = (settings.vad_provider or "adaptive").lower()
        self._frame_ms = max(1, settings.frame_ms)
        self._sample_rate = settings.sample_rate
        # 最长语音时长换算成字节数（16-bit 单声道每毫秒 sample_rate*2 字节）。
        self._max_bytes = (
            settings.vad_max_speech_ms * settings.sample_rate * 2 // 1000
        )
        # 预卷、起音窗口等毫秒配置统一换算为帧数，至少保留 1 帧。
        self._preroll_frames = max(1, settings.vad_preroll_ms // self._frame_ms)
        self._onset_window = max(1, settings.vad_onset_window_ms // self._frame_ms)
        self._onset_hits_required = max(1, settings.vad_onset_hits)
        self._min_speech_ms = max(1, settings.vad_min_speech_ms)
        self._tail_keep_ms = max(0, settings.vad_tail_keep_ms)

        self._noise = NoiseEstimator(
            frame_ms=self._frame_ms,
            window_ms=settings.vad_noise_window_ms,
            calibration_ms=settings.vad_calibration_ms,
            initial_dbfs=settings.vad_initial_noise_dbfs,
            stationarity_db=settings.vad_stationarity_db,
            quantile=settings.vad_noise_quantile,
        )
        self.degraded_reason = ""
        self._webrtc = None
        # WebRTC 不可用时记录降级原因，诊断接口会原样暴露。
        if _webrtcvad is None:
            if self.requested_provider in {"webrtcvad"}:
                self.degraded_reason = "webrtcvad 未安装，已降级为能量+底噪自适应"
        else:
            try:
                self._webrtc = _webrtcvad.Vad(
                    max(0, min(3, int(settings.vad_aggressiveness)))
                )
            except Exception as exc:  # pragma: no cover - defensive
                self.degraded_reason = f"webrtcvad 初始化失败：{exc}"

        self._pre: deque[tuple[bytes, bool, FrameStats, int | None, bool | None]] = deque(
            maxlen=self._preroll_frames
        )
        # 起音窗口：窗口内命中足够多帧才判定开始说话，抑制偶发噪声。
        self._onset: deque[bool] = deque(maxlen=self._onset_window)
        self._buffer = bytearray()
        self._in_speech = False
        self._silence_frames = 0
        self._pending_voice: FrameStats | None = None
        self._pending_sequence: int | None = None
        self._voiced_frames = 0
        self._voiced_rms_sum = 0.0
        # 最近约 3 秒的人声电平，用于识别持续不变的噪声（如风扇）。
        self._speech_levels: deque[float] = deque(
            maxlen=max(1, 3000 // self._frame_ms)
        )
        self._peak = 0
        self._clip_ratio = 0.0
        self._last_voice_seq = -1
        self._noise_at_start = self._noise.floor_dbfs
        self._last_voice_at = 0.0
        self._text = ""
        self._text_norm = ""
        self._text_voiced_frames = 0
        self._sentence_end = False

    # ------------------------------------------------------------------
    # Thresholds
    # ------------------------------------------------------------------
    @property
    def in_speech(self) -> bool:
        """当前是否处于说话状态。"""
        return self._in_speech

    def force_end(self, reason: str = "interrupted") -> VADResult:
        """Bounded endpoint when the uplink stops mid-utterance.

        上行链路中途断开时强制收尾；有效语音不足最短时长则按噪声拒绝。
        """
        if not self._in_speech:
            return VADResult()
        if self._voiced_frames * self._frame_ms < self._min_speech_ms:
            return self._finish(reason="noise_rejected", reject=True)
        return self._finish(reason=reason)

    @property
    def noise_floor_dbfs(self) -> float:
        """当前估计的环境噪声底（dBFS）。"""
        return self._noise.floor_dbfs

    def onset_threshold_dbfs(self) -> float:
        """起音阈值（dBFS）：底噪加信噪比余量，并高于保持阈值。"""
        floor = self._noise.floor_dbfs
        value = max(
            floor + self._settings.vad_onset_snr_db,
            self._settings.vad_min_onset_dbfs,
        )
        # 起音阈值比保持阈值高 3 dB，形成迟滞，避免在阈值附近反复触发。
        return max(value, self.hold_threshold_dbfs() + 3.0)

    def hold_threshold_dbfs(self) -> float:
        """保持阈值（dBFS）：已在说话时使用，比起音阈值更宽松。"""
        floor = self._noise.floor_dbfs
        return max(
            floor + self._settings.vad_hold_snr_db,
            self._settings.vad_min_hold_dbfs,
        )

    def _webrtc_is_speech(self, frame: bytes) -> bool | None:
        """Call WebRTC VAD once per frame; returns None when disabled/errored."""
        if self._webrtc is None:
            return None
        try:
            return bool(self._webrtc.is_speech(frame, self._sample_rate))
        except Exception:
            # A malformed frame must not crash the audio loop.
            return None

    @staticmethod
    def _combine_voice(
        stats: FrameStats, threshold_dbfs: float, webrtc_voice: bool | None
    ) -> bool:
        energy = stats.rms_db >= threshold_dbfs
        if webrtc_voice is None:
            return energy
        if webrtc_voice:
            # WebRTC evidence compensates a soft voice up to 6 dB below the
            # energy threshold (the plan's low-energy path).
            return energy or stats.rms_db >= threshold_dbfs - 6.0
        # Very loud energy still counts even when WebRTC rejects a pure tone
        # or a short unvoiced consonant.
        return energy and stats.rms_db >= threshold_dbfs + 12.0

    def _voice_hit(self, frame: bytes, stats: FrameStats, threshold_dbfs: float) -> bool:
        """判断一帧是否为人声；有 WebRTC 时把语音证据与能量证据融合。"""
        return self._combine_voice(stats, threshold_dbfs, self._webrtc_is_speech(frame))

    # ------------------------------------------------------------------
    # Audio processing
    # ------------------------------------------------------------------
    def process(self, frame: bytes, sequence: int | None = None) -> VADResult:
        """处理一帧 20 ms 的 PCM 数据，返回本帧产生的 VAD 结果。"""
        stats = analyze_frame(frame)
        if stats is None:
            return VADResult()

        if not self._in_speech:
            return self._process_listening(frame, stats, sequence)
        return self._process_speaking(frame, stats, sequence)

    def _process_listening(
        self, frame: bytes, stats: FrameStats, sequence: int | None
    ) -> VADResult:
        """未进入说话状态：更新底噪、起音窗口与预卷，等待起音条件成立。"""
        calibrating = not self._noise.calibrated
        onset_dbfs = self.onset_threshold_dbfs()
        # 每帧只调用一次 WebRTC VAD，即使底噪更新导致阈值变化也不重复调用。
        webrtc_voice = self._webrtc_is_speech(frame)
        voice = self._combine_voice(stats, onset_dbfs, webrtc_voice)

        if calibrating:
            # 校准期暂缓用疑似人声更新底噪，但仍按实际经过帧数推进校准期限。
            self._noise.observe(
                stats.rms_db, allow=not voice, speech_evidence=webrtc_voice is True
            )
        else:
            # 明显高于起音阈值的帧不参与学习，防止把语音当成噪声。
            allow_noise = (not voice) or (stats.rms_db < onset_dbfs + 6.0)
            self._noise.observe(stats.rms_db, allow=allow_noise)
            updated = self.onset_threshold_dbfs()
            if updated != onset_dbfs:
                onset_dbfs = updated
                voice = self._combine_voice(stats, onset_dbfs, webrtc_voice)

        self._onset.append(voice)
        self._pre.append((frame, voice, stats, sequence, webrtc_voice))
        just_calibrated = calibrating and self._noise.calibrated
        pre_candidate = False
        if just_calibrated:
            # Re-evaluate cached evidence at the calibrated threshold without
            # running the stateful WebRTC detector again on old frames.
            onset_dbfs = self.onset_threshold_dbfs()
            self._pre = deque(
                ((data, self._combine_voice(st, onset_dbfs, evidence), st, seq, evidence)
                 for data, _, st, seq, evidence in self._pre),
                maxlen=self._preroll_frames,
            )
            flags = [voiced for _, voiced, _, _, _ in self._pre]
            self._onset = deque(flags[-self._onset_window:], maxlen=self._onset_window)
            voice = flags[-1]
            pre_candidate = any(
                sum(flags[max(0, i + 1 - self._onset_window):i + 1]) >= self._onset_hits_required
                and flags[i] and i > 0 and flags[i - 1]
                for i in range(len(flags))
            )
        hits = sum(self._onset)
        # 校准完成前，只有达到“高响度起音”阈值才允许触发，避免吞掉第一句话。
        ready = self._noise.calibrated or stats.rms_db >= self._settings.vad_loud_onset_dbfs

        if ready and (
            (voice and hits >= self._onset_hits_required)
            or (just_calibrated and pre_candidate)
        ):
            self._begin_speech()
            return VADResult(
                event="start",
                noise_floor_dbfs=self._noise_at_start,
                onset_dbfs=onset_dbfs,
                voiced_ms=self._voiced_frames * self._frame_ms,
                last_voice_seq=self._last_voice_seq,
            )
        return VADResult()

    def _begin_speech(self) -> None:
        """进入说话状态：把预卷音频并回缓冲，并重置本轮的统计与文本证据。"""
        self._in_speech = True
        self._buffer = bytearray()
        self._voiced_frames = 0
        self._voiced_rms_sum = 0.0
        self._speech_levels.clear()
        self._peak = 0
        self._clip_ratio = 0.0
        self._noise_at_start = self._noise.floor_dbfs
        self._last_voice_seq = -1

        # 预卷帧按原顺序并入缓冲，其中被标记为人声的帧计入有效语音。
        trailing = 0
        for data, voiced, stats, sequence, _ in self._pre:
            self._buffer.extend(data)
            if voiced:
                self._count_voiced(stats, sequence)
                trailing = 0
            else:
                trailing += 1
        self._pre.clear()
        self._onset.clear()
        self._silence_frames = trailing
        self._pending_voice = None
        self._pending_sequence = None
        self._last_voice_at = time.monotonic() - trailing * self._frame_ms / 1000
        self._text = ""
        self._text_norm = ""
        self._text_voiced_frames = 0
        self._sentence_end = False

    def _count_voiced(self, stats: FrameStats, sequence: int | None = None) -> None:
        """累计一帧有效语音：帧数、RMS 总和、电平历史、峰值与削波比例。"""
        self._voiced_frames += 1
        self._voiced_rms_sum += stats.rms
        self._speech_levels.append(stats.rms_db)
        # 记录最新的人声帧序号，供上行丢帧或缺帧检测使用。
        if sequence is not None:
            self._last_voice_seq = sequence
        if stats.peak > self._peak:
            self._peak = stats.peak
        if stats.clip_ratio > self._clip_ratio:
            self._clip_ratio = stats.clip_ratio

    def _process_speaking(
        self, frame: bytes, stats: FrameStats, sequence: int | None
    ) -> VADResult:
        """说话中：用保持阈值判定人声，并检查噪声、时长与端点条件。"""
        self._buffer.extend(frame)
        hold_dbfs = self.hold_threshold_dbfs()
        voice = self._voice_hit(frame, stats, hold_dbfs)
        if not voice:
            # An isolated click belongs to the elapsed pause, even if loud.
            self._silence_frames += 1 + int(self._pending_voice is not None)
            self._pending_voice = None
            self._pending_sequence = None
        elif self._silence_frames and self._pending_voice is None:
            # Wait one frame before resetting silence. A genuine resumption
            # keeps both frames, even at the endpoint boundary.
            self._pending_voice = stats
            self._pending_sequence = sequence
        else:
            if self._pending_voice is not None:
                self._count_voiced(self._pending_voice, self._pending_sequence)
                self._pending_voice = None
                self._pending_sequence = None
            self._count_voiced(stats, sequence)
            self._silence_frames = 0
            self._last_voice_at = time.monotonic()

        silence_ms = self._silence_frames * self._frame_ms
        voiced_ms = self._voiced_frames * self._frame_ms
        if (
            self._settings.vad_stationary_reject_ms > 0
            and voiced_ms >= self._settings.vad_stationary_reject_ms
            and not self._text
            and len(self._speech_levels) >= 50
        ):
            # 至少积累约 1 秒（50 帧）电平后才做平稳性判断。
            recent = list(self._speech_levels)[-75:]
            mean = sum(recent) / len(recent)
            # 最近 75 帧（约 1.5 秒）的标准差，越小说明电平越接近恒定。
            variation = math.sqrt(
                sum((value - mean) ** 2 for value in recent) / len(recent)
            )
            # 1.5 dB 以内视为风扇/电流之类的稳态噪声，直接拒绝。
            if variation <= 1.5:
                logger.info(
                    "adaptive VAD rejecting stationary level: voiced_ms=%d "
                    "level=%.1fdB variation=%.2fdB",
                    voiced_ms,
                    mean,
                    variation,
                )
                # Learn it as the new floor so the same continuous fan does
                # not immediately re-trigger and loop until the ceiling.
                self._noise.force_floor(mean)
                return self._finish(reason="noise_rejected", reject=True)
        if len(self._buffer) >= self._max_bytes:
            # 达到时长上限：有效语音足够则正常结束，否则按噪声拒绝。
            if voiced_ms >= self._min_speech_ms:
                return self._finish(reason="max_duration", forced=True)
            return self._finish(reason="noise_rejected", reject=True)

        # Defer endpointing while confirming a possible resumption, including
        # when a new partial has just shortened the required silence.
        if voice:
            return VADResult()

        if voiced_ms < self._min_speech_ms and silence_ms >= self._settings.vad_end_ms:
            # A click/tone shorter than the effective-speech minimum must not
            # keep the detector in speech until the 15 s ceiling.
            # 无效语音且静音已达结束阈值：按噪声拒绝，避免咔哒声占满整个上限。
            return self._finish(reason="noise_rejected", reject=True)

        # A partial such as "你好" may lag behind a longer question. Expire
        # it by additional voiced audio, never by time spent pausing.
        continued_ms = (self._voiced_frames - self._text_voiced_frames) * self._frame_ms
        decision = decide_end(
            silence_ms=silence_ms,
            voiced_ms=voiced_ms,
            text=self._text if continued_ms < 300 else "",
            sentence_end=self._sentence_end,
            min_speech_ms=self._min_speech_ms,
            short_end_ms=self._settings.vad_short_end_ms,
            end_ms=self._settings.vad_end_ms,
            slow_end_ms=max(self._settings.vad_slow_end_ms, self._settings.vad_end_ms),
            text_assist=self._settings.vad_text_assist,
        )
        if decision.should_end:
            return self._finish(reason=decision.reason)
        return VADResult()

    def _finish(self, *, reason: str, forced: bool = False, reject: bool = False) -> VADResult:
        """收尾：裁剪拖尾、汇总统计并重置本轮状态。"""
        silence_ms = self._silence_frames * self._frame_ms
        voiced_ms = self._voiced_frames * self._frame_ms
        # 拖尾保留：只裁掉超出 tail_keep_ms 的尾部静音；强制结束时不裁剪。
        trim_ms = 0 if forced else max(0, silence_ms - self._tail_keep_ms)
        # 毫秒换算为字节数（16-bit 单声道）。
        trim_bytes = trim_ms * self._sample_rate * 2 // 1000
        if trim_bytes > 0 and len(self._buffer) > trim_bytes:
            utterance = bytes(self._buffer[: len(self._buffer) - trim_bytes])
        else:
            utterance = bytes(self._buffer)

        speech_rms = (
            self._voiced_rms_sum / self._voiced_frames
            if self._voiced_frames
            else 0.0
        )
        speech_rms_db = (
            20.0 * math.log10(speech_rms / 32768.0) if speech_rms > 0 else -120.0
        )
        # 被拒绝时不上送音频，只保留原因与统计供诊断。
        result = VADResult(
            event="reject" if reject else "end",
            utterance=None if reject else utterance,
            silence_ms=silence_ms,
            reason=reason,
            forced=forced,
            voiced_ms=voiced_ms,
            noise_floor_dbfs=self._noise_at_start,
            onset_dbfs=self.onset_threshold_dbfs(),
            speech_rms_dbfs=speech_rms_db,
            peak=self._peak,
            clip_ratio=self._clip_ratio,
            last_voice_seq=self._last_voice_seq,
        )
        logger.info(
            "adaptive VAD %s: reason=%s voiced_ms=%d silence_ms=%d "
            "noise_floor=%.1fdB onset=%.1fdB speech=%.1fdB clip=%.3f",
            result.event,
            reason,
            voiced_ms,
            silence_ms,
            self._noise_at_start,
            self.onset_threshold_dbfs(),
            speech_rms_db,
            self._clip_ratio,
        )
        self._reset_turn()
        return result

    def _reset_turn(self) -> None:
        """清空本轮所有临时状态，为下一句话做准备。"""
        self._buffer = bytearray()
        self._in_speech = False
        self._silence_frames = 0
        self._pending_voice = None
        self._pending_sequence = None
        self._voiced_frames = 0
        self._voiced_rms_sum = 0.0
        self._speech_levels.clear()
        self._peak = 0
        self._clip_ratio = 0.0
        self._last_voice_seq = -1
        self._last_voice_at = 0.0
        self._text = ""
        self._text_norm = ""
        self._text_voiced_frames = 0
        self._sentence_end = False
        self._pre.clear()
        self._onset.clear()

    # ------------------------------------------------------------------
    # Transcript evidence (optional, streaming ASR intermediate results)
    # ------------------------------------------------------------------
    def note_text(self, text: str, sentence_end: bool = False) -> None:
        """记录流式 ASR 的中间文本，仅在规范化文本变化时刷新已说帧锚点。"""
        if not self._in_speech:
            return
        value = (text or "").strip()
        changed_norm = False
        if value:
            norm = normalize_text(value)
            changed_norm = norm != self._text_norm
            if changed_norm:
                self._text_norm = norm
                self._text_voiced_frames = self._voiced_frames
            self._text = value
        if sentence_end:
            self._sentence_end = True
        elif value and changed_norm:
            # A new partial after a completed sentence belongs to the next
            # sentence; do not keep the old SentenceEnd flag.
            self._sentence_end = False

    def audio(self) -> bytes:
        """Audio since the last start, including the 300 ms pre-roll."""
        return bytes(self._buffer)

    @property
    def diagnostics(self) -> dict[str, object]:
        """返回给日志与监控使用的 VAD 诊断字段。"""
        return {
            "requested_provider": self.requested_provider,
            "actual_provider": self.actual_provider,
            "degraded_reason": self.degraded_reason,
            "webrtc_enabled": self._webrtc is not None,
            "noise_floor_dbfs": round(self._noise.floor_dbfs, 1),
            "onset_dbfs": round(self.onset_threshold_dbfs(), 1),
            "hold_dbfs": round(self.hold_threshold_dbfs(), 1),
            "in_speech": self._in_speech,
            "voiced_ms": self._voiced_frames * self._frame_ms,
        }
