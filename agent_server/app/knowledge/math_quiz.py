"""Stateful maths quiz for children.

The game state is keyed by the WebSocket session, not by the LLM conversation:
the device's ``ConnectionSession`` passes its ``session_key`` to
``ToolRegistry.execute``.  Questions and answers never leave the server until
the child answers, so the model cannot accidentally reveal the answer.

按 ``session_key`` 隔离每局口算游戏；难度分 easy/medium/hard，每局默认 5 题
（可设 3—10 题），答错两次才公布答案并进入下一题。题目与答案只留在服务端，
模型看不到答案，避免提前泄题。
"""
from __future__ import annotations

import copy
import random
import re
import time
from dataclasses import dataclass, field

_LEVEL_ALIASES = {
    # 难度中英文别名，统一成 easy/medium/hard。
    "easy": "easy",
    "简单": "easy",
    "容易": "easy",
    "medium": "medium",
    "normal": "medium",
    "中等": "medium",
    "一般": "medium",
    "hard": "hard",
    "困难": "hard",
    "难": "hard",
}
_TOPIC_ALIASES = {
    # 题型中英文别名，统一成 add/sub/mul/div/mixed。
    "add": "add",
    "加法": "add",
    "加": "add",
    "sub": "sub",
    "subtract": "sub",
    "减法": "sub",
    "减": "sub",
    "mul": "mul",
    "multiply": "mul",
    "乘法": "mul",
    "乘": "mul",
    "div": "div",
    "divide": "div",
    "除法": "div",
    "除": "div",
    "mixed": "mixed",
    "mix": "mixed",
    "混合": "mixed",
}
_CN_DIGITS = {
    # 中文数字字符到数值的映射，用于解析孩子的口头答案。
    "零": 0,
    "〇": 0,
    "一": 1,
    "二": 2,
    "两": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
    "九": 9,
}
_CN_UNITS = {"十": 10, "百": 100, "千": 1000}
_FULLWIDTH_DIGITS = str.maketrans("０１２３４５６７８９", "0123456789")
_NUMBER_RE = re.compile(r"\d+|[零〇一二两三四五六七八九十百千]+")
# 生成新题时最多重试次数，用于避开与上一题完全相同的表达式。
_LAST_EXPRESSIONS = 20


class MathQuizError(ValueError):
    """A user-safe maths-quiz error.

    消息面向用户，只说明当前操作的问题和可行做法。
    """


@dataclass(slots=True)
class _Question:
    """一道题的全部字段；``answer`` 只在服务端使用，不进入公开结果。"""
    index: int
    op: str
    a: int
    b: int
    answer: int
    expression: str
    question: str
    hint: str


@dataclass(slots=True)
class _QuizState:
    """单局状态；``updated_at`` 用单调时钟，供 TTL 过期清理。"""
    level: str
    topic: str
    total: int
    index: int = 1
    correct: int = 0
    answered: int = 0
    attempts: int = 0
    question: _Question | None = None
    version: int = 1
    updated_at: float = field(default_factory=time.monotonic)


def _chinese_number(text: str) -> int | None:
    """把“十五”“一百零二”之类的中文数字串解析成整数，无法识别时返回 None。

    按位累加：十/百/千 作为单位与当前数字相乘后并入 ``section``，最后加上
    个位数。只支持 0—9999 的口算范围，不处理“万”及以上的单位。
    """
    section = 0
    number = 0
    seen = False
    for char in text:
        if char in _CN_DIGITS:
            number = _CN_DIGITS[char]
            seen = True
        elif char in _CN_UNITS:
            unit = _CN_UNITS[char]
            if number == 0:
                number = 1
            section += number * unit
            number = 0
            seen = True
        else:
            return None
    if not seen:
        return None
    return section + number


