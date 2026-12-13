"""Stateful maths quiz for children.

The game state is keyed by the WebSocket session, not by the LLM conversation:
the device's ``ConnectionSession`` passes its ``session_key`` to
``ToolRegistry.execute``.  Questions and answers never leave the server until
the child answers, so the model cannot accidentally reveal the answer.
"""
from __future__ import annotations

import random
import re
import time
from dataclasses import dataclass, field

_LEVEL_ALIASES = {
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
_LAST_EXPRESSIONS = 20


class MathQuizError(ValueError):
    """A user-safe maths-quiz error."""


@dataclass(slots=True)
class _Question:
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
    level: str
    topic: str
    total: int
    index: int = 1
    correct: int = 0
    answered: int = 0
    attempts: int = 0
    question: _Question | None = None
    updated_at: float = field(default_factory=time.monotonic)


def _chinese_number(text: str) -> int | None:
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


def parse_answer(value: object) -> int | None:
    """Parse an Arabic or Chinese number from the child's utterance."""
    text = str(value or "").translate(_FULLWIDTH_DIGITS)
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
    """Generate questions and keep one quiz per session."""

    def __init__(self, ttl: float = 30 * 60.0) -> None:
        self._states: dict[str, _QuizState] = {}
        self._ttl = ttl

    def clear_session(self, session_key: str) -> None:
        if session_key:
            self._states.pop(session_key, None)

    def handle(self, args: dict, session_key: str = "") -> dict:
        self._prune()
        key = session_key or "anonymous"
        action = str(args.get("action") or "").strip().lower()
        if action in {"", "start", "new", "开始"}:
            if action == "" and key in self._states:
                return self._status(key)
            return self._start(args, key)
        if action in {"answer", "回答", "check"}:
            return self._answer(args, key)
        if action in {"next", "skip", "换一题"}:
            return self._next(key)
        if action in {"stop", "end", "结束"}:
            return self._stop(key)
        if action in {"status", "状态"}:
            return self._status(key)
        raise MathQuizError("不支持的动作，请使用 start/answer/next/stop/status")

    # ------------------------------------------------------------------
    # Actions
    # ------------------------------------------------------------------
    def _start(self, args: dict, key: str) -> dict:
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
        state = self._states.get(key)
        if state is None or state.question is None:
            raise MathQuizError("还没有开始数学游戏，请先开始一局。")
        given = parse_answer(args.get("answer"))
        if given is None:
            raise MathQuizError("没有听清答案，请说一个数字，例如 15。")
        question = state.question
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
        state = self._states.get(key)
        if state is None or state.question is None:
            raise MathQuizError("还没有开始数学游戏，请先开始一局。")
        state.answered += 1
        state.attempts = 0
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
        state.index += 1
        state.attempts = 0
        state.question = self._new_question(state)
        state.updated_at = time.monotonic()

    def _new_question(self, state: _QuizState) -> _Question:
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
        if state.topic != "mixed":
            return state.topic
        if state.level == "easy":
            return random.choice(("add", "sub"))
        return random.choice(("add", "sub", "mul", "div"))

    @staticmethod
    def _make_question(state: _QuizState, op: str) -> _Question:
        level = state.level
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
        now = time.monotonic()
        expired = [
            key
            for key, state in self._states.items()
            if now - state.updated_at > self._ttl
        ]
        for key in expired:
            self._states.pop(key, None)


def _normalize_level(value: object) -> str:
    key = str(value or "easy").strip().lower()
    level = _LEVEL_ALIASES.get(key)
    if level is None:
        raise MathQuizError("难度只能是 easy、medium 或 hard")
    return level


def _normalize_topic(value: object) -> str:
    key = str(value or "mixed").strip().lower()
    topic = _TOPIC_ALIASES.get(key)
    if topic is None:
        raise MathQuizError("题型只能是 add、sub、mul、div 或 mixed")
    return topic


def _normalize_count(value: object) -> int:
    try:
        count = int(value or 5)
    except (TypeError, ValueError):
        count = 5
    return max(3, min(count, 10))
