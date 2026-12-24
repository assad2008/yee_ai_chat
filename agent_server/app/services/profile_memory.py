"""Explicit preference memory and learning-summary helpers (phase three).

Only short server-owned values are persisted in ``ProfileStore``.  The helper
below never stores arbitrary model instructions, transcripts or sensitive
confessions, and always receives a server-resolved ``profile_id``.
"""
from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass
from typing import Any
from zoneinfo import ZoneInfo

from ..core.profile_store import ProfileStore, ProfileStoreError

_PUNCT_RE = re.compile(r"[\s，。！？、,.!?;；:：\"'“”‘’（）()]+")
_REMEMBER_CUE = re.compile(r"(?:请|帮我)?(?:记住|记下来|记一下|记好|以后都?|以后要|以后请|下次也)")
_FORGET_CUE = re.compile(
    r"(?:忘掉|忘记|删掉|删除|不要再记|不要记|别再记|别记|不用记|以后不要再记|以后别记|清除|清空)"
)
_QUERY_PREF_RE = re.compile(
    r"(?:我(?:的)?偏好|你喜欢我什么|你记得我(?:的)?(?:什么|哪些|偏好|喜好吗?)|"
    r"我(?:喜欢|偏好)(?:什么|哪些)|之前(?:记住|记下)了什么|你记了我什么|"
    r"我叫什么|我的名字是什么|你怎么称呼我|还记得我(?:的)?(?:什么|名字)?吗)"
)

PREFERENCE_LABELS = {
    "nickname": "称呼",
    "likes": "喜欢的事物",
    "answer_style": "回答风格",
    "practice_theme": "出题/例子主题",
}


@dataclass(slots=True)
class PreferenceIntent:
    action: str  # set | delete | delete_reference | clear
    key: str = ""
    value: str = ""
    ack: str = ""


def _clean(text: object, limit: int = 120) -> str:
    value = re.sub(r"[\x00-\x1f\x7f]", "", str(text or "")).strip()
    return value[:limit]


def _value_after(text: str, cue: str) -> str:
    match = re.search(cue, text)
    if not match:
        return ""
    value = text[match.end():]
    value = re.split(
        r"(?:吧|啊|呀|哦|，|。|！|!|；|;|以后|下次|记得|记住|可以吗|好不好)",
        value,
        maxsplit=1,
    )[0]
    return value.strip("，,。.!！？?：: ")


def indirect_change(text: str) -> bool:
    """A quoted, hypothetical, cancelled or negated command is not consent."""
    value = re.sub(r"\s+", "", text)
    if re.fullmatch(r"(?:以后)?(?:不要再记|别再记|不要记)这个[。！!]*", value):
        return False
    return bool(re.search(
        r"如果|假如|假设|要是|怎么办|怎么|如何|翻译|什么意思|会怎样|会怎么样|"
        r"例子是|我说|他说|她说|[“”‘’「」『』\"？?]|算了|先别|别再|别帮|别给|"
        r"不用帮|不想|没让|不许|不能|不要|不需要|不必|别(?:删|清|记|保存|忘|改|取消|提醒)|"
        r"还没(?:有)?(?:完成|做完|读到)|(?:吗|么|呢)[。！!]*$",
        value,
    ))


