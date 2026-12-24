"""Phase-two learning and entertainment acceptance (L01–L06) and engine tests."""
from __future__ import annotations

import asyncio
import json

import pytest
from fastapi.testclient import TestClient

from app.agent.activities import (
    EnglishPractice,
    IdiomGame,
    PoetryRecitation,
    RiddleGame,
    StoryAdventure,
)
from app.agent.activities.idiom import chain_library_stats
from app.agent.dialogue_modes import (
    DialogueModeState,
    compose_mode_note,
    interpret_mode_turn,
)
from app.agent.router import route_tool
from app.agent.tools import ToolRegistry
from app.core.runtime_settings import RuntimeSettingsError, RuntimeSettingsStore
from app.core.settings import Settings
from app.knowledge.content_resources import content_resource_catalog
from app.knowledge.math_quiz import MathQuiz
from app.main import create_app
from app.services.llm import LLMAnswer
from app.services.pipeline import AgentPipeline, ConnectionSession


class _WS:
    def __init__(self) -> None:
        self.events: list[dict] = []
        self.audio_frames = 0

    async def send_text(self, text: str) -> None:
        self.events.append(json.loads(text))

    async def send_bytes(self, _data: bytes) -> None:
        self.audio_frames += 1

    async def close(self) -> None:
        return None


class _ASR:
    def __init__(self, text: str = "") -> None:
        self.text = text

    async def transcribe(self, _pcm: bytes, **_kwargs) -> str:
        return self.text

    async def aclose(self) -> None:
        return None


class _TTS:
    async def stream(self, _text: str, **_kwargs):
        yield bytes(640)

    async def aclose(self) -> None:
        return None


class _LLM:
    def __init__(self, reply: str = "好的。") -> None:
        self.reply = reply
        self.calls: list[list[dict]] = []

    async def chat(self, messages, **_kwargs) -> str:
        self.calls.append(messages)
        return self.reply

    async def chat_with_tools(self, messages, tools=None, runner=None, **_kwargs):
        self.calls.append(messages)
        return LLMAnswer(text=self.reply)

    async def aclose(self) -> None:
        return None


class _Weather:
    def __init__(self) -> None:
        self.calls: list[tuple] = []

    async def get_weather(self, city: str | None, days: int) -> dict:
        self.calls.append(("get_weather", city, days))
        return {
            "city": city or "西安",
            "current": {"weather": "晴", "temperature_c": 8},
            "forecast": [
                {"date": "2026-12-24", "weather": "晴", "min_c": 3, "max_c": 12}
            ],
        }

    async def get_air_quality(self, city=None):
        self.calls.append(("get_air_quality", city))
        return {"city": city or "西安", "aqi": 50, "category": "良"}

    async def get_life_indices(self, city=None, types=None):
        self.calls.append(("get_life_indices", city))
        return {"city": city or "西安", "indices": []}

    async def get_weather_warning(self, city=None):
        self.calls.append(("get_weather_warning", city))
        return {"city": city or "西安", "warnings": []}

    async def aclose(self) -> None:
        return None


def lookup_replies(ws: _WS) -> list[str]:
    return [
        str(event.get("text") or "")
        for event in ws.events
        if event.get("type") == "reply_text"
    ]


def make_learning_session(
    *,
    settings: Settings | None = None,
    text: str = "",
    llm: _LLM | None = None,
    weather: _Weather | None = None,
):
    settings = settings or Settings(
        default_city="西安",
        send_greeting=False,
        voice_stream_reply=False,
        voice_trace=False,
    )
    settings.tts_prebuffer_ms = 20
    settings.tts_buffer_low_ms = 0
    settings.tts_burst_ms = 20
    settings.tts_send_tick_ms = 1
    weather = weather or _Weather()
    tools = ToolRegistry(settings, weather=weather, search=None)
    ws = _WS()
    asr = _ASR(text)
    llm = llm or _LLM()
    pipeline = AgentPipeline(
        settings,
        asr,
        llm,
        _TTS(),
        tools=tools,
    )
    session = ConnectionSession(websocket=ws, pipeline=pipeline)
    return session, tools, ws, asr, llm, weather


async def say(session, asr, ws, text: str) -> str:
    asr.text = text
    ws.events.clear()
    await session.process_utterance(bytes(3200))
    replies = lookup_replies(ws)
    return replies[-1] if replies else ""


