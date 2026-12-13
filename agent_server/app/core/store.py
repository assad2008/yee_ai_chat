"""Small SQLite session log for the WebSocket agent."""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class SessionStore:
    def __init__(self, path: Path):
        self._path = Path(path)
        self._path.parent.mkdir(parents=True, exist_ok=True)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(self._path, timeout=5)
        connection.row_factory = sqlite3.Row
        try:
            yield connection
            connection.commit()
        finally:
            connection.close()

    def init(self) -> None:
        with self._connect() as connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS sessions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    device_id TEXT NOT NULL,
                    started_at TEXT NOT NULL,
                    ended_at TEXT,
                    turns INTEGER NOT NULL DEFAULT 0,
                    last_text TEXT
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id INTEGER NOT NULL,
                    role TEXT NOT NULL,
                    content TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_messages_session
                ON messages (session_id, id)
                """
            )

    def start(self, device_id: str) -> int:
        with self._connect() as connection:
            cursor = connection.execute(
                "INSERT INTO sessions (device_id, started_at) VALUES (?, ?)",
                (device_id, _now()),
            )
            return int(cursor.lastrowid)

    def end(self, row_id: int) -> None:
        with self._connect() as connection:
            connection.execute(
                "UPDATE sessions SET ended_at = ? WHERE id = ?", (_now(), row_id)
            )

    def add_message(
        self,
        row_id: int,
        role: str,
        content: str,
        created_at: str | None = None,
    ) -> None:
        """Append one conversation message.

        ``role == "user"`` also bumps the session turn counter and the
        ``last_text`` preview shown in the session list.
        """
        text = (content or "").strip()
        if not text:
            return
        text = text[:4000]
        at = created_at or _now()
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO messages (session_id, role, content, created_at)
                VALUES (?, ?, ?, ?)
                """,
                (int(row_id), role, text, at),
            )
            if role == "user":
                connection.execute(
                    "UPDATE sessions SET turns = turns + 1, last_text = ? WHERE id = ?",
                    (text[:200], int(row_id)),
                )

    def turn(self, row_id: int, text: str) -> None:
        """Record a user utterance (kept for callers/tests from older builds)."""
        self.add_message(row_id, "user", text)

    def reply(self, row_id: int, text: str) -> None:
        """Record an assistant reply."""
        self.add_message(row_id, "assistant", text)

    def get(self, row_id: int) -> dict | None:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT id, device_id, started_at, ended_at, turns, last_text
                FROM sessions WHERE id = ?
                """,
                (int(row_id),),
            ).fetchone()
        return dict(row) if row else None

    def messages(self, row_id: int) -> list[dict]:
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT id, role, content, created_at
                FROM messages WHERE session_id = ? ORDER BY id
                """,
                (int(row_id),),
            ).fetchall()
        return [dict(row) for row in rows]

    @staticmethod
    def _filters(
        device_id: str = "",
        since: str = "",
        until: str = "",
        alias: str = "",
    ) -> tuple[str, list[object]]:
        prefix = f"{alias}." if alias else ""
        clauses: list[str] = []
        params: list[object] = []
        if device_id:
            clauses.append(f"{prefix}device_id LIKE ?")
            params.append(f"%{device_id}%")
        if since:
            clauses.append(f"{prefix}started_at >= ?")
            params.append(since)
        if until:
            clauses.append(f"{prefix}started_at < ?")
            params.append(until)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        return where, params

    def list(
        self,
        limit: int = 50,
        offset: int = 0,
        *,
        device_id: str = "",
        since: str = "",
        until: str = "",
    ) -> list[dict]:
        where, params = self._filters(device_id, since, until, alias="s")
        with self._connect() as connection:
            rows = connection.execute(
                f"""
                SELECT s.id, s.device_id, s.started_at, s.ended_at, s.turns,
                       s.last_text,
                       (SELECT COUNT(*) FROM messages m
                        WHERE m.session_id = s.id) AS message_count
                FROM sessions s{where}
                ORDER BY s.id DESC LIMIT ? OFFSET ?
                """,
                (*params, int(limit), int(offset)),
            ).fetchall()
        return [dict(row) for row in rows]

    def count(
        self,
        *,
        device_id: str = "",
        since: str = "",
        until: str = "",
    ) -> int:
        where, params = self._filters(device_id, since, until)
        with self._connect() as connection:
            row = connection.execute(
                f"SELECT COUNT(*) AS n FROM sessions{where}", params
            ).fetchone()
        return int(row["n"]) if row else 0

    def stats_since(self, started_at: str) -> dict[str, int]:
        """Session count and turn count for sessions started at/after a time."""
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT COUNT(*) AS sessions, COALESCE(SUM(turns), 0) AS turns
                FROM sessions WHERE started_at >= ?
                """,
                (started_at,),
            ).fetchone()
        return {
            "sessions": int(row["sessions"]) if row else 0,
            "turns": int(row["turns"]) if row else 0,
        }

    def ping(self) -> bool:
        try:
            with self._connect() as connection:
                connection.execute("SELECT 1").fetchone()
            return True
        except sqlite3.Error:
            return False
