"""Cheap request routing for stage B.

Tools add latency because the server cannot release the first answer clause
before it knows the model will not call one.  Ordinary chat, stories and
knowledge explanations do not need tools, so they can take the early-playback
path.  Any tool-like keyword keeps the full tool path; misrouting towards tools
only costs latency, never correctness.
"""
from __future__ import annotations

TOOL_HINTS: tuple[str, ...] = (
    "天气",
    "气温",
    "温度",
    "下雨",
    "降雨",
    "雪",
    "风力",
    "空气",
    "雾霾",
    "紫外线",
    "日出",
    "日落",
    "搜索",
    "搜一下",
    "搜一搜",
    "查一下",
    "查一查",
    "查询",
    "新闻",
    "资讯",
    "计算",
    "算一下",
    "算一算",
    "等于",
    "加",
    "减",
    "乘",
    "除",
    "农历",
    "阴历",
    "日期",
    "几号",
    "星期几",
    "周几",
    "时间",
    "几点",
    "节日",
    "节气",
    "限行",
    "汇率",
    "股票",
    "翻译",
    "打开",
    "关闭",
    "显示",
    "屏幕",
    "设置",
    "提醒",
    "闹钟",
    "播放",
)


def needs_tools(text: str) -> bool:
    value = (text or "").strip()
    return any(hint in value for hint in TOOL_HINTS)
