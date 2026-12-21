"""Small SQLite session log for the WebSocket agent.

中文说明：用 SQLite 记录每次设备会话与逐条对话消息，供管理端分页查询、
查看详情与统计使用；这里只做持久化，不含任何业务判断。
"""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class SessionStore:
    """会话日志的 SQLite 访问层。

    每个操作独立开连接：SQLite 连接不能跨线程共享，短连接也避免长期持锁；
    建表、写入与查询都由调用方按需触发。
    """

    def __init__(self, path: Path):
        self._path = Path(path)
        self._path.parent.mkdir(parents=True, exist_ok=True)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        """连接上下文：正常结束时提交，异常时未提交事务随 close 回滚。"""
        # 5 秒忙等超时，避免后台并发写入时立即抛出 database is locked。
        connection = sqlite3.connect(self._path, timeout=5)
        connection.row_factory = sqlite3.Row
        try:
            yield connection
            connection.commit()
        finally:
            connection.close()

    def init(self) -> None:
        """建表与索引；可重复执行，升级时不会破坏已有数据。"""
        with self._connect() as connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS sessions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    device_id TEXT NOT NULL,
                    started_at TEXT NOT NULL,
                    ended_at TEXT,
                    turns INTEGER NOT NULL DEFAULT 0,
                    last_text TEXT,
                    firmware_version TEXT NOT NULL DEFAULT ''
                )
                """
            )
            # 旧库可能还没有固件版本列；ALTER 加列保留全部历史会话。
            columns = {
                str(row["name"])
                for row in connection.execute("PRAGMA table_info(sessions)")
            }
            if "firmware_version" not in columns:
                connection.execute(
                    "ALTER TABLE sessions ADD COLUMN firmware_version "
                    "TEXT NOT NULL DEFAULT ''"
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

    @staticmethod
    def _clean_version(value: str | None) -> str:
        """清理设备上报的固件版本号：去空白、去控制字符并限制长度。"""
        raw = str(value or "").strip()
        cleaned = "".join(char for char in raw if char.isprintable())
        return cleaned[:64]

    def start(self, device_id: str, firmware_version: str = "") -> int:
        """开启一次设备会话，返回自增主键（即 session id）。

        ``firmware_version`` 记录连接建立时设备自报的固件版本；旧固件缺省为空串。
        """
        version = self._clean_version(firmware_version)
        with self._connect() as connection:
            cursor = connection.execute(
                "INSERT INTO sessions (device_id, started_at, firmware_version) "
                "VALUES (?, ?, ?)",
                (device_id, _now(), version),
            )
            return int(cursor.lastrowid)

    def set_firmware_version(self, row_id: int, firmware_version: str) -> None:
        """为已开启的会话补写握手阶段收到的固件版本号。"""
        version = self._clean_version(firmware_version)
        if not version:
            return
        with self._connect() as connection:
            connection.execute(
                "UPDATE sessions SET firmware_version = ? WHERE id = ?",
                (version, int(row_id)),
            )

    def end(self, row_id: int) -> None:
        """写入会话结束时间；重复调用会覆盖为最新时间。"""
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

        ``created_at`` 可显式传入以复用上游时间戳；空文本直接忽略；
        写入前统一去首尾空白，超长正文与预览各自截断。
        """
        text = (content or "").strip()
        if not text:
            return
        # 单条消息截断到 4000 字符，防止异常长文本撑大数据库与后台页面。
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
                # 只有用户消息累加回合数；last_text 只存前 200 字符预览。
                connection.execute(
                    "UPDATE sessions SET turns = turns + 1, last_text = ? WHERE id = ?",
                    (text[:200], int(row_id)),
                )

    def turn(self, row_id: int, text: str) -> None:
        """Record a user utterance (kept for callers/tests from older builds).

        实际行为等价于 ``add_message(row_id, "user", text)``。
        """
        self.add_message(row_id, "user", text)

    def reply(self, row_id: int, text: str) -> None:
        """Record an assistant reply.

        助手消息不增加回合数，也不更新会话列表预览。
        """
        self.add_message(row_id, "assistant", text)

    def get(self, row_id: int) -> dict | None:
        """按 id 读取会话摘要；不存在时返回 None。"""
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT id, device_id, started_at, ended_at, turns, last_text,
                       firmware_version
                FROM sessions WHERE id = ?
                """,
                (int(row_id),),
            ).fetchone()
        return dict(row) if row else None

    def messages(self, row_id: int) -> list[dict]:
        """按 id 升序返回某会话的全部消息，用于详情页回放。"""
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
        """按可选条件拼出 WHERE 子句与参数列表。

        ``device_id`` 用 LIKE 做包含匹配，``since`` 为左闭、``until`` 为右开，
        便于按自然日/小时切分区间；``alias`` 为多表查询时的列前缀。
        """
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
        """分页列出会话摘要，按 id 倒序（最新在前），并附带消息条数。"""
        where, params = self._filters(device_id, since, until, alias="s")
        with self._connect() as connection:
            # 消息条数用相关子查询实时统计，避免在 sessions 表维护冗余计数。
            rows = connection.execute(
                f"""
                SELECT s.id, s.device_id, s.started_at, s.ended_at, s.turns,
                       s.last_text, s.firmware_version,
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
        """统计符合筛选条件的会话总数，供管理端分页计算总页数。"""
        where, params = self._filters(device_id, since, until)
        with self._connect() as connection:
            row = connection.execute(
                f"SELECT COUNT(*) AS n FROM sessions{where}", params
            ).fetchone()
        return int(row["n"]) if row else 0

    def stats_since(self, started_at: str) -> dict[str, int]:
        """Session count and turn count for sessions started at/after a time.

        口径按“会话开始时间”，用 COALESCE 把无回合的会话计为 0。
        """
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
        """探活：能执行一次 ``SELECT 1`` 即认为数据库可用，异常返回 False。"""
        try:
            with self._connect() as connection:
                connection.execute("SELECT 1").fetchone()
            return True
        except sqlite3.Error:
            return False
