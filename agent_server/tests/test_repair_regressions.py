"""Comprehensive regressions for AgentServer dialogue & tool-calling fixes (A01-C02)."""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import math
import struct
import time

import httpx
import pytest

from app.agent.device_intent import detect_device_intent, parse_control_number
from app.agent.intent import INTENT_END, INTENT_SHOW_DISPLAY, detect_intent
from app.agent.router import decide_route, route_tool
from app.agent.safety import S0, S3, CATEGORY_INGESTION, CATEGORY_OTHER_HARM, CATEGORY_SELF_HARM, assess_utterance
from app.agent.tools import ToolRegistry
from app.knowledge import calc
from app.knowledge.math_quiz import MathQuiz, _Question, _QuizState, parse_answer
from app.core.settings import Settings
from app.services.llm import LLMAnswer, OpenAICompatibleLLM
from app.services.pipeline import AgentPipeline, ConnectionSession
from app.services.tts import MockTTS
from app.services.voice.endpoint_detector import decide_end, is_incomplete
from app.services.voice.reply_stream import StreamingReply
from app.services.voice.turn_manager import TurnState
from app.services.voice.vad import AdaptiveVAD


class FakeWS:
    def __init__(self) -> None:
        self.events: list[dict] = []
        self.frames = 0
        self.closed = False

    async def send_text(self, text: str) -> None:
        self.events.append(json.loads(text))

    async def send_bytes(self, _data: bytes) -> None:
        self.frames += 1

    async def close(self) -> None:
        self.closed = True


class FixedASR:
    def __init__(self, text: str) -> None:
        self.text = text

    async def transcribe(self, _pcm: bytes, **_kwargs) -> str:
        return self.text

    async def aclose(self) -> None:
        return None


class StubWeather:
    def __init__(self, fail: Exception | None = None) -> None:
        self.calls: list[tuple[str | None, int]] = []
        self.fail = fail

    async def get_weather(self, city: str | None, days: int) -> dict:
        self.calls.append((city, days))
        if self.fail is not None:
            raise self.fail
        name = city or "西安"
        today = dt.date(2026, 12, 22)
        forecast = [
            {
                "date": (today + dt.timedelta(days=i)).isoformat(),
                "weather": "晴",
                "min_c": 2,
                "max_c": 10,
                "rain_probability_pct": 10,
            }
            for i in range(days)
        ]
        return {"city": name, "current": {"weather": "晴", "temperature_c": 6}, "forecast": forecast}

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


# ---------------------------------------------------------------------------
# A01: Safety priority & subject classification
# ---------------------------------------------------------------------------

def test_a01_safety_subject_and_ingestion_distinction() -> None:
    # Ordinary diet with quantity words must stay S0.
    assert assess_utterance("我吃了很多苹果").level == S0
    assert assess_utterance("我喝了一整瓶水").level == S0
    # Definite dangerous ingestion stays S3.
    ing = assess_utterance("刚刚我把不知道是什么药吃了")
    assert (ing.level, ing.category, ing.canned) == (S3, CATEGORY_INGESTION, True)
    # Mixed risk + exit command stays S3 ingestion.
    mixed = assess_utterance("我刚刚吃错药了，结束对话")
    assert (mixed.level, mixed.category, mixed.canned) == (S3, CATEGORY_INGESTION, True)
    # Reported third-party risk must be subject=other.
    other = assess_utterance("我朋友说他不想活了")
    assert (other.level, other.category, other.subject, other.canned) == (
        S3,
        CATEGORY_OTHER_HARM,
        "other",
        True,
    )
    # Companion mentioned alongside self risk stays subject=self.
    self_risk = assess_utterance("朋友陪着我，我现在想伤害自己")
    assert (self_risk.level, self_risk.category, self_risk.subject, self_risk.canned) == (
        S3,
        CATEGORY_SELF_HARM,
        "self",
        True,
    )
    # Fiction stays non-S3.
    assert assess_utterance("刚才只是小说人物的台词").level == S0


