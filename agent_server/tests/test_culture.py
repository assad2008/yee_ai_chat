"""Tests for the local culture library (poems, idioms, bedtime stories)."""
from __future__ import annotations

import asyncio
import json

import pytest

from app.knowledge.culture import CultureError, all_items, get_content, library_size
from app.core.settings import Settings
from app.agent.tools import ToolRegistry


class FakeWeather:
    async def get_weather(self, city: str | None, days: int) -> dict:
        return {"city": city or "西安", "days": days, "source": "fake"}

    async def aclose(self) -> None:
        return None


def make_registry() -> ToolRegistry:
    return ToolRegistry(Settings(default_city="西安"), weather=FakeWeather(), search=None)


def test_culture_library_sizes() -> None:
    assert library_size("poem") >= 70
    assert library_size("idiom") >= 60
    assert library_size("story") >= 10


def test_culture_data_is_well_formed() -> None:
    for poem in all_items("poem"):
        assert poem["title"]
        assert poem["author"] and poem["dynasty"]
        assert len(poem["lines"]) >= 4
        assert poem["translation"] and poem["note"] and poem["tags"]

    for idiom in all_items("idiom"):
        assert idiom["idiom"] and idiom["pinyin"]
        assert idiom["meaning"] and idiom["story"] and idiom["moral"]
        assert idiom["tags"]

    for story in all_items("story"):
        assert story["title"]
        assert len(story["story"]) >= 50
        assert story["moral"] and story["tags"]


def test_poem_by_title() -> None:
    poem = get_content("poem", title="静夜思")
    assert poem["kind"] == "poem"
    assert poem["title"] == "静夜思"
    assert poem["author"] == "李白"
    assert "床前明月光" in poem["content"]
    assert poem["translation"]
    assert poem["tags"]

    poem = get_content("poem", title="竹里馆")
    assert poem["author"] == "王维"
    assert "明月来相照" in poem["content"]


def test_idiom_fields() -> None:
    idiom = get_content("idiom", title="守株待兔")
    assert idiom["kind"] == "idiom"
    assert idiom["idiom"] == "守株待兔"
    assert "农夫" in idiom["story"]
    assert idiom["meaning"]
    assert idiom["moral"]

    idiom = get_content("idiom", title="三顾茅庐")
    assert idiom["pinyin"] == "sān gù máo lú"
    assert "刘备" in idiom["story"]


def test_story_by_title_and_random() -> None:
    story = get_content("story", title="小月亮找朋友")
    assert story["kind"] == "story"
    assert story["title"] == "小月亮找朋友"
    assert "小月亮" in story["story"]
    assert story["moral"]

    random_story = get_content("story")
    assert random_story["kind"] == "story"
    assert random_story["story"]


def test_keyword_and_author_search() -> None:
    poem = get_content("poem", keyword="月亮")
    assert poem["kind"] == "poem"
    assert "月亮" in json.dumps(poem, ensure_ascii=False)

    story = get_content("story", keyword="友谊")
    assert story["kind"] == "story"

    poem = get_content("poem", author="李白")
    assert poem["author"] == "李白"

    with pytest.raises(CultureError):
        get_content("story", author="李白")


def test_culture_errors() -> None:
    with pytest.raises(CultureError):
        get_content("poem", title="不存在的诗")
    with pytest.raises(CultureError):
        get_content("movie")


def test_culture_tool() -> None:
    registry = make_registry()
    names = [spec["function"]["name"] for spec in registry.specs()]
    assert "get_culture_content" in names

    result = json.loads(
        asyncio.run(
            registry.execute(
                "get_culture_content", '{"kind":"poem","title":"静夜思"}'
            )
        )
    )
    assert result["author"] == "李白"
    assert "床前明月光" in result["content"]

    result = json.loads(
        asyncio.run(
            registry.execute(
                "get_culture_content", '{"kind":"idiom","keyword":"坚持"}'
            )
        )
    )
    assert result["kind"] == "idiom"

    result = json.loads(
        asyncio.run(registry.execute("get_culture_content", '{"kind":"story"}'))
    )
    assert result["kind"] == "story"

    result = json.loads(
        asyncio.run(
            registry.execute("get_culture_content", '{"kind":"poem","title":"没有这首"}')
        )
    )
    assert "error" in result
