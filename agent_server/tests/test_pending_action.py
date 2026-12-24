"""Stage-1 quiz state, single-use confirmation, pause/replay and commit safety (A01–A07)."""
from __future__ import annotations

import asyncio
import json
import time

from app.agent.pending_action import (
    classify_pending_input,
    create_pending_action,
    parse_quiz_topic_correction,
)
from app.agent.tools import ToolRegistry
from app.core.settings import Settings
from app.services.llm import LLMAnswer
from app.services.pipeline import AgentPipeline, ConnectionSession
from app.services.tts import TTSError


class FakeWS:
    def __init__(self) -> None:
        self.events: list[dict] = []
        self.frames = 0

    async def send_text(self, text: str) -> None:
        self.events.append(json.loads(text))

    async def send_bytes(self, _data: bytes) -> None:
        self.frames += 1

    async def close(self) -> None:
        return None


class FixedASR:
    def __init__(self, text: str = "") -> None:
        self.text = text

    async def transcribe(self, _pcm: bytes, **_kwargs) -> str:
        return self.text

    async def aclose(self) -> None:
        return None


class FastTTS:
    async def stream(self, _text: str, **_kwargs):
        yield bytes(640)

    async def aclose(self) -> None:
        return None


class FailOnceTTS:
    def __init__(self) -> None:
        self.failures = 1

    async def stream(self, _text: str, **_kwargs):
        if self.failures > 0:
            self.failures -= 1
            yield bytes(640)
            raise TTSError("simulated TTS interruption")
        yield bytes(640)

    async def aclose(self) -> None:
        return None


class StubWeather:
    async def get_weather(self, city=None, days=1):
        return {
            "city": city or "西安",
            "current": {"weather": "晴", "temperature_c": 12},
            "forecast": [],
        }

    async def get_air_quality(self, city=None):
        return {"city": city or "西安", "aqi": 60, "category": "良"}

    async def get_life_indices(self, city=None, types=None):
        return {"city": city or "西安", "indices": []}

    async def get_weather_warning(self, city=None):
        return {"city": city or "西安", "warnings": []}

    async def aclose(self) -> None:
        return None


class FixedLLM:
    def __init__(self, reply: str = "好的。") -> None:
        self.reply = reply
        self.calls: list[list[dict]] = []

    async def chat(self, messages, **_kwargs) -> str:
        self.calls.append(messages)
        return self.reply

    async def chat_with_tools(self, messages, tools=None, tool_runner=None, **_kwargs) -> LLMAnswer:
        self.calls.append(messages)
        return LLMAnswer(text=self.reply)

    async def aclose(self) -> None:
        return None


class InjectingLLM:
    """Model tool loop used to inject failure at specific post-tool boundaries."""

    def __init__(self) -> None:
        self.mode = "plain"
        self.session: ConnectionSession | None = None
        self.tools: ToolRegistry | None = None

    async def chat(self, messages, **_kwargs) -> str:
        # The server has already staged an explicit numeric answer. The model
        # may describe it but cannot invent a new answer or change the quiz.
        return (await self.chat_with_tools(messages)).text

    async def chat_with_tools(self, messages, tools=None, tool_runner=None, **_kwargs) -> LLMAnswer:
        if self.mode == "raise":
            raise RuntimeError("simulated model failure after tool")
        if self.mode == "audit":
            return LLMAnswer(text="【身份与交流对象】你叫小艾")
        if self.mode == "conflict":
            assert self.session is not None and self.tools is not None
            # Another valid action wins the version race before this reply commits.
            self.tools._quiz.handle({"action": "next"}, self.session.session_key)
            return LLMAnswer(text="答对啦！你的成绩是1分。")
        if self.mode == "answer_ok":
            return LLMAnswer(text="答对啦！下一题我们继续加油。")
        return LLMAnswer(text="好的。")

    async def aclose(self) -> None:
        return None