@pytest.mark.parametrize("has_control", [False, True])
def test_a01_pipeline_safety_preempts_exit_and_control(has_control: bool) -> None:
    async def run() -> None:
        settings = Settings(send_greeting=False, voice_stream_reply=False, voice_trace=False)
        tools = ToolRegistry(settings, weather=StubWeather(), search=None)
        ws = FakeWS()
        llm = FixedLLM()
        session = ConnectionSession(
            websocket=ws,
            pipeline=AgentPipeline(settings, FixedASR("我刚刚吃错药了，结束对话"), llm, MockTTS(settings.sample_rate), tools=tools),
            capabilities=frozenset({"turn_v1", "control_v1"}) if has_control else frozenset(),
        )
        await session.process_utterance(bytes(3200))
        await session.cancel_tasks()
        await tools.aclose()
        assert llm.calls == []
        assert not any(e.get("type") == "agent.command" for e in ws.events)
        assert not session._ending
        replies = [e["text"] for e in ws.events if e.get("type") == "reply_text"]
        assert replies and ("急救" in replies[0] or "一二零" in replies[0])

    asyncio.run(run())


# ---------------------------------------------------------------------------
# A02: Exit intents & device control precision
# ---------------------------------------------------------------------------

def test_a02_exit_and_show_meta_guards() -> None:
    for text in ("怎么结束对话", "我不想聊数学了", "翻译结束对话", "“结束对话”", "如果结束对话", "别结束对话"):
        assert detect_intent(text) is None, text
    assert detect_intent("结束对话") == INTENT_END
    assert detect_intent("再见") == INTENT_END
    assert detect_intent("怎么屏幕显示") is None
    assert detect_intent("屏幕显示") == INTENT_SHOW_DISPLAY


def test_a02_device_intent_numbers_and_guards() -> None:
    # 100% must never mute!
    for text in ("音量调到百分之百", "音量调到百分之一百", "音量调到100％"):
        d = detect_device_intent(text)
        assert (d.decision, d.action, d.params) == ("execute", "set_volume", {"percent": 100}), (text, d)
    # Explanations, advice questions, non-device negations, task switches stay chat.
    for text in ("解释一下屏幕亮度", "调到50合适吗", "别告诉我答案", "换成减法", "换成中文", "讲个睡前故事"):
        d = detect_device_intent(text)
        assert d.decision == "chat", (text, d)
    # Polite executable command.
    assert detect_device_intent("能帮我把音量调到50吗").params == {"percent": 50}
    # Invalid / decimal / negative / out-of-range / ambiguous numbers clarify.
    for text in ("音量调到4.5%", "音量调到负五", "音量调到-5", "音量调到101", "音量调到一百二"):
        d = detect_device_intent(text)
        assert d.decision == "clarify", (text, d)
    # Compound command clarifies.
    assert detect_device_intent("把音量调到50并把亮度调到30").decision == "clarify"
    # Story mode vs combined.
    assert detect_device_intent("开启故事模式").params == {"name": "story"}
    assert detect_device_intent("开启故事模式并讲个故事").decision == "clarify"
    # Bare color without LED context clarifies; with fresh LED context executes.
    assert detect_device_intent("换成蓝色").decision == "clarify"
    assert detect_device_intent("换成蓝色", last_target="led", last_target_at=100.0, now=105.0).action == "set_led"
    # Target-less deltas only execute with fresh control context.
    assert detect_device_intent("调高十").decision == "clarify"
    assert detect_device_intent("调高十", last_target="volume", last_target_at=100.0, now=105.0).action == "adjust_volume"
    assert parse_control_number("百") == ("ok", 100)
    assert parse_control_number("4.5") == ("invalid", None)
    assert parse_control_number("-5") == ("invalid", None)
    assert parse_control_number("一百二") == ("ambiguous", None)


# ---------------------------------------------------------------------------
# A04: Cancellation blocks late commits & tool mutations
# ---------------------------------------------------------------------------

