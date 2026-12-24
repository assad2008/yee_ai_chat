"""Build a cross-session arithmetic review queue from authorized attempts."""
from __future__ import annotations

import datetime as dt
import re
from typing import Any

from ..core.profile_store import ProfileStore

_EXPR_RE = re.compile(r"^\s*(\d+)\s*([+\-*/×÷])\s*(\d+)\s*$")
_OP_MAP = {"+": "add", "-": "sub", "*": "mul", "×": "mul", "/": "div", "÷": "div"}


def parse_expression(text: object) -> dict[str, Any] | None:
    match = _EXPR_RE.match(str(text or ""))
    if not match:
        return None
    return {
        "a": int(match.group(1)),
        "op": _OP_MAP[match.group(2)],
        "b": int(match.group(3)),
        "expression": f"{int(match.group(1))} {match.group(2)} {int(match.group(3))}",
    }


def build_review_queue(
    store: ProfileStore,
    profile_id: int,
    *,
    limit: int = 8,
    now: dt.datetime | None = None,
) -> list[dict[str, Any]]:
    """Return unresolved math items ordered by recency/frequency.

    An item is resolved only when its latest attempt is an independent
    correct answer.  Skipped, uncertain and technical outcomes are never
    counted as wrong.  Only normalized arithmetic expressions are returned.
    """
    attempts = store.list_attempts(profile_id, limit=500)
    grouped: dict[str, list[dict[str, Any]]] = {}
    for item in attempts:
        if item.get("activity_id") != "math_quiz":
            continue
        grouped.setdefault(str(item.get("item_id") or ""), []).append(item)
    current = now or dt.datetime.now(dt.timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=dt.timezone.utc)
    queue: list[dict[str, Any]] = []
    for expression, rows in grouped.items():
        rows.sort(key=lambda row: (row.get("created_at") or "", int(row.get("attempt_no") or 0)))
        latest = rows[-1]
        if latest.get("outcome") not in {"incorrect", "revealed"}:
            continue
        spec = parse_expression(expression)
        if spec is None:
            continue
        wrongs = [row for row in rows if row.get("outcome") in {"incorrect", "revealed"}]
        wrong_count = len(wrongs)
        try:
            last_stamp = dt.datetime.fromisoformat(str(latest.get("created_at") or ""))
            if last_stamp.tzinfo is None:
                last_stamp = last_stamp.replace(tzinfo=dt.timezone.utc)
            age_days = max(0.0, (current - last_stamp).total_seconds() / 86400.0)
        except (TypeError, ValueError):
            age_days = 0.0
        priority = round(
            100.0 - min(age_days, 30.0) * 2.0 + min(wrong_count, 8) * 5.0
            + (3.0 if latest.get("outcome") == "incorrect" else 0.0),
            2,
        )
        queue.append(
            {
                **spec,
                "item_id": expression,
                "outcome": latest.get("outcome"),
                "wrong_count": wrong_count,
                "last_wrong_at": latest.get("created_at"),
                "priority": priority,
            }
        )
    queue.sort(
        key=lambda item: (
            float(item.get("priority") or 0.0),
            str(item.get("last_wrong_at") or ""),
        ),
        reverse=True,
    )
    return queue[: max(1, min(int(limit), 10))]


__all__ = ["build_review_queue", "parse_expression"]
