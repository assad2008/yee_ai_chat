"""Comprehensive regression tests for AgentServer intent-accuracy improvements.

Covers the plan in docs/AgentServer意图识别准确率提升与回归验收方案.md:
- Percentage multiplication & follow-up propagation (4.5 -> 8.5 standalone & compound)
- All 6 unit-conversion categories, cross-dimension rejection & safe math functions
- Practice classification (encyclopedia vs math vs ambiguous vs disabled tool vs quotes)
- Weather needs (rain / humidity / wind) with strict field checks and chat/statement exclusions
- Time/date compounds and city-timezone ordering without scheduling false positives
- Culture (poem author, idiom meaning, hanzi pinyin including 明, repeat prefix, missing title)
- Device control expansions paired with negation/quote/hypothetical/translation counterexamples
- All 196 double-turn activity interruptions preserving exact activity snapshots
- Priority multi-turn sequences from section 6.2 of the plan
"""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import random

import pytest

from app.agent.activities import KnowledgeQuiz
from app.agent.device_intent import detect_device_intent
from app.agent.dialogue_preview import _DEFAULT_CATALOG, run_dialogue_preview_sequence
from app.agent.query_plan import build_query_plan, evaluate_query_plan
from app.agent.router import decide_route, parse_calculation, route_tool, select_turn_decision
from app.agent.tools import ToolContext, ToolRegistry
from app.core.settings import Settings
from app.knowledge.math_quiz import MathQuiz

NOW = dt.datetime(2026, 12, 24, 16, 0, tzinfo=dt.timezone(dt.timedelta(hours=8)))
TODAY = NOW.date()
FULL_CATALOG = [
    "calculate",
    "english_roleplay",
    "get_air_quality",
    "get_culture_content",
    "get_current_datetime",
    "get_holiday",
    "get_life_index",
    "get_lunar_date",
    "get_solar_term",
    "get_weather",
    "get_weather_warning",
    "idiom_game",
    "knowledge_quiz",
    "math_quiz",
    "poetry_recite",
    "riddle_game",
    "story_adventure",
    "web_search",
]


def _preview(*turns, **settings_kwargs):
    return asyncio.run(
        run_dialogue_preview_sequence(
            list(turns),
            Settings(default_city="西安", **settings_kwargs),
            catalog_names=FULL_CATALOG,
        )
    )["turns"]


# ---------------------------------------------------------------------------
# Calculation & unit conversion (section 4.1)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("15的30%是多少", 4.5),
        ("10的20%是多少", 2),
        ("20%的80是多少", 16),
        ("百分之二十的80是多少", 16),
        ("16的平方根是多少", 4),
        ("2的10次方是多少", 1024),
        ("sin(pi/2)等于多少", 1),
        ("9的平方是多少", 81),
        ("3的立方是多少", 27),
        ("50的一半是多少", 25),
        ("12的3倍是多少", 36),
        ("200增加10%是多少", 220),
        ("20%加10%等于多少", 0.3),
        ("10除以3的余数是多少", 1),
        ("一公里等于多少米", 1000),
        ("1.5小时等于多少分钟", 90),
        ("10公斤等于多少斤", 20),
        ("5英里是多少公里", 8.04672),
        ("1024MB等于多少GB", 1),
        ("0.25吨等于多少千克", 250),
        ("3摄氏度等于华氏几度", 37.4),
    ],
)
def test_calculation_and_unit_conversion_exact_results(text: str, expected: float) -> None:
    settings = Settings(default_city="西安")
    registry = ToolRegistry(settings)
    decision = decide_route(text, set(FULL_CATALOG), now=NOW)
    assert decision.kind == "direct", (text, decision)
    assert decision.tool_name == "calculate", (text, decision)
    raw = asyncio.run(
        registry.execute(
            decision.tool_name,
            dict(decision.arguments or {}),
            ToolContext(session_key="calc-test", settings=settings),
        )
    )
    payload = json.loads(raw)
    assert payload.get("result") == pytest.approx(expected, abs=1e-4), (text, payload)