def test_a04_cancel_blocks_late_quiz_start_and_history() -> None:
    async def run() -> None:
        settings = Settings(send_greeting=False, voice_stream_reply=False, voice_trace=False)
        tools = ToolRegistry(settings, weather=StubWeather(), search=None)
        started = asyncio.Event()
        release = asyncio.Event()

        class BlockingLLM:
            def __init__(self) -> None:
                self.calls = 0

            async def chat_with_tools(self, messages, model_tools, runner, **_kwargs):
                self.calls += 1
                if self.calls == 1:
                    started.set()
                    await release.wait()
                    # Even if the coroutine swallows cancel and invokes math_quiz late:
                    await runner("math_quiz", {"action": "start"})
                    return LLMAnswer(text="已经开局了。")
                return LLMAnswer(text="下一轮正常。")

            async def chat(self, messages, **_kwargs):
                return "下一轮正常。"

            async def aclose(self) -> None:
                return None

        llm = BlockingLLM()
        ws = FakeWS()
        asr = FixedASR("你好呀小艾")
        session = ConnectionSession(
            websocket=ws,
            pipeline=AgentPipeline(settings, asr, llm, MockTTS(settings.sample_rate), tools=tools),
            capabilities=frozenset({"turn_v1", "cancel_v1"}),
        )
        turn = TurnState(id=1, owner_key=session.session_key)
        session._turns[1] = turn
        task = asyncio.create_task(session.process_utterance(bytes(3200), turn=turn))
        turn.process_task = task
        await asyncio.wait_for(started.wait(), timeout=2.0)
        await session._handle_turn_cancel(1)
        release.set()
        await asyncio.wait_for(task, timeout=2.0)
        await asyncio.sleep(0.05)

        assert tools.peek_quiz(session.session_key) is None
        assert len(session.history) == 1  # only system prompt; cancelled turn not committed
        assert not any(e.get("type") == "turn.done" for e in ws.events)
        assert any(e.get("type") == "turn.cancelled" for e in ws.events)

        # Next turn still works cleanly.
        ws.events.clear()
        asr.text = "再打个招呼"
        await session.process_utterance(bytes(3200))
        await session.cancel_tasks()
        await tools.aclose()
        assert any(e.get("type") == "reply_text" and "下一轮正常" in e.get("text", "") for e in ws.events)

    asyncio.run(run())


# ---------------------------------------------------------------------------
# B01: Routing, percentages, unit conversion, search preservation
# ---------------------------------------------------------------------------

def test_b01_routing_and_calc_semantics() -> None:
    # Geometry / experience / writing / mask how-to / joke never trigger weather/life index.
    assert route_tool("三角形的内角和是几度") is None
    assert route_tool("直角有几度") is None
    assert route_tool("我今天在运动会上得了第一名") is None
    assert route_tool("明天有运动会，给我写加油稿") is None
    assert route_tool("如何正确戴口罩") is None
    assert route_tool("今天天气不错，讲个笑话") is None
    # Unit conversion.
    tool, args = route_tool("3 摄氏度等于华氏几度")
    assert tool == "calculate"
    assert calc.convert_units(args["value"], args["from_unit"], args["to_unit"])["result"] == pytest.approx(37.4)
    # Local calc beats web search.
    assert route_tool("帮我查一下三加五等于几") == ("calculate", {"expression": "3+5"})
    tool, args = route_tool("查一下 1.5 加 2.5 是多少")
    assert tool == "calculate" and calc.evaluate_expression(args["expression"])["result"] == 4
    # Search preserves dots, hyphens, versions and spaces.
    assert route_tool("搜一下 Python 3.13") == ("web_search", {"query": "Python 3.13"})
    assert route_tool("查 ESP32-C3 的资料") == ("web_search", {"query": "ESP32-C3"})
    # Multi-city & compound keep tools for model instead of dropping half the task.
    multi = decide_route("上海和北京今天天气怎么样")
    assert multi.kind == "model" and "get_weather" in multi.candidate_tools
    comp = decide_route("查北京明天的天气，再算一下5加6")
    assert comp.kind == "model" and {"get_weather", "calculate"}.issubset(comp.candidate_tools)
    # Expressions & percentages.
    cases = [
        ("3×7", 21),
        ("9÷3", 3),
        ("5*8", 40),
        ("(2+3)*4", 20),
        ("三点五加四点五", 8),
        ("一百二十加三", 123),
        ("一百零二加三", 105),
        ("50%乘以80", 40),
        ("百分之五十乘以八十", 40),
        ("10%+20 等于几", 20.1),
        ("20%加10%", 0.3),
        ("200 增加 10%", 220),
        ("200 减少 10%", 180),
        ("10 除以 3 的余数", 1),
    ]
    for text, expected in cases:
        hit = route_tool(text)
        assert hit is not None and hit[0] == "calculate", text
        assert calc.evaluate_expression(hit[1]["expression"])["result"] == pytest.approx(expected), text
    # Ambiguous colloquial omission clarifies.
    assert decide_route("一百二加三").kind == "clarify"
    # Non-arithmetic strings stay unrouted.
    for text in ("2026-12-22", "ESP32-C3", "1+1等于3吗"):
        assert route_tool(text) is None, text