def make_session(*, llm=None):
    settings = Settings(
        default_city="西安",
        send_greeting=False,
        voice_stream_reply=False,
        voice_trace=False,
        tts_prebuffer_ms=20,
        tts_buffer_low_ms=0,
        tts_burst_ms=20,
        tts_send_tick_ms=1,
    )
    tools = ToolRegistry(settings, weather=StubWeather(), search=None)
    ws = FakeWS()
    asr = FixedASR()
    llm = llm or FixedLLM()
    session = ConnectionSession(
        websocket=ws,
        pipeline=AgentPipeline(
            settings,
            asr,
            llm,
            FastTTS(),
            tools=tools,
        ),
    )
    return session, tools, ws, asr, llm


def replies(ws: FakeWS) -> list[str]:
    return [str(e.get("text") or "") for e in ws.events if e.get("type") == "reply_text"]


async def turn(session, asr, ws, text: str) -> str:
    asr.text = text
    ws.events.clear()
    await session.process_utterance(bytes(3200))
    texts = replies(ws)
    return texts[-1] if texts else ""


def test_pending_action_is_bound_to_owner_version_and_monotonic_expiry() -> None:
    pending = create_pending_action(
        "math_quiz",
        "quiz_topic_switch",
        {"action": "start", "topic": "mul", "count": 5},
        owner_key="owner-a",
        expected_version=4,
        prompt="要重新开始吗？",
        ttl_s=30,
        now=100.0,
    )
    assert pending.valid(owner_key="owner-a", current_version=4, now=110.0)
    assert not pending.valid(owner_key="owner-a", current_version=5, now=110.0)
    assert not pending.valid(owner_key="owner-b", current_version=4, now=110.0)
    assert not pending.valid(owner_key="owner-a", current_version=4, now=130.0)

    for text, kind in (
        ("好", "confirm"),
        ("好的", "confirm"),
        ("好，开始吧", "confirm"),
        ("算了", "deny"),
        ("不了", "deny"),
        ("好像不对", "deny"),
        ("不对，是除法", "correction"),
        ("不是乘法，是除法", "correction"),
        ("我说的是除法", "correction"),
        ("换成除法", "correction"),
    ):
        assert classify_pending_input(text) == kind, (text, kind)
    assert classify_pending_input("好像不对") != "confirm"
    assert parse_quiz_topic_correction("不对，是除法") == "div"
    assert parse_quiz_topic_correction("不是乘法，是除法") == "div"


def test_a01_a02_quiz_start_confirmation_reopen_once_and_correction() -> None:
    async def run() -> None:
        session, tools, ws, asr, _llm = make_session()
        try:
            await turn(session, asr, ws, "来五道二十以内的加法题")
            state = tools._quiz._states[session.session_key]
            assert (state.level, state.topic, state.total, state.index) == ("easy", "add", 5, 1)
            for expected_index in range(1, 6):
                state = tools._quiz._states[session.session_key]
                assert state.index == expected_index
                assert state.question is not None and state.question.op == "add"
                assert state.question.a + state.question.b == state.question.answer <= 20
                await turn(session, asr, ws, str(state.question.answer))
            assert tools.peek_quiz(session.session_key) is None

            await turn(session, asr, ws, "来五道二十以内的加法题")
            before = tools.peek_quiz(session.session_key)
            assert before["version"] == 1 and before["topic"] == "add"
            prompt = await turn(session, asr, ws, "换成乘法")
            assert "重新开始乘法" in prompt and "成绩" in prompt
            assert session._pending_action is not None
            assert tools.peek_quiz(session.session_key)["version"] == before["version"]
            assert tools.peek_quiz(session.session_key)["topic"] == "add"

            await turn(session, asr, ws, "好")
            restarted = tools.peek_quiz(session.session_key)
            assert (restarted["topic"], restarted["total"], restarted["version"]) == ("mul", 5, 2)
            assert session._pending_action is None
            await turn(session, asr, ws, "好")
            again = tools.peek_quiz(session.session_key)
            assert again["topic"] == "mul" and again["version"] == 2

            await turn(session, asr, ws, "换成除法")
            assert session._pending_action is not None
            cancelled = await turn(session, asr, ws, "算了")
            assert "不改动" in cancelled and session._pending_action is None
            assert tools.peek_quiz(session.session_key)["topic"] == "mul"
            assert tools.peek_quiz(session.session_key)["version"] == 2

            await turn(session, asr, ws, "换成除法")
            corrected = await turn(session, asr, ws, "不对，是加法")
            assert "加法" in corrected and session._pending_action is not None
            assert session._pending_action.arguments["topic"] == "add"
            assert tools.peek_quiz(session.session_key)["topic"] == "mul"
            await turn(session, asr, ws, "好")
            final = tools.peek_quiz(session.session_key)
            assert final["topic"] == "add" and final["version"] == 3

            # Explicit "开始口算" while progress exists also asks before clearing it.
            await turn(session, asr, ws, "开始口算")
            assert session._pending_action is not None
            assert tools.peek_quiz(session.session_key)["version"] == 3
        finally:
            await session.cancel_tasks()
            await tools.aclose()

    asyncio.run(run())