_ANSWER_WRAP_RE = re.compile(
    r"^(?:我觉得|我猜|应该是|大概是|答案是|答案|结果是|结果|等于|得|是|我算的是|算出来是)?\s*"
    r"(?P<num>\d+|[零〇一二两三四五六七八九十百千]+)"
    r"\s*(?:吧|呀|啊|啦|哦|吗|呢|。|！|!|？|\?)?$"
)


def parse_answer(value: object, *, strict: bool = False) -> int | None:
    """Parse an Arabic or Chinese number from the child's utterance.

    全角数字先转半角，兼容数值 ``0`` 和字符串 ``"0"``；``strict=True`` 时
    仅接受整句为明确答案的说法，避免把“我今年13岁”“12或13”当作判题答案。
    结果限定在 0—10000，超出范围视为没听清。
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if 0 <= value <= 10000 else None
    text = str(value).strip().translate(_FULLWIDTH_DIGITS)
    if not text:
        return None
    if strict:
        # Reject multi-number alternatives such as "12或13" or age statements.
        cleaned = re.sub(r"[，。！？、,.!?\s]+$", "", text)
        match = _ANSWER_WRAP_RE.fullmatch(cleaned)
        if not match:
            return None
        token = match.group("num")
    else:
        matches = list(_NUMBER_RE.finditer(text))
        if not matches:
            return None
        token = matches[-1].group(0)
    if token.isdigit():
        number = int(token)
    else:
        number = _chinese_number(token)
    if number is None or number < 0 or number > 10000:
        return None
    return number


class MathQuiz:
    """Generate questions and keep one quiz per session.

    一个实例持有全局状态表，按 ``session_key`` 为每台设备保存独立进度；
    空闲超过 ``ttl`` 秒的对局会在下次调用时清理。
    """

    def __init__(self, ttl: float = 30 * 60.0) -> None:
        """``ttl`` 为单局空闲超时秒数，默认 30 分钟。"""
        self._states: dict[str, _QuizState] = {}
        self._ttl = ttl

    def clear_session(self, session_key: str) -> None:
        """会话断开时丢弃该会话的对局进度；空键不做任何事。"""
        if session_key:
            self._states.pop(session_key, None)

    def peek(self, session_key: str) -> dict | None:
        """Read-only snapshot of an active quiz without creating state or revealing answers."""
        self._prune()
        key = session_key or "anonymous"
        state = self._states.get(key)
        if state is None or state.question is None:
            return None
        return {
            "active": True,
            "level": state.level,
            "topic": state.topic,
            "index": state.index,
            "total": state.total,
            "correct_count": state.correct,
            "attempts": state.attempts,
            "version": state.version,
            "question": self._public_question(state),
        }

    def hint(self, session_key: str = "") -> dict:
        """Return a hint for the active question without counting a wrong attempt."""
        self._prune()
        key = session_key or "anonymous"
        state = self._states.get(key)
        if state is None or state.question is None:
            raise MathQuizError("还没有开始数学游戏，请先开始一局。")
        return {
            "action": "hint",
            "hint": state.question.hint,
            "index": state.index,
            "total": state.total,
            "question": self._public_question(state),
        }

    def stage(self, args: dict, session_key: str = "") -> tuple[dict, int, _QuizState | None]:
        """Execute one action on a per-session copy; caller commits atomically."""
        self._prune()
        key = session_key or "anonymous"
        current = self._states.get(key)
        expected_version = current.version if current is not None else 0
        sandbox = MathQuiz(ttl=self._ttl)
        if current is not None:
            sandbox._states[key] = copy.deepcopy(current)
        result = sandbox.handle(args, key)
        next_state = sandbox._states.get(key)
        if next_state is not None:
            next_state.version = expected_version + 1
        return result, expected_version, next_state

    def commit_staged(
        self,
        session_key: str,
        expected_version: int,
        next_state: _QuizState | None,
    ) -> bool:
        """Commit a staged single-session result only if its version still matches."""
        key = session_key or "anonymous"
        current = self._states.get(key)
        current_version = current.version if current is not None else 0
        if current_version != expected_version:
            return False
        if next_state is None:
            self._states.pop(key, None)
        else:
            self._states[key] = next_state
        return True

    def handle(self, args: dict, session_key: str = "") -> dict:
        """按 ``action`` 分发到开始、答题、换题、提示、停止、查询状态等动作。

        未传 ``session_key`` 时统一归到 ``anonymous`` 槽位，保证调用仍可用。
        """
        self._prune()
        key = session_key or "anonymous"
        action = str(args.get("action") or "").strip().lower()
        if action in {"", "start", "new", "开始"}:
            if action == "" and key in self._states:
                return self._status(key)
            return self._start(args, key)
        if action in {"answer", "回答", "check"}:
            return self._answer(args, key)
        if action in {"hint", "提示"}:
            return self.hint(key)
        if action in {"next", "skip", "换一题"}:
            return self._next(key)
        if action in {"stop", "end", "结束"}:
            return self._stop(key)
        if action in {"status", "状态"}:
            return self._status(key)
        raise MathQuizError("不支持的动作，请使用 start/answer/hint/next/stop/status")

    # ------------------------------------------------------------------
    # Actions
    # ------------------------------------------------------------------
    def _start(self, args: dict, key: str) -> dict:
        """校验难度、题型和题量并开始新一局，覆盖同会话的旧进度。"""
        level = _normalize_level(args.get("level"))
        topic = _normalize_topic(args.get("topic"))
        total = _normalize_count(args.get("count"))
        state = _QuizState(level=level, topic=topic, total=total)
        state.question = self._new_question(state)
        self._states[key] = state
        return {
            "action": "start",
            "level": level,
            "topic": topic,
            "message": "我们开始吧！",
            "question": self._public_question(state),
        }

    def _answer(self, args: dict, key: str) -> dict:
        """判分：答对进入下一题，答错第一次给提示，第二次公布答案并跳过。"""
        state = self._states.get(key)
        if state is None or state.question is None:
            raise MathQuizError("还没有开始数学游戏，请先开始一局。")
        given = parse_answer(args.get("answer"))
        if given is None:
            raise MathQuizError("没有听清答案，请说一个数字，例如 15。")
        question = state.question
        state.version += 1
        state.updated_at = time.monotonic()

        if given == question.answer:
            state.correct += 1
            state.answered += 1
            state.attempts = 0
            if state.index >= state.total:
                return self._finish(
                    key,
                    state,
                    action="answer",
                    extra={
                        "correct": True,
                        "given": given,
                        "message": "答对啦！",
                    },
                )
            self._advance(state)
            return {
                "action": "answer",
                "correct": True,
                "given": given,
                "message": "答对啦！",
                "correct_count": state.correct,
                "index": state.index,
                "total": state.total,
                "next_question": self._public_question(state),
            }

        state.attempts += 1
        if state.attempts == 1:
            return {
                "action": "answer",
                "correct": False,
                "given": given,
                "message": "再想一想。",
                "hint": question.hint,
                "attempts_left": 1,
                "index": state.index,
                "total": state.total,
                "question": self._public_question(state),
            }

        # Second miss: reveal the answer and move on.
        state.answered += 1
        state.attempts = 0
        revealed = question.answer
        if state.index >= state.total:
            return self._finish(
                key,
                state,
                action="answer",
                extra={
                    "correct": False,
                    "given": given,
                    "revealed_answer": revealed,
                    "message": f"正确答案是 {revealed}。",
                },
            )
        self._advance(state)
        return {
            "action": "answer",
            "correct": False,
            "given": given,
            "revealed_answer": revealed,
            "message": f"正确答案是 {revealed}，我们看下一题。",
            "correct_count": state.correct,
            "index": state.index,
            "total": state.total,
            "next_question": self._public_question(state),
        }

    def _next(self, key: str) -> dict:
        """跳过当前题并计入已答题数；已到最后一题则直接结算。"""
        state = self._states.get(key)
        if state is None or state.question is None:
            raise MathQuizError("还没有开始数学游戏，请先开始一局。")
        state.answered += 1
        state.attempts = 0
        state.version += 1
        state.updated_at = time.monotonic()
        if state.index >= state.total:
            return self._finish(
                key,
                state,
                action="next",
                extra={"message": "这题先跳过。"},
            )
        self._advance(state)
        return {
            "action": "next",
            "message": "换一题。",
            "correct_count": state.correct,
            "index": state.index,
            "total": state.total,
            "next_question": self._public_question(state),
        }

    def _stop(self, key: str) -> dict:
        """结束对局并返回成绩汇总；没有进行中的对局时给出提示。"""
        state = self._states.get(key)
        if state is None:
            return {
                "action": "stop",
                "finished": False,
                "message": "现在没有正在进行的数学游戏。",
                "correct_count": 0,
                "answered": 0,
                "total": 0,
            }
        return self._finish(
            key,
            state,
            action="stop",
            extra={"message": "数学游戏结束。"},
        )

    def _status(self, key: str) -> dict:
        """返回当前进度和当前题目，不改变任何状态。"""
        state = self._states.get(key)
        if state is None or state.question is None:
            raise MathQuizError("现在没有正在进行的数学游戏。")
        return {
            "action": "status",
            "level": state.level,
            "topic": state.topic,
            "index": state.index,
            "total": state.total,
            "correct_count": state.correct,
            "attempts": state.attempts,
            "question": self._public_question(state),
        }

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    def _finish(
        self,
        key: str,
        state: _QuizState,
        *,
        action: str,
        extra: dict,
    ) -> dict:
        """移除对局状态并拼出最终结果；``extra`` 里的 message 会并入汇总。"""
        self._states.pop(key, None)
        result = {
            "action": action,
            "finished": True,
            "message": f"{extra.pop('message', '')}{self._summary(state)}".strip(),
            "correct_count": state.correct,
            "answered": state.answered,
            "total": state.total,
        }
        result.update(extra)
        return result

    @staticmethod
    def _summary(state: _QuizState) -> str:
        """根据答对数量生成一句鼓励性的成绩总结。"""
        if state.answered == 0:
            return "这一轮还没有答题。"
        base = f"这一轮做了 {state.answered} 道题，答对 {state.correct} 道。"
        if state.correct == state.answered:
            return base + "全对，太棒了！"
        if state.correct == 0:
            return base + "没关系，多练习就会越来越棒。"
        return base + "继续加油！"

    @staticmethod
    def _public_question(state: _QuizState) -> dict:
        """只暴露题干和进度，绝不包含答案，供工具结果返回给模型。"""
        question = state.question
        if question is None:
            return {}
        return {
            "index": state.index,
            "total": state.total,
            "expression": question.expression,
            "question": question.question,
        }

    def _advance(self, state: _QuizState) -> None:
        """题号加一、重置连错次数并生成新题。"""
        state.index += 1
        state.attempts = 0
        state.question = self._new_question(state)
        state.updated_at = time.monotonic()

    def _new_question(self, state: _QuizState) -> _Question:
        """生成新题；若与上一题表达式相同则重试，最多 ``_LAST_EXPRESSIONS`` 次。"""
        previous = state.question.expression if state.question else ""
        question: _Question | None = None
        for _ in range(_LAST_EXPRESSIONS):
            op = self._pick_op(state)
            question = self._make_question(state, op)
            if question.expression != previous:
                break
        assert question is not None
        return question

    @staticmethod
    def _pick_op(state: _QuizState) -> str:
        """确定本题运算类型；mixed 在简单难度只出加减，其他难度四则混合。"""
        if state.topic != "mixed":
            return state.topic
        if state.level == "easy":
            return random.choice(("add", "sub"))
        return random.choice(("add", "sub", "mul", "div"))

    @staticmethod
    def _make_question(state: _QuizState, op: str) -> _Question:
        """按难度和运算类型生成题目、答案、口语题干与提示语。

        easy 控制在 20 以内的加减、5 以内的乘除；medium 到 100；hard 到
        1000。除法先随机商和除数再乘出被除数，保证整除且答案范围可控。
        """
        level = state.level
        # 三个难度只在数值范围上不同：easy 加法不超过 20，medium 不超过 100，
        # hard 不超过 1000；减法保证结果非负，除法保证整除。
        if level == "easy":
            if op == "add":
                a = random.randint(1, 12)
                b = random.randint(1, min(8, 20 - a))
            elif op == "sub":
                a = random.randint(3, 20)
                b = random.randint(1, a - 1)
            elif op == "mul":
                a = random.randint(2, 5)
                b = random.randint(2, 5)
            else:
                b = random.randint(2, 5)
                answer = random.randint(1, 5)
                a = b * answer
        elif level == "medium":
            if op == "add":
                a = random.randint(10, 80)
                b = random.randint(1, 100 - a)
            elif op == "sub":
                a = random.randint(20, 100)
                b = random.randint(1, a - 1)
            elif op == "mul":
                a = random.randint(2, 9)
                b = random.randint(2, 9)
            else:
                b = random.randint(2, 9)
                answer = random.randint(2, 9)
                a = b * answer
        else:
            if op == "add":
                a = random.randint(100, 800)
                b = random.randint(10, 1000 - a)
            elif op == "sub":
                a = random.randint(100, 1000)
                b = random.randint(10, a - 1)
            elif op == "mul":
                a = random.randint(10, 99)
                b = random.randint(2, 9)
            else:
                b = random.randint(2, 9)
                answer = random.randint(11, 99)
                a = b * answer

        if op == "add":
            answer = a + b
            expression = f"{a} + {b}"
            text = f"{a} 加 {b} 等于多少？"
            hint = "可以先凑成整十，再接着数。"
        elif op == "sub":
            answer = a - b
            expression = f"{a} - {b}"
            text = f"{a} 减 {b} 等于多少？"
            hint = "可以从大数开始往回数，或者先减到整十。"
        elif op == "mul":
            answer = a * b
            expression = f"{a} × {b}"
            text = f"{a} 乘 {b} 等于多少？"
            hint = "想一想乘法口诀。"
        else:
            answer = a // b
            expression = f"{a} ÷ {b}"
            text = f"{a} 除以 {b} 等于多少？"
            hint = "想一想几乘几等于被除数。"

        return _Question(
            index=state.index,
            op=op,
            a=a,
            b=b,
            answer=answer,
            expression=expression,
            question=text,
            hint=hint,
        )

    def _prune(self) -> None:
        """清理空闲时间超过 ``self._ttl`` 的对局，防止状态表无限增长。"""
        now = time.monotonic()
        expired = [
            key
            for key, state in self._states.items()
            if now - state.updated_at > self._ttl
        ]
        for key in expired:
            self._states.pop(key, None)


def _normalize_level(value: object) -> str:
    """解析难度别名，默认 easy，未知取值抛 :class:`MathQuizError`。"""
    key = str(value or "easy").strip().lower()
    level = _LEVEL_ALIASES.get(key)
    if level is None:
        raise MathQuizError("难度只能是 easy、medium 或 hard")
    return level


def _normalize_topic(value: object) -> str:
    """解析题型别名，默认 mixed，未知取值抛 :class:`MathQuizError`。"""
    key = str(value or "mixed").strip().lower()
    topic = _TOPIC_ALIASES.get(key)
    if topic is None:
        raise MathQuizError("题型只能是 add、sub、mul、div 或 mixed")
    return topic


def _normalize_count(value: object) -> int:
    """解析题量：无效输入回落默认 5 题，最终结果夹在 3—10 之间。"""
    try:
        count = int(value or 5)
    except (TypeError, ValueError):
        count = 5
    return max(3, min(count, 10))