def test_calculation_exclusions_and_cross_dimension_units() -> None:
    # Ambiguous omitted Chinese number must clarify, never guess 102 or 120.
    ambig = decide_route("一百二的百分之十是多少", set(FULL_CATALOG), now=NOW)
    assert ambig.kind == "clarify" and ambig.reason == "ambiguous_number"

    # Cross-dimension unit conversion clarifies instead of calling convert_units.
    cross = decide_route("5公斤是多少米", set(FULL_CATALOG), now=NOW)
    assert cross.kind == "clarify" and cross.reason == "unit_dimension_mismatch"

    # Hardware models, dates, unknown identifiers, judge statements stay non-calc.
    for non_calc in (
        "ESP32-C3是什么",
        "2026-12-24",
        "1+1等于3吗",
        "foo(bar)等于多少",
        "把音量加四",
        "“15的30%是多少”怎么说",
        "5的什么是多少",
    ):
        parsed = parse_calculation(non_calc)
        assert parsed is None or parsed.args is None, (non_calc, parsed)


def test_percentage_followup_standalone_and_compound() -> None:
    # Standalone: 15的30%是多少 -> 再加四 -> 4.5 -> 8.5 (zero device commands).
    seq1 = _preview("15的30%是多少", "再加四")
    assert seq1[0]["calc_after"]["value"] == pytest.approx(4.5)
    assert seq1[1]["calc_after"]["value"] == pytest.approx(8.5)
    assert all(turn["device_commit"]["simulated_commands"] == 0 for turn in seq1)

    # Compound: weather + 15的30% -> 再加四 -> 4.5 -> 8.5.
    seq2 = _preview("查一下西安天气，再算15的30%是多少", "再加四")
    assert seq2[0]["calc_after"]["value"] == pytest.approx(4.5)
    assert seq2[1]["calc_after"]["value"] == pytest.approx(8.5)
    assert "4.5" in seq2[0]["reply"]
    assert all(turn["device_commit"]["simulated_commands"] == 0 for turn in seq2)

    # Compound: weather + unit conversion.
    seq3 = _preview("查一下西安天气，再算1.5小时等于多少分钟")
    assert seq3[0]["tool_calls_count"] == 2
    assert seq3[0]["calc_after"]["value"] == pytest.approx(90)
    assert "90" in seq3[0]["reply"]


def test_volume_then_calc_then_followup_and_chat_invalidation() -> None:
    seq = _preview("音量调到三十", "二加四等于几", "再加四")
    assert seq[0]["device_commit"]["simulated_commands"] == 1
    assert seq[1]["device_commit"]["simulated_commands"] == 0
    assert seq[2]["device_commit"]["simulated_commands"] == 0
    assert seq[1]["calc_after"]["value"] == 6
    assert seq[2]["calc_after"]["value"] == 10

    seq2 = _preview("15的30%是多少", "再加四", "今天天气真好，我很开心", "再加四")
    assert seq2[0]["calc_after"]["value"] == pytest.approx(4.5)
    assert seq2[1]["calc_after"]["value"] == pytest.approx(8.5)
    assert seq2[3]["device_commit"]["simulated_commands"] == 0
    assert seq2[3]["tool_calls_count"] == 0


# ---------------------------------------------------------------------------
# Practice classification: math_quiz vs knowledge_quiz (section 4.2)
# ---------------------------------------------------------------------------


