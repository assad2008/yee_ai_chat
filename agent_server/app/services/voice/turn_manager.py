"""Per-turn state for the voice pipeline.

A connection may still be cleaning up an old TTS/ASR socket when the next
utterance arrives.  Keeping the mutable state on a turn object means old
callbacks can only release their own handles and cannot reset the new turn's
timers, gate or history.
"""
from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field


@dataclass(slots=True)
class TurnState:
    id: int
    created_at: float = field(default_factory=time.monotonic)
    committed_at: float = 0.0
    speech_started_at: float = 0.0
    uplink_at: float = 0.0

    pcm: bytes = b""
    silence_ms: int = 0
    reason: str = ""
    forced: bool = False
    voiced_ms: int = 0
    noise_floor_dbfs: float = -120.0
    speech_rms_dbfs: float = -120.0
    clip_ratio: float = 0.0
    isolated_frames: int = 0
    vad_provider: str = ""
    vad_degraded: str = ""
    last_voice_seq: int = -1
    uplink_missing: int = 0

    # Controlled role template and the server-side safety decision for this
    # turn.  Both are fixed when the utterance is committed.
    stage_id: str = ""
    policy_version: str = ""
    risk_level: str = "S0"
    risk_category: str = ""
    risk_reason: str = ""
    user_text: str = ""

    asr_stream: object = None
    asr_start: asyncio.Task | None = None
    process_task: asyncio.Task | None = None
    tts_task: asyncio.Task | None = None
    llm_task: asyncio.Task | None = None
    reply_stream: object = None
    cancelled: bool = False
    asr_open_started: float = 0.0
    asr_ready_at: float = 0.0

    asr_at: float = 0.0
    asr_drain_at: float = 0.0
    asr_stop_at: float = 0.0
    asr_final_at: float = 0.0
    asr_queue_peak: int = 0
    asr_dropped_bytes: int = 0
    asr_fallback_reason: str = ""
    llm_at: float = 0.0
    answer_at: float = 0.0
    reply_text_at: float = 0.0
    first_frame_at: float = 0.0
    first_content_at: float = 0.0
    tts_request_at: float = 0.0
    tts_first_block_at: float = 0.0
    send_done_at: float = 0.0
    frames_sent: int = 0
    tts_open_started: float = 0.0
    tts_open_done: float = 0.0

    input_gate_closed: bool = False
    asr_fallback_used: bool = False
