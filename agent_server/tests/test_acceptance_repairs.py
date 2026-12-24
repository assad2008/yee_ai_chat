"""Phase 1–3 acceptance checks using isolated profiles, devices and providers."""
import asyncio
import datetime as dt
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import test_phase2_learning as learning
import test_phase3_personal as personal
from test_mixed_control import make_session, replies

from app.agent.dialogue_preview import run_dialogue_preview, run_dialogue_preview_sequence
from app.agent.mixed_intent import split_control_content
from app.agent.router import decide_route
from app.api.routes import websocket
from app.api.routes.admin_profiles import _reset_live_sessions
from app.core.diagnostics import TurnDiagnosticsStore
from app.core.runtime_settings import RuntimeSettingsStore
from app.core.settings import Settings
from app.services.llm import LLMAnswer
from app.services.voice.turn_manager import TurnState


def preview(*texts, **options):
    result = asyncio.run(run_dialogue_preview_sequence(
        list(texts), Settings(default_city="西安", **options),
    ))
    return result["turns"]


def test_negative_and_narrative_lesson_phrases_are_not_permission():
    for text in (
        "我今天做了五道题", "我想知道五道口算题有什么用", "不要给我出五道题",
        "给我出五道语文题", "别开始成语接龙", "如果我说开始英语点餐会怎样", "不想复习错题",
    ):
        assert decide_route(text).tool_name is None, text


def test_continuation_is_not_a_new_quiz_and_confirmation_expires():
    rows = preview(
        "来五道二十以内的加法题", "下一题", "换一题", "再加两道", "下一道题",
        "换成乘法", {"text": "好", "simulate": {"advance_clock_s": 90}},
        "换成乘法", "我只想说说，不要建议", "好", "我不想学数学了",
    )
    assert [r["quiz_after"]["index"] for r in rows[:5]] == [1, 2, 3, 3, 4]
    assert rows[4]["quiz_after"]["total"] == 7
    assert rows[6]["reason_code"] == "pending_invalid"
    assert rows[9]["quiz_after"] == rows[4]["quiz_after"]
    assert rows[-1]["quiz_after"] is None
    calc = preview("二加四", {"text": "再加四", "simulate": {"advance_clock_s": 120}})
    assert calc[1]["tool_calls_count"] == 0


def test_model_cannot_start_stateful_tools_and_interruption_cannot_advance():
    async def run():
        session, tools, ws, model = make_session("我想听听你的看法")
        calls = []

        async def attempt(messages, specs, runner, **kwargs):
            for name in ("math_quiz", "idiom_game"):
                assert name not in {spec["function"]["name"] for spec in specs}
                result = await runner(name, {"action": "start"})
                calls.append(json.loads(result)["reason"])
            return LLMAnswer("好的。")

        model.chat_with_tools = attempt
        try:
            await session.process_utterance(bytes(3200))
            assert calls == ["tool_not_allowed", "tool_not_allowed"]
            assert not tools.peek_quiz(session.session_key)
            assert not tools.peek_activities(session.session_key)
            session.pipeline.asr.text = "开始口算"
            await session.process_utterance(bytes(3200))
            original = tools.peek_quiz(session.session_key)
            session.pipeline.asr.text = "跳过"
            turn = TurnState(id=3, committed_at=time.monotonic(), forced=True, reason="max_duration")
            await session.process_utterance(bytes(3200), turn=turn)
            assert "重新说" in replies(ws)[-1]
            assert original and tools.peek_quiz(session.session_key) == original
        finally:
            await session.cancel_tasks()
            await tools.aclose()

    asyncio.run(run())


def test_mixed_guard_checks_last_clause_and_conditional_receipt():
    for text in ("音量调到三十，再讲故事，算了别调了", "音量调到三十，再讲故事，再关屏"):
        row = preview(text)[0]
        assert row["reason_code"] == "mixed_control_guard"
        assert row["device_commit"]["simulated_commands"] == 0
    for text in ("音量调到三十，成功后再开始口算", "先把音量调小一点再讲故事",
                 "把音量调小一点，调小了再讲故事，别吵醒人"):
        assert split_control_content(text).requires_control_success
        row = preview({"text": text, "simulate": {"device_timeout": True}})[0]
        assert row["device_commit"]["simulated_commands"] == 1
        assert not row["tool_calls"] and row["quiz_after"] is None
        assert "确认" in row["reply"] and "预演" not in row["reply"]
    request = split_control_content("音量调到三十，再讲个故事，主角叫小明")
    assert "小明" in request.content_text


def test_mixed_quiz_speaks_committed_question_and_confirms_once():
    rows = preview("音量调到三十，再开始口算", "音量调到三十，再换成乘法", "好", "好")
    assert rows[0]["quiz_after"]["question"] in rows[0]["reply"]
    assert rows[0]["version_after"] == rows[1]["version_after"]
    assert rows[2]["quiz_after"]["topic"] == "mul"
    assert rows[2]["version_after"] == rows[3]["version_after"]