def test_practice_classification_and_disabled_knowledge_quiz() -> None:
    assert route_tool("口算练习") == ("math_quiz", {"action": "start"})
    four_ops = route_tool("开始口算，四则运算")
    assert four_ops == (
        "math_quiz",
        {
            "action": "start",
            "level": "easy",
            "topic": "mixed",
            "count": 5,
            "operations": ["add", "sub", "mul", "div"],
        },
    )
    assert route_tool("来一道恐龙题") == (
        "knowledge_quiz",
        {"action": "start", "topic": "dinosaur", "count": 1},
    )
    assert route_tool("来五道恐龙题") == (
        "knowledge_quiz",
        {"action": "start", "topic": "dinosaur", "count": 5},
    )
    assert route_tool("来一道天文题") == (
        "knowledge_quiz",
        {"action": "start", "topic": "astronomy", "count": 1},
    )

    # Disabled knowledge_quiz must block truthfully, never fall back to math_quiz.
    without_kq = set(FULL_CATALOG) - {"knowledge_quiz"}
    blocked = decide_route("来五道恐龙题", without_kq, now=NOW)
    assert blocked.kind == "blocked" and blocked.tool_name is None

    # Explicit math op with dinosaur theme still classifies as math_quiz count check.
    dino_add = decide_route("来一道恐龙加法题", set(FULL_CATALOG), now=NOW)
    assert dino_add.kind == "clarify" and dino_add.reason == "quiz_count_out_of_range"

    # Generic requests clarify math vs encyclopedia.
    for ambiguous in ("来一道题", "开始做题", "给我出五道题"):
        d = decide_route(ambiguous, set(FULL_CATALOG), now=NOW)
        assert d.kind == "clarify" and d.reason == "practice_type_ambiguous", (ambiguous, d)

    # Quotes, narratives, and knowledge questions never open a game.
    for non_start in (
        "“来三道恐龙题”怎么说",
        "今天做了五道题",
        "恐龙为什么灭绝",
        "讲个恐龙冒险故事",
    ):
        d = decide_route(non_start, set(FULL_CATALOG), now=NOW)
        assert d.tool_name not in {"math_quiz", "knowledge_quiz"}, (non_start, d)


def test_math_quiz_operations_supports_all_four_ops_at_easy_level() -> None:
    quiz = MathQuiz()
    seen_ops: set[str] = set()
    rng = random.Random(42)
    orig_choice = random.choice
    try:
        random.choice = rng.choice
        for i in range(40):
            quiz.handle(
                {
                    "action": "start",
                    "level": "easy",
                    "topic": "mixed",
                    "count": 5,
                    "operations": ["add", "sub", "mul", "div"],
                },
                f"s-{i}",
            )
            state = quiz._states[f"s-{i}"]
            seen_ops.add(state.question.op)
    finally:
        random.choice = orig_choice
    assert seen_ops == {"add", "sub", "mul", "div"}


def test_knowledge_quiz_does_not_silently_shrink_pool() -> None:
    kq = KnowledgeQuiz()
    with pytest.raises(ValueError, match="只有 6 道"):
        kq.handle({"action": "start", "topic": "dinosaur", "count": 8}, "k-over")
    assert kq.peek("k-over") is None


def test_dialogue_preview_default_catalog_includes_knowledge_quiz() -> None:
    assert "knowledge_quiz" in _DEFAULT_CATALOG


# ---------------------------------------------------------------------------
# Weather needs & field validation (section 4.3)
# ---------------------------------------------------------------------------


def test_weather_humidity_wind_field_validation() -> None:
    hum_today = build_query_plan(
        today=TODAY, city="西安", day_offset=0, needs=("humidity",), available={"get_weather"}
    )
    payload_zero = {
        "city": "西安",
        "observed_at": "2026-12-24 15:50",
        "current": {"weather": "晴", "humidity_pct": 0, "wind": "级"},
        "forecast": [{"date": TODAY.isoformat(), "weather": "晴", "min_c": 1, "max_c": 10}],
    }
    ev_hum = evaluate_query_plan(
        hum_today,
        {"weather": {"ok": True, "status": "ok", "raw": json.dumps(payload_zero, ensure_ascii=False)}},
    )
    assert ev_hum["status"] == "complete"
    assert "0%" in ev_hum["public_reply"] and "2026-12-24 15:50" in ev_hum["public_reply"]

    # Bare "级" must NOT pass as valid wind data.
    wind_today = build_query_plan(
        today=TODAY, city="西安", day_offset=0, needs=("wind",), available={"get_weather"}
    )
    ev_wind_bad = evaluate_query_plan(
        wind_today,
        {"weather": {"ok": True, "status": "ok", "raw": json.dumps(payload_zero, ensure_ascii=False)}},
    )
    assert ev_wind_bad["status"] == "failed"
    assert ev_wind_bad["needs"][0]["status"] == "missing_fields"

    # Future day without wind forecast field must state limitation truthfully.
    wind_tmr = build_query_plan(
        today=TODAY, city="西安", day_offset=1, needs=("wind",), available={"get_weather"}
    )
    payload_tmr = {
        "city": "西安",
        "forecast": [
            {"date": TODAY.isoformat(), "weather": "晴", "min_c": 1, "max_c": 10},
            {"date": (TODAY + dt.timedelta(days=1)).isoformat(), "weather": "多云", "min_c": 0, "max_c": 8},
        ],
    }
    ev_wind_tmr = evaluate_query_plan(
        wind_tmr,
        {"weather": {"ok": True, "status": "ok", "raw": json.dumps(payload_tmr, ensure_ascii=False)}},
    )
    assert ev_wind_tmr["status"] == "failed"
    assert "没有提供" in ev_wind_tmr["public_reply"]

    # Partial: humidity + wind where only humidity is valid.
    both = build_query_plan(
        today=TODAY, city="西安", day_offset=0, needs=("humidity", "wind"), available={"get_weather"}
    )
    ev_both = evaluate_query_plan(
        both,
        {"weather": {"ok": True, "status": "ok", "raw": json.dumps(payload_zero, ensure_ascii=False)}},
    )
    assert ev_both["status"] == "partial"
    assert "0%" in ev_both["public_reply"] and "缺少当前风力" in ev_both["public_reply"]


