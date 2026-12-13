from __future__ import annotations

import pytest

from app.agent.intent import INTENT_END, INTENT_SHOW_DISPLAY, detect_intent


@pytest.mark.parametrize(
    "text",
    [
        "对话结束",
        "对话结束。",
        "好了，对话结束吧",
        "不想对话",
        "我不想对话了",
        "结束对话",
        "不聊了",
        "再见",
        "拜拜！",
        "下次见",
    ],
)
def test_end_intents(text: str) -> None:
    assert detect_intent(text) == INTENT_END


@pytest.mark.parametrize(
    "text",
    [
        "屏幕显示",
        "屏幕显示。",
        "帮我屏幕显示一下",
        "显示屏幕",
        "显示天气",
        "回家模式",
    ],
)
def test_show_display_intents(text: str) -> None:
    assert detect_intent(text) == INTENT_SHOW_DISPLAY


@pytest.mark.parametrize(
    "text",
    [
        "今天天气怎么样",
        "给我讲个再见的故事",
        "为什么屏幕会显示天气",
        "",
        "   ",
        "你好呀",
    ],
)
def test_normal_chat_is_not_a_command(text: str) -> None:
    assert detect_intent(text) is None
