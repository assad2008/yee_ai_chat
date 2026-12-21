from __future__ import annotations

import asyncio

import pytest

from app.services.tts import AlibabaTTS, TTSError, _split_text, _text_failure


def test_split_drops_chunks_with_no_speakable_text() -> None:
    # NLS rejects these with 41020001 "Please ensure input text is valid."
    assert _split_text("“……”") == []
    assert _split_text("“。”") == []
    assert _split_text("……") == []
    assert _split_text("😊") == []
    assert _split_text("   ") == []
    assert _split_text("") == []


def test_split_keeps_quotes_around_real_text() -> None:
    assert _split_text("他说“今天天气不错”，我们就出发了。") == [
        "他说“今天天气不错”，我们就出发了。"
    ]
    assert _split_text("“好”") == ["“好”"]


def test_split_removes_ssml_tags_only() -> None:
    assert _split_text("<speak>你好呀，今天天气不错。</speak>") == [
        "你好呀，今天天气不错。"
    ]
    assert _split_text('<emotion mood="happy">今天很开心。</emotion>') == [
        "今天很开心。"
    ]
    # Not a tag: maths and Chinese angle brackets stay untouched.
    assert _split_text("x<5 时就要停下。") == ["x<5 时就要停下。"]
    assert _split_text("<小艾>今天天气不错。") == ["<小艾>今天天气不错。"]


def test_text_failure_matches_only_text_causes() -> None:
    assert _text_failure(
        TTSError(
            "TTS failed: status=41020001 "
            "TTS:TtsClientError:Please ensure input text is valid."
        )
    )
    assert _text_failure(
        TTSError(
            "TTS failed: status=41020001 "
            "TTS:TtsClientError:SSML text is not supported at the moment!"
        )
    )
    # A bad voice or a server-side error must not be swallowed.
    assert not _text_failure(
        TTSError(
            "TTS failed: status=41020001 "
            "TTS:TtsClientError:[tts]Engine return error code: 418"
        )
    )
    assert not _text_failure(TTSError("TTS failed: status=51020001 TtsServerError"))


class _FakeREST(AlibabaTTS):
    def __init__(self, bad: str) -> None:
        self.bad = bad
        self.seen: list[str] = []

    async def _stream_chunk(self, text, **_kwargs):
        self.seen.append(text)
        if self.bad in text:
            raise TTSError(
                "TTS failed: status=41020001 "
                "TTS:TtsClientError:Please ensure input text is valid."
            )
        yield b"\x00\x00"


def _two_chunks() -> str:
    return "第一段" + "啊" * 45 + "。" + "第二段" + "啊" * 45 + "。"


def test_invalid_chunk_is_skipped_but_the_rest_still_plays() -> None:
    tts = _FakeREST("第一段")

    async def collect() -> bytes:
        return b"".join([part async for part in tts.stream(_two_chunks())])

    audio = asyncio.run(collect())
    assert len(tts.seen) == 2
    assert audio == b"\x00\x00"


def test_unsupported_voice_still_fails_the_turn() -> None:
    class BadVoice(_FakeREST):
        async def _stream_chunk(self, text, **_kwargs):
            self.seen.append(text)
            raise TTSError(
                "TTS failed: status=41020001 "
                "TTS:TtsClientError:[tts]Engine return error code: 418"
            )
            yield b""  # pragma: no cover

    tts = BadVoice("第一段")

    async def collect() -> bytes:
        return b"".join([part async for part in tts.stream(_two_chunks())])

    with pytest.raises(TTSError):
        asyncio.run(collect())


def test_unspeakable_reply_never_reaches_the_provider() -> None:
    tts = _FakeREST("unused")

    async def collect() -> bytes:
        return b"".join([part async for part in tts.stream("“……”")])

    assert asyncio.run(collect()) == b""
    assert tts.seen == []


