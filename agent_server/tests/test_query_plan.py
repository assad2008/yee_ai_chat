"""Stage-1 routing, date/location validation and read-only query plans (R03–R05, R07–R09)."""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import time

import pytest

from app.agent.query_plan import (
    build_query_plan,
    evaluate_query_plan,
    place_matches,
)
from app.agent.router import decide_route, route_tool
from app.agent.tools import ToolRegistry as _ToolRegistry
from app.core.settings import Settings
from app.services import pipeline as pipeline_module
from app.services.llm import LLMAnswer
from app.services.pipeline import AgentPipeline, ConnectionSession
from app.services.voice.turn_manager import TurnState

TODAY = dt.date(2026, 12, 22)
NOW = dt.datetime(2026, 12, 22, 10, 0, tzinfo=dt.timezone(dt.timedelta(hours=8)))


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


class FastTTS:
    """One 20 ms PCM frame; avoids real-time playback pacing in timing assertions."""

    async def stream(self, _text: str, **_kwargs):
        yield bytes(640)

    async def aclose(self) -> None:
        return None


class PlanWeather:
    def __init__(
        self,
        *,
        today: dt.date = TODAY,
        weather_delay: float = 0.0,
        air_delay: float = 0.0,
        city_override: str | None = None,
        date_shift_days: int = 0,
        drop_temperature: bool = False,
    ) -> None:
        self.today = today
        self.weather_delay = weather_delay
        self.air_delay = air_delay
        self.city_override = city_override
        self.date_shift_days = date_shift_days
        self.drop_temperature = drop_temperature
        self.calls: list[tuple[str, str, int]] = []
        self.intervals: dict[str, tuple[float, float]] = {}

    async def _timed(self, name: str, delay: float):
        started = time.monotonic()
        try:
            if delay:
                await asyncio.sleep(delay)
        finally:
            self.intervals[name] = (started, time.monotonic())

    async def get_weather(self, city: str | None, days: int) -> dict:
        self.calls.append(("get_weather", city or "西安", days))
        await self._timed("weather", self.weather_delay)
        name = self.city_override or city or "西安"
        forecast = []
        for index in range(days):
            day = self.today + dt.timedelta(days=index + self.date_shift_days)
            forecast.append(
                {
                    "date": day.isoformat(),
                    "weather": "晴" if index == 0 else "小雨" if index == 1 else "多云",
                    "min_c": None if self.drop_temperature and index == 1 else 3 + index,
                    "max_c": None if self.drop_temperature and index == 1 else 12 + index,
                    "rain_probability_pct": 65 if index == 1 else 15,
                    "precip_mm": 2.0 if index == 1 else 0.0,
                }
            )
        return {
            "city": name,
            "current": {"weather": "晴", "temperature_c": 8},
            "forecast": forecast,
        }

    async def get_air_quality(self, city: str | None = None) -> dict:
        self.calls.append(("get_air_quality", city or "西安", 0))
        await self._timed("air", self.air_delay)
        return {
            "city": self.city_override or city or "西安",
            "aqi": 75,
            "category": "良",
            "primary": "PM2.5",
        }

    async def get_life_indices(self, city: str | None = None, types=None) -> dict:
        self.calls.append(("get_life_index", city or "西安", len(list(types or (3,)))))
        return {
            "city": self.city_override or city or "西安",
            "indices": [
                {
                    "date": (self.today + dt.timedelta(days=self.date_shift_days)).isoformat(),
                    "type": 3,
                    "name": "穿衣",
                    "level": "较冷",
                    "category": "较冷",
                    "text": "建议穿厚外套加毛衣。",
                }
            ],
        }

    async def get_weather_warning(self, city: str | None = None) -> dict:
        self.calls.append(("get_weather_warning", city or "西安", 0))
        return {"city": city or "西安", "warnings": []}

    async def aclose(self) -> None:
        return None


