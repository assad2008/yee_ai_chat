from __future__ import annotations

import pytest

from app.agent.device_intent import detect_device_intent
from app.agent.intent import INTENT_END, detect_intent


@pytest.mark.parametrize(
    ("text", "action", "params"),
    [
        ("现在音量多少", "get_status", {"section": "audio"}),
        ("音量调到百分之五十", "set_volume", {"percent": 50}),
        ("声音调到50", "set_volume", {"percent": 50}),
        ("音量五十", "set_volume", {"percent": 50}),
        ("把音量调到一半", "set_volume", {"percent": 50}),
        ("音量调到五成", "set_volume", {"percent": 50}),
        ("把音量设到四十", "set_volume", {"percent": 40}),
        ("小艾，声音再大点儿", "adjust_volume", {"delta": 10}),
        ("声音调大一点", "adjust_volume", {"delta": 10}),
        ("音量调小一点", "adjust_volume", {"delta": -10}),
        ("小声一点", "adjust_volume", {"delta": -10}),
        ("音量调高十", "adjust_volume", {"delta": 10}),
        ("音量增加百分之十", "adjust_volume", {"delta": 10}),
        ("音量加五个点", "adjust_volume", {"delta": 5}),
        ("音量降二十", "adjust_volume", {"delta": -20}),
        ("小艾，帮我把音量再加四", "adjust_volume", {"delta": 4}),
        ("声音减2", "adjust_volume", {"delta": -2}),
        ("喇叭提高10%", "adjust_volume", {"delta": 10}),
        ("把屏幕亮度降低十个百分点", "adjust_brightness", {"delta": -10}),
        ("你能把音量调小一点吗", "adjust_volume", {"delta": -10}),
        ("静音", "set_mute", {"enabled": True}),
        ("把声音关掉", "set_mute", {"enabled": True}),
        ("恢复声音", "set_mute", {"enabled": False}),
        ("取消静音", "set_mute", {"enabled": False}),
        ("把音量恢复到默认", "reset_audio", {}),
        ("音量调到零", "set_mute", {"enabled": True}),
        ("屏幕亮度多少", "get_status", {"section": "display"}),
        ("屏幕暗一点", "adjust_brightness", {"delta": -10}),
        ("亮一点", "adjust_brightness", {"delta": 10}),
        ("亮度调到三成", "set_brightness", {"percent": 30}),
        ("关屏", "set_screen", {"on": False}),
        ("打开屏幕", "set_screen", {"on": True}),
        ("亮屏", "set_screen", {"on": True}),
        ("屏幕保持常亮", "set_display_policy", {"dim_s": 0, "off_s": 0}),
        ("半分钟后自动调暗", "set_display_policy", {"dim_s": 30}),
        ("一分钟不用就关屏", "set_display_policy", {"off_s": 60}),
        ("每次闲置十分钟关屏", "set_display_policy", {"off_s": 600}),
        ("不要在自动关屏", "set_display_policy", {"off_s": 0}),
        ("不显示对话字幕", "set_captions", {"enabled": False}),
        ("回到时钟", "show_page", {"page": "clock"}),
        ("显示时间", "show_page", {"page": "clock"}),
        ("显示设备信息", "show_page", {"page": "device"}),
        ("开启夜间模式", "set_scene", {"name": "night"}),
        ("开启省电模式", "set_scene", {"name": "eco"}),
        ("省点电吧", "set_scene", {"name": "eco"}),
        ("恢复正常模式", "set_scene", {"name": "normal"}),
        ("我要睡觉了", "set_scene", {"name": "sleep"}),
        ("说慢点", "change_speech_rate", {"delta": -50}),
        ("说快些", "change_speech_rate", {"delta": 50}),
        ("恢复默认语速", "reset_speech_rate", {}),
        ("换成知小白", "select_voice", {"candidate": "知小白"}),
        ("记住现在的音量", "save_preferences", {"section": "audio"}),
        ("以后就用这个音量", "save_preferences", {"section": "audio"}),
        ("网络好吗", "get_status", {"section": "network"}),
        ("固件什么版本", "get_status", {"section": "system"}),
        ("设备有没有问题", "get_status", {"section": "summary"}),
        ("你的IP是多少", "show_page", {"page": "device"}),
        ("开启安静模式", "set_scene", {"name": "quiet"}),
        ("显示天气", "show_page", {"page": "weather"}),
        ("显示西安天气", "show_page", {"page": "weather", "city": "西安"}),
        ("显示今天日期", "show_page", {"page": "calendar"}),
        ("打开日历", "show_page", {"page": "calendar"}),
        ("开灯", "set_led", {"mode": "solid"}),
        ("关掉小灯", "set_led", {"mode": "off"}),
        ("把灯换成蓝色", "set_led", {"color": "blue"}),
        ("把灯调暗", "set_led", {"delta": -10}),
        ("小灯亮度调到百分之三十", "set_led", {"brightness": 30}),
        ("开启呼吸灯", "set_led", {"mode": "breath"}),
        ("开启彩虹模式", "set_led", {"mode": "rainbow"}),
        ("开启对话指示灯", "set_led", {"mode": "status"}),
        ("打开小夜灯", "set_led", {"mode": "night"}),
        ("我要开始学习了", "set_scene", {"name": "study"}),
        ("开启故事模式", "set_scene", {"name": "story"}),
        ("刚才没有听清，再说一遍", "repeat_last_reply", {}),
        ("退出故事模式", "set_scene", {"name": "normal"}),
    ],
)
def test_control_commands(text: str, action: str, params: dict) -> None:
    result = detect_device_intent(text)
    assert result.decision == "execute", (text, result)
    assert result.action == action, (text, result)
    assert result.params == params, (text, result)