# ---------------------------------------------------------------------------
# L01 poetry
# ---------------------------------------------------------------------------


def test_l01_poetry_engine_disambiguates_and_matches_multiple_lines() -> None:
    poetry = PoetryRecitation()
    first = poetry.handle({"action": "start", "title": "凉州词"}, "p")
    assert first["public_state"]["awaiting_choice"] is True
    assert "王翰" in first["speech"] and "王之涣" in first["speech"]
    assert len(poetry.peek("p")["candidates"]) == 2

    selected = poetry.handle({"action": "select", "choice": "第二首"}, "p")
    assert "王之涣" in selected["speech"]
    assert "葡萄美酒" not in selected["speech"]  # do not read the poem unasked
    assert poetry.peek("p")["awaiting_choice"] is False

    two_lines = poetry.handle(
        {"action": "answer", "text": "黄河远上白云间，一片孤城万仞山。"}, "p"
    )
    assert two_lines["matched_lines"] == 2
    assert poetry.peek("p")["cursor"] == 3
    # A wrong attempt keeps the same line and cursor.
    wrong = poetry.handle({"action": "answer", "text": "随便说一句"}, "p")
    assert wrong["correct"] is False and poetry.peek("p")["cursor"] == 3
    done = poetry.handle(
        {"action": "answer", "text": "羌笛何须怨杨柳，春风不度玉门关。"}, "p"
    )
    assert done["completed"] is True and done["matched_lines"] == 2
    assert "没有漏句" in done["speech"]
    assert poetry.peek("p") is None

    # Six-line poem: two lines per utterance advance exactly two lines each time.
    started = poetry.handle({"action": "start", "title": "游子吟"}, "p2")
    assert "一共6句" in started["speech"]
    pairs = (
        "慈母手中线，游子身上衣。",
        "临行密密缝，意恐迟迟归。",
        "谁言寸草心，报得三春晖。",
    )
    for index, pair in enumerate(pairs, start=1):
        result = poetry.handle({"action": "answer", "text": pair}, "p2")
        assert result["matched_lines"] == 2
        if index < 3:
            assert poetry.peek("p2")["cursor"] == index * 2 + 1
        else:
            assert result["completed"] is True
    assert poetry.peek("p2") is None

    response = poetry.handle({"action": "start", "title": "凉州词"}, "p3")
    assert response["public_state"]["awaiting_choice"] is True
    c = poetry.handle({"action": "select", "choice": "王之涣"}, "p3")
    assert "王之涣" in c["speech"]


def test_l01_poetry_route_and_pipeline_lifetime() -> None:
    assert route_tool("陪我背《凉州词》") == (
        "poetry_recite",
        {"action": "start", "title": "凉州词"},
    )
    assert route_tool("背一首静夜思") == (
        "poetry_recite",
        {"action": "start", "title": "静夜思"},
    )
    # Normal content retrieval must remain available for non-recitation requests.
    assert route_tool("讲个成语故事") == ("get_culture_content", {"kind": "idiom"})

    async def run() -> None:
        session, tools, ws, asr, llm, _weather = make_learning_session()
        try:
            first = await say(session, asr, ws, "陪我背《凉州词》")
            assert "王翰" in first and "王之涣" in first
            assert tools.peek_activities(session.session_key)["poetry"]["awaiting_choice"]
            assert llm.calls == []  # deterministic activity speech
            chosen = await say(session, asr, ws, "第二首")
            assert "王之涣" in chosen and "第一句" in chosen
            assert "葡萄美酒" not in chosen
            progress = await say(session, asr, ws, "黄河远上白云间，一片孤城万仞山。")
            assert "第3句" in progress
            done = await say(session, asr, ws, "羌笛何须怨杨柳，春风不度玉门关。")
            assert "没有漏句" in done
            assert "poetry" not in tools.peek_activities(session.session_key)
            # Another person/session does not inherit the activity.
            other, tools2, ws2, asr2, _llm2, _w2 = make_learning_session()
            try:
                reply = await say(other, asr2, ws2, "下一句")
                assert "第" not in reply or "没有" in reply
                assert other._dialogue_mode.snapshot()["mode"] == "auto"
            finally:
                await other.cancel_tasks()
                await tools2.aclose()
        finally:
            await session.cancel_tasks()
            await tools.aclose()

    asyncio.run(run())