def parse_preference_request(text: object) -> PreferenceIntent | None:
    """Recognize explicit remember/forget statements, not incidental likes."""
    value = str(text or "").strip()
    compact = _PUNCT_RE.sub("", value)
    if not compact:
        return None
    if _FAKE_PREF_QUERY(compact) or indirect_change(value):
        return None

    if _FORGET_CUE.match(re.sub(r"^(?:请|帮我|请帮我|麻烦你|以后)?", "", compact)):
        if any(
            cue in compact
            for cue in (
                "以后不要再记这个",
                "不要再记这个",
                "别再记这个",
                "忘掉这个",
                "删除这个偏好",
                "不要记这个",
            )
        ):
            return PreferenceIntent(
                "delete_reference",
                ack="好，已清除刚才那一项偏好。",
            )
        if re.fullmatch(
            r"(?:请|帮我|请帮我)?(?:清空|清除|删除|删掉|忘掉|忘记)(?:我的)?"
            r"(?:全部偏好|所有偏好|全部记忆|偏好记忆|记的全部|偏好)(?:吧)?", compact
        ):
            return PreferenceIntent(
                "clear",
                ack="好，已清除这个档案里保存的偏好。之后不会再用这些偏好回答。",
            )
        if any(cue in compact for cue in ("简短", "回答风格", "回答方式", "回答偏好")):
            return PreferenceIntent(
                "delete",
                key="answer_style",
                ack="好，已经忘掉“回答要简短”的偏好。",
            )
        if any(cue in compact for cue in ("称呼", "名字", "昵称", "叫我")):
            return PreferenceIntent(
                "delete", key="nickname", ack="好，已经忘掉称呼偏好。"
            )
        if any(cue in compact for cue in ("出题", "例子", "主题")):
            return PreferenceIntent(
                "delete",
                key="practice_theme",
                ack="好，已经忘掉出题和例子主题的偏好。",
            )
        if "喜欢" in compact:
            return PreferenceIntent(
                "delete", key="likes", ack="好，已经忘掉你喜欢的事物。"
            )
        return None

    remember = bool(_REMEMBER_CUE.search(compact)) or bool(
        re.search(r"(?:以后|下次)(?:都|也|请|要)?(?:用|回答|叫我|讲)", compact)
    )
    if not remember:
        return None

    # Answer style.
    if any(
        cue in compact
        for cue in ("回答简短", "简短回答", "回答短一点", "说简洁", "回答简洁", "少说一点")
    ):
        return PreferenceIntent(
            "set",
            key="answer_style",
            value="concise",
            ack="好，我记住了：以后回答尽量简短。",
        )
    # Name / nickname.
    name_after = _value_after(
        value,
        r"(?:以后叫我|以后都叫我|记住我叫|记住我的名字是|我的名字是|我叫|叫我)",
    )
    if name_after and not any(
        cue in name_after for cue in ("什么", "谁", "吗", "吗？")
    ):
        name = name_after.strip("，,。.!！？? ")
        if 1 <= len(name) <= 16 and not any(
            cue in name for cue in ("喜欢", "以后", "记住", "回答", "出题")
        ):
            return PreferenceIntent(
                "set",
                key="nickname",
                value=name,
                ack=f"好，我记住了，以后叫你{name}。",
            )
    # Practice / example theme.
    theme_after = _value_after(
        value,
        r"(?:(?:以后|下次)?(?:出题|举例|例子|讲题)(?:的?时候)?(?:可以|都|也)?(?:用|拿|讲)|"
        r"(?:以后|下次)(?:出题|写题|题目)(?:可以|都|也)?(?:用|是)|"
        r"以后用(.+?)出题)",
    )
    if not theme_after:
        match = re.search(r"以后用(.+?)(?:来)?出题", compact)
        if match:
            theme_after = match.group(1)
    if theme_after:
        theme = theme_after.strip("，,。.!！？? ")
        if 1 <= len(theme) <= 20 and not any(
            w in theme for w in ("什么", "吗", "好吗", "可以吗")
        ):
            return PreferenceIntent(
                "set",
                key="practice_theme",
                value=theme,
                ack=f"好，我记住了：以后出题或举例时会用{theme}这个主题。",
            )
    # Explicit likes.
    like_after = _value_after(
        value,
        r"(?:记住我(?:很|最|特别)?喜欢|我喜欢|我特别喜欢你?(?:讲)?|我爱好)",
    )
    # Do not save an incidental current opinion; require an explicit remember cue.
    if like_after and remember:
        liked = like_after.strip("，,。.!！？? ")
        if 1 <= len(liked) <= 40 and not any(
            w in liked for w in ("什么", "吗", "可以吗", "好不好")
        ):
            return PreferenceIntent(
                "set",
                key="likes",
                value=liked,
                ack=f"好，我记住了：你喜欢{liked}。",
            )
    return None


