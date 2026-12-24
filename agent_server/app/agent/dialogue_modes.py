"""Session-scoped dialogue style preferences (never a personal memory store).

The user does not need to remember mode names: ordinary phrases such as
"先听我说，不要建议" or "直接回答我" update a small state attached to the
current WebSocket session.  Only the currently relevant instruction is
appended to the model system prompt.  Shared safety rules, tool permissions
and activity state remain authoritative.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

_SPACE_RE = re.compile(r"\s+")

MODE_LABELS: dict[str, str] = {
    "auto": "日常闲聊",
    "listen": "倾听",
    "concise": "简洁直接",
    "guided": "引导式学习",
    "stepwise": "分步解释",
    "debate": "辩论/反向教学",
    "roleplay": "创意角色扮演",
    "english": "英语练习",
    "bedtime": "睡前轻声",
    "explore": "知识探索",
}


@dataclass(slots=True)
class DialogueModeState:
    mode: str = "auto"
    max_sentences: int = 3
    correction_timing: str = "immediate"
    transitions: int = 0
    # Only short assistant wording fingerprints are kept (not user text).
    recent_openers: list[str] = field(default_factory=list)
    recent_endings: list[str] = field(default_factory=list)

    def reset(self) -> None:
        self.mode = "auto"
        self.max_sentences = 3
        self.correction_timing = "immediate"
        self.transitions = 0
        self.recent_openers = []
        self.recent_endings = []

    def snapshot(self) -> dict:
        return {
            "mode": self.mode,
            "label": MODE_LABELS.get(self.mode, self.mode),
            "max_sentences": self.max_sentences,
            "correction_timing": self.correction_timing,
            "transitions": self.transitions,
        }

    def note_assistant(self, text: object) -> None:
        """Remember at most six short opener/ending fingerprints for variety."""
        cleaned = re.sub(r"\s+", "", str(text or ""))
        if not cleaned:
            return
        first = re.split(r"[，。！？；,.!?;]", cleaned, maxsplit=1)[0][:8]
        if first:
            self.recent_openers.append(first)
            del self.recent_openers[:-6]
        pieces = [piece for piece in re.split(r"[。！？!?]", cleaned) if piece.strip()]
        if pieces:
            ending = pieces[-1].strip("，,。！？!?；;：: ")[-12:]
            if ending:
                self.recent_endings.append(ending)
                del self.recent_endings[:-6]


@dataclass(slots=True)
class ModeTurn:
    action: str  # set | clear | advice_request | none
    mode: str = "auto"
    ack: str = ""
    max_sentences: int | None = None
    correction_timing: str | None = None
    changes: dict | None = None


def _clean(text: object) -> str:
    return _SPACE_RE.sub("", str(text or "").strip())


def interpret_mode_turn(
    text: object,
    state: DialogueModeState,
    *,
    quiz_active: bool = False,
    english_active: bool = False,
) -> ModeTurn:
    """Recognize a session style change or a per-turn advice request."""
    value = _clean(text)
    if not value:
        return ModeTurn("none")
    # In an active quiz these phrases belong to the activity policy, not a
    # generic dialogue style, except explicit exit of listening.
    if quiz_active and any(
        phrase in value
        for phrase in (
            "先别给答案",
            "别直接告诉我答案",
            "不要给答案",
            "不要直接告诉我答案",
            "先让我猜",
        )
    ):
        return ModeTurn("none")

    if state.mode == "listen" and any(
        phrase in value
        for phrase in (
            "现在你觉得怎么办",
            "你觉得我该怎么办",
            "你觉得怎么办",
            "你怎么看",
            "给我点建议",
            "说说你的建议",
            "现在可以给建议",
        )
    ):
        return ModeTurn("advice_request", mode="listen")

    if any(
        phrase in value
        for phrase in (
            "正常聊吧",
            "回到正常聊天",
            "不用只听我说",
            "可以给我建议了",
            "退出倾听",
            "不用先听我说",
            "结束倾听",
            "恢复普通聊天",
        )
    ):
        return ModeTurn(
            "clear",
            mode="auto",
            ack="好，我们回到平常的聊天方式。",
            changes={"mode": "auto"},
        )

    if any(
        phrase in value
        for phrase in (
            "先听我说",
            "只听我说",
            "让我说完",
            "先别讲道理",
            "不要建议",
            "别给建议",
            "不要给建议",
            "不听建议",
            "只想说说",
            "只想倾诉",
            "我还没说完",
            "先让我倾诉",
        )
    ):
        return ModeTurn(
            "set",
            mode="listen",
            ack="好，我先听你说，不急着给建议，也不打断你。",
            changes={"mode": "listen"},
        )

    if any(
        phrase in value
        for phrase in (
            "我想弄懂",
            "我想弄明白",
            "带我弄懂",
            "我想探索一下",
            "讲讲它的原理",
            "这是什么原理",
        )
    ):
        return ModeTurn(
            "set",
            mode="explore",
            ack="好，我们先抓住最关键的缘由，你再告诉我哪一层想继续弄懂。",
            changes={"mode": "explore"},
        )

    if any(
        phrase in value
        for phrase in (
            "先聊完再纠错",
            "先别纠正我",
            "先别纠错",
            "说完再纠错",
            "最后再纠错",
            "先听我说完再纠错",
        )
    ):
        return ModeTurn(
            "set",
            mode=state.mode,
            ack="好，我先不一边听一边纠正，等这段说完再集中反馈。",
            correction_timing="end",
            changes={"correction_timing": "end"},
        )
    if any(phrase in value for phrase in ("现在纠正我", "马上纠错", "边聊边纠错")):
        return ModeTurn(
            "set",
            mode=state.mode,
            ack="好，我会在表达后及时提醒你，但不打断你的意思。",
            correction_timing="immediate",
            changes={"correction_timing": "immediate"},
        )

    if any(
        phrase in value
        for phrase in (
            "别直接告诉我答案",
            "不要直接告诉我答案",
            "先别告诉我答案",
            "先别给答案",
            "先让我猜",
            "不要先说答案",
            "先提示我",
        )
    ):
        return ModeTurn(
            "set",
            mode="guided",
            ack="好，我不直接说答案，只给你下一步提示，等你自己试试。",
            changes={"mode": "guided"},
        )

    if any(
        phrase in value
        for phrase in (
            "直接回答",
            "别问我问题",
            "别再问我问题",
            "不要反问我",
            "简短一点",
            "说简短点",
            "简单回答",
            "长话短说",
            "太长了",
        )
    ):
        update = ModeTurn(
            "set",
            mode="concise",
            ack="好，我直接说重点，少反问，尽量简短。",
            changes={"mode": "concise"},
        )
        if "太长了" in value:
            update.max_sentences = 2
            update.changes = {"mode": "concise", "max_sentences": 2}
        return update

    if any(
        phrase in value
        for phrase in (
            "讲简单点",
            "再讲简单点",
            "能再讲简单点吗",
            "换个例子",
            "换个说法",
            "没听懂",
            "说慢一点",
            "慢慢讲",
            "一步一步讲",
        )
    ):
        return ModeTurn(
            "set",
            mode="stepwise",
            ack="好，我换成更简单的说法，一次讲一步，再举个例子。",
            changes={"mode": "stepwise"},
        )

    if any(
        phrase in value
        for phrase in (
            "你来反驳我",
            "反驳我",
            "今天我当老师",
            "我来当老师",
            "你来当学生",
            "我们辩论",
            "开始辩论",
        )
    ):
        return ModeTurn(
            "set",
            mode="debate",
            ack="好，我们一次讨论一个观点，我也会区分事实和看法。",
            changes={"mode": "debate"},
        )

    if any(
        phrase in value
        for phrase in (
            "一起编个故事",
            "一起编首诗",
            "我们一起创作",
            "角色扮演",
            "你来扮演",
            "我们来演戏",
        )
    ):
        return ModeTurn(
            "set",
            mode="roleplay",
            ack="好，我们一起创作，情节由你来决定。",
            changes={"mode": "roleplay"},
        )

    if any(
        phrase in value
        for phrase in (
            "只说英语",
            "用英语和我聊天",
            "一直说英语",
            "请用英语",
        )
    ):
        return ModeTurn(
            "set",
            mode="english",
            ack="Okay, let's practise English together.",
            changes={"mode": "english"},
        )

    if any(
        phrase in value
        for phrase in ("轻轻地讲", "轻轻讲", "慢慢地讲个故事", "睡前轻声讲")
    ):
        return ModeTurn(
            "set",
            mode="bedtime",
            ack="好，我轻轻地讲，讲完就安静下来。",
            changes={"mode": "bedtime"},
        )

    return ModeTurn("none")


def compose_mode_note(
    state: DialogueModeState,
    *,
    advice_requested: bool = False,
) -> str:
    """Build one compact instruction block for the current session style."""
    mode = state.mode
    if (
        mode == "auto"
        and state.correction_timing == "immediate"
        and not advice_requested
        and not state.recent_openers
        and not state.recent_endings
    ):
        return ""
    lines = ["【本轮对话方式（不改变共享安全规则、事实判定和工具权限）】"]
    if mode == "listen":
        if advice_requested:
            lines.append(
                "用户此前要求先倾听，此刻已明确询问你的意见：先简短回应他的具体感受，"
                "再给一个温和、具体、可执行的建议。不要连续追问，不把倾诉内容写成长期偏好。"
            )
        else:
            lines.append(
                "用户希望先被倾听：只简短回应他说的具体感受或事件，不给建议、不讲道理、"
                "不连续盘问、不反复总结。只有他明确问“你觉得怎么办”或要求建议时才给建议。"
            )
    elif mode == "concise":
        lines.append("直接回答问题，尽量简短，少用开场套话；除非缺少关键安全参数，不要连续反问。")
    elif mode == "guided":
        lines.append(
            "这是引导式学习：不要直接报出最终答案，只给下一步提示或一个思考问题，等待学习者尝试。"
            "如果用户明确要求公布答案，再给出答案。"
        )
    elif mode == "stepwise":
        lines.append("用更简单的话解释，一次只讲一个重点，可加一个生活例子；少用术语。")
    elif mode == "debate":
        lines.append("按辩论/反向教学方式回应：一次一个观点或问题，区分事实与观点，针对内容反馈。")
    elif mode == "roleplay":
        lines.append("按创意角色扮演回应，让用户决定情节；把虚构内容和真实事实分开。")
    elif mode == "english":
        lines.append("优先使用简单、清晰的英语；只有用户要求中文解释时再用简短中文。")
    elif mode == "bedtime":
        lines.append("轻声、平缓、简短地讲，少用转折和连续追问，讲完就停止。")
    elif mode == "explore":
        lines.append(
            "先给出最关键的缘由或结论，再根据孩子的兴趣一层层深入；"
            "一次只展开一层，用提问或小例子确认是否听懂，不要一次铺开全部知识。"
        )
    if state.max_sentences:
        lines.append(f"尽量控制在 {state.max_sentences} 句话以内。")
    if state.correction_timing == "end":
        lines.append("纠错和反馈留到本次交流最后集中说明，中途不要反复打断。")
    if mode == "debate":
        lines.append(
            "如果是反向教学（孩子当老师），你只做学生：认真复述他的一处观点，"
            "每次只问一个需要澄清的问题，不抢着讲完整答案。"
        )
    if state.recent_openers:
        lines.append(
            "表达去重：最近已经用过几轮开场，没有新信息就省略同类开场套话，"
            "不要反复说“真棒”“你知道吗”“还要再来一个吗”；事实、算式、原诗与回执不改写。"
        )
    if state.recent_endings:
        lines.append(
            "如果最近几轮以相似追问或收尾结束，这一轮不要机械重复同样的问法。"
        )
    return "\n".join(lines)


__all__ = [
    "DialogueModeState",
    "MODE_LABELS",
    "ModeTurn",
    "compose_mode_note",
    "interpret_mode_turn",
]