# ---------------------------------------------------------------------------
# L02 idioms
# ---------------------------------------------------------------------------


def test_l02_idiom_chain_library_limits_and_graceful_recovery() -> None:
    stats = chain_library_stats()
    assert stats["ready"] is True
    assert stats["safe_starts"] >= 20 and stats["max_path"] >= 6

    game = IdiomGame()
    short_seed = game.handle(
        {"action": "start", "mode": "chain", "seed": "精益求精"}, "i"
    )
    assert short_seed["started"] is False
    assert short_seed["reason"] == "seed_chain_too_short"
    assert "不扣分" in short_seed["speech"] and "换" in short_seed["speech"]
    assert game.peek("i") is None

    started = game.handle(
        {"action": "start", "mode": "chain", "seed": "发扬光大"}, "i"
    )
    assert started["started"] is True
    no_successor = game.handle({"action": "answer", "text": "大器晚成"}, "i")
    assert no_successor["accepted"] is True
    assert no_successor["reason"] == "library_limit"
    assert no_successor["score"] == 0
    assert "不扣分" in no_successor["speech"]
    state = game.peek("i")
    assert state["score"] == 0 and state["awaiting_seed"] is True
    recovered = game.handle({"action": "change_seed"}, "i")
    assert recovered["public_state"]["awaiting_seed"] is False
    assert recovered["public_state"]["score"] == 0

    assert route_tool("开始成语接龙，从一心一意开始") == (
        "idiom_game",
        {"action": "start", "mode": "chain", "seed": "一心一意"},
    )
    assert route_tool("猜成语") == (
        "idiom_game",
        {"action": "start", "mode": "guess"},
    )


def test_l02_idiom_pipeline_chain_and_guess() -> None:
    async def run() -> None:
        session, tools, ws, asr, _llm, _weather = make_learning_session()
        try:
            first = await say(session, asr, ws, "开始成语接龙，从一心一意开始")
            assert "一心一意" in first and "意" in first
            second = await say(session, asr, ws, "意气风发")
            assert "接得对" in second and "发扬光大" in second
            assert tools.peek_activities(session.session_key)["idiom"]["score"] == 1
            stopped = await say(session, asr, ws, "不玩了")
            assert "这局" in stopped
            assert "idiom" not in tools.peek_activities(session.session_key)

            asked = await say(session, asr, ws, "猜成语")
            assert "猜一个成语" in asked
            hidden = tools.peek_activities(session.session_key)["idiom"]
            assert hidden["mode"] == "guess" and hidden["target"] == ""
            target = tools._activities["idiom_game"]._states[session.session_key].target
            revealed = await say(session, asr, ws, target)
            assert "猜对了" in revealed and target in revealed
            assert "idiom" not in tools.peek_activities(session.session_key)
        finally:
            await session.cancel_tasks()
            await tools.aclose()

    asyncio.run(run())


# ---------------------------------------------------------------------------
# L03 interactive story
# ---------------------------------------------------------------------------


def test_l03_story_inventory_and_weather_interrupt_isolation() -> None:
    story = StoryAdventure()
    started = story.handle({"action": "start"}, "s")
    assert "电池" in started["public_state"]["backpack"]
    given = story.handle({"action": "answer", "text": "把电池送给机器人小星"}, "s")
    assert "电池" not in given["public_state"]["backpack"]
    assert "手电筒" in given["public_state"]["backpack"]
    again = story.handle({"action": "answer", "text": "再把电池送给小星"}, "s")
    assert "没有电池" in again["speech"]
    assert "电池" not in again["public_state"]["backpack"]
    continued = story.handle({"action": "continue"}, "s")
    assert "电量充足" in continued["speech"]
    assert continued["public_state"]["backpack"] == ["手电筒", "急救包"]
    assert not any("天气" in fact or "晴" in fact for fact in continued["public_state"]["facts"])

    async def run() -> None:
        session, tools, ws, asr, _llm, weather = make_learning_session()
        try:
            intro = await say(session, asr, ws, "我想当宇宙飞船的队长")
            assert "蓝色星球" in intro and "电池" in intro
            given_reply = await say(session, asr, ws, "把电池送给机器人小星")
            assert "谢谢队长" in given_reply
            before = tools.peek_activities(session.session_key)["story"]
            assert before["backpack"] == ["手电筒", "急救包"]
            await say(session, asr, ws, "今天西安天气怎么样")
            assert any(call[0] == "get_weather" for call in weather.calls)
            after_weather = tools.peek_activities(session.session_key)["story"]
            assert after_weather == before
            assert not any("天气" in fact or "晴" in fact for fact in after_weather["facts"])
            continued = await say(session, asr, ws, "继续冒险")
            assert "萤火虫" in continued
            bag = await say(session, asr, ws, "看看背包")
            assert "电池" not in bag and "手电筒" in bag and "急救包" in bag
            final = tools.peek_activities(session.session_key)["story"]
            assert "电池" not in final["backpack"]
            assert not any("天气" in fact or "晴" in fact for fact in final["facts"])
        finally:
            await session.cancel_tasks()
            await tools.aclose()

    asyncio.run(run())