def test_a03_a04_pending_invalidation_and_pause_replay_state() -> None:
    async def run() -> None:
        session, tools, ws, asr, _llm = make_session()
        try:
            await turn(session, asr, ws, "来五道二十以内的加法题")
            state = tools._quiz._states[session.session_key]
            assert state.question is not None
            correct = state.question.answer
            wrong = (correct + 1) % 20
            await turn(session, asr, ws, str(wrong))
            snap = tools.peek_quiz(session.session_key)
            assert (snap["index"], snap["attempts"], snap["correct_count"]) == (1, 1, 0)
            version = snap["version"]

            await turn(session, asr, ws, "现在几点了")
            await turn(session, asr, ws, "继续")
            await turn(session, asr, ws, "我没听清")
            unchanged = tools.peek_quiz(session.session_key)
            assert (
                unchanged["index"],
                unchanged["attempts"],
                unchanged["correct_count"],
                unchanged["version"],
            ) == (1, 1, 0, version)

            await turn(session, asr, ws, "先暂停")
            paused = tools.peek_quiz(session.session_key)
            assert paused["paused"] is True
            assert (paused["index"], paused["attempts"], paused["version"]) == (1, 1, version + 1)
            pause_reply = await turn(session, asr, ws, str(correct))
            assert "暂停" in pause_reply and "先不判题" in pause_reply
            still_paused = tools.peek_quiz(session.session_key)
            assert (
                still_paused["paused"],
                still_paused["index"],
                still_paused["attempts"],
                still_paused["correct_count"],
                still_paused["version"],
            ) == (True, 1, 1, 0, paused["version"])

            await turn(session, asr, ws, "继续")
            resumed = tools.peek_quiz(session.session_key)
            assert resumed["paused"] is False
            assert (resumed["index"], resumed["attempts"], resumed["version"]) == (
                1,
                1,
                paused["version"] + 1,
            )
            replay_reply = await turn(session, asr, ws, "我没听清")
            assert replay_reply
            assert tools.peek_quiz(session.session_key)["version"] == resumed["version"]

            # New unrelated task invalidates the pending confirmation.
            await turn(session, asr, ws, "换成乘法")
            assert session._pending_action is not None
            version_before = tools.peek_quiz(session.session_key)["version"]
            await turn(session, asr, ws, "今天西安天气怎么样")
            assert session._pending_action is None
            no_pending = await turn(session, asr, ws, "好")
            assert "没有需要确认" in no_pending and "乘法" not in no_pending
            assert tools.peek_quiz(session.session_key)["topic"] == "add"
            assert tools.peek_quiz(session.session_key)["version"] == version_before

            # Expired confirmation never executes.
            await turn(session, asr, ws, "换成乘法")
            assert session._pending_action is not None
            session._pending_action.expires_at = time.monotonic() - 1
            expired_reply = await turn(session, asr, ws, "好")
            assert "失效" in expired_reply
            assert session._pending_action is None
            assert tools.peek_quiz(session.session_key)["topic"] == "add"
            assert tools.peek_quiz(session.session_key)["version"] == version_before

            # Person switch drops both the confirmation and the old quiz.
            await turn(session, asr, ws, "换成乘法")
            assert session._pending_action is not None
            old_key = session.session_key
            await turn(session, asr, ws, "换个人使用")
            assert session._pending_action is None
            assert session.session_key != old_key
            assert tools.peek_quiz(old_key) is None
            await turn(session, asr, ws, "好")
            assert tools.peek_quiz(session.session_key) is None
        finally:
            await session.cancel_tasks()
            await tools.aclose()

    asyncio.run(run())


