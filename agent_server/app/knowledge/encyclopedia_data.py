"""Locally reviewed primary-level encyclopedia quizzes and daily knowledge.

Every item has a deterministic answer and a source note.  These are curated
general-knowledge facts, not model-generated claims.  Dates for "today in
history" are optional; callers must clearly say when today's date has no
entry instead of inventing one.
"""
from __future__ import annotations

import datetime as dt
import hashlib
from typing import Any

TOPIC_LABELS = {
    "dinosaur": "恐龙",
    "astronomy": "天文",
    "history": "历史",
    "general": "科学常识",
    "mixed": "百科综合",
}


def _q(
    question_id: str,
    topic: str,
    question: str,
    answer: bool,
    explanation: str,
    source: str,
) -> dict[str, Any]:
    return {
        "id": question_id,
        "topic": topic,
        "question": question,
        "answer": answer,
        "answer_text": "对" if answer else "错",
        "explanation": explanation,
        "source": source,
        "stage": "primary",
        "review_status": "approved",
    }


QUIZ_QUESTIONS: list[dict[str, Any]] = [
    _q("kq-dino-001", "dinosaur", "霸王龙生活在白垩纪晚期。", True, "霸王龙是最有名的白垩纪大型肉食恐龙之一。", "古生物馆科普资料"),
    _q("kq-dino-002", "dinosaur", "恐龙和现代鸟类完全没有亲缘关系。", False, "许多证据表明鸟类是兽脚类恐龙的后代。", "自然历史博物馆展陈资料"),
    _q("kq-dino-003", "dinosaur", "梁龙的脖子很长。", True, "梁龙是蜥脚类恐龙，以长颈、长尾和四足行走著称。", "古生物馆科普资料"),
    _q("kq-dino-004", "dinosaur", "翼龙属于恐龙。", False, "翼龙是恐龙的近亲，是飞行的爬行动物，不属于恐龙本身。", "自然历史博物馆展陈资料"),
    _q("kq-dino-005", "dinosaur", "三角龙是植食性恐龙。", True, "三角龙有喙状嘴和植物性食物，属于植食恐龙。", "古生物馆科普资料"),
    _q("kq-dino-006", "dinosaur", "所有恐龙都生活在同一个时代。", False, "恐龙在地球上生活了一亿多年，不同种类出现的时代并不相同。", "古生物馆科普资料"),
    _q("kq-astro-001", "astronomy", "月球是地球的天然卫星。", True, "月球围绕地球公转，是地球唯一的天然卫星。", "天文馆科普资料"),
    _q("kq-astro-002", "astronomy", "太阳系中最大的行星是木星。", True, "木星的质量和体积都大于太阳系其他行星。", "天文馆科普资料"),
    _q("kq-astro-003", "astronomy", "光年是时间单位。", False, "光年是距离单位，表示光在真空中一年走过的距离。", "天文馆科普资料"),
    _q("kq-astro-004", "astronomy", "金星是太阳系中离太阳最近的行星。", False, "水星离太阳最近，金星是离地球最近的行星。", "天文馆科普资料"),
    _q("kq-astro-005", "astronomy", "地球自转一周大约是一天。", True, "地球自转形成了昼夜更替，约二十四小时转一周。", "天文馆科普资料"),
    _q("kq-astro-006", "astronomy", "月相变化与月球绕地球公转有关。", True, "月球绕地球运行时，被太阳照亮的部分朝向地球的角度不断变化。", "天文馆科普资料"),
    _q("kq-history-001", "history", "中国首座空间站是“天宫”空间站。", True, "天宫空间站是中国建造并运营的常驻空间站。", "中国航天公开科普资料"),
    _q("kq-history-002", "history", "指南针、造纸术、印刷术和火药是中国古代四大发明。", True, "这是中国古代四项重要发明的常用合称。", "历史教材基础常识"),
    _q("kq-history-003", "history", "长城全部都是秦朝修建的。", False, "今天看到的长城主要包含明长城，许多朝代都修建过长城。", "历史教材基础常识"),
    _q("kq-history-004", "history", "丝绸之路连接了古代中国和地中海沿岸等地。", True, "丝绸之路是古代亚欧之间重要的贸易和文化交流通道。", "历史教材基础常识"),
    _q("kq-history-005", "history", "活字印刷术的发明者通常被认为是毕昇。", True, "北宋毕昇发明了泥活字印刷术，这是印刷史上的重要进步。", "历史教材基础常识"),
    _q("kq-history-006", "history", "1969年人类首次登上月球。", True, "1969年阿波罗11号任务实现了人类首次登月。", "NASA Apollo 11 任务档案"),
    _q("kq-science-001", "general", "水在标准大气压下的沸点约为100摄氏度。", True, "在一个标准大气压下，纯水的沸点约为100摄氏度。", "小学科学基础常识"),
    _q("kq-science-002", "general", "彩虹是阳光经过水滴折射和反射形成的。", True, "阳光进入水滴时发生折射、反射和色散，形成彩虹。", "小学科学基础常识"),
    _q("kq-science-003", "general", "植物通过光合作用制造养分并释放氧气。", True, "绿色植物在光下利用二氧化碳和水制造有机物，并释放氧气。", "小学科学基础常识"),
    _q("kq-science-004", "general", "声音在真空中传播得比空气中快。", False, "声音传播需要介质，真空中不能传播声音。", "小学科学基础常识"),
    _q("kq-science-005", "general", "蝙蝠属于鸟类。", False, "蝙蝠是哺乳动物，会飞不等于属于鸟类。", "小学科学基础常识"),
    _q("kq-science-006", "general", "地球上的潮汐主要由月球和太阳的引力引起。", True, "月球和太阳对海水的引力差异使海面周期性地涨落。", "天文馆科普资料"),
]