# ---------------------------------------------------------------------------
# L04 English role-play
# ---------------------------------------------------------------------------


def test_l04_english_explain_resume_and_no_fake_pronunciation_score() -> None:
    practice = EnglishPractice()
    started = practice.handle({"action": "start", "scenario": "restaurant"}, "e")
    assert "Hello!" in started["speech"]
    explained = practice.handle({"action": "explain"}, "e")
    assert "什么意思" not in explained["speech"]
    assert "你好" in explained["speech"]
    assert explained["public_state"]["step_number"] == 1
    resumed = practice.handle({"action": "resume_english"}, "e")
    assert "Hello!" in resumed["speech"]
    assert practice.peek("e")["translation_mode"] is False
    assert practice.peek("e")["steps_completed"] == 0
    for reply in (
        "I want noodles.",
        "A glass of water, please.",
        "No, that's all. Thank you.",
    ):
        result = practice.handle({"action": "answer", "text": reply}, "e")
    assert result["finished"] is True
    assert "没有做发音评分" in result["speech"]
    assert practice.peek("e") is None

    assert route_tool("开始英语点餐") == (
        "english_roleplay",
        {"action": "start", "scenario": "restaurant"},
    )
    assert route_tool("你当店员，陪我用英语买牛奶") == (
        "english_roleplay",
        {"action": "start", "scenario": "shopping"},
    )
    # Translation questions are not role-play starts.
    assert route_tool("‘音量加四’用英语怎么说") is None

    vocab = EnglishPractice()
    first = vocab.handle(
        {"action": "start", "scenario": "vocab", "direction": "spelling"}, "v"
    )
    word = vocab._states["v"].vocab_word
    assert word not in first["speech"]  # do not leak the spelling answer
    wrong = vocab.handle({"action": "answer", "text": "not-it"}, "v")
    assert wrong["correct"] is False
    correct = vocab.handle({"action": "answer", "text": " ".join(word)}, "v")
    assert correct["correct"] is True and correct["finished"] is True
    assert "没有做发音评分" in correct["speech"]


def test_l04_english_pipeline_explains_then_returns_to_unfinished_step() -> None:
    async def run() -> None:
        session, tools, ws, asr, _llm, _weather = make_learning_session()
        try:
            started = await say(session, asr, ws, "开始英语点餐")
            assert "Hello!" in started
            explained = await say(session, asr, ws, "这句什么意思")
            assert "你好" in explained and "Hello!" in explained
            assert tools.peek_activities(session.session_key)["english"]["step_number"] == 1
            back = await say(session, asr, ws, "还是说英语吧")
            assert "Hello!" in back
            state = tools.peek_activities(session.session_key)["english"]
            assert state["translation_mode"] is False
            assert state["steps_completed"] == 0
            assert "发音评分" not in back or "没有" in back
        finally:
            await session.cancel_tasks()
            await tools.aclose()

    asyncio.run(run())


# ---------------------------------------------------------------------------
# L05 listening dialogue mode
# ---------------------------------------------------------------------------


def test_l05_listening_mode_only_gives_advice_when_explicitly_requested() -> None:
    async def run() -> None:
        session, tools, ws, asr, llm, _weather = make_learning_session()
        try:
            ack = await say(session, asr, ws, "我只想说说，不要建议")
            assert "先听你说" in ack and "建议" in ack
            assert session._dialogue_mode.snapshot()["mode"] == "listen"
            assert llm.calls == []
            await say(session, asr, ws, "现在你觉得怎么办")
            assert len(llm.calls) == 1
            system = llm.calls[0][0]["content"]
            assert "明确询问你的意见" in system and "建议" in system
            # Mode state stores style only, never the confiding text as memory.
            serialized = json.dumps(session._dialogue_mode.snapshot(), ensure_ascii=False)
            assert "怎么办" not in serialized and "不要建议" not in serialized
            # Leaving the mode is explicit and immediately reflected in state.
            await say(session, asr, ws, "正常聊吧")
            assert session._dialogue_mode.snapshot()["mode"] == "auto"
        finally:
            await session.cancel_tasks()
            await tools.aclose()

    asyncio.run(run())