def test_paused_activity_can_be_resumed_by_name():
    async def run():
        session, tools, ws, asr, *_ = learning.make_learning_session()
        try:
            for text in ("开始成语接龙，从一心一意开始", "意气风发", "先暂停", "开始英语点餐"):
                await learning.say(session, asr, ws, text)
            state = tools.peek_activities(session.session_key)
            assert state["idiom"]["paused"] and "english" in state
            await learning.say(session, asr, ws, "先暂停")
            assert not tools.peek_activities(session.session_key)["english"]["paused"]
            await learning.say(session, asr, ws, "继续成语接龙")
            resumed = tools.peek_activities(session.session_key)
            assert set(resumed) == {"idiom"}
            assert resumed["idiom"]["activity_id"] == state["idiom"]["activity_id"]
            assert resumed["idiom"]["score"] == 1 and not resumed["idiom"]["paused"]
        finally:
            await session.cancel_tasks()
            await tools.aclose()

    asyncio.run(run())


def test_weather_clauses_and_dates_do_not_leak_into_other_tasks():
    rows = preview(
        "明日西安下雨吗，穿什么", "明天是星期几呢", "今天北京天气和明天上海天气怎么样",
        "查北京明天的天气再算一下5加6", "今天西安有天气预警吗", "给我讲一个下雨天的故事",
        "西安昨天的天气怎么样，穿什么", "明天西安紫外线强吗", "查下天气再算二加四",
        "明天西安天气和今天北京空气质量",
    )
    assert "明天" in rows[0]["reply"] and rows[0]["tool_calls_count"] == 1
    assert "星期" in rows[1]["reply"] and rows[1]["reason_code"] == "get_current_datetime"
    assert rows[2]["reply"].index("今天") < rows[2]["reply"].index("北京") < rows[2]["reply"].index("明天")
    assert "上海" in rows[2]["reply"]
    assert "11" in rows[3]["reply"] and rows[3]["tool_calls_count"] == 2
    assert rows[4]["reason_code"] == "get_weather_warning"
    assert rows[5]["reason_code"] == "creative_story"
    assert all(not row["tool_calls"] for row in rows[5:8])
    assert "6" in rows[8]["reply"] and rows[8]["tool_calls_count"] == 2
    assert [(n["city"], n["name"]) for n in rows[9]["needs"]] == [("西安", "weather"), ("北京", "air_quality")]
    result = run_dialogue_preview("今天北京天气和明天上海天气怎么样", Settings())
    assert len(result["arguments"]["calls"]) == 2


def test_invalid_forecast_keeps_only_the_requested_location():
    import test_query_plan as queries

    async def run():
        weather = queries.PlanWeather(city_override="北京")
        s, t, ws, asr, _ = queries.make_session(weather, "明天上海下雨吗，穿什么")
        try:
            await s.process_utterance(bytes(3200))
            assert s._weather_ctx["city"] == "上海"
            assert not s._weather_ctx["validated"]
            assert "北京" not in str(s._weather_ctx)
            asr.text = "那后天呢"
            await s.process_utterance(bytes(3200))
            assert s._weather_ctx["city"] == "上海" and s._weather_ctx["days"] == 3
        finally:
            await s.cancel_tasks()
            await t.aclose()

    asyncio.run(run())


def test_model_weather_rejects_wrong_city_day_and_missing_forecast():
    async def run():
        session, tools, *_ = make_session("")
        settings = Settings(default_city="西安")
        today = tools.now(settings).date()
        row = {"date": str(today + dt.timedelta(days=1)), "weather": "晴", "min_c": 1, "max_c": 2}
        try:
            for text, name, city, data in (
                ("明天西安天气", "get_weather", "北京", {"forecast": [row]}),
                ("大后天西安天气", "get_weather", "西安", {"forecast": []}),
                ("明天西安穿什么", "get_life_index", "西安", {"indices": [{"date": str(today), "type": 3, "text": "晴"}]}),
                ("今天西安穿什么", "get_life_index", "西安", {"indices": [{"date": "2000-01-01", "type": 3, "text": "晴"}]}),
                ("今天西安有天气预警吗", "get_weather_warning", "北京", {"warnings": []}),
            ):
                valid, raw = session._check_model_tool_result(
                    name, {"city": city}, json.dumps({"city": city, **data}), transcript=text, settings=settings,
                )
                assert not valid and json.loads(raw)["code"] == "invalid_result"
        finally:
            await session.cancel_tasks()
            await tools.aclose()

    asyncio.run(run())