def _FAKE_PREF_QUERY(compact: str) -> bool:
    """Queries such as “你记得我喜欢什么吗” are reads, not new prefs."""
    return bool(
        re.search(
            r"(?:记得|记住|喜欢)(?:我)?(?:什么|哪些|吗|没有|了吗)|"
            r"我(?:喜欢|偏好)(?:什么|哪些)|我叫什么|我的名字是什么",
            compact,
        )
    )


def apply_preference_intent(
    store: ProfileStore, profile_id: int, intent: PreferenceIntent
) -> str:
    """Persist one validated preference operation and return the spoken ack."""
    try:
        if intent.action == "clear":
            store.clear_preferences(profile_id)
            return intent.ack
        if intent.action == "delete":
            store.delete_preference(profile_id, intent.key)
            return intent.ack
        if intent.action == "set":
            store.set_preference(profile_id, intent.key, intent.value)
            return intent.ack
    except ProfileStoreError:
        return "这条偏好没有保存成功，请稍后再试。"
    return ""


def summarize_preferences(preferences: dict[str, Any]) -> str:
    parts: list[str] = []
    for key, value in preferences.items():
        if isinstance(value, (str, int, float)) and not isinstance(value, bool):
            text = _clean(value, 60)
            if not text:
                continue
            label = PREFERENCE_LABELS.get(key, key)
            if key == "answer_style" and text == "concise":
                text = "回答尽量简短"
            parts.append(f"{label}：{text}")
        if len(parts) >= 8:
            break
    return "；".join(parts)


def preference_reply(store: ProfileStore, profile_id: int, text: object) -> str | None:
    """Answer an authorized “what do you remember about me” question from DB."""
    compact = _PUNCT_RE.sub("", str(text or ""))
    if not compact or not _QUERY_PREF_RE.search(compact):
        return None
    preferences = store.list_preferences(profile_id)
    summary = summarize_preferences(preferences)
    if not summary:
        return "当前档案里还没有保存偏好。你可以明确说“记住我喜欢……”或“以后叫我……”。"
    return (
        f"当前档案保存的偏好是：{summary}。"
        "这些只在相关请求里使用；想删除可以说“忘掉我喜欢……”。"
    )


def is_preference_query(text: object) -> bool:
    compact = _PUNCT_RE.sub("", str(text or ""))
    return bool(compact and _QUERY_PREF_RE.search(compact))


def preference_prompt_note(
    store: ProfileStore,
    profile_id: int,
    alias: str = "",
    query: str = "",
) -> str:
    """Compact authorized preference note for relevant model turns only.

    A preference is omitted unless the current request relates to its kind
    (or mentions its value).  This implements least-field use instead of
    blindly injecting the whole profile into every model prompt.
    """
    saved = store.list_preferences(profile_id)
    overrides = temporary_preference_overrides(query, saved)
    preferences = {
        key: value for key, value in saved.items() if key not in overrides
    }
    preferences.update(
        {
            key: value
            for key, value in overrides.items()
            if key in PREFERENCE_LABELS and value is not None
        }
    )
    query = str(query or "")
    selected: dict[str, Any] = {}
    for key, value in preferences.items():
        text = str(value) if isinstance(value, (str, int, float)) else ""
        relevant = False
        if key == "answer_style":
            relevant = True
        elif key == "nickname":
            relevant = any(
                cue in query
                for cue in (
                    "称呼", "叫我", "名字", "昵称", "我是谁", "你好",
                    "早上好", "晚上好", "再见", "拜拜",
                )
            )
        elif key == "practice_theme":
            relevant = any(
                cue in query
                for cue in (
                    "出题", "出几道", "题目", "口算", "练习", "举例",
                    "例子", "造句", "故事", "学习",
                )
            )
        elif key == "likes":
            relevant = any(
                cue in query
                for cue in (
                    "喜欢", "爱好", "兴趣", "出题", "题目", "练习",
                    "举例", "例子", "故事", "主题",
                )
            ) or (len(text) >= 2 and text in query)
        else:
            relevant = (len(text) >= 2 and text in query) or (
                PREFERENCE_LABELS.get(key, key) in query
            )
        if relevant:
            selected[key] = value
    if not selected and not overrides:
        return ""
    summary = summarize_preferences(selected)
    parts = ["【已授权档案偏好（只在相关请求中使用，不得用于判断权限）】"]
    if alias and ("nickname" in selected or "nickname" not in overrides):
        parts.append(f"档案称呼：{_clean(alias, 30)}。")
    if summary:
        parts.append(summary + "。")
    if overrides:
        replaced = [
            f"{PREFERENCE_LABELS.get(key, key)}：{value}"
            for key, value in overrides.items()
            if value is not None and key in PREFERENCE_LABELS
        ]
        if replaced:
            parts.append("本轮临时指定：" + "；".join(replaced) + "。")
        parts.append(
            "本轮用户明确要求临时覆盖已保存偏好：不要沿用被停用的偏好、例子或称呼；"
            "这个覆盖只在当前回复有效，不修改也不删除长期偏好。"
        )
    return "".join(parts)