def test_l05_dialogue_mode_parser_and_notes_are_session_scoped() -> None:
    state = DialogueModeState()
    turn = interpret_mode_turn("别直接告诉我答案", state)
    assert turn.action == "set" and turn.mode == "guided"
    state.mode = turn.mode
    turn = interpret_mode_turn("先聊完再纠错", state)
    assert turn.correction_timing == "end"
    state.correction_timing = "end"
    turn = interpret_mode_turn("先听我说，不要建议", state)
    assert turn.mode == "listen"
    state.mode = turn.mode
    advice = interpret_mode_turn("现在你觉得怎么办", state)
    assert advice.action == "advice_request"
    note = compose_mode_note(state, advice_requested=True)
    assert "明确询问你的意见" in note and "长期偏好" in note
    # Explicit quiz phrases are left to the quiz activity, not global mode.
    quiz_state = DialogueModeState(mode="guided")
    assert interpret_mode_turn("先别给答案", quiz_state, quiz_active=True).action == "none"


# ---------------------------------------------------------------------------
# L06 reveal policy and phase-two math constraints
# ---------------------------------------------------------------------------


def test_l06_math_reveal_on_request_keeps_question_after_two_wrong() -> None:
    quiz = MathQuiz()
    started = quiz.handle(
        {"action": "start", "level": "easy", "topic": "add", "count": 5}, "q"
    )
    assert started["reveal_policy"] == "after_second_wrong"
    original = quiz.peek("q")["question"]["question"]
    policy = quiz.handle({"action": "set_policy", "reveal_policy": "on_request"}, "q")
    assert policy["reveal_policy"] == "on_request"
    state = quiz._states["q"]
    wrong = str(state.question.answer + 1)
    first = quiz.handle({"action": "answer", "answer": wrong}, "q")
    second = quiz.handle({"action": "answer", "answer": wrong}, "q")
    third = quiz.handle({"action": "answer", "answer": wrong}, "q")
    assert first["correct"] is False and second["correct"] is False
    assert "revealed_answer" not in second and "revealed_answer" not in third
    assert quiz.peek("q")["index"] == 1
    assert quiz.peek("q")["attempts"] == 3
    assert quiz.peek("q")["question"]["question"] == original
    assert "提示" in second["hint"] or second["hint"]
    skipped = quiz.handle({"action": "next"}, "q")
    assert skipped["index"] == 2
    revealed = quiz.handle({"action": "reveal_answer"}, "q")
    assert revealed["revealed_answer"]
    assert revealed["index"] == 3


def test_l06_pipeline_explicit_reveal_and_hint_protection() -> None:
    async def run() -> None:
        session, tools, ws, asr, llm, _weather = make_learning_session()
        try:
            await say(session, asr, ws, "来五道二十以内的加法题")
            state = tools._quiz._states[session.session_key]
            question = state.question.question
            await say(session, asr, ws, "先别给答案")
            snap = tools.peek_quiz(session.session_key)
            assert snap["reveal_policy"] == "on_request"
            assert snap["index"] == 1 and snap["question"]["question"] == question
            wrong = str(state.question.answer + 1)
            await say(session, asr, ws, wrong)
            await say(session, asr, ws, wrong)
            snap = tools.peek_quiz(session.session_key)
            assert snap["index"] == 1 and snap["attempts"] == 2
            assert snap["question"]["question"] == question
            assert "revealed_answer" not in llm.calls[-1][0]["content"]
            await say(session, asr, ws, "公布答案")
            after = tools.peek_quiz(session.session_key)
            assert after["index"] == 2 and after["attempts"] == 0
            assert "revealed_answer" in llm.calls[-1][0]["content"]
        finally:
            await session.cancel_tasks()
            await tools.aclose()

    asyncio.run(run())