@pytest.mark.parametrize(
    ("text", "decision"),
    [
        ("音量调到一百五", "clarify"),
        ("把音量调到十五，不对，五十", "clarify"),
        ("把亮度调到", "clarify"),
        ("关掉它", "clarify"),
        ("恢复默认", "clarify"),
        ("别把音量调大", "deny"),
        ("别关屏", "deny"),
        ("别结束对话", "deny"),
        ("把‘关掉屏幕’翻译成英语", "chat"),
        ("为什么屏幕会显示天气", "chat"),
        ("小熊说我要睡觉了的故事", "chat"),
        ("你可以调节音量吗", "clarify"),
        ("刚才几点", "chat"),
        ("今天天气怎么样", "chat"),
        ("西安明天天气怎么样", "chat"),
        ("灯关了，再把音量提高", "clarify"),
        ("十分钟后关屏", "unsupported"),
        ("十分钟后关灯", "unsupported"),
        ("把Wi-Fi密码念出来", "deny"),
        ("把音量减半", "clarify"),
        ("换个声音", "clarify"),
        ("讲个小熊的故事", "chat"),
    ],
)
def test_non_execute_decisions(text: str, decision: str) -> None:
    result = detect_device_intent(text)
    assert result.decision == decision, (text, result)
    if decision != "chat":
        assert result.reply


@pytest.mark.parametrize(
    "text",
    [
        "2+4", "二加四", "2 加 ４ 等于几？", "小艾，帮我算一下二加四是多少",
        "四十七加十三", "三减二等于多少", "一百减半是多少", "二加四再减一",
        "加四", "再减二", "今天气温升五度", "小明有两个苹果再加四个有几个",
    ],
)
def test_arithmetic_never_adjusts_device(text: str) -> None:
    result = detect_device_intent(text, last_target="volume", last_target_at=100, now=101)
    assert result.decision == "chat"
    assert not result.action


def test_inheritance_only_within_window() -> None:
    result = detect_device_intent("再小一点", last_target="volume", last_target_at=100.0, now=110.0)
    assert result.action == "adjust_volume" and result.params == {"delta": -10}
    stale = detect_device_intent("再小一点", last_target="volume", last_target_at=100.0, now=130.0)
    assert stale.decision == "clarify"
    none = detect_device_intent("再小一点", now=10.0)
    assert none.decision == "clarify"
    bri = detect_device_intent("再暗一点", last_target="brightness", last_target_at=100.0, now=105.0)
    assert bri.action == "adjust_brightness" and bri.params == {"delta": -10}
    rate = detect_device_intent("再快一点", last_target="speech_rate", last_target_at=100.0, now=105.0)
    assert rate.action == "change_speech_rate" and rate.params == {"delta": 50}


def test_session_scope_for_temporary_phrase() -> None:
    result = detect_device_intent("暂时小声一点")
    assert result.action == "adjust_volume"
    assert result.scope == "session"
    assert result.persist is False


def test_legacy_negation_guard() -> None:
    assert detect_intent("别结束对话") != INTENT_END
    assert detect_intent("不想聊了") == INTENT_END
    assert detect_intent("关屏") is None


@pytest.mark.parametrize(
    "text",
    [
        "电量多少",
        "现在电量还有多少",
        "还剩多少电",
        "还有多少电量",
        "电池还有多少电",
        "查一下电量",
        "帮我看看还剩多少电",
        "你能读电量吗",
        "支持电量查询吗",
        "电池还有电吗",
        "还剩百分之多少的电",
    ],
)
def test_battery_queries_route_to_status(text: str) -> None:
    result = detect_device_intent(text)
    assert result.decision == "execute", (text, result)
    assert result.action == "get_status", (text, result)
    assert result.params == {"section": "battery"}, (text, result)


@pytest.mark.parametrize("text", ["电池怎么充电", "手机还有多少电", "电池是什么原理"])
def test_battery_non_queries_stay_chat(text: str) -> None:
    assert detect_device_intent(text).decision == "chat", text
