"""Per-turn state for the voice pipeline.

A connection may still be cleaning up an old TTS/ASR socket when the next
utterance arrives.  Keeping the mutable state on a turn object means old
callbacks can only release their own handles and cannot reset the new turn's
timers, gate or history.

本模块定义单个语音回合的可变状态：上一轮还在清理 TTS/ASR 连接时，旧回调
只能操作自己的回合对象，不会重置新回合的计时器、输入门控或历史。
"""
from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field


@dataclass(slots=True)
class TurnState:
    """单个语音回合的可变状态。

    时间戳统一用 time.monotonic()，便于计算各阶段耗时；任务句柄与取消标记
    用来隔离仍在收尾的旧回合。
    """

    id: int
    created_at: float = field(default_factory=time.monotonic)
    committed_at: float = 0.0
    speech_started_at: float = 0.0
    uplink_at: float = 0.0

    # VAD 收尾产出的音频与端点统计。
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
    uplink_bad_frames: int = 0
    uplink_bad_crc: int = 0
    uplink_ts_bad: int = 0
    playback_report_at: float = 0.0
    stall_ms: int = 0

    # Controlled role template and the server-side safety decision for this
    # turn.  Both are fixed when the utterance is committed.
    # 受控角色模板与服务端安全判定在语音提交时固定下来。
    stage_id: str = ""
    policy_version: str = ""
    risk_level: str = "S0"
    risk_category: str = ""
    risk_reason: str = ""
    user_text: str = ""

    # 本回合的 ASR/TTS/LLM 任务句柄与取消标记。
    asr_stream: object = None
    asr_start: asyncio.Task | None = None
    process_task: asyncio.Task | None = None
    tts_task: asyncio.Task | None = None
    llm_task: asyncio.Task | None = None
    reply_stream: object = None
    cancelled: bool = False
    asr_open_started: float = 0.0
    asr_ready_at: float = 0.0

    # 各阶段耗时打点，统一使用 monotonic 秒。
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

    # 输入门控与服务降级标记。
    input_gate_closed: bool = False
    asr_fallback_used: bool = False

    # One turn has exactly one terminal owner. ``terminal_sent`` makes the
    # normal result, a downgraded result and an internal failure idempotent;
    # ``cancelled`` stays reserved for an explicit user/barge-in cancel.
    terminal_sent: bool = False
    outcome: str = ""
    # Early-playback decision for diagnostics: whether tools were offered and
    # why the clause path was skipped.
    tools_offered: int = 0
    tools_called: int = 0
    early_path: str = ""
    early_blocked: str = ""
    # Per-turn ownership, budgets, routing and deferred commit state.
    owner_key: str = ""
    deadline_at: float = 0.0
    tool_deadline_at: float = 0.0
    route_kind: str = ""
    route_reason: str = ""
    context_source: str = ""
    finish_reason: str = ""
    truncated: bool = False
    history_committed: bool = False
    pending_user_text: str = ""
    pending_assistant_text: str = ""
    pending_reasoning: str = ""
    pending_quiz_commit: tuple | None = None
    pending_activity_commit: tuple | None = None
    pending_context_updates: dict | None = None
    # Phase-three effects staged with a checked reply.  They become durable
    # only after the activity/quiz state commit succeeds and the reply passes
    # the normal audit path.
    pending_practice: list[dict] = field(default_factory=list)
    profile_id: int | None = None
    commit_conflict: bool = False
    conflict_tool: str = ""
    tool_task: asyncio.Task | None = None
    # 一轮可能并发执行多项只读查询；父回合持有全部子任务，供取消时统一回收。
    tool_tasks: set[asyncio.Task] = field(default_factory=set)
    # 不透明逻辑调用编号只在回合内递增，不携带工具参数或用户原文。
    tool_call_seq: int = 0
    tool_cache: dict = field(default_factory=dict)
    tool_inflight: dict = field(default_factory=dict)
    query_started_at: float = 0.0
    query_elapsed_ms: int = 0
    query_dedup_hits: int = 0
    query_incomplete: list[str] = field(default_factory=list)
    plan_needs: list[dict] = field(default_factory=list)
    quiz_mutated: bool = False
    quiz_mutation_key: str = ""
    quiz_mutation_result: str = ""
    activity_mutated: bool = False
    activity_mutation_key: str = ""
    activity_mutation_result: str = ""
    activity_started: str = ""
    dialogue_advice: bool = False
    last_tool_name: str = ""
    last_tool_status: str = ""
    tool_ms: int = 0
    dedup_hits: int = 0
    # Logical tool calls and device command counts for Phase 2 diagnostics.
    tool_calls: list[dict] = field(default_factory=list)
    device_commands_sent: int = 0
    device_ack_status: str = ""
    # Per-turn playback/downlink accounting.
    frames_failed: bool = False
    error_kind: str = ""
    credit_wait_ms: int = 0
    write_wait_ms: int = 0  # worst single WebSocket write, not the sum
