from __future__ import annotations

import asyncio

from app.agent.tools import ToolRegistry
from app.core.settings import Settings


class DummyService:
    async def aclose(self) -> None:
        return None


def test_disabled_tools_are_hidden_and_rejected() -> None:
    settings = Settings()
    settings.disabled_tools = ("get_weather",)
    tools = ToolRegistry(settings, weather=DummyService(), search=DummyService())
    try:
        names = {spec["function"]["name"] for spec in tools.specs()}
        assert "get_weather" not in names
        assert "get_current_datetime" in names

        catalog = {item["name"]: item["enabled"] for item in tools.catalog()}
        assert catalog["get_weather"] is False
        assert catalog["get_current_datetime"] is True

        result = asyncio.run(tools.execute("get_weather", {}, None))
        assert "禁用" in result
    finally:
        asyncio.run(tools.aclose())