def test_rollback_switch_and_diagnostic_detail(tmp_path):
    settings = Settings()
    store = RuntimeSettingsStore(tmp_path / "settings.json")
    store.update(settings, {"query_plan_enabled": False})
    restored = Settings()
    store.load(restored)
    assert restored.query_plan_enabled is False
    row = preview("今天西安天气和空气质量怎么样", query_plan_enabled=False)[0]
    assert row["tool_calls_count"] == 1 and "单独问" in row["reply"]
    assert [n["status"] for n in row["needs"]] == ["ok", "plan_disabled"]
    trace = TurnDiagnosticsStore(tmp_path / "traces.db")
    trace.init()
    trace.record_sync({"turn_id": "phase-test", "query_needs": [
        {**n, "message": "不可存储", "arguments": "不可存储"} for n in row["needs"]
    ]})
    assert trace.get_turn("phase-test")["query_needs"] == row["needs"]


def test_profile_deletion_requires_explicit_same_owner_consent(tmp_path):
    async def run():
        db = personal._store(tmp_path)
        aid = personal._profile(db, "甲")["id"]
        db.activate_binding(aid, device_id="simA", ttl_s=7200)
        s, t, weather, _, say = personal._make_session(db, device_id="simA")
        try:
            for text in ("记住我喜欢航天", "以后叫我晨晨", "记住以后回答简短", "以后不要再记这个"):
                await say(text)
            assert set(db.list_preferences(aid)) == {"likes", "nickname"}
            db.record_attempt(aid, "math", "q1", "incorrect")
            for text in ("不要清空我的学习记录", "怎么清空我的学习记录", "如果我说清空我的学习记录会怎样",
                         "别删除我的称呼", "不要帮我记一下打篮球", "周一第一节是什么课", "星期三第二节上什么课"):
                await say(text)
                assert s._pending_action is None
            assert not db.list_schedule_items(aid)
            assert len(db.list_attempts(aid)) == 1
            assert "确定" in await say("清空我的偏好")
            await say("算了")
            await say("清空我的偏好")
            await say("开始吧")
            assert set(db.list_preferences(aid)) == {"likes", "nickname"}
            await say("清空我的偏好")
            s._clock_offset += 90
            await say("确认清除")
            assert len(db.list_preferences(aid)) == 2
            await say("清空我的偏好")
            await say("确认清除")
            assert not db.list_preferences(aid) and len(db.list_attempts(aid)) == 1
            s.pipeline.settings.disabled_tools = ("get_weather",)
            await say("播报今天的安排")
            s.pipeline.settings.disabled_tools = ()
            s.pipeline.settings.tools_enabled = False
            await say("播报今天的安排")
            assert not weather.calls
        finally:
            await personal._close_session(s, t)

    asyncio.run(run())


def test_rebind_cancels_old_profile_even_if_model_returns_late(tmp_path):
    async def run():
        db = personal._store(tmp_path)
        aid = personal._profile(db, "甲")["id"]
        bid = personal._profile(db, "乙")["id"]
        db.activate_binding(aid, device_id="simA", ttl_s=7200)
        s, t, _, model, say = personal._make_session(db, device_id="simA")
        entered = asyncio.Event()
        release = asyncio.Event()

        async def delayed(messages, *args, **kwargs):
            assert "航天" in messages[0]["content"]
            entered.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                pass
            return LLMAnswer("你喜欢航天。")

        async def chat(*args, **kwargs):
            return (await delayed(*args, **kwargs)).text

        try:
            await say("记住我喜欢航天")
            model.chat_with_tools, model.chat = delayed, chat
            task = asyncio.create_task(say("聊聊我的爱好吧"))
            await asyncio.wait_for(entered.wait(), 3)
            db.activate_binding(bid, device_id="simA", ttl_s=3600)
            live = {s.session_key: {"session": s, "device_id": "simA"}}
            req = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(live_sessions=live)))
            assert _reset_live_sessions(req, device_id="simA") == 1
            release.set()
            assert not await task
            assert not s._last_reply_text and len(s.history) == 1
            assert "航天" not in await say("我喜欢什么")
        finally:
            release.set()
            await personal._close_session(s, t)

    asyncio.run(run())


def test_websocket_disconnect_after_owner_key_rotation(monkeypatch):
    state = SimpleNamespace(settings=Settings(), devices=None, pipeline=None, live_sessions={})
    ws = SimpleNamespace(app=SimpleNamespace(state=state), client=None, query_params={}, headers={}, accept=AsyncMock())

    class RotatingSession:
        def __init__(self, **kwargs):
            self.session_key = "initial"

        async def run(self):
            assert self.session_key in state.live_sessions
            self.session_key = "rotated"

    monkeypatch.setattr(websocket, "ConnectionSession", RotatingSession)
    monkeypatch.setattr(websocket, "authenticate_device", lambda *args: (None, None))
    asyncio.run(websocket.websocket_endpoint(ws))
    assert not state.live_sessions and not state.active_sessions