def test_a07_model_exception_audit_conflict_and_post_commit_tts_failure() -> None:
    async def run() -> None:
        llm = InjectingLLM()
        session, tools, ws, asr, _ = make_session(llm=llm)
        llm.session = session
        llm.tools = tools
        try:
            await turn(session, asr, ws, "来五道二十以内的加法题")
            base = tools.peek_quiz(session.session_key)
            state = tools._quiz._states[session.session_key]
            assert state.question is not None
            correct = state.question.answer

            # 1. Model exception after staging the answer: nothing commits.
            llm.mode = "raise"
            failed = await turn(session, asr, ws, str(correct))
            after_raise = tools.peek_quiz(session.session_key)
            assert "走神" in failed or "抱歉" in failed
            assert (
                after_raise["index"],
                after_raise["attempts"],
                after_raise["correct_count"],
                after_raise["version"],
            ) == (1, 0, 0, base["version"])
            assert "答对" not in str(session.history[-1].get("content"))

            # 2. Audit replacement discards the staged answer and never commits it.
            llm.mode = "audit"
            await turn(session, asr, ws, str(correct))
            after_audit = tools.peek_quiz(session.session_key)
            assert (
                after_audit["index"],
                after_audit["attempts"],
                after_audit["correct_count"],
                after_audit["version"],
            ) == (1, 0, 0, base["version"])
            assert "【身份与交流对象】" not in str(session.history[-1].get("content"))

            # 3. A version conflict replaces the stale score with the current question.
            llm.mode = "conflict"
            conflict_reply = await turn(session, asr, ws, str(correct))
            after_conflict = tools.peek_quiz(session.session_key)
            assert after_conflict["index"] == 2 and after_conflict["correct_count"] == 0
            assert "答对啦" not in conflict_reply and "1分" not in conflict_reply
            assert "第2题" in conflict_reply
            assert conflict_reply.rstrip("。") in str(session.history[-1].get("content"))
            current = tools.peek_quiz(session.session_key)
            assert current["index"] == 2
            assert current["question"] == after_conflict.get("question")

            # 4. TTS failure after commit keeps the judged result; repeating the
            #    last reply replays the committed answer without judging twice.
            state = tools._quiz._states[session.session_key]
            assert state.question is not None
            correct2 = state.question.answer
            llm.mode = "answer_ok"
            session.pipeline.tts = FailOnceTTS()
            await turn(session, asr, ws, str(correct2))
            committed = tools.peek_quiz(session.session_key)
            assert committed["index"] == 3 and committed["correct_count"] == 1
            assert any(e.get("type") == "turn.error" for e in ws.events)
            saved_text = session._last_reply_text
            assert saved_text and "答对啦" in saved_text

            session.pipeline.tts = FastTTS()
            replay = await turn(session, asr, ws, "再讲一遍")
            assert replay == saved_text
            after_replay = tools.peek_quiz(session.session_key)
            assert (
                after_replay["index"],
                after_replay["correct_count"],
                after_replay["version"],
            ) == (committed["index"], committed["correct_count"], committed["version"])
        finally:
            await session.cancel_tasks()
            await tools.aclose()

    asyncio.run(run())
