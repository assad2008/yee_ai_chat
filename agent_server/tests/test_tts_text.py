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
