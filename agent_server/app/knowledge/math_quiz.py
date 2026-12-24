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
MAX_QUIZ_TOTAL = 20
DEFAULT_REVEAL_POLICY = "after_second_wrong"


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
    paused: bool = False
    updated_at: float = field(default_factory=time.monotonic)
    max_result: int | None = None
    carry_policy: str = "any"
    borrow_policy: str = "any"
    reveal_policy: str = DEFAULT_REVEAL_POLICY
    fixed_factor: int | None = None
    style: str = "expression"
    operations: tuple[str, ...] = ()
    review_queue: list[dict] = field(default_factory=list)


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
        # Recent mistakes survive a finished round so review_wrong can start a
        # short targeted round.  They remain per-session and are never exposed
        # with answers in public previews.
        self._mistakes: dict[str, list[dict]] = {}
        self._pending_mistakes: dict[tuple[str, int], dict[str, list[dict]]] = {}

    def clear_session(self, session_key: str) -> None:
        """会话断开时丢弃该会话的对局进度；空键不做任何事。"""
        if session_key:
            self._states.pop(session_key, None)
            self._mistakes.pop(session_key, None)
            for pending_key in [
                key for key in self._pending_mistakes if key[0] == session_key
            ]:
                    self._pending_mistakes.pop(pending_key, None)

    def session_mistake_specs(self, session_key: str) -> list[dict]:
        """Read-only copy of this session's unresolved in-memory mistakes."""
        key = session_key or "anonymous"
        return [dict(item) for item in self._mistakes.get(key) or []]

    def load_mistakes(
        self, session_key: str, specs: list[dict], *, merge: bool = True
    ) -> int:
        """Seed reviewed questions from an authorized profile store.

        The caller has already checked profile binding and scope.  Only
        normalized arithmetic specs are accepted; no arbitrary text reaches
        the question template.
        """
        key = session_key or "anonymous"
        pool = list(self._mistakes.get(key) or []) if merge else []
        seen = {str(item.get("expression") or "") for item in pool}
        added = 0
        for spec in specs:
            if not isinstance(spec, dict):
                continue
            op = str(spec.get("op") or "add")
            if op not in {"add", "sub", "mul", "div"}:
                continue
            try:
                a, b = int(spec.get("a") or 0), int(spec.get("b") or 0)
            except (TypeError, ValueError):
                continue
            if a < 0 or b < 0 or a > 1000 or b > 1000:
                continue
            probe = _QuizState(level="medium", topic="mixed", total=1)
            question = MathQuiz._build_question(probe, op, a, b)
            if question.expression in seen:
                continue
            seen.add(question.expression)
            pool.append(
                {
                    "op": op,
                    "a": a,
                    "b": b,
                    "expression": question.expression,
                }
            )
            added += 1
            if len(pool) >= 24:
                break
        if pool:
            self._mistakes[key] = pool[-24:]
        return added

    def peek(self, session_key: str) -> dict | None:
        """Read-only snapshot of an active quiz without creating state or revealing answers."""
        self._prune()
        key = session_key or "anonymous"
        state = self._states.get(key)
        if state is None or state.question is None:
            return None
        snapshot = {
            "active": True,
            "level": state.level,
            "topic": state.topic,
            "index": state.index,
            "total": state.total,
            "correct_count": state.correct,
            "attempts": state.attempts,
            "version": state.version,
            "paused": state.paused,
            "reveal_policy": state.reveal_policy,
            "max_result": state.max_result,
            "carry_policy": state.carry_policy,
            "borrow_policy": state.borrow_policy,
            "fixed_factor": state.fixed_factor,
            "style": state.style,
            "question": self._public_question(state),
        }
        if state.operations:
            snapshot["operations"] = list(state.operations)
        return snapshot

    def hint(self, session_key: str = "") -> dict:
        """Return a hint for the active question without counting a wrong attempt."""
        self._prune()
        key = session_key or "anonymous"
        state = self._states.get(key)
        if state is None or state.question is None:
            raise MathQuizError("还没有开始数学游戏，请先开始一局。")
        if state.paused:
            raise MathQuizError("现在是暂停状态，说“继续”就可以接着做题。")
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
        sandbox._mistakes = copy.deepcopy(self._mistakes)
        if current is not None:
            sandbox._states[key] = copy.deepcopy(current)
        result = sandbox.handle(args, key)
        next_state = sandbox._states.get(key)
        if next_state is not None:
            next_state.version = expected_version + 1
        self._pending_mistakes[(key, expected_version)] = sandbox._mistakes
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
        pending_mistakes = self._pending_mistakes.pop((key, int(expected_version)), None)
        if current_version != expected_version:
            return False
        if next_state is None:
            self._states.pop(key, None)
        else:
            self._states[key] = next_state
        if pending_mistakes is not None:
            self._mistakes = pending_mistakes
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
        if action in {"pause", "暂停"}:
            return self._pause(key)
        if action in {"resume", "继续"}:
            return self._resume(key)
        if action in {"replay", "repeat", "重播", "重复"}:
            return self._replay(key)
        if action in {"stop", "end", "结束"}:
            return self._stop(key)
        if action in {"status", "状态"}:
            return self._status(key)
        if action in {
            "set_policy",
            "no_answer",
            "先别给答案",
            "不要给答案",
            "不公布答案",
        }:
            return self._set_reveal_policy(key, args.get("reveal_policy") or "on_request")
        if action in {"reveal_answer", "show_answer", "公布答案", "告诉我答案", "给答案"}:
            return self._reveal_current(key)
        if action in {"add_count", "add", "再加题", "增加题量"}:
            return self._add_count(key, args)
        if action in {"review_wrong", "review", "错题复习", "复习错题"}:
            return self._review_wrong(key, args)
        raise MathQuizError(
            "不支持的动作，请使用 start/answer/hint/next/status/pause/resume/replay/stop"
        )

    # ------------------------------------------------------------------
    # Actions
    # ------------------------------------------------------------------
    def _start(self, args: dict, key: str) -> dict:
        """校验难度、题型和题量并开始新一局，覆盖同会话的旧进度。"""
        level = _normalize_level(args.get("level"))
        topic = _normalize_topic(args.get("topic"))
        total = _normalize_count(args.get("count"))
        max_result = _normalize_max_result(args.get("max_result"))
        carry_policy = _normalize_carry_policy(args.get("carry_policy"))
        borrow_policy = _normalize_borrow_policy(args.get("borrow_policy"))
        reveal_policy = _normalize_reveal_policy(
            args.get("reveal_policy"), DEFAULT_REVEAL_POLICY
        )
        fixed_factor = _normalize_factor(args.get("fixed_factor"))
        style = _normalize_style(args.get("style"))
        operations = _normalize_operations(args.get("operations"))
        if operations and topic != "mixed":
            raise MathQuizError("operations 参数只能配合 mixed 混合题型使用。")
        if fixed_factor is not None:
            if "topic" not in args or not args.get("topic"):
                topic = "mul"
            elif topic != "mul":
                raise MathQuizError("固定因数练习只能配合乘法题型。")
        state = _QuizState(
            level=level,
            topic=topic,
            total=total,
            max_result=max_result,
            carry_policy=carry_policy,
            borrow_policy=borrow_policy,
            reveal_policy=reveal_policy,
            fixed_factor=fixed_factor,
            style=style,
            operations=operations,
        )
        state.question = self._new_question(state)
        self._states[key] = state
        result = {
            "action": "start",
            "level": level,
            "topic": topic,
            "count": total,
            "max_result": max_result,
            "carry_policy": carry_policy,
            "borrow_policy": borrow_policy,
            "reveal_policy": reveal_policy,
            "fixed_factor": fixed_factor,
            "style": style,
            "message": "我们开始吧！",
            "question": self._public_question(state),
        }
        if operations:
            result["operations"] = list(operations)
        return result

    def _answer(self, args: dict, key: str) -> dict:
        """判分；默认答错两次公布并跳过，揭示策略为 on_request 时保留本题。"""
        state = self._states.get(key)
        if state is None or state.question is None:
            raise MathQuizError("还没有开始数学游戏，请先开始一局。")
        if state.paused:
            raise MathQuizError("现在是暂停状态，说“继续”就可以接着做题。")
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
            self._forget_mistake(key, question.expression)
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
        self._record_mistake(key, question)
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

        if state.reveal_policy == "on_request":
            # Keep the same question and all progress; offer hints/skip rather
            # than auto-revealing an answer the child asked to withhold.
            messages = (
                "再想一想。",
                "还没想出来也没关系，可以要一条提示，或者说“跳过”。",
                "这一题先保留，不公布答案。可以换个方法，比如先算个位。",
            )
            message = messages[min(state.attempts - 1, len(messages) - 1)]
            return {
                "action": "answer",
                "correct": False,
                "given": given,
                "message": message,
                "hint": question.hint,
                "attempts_left": None,
                "reveal_policy": state.reveal_policy,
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
        result = {
            "action": "status",
            "level": state.level,
            "topic": state.topic,
            "index": state.index,
            "total": state.total,
            "correct_count": state.correct,
            "attempts": state.attempts,
            "paused": state.paused,
            "reveal_policy": state.reveal_policy,
            "max_result": state.max_result,
            "carry_policy": state.carry_policy,
            "borrow_policy": state.borrow_policy,
            "fixed_factor": state.fixed_factor,
            "style": state.style,
            "question": self._public_question(state),
        }
        if state.operations:
            result["operations"] = list(state.operations)
        return result

    def _pause(self, key: str) -> dict:
        """Keep the current question and attempts, but stop judging answers."""
        state = self._states.get(key)
        if state is None or state.question is None:
            raise MathQuizError("现在没有正在进行的数学游戏。")
        state.paused = True
        state.updated_at = time.monotonic()
        return {
            "action": "pause",
            "paused": True,
            "message": "先暂停，刚才的题和进度都给你留着。",
            "index": state.index,
            "total": state.total,
            "correct_count": state.correct,
            "attempts": state.attempts,
            "question": self._public_question(state),
        }

    def _resume(self, key: str) -> dict:
        """Continue the same saved activity without moving its cursor."""
        state = self._states.get(key)
        if state is None or state.question is None:
            raise MathQuizError("现在没有可以继续的数学游戏。")
        was_paused = state.paused
        state.paused = False
        state.updated_at = time.monotonic()
        return {
            "action": "resume",
            "paused": False,
            "message": "好，我们接着来。" if was_paused else "我们继续。",
            "index": state.index,
            "total": state.total,
            "correct_count": state.correct,
            "attempts": state.attempts,
            "question": self._public_question(state),
        }

    def _replay(self, key: str) -> dict:
        """Repeat the current question exactly; progress and attempts stay unchanged."""
        state = self._states.get(key)
        if state is None or state.question is None:
            raise MathQuizError("现在没有正在进行的数学游戏。")
        return {
            "action": "replay",
            "message": "我再把这一题慢慢说一遍。",
            "paused": state.paused,
            "index": state.index,
            "total": state.total,
            "correct_count": state.correct,
            "attempts": state.attempts,
            "question": self._public_question(state),
        }

    def _set_reveal_policy(self, key: str, value: object) -> dict:
        state = self._states.get(key)
        if state is None or state.question is None:
            raise MathQuizError("现在没有正在进行的数学游戏。")
        policy = _normalize_reveal_policy(value, "on_request")
        state.reveal_policy = policy
        state.updated_at = time.monotonic()
        state.version += 1
        message = (
            "好，我不会自动公布答案。你可以继续想、要提示，或者说“跳过”。"
            if policy == "on_request"
            else "好，答错两次后会公布答案。"
        )
        return {
            "action": "set_policy",
            "reveal_policy": policy,
            "message": message,
            "index": state.index,
            "total": state.total,
            "attempts": state.attempts,
            "question": self._public_question(state),
        }

    def _reveal_current(self, key: str) -> dict:
        state = self._states.get(key)
        if state is None or state.question is None:
            raise MathQuizError("现在没有正在进行的数学游戏。")
        if state.paused:
            raise MathQuizError("现在是暂停状态，说“继续”再处理题目。")
        question = state.question
        revealed = question.answer
        state.version += 1
        state.updated_at = time.monotonic()
        state.answered += 1
        state.attempts = 0
        if state.index >= state.total:
            return self._finish(
                key,
                state,
                action="reveal_answer",
                extra={
                    "revealed": True,
                    "revealed_answer": revealed,
                    "message": f"正确答案是 {revealed}。",
                },
            )
        self._advance(state)
        return {
            "action": "reveal_answer",
            "revealed": True,
            "revealed_answer": revealed,
            "message": f"正确答案是 {revealed}，我们看下一题。",
            "correct_count": state.correct,
            "index": state.index,
            "total": state.total,
            "next_question": self._public_question(state),
        }

    def _add_count(self, key: str, args: dict) -> dict:
        state = self._states.get(key)
        if state is None or state.question is None:
            raise MathQuizError("还没有开始数学游戏，请先开始一局。")
        raw = args.get("count", args.get("add", 2))
        try:
            add = int(raw)
        except (TypeError, ValueError) as exc:
            raise MathQuizError("增加题量必须是一个整数。") from exc
        if not 1 <= add <= 10:
            raise MathQuizError("一次最多再加 10 道题。")
        if state.total + add > MAX_QUIZ_TOTAL:
            raise MathQuizError(
                f"一局最多 {MAX_QUIZ_TOTAL} 道题，现在已经有 {state.total} 道，不能再加；可以另开一局。"
            )
        state.total += add
        state.version += 1
        state.updated_at = time.monotonic()
        return {
            "action": "add_count",
            "added": add,
            "total": state.total,
            "index": state.index,
            "message": f"好，再加 {add} 道题，这一局一共 {state.total} 道。",
            "question": self._public_question(state),
        }

    def _review_wrong(self, key: str, args: dict) -> dict:
        if key in self._states and self._states[key].question is not None:
            raise MathQuizError("这一局还没结束；练完或结束后再复习错题。")
        pool = list(self._mistakes.get(key) or [])
        if not pool:
            return {
                "action": "review_wrong",
                "finished": False,
                "reviewed": 0,
                "message": "现在没有需要复习的错题。",
                "correct_count": 0,
                "answered": 0,
                "total": 0,
            }
        raw_count = args.get("count")
        try:
            count = max(1, min(len(pool), int(raw_count or 5), 10))
        except (TypeError, ValueError):
            count = min(len(pool), 5)
        selected = pool[:count]
        state = _QuizState(
            level="easy",
            topic="mixed",
            total=len(selected),
            style="expression",
        )
        state.review_queue = [dict(item) for item in selected[1:]]
        state.question = self._question_from_spec(state, selected[0])
        self._states[key] = state
        return {
            "action": "review_wrong",
            "reviewed": len(selected),
            "message": f"我们复习 {len(selected)} 道之前的错题，一次专注一道。",
            "question": self._public_question(state),
            "index": state.index,
            "total": state.total,
        }

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    def _record_mistake(self, key: str, question: _Question) -> None:
        pool = self._mistakes.setdefault(key, [])
        if any(item.get("expression") == question.expression for item in pool):
            return
        pool.append(
            {
                "op": question.op,
                "a": question.a,
                "b": question.b,
                "expression": question.expression,
            }
        )
        del pool[:-24]

    def _forget_mistake(self, key: str, expression: str) -> None:
        pool = self._mistakes.get(key)
        if not pool:
            return
        remaining = [item for item in pool if item.get("expression") != expression]
        if remaining:
            self._mistakes[key] = remaining
        else:
            self._mistakes.pop(key, None)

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
        if state.review_queue:
            spec = state.review_queue.pop(0)
            return self._question_from_spec(state, spec)
        previous = state.question.expression if state.question else ""
        question: _Question | None = None
        for _ in range(_LAST_EXPRESSIONS):
            op = self._pick_op(state)
            question = self._make_question(state, op)
            if question.expression != previous:
                break
        assert question is not None
        return question

    def _question_from_spec(self, state: _QuizState, spec: dict) -> _Question:
        op = str(spec.get("op") or "add")
        if op not in {"add", "sub", "mul", "div"}:
            op = "add"
        a = int(spec.get("a") or 1)
        b = int(spec.get("b") or 1)
        if op == "div":
            b = max(1, b)
            a = max(b, (a // b) * b)
        elif op == "sub":
            a = max(a, b)
        return self._build_question(state, op, a, b)

    @staticmethod
    def _pick_op(state: _QuizState) -> str:
        """确定本题运算类型；指定 operations 时按限定集合抽题，否则沿用难度默认。"""
        if state.topic != "mixed":
            return state.topic
        if state.operations:
            return random.choice(state.operations)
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
        limit = state.max_result or {"easy": 20, "medium": 100, "hard": 1000}[level]
        if state.fixed_factor is not None:
            a = int(state.fixed_factor)
            b = random.randint(1, 9)
            return MathQuiz._build_question(state, "mul", a, b)

        def _valid(a: int, b: int) -> bool:
            if op == "add":
                if a < 1 or b < 1 or a + b > limit:
                    return False
                carry = (a % 10) + (b % 10) >= 10
                if state.carry_policy == "require" and not carry:
                    return False
                if state.carry_policy == "forbid" and carry:
                    return False
                return True
            if op == "sub":
                if a < 2 or b < 1 or a - b < 0 or a > limit:
                    return False
                borrow = (a % 10) < (b % 10)
                if state.borrow_policy == "require" and not borrow:
                    return False
                if state.borrow_policy == "forbid" and borrow:
                    return False
                return True
            if op == "mul":
                return a >= 1 and b >= 1 and a * b <= limit
            return b >= 1 and a % b == 0 and a // b >= 0 and a <= limit

        # The policies are always feasible in the supported integer ranges;
        # the bounded loop protects against a malformed custom limit.
        a = b = 1
        for _ in range(500):
            if op == "add":
                cap = max(2, limit)
                a = random.randint(1, cap - 1)
                b = random.randint(1, max(1, cap - a))
            elif op == "sub":
                cap = max(3, limit)
                a = random.randint(2, cap)
                b = random.randint(1, a - 1)
            elif op == "mul":
                if level == "easy":
                    a = random.randint(2, 5)
                    b = random.randint(2, 5)
                elif level == "medium":
                    a = random.randint(2, 9)
                    b = random.randint(2, 9)
                else:
                    a = random.randint(10, 99)
                    b = random.randint(2, 9)
                if a * b > limit:
                    continue
            else:
                if level == "easy":
                    b = random.randint(2, 5)
                    answer = random.randint(1, 5)
                elif level == "medium":
                    b = random.randint(2, 9)
                    answer = random.randint(2, 9)
                else:
                    b = random.randint(2, 9)
                    answer = random.randint(11, 99)
                a = b * answer
                if a > limit:
                    continue
            if _valid(a, b):
                break
        else:
            # A narrow limit/policy pair with no solution should be reported,
            # not answered with an out-of-contract question.
            raise MathQuizError(
                "当前范围、进退位规则和题量组合没有可出的题，请放宽条件或换一种题型。"
            )
        return MathQuiz._build_question(state, op, a, b)

    @staticmethod
    def _build_question(state: _QuizState, op: str, a: int, b: int) -> _Question:
        if op == "add":
            answer = a + b
            expression = f"{a} + {b}"
            text = f"{a} 加 {b} 等于多少？"
            hint = "可以先凑成整十，再接着数。"
            word_text = f"小明有 {a} 颗星星，又得到 {b} 颗，现在一共有多少颗？"
        elif op == "sub":
            answer = a - b
            expression = f"{a} - {b}"
            text = f"{a} 减 {b} 等于多少？"
            hint = "可以从大数开始往回数，或者先减到整十。"
            word_text = f"树上原来有 {a} 只小鸟，飞走了 {b} 只，还剩多少只？"
        elif op == "mul":
            answer = a * b
            expression = f"{a} × {b}"
            text = f"{a} 乘 {b} 等于多少？"
            hint = "想一想乘法口诀。"
            word_text = f"每盒有 {a} 支彩笔，{b} 盒一共有多少支？"
        else:
            answer = a // b
            expression = f"{a} ÷ {b}"
            text = f"{a} 除以 {b} 等于多少？"
            hint = "想一想几乘几等于被除数。"
            word_text = f"把 {a} 个苹果平均分给 {b} 个小朋友，每人分到几个？"
        if state.style == "word":
            text = word_text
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


def _normalize_max_result(value: object) -> int | None:
    if value in (None, ""):
        return None
    try:
        limit = int(value)
    except (TypeError, ValueError) as exc:
        raise MathQuizError("范围上限 max_result 必须是整数。") from exc
    if not 2 <= limit <= 10000:
        raise MathQuizError("范围上限需要在 2 到 10000 之间。")
    return limit


def _normalize_policy(value: object, *, kind: str) -> str:
    text = str(value if value is not None else "any").strip().lower()
    aliases = {
        "any": "any",
        "都可以": "any",
        "不限": "any",
        "none": "any",
        "require": "require",
        "carry": "require",
        "进位": "require",
        "要进位": "require",
        "退位": "require",
        "要退位": "require",
        "forbid": "forbid",
        "no_carry": "forbid",
        "不进位": "forbid",
        "no_borrow": "forbid",
        "不退位": "forbid",
    }
    policy = aliases.get(text)
    if policy is None:
        raise MathQuizError(f"{kind} 只能是 any、require 或 forbid")
    return policy


def _normalize_carry_policy(value: object) -> str:
    return _normalize_policy(value, kind="carry_policy")


def _normalize_borrow_policy(value: object) -> str:
    return _normalize_policy(value, kind="borrow_policy")


def _normalize_reveal_policy(value: object, default: str) -> str:
    if value in (None, ""):
        return default
    text = str(value).strip().lower()
    aliases = {
        "after_second_wrong": "after_second_wrong",
        "second_wrong": "after_second_wrong",
        "default": "after_second_wrong",
        "默认": "after_second_wrong",
        "答错两次": "after_second_wrong",
        "on_request": "on_request",
        "request": "on_request",
        "先别给答案": "on_request",
        "不自动公布": "on_request",
        "用完再公布": "on_request",
    }
    policy = aliases.get(text)
    if policy is None:
        raise MathQuizError("reveal_policy 只能是 after_second_wrong 或 on_request")
    return policy


def _normalize_factor(value: object) -> int | None:
    if value in (None, ""):
        return None
    if isinstance(value, str) and len(value.strip()) == 1 and value.strip() in _CN_DIGITS:
        factor = _CN_DIGITS[value.strip()]
    else:
        try:
            factor = int(value)
        except (TypeError, ValueError) as exc:
            raise MathQuizError("固定因数必须是 2 到 9 的整数。") from exc
    if not 2 <= factor <= 9:
        raise MathQuizError("固定因数必须在 2 到 9 之间。")
    return factor


def _normalize_style(value: object) -> str:
    text = str(value or "expression").strip().lower()
    if text in {"expression", "算式", "普通", "口算"}:
        return "expression"
    if text in {"word", "story", "应用题", "解决问题"}:
        return "word"
    raise MathQuizError("style 只能是 expression 或 word")


_VALID_OPERATIONS = frozenset({"add", "sub", "mul", "div"})


def _normalize_operations(value: object) -> tuple[str, ...]:
    """解析混合题型的可选运算集合（仅允许 add/sub/mul/div）。"""
    if value in (None, "", [], ()):
        return ()
    if isinstance(value, str):
        raw_items = [item.strip() for item in value.replace("，", ",").split(",") if item.strip()]
    elif isinstance(value, (list, tuple, set)):
        raw_items = [str(item or "").strip() for item in value if str(item or "").strip()]
    else:
        raise MathQuizError("operations 必须是 add/sub/mul/div 的列表。")
    result: list[str] = []
    for item in raw_items:
        op = _TOPIC_ALIASES.get(item.lower(), item.lower())
        if op not in _VALID_OPERATIONS:
            raise MathQuizError(f"不支持的运算类型：{item}")
        if op not in result:
            result.append(op)
    return tuple(result)
