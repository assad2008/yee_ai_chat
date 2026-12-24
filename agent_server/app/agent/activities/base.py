"""Shared staged-state adapter for second-phase learning activities.

Each activity keeps only per-session in-memory state.  Mutating actions run on
a deep copy and are committed later with an expected version, reusing the same
single-delivery guarantees as math_quiz.  Read-only actions never advance a
cursor, score, attempt count, or version.
"""
from __future__ import annotations

import copy
import time
from typing import Any


class ActivityError(ValueError):
    """User-safe activity error (shown as a short spoken explanation)."""


class StagedActivity:
    """Template for one session-isolated staged activity."""

    kind = "activity"
    MUTATING_ACTIONS: frozenset[str] = frozenset()

    def __init__(self, ttl: float = 30 * 60.0) -> None:
        self._states: dict[str, Any] = {}
        self._ttl = float(ttl)

    # -- public lifecycle -------------------------------------------------
    def clear_session(self, session_key: str) -> None:
        if session_key:
            self._states.pop(session_key, None)

    def peek(self, session_key: str) -> dict[str, Any] | None:
        self._prune()
        state = self._states.get(self._key(session_key))
        if state is None:
            return None
        return self._snapshot(state)

    def is_mutation(self, args: dict[str, Any]) -> bool:
        return self._action(args) in self.MUTATING_ACTIONS

    def handle(self, args: dict[str, Any], session_key: str = "") -> dict[str, Any]:
        """Direct tool execution path: apply mutations immediately, or read only."""
        self._prune()
        key = self._key(session_key)
        if self.is_mutation(args):
            result, expected, next_state = self.stage(args, session_key)
            if not self.commit(session_key, expected, next_state):
                raise ActivityError("刚才的活动状态已经变化，请再说一次。")
            return result
        current = self._states.get(key)
        result, _ = self._execute(args, key, copy.deepcopy(current))
        return result

    def stage(
        self, args: dict[str, Any], session_key: str = ""
    ) -> tuple[dict[str, Any], int, Any]:
        """Execute one mutating action on a copy; caller commits atomically."""
        self._prune()
        key = self._key(session_key)
        current = self._states.get(key)
        expected_version = int(getattr(current, "version", 0) or 0)
        sandbox = copy.deepcopy(current)
        result, next_state = self._execute(args, key, sandbox)
        if next_state is not None:
            next_state.version = expected_version + 1
            next_state.updated_at = time.monotonic()
        return result, expected_version, next_state

    def commit(
        self,
        session_key: str,
        expected_version: int,
        next_state: Any,
    ) -> bool:
        """Commit only if the session still has the expected version."""
        key = self._key(session_key)
        current = self._states.get(key)
        current_version = int(getattr(current, "version", 0) or 0)
        if current_version != int(expected_version):
            return False
        if next_state is None:
            self._states.pop(key, None)
        else:
            self._states[key] = next_state
        return True

    # -- subclass hooks ---------------------------------------------------
    @staticmethod
    def _key(session_key: str) -> str:
        return session_key or "anonymous"

    def _prune(self) -> None:
        now = time.monotonic()
        expired = [
            key
            for key, state in self._states.items()
            if now - float(getattr(state, "updated_at", now)) > self._ttl
        ]
        for key in expired:
            self._states.pop(key, None)

    def _action(self, args: dict[str, Any]) -> str:
        return str(args.get("action") or "start").strip().lower()

    def _execute(
        self,
        args: dict[str, Any],
        key: str,
        state: Any,
    ) -> tuple[dict[str, Any], Any]:
        raise NotImplementedError

    def _snapshot(self, state: Any) -> dict[str, Any]:
        raise NotImplementedError
