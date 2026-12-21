"""Stage A regressions R1-R3: noise, spikes and short words."""
from __future__ import annotations

import math
import random
import struct

from app.core.settings import Settings
from app.services.voice.endpoint_detector import (
    decide_end,
    is_hesitation,
    is_incomplete,
    is_short_word,
)
from app.services.voice.vad import AdaptiveVAD

FRAME_SAMPLES = 320


def tone_frame(amplitude: int = 8000, frequency: float = 440.0, index: int = 0) -> bytes:
    samples = [
        int(amplitude * math.sin(2 * math.pi * frequency * (index + i) / 16000))
        for i in range(FRAME_SAMPLES)
    ]
    return struct.pack(f"<{FRAME_SAMPLES}h", *samples)


def tone_frames(ms: int, amplitude: int = 8000) -> list[bytes]:
    return [
        tone_frame(amplitude=amplitude, index=index * FRAME_SAMPLES)
        for index in range(ms // 20)
    ]


def silence_frames(ms: int) -> list[bytes]:
    return [bytes(FRAME_SAMPLES * 2) for _ in range(ms // 20)]


def white_noise_frames(ms: int, rms: float = 30.0, seed: int = 7) -> list[bytes]:
    rnd = random.Random(seed)
    frames = []
    for _ in range(ms // 20):
        samples = [
            max(-32768, min(32767, int(rnd.gauss(0, rms))))
            for _ in range(FRAME_SAMPLES)
        ]
        frames.append(struct.pack(f"<{FRAME_SAMPLES}h", *samples))
    return frames


def dc_frames(ms: int, value: int = 25) -> list[bytes]:
    return [
        struct.pack(f"<{FRAME_SAMPLES}h", *([value] * FRAME_SAMPLES))
        for _ in range(ms // 20)
    ]


def feed(vad: AdaptiveVAD, frames: list[bytes]):
    events = []
    for frame in frames:
        result = vad.process(frame)
        if result.event:
            events.append(result)
    return events


def test_r1_white_noise_and_dc_offset_never_hit_the_ceiling() -> None:
    """The现场 fan/ADC bias used to produce a 15 s forced cut."""
    vad = AdaptiveVAD(Settings())

    assert feed(vad, white_noise_frames(16_000, rms=30)) == []
    assert not vad.in_speech

    assert feed(vad, dc_frames(16_000, value=25)) == []
    assert not vad.in_speech

    # A real voice after the noise must still be detected quickly.
    events = feed(vad, tone_frames(1000) + silence_frames(600))
    ends = [event for event in events if event.event == "end"]
    assert len(ends) == 1
    assert ends[0].reason == "silence"
    assert ends[0].voiced_ms >= 900
    assert ends[0].forced is False


def test_r1_normal_sentence_ends_well_before_old_ceiling() -> None:
    vad = AdaptiveVAD(Settings())
    events = feed(vad, tone_frames(1000) + silence_frames(600))
    end = next(event for event in events if event.event == "end")
    assert end.silence_ms == 300
    assert end.voiced_ms == 1000
    # 1 s speech + 0.3 s endpoint, nowhere near the 15 s cap.
    assert len(end.utterance or b"") <= 16000 * 2 * 2


def test_tail_timing_with_partial_transcripts() -> None:
    for text, delay, reason in [
        ("你好。", 220, "short_word"),
        ("今天天气怎么样", 300, "silence"),
        ("我想", 760, "silence_slow"),
        ("你好，", 760, "silence_slow"),
    ]:
        vad = AdaptiveVAD(Settings())
        feed(vad, tone_frames(400))
        vad.note_text(text)
        assert feed(vad, silence_frames(delay - 20)) == []
        end = vad.process(bytes(FRAME_SAMPLES * 2))
        assert (end.event, end.silence_ms, end.reason) == ("end", delay, reason)


def test_stale_or_disabled_text_uses_acoustic_endpoint() -> None:
    for text in ("你好", "我想"):
        for assist in (False, True):
            vad = AdaptiveVAD(Settings(vad_text_assist=assist))
            feed(vad, tone_frames(400))
            vad.note_text(text)
            if assist:
                feed(vad, tone_frames(320))
            end, = feed(vad, silence_frames(300))
            assert (end.reason, end.silence_ms) == ("silence", 300)


def test_isolated_loud_click_does_not_restart_tail() -> None:
    vad = AdaptiveVAD(Settings())
    feed(vad, tone_frames(400))
    end, = feed(vad, silence_frames(180) + tone_frames(20) + silence_frames(100))
    assert (end.voiced_ms, end.silence_ms) == (400, 300)


def test_resume_at_boundary_keeps_both_frames_even_with_late_partial() -> None:
    vad = AdaptiveVAD(Settings())
    feed(vad, tone_frames(400) + silence_frames(280))
    vad.note_text("你好")
    assert feed(vad, tone_frames(40)) == []
    vad.note_text("你好小艾")
    end, = feed(vad, silence_frames(300))
    assert (end.voiced_ms, end.silence_ms) == (440, 300)


def test_forced_cut_is_marked_and_keeps_the_voiced_tail() -> None:
    vad = AdaptiveVAD(
        Settings(
            vad_max_speech_ms=1000,
            vad_end_ms=3000,
            vad_slow_end_ms=3000,
        )
    )
    events = feed(vad, tone_frames(1600))
    ends = [event for event in events if event.event == "end"]
    assert len(ends) == 1
    assert ends[0].forced is True
    assert ends[0].reason == "max_duration"
    assert ends[0].voiced_ms >= 900


def test_interrupted_uplink_can_end_without_a_silence_window() -> None:
    vad = AdaptiveVAD(Settings())
    for frame in tone_frames(500):
        vad.process(frame)
    assert vad.in_speech
    result = vad.force_end("interrupted")
    assert result.event == "end"
    assert result.reason == "interrupted"
    assert result.utterance
    assert not vad.in_speech


def test_steady_level_is_rejected_before_the_ceiling() -> None:
    vad = AdaptiveVAD(Settings(vad_stationary_reject_ms=1000))
    events = feed(vad, tone_frames(2500))
    rejects = [event for event in events if event.event == "reject"]
    assert rejects
    assert rejects[0].reason == "noise_rejected"
    assert not vad.in_speech


def test_r2_isolated_spikes_do_not_hold_the_detector_open() -> None:
    vad = AdaptiveVAD(Settings())
    # Let the noise floor calibrate on low-level room noise first.
    assert feed(vad, white_noise_frames(2000, rms=20, seed=11)) == []

    spikes: list[bytes] = []
    for _ in range(40):  # 16 s, which used to hit VAD_MAX_SPEECH_MS
        spikes.extend(silence_frames(400))
        spikes.extend(tone_frames(20))
    spikes.extend(silence_frames(1000))

    assert feed(vad, spikes) == []
    assert not vad.in_speech


def test_r3_short_words_use_effective_voiced_ms() -> None:
    vad = AdaptiveVAD(Settings())
    events = feed(vad, tone_frames(120) + silence_frames(1000))
    assert not [event for event in events if event.event == "end"]
    rejects = [event for event in events if event.event == "reject"]
    assert rejects and rejects[0].reason == "noise_rejected"
    assert rejects[0].voiced_ms == 120

    vad = AdaptiveVAD(Settings())
    events = feed(vad, tone_frames(180) + silence_frames(1000))
    ends = [event for event in events if event.event == "end"]
    assert len(ends) == 1
    assert ends[0].voiced_ms == 180


def test_r3_three_short_segments_merge_into_one_utterance() -> None:
    vad = AdaptiveVAD(Settings())
    frames = (
        tone_frames(160)
        + silence_frames(20)
        + tone_frames(160)
        + silence_frames(20)
        + tone_frames(160)
        + silence_frames(1000)
    )
    events = feed(vad, frames)
    ends = [event for event in events if event.event == "end"]
    assert len(ends) == 1
    assert ends[0].voiced_ms == 480


def test_r3_min_speech_ms_is_not_interpreted_as_frames() -> None:
    # 1000 ms must reject a 200 ms tone; the old code compared frames/1000.
    vad = AdaptiveVAD(Settings(vad_min_speech_ms=1000))
    events = feed(vad, tone_frames(200) + silence_frames(1200))
    assert not [event for event in events if event.event == "end"]
    assert any(event.event == "reject" for event in events)


def test_cold_start_weak_onset_waits_for_calibration_then_recalls() -> None:
    """A quiet first word right after "请说" is the cold-start risk case."""
    vad = AdaptiveVAD(Settings())
    weak = tone_frames(200, amplitude=300)  # about -43.8 dBFS
    events = feed(vad, weak)
    assert not [event for event in events if event.event in {"start", "end"}]

    # After 400 ms of room noise the floor estimate is usable and the same
    # weak word is caught with the 300 ms pre-roll intact.
    feed(vad, silence_frames(400))
    events = feed(vad, tone_frames(200, amplitude=300) + silence_frames(400))
    starts = [event for event in events if event.event == "start"]
    ends = [event for event in events if event.event == "end"]
    assert len(starts) == 1
    # Onset lands inside the first 100-120 ms of the weak word; the 300 ms
    # pre-roll then restores the rest of the word into the submitted buffer.
    assert 60 <= starts[0].voiced_ms <= 200
    assert ends and ends[0].voiced_ms >= 160
    assert ends[0].utterance and len(ends[0].utterance) >= 160 * 32


def test_short_word_sentence_end_reason_and_incomplete_priority() -> None:
    settings = Settings()
    common = dict(
        voiced_ms=300,
        min_speech_ms=settings.vad_min_speech_ms,
        short_end_ms=settings.vad_short_end_ms,
        end_ms=settings.vad_end_ms,
        slow_end_ms=settings.vad_slow_end_ms,
        text_assist=True,
    )
    short = decide_end(silence_ms=220, text="好", sentence_end=False, **common)
    assert (short.should_end, short.reason) == (True, "short_word")
    ended = decide_end(silence_ms=220, text="好", sentence_end=True, **common)
    assert (ended.should_end, ended.reason) == (True, "asr_sentence_end")
    # An unfinished clause is protected even when ASR also reports a
    # sentence end: "你好，" must not be cut at the short-word threshold.
    protected = decide_end(silence_ms=220, text="你好，", sentence_end=True, **common)
    assert not protected.should_end
    assert decide_end(silence_ms=760, text="你好，", sentence_end=True, **common).reason == "silence_slow"


def test_short_word_and_incomplete_pause_rules() -> None:
    settings = Settings()
    short = decide_end(
        silence_ms=300,
        voiced_ms=300,
        text="你好",
        sentence_end=False,
        min_speech_ms=settings.vad_min_speech_ms,
        short_end_ms=settings.vad_short_end_ms,
        end_ms=settings.vad_end_ms,
        slow_end_ms=settings.vad_slow_end_ms,
        text_assist=True,
    )
    assert short.should_end and short.reason == "short_word"

    incomplete = decide_end(
        silence_ms=400,
        voiced_ms=500,
        text="我想",
        sentence_end=False,
        min_speech_ms=settings.vad_min_speech_ms,
        short_end_ms=settings.vad_short_end_ms,
        end_ms=settings.vad_end_ms,
        slow_end_ms=settings.vad_slow_end_ms,
        text_assist=True,
    )
    assert not incomplete.should_end

    timeout = decide_end(
        silence_ms=760,
        voiced_ms=500,
        text="我想",
        sentence_end=False,
        min_speech_ms=settings.vad_min_speech_ms,
        short_end_ms=settings.vad_short_end_ms,
        end_ms=settings.vad_end_ms,
        slow_end_ms=settings.vad_slow_end_ms,
        text_assist=True,
    )
    assert timeout.should_end and timeout.reason == "silence_slow"

    normal = decide_end(
        silence_ms=400,
        voiced_ms=500,
        text="今天西安天气怎么样",
        sentence_end=False,
        min_speech_ms=settings.vad_min_speech_ms,
        short_end_ms=settings.vad_short_end_ms,
        end_ms=settings.vad_end_ms,
        slow_end_ms=settings.vad_slow_end_ms,
        text_assist=True,
    )
    assert normal.should_end and normal.reason == "silence"


def test_transcript_helpers() -> None:
    assert is_short_word("你好。")
    assert is_short_word("好")
    assert is_hesitation("啊")
    assert is_hesitation("嗯")
    assert is_hesitation("呃")
    assert is_hesitation("不")
    assert not is_short_word("啊")
    assert not is_short_word("我")
    assert is_incomplete("我想……")
    assert is_incomplete("然后")
    assert is_incomplete("我")
    assert is_incomplete("如果明天")
    assert is_incomplete("帮我把音量调到")
    assert is_incomplete("帮我把音量调到三十")
    assert not is_incomplete("今天西安天气怎么样")
    assert not is_incomplete("这个送给你。")
    assert not is_incomplete("我喜欢你。")
    assert not is_incomplete("你能帮我吗？")
    assert not is_incomplete("如果明天下雨怎么办？")


def test_p1_endpoint_classification_and_timing() -> None:
    settings = Settings()
    common = dict(
        voiced_ms=600,
        min_speech_ms=settings.vad_min_speech_ms,
        short_end_ms=settings.vad_short_end_ms,
        end_ms=settings.vad_end_ms,
        slow_end_ms=settings.vad_slow_end_ms,
        text_assist=True,
    )
    # Short confirmations stay at 220 ms.
    assert decide_end(silence_ms=220, text="好", sentence_end=False, **common).should_end
    # Hesitation / negation prefix waits past 220 ms and ends at 520 ms.
    for word in ("嗯", "呃", "不"):
        assert not decide_end(silence_ms=220, text=word, sentence_end=False, **common).should_end
        assert not decide_end(silence_ms=300, text=word, sentence_end=False, **common).should_end
        dec = decide_end(silence_ms=520, text=word, sentence_end=False, **common)
        assert dec.should_end and dec.reason == "hesitation"
    # Complete sentences ending in single-char pronouns use normal 300 ms.
    for sentence in ("这个送给你。", "我喜欢你。", "你能帮我吗？"):
        dec = decide_end(silence_ms=300, text=sentence, sentence_end=False, **common)
        assert dec.should_end and dec.reason == "silence"
    # Unclosed conditionals, missing parameters and missing units wait to 760 ms.
    for incomplete in ("如果明天", "帮我把音量调到", "帮我把音量调到三十", "我想", "嗯，"):
        assert not decide_end(silence_ms=300, text=incomplete, sentence_end=False, **common).should_end
        dec = decide_end(silence_ms=760, text=incomplete, sentence_end=False, **common)
        assert dec.should_end and dec.reason == "silence_slow"


def test_p1_note_text_dedup_by_normalized_text() -> None:
    vad = AdaptiveVAD(Settings())
    feed(vad, tone_frames(400))
    vad.note_text("好")
    # Speak 240 ms more; repeated identical callback must NOT refresh anchor.
    feed(vad, tone_frames(240))
    vad.note_text("好")
    feed(vad, tone_frames(80))  # total 320 ms since first "好"
    end, = feed(vad, silence_frames(300))
    assert (end.reason, end.silence_ms) == ("silence", 300)

    # Genuine normalized text change ("好" -> "好……好", "不" -> "不，不对") refreshes.
    vad = AdaptiveVAD(Settings())
    feed(vad, tone_frames(400))
    vad.note_text("好")
    feed(vad, tone_frames(240))
    vad.note_text("好……好")
    assert vad._text_norm == "好好"
    assert vad._text_voiced_frames == vad._voiced_frames

    vad.note_text("不")
    feed(vad, tone_frames(100))
    vad.note_text("不，不对")
    assert vad._text_norm == "不不对"
    assert vad._text_voiced_frames == vad._voiced_frames


def test_p1_cold_start_weak_pure_tone_starts_and_ends() -> None:
    """Section 2.2 repro: 440 Hz tone amp 400 (200 ms) + 900 ms silence from cold start."""
    vad = AdaptiveVAD(Settings())
    events = feed(vad, tone_frames(200, amplitude=400) + silence_frames(900))
    starts = [event for event in events if event.event == "start"]
    ends = [event for event in events if event.event == "end"]
    assert len(starts) == 1
    assert len(ends) == 1
    assert ends[0].voiced_ms >= 160


def test_p1_noise_candidate_does_not_extend_session_or_send_activity() -> None:
    import asyncio
    import json
    from app.services.pipeline import AgentPipeline, ConnectionSession

    class Socket:
        def __init__(self) -> None:
            self.events: list[dict] = []

        async def send_text(self, body: str) -> None:
            self.events.append(json.loads(body))

        async def send_bytes(self, _data: bytes) -> None:
            return None

    async def run() -> None:
        settings = Settings(voice_trace=False, nls_asr_streaming=False, send_greeting=False)
        session = ConnectionSession(Socket(), AgentPipeline(settings, None, None, None))
        session._last_activity = 10.0
        frames = silence_frames(400) + tone_frames(120) + silence_frames(300)
        from app.core.protocol import pack_frame

        for seq, frame in enumerate(frames):
            await session.on_audio(pack_frame(frame, seq))
        assert session._last_activity == 10.0
        assert session._pending_turn == 0
        assert not any(ev.get("type") == "agent.activity" for ev in session.websocket.events)
        await session.cancel_tasks()

    asyncio.run(run())


def test_p1_webrtc_called_at_most_once_per_frame() -> None:
    calls = 0

    class CountingWebRTC:
        def is_speech(self, _frame: bytes, _rate: int) -> bool:
            nonlocal calls
            calls += 1
            return False

    vad = AdaptiveVAD(Settings())
    vad._webrtc = CountingWebRTC()
    frames = silence_frames(400) + white_noise_frames(200, rms=30)
    for frame in frames:
        calls = 0
        vad.process(frame)
        assert calls == 1


def test_review_cold_start_noise_does_not_submit_and_weak_voice_keeps_tail():
    # Keep this review deterministic even if the optional WebRTC dependency is installed.
    for rms in (30, 90, 120, 180, 220, 300):
        for seed in range(10):
            vad = AdaptiveVAD(Settings())
            vad._webrtc = None
            events = feed(vad, white_noise_frames(600, rms=rms, seed=seed) + silence_frames(600))
            assert not any(event.event == "end" for event in events), (rms, seed, events)
    for duration in (160, 200):
        vad = AdaptiveVAD(Settings())
        vad._webrtc = None
        for i, audio in enumerate(tone_frames(duration, amplitude=400) + silence_frames(600)):
            event = vad.process(audio, sequence=i)
            if event.event == "end":
                assert event.voiced_ms == duration
                assert event.silence_ms == 300
                assert (i - event.last_voice_seq) * 20 == 300
                break
        else:
            raise AssertionError("weak cold-start response was lost")


def test_review_chinese_structures_and_percentage_endpoints():
    for text in ("帮我把", "我想把", "请给", "我和", "如果明天下雨了", "如果明天的话"):
        assert is_incomplete(text), text
    for text in ("我喜欢你", "这是扫把", "这是棉被", "如果明天下雨就带伞",
                 "帮我把音量调到百分之三十", "帮我把音量调到30%"):
        assert not is_incomplete(text), text
