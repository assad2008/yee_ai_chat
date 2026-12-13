"""Tests for the local tools: calculate, city time, solar terms and holidays."""
from __future__ import annotations

import asyncio
import datetime as dt
import json

import pytest

from app.knowledge import calc
from app.knowledge.city_tz import resolve_city_timezone
from app.knowledge.cn_holidays import holiday_report, holiday_year, status_for
from app.core.settings import Settings
from app.knowledge.solar_terms import solar_terms, term_context
from app.agent.tools import ToolRegistry


class FakeWeather:
    async def get_weather(self, city: str | None, days: int) -> dict:
        return {"city": city or "西安", "days": days, "source": "fake"}

    async def aclose(self) -> None:
        return None


def make_registry() -> ToolRegistry:
    return ToolRegistry(Settings(default_city="西安"), weather=FakeWeather(), search=None)


def test_registry_registers_local_tools() -> None:
    names = [spec["function"]["name"] for spec in make_registry().specs()]
    assert "calculate" in names
    assert "get_solar_term" in names
    assert "get_holiday" in names
    assert names.count("get_current_datetime") == 1


def test_calculate_expression_and_units() -> None:
    registry = make_registry()
    result = json.loads(
        asyncio.run(registry.execute("calculate", '{"expression":"(12+8)*3"}'))
    )
    assert result["result"] == 60

    result = json.loads(
        asyncio.run(registry.execute("calculate", '{"expression":"sqrt(16)+2**3"}'))
    )
    assert result["result"] == 12

    result = json.loads(
        asyncio.run(
            registry.execute(
                "calculate",
                '{"value":100,"from_unit":"公里","to_unit":"英里"}',
            )
        )
    )
    assert result["result"] == pytest.approx(62.1371192237)

    result = json.loads(
        asyncio.run(
            registry.execute(
                "calculate",
                '{"value":0,"from_unit":"摄氏度","to_unit":"华氏度"}',
            )
        )
    )
    assert result["result"] == 32

    result = json.loads(
        asyncio.run(
            registry.execute(
                "calculate", '{"value":1,"from_unit":"kg","to_unit":"斤"}'
            )
        )
    )
    assert result["result"] == 2


def test_calculate_rejects_unsafe_or_invalid_input() -> None:
    with pytest.raises(calc.CalcError):
        calc.evaluate_expression("__import__('os').system('echo hi')")
    with pytest.raises(calc.CalcError):
        calc.evaluate_expression("1/0")
    with pytest.raises(calc.CalcError):
        calc.evaluate_expression("9**9**9")
    with pytest.raises(calc.CalcError):
        calc.convert_units(1, "公里", "公斤")

    assert calc.evaluate_expression("（12＋8）×3")["result"] == 60

    registry = make_registry()
    result = json.loads(
        asyncio.run(
            registry.execute(
                "calculate", '{"expression":"1+1","from_unit":"米","to_unit":"公里"}'
            )
        )
    )
    assert "error" in result


def test_datetime_city_and_timezone() -> None:
    registry = make_registry()

    result = json.loads(
        asyncio.run(
            registry.execute("get_current_datetime", '{"timezone":"Asia/Tokyo"}')
        )
    )
    assert result["timezone"] == "Asia/Tokyo"
    assert result["utc_offset"] == "+09:00"

    result = json.loads(
        asyncio.run(registry.execute("get_current_datetime", '{"city":"东京"}'))
    )
    assert result["timezone"] == "Asia/Tokyo"
    assert result["city"] == "东京"

    result = json.loads(
        asyncio.run(registry.execute("get_current_datetime", '{"city":"纽约"}'))
    )
    assert result["timezone"] == "America/New_York"

    result = json.loads(
        asyncio.run(registry.execute("get_current_datetime", '{"city":"New York"}'))
    )
    assert result["timezone"] == "America/New_York"

    result = json.loads(
        asyncio.run(
            registry.execute("get_current_datetime", '{"timezone":"Mars/Olympus"}')
        )
    )
    assert "error" in result

    with pytest.raises(ValueError):
        resolve_city_timezone("火星", None, "Asia/Shanghai")