def test_phase2_math_constraints_add_count_and_review() -> None:
    assert route_tool("十道一百以内的退位减法") == (
        "math_quiz",
        {
            "action": "start",
            "level": "medium",
            "topic": "sub",
            "count": 10,
            "max_result": 100,
            "borrow_policy": "require",
        },
    )
    assert route_tool("来五道二十以内的进位加法题") == (
        "math_quiz",
        {
            "action": "start",
            "level": "easy",
            "topic": "add",
            "count": 5,
            "max_result": 20,
            "carry_policy": "require",
        },
    )
    assert route_tool("只考七的乘法口诀") == (
        "math_quiz",
        {
            "action": "start",
            "level": "easy",
            "topic": "mul",
            "count": 5,
            "fixed_factor": 7,
        },
    )
    assert route_tool("来五道应用题") == (
        "math_quiz",
        {
            "action": "start",
            "level": "easy",
            "topic": "mixed",
            "count": 5,
            "style": "word",
        },
    )

    quiz = MathQuiz()
    quiz.handle(
        {
            "action": "start",
            "level": "easy",
            "topic": "add",
            "count": 3,
            "max_result": 20,
            "carry_policy": "require",
        },
        "constraints",
    )
    for _ in range(30):
        state = quiz._states["constraints"]
        q = state.question
        assert q.answer <= 20 and (q.a % 10) + (q.b % 10) >= 10
        if state.index >= state.total:
            break
        result = quiz.handle({"action": "answer", "answer": str(q.answer)}, "constraints")
        if result.get("finished"):
            break

    quiz.handle(
        {
            "action": "start",
            "level": "medium",
            "topic": "sub",
            "count": 3,
            "max_result": 100,
            "borrow_policy": "require",
        },
        "borrow",
    )
    for _ in range(3):
        state = quiz._states["borrow"]
        q = state.question
        assert q.a <= 100 and q.answer >= 0 and q.a % 10 < q.b % 10
        if state.index == state.total:
            break
        quiz.handle({"action": "answer", "answer": str(q.answer)}, "borrow")

    quiz.handle({"action": "start", "fixed_factor": 7, "count": 3}, "table")
    state = quiz._states["table"]
    assert state.question.a == 7 and state.question.op == "mul"
    assert state.question.b * 7 == state.question.answer
    added = quiz.handle({"action": "add_count", "count": 2}, "table")
    assert added["total"] == 5

    quiz.handle({"action": "start", "style": "word", "count": 3}, "word")
    word_q = quiz._states["word"].question
    assert "多少" in word_q.question and "等于多少" not in word_q.question
    solved = quiz.handle(
        {"action": "answer", "answer": str(word_q.answer)}, "word"
    )
    assert solved["correct"] is True
    # Wrong answer then abandon; review_wrong should rebuild a targeted round.
    state = quiz._states["word"]
    wrong = str(state.question.answer + 1)
    quiz.handle({"action": "answer", "answer": wrong}, "word")
    quiz.handle({"action": "answer", "answer": wrong}, "word")
    quiz.handle({"action": "stop"}, "word")
    reviewed = quiz.handle({"action": "review_wrong"}, "word")
    assert reviewed["reviewed"] >= 1 and reviewed["action"] == "review_wrong"
    assert "question" in reviewed


# ---------------------------------------------------------------------------
# Phase-two settings, tools switches, admin resources
# ---------------------------------------------------------------------------


def test_phase2_runtime_settings_flags_and_validation(tmp_path) -> None:
    settings = Settings()
    store = RuntimeSettingsStore(tmp_path / "agent_settings.json")
    updated = store.update(
        settings,
        {
            "activities_enabled": False,
            "dialogue_modes_enabled": True,
            "dialogue_max_sentences": 2,
            "dialogue_correction_timing": "end",
            "dialogue_allowed_modes": ["auto", "listen", "guided"],
        },
    )
    assert updated["activities_enabled"] is False
    assert updated["dialogue_max_sentences"] == 2
    assert updated["dialogue_correction_timing"] == "end"
    assert updated["dialogue_allowed_modes"] == ["auto", "listen", "guided"]
    reloaded = Settings()
    store.load(reloaded)
    assert reloaded.activities_enabled is False
    assert reloaded.dialogue_correction_timing == "end"
    assert reloaded.dialogue_allowed_modes == ("auto", "listen", "guided")
    with pytest.raises(RuntimeSettingsError):
        store.update(settings, {"dialogue_allowed_modes": ["unknown"]})
    with pytest.raises(RuntimeSettingsError):
        store.update(settings, {"dialogue_max_sentences": 0})
    with pytest.raises(RuntimeSettingsError):
        store.update(settings, {"dialogue_correction_timing": "sometimes"})