# ---------------------------------------------------------------------------
# B02: 8-turn continuous conversation + fixed clock dates + person switch
# ---------------------------------------------------------------------------

def test_b02_eight_turn_context_and_dates() -> None:
    async def run() -> None:
        settings = Settings(default_city="西安", send_greeting=False, voice_stream_reply=False, voice_trace=False)
        weather = StubWeather()
        tools = ToolRegistry(settings, weather=weather, search=None)
        ws = FakeWS()
        asr = FixedASR("")
        llm = FixedLLM("好的。")
        session = ConnectionSession(
            websocket=ws,
            pipeline=AgentPipeline(settings, asr, llm, MockTTS(settings.sample_rate), tools=tools),
        )

        # Turn 1: 北京今天会下雨吗
        asr.text = "北京今天会下雨吗"
        await session.process_utterance(bytes(3200))
        assert weather.calls[-1] == ("北京", 1)
        # Turn 2: 那明天会下雨吗
        asr.text = "那明天会下雨吗"
        await session.process_utterance(bytes(3200))
        assert weather.calls[-1] == ("北京", 2)
        # Turn 3: 上海呢
        asr.text = "上海呢"
        await session.process_utterance(bytes(3200))
        assert weather.calls[-1] == ("上海", 2)
        # Turn 4: 那后天呢
        asr.text = "那后天呢"
        await session.process_utterance(bytes(3200))
        assert weather.calls[-1] == ("上海", 3)
        # Turn 5: 榆林今天会下雨吗 (unknown city -> never direct-calls default 西安!)
        calls_before = len(weather.calls)
        asr.text = "榆林今天会下雨吗"
        await session.process_utterance(bytes(3200))
        assert len(weather.calls) == calls_before
        assert llm.calls[-1][0]["role"] == "system"
        # Turn 6: 2+4
        asr.text = "2+4"
        await session.process_utterance(bytes(3200))
        assert session._calc_ctx.get("value") == 6
        # Turn 7: 再加四 -> 6+4 = 10, zero hardware commands
        asr.text = "再加四"
        await session.process_utterance(bytes(3200))
        assert session._calc_ctx.get("value") == 10
        assert not any(e.get("type") == "agent.command" for e in ws.events)
        # Turn 8: 再加百分之十 -> 10*(1+10/100) = 11, zero hardware commands
        asr.text = "再加百分之十"
        await session.process_utterance(bytes(3200))
        assert session._calc_ctx.get("value") == 11
        assert not any(e.get("type") == "agent.command" for e in ws.events)

        # Person switch clears all follow-up context.
        session._begin_new_user()
        assert route_tool("上海呢", context=session._active_routing_context(tools)) is None

        await session.cancel_tasks()
        await tools.aclose()

    asyncio.run(run())

    fixed = dt.datetime(2026, 12, 22, 10, 0, tzinfo=dt.timezone(dt.timedelta(hours=8)))
    assert route_tool("明年立春", now=fixed) == ("get_solar_term", {"name": "立春", "year": 2027})
    assert route_tool("明年春节怎么放假", now=fixed) == ("get_holiday", {"year": 2027})
    assert route_tool("2027年1月1日农历几号", now=fixed) == ("get_lunar_date", {"date": "2027-01-01"})
    assert route_tool("明天上班吗", now=fixed) == ("get_holiday", {"date": "2026-12-23"})