def test_sentence_splitter_merges_openers_and_protects_chunk_split_numbers() -> None:
    from app.services.voice.reply_stream import SentenceSplitter

    # Section 2.2 repro: opener "好，" merges with the following sentence.
    s = SentenceSplitter()
    assert s.feed("好，明天我们去公园吧。") == ["好，明天我们去公园吧。"]
    assert s.flush() is None

    # Section 2.2 repro: digit followed by :, , or . at chunk end waits.
    s = SentenceSplitter()
    assert s.feed("现在是8:") == []
    assert s.feed("30。") == ["现在是8:30。"]

    s = SentenceSplitter()
    assert s.feed("一共有1,") == []
    assert s.feed("200人。") == ["一共有1,200人。"]

    # Character-by-character replay of numbers and percentages.
    for sample in ("现在是8:30。", "一共有1,200人。", "3.5米。", "今天30%。"):
        s = SentenceSplitter()
        out: list[str] = []
        for ch in sample:
            out.extend(s.feed(ch))
        tail = s.flush()
        if tail:
            out.append(tail)
        assert out == [sample]

    # Single opener at end of reply flushes cleanly once.
    s = SentenceSplitter()
    assert s.feed("好，") == []
    assert s.flush() == "好，"

    # Fullwidth Chinese comma after a digit is a real clause break, not a numeric link.
    s = SentenceSplitter()
    assert s.feed("今天白天的温度是 3.14，") == ["今天白天的温度是 3.14，"]


def test_streaming_reply_audit_covers_full_long_segment() -> None:
    from app.core.settings import Settings
    from app.services.voice.reply_stream import StreamingReply
    from app.services.voice.turn_manager import TurnState

    seen: list[str] = []

    def audit(chunk: str) -> tuple[bool, str]:
        seen.append(chunk)
        return ("禁词" not in chunk), "已拦截"

    reply = StreamingReply(None, TurnState(id=1), Settings(), None, audit=audit)
    # Place the forbidden word at the very start of a >100 char clause; the old
    # [-80:] audit window missed it completely.
    long_clause = "禁词" + "今天天气真不错" * 16 + "。"
    reply._enqueue(long_clause)
    assert reply.refused is True
    assert any("禁词" in chunk for chunk in seen)
    assert reply.released_text == "已拦截"


def test_review_numeric_tokens_at_every_hard_cut_position():
    from app.services.voice.reply_stream import SentenceSplitter

    # Force all parts of the numeric token to meet the 60-character cut.
    for token in ("8:30", "8：30", "1,200人", "3.5米", "3.5厘米", "30%",
                  "−2~6摄氏度", "15到20", "-2 到 6 摄氏度", "3.5 米"):
        for pad in range(50, 65):
            sample = "今" * pad + token + "。"
            s = SentenceSplitter()
            clauses = []
            for ch in sample:
                clauses.extend(s.feed(ch))
            tail = s.flush()
            if tail:
                clauses.append(tail)
            assert any(token in clause for clause in clauses), (token, pad, clauses)
            assert "".join(clauses) == sample


def test_review_fragmented_closing_punctuation():
    from app.services.voice.reply_stream import SentenceSplitter

    s = SentenceSplitter()
    assert s.feed("她说：“你好吗？") == []
    assert s.feed("”") == ["她说：“你好吗？”"]
    assert s.feed("！") == []
    assert s.flush() is None


def test_review_audit_refusal_stops_same_model_delta():
    from app.agent.safety import audit_reply
    from app.core.settings import Settings
    from app.services.voice.reply_stream import StreamingReply
    from app.services.voice.turn_manager import TurnState

    def audit(text):
        verdict = audit_reply(text, user_text="给我讲个故事")
        return verdict.ok, verdict.replacement

    for pieces in (("我已经通知了老师。接下来请继续。",),
                   ("我已经通知了老师。", "接下来请继续。")):
        reply = StreamingReply(None, TurnState(id=1), Settings(), None, audit=audit)
        for piece in pieces:
            reply.on_delta(piece)
        assert reply.refused
        assert reply.released_text == audit("我已经通知了老师。")[1]
        assert reply._tts_queue.qsize() == 1
        assert reply._text_queue.qsize() == 1


def test_review_prefetch_complete_short_sentence():
    from app.core.settings import Settings
    from app.services.voice_stream import VoiceStream

    class TTS:
        async def stream(self, text, **_kwargs):
            yield bytes(640)

    async def run():
        voice = VoiceStream(TTS(), Settings())
        voice.prefetch("好，")
        assert voice.prefix == ""
        voice.prefetch("可以。")
        assert voice.prefix == "可以。"
        frames = [frame async for frame in voice.frames("可以。")]
        assert len(frames) == 1
        await voice.close()

    asyncio.run(run())