DAILY_FACTS: list[dict[str, Any]] = [
    {"id": "dk-001", "title": "为什么树叶到了秋天会变色", "fact": "叶子里的叶绿素在秋天逐渐减少，类胡萝卜素等颜色就显现出来了。", "source": "植物园科普资料"},
    {"id": "dk-002", "title": "蜜蜂怎样找到回家的路", "fact": "蜜蜂会利用太阳位置、地标和方向记忆回到蜂巢。", "source": "自然博物馆科普资料"},
    {"id": "dk-003", "title": "声音是怎样被听见的", "fact": "声源振动推动空气，空气中的声波传到耳朵，带动鼓膜振动。", "source": "小学科学基础常识"},
    {"id": "dk-004", "title": "为什么星星会眨眼", "fact": "星光穿过不断运动的大气层时发生折射，亮度和位置轻微变化，看起来像在闪烁。", "source": "天文馆科普资料"},
    {"id": "dk-005", "title": "恐龙蛋有多小", "fact": "不同恐龙蛋大小差别很大，已知最小的恐龙蛋只有几厘米长。", "source": "古生物馆科普资料"},
    {"id": "dk-006", "title": "海水为什么是咸的", "fact": "雨水冲刷陆地会把少量盐分带入海洋，海水蒸发后盐分留下，经过漫长积累变得很咸。", "source": "海洋馆科普资料"},
    {"id": "dk-007", "title": "彩虹有几种主要颜色", "fact": "常见彩虹可以分为红、橙、黄、绿、蓝、靛、紫七种主要色光。", "source": "小学科学基础常识"},
    {"id": "dk-008", "title": "竹子的生长速度", "fact": "有些竹子在生长旺季每天能长高一米左右，是长得很快的植物。", "source": "植物园科普资料"},
    {"id": "dk-009", "title": "月球上为什么有环形山", "fact": "月球表面没有厚厚的大气层保护，陨石撞击后留下了许多环形山。", "source": "天文馆科普资料"},
    {"id": "dk-010", "title": "骆驼的驼峰里有什么", "fact": "驼峰主要储存脂肪，可以在食物稀少时提供能量。", "source": "自然博物馆科普资料"},
    {"id": "dk-011", "title": "为什么要节约用水", "fact": "地球上可直接利用的淡水资源有限，节约用水能帮助保护生态环境。", "source": "环保科普资料"},
    {"id": "dk-012", "title": "指南针为什么能指向南北", "fact": "地球本身像一个巨大的磁体，磁针在地磁场作用下会指向南北。", "source": "物理科普基础常识"},
]