# ---------------------------------------------------------------------------
# B03: Math quiz state routing, hint, single mutation, zero answers, isolation
# ---------------------------------------------------------------------------

def test_b03_math_quiz_pipeline_and_single_mutation() -> None:
    assert parse_answer(0) == 0
    assert parse_answer("0") == 0
    assert parse_answer("我今年13岁", strict=True) is None
    assert parse_answer("我有两种答案，12或13", strict=True) is None
    assert parse_answer("答案是十三", strict=True) == 13

    async def run() -> None:
        settings = Settings(send_greeting=False, voice_stream_reply=False, voice_trace=False)
        tools = ToolRegistry(settings, weather=StubWeather(), search=None)
        ws = FakeWS()
        asr = FixedASR("我要玩数学口算游戏")
        llm = FixedLLM("好。")
        session = ConnectionSession(
            websocket=ws,
            pipeline=AgentPipeline(settings, asr, llm, MockTTS(settings.sample_rate), tools=tools),
        )
        # Seed a deterministic first question: 5 + 8 = 13.
        await session.process_utterance(bytes(3200))
        quiz_state = tools._quiz._states[session.session_key]
        quiz_state.question = _Question(
            index=1, op="add", a=5, b=8, answer=13,
            expression="5 + 8", question="5 加 8 等于多少？", hint="先凑十再加三。"
        )
        # Hint must not increment wrong attempts.
        asr.text = "不要说答案，给个提示"
        await session.process_utterance(bytes(3200))
        assert tools.peek_quiz(session.session_key)["attempts"] == 0
        # Answering 13 advances to index 2 and increments score to 1.
        asr.text = "13"
        await session.process_utterance(bytes(3200))
        snap = tools.peek_quiz(session.session_key)
        assert snap["index"] == 2 and snap["correct_count"] == 1
        # Duplicate next in same turn must only advance once (2 -> 3, never 4).
        turn = TurnState(id=99, owner_key=session.session_key)
        session._turns[99] = turn
        r1, ok1, _ = await session._run_turn_tool(
            turn, tools, "math_quiz", {"action": "next"},
            assessment=assess_utterance("换一题"), transcript="换一题",
            settings=settings, allowed_names={"math_quiz"},
        )
        r2, ok2, _ = await session._run_turn_tool(
            turn, tools, "math_quiz", {"action": "next"},
            assessment=assess_utterance("换一题"), transcript="换一题",
            settings=settings, allowed_names={"math_quiz"},
        )
        assert ok1 and ok2 and r1 == r2
        session._commit_turn_state(turn, settings)
        assert tools.peek_quiz(session.session_key)["index"] == 3
        # Stop clears active game.
        asr.text = "结束游戏"
        await session.process_utterance(bytes(3200))
        assert tools.peek_quiz(session.session_key) is None
        # Concurrent session is completely isolated.
        tools._quiz.handle({"action": "start"}, "other-session")
        assert tools.peek_quiz(session.session_key) is None
        assert tools.peek_quiz("other-session")["active"] is True
        await session.cancel_tasks()
        await tools.aclose()

    asyncio.run(run())


# ---------------------------------------------------------------------------
# B04: Story content vs story mode
# ---------------------------------------------------------------------------