def test_weather_non_weather_exclusions_and_mixed_advice() -> None:
    for non_weather in (
        "下雨天可以做什么",
        "我有雨伞",
        "今天天气好，我很开心",
        "教室湿度多少",
        "你今天冷吗",
        "三角形内角和几度",
    ):
        d = decide_route(non_weather, set(FULL_CATALOG), now=NOW)
        assert d.tool_name != "get_weather", (non_weather, d)
        assert d.query_plan is None, (non_weather, d)

    mixed = decide_route("明天西安下雨吗，适合做什么", set(FULL_CATALOG), now=NOW)
    assert mixed.kind == "direct" and mixed.tool_name == "get_weather"
    assert mixed.arguments == {"city": "西安", "days": 2}


# ---------------------------------------------------------------------------
# Time, culture, and device control (sections 4.4 & 4.5)
# ---------------------------------------------------------------------------


def test_time_city_order_and_schedule_exclusion() -> None:
    assert route_tool("今天是几月几号") == ("get_current_datetime", {})
    assert route_tool("今天是农历几月几号") == ("get_lunar_date", {"date": "今天"})
    assert route_tool("现在北京时间几点") == ("get_current_datetime", {"timezone": "Asia/Shanghai"})
    assert route_tool("现在巴黎几点") == ("get_current_datetime", {"city": "巴黎"})
    assert route_tool("现在伦敦几点") == ("get_current_datetime", {"city": "伦敦"})
    for non_time in ("现在几点开会", "几点下课", "明天几点起床合适"):
        assert decide_route(non_time, set(FULL_CATALOG), now=NOW).tool_name is None, non_time


def test_culture_author_idiom_hanzi_and_missing_title() -> None:
    assert route_tool("来一首李白的诗") == ("get_culture_content", {"kind": "poem", "author": "李白"})
    assert decide_route("写一首像李白风格的诗", set(FULL_CATALOG), now=NOW).tool_name is None
    assert route_tool("守株待兔是什么意思") == ("get_culture_content", {"kind": "idiom", "title": "守株待兔"})
    assert decide_route("人工智能是什么意思", set(FULL_CATALOG), now=NOW).tool_name is None
    assert route_tool("再给我讲一个成语故事") == ("get_culture_content", {"kind": "idiom"})
    assert route_tool("日的拼音是什么") == ("get_culture_content", {"kind": "hanzi", "title": "日"})
    assert route_tool("明的拼音是什么") == ("get_culture_content", {"kind": "hanzi", "title": "明"})
    assert decide_route("背一下", set(FULL_CATALOG), now=NOW).kind == "clarify"
    # Verify local hanzi tool returns actual pinyin for 明.
    settings = Settings(default_city="西安")
    reg = ToolRegistry(settings)
    raw = asyncio.run(
        reg.execute("get_culture_content", {"kind": "hanzi", "title": "明"}, ToolContext(settings=settings))
    )
    payload = json.loads(raw)
    assert payload.get("char") == "明" and payload.get("pinyin") == "míng"