def test_phase2_disabling_activities_and_allowed_modes() -> None:
    settings = Settings(
        activities_enabled=False,
        send_greeting=False,
        voice_stream_reply=False,
        voice_trace=False,
    )
    tools = ToolRegistry(settings, weather=_Weather(), search=None)
    names = {item["function"]["name"] for item in tools.specs(settings=settings)}
    assert "poetry_recite" not in names and "english_roleplay" not in names
    assert "math_quiz" in names  # legacy quiz remains available
    result = json.loads(
        asyncio.run(
            tools.execute(
                "idiom_game",
                {"action": "start"},
                context=None,
            )
        )
    )
    assert result["code"] == "disabled"

    async def run() -> None:
        settings2 = Settings(
            send_greeting=False,
            voice_stream_reply=False,
            voice_trace=False,
            dialogue_modes_enabled=True,
            dialogue_allowed_modes=("auto",),
        )
        session, tools2, ws, asr, llm, _weather = make_learning_session(
            settings=settings2
        )
        try:
            blocked = await say(session, asr, ws, "我只想说说，不要建议")
            assert "没有开放" in blocked
            assert session._dialogue_mode.snapshot()["mode"] == "auto"
            assert llm.calls == []
        finally:
            await session.cancel_tasks()
            await tools2.aclose()

        settings3 = Settings(
            send_greeting=False,
            voice_stream_reply=False,
            voice_trace=False,
            dialogue_modes_enabled=False,
        )
        session3, tools3, ws3, asr3, llm3, _weather3 = make_learning_session(
            settings=settings3
        )
        try:
            await say(session3, asr3, ws3, "我只想说说，不要建议")
            assert session3._dialogue_mode.snapshot()["mode"] == "auto"
            assert llm3.calls
            assert "【本轮对话方式" not in llm3.calls[-1][0]["content"]
        finally:
            await session3.cancel_tasks()
            await tools3.aclose()

    asyncio.run(run())
    asyncio.run(tools.aclose())


def test_phase2_content_resources_and_admin_api(tmp_path) -> None:
    catalog = content_resource_catalog()
    assert catalog["summary"]["validation_ok"] is True
    assert {item["kind"] for item in catalog["resources"]} == {
        "poem", "idiom", "story", "riddle", "english"
    }
    idiom = next(item for item in catalog["resources"] if item["kind"] == "idiom")
    assert idiom["chain"]["ready"] is True
    assert idiom["chain"]["safe_starts"] >= 20

    settings = Settings()
    settings.data_dir = tmp_path
    settings.db_path = tmp_path / "sessions.db"
    settings.mock_pipeline = True
    settings.send_greeting = False
    settings.admin_username = "admin"
    settings.admin_password = "secret123"
    app = create_app(settings)
    with TestClient(app) as client:
        assert client.get("/admin/api/content/resources").status_code == 401
        logged = client.post(
            "/admin/auth/login", json={"username": "admin", "password": "secret123"}
        )
        assert logged.status_code == 200
        resources = client.get("/admin/api/content/resources")
        assert resources.status_code == 200
        assert resources.json()["summary"]["validation_ok"] is True
        filtered = client.get("/admin/api/content/resources?kind=idiom")
        assert filtered.status_code == 200
        assert [item["kind"] for item in filtered.json()["resources"]] == ["idiom"]
        assert client.get("/admin/api/content/resources?kind=missing").status_code == 404
        current = client.get("/admin/api/settings").json()["settings"]
        assert current["activities_enabled"] is True
        assert current["dialogue_modes_enabled"] is True
        updated = client.post(
            "/admin/api/settings",
            json={
                "activities_enabled": False,
                "dialogue_modes_enabled": True,
                "dialogue_max_sentences": 2,
                "dialogue_correction_timing": "end",
                "dialogue_allowed_modes": ["auto", "listen"],
            },
        )
        assert updated.status_code == 200
        view = updated.json()["settings"]
        assert view["activities_enabled"] is False
        assert view["dialogue_max_sentences"] == 2
        assert view["dialogue_correction_timing"] == "end"
        assert view["dialogue_allowed_modes"] == ["auto", "listen"]
        bad = client.post(
            "/admin/api/settings", json={"dialogue_allowed_modes": ["unknown"]}
        )
        assert bad.status_code == 400