_TEMP_CUE_RE = re.compile(r"(?:这次|这一次|就这次|本轮|就这一轮)")
_TEMP_SUPPRESS_RE = re.compile(
    r"(?:别|不要|不用|先别|先不要|不按|别按|别再|不要再用|不要再用|不用再)"
)
_TEMP_SET_RE = re.compile(
    r"(?:这次|这一次|就这次|本轮)(?:先|就)?(?:用|拿|换成|改讲|讲)(.{1,14}?)"
    r"(?:来)?(?:举例|作为例子|作例子|当例子|出题|讲一讲|讲讲|讲)"
)


def temporary_preference_overrides(
    text: object, saved: dict[str, Any]
) -> dict[str, Any]:
    """Derive in-memory, single-turn overrides; never writes to SQLite.

    ``None`` suppresses a key for this turn, a string replaces it.  The
    dictionary is intentionally ephemeral and is not stored on any state.
    """
    query = str(text or "")
    if not saved or not _TEMP_CUE_RE.search(query):
        return {}
    overrides: dict[str, Any] = {}
    if _TEMP_SUPPRESS_RE.search(query):
        if any(
            word in query
            for word in (
                "我的偏好", "我的喜好", "我的习惯", "我的称呼", "我的名字",
                "我的例子", "刚才那个例子", "刚才的例子", "这个例子",
            )
        ):
            return {key: None for key in saved}
        for key, value in saved.items():
            if key == "answer_style":
                if any(word in query for word in ("简短", "简短点", "简洁", "直接回答", "少说")):
                    overrides[key] = None
                continue
            if key == "nickname":
                if any(word in query for word in ("叫我", "称呼", "名字", "昵称")):
                    overrides[key] = None
                continue
            value_text = str(value or "")
            if value_text and value_text in query:
                overrides[key] = None
            elif key == "practice_theme" and any(
                word in query
                for word in ("出题", "例子", "举例子", "讲题", "讲题时")
            ):
                overrides[key] = None
        # "这次别讲恐龙" where only the stored likes/practice_theme match is
        # covered by value containment above; generic “别用这个” also
        # suppresses example-related preferences.
        if not overrides and any(
            word in query for word in ("例子", "出题", "举例子", "这个")
        ):
            for key in ("likes", "practice_theme"):
                if key in saved:
                    overrides[key] = None
    match = _TEMP_SET_RE.search(query)
    if match:
        target = match.group(1).strip("，,。的 ")
        if target and not any(
            word in target for word in ("我的偏好", "我的喜好", "刚才", "原来", "别", "不")
        ):
            overrides["practice_theme"] = target[:20]
            # An explicit alternate example should not be drowned out by a
            # saved "likes" or old theme in the same prompt.
            if "likes" in saved:
                overrides["likes"] = None
    return overrides


