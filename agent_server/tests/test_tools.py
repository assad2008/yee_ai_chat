from __future__ import annotations

import asyncio
import datetime as dt
import json

import httpx

from app.services.llm import OpenAICompatibleLLM
from app.knowledge.lunar import lunar_info
from app.core.settings import Settings
from app.agent.tools import ToolRegistry
from app.integrations.weather import WeatherService
from app.integrations.web_search import DeepSeekWebSearch


def test_lunar_known_dates() -> None:
    spring = lunar_info(dt.date(2024, 2, 10))
    assert spring.text == "农历甲辰年正月初一"
    assert spring.festival == "春节"
    assert spring.zodiac == "龙"
    assert spring.is_leap_month is False

    new_year_eve = lunar_info(dt.date(2024, 2, 9))
    assert new_year_eve.text == "农历癸卯年腊月三十"
    assert new_year_eve.festival == "除夕"

    today = lunar_info(dt.date(2026, 12, 9))
    assert today.text == "农历丙午年冬月初一"
    assert today.zodiac == "马"

    leap = lunar_info(dt.date(2023, 3, 22))
    assert leap.is_leap_month is True
    assert leap.month_name == "闰二月"


class FakeWeather:
    async def get_weather(self, city: str | None, days: int) -> dict:
        return {"city": city or "西安", "days": days, "source": "fake"}

    async def aclose(self) -> None:
        return None


class FakeSearch:
    async def search(self, query: str, count: int) -> dict:
        return {"query": query, "count": count, "results": []}

    async def aclose(self) -> None:
        return None


def make_registry() -> ToolRegistry:
    settings = Settings(default_city="西安", web_search_api_key="test-key")
    return ToolRegistry(settings, weather=FakeWeather(), search=FakeSearch())


def test_tool_registry_specs_and_execution() -> None:
    registry = make_registry()
    names = [spec["function"]["name"] for spec in registry.specs()]
    assert names == [
        "get_current_datetime",
        "get_lunar_date",
        "calculate",
        "get_solar_term",
        "get_holiday",
        "get_culture_content",
        "poetry_recite",
        "idiom_game",
        "english_roleplay",
        "story_adventure",
        "riddle_game",
        "knowledge_quiz",
        "math_quiz",
        "get_weather",
        "web_search",
    ]
    assert "今天是" in registry.system_hint()

    now = json.loads(asyncio.run(registry.execute("get_current_datetime", "{}")))
    assert now["date"]
    assert now["time"]
    assert now["weekday"].startswith("星期")

    lunar = json.loads(
        asyncio.run(registry.execute("get_lunar_date", '{"date":"2024-02-10"}'))
    )
    assert lunar["festival"] == "春节"
    assert lunar["zodiac"] == "龙"

    weather = json.loads(
        asyncio.run(registry.execute("get_weather", '{"city":"北京","days":3}'))
    )
    assert weather == {"city": "北京", "days": 3, "source": "fake"}

    search = json.loads(
        asyncio.run(registry.execute("web_search", '{"query":"新闻","count":2}'))
    )
    assert search["query"] == "新闻"
    assert search["count"] == 2


def test_tool_registry_handles_bad_calls() -> None:
    registry = make_registry()

    unknown = json.loads(asyncio.run(registry.execute("not_a_tool", "{}")))
    assert "error" in unknown

    bad_json = json.loads(asyncio.run(registry.execute("get_weather", "{")))
    assert "error" in bad_json

    bad_args = json.loads(asyncio.run(registry.execute("get_weather", "[]")))
    assert "error" in bad_args


def test_tool_registry_without_search_key_omits_web_search() -> None:
    settings = Settings(web_search_enabled=False)
    registry = ToolRegistry(settings, weather=FakeWeather(), search=None)
    names = [spec["function"]["name"] for spec in registry.specs()]
    assert "web_search" not in names