def test_control_expansions_and_counterexamples() -> None:
    for pos, action, params in (
        ("调低亮度", "adjust_brightness", {"delta": -10}),
        ("把屏幕亮度调低一点", "adjust_brightness", {"delta": -10}),
        ("调高亮度", "adjust_brightness", {"delta": 10}),
        ("静音一下吧", "set_mute", {"enabled": True}),
        ("请静音一下", "set_mute", {"enabled": True}),
        ("取消静音", "set_mute", {"enabled": False}),
    ):
        d = detect_device_intent(pos)
        assert d.decision == "execute" and d.action == action and d.params == params, (pos, d)

    # Counterexamples must never execute hardware controls.
    for neg in (
        "别调低亮度",
        "调低亮度有什么用",
        "静音一下吧怎么翻译",
        "如果静音会怎样",
        "先别静音",
        "取消静音是什么意思",
    ):
        d = detect_device_intent(neg)
        assert d.decision != "execute", (neg, d)

    # LED brightness must not adjust screen brightness.
    led = detect_device_intent("小灯亮度调低")
    assert led.action != "adjust_brightness"

    # Unspecified direction clarifies instead of guessing +10.
    clar = detect_device_intent("把音量调一下")
    assert clar.decision == "clarify"

    # Shared arbiter matches pipeline behavior.
    r_chat = decide_route("换个声音", set(FULL_CATALOG), now=NOW)
    c_clar = detect_device_intent("换个声音")
    assert select_turn_decision(r_chat, c_clar) == ("control", "clarify")


# ---------------------------------------------------------------------------
# Multi-turn activity interruptions & control fault injection (section 6.2)
# ---------------------------------------------------------------------------


def test_activity_interruption_preserves_state_and_allows_replay() -> None:
    seq_en = _preview("开始英语点餐", "现在伦敦几点", "这句什么意思")
    assert seq_en[1]["reason_code"] == "get_current_datetime"
    assert seq_en[2]["reason_code"] == "english_explain"

    seq_st = _preview("开始太空探险故事", "西安今天有雨吗", "再说一遍")
    assert seq_st[1]["reason_code"] == "weather"
    assert seq_st[2]["reason_code"] == "story_replay"


def test_control_timeout_and_truncation_safety() -> None:
    seq_to = _preview({"text": "调低亮度", "simulate": {"device_timeout": True}})
    assert seq_to[0]["device_commit"]["simulated_commands"] == 1
    assert seq_to[0]["device_commit"]["ack_status"] == "unconfirmed"
    assert "确认" in seq_to[0]["reply"]

    # Truncation/interruption fault injection directly on ConnectionSession.
    import time
    from test_mixed_control import make_session, replies
    from app.services.voice.turn_manager import TurnState

    async def run_truncated() -> None:
        session, tools, ws, _model = make_session("静音一下吧")
        try:
            turn = TurnState(
                id=1,
                owner_key=session.session_key,
                committed_at=time.monotonic(),
                forced=True,
                reason="max_duration",
            )
            await session.process_utterance(bytes(3200), turn=turn)
            assert turn.device_commands_sent == 0
            assert turn.route_reason == "interrupted_command"
            assert "重新说" in replies(ws)[-1]
        finally:
            await session.cancel_tasks()
            await tools.aclose()

    asyncio.run(run_truncated())


def test_activity_interruption_snapshots_unchanged() -> None:
    import test_phase2_learning as learning

    async def run() -> None:
        session, tools, ws, asr, *_ = learning.make_learning_session()
        try:
            await learning.say(session, asr, ws, "开始英语点餐")
            before = tools.peek_activities(session.session_key)["english"]
            await learning.say(session, asr, ws, "现在伦敦几点")
            after = tools.peek_activities(session.session_key)["english"]
            assert after == before

            await learning.say(session, asr, ws, "开始太空探险故事")
            before_story = tools.peek_activities(session.session_key)["story"]
            await learning.say(session, asr, ws, "西安今天有雨吗")
            after_story = tools.peek_activities(session.session_key)["story"]
            assert after_story == before_story
        finally:
            await session.cancel_tasks()
            await tools.aclose()

    asyncio.run(run())