def practice_record_from_result(
    tool_name: str,
    args: dict[str, Any],
    data: dict[str, Any],
    before: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Convert one successful staged activity result into a compact attempt."""
    if not isinstance(data, dict) or data.get("ok") is False:
        return None
    action = str(args.get("action") or "start").strip().lower()
    public = data.get("public_state") if isinstance(data.get("public_state"), dict) else {}
    if tool_name == "math_quiz":
        if action not in {
            "answer",
            "回答",
            "check",
            "next",
            "skip",
            "换一题",
            "reveal_answer",
            "show_answer",
            "公布答案",
            "告诉我答案",
            "给答案",
        }:
            return None
        before_question = (
            before.get("question")
            if isinstance(before, dict) and isinstance(before.get("question"), dict)
            else None
        )
        ref = before_question or data.get("question") or data.get("next_question") or {}
        item_id = str(ref.get("expression") or f"index:{data.get('index', '')}")[:80]
        if action in {"next", "skip", "换一题"}:
            outcome = "skipped"
        elif action in {"reveal_answer", "show_answer", "公布答案", "告诉我答案", "给答案"}:
            outcome = "revealed"
        else:
            correct = data.get("correct")
            if correct is True:
                outcome = "correct"
            elif data.get("revealed_answer") is not None:
                outcome = "revealed"
            else:
                outcome = "incorrect"
        return {
            "activity_id": "math_quiz",
            "item_id": item_id or "math",
            "skill": "math",
            "outcome": outcome,
            "hint_count": 1 if outcome in {"incorrect", "revealed"} else 0,
        }
    if tool_name == "poetry_recite":
        if action not in {"answer", "回答", "背", "recite"}:
            return None
        source = before if isinstance(before, dict) and before else public
        item = str(source.get("activity_id") or public.get("activity_id") or "poetry")
        return {
            "activity_id": item,
            "item_id": f"{item}:cursor:{source.get('cursor', public.get('cursor', ''))}",
            "skill": "poetry",
            "outcome": "correct" if data.get("correct") else "incorrect",
            "hint_count": 1 if not data.get("correct") and data.get("attempts") else 0,
        }
    if tool_name == "idiom_game":
        if action not in {"answer", "回答", "猜", "guess", "接"}:
            return None
        if data.get("reason") == "library_limit":
            outcome = "skipped"
        elif data.get("accepted") is True or data.get("correct") is True:
            outcome = "correct"
        else:
            outcome = "incorrect"
        source = before if isinstance(before, dict) and before else public
        return {
            "activity_id": str(source.get("activity_id") or "idiom_game"),
            "item_id": str(
                source.get("current") or source.get("target")
                or public.get("current") or public.get("target") or "idiom"
            ),
            "skill": "idiom",
            "outcome": outcome,
            "hint_count": 0,
        }
    if tool_name == "english_roleplay":
        if action not in {"answer", "回答", "reply"}:
            return None
        if public.get("mode") == "vocab":
            outcome = "correct" if data.get("correct") else "incorrect"
            skill = "english_vocab"
        else:
            outcome = "correct" if data.get("accepted") else "incorrect"
            skill = "english_scenario"
        source = before if isinstance(before, dict) and before else public
        activity = str(source.get("activity_id") or public.get("activity_id") or "english")
        step = source.get("step_number") or source.get("index") or source.get("completed")
        return {
            "activity_id": activity,
            "item_id": f"{activity}:step:{step if step is not None else 0}",
            "skill": skill,
            "outcome": outcome,
            "hint_count": 0,
        }
    if tool_name == "riddle_game":
        if action not in {"answer", "回答", "猜", "guess"}:
            return None
        source = before if isinstance(before, dict) and before else public
        activity = str(source.get("activity_id") or public.get("activity_id") or "riddle")
        return {
            "activity_id": activity,
            "item_id": f"{source.get('mode', public.get('mode', 'riddle'))}:{source.get('attempts', 0)}",
            "skill": "riddle",
            "outcome": "correct" if data.get("correct") else "incorrect",
            "hint_count": 0,
        }
    if tool_name == "knowledge_quiz":
        if action not in {"answer", "回答", "判断", "reveal", "回答对错"}:
            return None
        source = before if isinstance(before, dict) and before else public
        activity = str(source.get("activity_id") or "knowledge:mixed")
        question_id = str(source.get("question_id") or "knowledge")
        if action in {"reveal", "公布答案", "揭晓"}:
            outcome = "revealed"
        elif data.get("correct") is True:
            outcome = "correct"
        elif data.get("correct") is False and data.get("accepted") is False:
            return None
        elif data.get("correct") is False:
            outcome = "incorrect"
        else:
            return None
        return {
            "activity_id": activity,
            "item_id": question_id,
            "skill": "knowledge",
            "outcome": outcome,
            "hint_count": 1 if outcome in {"incorrect", "revealed"} else 0,
        }
    return None


def _zone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name or "Asia/Shanghai")
    except Exception:
        return ZoneInfo("Asia/Shanghai")


def learning_summary(
    store: ProfileStore,
    profile_id: int,
    *,
    timezone_name: str = "Asia/Shanghai",
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    """Compute explainable today counts and unresolved wrong items."""
    zone = _zone(timezone_name)
    current = now.astimezone(zone) if now is not None else dt.datetime.now(zone)
    today = current.date()
    attempts = store.list_attempts(profile_id, limit=500)
    latest: dict[tuple[str, str], str] = {}
    for item in reversed(attempts):
        latest[(item["activity_id"], item["item_id"])] = item["outcome"]
    wrong = [
        {
            "activity_id": activity,
            "item_id": item,
            "outcome": latest[(activity, item)],
        }
        for (activity, item), outcome in latest.items()
        if outcome in {"incorrect", "revealed"}
    ][:8]
    skipped = [
        {
            "activity_id": activity,
            "item_id": item,
            "outcome": latest[(activity, item)],
        }
        for (activity, item), outcome in latest.items()
        if outcome in {"skipped", "uncertain", "technical_error"}
    ][:8]
    today_attempts: list[dict[str, Any]] = []
    for item in attempts:
        try:
            stamp = dt.datetime.fromisoformat(item["created_at"])
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=dt.timezone.utc)
            if stamp.astimezone(zone).date() == today:
                today_attempts.append(item)
        except (TypeError, ValueError):
            continue
    correct_today = len(
        [item for item in today_attempts if item["outcome"] == "correct"]
    )
    hints_today = sum(1 for item in today_attempts if item["hint_count"])
    return {
        "date": today.isoformat(),
        "today_attempts": len(today_attempts),
        "today_correct": correct_today,
        "today_hints": hints_today,
        "unresolved_wrong": wrong,
        "skipped": skipped,
        "skipped_count": len(skipped),
        "recent": attempts[:8],
    }


def learning_summary_reply(summary: dict[str, Any]) -> str:
    text = (
        f"今天独立答对{summary.get('today_correct', 0)}道，"
        f"用过提示{summary.get('today_hints', 0)}次。"
    )
    wrong = summary.get("unresolved_wrong") or []
    if wrong:
        names = "、".join(str(item.get("item_id") or "") for item in wrong[:5] if item.get("item_id"))
        text += f"还有{len(wrong)}个需要复习的知识点或题目"
        if names:
            text += f"，例如：{names}"
        text += "。"
    else:
        text += "目前没有待复习的错题。"
    if summary.get("skipped_count"):
        text += f"另有{summary['skipped_count']}道跳过或待确认，没有计为答错。"
    return text


def is_learning_query(text: object) -> bool:
    compact = _PUNCT_RE.sub("", str(text or ""))
    return any(
        cue in compact
        for cue in (
            "我的学习记录",
            "学习进度",
            "今天学得怎么样",
            "今天学得怎么样",
            "今天独立答对",
            "哪些错题",
            "还有哪些错题",
            "我的错题",
            "错题有哪些",
            "复习哪些错题",
        )
    )


__all__ = [
    "PREFERENCE_LABELS",
    "PreferenceIntent",
    "apply_preference_intent",
    "is_preference_query",
    "is_learning_query",
    "learning_summary",
    "learning_summary_reply",
    "parse_preference_request",
    "practice_record_from_result",
    "preference_prompt_note",
    "preference_reply",
    "summarize_preferences",
    "temporary_preference_overrides",
]