def test_open_meteo_weather_is_normalized() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if "geocoding-api" in request.url.host:
            assert request.url.params["language"] == "zh"
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "name": "西安",
                            "admin1": "陕西省",
                            "country": "中国",
                            "latitude": 34.2,
                            "longitude": 108.9,
                            "timezone": "Asia/Shanghai",
                        }
                    ]
                },
            )
        return httpx.Response(
            200,
            json={
                "timezone": "Asia/Shanghai",
                "current": {
                    "time": "2026-12-09T23:15",
                    "temperature_2m": 0.6,
                    "apparent_temperature": -3.2,
                    "relative_humidity_2m": 92,
                    "weather_code": 0,
                    "wind_speed_10m": 5.2,
                    "precipitation": 0,
                },
                "daily": {
                    "time": ["2026-12-09", "2026-12-10"],
                    "weather_code": [3, 61],
                    "temperature_2m_max": [6.0, 8.0],
                    "temperature_2m_min": [0.3, 2.0],
                    "precipitation_probability_max": [0, 70],
                    "precipitation_sum": [0, 3.2],
                },
            },
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    service = WeatherService(Settings(default_city="西安"), client=client)

    async def run() -> dict:
        try:
            return await service.get_weather("西安", 2)
        finally:
            await client.aclose()

    result = asyncio.run(run())
    assert result["city"] == "西安"
    assert result["source"] == "open-meteo"
    assert result["current"]["weather"] == "晴"
    assert result["current"]["temperature_c"] == 1
    assert result["current"]["humidity_pct"] == 92
    assert result["forecast"][0]["label"] == "今天"
    assert result["forecast"][1]["weather"] == "小雨"
    assert result["forecast"][1]["rain_probability_pct"] == 70


def test_qweather_failure_falls_back_to_open_meteo() -> None:
    hosts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        hosts.append(request.url.host)
        if request.url.host == "qweather.test":
            return httpx.Response(401, json={"error": "bad key"})
        if "geocoding-api" in request.url.host:
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "name": "西安",
                            "admin1": "陕西省",
                            "country": "中国",
                            "latitude": 34.2,
                            "longitude": 108.9,
                            "timezone": "Asia/Shanghai",
                        }
                    ]
                },
            )
        return httpx.Response(
            200,
            json={
                "timezone": "Asia/Shanghai",
                "current": {
                    "time": "2026-12-09T23:15",
                    "temperature_2m": 5,
                    "apparent_temperature": 3,
                    "relative_humidity_2m": 50,
                    "weather_code": 2,
                    "wind_speed_10m": 10,
                    "precipitation": 0,
                },
                "daily": {
                    "time": ["2026-12-09"],
                    "weather_code": [2],
                    "temperature_2m_max": [9],
                    "temperature_2m_min": [1],
                    "precipitation_probability_max": [10],
                    "precipitation_sum": [0],
                },
            },
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    settings = Settings(
        default_city="西安",
        qweather_api_key="bad-key",
        qweather_api_host="qweather.test",
    )
    service = WeatherService(settings, client=client)

    async def run() -> dict:
        try:
            return await service.get_weather("西安", 1)
        finally:
            await client.aclose()

    result = asyncio.run(run())
    assert "qweather.test" in hosts
    assert result["source"] == "open-meteo"


def test_qweather_weather_is_normalized() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("x-qw-api-key") == "test-key"
        if request.url.path == "/geo/v2/city/lookup":
            return httpx.Response(
                200,
                json={
                    "code": "200",
                    "location": [
                        {
                            "id": "101110101",
                            "name": "西安",
                            "adm1": "陕西省",
                            "adm2": "西安市",
                            "country": "中国",
                            "tz": "Asia/Shanghai",
                        }
                    ],
                },
            )
        if request.url.path == "/v7/weather/now":
            return httpx.Response(
                200,
                json={
                    "code": "200",
                    "now": {
                        "obsTime": "2026-12-09T23:15+08:00",
                        "temp": "0",
                        "feelsLike": "-2",
                        "text": "晴",
                        "humidity": "92",
                        "windDir": "东北风",
                        "windScale": "2",
                        "windSpeed": "8",
                        "precip": "0.0",
                    },
                },
            )
        if request.url.path == "/v7/weather/3d":
            return httpx.Response(
                200,
                json={
                    "code": "200",
                    "daily": [
                        {
                            "fxDate": "2026-12-09",
                            "textDay": "阴",
                            "tempMin": "0",
                            "tempMax": "6",
                            "precip": "0.0",
                            "uvIndex": "2",
                        },
                        {
                            "fxDate": "2026-12-10",
                            "textDay": "小雨",
                            "tempMin": "2",
                            "tempMax": "8",
                            "precip": "3.2",
                            "uvIndex": "1",
                        },
                    ],
                },
            )
        raise AssertionError(f"unexpected path {request.url.path}")

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    settings = Settings(
        default_city="西安",
        qweather_api_key="test-key",
        qweather_api_host="qweather.test",
    )
    service = WeatherService(settings, client=client)

    async def run() -> dict:
        try:
            return await service.get_weather("西安", 2)
        finally:
            await client.aclose()

    result = asyncio.run(run())
    assert result["source"] == "qweather"
    assert result["city"] == "西安"
    assert result["region"] == "陕西省，西安市"
    assert result["current"]["weather"] == "晴"
    assert result["current"]["temperature_c"] == 0
    assert result["current"]["wind"] == "东北风2级"
    assert result["forecast"][0]["label"] == "今天"
    assert result["forecast"][1]["weather"] == "小雨"
    assert result["forecast"][1]["precip_mm"] == 3.2


def test_web_search_parses_and_clips_results() -> None:
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["auth"] = request.headers.get("authorization")
        captured["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "title": "标题 A",
                        "url": "https://example.com/a",
                        "site_name": "Example",
                        "date": "2026-12-09T00:00:00+00:00",
                        "summary": "长" * 800,
                    },
                    {
                        "title": "标题 B",
                        "url": "https://example.com/b",
                        "summary": "短摘要",
                    },
                ]
            },
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    settings = Settings(
        web_search_api_key="test-key",
        web_search_url="https://search.test/v1/tools/search",
    )
    service = DeepSeekWebSearch(settings, client=client)

    async def run() -> dict:
        try:
            return await service.search("西安 新闻", 2)
        finally:
            await client.aclose()

    result = asyncio.run(run())
    assert captured["auth"] == "Bearer test-key"
    assert captured["body"]["count"] == 2
    assert captured["body"]["need_content"] is False
    assert len(result["results"]) == 2
    assert len(result["results"][0]["summary"]) <= 600
    assert result["results"][1]["summary"] == "短摘要"