def test_solar_terms_known_dates() -> None:
    terms = {term["name"]: term["date"] for term in solar_terms(2024)}
    assert terms["立春"] == "2024-02-04"
    assert terms["春分"] == "2024-03-20"
    assert terms["夏至"] == "2024-06-21"
    assert terms["秋分"] == "2024-09-22"
    assert terms["冬至"] == "2024-12-21"

    terms = {term["name"]: term["date"] for term in solar_terms(2025)}
    assert terms["立春"] == "2025-02-03"
    assert terms["冬至"] == "2025-12-21"

    context = term_context(dt.date(2026, 12, 12))
    assert context["current"]["name"] == "大雪"
    assert context["next"]["name"] == "冬至"
    assert context["days_until_next"] == 10


def test_solar_term_tool() -> None:
    registry = make_registry()
    result = json.loads(
        asyncio.run(
            registry.execute(
                "get_solar_term", '{"year":2025,"name":"立春"}'
            )
        )
    )
    assert result["name"] == "立春"
    assert result["date"] == "2025-02-03"

    result = json.loads(
        asyncio.run(registry.execute("get_solar_term", '{"year":2024}'))
    )
    assert len(result["terms"]) == 24
    assert result["terms"][0]["name"] == "小寒"

    result = json.loads(
        asyncio.run(registry.execute("get_solar_term", '{"year":2024,"name":"不存在"}'))
    )
    assert "error" in result


def test_holiday_2026_table_and_status() -> None:
    report = holiday_report(2026, dt.date(2026, 12, 12))
    spring = next(item for item in report["holidays"] if item["name"] == "春节")
    assert spring == {
        "name": "春节",
        "start": "2026-02-15",
        "end": "2026-02-23",
        "days": 9,
        "workdays": ["2026-02-14", "2026-02-28"],
    }

    national = status_for(dt.date(2026, 10, 1))
    assert national["is_holiday"] is True
    assert national["holiday_name"] == "国庆节"
    assert national["is_rest_day"] is True

    makeup = status_for(dt.date(2026, 10, 10))
    assert makeup["is_makeup_workday"] is True
    assert makeup["makeup_for"] == "国庆节"
    assert makeup["is_rest_day"] is False

    weekend = status_for(dt.date(2026, 12, 12))
    assert weekend["is_rest_day"] is True
    assert weekend["is_holiday"] is False

    assert report["next_holiday"]["name"] == "元旦"
    assert report["next_holiday"]["start"] == "2027-01-01"
    assert report["next_holiday"]["days_until"] == 20


def test_holiday_2027_and_unknown_year() -> None:
    report = holiday_year(2027)
    assert len(report["holidays"]) == 7
    assert report["holidays"][1]["name"] == "春节"
    assert report["holidays"][1]["days"] == 9
    assert report["holidays"][1]["workdays"] == ["2027-01-31", "2027-02-14"]

    with pytest.raises(ValueError):
        holiday_year(2025)


def test_holiday_tool() -> None:
    registry = make_registry()

    result = json.loads(
        asyncio.run(registry.execute("get_holiday", '{"date":"2026-10-01"}'))
    )
    assert result["status"]["holiday_name"] == "国庆节"

    result = json.loads(
        asyncio.run(registry.execute("get_holiday", '{"year":2027}'))
    )
    assert result["year"] == 2027
    assert len(result["holidays"]) == 7

    result = json.loads(
        asyncio.run(registry.execute("get_holiday", '{"year":2025}'))
    )
    assert "error" in result

    result = json.loads(
        asyncio.run(registry.execute("get_holiday", '{"date":"2025-10-01"}'))
    )
    assert "error" in result