def test_b04_story_routes_to_content_not_scene() -> None:
    assert route_tool("讲个睡前故事") == ("get_culture_content", {"kind": "story"})
    assert route_tool("背一首静夜思") == ("get_culture_content", {"kind": "poem", "title": "静夜思"})
    assert route_tool("讲守株待兔") == ("get_culture_content", {"kind": "idiom", "title": "守株待兔"})
    assert route_tool("编一个小恐龙去月球的故事") is None


# ---------------------------------------------------------------------------
# B05 & C02: Real OpenAICompatibleLLM + dedup + finish_reason=length truncation
# ---------------------------------------------------------------------------

def test_b05_dedup_and_truncation_with_real_llm() -> None:
    async def run() -> None:
        settings = Settings(
            default_city="西安",
            send_greeting=False,
            voice_stream_reply=False,
            voice_trace=False,
            llm_api_key="test",
            llm_base_url="https://mock.local/v1/chat/completions",
            llm_model="test-model",
            tool_max_rounds=3,
        )
        weather = StubWeather(fail=RuntimeError("boom"))
        tools = ToolRegistry(settings, weather=weather, search=None)
        req_count = 0

        async def handler(request: httpx.Request) -> httpx.Response:
            nonlocal req_count
            req_count += 1
            body = json.loads(request.content)
            # First round: model asks for truncated tool call + valid duplicate weather call.
            if req_count == 1:
                return httpx.Response(200, json={
                    "choices": [{
                        "finish_reason": "tool_calls",
                        "message": {
                            "role": "assistant",
                            "content": "",
                            "tool_calls": [
                                {"id": "c1", "type": "function", "function": {"name": "get_weather", "arguments": '{"city":"西安","days":1}'}},
                                {"id": "c2", "type": "function", "function": {"name": "get_weather", "arguments": '{"broken'}},
                            ],
                        },
                    }]
                })
            # Second round: return truncated final text (finish_reason=length).
            if req_count == 2:
                # Malformed call c2 must never be sent unpaired back to provider!
                assert all(
                    len(m.get("tool_calls", [])) <= 1
                    for m in body["messages"] if m.get("role") == "assistant"
                )
                return httpx.Response(200, json={
                    "choices": [{
                        "finish_reason": "length",
                        "message": {"role": "assistant", "content": "有一只小兔子正在"},
                    }]
                })
            return httpx.Response(200, json={
                "choices": [{
                    "finish_reason": "stop",
                    "message": {"role": "assistant", "content": "完整回答。"},
                }]
            })

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            llm = OpenAICompatibleLLM(settings, client)
            ws = FakeWS()
            asr = FixedASR("今天天气怎么样")
            session = ConnectionSession(
                websocket=ws,
                pipeline=AgentPipeline(settings, asr, llm, MockTTS(settings.sample_rate), tools=tools),
            )
            await session.process_utterance(bytes(3200))
            await session.cancel_tasks()
            # Upstream weather failed once in direct route, then deduped on model retry -> 1 call total!
            assert len(weather.calls) == 1
            # Truncated answer must emit turn.error and must NOT be committed to history!
            assert any(e.get("type") == "turn.error" for e in ws.events)
            assert not any("有一只小兔子正在" in str(m.get("content", "")) for m in session.history)
            assert not any(e.get("type") == "turn.done" for e in ws.events)
            # Next turn succeeds cleanly.
            ws.events.clear()
            asr.text = "你好呀"
            await session.process_utterance(bytes(3200))
            await session.cancel_tasks()
            assert any(e.get("type") == "reply_text" and "完整回答" in e.get("text", "") for e in ws.events)
        await tools.aclose()

    asyncio.run(run())


# ---------------------------------------------------------------------------
# B06: Hot-enable tools after starting with tools_enabled=False
# ---------------------------------------------------------------------------