def test_llm_tool_loop_and_forced_final_round() -> None:
    requests: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        requests.append(body)
        if len(requests) == 1:
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "",
                                "reasoning_content": "需要查日期",
                                "tool_calls": [
                                    {
                                        "id": "call_1",
                                        "type": "function",
                                        "function": {
                                            "name": "get_current_datetime",
                                            "arguments": "{}",
                                        },
                                    }
                                ],
                            }
                        }
                    ]
                },
            )
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "现在是晚上十一点半。",
                        }
                    }
                ]
            },
        )

    settings = Settings(
        llm_provider="deepseek",
        llm_model="deepseek-flash",
        llm_api_key="test-key",
        llm_base_url="https://llm.test/chat/completions",
        tool_max_rounds=2,
    )
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    llm = OpenAICompatibleLLM(settings, client=client)
    calls: list[tuple[str, str]] = []

    async def runner(name: str, arguments: str) -> str:
        calls.append((name, arguments))
        return '{"date":"2026-12-09"}'

    tools = [
        {
            "type": "function",
            "function": {
                "name": "get_current_datetime",
                "description": "获取当前时间",
                "parameters": {"type": "object", "properties": {}},
            },
        }
    ]

    async def run():
        try:
            return await llm.chat_with_tools(
                [{"role": "user", "content": "现在几点了？"}], tools, runner
            )
        finally:
            await client.aclose()

    answer = asyncio.run(run())
    assert answer.text == "现在是晚上十一点半。"
    assert calls == [("get_current_datetime", "{}")]
    assert requests[0]["tools"][0]["function"]["name"] == "get_current_datetime"
    assert requests[0]["thinking"] == {"type": "disabled"}
    assert requests[1]["tool_choice"] == "none"
    assert requests[1]["messages"][-2]["reasoning_content"] == "需要查日期"
    assert requests[1]["messages"][-1] == {
        "role": "tool",
        "tool_call_id": "call_1",
        "content": '{"date":"2026-12-09"}',
    }


def test_web_search_key_defaults_to_deepseek_llm_key(monkeypatch) -> None:
    monkeypatch.setenv("LLM_PROVIDER", "deepseek")
    monkeypatch.setenv("LLM_API_KEY", "sk-test")
    monkeypatch.delenv("DEEPSEEK_SEARCH_API_KEY", raising=False)
    settings = Settings.from_env()
    assert settings.web_search_api_key == "sk-test"

    monkeypatch.setenv("LLM_PROVIDER", "dashscope")
    settings = Settings.from_env()
    assert settings.web_search_api_key == ""


def test_qweather_extended_tools_registered_only_when_configured() -> None:
    plain = make_registry()
    names = [spec["function"]["name"] for spec in plain.specs()]
    assert "get_air_quality" not in names
    assert "get_life_index" not in names
    assert "get_weather_warning" not in names

    settings = Settings(qweather_api_key="test-key")
    registry = ToolRegistry(settings, weather=FakeWeather(), search=None)
    names = [spec["function"]["name"] for spec in registry.specs()]
    assert "get_air_quality" in names
    assert "get_life_index" in names
    assert "get_weather_warning" in names