HISTORY_TODAY: list[dict[str, Any]] = [
    {
        "month": 12, "day": 24, "year": 1968,
        "title": "阿波罗8号进入月球轨道",
        "fact": "1968年12月24日，阿波罗8号成为首艘进入月球轨道的载人飞船，宇航员在月球轨道拍下了著名的“地球升起”。",
        "source": "NASA Apollo 8 任务档案",
    },
    {
        "month": 12, "day": 17, "year": 1903,
        "title": "莱特兄弟首次实现动力飞行",
        "fact": "1903年12月17日，莱特兄弟的“飞行者一号”完成了有记录的首次受控动力飞行。",
        "source": "史密森尼国家航空航天博物馆资料",
    },
    {
        "month": 7, "day": 20, "year": 1969,
        "title": "阿波罗11号登月",
        "fact": "1969年7月20日，阿波罗11号的登月舱“鹰”降落在月球表面，人类首次登上月球。",
        "source": "NASA Apollo 11 任务档案",
    },
    {
        "month": 4, "day": 24, "year": 1970,
        "title": "东方红一号发射",
        "fact": "1970年4月24日，中国成功发射第一颗人造地球卫星“东方红一号”。",
        "source": "中国航天公开科普资料",
    },
    {
        "month": 10, "day": 1, "year": 1949,
        "title": "中华人民共和国成立",
        "fact": "1949年10月1日，中华人民共和国中央人民政府成立典礼在北京举行。",
        "source": "历史教材基础常识",
    },
    {
        "month": 10, "day": 15, "year": 2003,
        "title": "中国首次载人航天飞行",
        "fact": "2003年10月15日，神舟五号飞船发射，杨利伟成为中国首位进入太空的航天员。",
        "source": "中国航天公开科普资料",
    },
]


def all_entries() -> list[dict[str, Any]]:
    return [dict(item) for item in QUIZ_QUESTIONS]


def topic_exists(topic: str) -> bool:
    return topic in TOPIC_LABELS


def questions_for_topic(topic: str = "mixed") -> list[dict[str, Any]]:
    topic = str(topic or "mixed").lower()
    if topic in {"mixed", ""}:
        return all_entries()
    return [dict(item) for item in QUIZ_QUESTIONS if item["topic"] == topic]


def history_for_date(day: dt.date) -> list[dict[str, Any]]:
    matches = [
        dict(item)
        for item in HISTORY_TODAY
        if int(item["month"]) == day.month and int(item["day"]) == day.day
    ]
    # Keep the stored list truthful: return only entries actually matching the
    # requested date; callers must not substitute a different day's event.
    return matches


def choose_daily_fact(day: dt.date, recent_ids: list[str] | None = None) -> dict[str, Any]:
    recent = set(recent_ids or [])
    ordered = sorted(
        DAILY_FACTS,
        key=lambda item: hashlib.sha256(
            f"{day.isoformat()}|{item['id']}".encode("utf-8")
        ).hexdigest(),
    )
    for item in ordered:
        if item["id"] not in recent:
            return dict(item)
    return dict(ordered[0])


__all__ = [
    "DAILY_FACTS",
    "HISTORY_TODAY",
    "QUIZ_QUESTIONS",
    "TOPIC_LABELS",
    "all_entries",
    "choose_daily_fact",
    "history_for_date",
    "questions_for_topic",
    "topic_exists",
]