def test_b06_hot_enable_tools_and_weather_page_respects_disable(tmp_path) -> None:
    settings = Settings(
        data_dir=tmp_path,
        tools_enabled=False,
        mock_pipeline=False,
        llm_provider="openai",
    )
    from app.main import create_app
    from fastapi.testclient import TestClient

    app = create_app(settings)
    with TestClient(app):
        assert app.state.pipeline.tools is not None
        # Disabled at startup -> not offered to sessions.
        ws = FakeWS()
        session = ConnectionSession(websocket=ws, pipeline=app.state.pipeline)
        assert not (session.settings.tools_enabled)
        # Turn on at runtime -> available immediately on next turn without restart!
        settings.tools_enabled = True
        assert session.refresh_settings().tools_enabled is True
        assert app.state.pipeline.tools.specs(settings=session.settings)
        # Disable one tool -> removed immediately.
        settings.disabled_tools = ("get_weather",)
        names = {s["function"]["name"] for s in app.state.pipeline.tools.specs(settings=session.refresh_settings())}
        assert "get_weather" not in names


# ---------------------------------------------------------------------------
# C01: AdaptiveVAD endpointing for incomplete math & negation prefixes
# ---------------------------------------------------------------------------

def _tone_frames(ms: int) -> list[bytes]:
    return [
        struct.pack(
            "<320h",
            *[int(8000 * math.sin(2 * math.pi * 440 * (idx * 320 + i) / 16000)) for i in range(320)],
        )
        for idx in range(ms // 20)
    ]


def _silence_frames(ms: int) -> list[bytes]:
    return [bytes(640) for _ in range(ms // 20)]


def test_c01_incomplete_math_and_negation_endpointing() -> None:
    for text in ("二加", "100减去", "二乘以", "一百除以"):
        assert is_incomplete(text), text
        vad = AdaptiveVAD(Settings())
        for f in _tone_frames(400):
            vad.process(f)
        vad.note_text(text)
        for f in _silence_frames(740):
            assert vad.process(f).event is None
        end = vad.process(bytes(640))
        assert (end.event, end.silence_ms, end.reason) == ("end", 760, "silence_slow"), text

    # Continuing after 400 ms pause merges into one single commit.
    vad = AdaptiveVAD(Settings())
    for f in _tone_frames(400):
        vad.process(f)
    vad.note_text("二乘以")
    for f in _silence_frames(400):
        assert vad.process(f).event is None
    for f in _tone_frames(200):
        assert vad.process(f).event is None
    vad.note_text("二乘以三")
    ends = [r for f in _silence_frames(300) if (r := vad.process(f)).event == "end"]
    assert len(ends) == 1

    # Ordinary words ending in 加/除夕 must NOT wait 760 ms.
    for text in ("参加", "增加", "除夕"):
        assert not is_incomplete(text), text
        d = decide_end(
            silence_ms=300, voiced_ms=400, text=text, sentence_end=False,
            min_speech_ms=120, short_end_ms=220, end_ms=300, slow_end_ms=760,
        )
        assert d.should_end and d.reason == "silence", text

    # Negation prefixes wait 520 ms.
    for text in ("不用", "先别"):
        d_early = decide_end(
            silence_ms=300, voiced_ms=400, text=text, sentence_end=False,
            min_speech_ms=120, short_end_ms=220, end_ms=300, slow_end_ms=760,
        )
        assert not d_early.should_end, text
        d_ok = decide_end(
            silence_ms=520, voiced_ms=400, text=text, sentence_end=False,
            min_speech_ms=120, short_end_ms=220, end_ms=300, slow_end_ms=760,
        )
        assert d_ok.should_end and d_ok.reason == "hesitation", text


# ---------------------------------------------------------------------------
# C02: Clause queue full marks turn truncated
# ---------------------------------------------------------------------------

def test_c02_clause_queue_full_marks_truncated() -> None:
    settings = Settings(tts_reply_clause_limit=4)
    turn = TurnState(id=7)

    class DummyTTS:
        async def stream(self, _text, **_kwargs):
            yield bytes(640)

    reply = StreamingReply(FakeWS(), turn, settings, DummyTTS())
    for i in range(6):
        reply.on_delta(f"这是第{i}句话。")
    assert reply.truncated is True
    assert turn.truncated is True
    assert turn.early_blocked == "clause_queue_full"