def test_qweather_extended_tools_are_normalized() -> None:
    lookups = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal lookups
        assert request.headers.get("x-qw-api-key") == "test-key"
        if request.url.path == "/geo/v2/city/lookup":
            lookups += 1
            return httpx.Response(
                200,
                json={
                    "code": "200",
                    "location": [
                        {
                            "id": "101110101",
                            "name": "西安",
                            "adm1": "陕西省",
                            "adm2": "西安市",
                            "country": "中国",
                            "tz": "Asia/Shanghai",
                        }
                    ],
                },
            )
        if request.url.path == "/v7/air/now":
            return httpx.Response(
                200,
                json={
                    "code": "200",
                    "now": {
                        "pubTime": "2026-12-12T14:00+08:00",
                        "aqi": "124",
                        "level": "3",
                        "category": "轻度污染",
                        "primary": "PM2.5",
                        "pm2p5": "86",
                        "pm10": "96",
                        "no2": "19",
                        "so2": "3",
                        "co": "0.8",
                        "o3": "60",
                    },
                },
            )
        if request.url.path == "/v7/indices/1d":
            assert request.url.params["type"] == "1,3,5"
            return httpx.Response(
                200,
                json={
                    "code": "200",
                    "daily": [
                        {
                            "date": "2026-12-12",
                            "type": "3",
                            "name": "穿衣指数",
                            "level": "4",
                            "category": "较冷",
                            "text": "建议穿毛衣和外套。",
                        }
                    ],
                },
            )
        if request.url.path == "/v7/warning/now":
            return httpx.Response(
                200,
                json={
                    "code": "200",
                    "warning": [
                        {
                            "id": "101110101202612121000",
                            "title": "西安市气象台发布大风蓝色预警",
                            "typeName": "大风",
                            "level": "蓝色",
                            "severity": "Minor",
                            "severityColor": "Blue",
                            "status": "预警中",
                            "startTime": "2026-12-12T10:00+08:00",
                            "endTime": "2026-12-12T22:00+08:00",
                            "pubTime": "2026-12-12T10:00+08:00",
                            "text": "预计今天白天有 5 级左右偏北风。",
                        }
                    ],
                },
            )
        raise AssertionError(f"unexpected path {request.url.path}")

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    settings = Settings(
        default_city="西安",
        qweather_api_key="test-key",
        qweather_api_host="qweather.test",
    )
    service = WeatherService(settings, client=client)
    registry = ToolRegistry(settings, weather=service, search=None)

    async def run() -> tuple[dict, dict, dict]:
        try:
            air = json.loads(
                await registry.execute("get_air_quality", '{"city":"西安"}')
            )
            indices = json.loads(
                await registry.execute(
                    "get_life_index", '{"city":"西安","types":[1,3,5]}'
                )
            )
            warning = json.loads(
                await registry.execute("get_weather_warning", '{"city":"西安"}')
            )
            return air, indices, warning
        finally:
            await client.aclose()

    air, indices, warning = asyncio.run(run())
    assert lookups == 1  # city lookup is shared and cached
    assert air["source"] == "qweather"
    assert air["aqi"] == 124
    assert air["category"] == "轻度污染"
    assert air["pm2p5"] == 86
    assert air["region"] == "陕西省，西安市"
    assert indices["indices"][0]["name"] == "穿衣指数"
    assert indices["indices"][0]["category"] == "较冷"
    assert warning["count"] == 1
    assert warning["warnings"][0]["type"] == "大风"
    assert warning["warnings"][0]["start"] == "2026-12-12 10:00"


def test_qweather_warning_empty_has_message() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/geo/v2/city/lookup":
            return httpx.Response(
                200,
                json={
                    "code": "200",
                    "location": [{"id": "101110101", "name": "西安", "adm1": "陕西省"}],
                },
            )
        return httpx.Response(200, json={"code": "200", "warning": []})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    settings = Settings(
        default_city="西安",
        qweather_api_key="test-key",
        qweather_api_host="qweather.test",
    )
    service = WeatherService(settings, client=client)

    async def run() -> dict:
        try:
            return await service.get_weather_warning("西安")
        finally:
            await client.aclose()

    result = asyncio.run(run())
    assert result["count"] == 0
    assert result["warnings"] == []
    assert "没有生效" in result["message"]
