"""Tests for the stateful math quiz tool."""
from __future__ import annotations

import asyncio
import json

import pytest

from app.knowledge.math_quiz import MathQuiz, MathQuizError, parse_answer
from app.core.settings import Settings
from app.agent.tools import ToolContext, ToolRegistry


class FakeWeather:
    async def get_weather(self, city: str | None, days: int) -> dict:
        return {"city": city or "西安", "days": days, "source": "fake"}

    async def aclose(self) -> None:
        return None


def _answer_of(quiz: MathQuiz, key: str) -> int:
    state = quiz._states[key]
    assert state.question is not None
    return state.question.answer


def test_parse_answer_supports_arabic_and_chinese() -> None:
    assert parse_answer("15") == 15
    assert parse_answer("十五") == 15
    assert parse_answer("一百零五") == 105
    assert parse_answer("答案是 23") == 23
    assert parse_answer("7加8等于15") == 15
    assert parse_answer("两") == 2
    assert parse_answer("不知道") is None
    assert parse_answer("") is None


def test_question_generation_ranges_and_answers() -> None:
    quiz = MathQuiz()
    for level in ("easy", "medium", "hard"):
        for _ in range(100):
            quiz.handle({"action": "start", "level": level}, f"s-{level}")
            question = quiz._states[f"s-{level}"].question
            assert question is not None
            assert question.answer >= 0
            if question.op == "add":
                assert question.a + question.b == question.answer
            elif question.op == "sub":
                assert question.a >= question.b
                assert question.a - question.b == question.answer
            elif question.op == "mul":
                assert question.a * question.b == question.answer
            else:
                assert question.b > 0
                assert question.a % question.b == 0
                assert question.a // question.b == question.answer
            if level == "easy":
                assert question.answer <= 20 if question.op in {"add", "sub"} else True
            if level == "medium":
                assert question.answer <= 100 if question.op in {"add", "sub"} else True


def test_correct_answer_moves_to_next_question() -> None:
    quiz = MathQuiz()
    start = quiz.handle({"action": "start", "count": 3, "topic": "add"}, "s1")
    assert start["action"] == "start"
    assert start["question"]["index"] == 1
    assert "answer" not in start["question"]

    answer = _answer_of(quiz, "s1")
    result = quiz.handle({"action": "answer", "answer": str(answer)}, "s1")
    assert result["correct"] is True
    assert result["index"] == 2
    assert result["next_question"]["index"] == 2
    assert result["correct_count"] == 1


def test_two_wrong_answers_reveal_and_advance() -> None:
    quiz = MathQuiz()
    quiz.handle({"action": "start", "count": 3}, "s1")
    answer = _answer_of(quiz, "s1")
    wrong = str(answer + 1)

    first = quiz.handle({"action": "answer", "answer": wrong}, "s1")
    assert first["correct"] is False
    assert first["attempts_left"] == 1
    assert first["hint"]

    second = quiz.handle({"action": "answer", "answer": wrong}, "s1")
    assert second["correct"] is False
    assert second["revealed_answer"] == answer
    assert second["next_question"]["index"] == 2


def test_finish_and_stop() -> None:
    quiz = MathQuiz()
    quiz.handle({"action": "start", "count": 3}, "s1")
    for _ in range(3):
        result = quiz.handle(
            {"action": "answer", "answer": str(_answer_of(quiz, "s1"))}, "s1"
        )
    assert result["finished"] is True
    assert result["correct_count"] == 3
    assert "s1" not in quiz._states

    quiz.handle({"action": "start", "count": 3}, "s2")
    stopped = quiz.handle({"action": "stop"}, "s2")
    assert stopped["action"] == "stop"
    assert stopped["finished"] is True
    assert "s2" not in quiz._states

    no_game = quiz.handle({"action": "stop"}, "s3")
    assert no_game["finished"] is False
    assert no_game["correct_count"] == 0


def test_next_and_status() -> None:
    quiz = MathQuiz()
    quiz.handle({"action": "start", "count": 5}, "s1")
    status = quiz.handle({"action": "status"}, "s1")
    assert status["question"]["index"] == 1

    nxt = quiz.handle({"action": "next"}, "s1")
    assert nxt["action"] == "next"
    assert nxt["next_question"]["index"] == 2
    assert quiz._states["s1"].answered == 1


def test_session_isolation_and_cleanup() -> None:
    quiz = MathQuiz()
    quiz.handle({"action": "start", "count": 3}, "a")
    quiz.handle({"action": "start", "count": 3}, "b")
    answer_a = _answer_of(quiz, "a")

    result = quiz.handle({"action": "answer", "answer": str(answer_a)}, "a")
    assert result["correct"] is True
    assert quiz._states["b"].index == 1

    quiz.clear_session("a")
    assert "a" not in quiz._states
    with pytest.raises(MathQuizError):
        quiz.handle({"action": "answer", "answer": "1"}, "a")

    with pytest.raises(MathQuizError):
        quiz.handle({"action": "answer", "answer": "1"}, "missing")


def test_count_is_clamped() -> None:
    quiz = MathQuiz()
    quiz.handle({"action": "start", "count": 99}, "s1")
    assert quiz._states["s1"].total == 10
    quiz.handle({"action": "start", "count": 1}, "s1")
    assert quiz._states["s1"].total == 3


def test_math_quiz_tool_uses_session_context() -> None:
    registry = ToolRegistry(Settings(default_city="西安"), weather=FakeWeather(), search=None)
    context = ToolContext(session_key="ws-session-1")

    start = json.loads(
        asyncio.run(
            registry.execute("math_quiz", '{"action":"start","count":3}', context)
        )
    )
    assert start["action"] == "start"
    assert start["question"]["question"]
    answer = registry._quiz._states["ws-session-1"].question.answer

    result = json.loads(
        asyncio.run(
            registry.execute(
                "math_quiz",
                json.dumps({"action": "answer", "answer": answer}),
                context,
            )
        )
    )
    assert result["correct"] is True

    registry.clear_session("ws-session-1")
    missing = json.loads(
        asyncio.run(
            registry.execute("math_quiz", '{"action":"answer","answer":"1"}', context)
        )
    )
    assert "error" in missing