def make_session(
    weather: PlanWeather,
    text: str,
    *,
    llm=None,
    settings: Settings | None = None,
    diagnostics=None,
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
    tools = _ToolRegistry(settings, weather=weather, search=None)
    tools.now = lambda settings=None: NOW  # type: ignore[method-assign]
    ws = FakeWS()
    asr = FixedASR(text)
    llm = llm or FixedLLM()
    pipeline = AgentPipeline(
        settings,
        asr,
        llm,
        FastTTS(),
        tools=tools,
        diagnostics=diagnostics,
    )
    session = ConnectionSession(websocket=ws, pipeline=pipeline)
    return session, tools, ws, asr, llm


def _replies(ws: FakeWS) -> list[str]:
    return [str(event.get("text") or "") for event in ws.events if event.get("type") == "reply_text"]


def test_r03_r08_content_routing_uses_explicit_title_index() -> None:
    assert route_tool("查西安天气") == ("get_weather", {"days": 1, "city": "西安"})
    assert route_tool("查一下天气") == ("get_weather", {"days": 1})
    assert route_tool("查今天日期") == ("get_current_datetime", {})
    assert route_tool("查静夜思") == (
        "get_culture_content",
        {"kind": "poem", "title": "静夜思"},
    )
    assert route_tool("《静夜思》的下一句是什么") == (
        "get_culture_content",
        {"kind": "poem", "title": "静夜思"},
    )
    assert route_tool("讲个成语故事") == ("get_culture_content", {"kind": "idiom"})
    assert route_tool("给我讲个成语故事") == (
        "get_culture_content",
        {"kind": "idiom"},
    )
    assert route_tool("讲守株待兔的故事") == (
        "get_culture_content",
        {"kind": "idiom", "title": "守株待兔"},
    )
    assert route_tool("讲个睡前故事") == (
        "get_culture_content",
        {"kind": "story"},
    )
    for creative in ("讲一个太空探险的故事", "讲个恐龙冒险故事", "编一个小恐龙去月球的故事"):
        route = decide_route(creative)
        assert route.kind == "chat" and route.tool_name is None, creative
        if "编" not in creative:
            assert route.reason == "creative_story"


def test_a01_specific_quiz_start_parameters() -> None:
    assert route_tool("来五道二十以内的加法题") == (
        "math_quiz",
        {
            "action": "start",
            "level": "easy",
            "topic": "add",
            "count": 5,
            "max_result": 20,
        },
    )
    assert route_tool("十道一百以内的减法题") == (
        "math_quiz",
        {
            "action": "start",
            "level": "medium",
            "topic": "sub",
            "count": 10,
            "max_result": 100,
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
    too_many = decide_route("来十二道二十以内的加法题")
    assert too_many.kind == "clarify" and too_many.reason == "quiz_count_out_of_range"
    assert too_many.pending_arguments is None
    unsupported = decide_route("来五道五十以内的加法题")
    assert unsupported.kind == "clarify" and unsupported.reason == "quiz_range_unsupported"


def test_query_plan_validation_rejects_wrong_city_date_and_missing_fields() -> None:
    plan = build_query_plan(
        today=TODAY,
        city="西安",
        day_offset=1,
        needs=("rain", "clothing"),
        available={"get_weather", "get_life_index"},
    )
    assert plan.target_date == "2026-12-23"
    assert [call.name for call in plan.calls] == ["get_weather"]
    assert plan.calls[0].arguments["days"] == 2
    payload = {
        "city": "西安市",
        "forecast": [
            {
                "date": "2026-12-22",
                "weather": "晴",
                "min_c": 2,
                "max_c": 10,
                "rain_probability_pct": 10,
            },
            {
                "date": "2026-12-23",
                "weather": "小雨",
                "min_c": 4,
                "max_c": 13,
                "rain_probability_pct": 65,
            },
        ],
    }
    good = evaluate_query_plan(
        plan,
        {"weather": {"ok": True, "status": "ok", "raw": json.dumps(payload, ensure_ascii=False)}},
    )
    assert good["status"] == "complete"
    assert "2026-12-23" in good["public_reply"]
    assert "65%" in good["public_reply"] and "穿" in good["public_reply"]
    assert place_matches("西安", "西安市")

    wrong_city = evaluate_query_plan(
        plan,
        {"weather": {"ok": True, "status": "ok", "raw": json.dumps({**payload, "city": "北京"}, ensure_ascii=False)}},
    )
    assert wrong_city["status"] == "failed"
    assert "invalid_location" in [item["status"] for item in wrong_city["needs"]]
    assert "65%" not in wrong_city["public_reply"] and "13" not in wrong_city["public_reply"]

    wrong_date_payload = {
        "city": "西安",
        "forecast": [row for row in payload["forecast"] if row["date"] != "2026-12-23"],
    }
    wrong_date = evaluate_query_plan(
        plan,
        {"weather": {"ok": True, "status": "ok", "raw": json.dumps(wrong_date_payload, ensure_ascii=False)}},
    )
    assert wrong_date["status"] == "failed"
    assert "invalid_date" in [item["status"] for item in wrong_date["needs"]]
    assert "13℃" not in wrong_date["public_reply"]

    bad_row = {
        "city": "西安",
        "forecast": [
            {"date": "2026-12-23", "weather": "小雨", "min_c": None, "max_c": None}
        ],
    }
    missing_eval = evaluate_query_plan(
        plan,
        {"weather": {"ok": True, "status": "ok", "raw": json.dumps(bad_row, ensure_ascii=False)}},
    )
    assert missing_eval["status"] == "partial"
    missing_status = {item["name"]: item["status"] for item in missing_eval["needs"]}
    assert missing_status["rain"] == "ok"
    assert missing_status["clothing"] == "missing_fields"
    assert "建议穿" not in missing_eval["public_reply"]

    future_air = build_query_plan(
        today=TODAY,
        city="西安",
        day_offset=1,
        needs=("weather", "air_quality"),
        available={"get_weather", "get_air_quality", "get_life_index"},
    )
    assert [call.name for call in future_air.calls] == ["get_weather"]
    assert future_air.answer_source["air_quality"] == "unavailable_future"
    future_eval = evaluate_query_plan(
        future_air,
        {"weather": {"ok": True, "status": "ok", "raw": json.dumps(payload, ensure_ascii=False)}},
    )
    assert future_eval["status"] == "partial"
    assert "无法确认" in future_eval["public_reply"]


def test_direct_weather_current_fallback_and_future_rejection() -> None:
    today_plan = build_query_plan(
        today=TODAY, city="西安", day_offset=0, needs=("weather",), available={"get_weather"}
    )
    current_only = {
        "city": "西安",
        "current": {"weather": "晴", "temperature_c": 8},
        "forecast": [],
    }
    result = evaluate_query_plan(
        today_plan,
        {"weather": {"ok": True, "status": "ok", "raw": json.dumps(current_only, ensure_ascii=False)}},
    )
    assert result["status"] == "complete"
    assert "现在晴" in result["public_reply"] and "8℃" in result["public_reply"]

    tomorrow_plan = build_query_plan(
        today=TODAY, city="西安", day_offset=1, needs=("weather",), available={"get_weather"}
    )
    future_current = evaluate_query_plan(
        tomorrow_plan,
        {"weather": {"ok": True, "status": "ok", "raw": json.dumps(current_only, ensure_ascii=False)}},
    )
    assert future_current["status"] == "failed"
    assert "不能拿别的日期代替" in future_current["public_reply"]


@pytest.mark.parametrize(
    ("settings_kwargs", "expect_life_today"),
    [
        ({}, False),
        ({"qweather_api_key": "preview"}, True),
        ({"qweather_api_key": "preview", "disabled_tools": ("get_life_index",)}, False),
    ],
)
def test_r04_daily_weather_plan_and_followups(
    settings_kwargs: dict, expect_life_today: bool
) -> None:
    async def run() -> None:
        weather = PlanWeather()
        settings = Settings(
            default_city="西安",
            send_greeting=False,
            voice_stream_reply=False,
            voice_trace=False,
            **settings_kwargs,
        )
        session, tools, ws, asr, _llm = make_session(weather, "", settings=settings)
        try:
            asr.text = "明天西安下雨吗，穿什么衣服"
            await session.process_utterance(bytes(3200))
            future_reply = _replies(ws)[-1]
            assert weather.calls[-1] == ("get_weather", "西安", 2)
            assert not any(call[0] == "get_life_index" for call in weather.calls)
            assert "2026-12-23" in future_reply
            assert "65%" in future_reply and "穿" in future_reply and "伞" in future_reply
            assert session._weather_ctx["needs"] == ["rain", "clothing"]

            asr.text = "那后天呢"
            await session.process_utterance(bytes(3200))
            followup_reply = _replies(ws)[-1]
            assert weather.calls[-1] == ("get_weather", "西安", 3)
            assert "2026-12-24" in followup_reply
            assert "15%" in followup_reply and "穿" in followup_reply

            asr.text = "今天西安下雨吗，穿什么衣服"
            await session.process_utterance(bytes(3200))
            today_calls = [call[0] for call in weather.calls[-3:]]
            assert ("get_life_index" in today_calls) is expect_life_today
            today_reply = _replies(ws)[-1]
            if expect_life_today:
                assert "穿衣指数" in today_reply and "厚外套" in today_reply
            else:
                assert "预报气温" in today_reply and "毛衣或外套" in today_reply
        finally:
            await session.cancel_tasks()
            await tools.aclose()

    asyncio.run(run())


def test_r04_wrong_location_and_cross_day_weather_never_used() -> None:
    async def run() -> None:
        weather = PlanWeather(city_override="北京")
        session, tools, ws, asr, _llm = make_session(weather, "明天西安下雨吗，穿什么衣服")
        try:
            await session.process_utterance(bytes(3200))
            reply = _replies(ws)[-1]
            assert "不一致" in reply
            assert "65%" not in reply and "13℃" not in reply and "小雨" not in reply
        finally:
            await session.cancel_tasks()
            await tools.aclose()

        weather2 = PlanWeather(date_shift_days=1)
        session2, tools2, ws2, asr2, _llm2 = make_session(
            weather2, "今天西安下雨吗，穿什么衣服"
        )
        try:
            await session2.process_utterance(bytes(3200))
            reply2 = _replies(ws2)[-1]
            assert "没有" in reply2 and "不能拿别的日期代替" in reply2
            assert "65%" not in reply2 and "小雨" not in reply2
        finally:
            await session2.cancel_tasks()
            await tools2.aclose()

    asyncio.run(run())


def test_r04_unrelated_topic_invalidates_weather_followup_summary() -> None:
    async def run() -> None:
        weather = PlanWeather()
        session, tools, ws, asr, _llm = make_session(weather, "明天西安下雨吗，穿什么衣服")
        try:
            await session.process_utterance(bytes(3200))
            assert session._weather_ctx["city"] == "西安"
            calls_after_weather = len(weather.calls)
            asr.text = "给我讲个笑话"
            await session.process_utterance(bytes(3200))
            assert session._weather_ctx == {}
            asr.text = "那后天呢"
            await session.process_utterance(bytes(3200))
            assert len(weather.calls) == calls_after_weather
            assert "2026-12-24" not in _replies(ws)[-1]
        finally:
            await session.cancel_tasks()
            await tools.aclose()

    asyncio.run(run())


def test_r04_multi_city_plans_keep_request_order_and_do_not_overwrite_summary() -> None:
    class CityWeather(PlanWeather):
        async def get_weather(self, city: str | None, days: int) -> dict:
            payload = await super().get_weather(city, days)
            if city == "上海":
                payload["forecast"][0]["min_c"] = 8
                payload["forecast"][0]["max_c"] = 17
            elif city == "北京":
                payload["forecast"][0]["min_c"] = -2
                payload["forecast"][0]["max_c"] = 7
            return payload

    async def run() -> None:
        weather = CityWeather()
        session, tools, ws, asr, _llm = make_session(
            weather, "上海和北京今天天气怎么样"
        )
        try:
            route = decide_route(
                "上海和北京今天天气怎么样",
                {"get_weather", "get_current_datetime", "calculate"},
                now=NOW,
            )
            assert route.kind == "model" and route.reason == "multi_city"
            assert "get_weather" in route.candidate_tools
            assert [plan.city for plan in route.query_plan.plans] == ["上海", "北京"]
            await session.process_utterance(bytes(3200))
            reply = _replies(ws)[-1]
            assert reply.index("上海") < reply.index("北京")
            assert "8到17℃" in reply and "-2到7℃" in reply
            assert session._weather_ctx == {}
        finally:
            await session.cancel_tasks()
            await tools.aclose()

    asyncio.run(run())


def test_r05_weather_and_air_run_concurrently_and_keep_partial_result(monkeypatch) -> None:
    async def run_success() -> None:
        weather = PlanWeather(weather_delay=0.08, air_delay=0.08)
        settings = Settings(
            default_city="西安",
            qweather_api_key="preview",
            send_greeting=False,
            voice_stream_reply=False,
            voice_trace=False,
        )
        session, tools, ws, asr, _llm = make_session(weather, "今天西安天气和空气质量怎么样", settings=settings)
        try:
            started = time.monotonic()
            await session.process_utterance(bytes(3200))
            elapsed = time.monotonic() - started
            reply = _replies(ws)[-1]
            assert "晴" in reply and "AQI为75" in reply and "良" in reply
            assert [call[0] for call in weather.calls] == ["get_weather", "get_air_quality"]
            weather_span = weather.intervals["weather"]
            air_span = weather.intervals["air"]
            assert weather_span[0] < air_span[1] and air_span[0] < weather_span[1]
            assert elapsed < 0.16, f"two 80 ms reads should overlap, took {elapsed:.3f}s"
        finally:
            await session.cancel_tasks()
            await tools.aclose()

    async def run_timeout(monkeypatch) -> None:
        monkeypatch.setattr(pipeline_module, "TOOL_BUDGET_S", 0.09)
        weather = PlanWeather(weather_delay=0.01, air_delay=0.8)
        settings = Settings(
            default_city="西安",
            qweather_api_key="preview",
            send_greeting=False,
            voice_stream_reply=False,
            voice_trace=False,
        )
        session, tools, ws, asr, _llm = make_session(weather, "今天西安天气和空气质量怎么样", settings=settings)
        try:
            started = time.monotonic()
            await session.process_utterance(bytes(3200))
            elapsed = time.monotonic() - started
            reply = _replies(ws)[-1]
            assert "晴" in reply and "暂时没查到" in reply
            assert "AQI" not in reply and "75" not in reply
            assert elapsed < 0.5, f"shared tool budget should cut the slow query: {elapsed:.3f}s"
        finally:
            await session.cancel_tasks()
            await tools.aclose()

    asyncio.run(run_success())
    asyncio.run(run_timeout(monkeypatch))


def test_r09_compound_weather_and_calculation(monkeypatch) -> None:
    async def run_ok() -> None:
        weather = PlanWeather(weather_delay=0.04)
        session, tools, ws, asr, _llm = make_session(
            weather, "查北京明天的天气，再算一下5加6"
        )
        try:
            await session.process_utterance(bytes(3200))
            reply = _replies(ws)[-1]
            assert weather.calls == [("get_weather", "北京", 2)]
            assert "2026-12-23" in reply and "11" in reply
            assert session._calc_ctx.get("value") == 11
        finally:
            await session.cancel_tasks()
            await tools.aclose()

    async def run_partial(monkeypatch) -> None:
        monkeypatch.setattr(pipeline_module, "TOOL_BUDGET_S", 0.09)
        weather = PlanWeather(weather_delay=0.8)
        session, tools, ws, asr, _llm = make_session(
            weather, "查北京明天的天气，再算一下5加6"
        )
        try:
            started = time.monotonic()
            await session.process_utterance(bytes(3200))
            elapsed = time.monotonic() - started
            reply = _replies(ws)[-1]
            assert "11" in reply
            assert "天气" in reply and "暂时" in reply
            assert "65%" not in reply and "13℃" not in reply
            assert elapsed < 0.5
        finally:
            await session.cancel_tasks()
            await tools.aclose()

    asyncio.run(run_ok())
    asyncio.run(run_partial(monkeypatch))


def test_r07_disabled_search_is_rejected_even_if_model_requests_it() -> None:
    class ForcedSearchLLM:
        def __init__(self) -> None:
            self.offered: list[str] = []
            self.tool_result = ""

        async def chat_with_tools(self, messages, tools=None, tool_runner=None, **_kwargs):
            self.offered = [item["function"]["name"] for item in (tools or [])]
            if tool_runner is not None:
                self.tool_result = await tool_runner("web_search", {"query": "最新新闻"})
            return LLMAnswer(text="暂时查不到最新消息。")

        async def chat(self, messages, **_kwargs):
            return "暂时查不到最新消息。"

        async def aclose(self) -> None:
            return None

    async def run() -> None:
        settings = Settings(
            default_city="西安",
            send_greeting=False,
            voice_stream_reply=False,
            voice_trace=False,
            disabled_tools=("web_search",),
        )
        weather = PlanWeather()
        tools = _ToolRegistry(settings, weather=weather, search=None)
        ws = FakeWS()
        llm = ForcedSearchLLM()
        session = ConnectionSession(
            websocket=ws,
            pipeline=AgentPipeline(
                settings,
                FixedASR("我们随便聊聊"),
                llm,
                FastTTS(),
                tools=tools,
            ),
        )
        try:
            await session.process_utterance(bytes(3200))
            assert "web_search" not in llm.offered
            assert "该工具调用未执行" in llm.tool_result
            assert "tool_not_allowed" in llm.tool_result
            assert weather.calls == []
        finally:
            await session.cancel_tasks()
            await tools.aclose()

    asyncio.run(run())


def test_r07_disabled_search_request_returns_truthful_block_without_model_call() -> None:
    async def run() -> None:
        settings = Settings(
            default_city="西安",
            send_greeting=False,
            voice_stream_reply=False,
            voice_trace=False,
            disabled_tools=("web_search",),
        )
        weather = PlanWeather()
        llm = FixedLLM()
        session, tools, ws, asr, _llm = make_session(
            weather,
            "帮我查一下恐龙新闻",
            llm=llm,
            settings=settings,
        )
        try:
            await session.process_utterance(bytes(3200))
            reply = _replies(ws)[-1]
            assert "联网搜索" in reply and "不能假装" in reply
            assert llm.calls == []
            assert weather.calls == []
        finally:
            await session.cancel_tasks()
            await tools.aclose()

    asyncio.run(run())


def test_r09_weather_disabled_still_calculates_the_independent_part() -> None:
    async def run() -> None:
        settings = Settings(
            default_city="西安",
            send_greeting=False,
            voice_stream_reply=False,
            voice_trace=False,
            disabled_tools=("get_weather",),
        )
        weather = PlanWeather()
        session, tools, ws, asr, _llm = make_session(
            weather,
            "查北京明天的天气，再算一下5加6",
            settings=settings,
        )
        try:
            await session.process_utterance(bytes(3200))
            reply = _replies(ws)[-1]
            assert "天气" in reply and "暂时" in reply
            assert "11" in reply
            assert weather.calls == []
            assert session._calc_ctx.get("value") == 11
        finally:
            await session.cancel_tasks()
            await tools.aclose()

    asyncio.run(run())


def test_r09_query_plan_cancellation_stops_every_child_and_never_publishes_late() -> None:
    async def run() -> None:
        weather = PlanWeather(weather_delay=1.0, air_delay=1.0)
        settings = Settings(
            default_city="西安",
            qweather_api_key="preview",
            send_greeting=False,
            voice_stream_reply=False,
            voice_trace=False,
            tts_prebuffer_ms=20,
            tts_buffer_low_ms=0,
            tts_burst_ms=20,
            tts_send_tick_ms=1,
        )
        session, tools, ws, _asr, _llm = make_session(
            weather,
            "今天西安天气和空气质量怎么样",
            settings=settings,
        )
        turn = TurnState(
            id=1,
            owner_key=session.session_key,
            committed_at=time.monotonic(),
        )
        session._turns[1] = turn
        task = asyncio.create_task(session.process_utterance(bytes(3200), turn=turn))
        turn.process_task = task
        try:
            for _ in range(100):
                if len(weather.calls) >= 2:
                    break
                await asyncio.sleep(0.005)
            assert len(weather.calls) == 2
            await session._handle_turn_cancel(turn.id)
            try:
                await asyncio.wait_for(task, timeout=1.0)
            except asyncio.CancelledError:
                pass
            for _ in range(100):
                if turn.id not in session._cancelling_turns:
                    break
                await asyncio.sleep(0.01)
            assert turn.cancelled is True
            assert not [event for event in ws.events if event.get("type") == "reply_text"]
            assert session._last_reply_text == ""
            assert session._calc_ctx == {}
            assert session._weather_ctx == {}
            # Both children were cancelled promptly rather than waiting for sleep(1).
            assert set(weather.intervals) == {"weather", "air"}
            assert all(end - start < 0.5 for start, end in weather.intervals.values())
            assert not turn.tool_tasks
        finally:
            await session.cancel_tasks()
            await tools.aclose()

    asyncio.run(run())