def test_phase2_riddle_and_story_rewind_support() -> None:
    riddle = RiddleGame()
    started = riddle.handle(
        {"action": "start", "mode": "number", "low": 1, "high": 20}, "r"
    )
    assert "1到20" in started["speech"]
    target = riddle._states["r"].target
    too_low = target - 1 if target > 1 else target + 1
    wrong = riddle.handle({"action": "answer", "text": str(too_low)}, "r")
    assert wrong["correct"] is False and (
        "大" in wrong["speech"] or "小" in wrong["speech"]
    )
    correct = riddle.handle({"action": "answer", "text": str(target)}, "r")
    assert correct["correct"] is True and correct["finished"] is True
    assert "一共猜了2次" in correct["speech"]

    r = riddle.handle({"action": "start", "mode": "riddle"}, "rr")
    assert "猜个谜语" in r["speech"]
    rid = riddle._states["rr"].riddle_id
    item = riddle._riddle(rid)
    answer = riddle.handle({"action": "answer", "text": item["answer"]}, "rr")
    assert answer["correct"] is True and item["answer"] in answer["speech"]

    story = StoryAdventure()
    story.handle({"action": "start"}, "s")
    entered = story.handle({"action": "answer", "text": "去森林"}, "s")
    assert entered["public_state"]["scene_id"] == "forest"
    castle = story.handle({"action": "answer", "text": "去城堡"}, "s")
    assert castle["public_state"]["scene_id"] == "castle"
    rewound = story.handle({"action": "rewind"}, "s")
    assert rewound["public_state"]["scene_id"] == "forest"
    assert "电池" in rewound["public_state"]["backpack"]


def test_poetry_flying_flower_deduplicates_and_marks_unverified_lines() -> None:
    assert route_tool("飞花令，月") == (
        "poetry_recite",
        {"action": "start", "mode": "feihua", "char": "月"},
    )
    from app.agent.router import decide_route

    missing = decide_route("我们来玩飞花令")
    assert missing.kind == "clarify" and missing.reason == "feihua_missing_char"
    assert "月" in missing.reply and "花" in missing.reply

    poetry = PoetryRecitation()
    started = poetry.handle({"action": "start", "mode": "feihua", "char": "月"}, "f")
    assert "月" in started["speech"]
    accepted = poetry.handle({"action": "answer", "text": "举头望明月"}, "f")
    assert accepted["accepted"] is True
    duplicate = poetry.handle({"action": "answer", "text": "举头望明月"}, "f")
    assert duplicate["accepted"] is False and "用过" in duplicate["speech"]
    unknown = poetry.handle({"action": "answer", "text": "海上生明月"}, "f")
    assert unknown["accepted"] is False and unknown["unverified"] is True
    assert "待核实" in unknown["speech"] and "不算错" in unknown["speech"]
    hint = poetry.handle({"action": "hint"}, "f")
    assert "提示" in hint["speech"]
    stopped = poetry.handle({"action": "stop"}, "f")
    assert "飞花令" in stopped["speech"]


def test_phase2_switching_activity_clears_previous_state_after_success() -> None:
    async def run() -> None:
        session, tools, ws, asr, _llm, _weather = make_learning_session()
        try:
            await say(session, asr, ws, "开始英语点餐")
            assert "english" in tools.peek_activities(session.session_key)
            await say(session, asr, ws, "开始成语接龙，从一心一意开始")
            active = tools.peek_activities(session.session_key)
            assert "idiom" in active and "english" not in active
            # A rejected seed must not clear the running idiom activity.
            rejected = await say(session, asr, ws, "开始成语接龙，从精益求精开始")
            assert "不扣分" in rejected
            active = tools.peek_activities(session.session_key)
            assert "idiom" in active and active["idiom"]["mode"] == "chain"
            # Cross-kind switch is also deterministic and isolated.
            await say(session, asr, ws, "我想当宇宙飞船的队长")
            active = tools.peek_activities(session.session_key)
            assert "story" in active and "idiom" not in active
        finally:
            await session.cancel_tasks()
            await tools.aclose()

    asyncio.run(run())
