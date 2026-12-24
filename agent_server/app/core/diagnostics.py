"""Non-blocking per-turn diagnostics store for the admin dashboard.

中文职责：使用有界队列在后台批量写入每个真实语音轮次的摘要、阶段时间轴与
逻辑工具调用终态。音频处理线程仅做 ``put_nowait`` 入队，队列满时丢弃诊断并
累计 ``dropped_count``，绝不阻塞实时语音播报。不存储原始录音。
"""
from __future__ import annotations

import json
import logging
import queue
import sqlite3
import threading
from collections import defaultdict
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator
from zoneinfo import ZoneInfo

from .privacy import redact_text

logger = logging.getLogger(__name__)

_DEFAULT_QUEUE_MAX = 512
_BATCH_SIZE = 32
_FINAL_TOOL_STATUSES = frozenset({"success", "failed", "timeout"})


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _normalize_tool_status(raw: str) -> str:
    status = str(raw or "").strip().lower()
    if status.startswith("cache:"):
        status = status.removeprefix("cache:")
    if status in {"ok", "success"}:
        return "success"
    if status == "timeout":
        return "timeout"
    if status in {"blocked", "denied"}:
        return "denied"
    if status == "cancelled":
        return "cancelled"
    return "failed"


def _percentile(sorted_values: list[int], q: float) -> int | None:
    if not sorted_values:
        return None
    if len(sorted_values) == 1:
        return sorted_values[0]
    pos = max(0.0, min(1.0, q)) * (len(sorted_values) - 1)
    lo = int(pos)
    hi = min(lo + 1, len(sorted_values) - 1)
    frac = pos - lo
    return round(sorted_values[lo] + (sorted_values[hi] - sorted_values[lo]) * frac)


def _sanitize_spans(spans: Any) -> list[dict[str, Any]]:
    cleaned: list[dict[str, Any]] = []
    if not isinstance(spans, list):
        return cleaned
    for item in spans:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()[:32]
        if not name:
            continue
        try:
            start = int(item["start_ms"])
            end = int(item["end_ms"])
        except (KeyError, TypeError, ValueError):
            continue
        if end < start or start < 0:
            continue
        cleaned.append({"name": name, "start_ms": start, "end_ms": end})
    return cleaned


class TurnDiagnosticsStore:
    """SQLite-backed turn diagnostics with bounded non-blocking ingestion."""

    def __init__(self, path: Path, *, queue_max: int = _DEFAULT_QUEUE_MAX):
        self._path = Path(path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._queue: queue.Queue[dict[str, Any] | None] = queue.Queue(
            maxsize=max(1, int(queue_max))
        )
        self._dropped_lock = threading.Lock()
        self._dropped_count = 0
        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()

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
            connection.execute("PRAGMA journal_mode=WAL")
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS turn_traces (
                    turn_id TEXT PRIMARY KEY,
                    session_id INTEGER,
                    turn_seq INTEGER NOT NULL DEFAULT 0,
                    device_id TEXT NOT NULL DEFAULT '',
                    stage_id TEXT NOT NULL DEFAULT '',
                    committed_at TEXT NOT NULL,
                    route TEXT NOT NULL DEFAULT 'chat',
                    route_reason TEXT NOT NULL DEFAULT '',
                    tool_name TEXT NOT NULL DEFAULT '',
                    outcome TEXT NOT NULL DEFAULT 'success',
                    user_summary TEXT NOT NULL DEFAULT '',
                    reply_summary TEXT NOT NULL DEFAULT '',
                    first_audio_ms INTEGER,
                    spans_json TEXT NOT NULL DEFAULT '[]',
                    device_commands_sent INTEGER NOT NULL DEFAULT 0,
                    device_ack_status TEXT NOT NULL DEFAULT '',
                    error_kind TEXT NOT NULL DEFAULT '',
                    energy_envelope_json TEXT,
                    query_needs_json TEXT NOT NULL DEFAULT '[]',
                    query_incomplete_json TEXT NOT NULL DEFAULT '[]',
                    query_elapsed_ms INTEGER NOT NULL DEFAULT 0,
                    query_dedup_hits INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS idx_turns_committed_at
                    ON turn_traces (committed_at DESC, turn_id DESC);
                CREATE INDEX IF NOT EXISTS idx_turns_device_time
                    ON turn_traces (device_id, committed_at DESC);
                CREATE INDEX IF NOT EXISTS idx_turns_session_seq
                    ON turn_traces (session_id, turn_seq);

                CREATE TABLE IF NOT EXISTS turn_tool_calls (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    turn_id TEXT NOT NULL,
                    call_id TEXT NOT NULL,
                    tool_name TEXT NOT NULL,
                    status TEXT NOT NULL,
                    duration_ms INTEGER,
                    arguments_digest TEXT NOT NULL DEFAULT '',
                    argument_keys_json TEXT NOT NULL DEFAULT '[]',
                    start_ms INTEGER,
                    end_ms INTEGER,
                    error_code TEXT NOT NULL DEFAULT '',
                    committed_at TEXT NOT NULL,
                    UNIQUE(turn_id, call_id)
                );
                CREATE INDEX IF NOT EXISTS idx_tool_calls_time
                    ON turn_tool_calls (committed_at DESC);
                CREATE INDEX IF NOT EXISTS idx_tool_calls_turn
                    ON turn_tool_calls (turn_id);
                """
            )
            self._migrate_schema(connection)

    @staticmethod
    def _migrate_schema(connection: sqlite3.Connection) -> None:
        """Add Phase-2 columns in place; old rows remain readable with neutral defaults."""
        table_additions = {
            "turn_tool_calls": {
                "arguments_digest": "TEXT NOT NULL DEFAULT ''",
                "argument_keys_json": "TEXT NOT NULL DEFAULT '[]'",
                "start_ms": "INTEGER",
                "end_ms": "INTEGER",
                "error_code": "TEXT NOT NULL DEFAULT ''",
            },
            "turn_traces": {
                "query_needs_json": "TEXT NOT NULL DEFAULT '[]'",
                "query_incomplete_json": "TEXT NOT NULL DEFAULT '[]'",
                "query_elapsed_ms": "INTEGER NOT NULL DEFAULT 0",
                "query_dedup_hits": "INTEGER NOT NULL DEFAULT 0",
            },
        }
        for table, additions in table_additions.items():
            columns = {
                str(row[1])
                for row in connection.execute(f"PRAGMA table_info({table})").fetchall()
            }
            for name, declaration in additions.items():
                if name not in columns:
                    connection.execute(
                        f"ALTER TABLE {table} ADD COLUMN {name} {declaration}"
                    )

    def start(self) -> None:
        """Start the background batch writer thread (idempotent)."""
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._writer_loop,
            name="turn-diagnostics-writer",
            daemon=True,
        )
        self._thread.start()

    def stop(self, timeout_s: float = 2.0) -> None:
        """Drain queued diagnostics and stop the writer thread cleanly."""
        self._stop_event.set()
        thread = self._thread
        if thread is None:
            self._drain_remaining()
            return
        try:
            self._queue.put_nowait(None)
        except queue.Full:
            pass
        thread.join(timeout=timeout_s)
        self._drain_remaining()
        self._thread = None

    @property
    def dropped_count(self) -> int:
        with self._dropped_lock:
            return self._dropped_count

    def _increment_dropped(self) -> None:
        with self._dropped_lock:
            self._dropped_count += 1

    def enqueue(self, record: dict[str, Any]) -> bool:
        """Non-blocking enqueue. Drops and counts when the queue is full."""
        try:
            self._queue.put_nowait(record)
            return True
        except queue.Full:
            self._increment_dropped()
            return False

    def record_sync(self, record: dict[str, Any]) -> None:
        """Synchronously persist one turn summary (used in tests/shutdown)."""
        self._write_batch([record])

    def _drain_remaining(self) -> None:
        batch: list[dict[str, Any]] = []
        while True:
            try:
                item = self._queue.get_nowait()
            except queue.Empty:
                break
            if item is not None:
                batch.append(item)
            if len(batch) >= _BATCH_SIZE:
                self._write_batch(batch)
                batch.clear()
        if batch:
            self._write_batch(batch)

    def _writer_loop(self) -> None:
        while not self._stop_event.is_set():
            batch: list[dict[str, Any]] = []
            try:
                first = self._queue.get(timeout=0.25)
            except queue.Empty:
                continue
            if first is None:
                break
            batch.append(first)
            while len(batch) < _BATCH_SIZE:
                try:
                    item = self._queue.get_nowait()
                except queue.Empty:
                    break
                if item is None:
                    self._write_batch(batch)
                    return
                batch.append(item)
            self._write_batch(batch)

    def _write_batch(self, batch: list[dict[str, Any]]) -> None:
        if not batch:
            return
        try:
            with self._connect() as connection:
                for raw in batch:
                    turn_id = str(raw.get("turn_id") or "").strip()[:96]
                    if not turn_id:
                        continue
                    committed_at = str(raw.get("committed_at") or _utc_now_iso())
                    first_audio_raw = raw.get("first_audio_ms")
                    first_audio_ms: int | None
                    if first_audio_raw is None:
                        first_audio_ms = None
                    else:
                        try:
                            val = int(first_audio_raw)
                            first_audio_ms = val if val >= 0 else None
                        except (TypeError, ValueError):
                            first_audio_ms = None

                    spans = _sanitize_spans(raw.get("spans"))
                    user_summary = redact_text(str(raw.get("user_summary") or "").strip())[:120]
                    reply_summary = redact_text(str(raw.get("reply_summary") or "").strip())[:200]
                    envelope = raw.get("energy_envelope")
                    envelope_json = (
                        json.dumps(envelope, separators=(",", ":"))
                        if isinstance(envelope, list) and envelope
                        else None
                    )
                    session_id = raw.get("session_id")
                    session_id_val = int(session_id) if session_id is not None else None
                    # Only persist the planner's labels, never a response, tool argument or transcript.
                    needs_raw = raw.get("query_needs")
                    needs = [
                        {key: str(item[key])[:64] for key in ("name", "status", "answer_source", "city") if item.get(key)}
                        for item in (needs_raw[:32] if isinstance(needs_raw, list) else [])
                        if isinstance(item, dict) and item.get("name") and item.get("status")
                    ]
                    incomplete_raw = raw.get("query_incomplete")
                    incomplete = (
                        [
                            str(item)[:64]
                            for item in incomplete_raw[:32]
                            if str(item).strip()
                        ]
                        if isinstance(incomplete_raw, list)
                        else []
                    )
                    try:
                        query_elapsed_ms = max(0, int(raw.get("query_elapsed_ms") or 0))
                    except (TypeError, ValueError):
                        query_elapsed_ms = 0
                    try:
                        query_dedup_hits = max(0, int(raw.get("query_dedup_hits") or 0))
                    except (TypeError, ValueError):
                        query_dedup_hits = 0

                    connection.execute(
                        """
                        INSERT OR REPLACE INTO turn_traces (
                            turn_id, session_id, turn_seq, device_id, stage_id,
                            committed_at, route, route_reason, tool_name, outcome,
                            user_summary, reply_summary, first_audio_ms, spans_json,
                            device_commands_sent, device_ack_status, error_kind,
                            energy_envelope_json, query_needs_json, query_incomplete_json,
                            query_elapsed_ms, query_dedup_hits
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            turn_id,
                            session_id_val,
                            int(raw.get("turn_seq") or 0),
                            str(raw.get("device_id") or "")[:80],
                            str(raw.get("stage_id") or "")[:40],
                            committed_at,
                            str(raw.get("route") or "chat")[:24],
                            str(raw.get("route_reason") or "")[:64],
                            str(raw.get("tool_name") or "")[:80],
                            str(raw.get("outcome") or "success")[:24],
                            user_summary,
                            reply_summary,
                            first_audio_ms,
                            json.dumps(spans, ensure_ascii=False, separators=(",", ":")),
                            max(0, int(raw.get("device_commands_sent") or 0)),
                            str(raw.get("device_ack_status") or "")[:24],
                            str(raw.get("error_kind") or "")[:48],
                            envelope_json,
                            json.dumps(needs, ensure_ascii=False, separators=(",", ":")),
                            json.dumps(
                                incomplete,
                                ensure_ascii=False,
                                separators=(",", ":"),
                            ),
                            query_elapsed_ms,
                            query_dedup_hits,
                        ),
                    )

                    tool_calls = raw.get("tool_calls") or []
                    for idx, call in enumerate(tool_calls):
                        if not isinstance(call, dict):
                            continue
                        tool_name = str(call.get("tool_name") or "").strip()[:80]
                        if not tool_name:
                            continue
                        call_id = str(call.get("call_id") or f"{idx}-{tool_name}")[:160]
                        status = _normalize_tool_status(str(call.get("status") or "failed"))
                        dur_raw = call.get("duration_ms")
                        duration_ms: int | None
                        if dur_raw is None:
                            duration_ms = None
                        else:
                            try:
                                duration_ms = max(0, int(dur_raw))
                            except (TypeError, ValueError):
                                duration_ms = None
                        start_raw = call.get("start_ms")
                        end_raw = call.get("end_ms")
                        try:
                            start_ms = max(0, int(start_raw)) if start_raw is not None else None
                        except (TypeError, ValueError):
                            start_ms = None
                        try:
                            end_ms = max(0, int(end_raw)) if end_raw is not None else None
                        except (TypeError, ValueError):
                            end_ms = None
                        keys_raw = call.get("argument_keys")
                        keys = (
                            [str(item)[:40] for item in keys_raw[:32]]
                            if isinstance(keys_raw, list)
                            else []
                        )
                        arguments_digest = str(call.get("arguments_digest") or "")[:64]
                        error_code = str(call.get("error_code") or "")[:48]
                        connection.execute(
                            """
                            INSERT INTO turn_tool_calls (
                                turn_id, call_id, tool_name, status, duration_ms,
                                arguments_digest, argument_keys_json, start_ms, end_ms,
                                error_code, committed_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            ON CONFLICT(turn_id, call_id) DO UPDATE SET
                                status = excluded.status,
                                duration_ms = excluded.duration_ms,
                                arguments_digest = excluded.arguments_digest,
                                argument_keys_json = excluded.argument_keys_json,
                                start_ms = excluded.start_ms,
                                end_ms = excluded.end_ms,
                                error_code = excluded.error_code
                            """,
                            (
                                turn_id,
                                call_id,
                                tool_name,
                                status,
                                duration_ms,
                                arguments_digest,
                                json.dumps(keys, ensure_ascii=False, separators=(",", ":")),
                                start_ms,
                                end_ms,
                                error_code,
                                committed_at,
                            ),
                        )
        except Exception:
            logger.exception("failed to persist turn diagnostics batch (%d items)", len(batch))

    @staticmethod
    def _row_to_turn(row: sqlite3.Row, tool_calls: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        try:
            spans = json.loads(row["spans_json"] or "[]")
        except (TypeError, ValueError):
            spans = []
        envelope_raw = row["energy_envelope_json"]
        try:
            envelope = json.loads(envelope_raw) if envelope_raw else None
        except (TypeError, ValueError):
            envelope = None
        try:
            needs = json.loads(row["query_needs_json"] or "[]")
        except (TypeError, ValueError, IndexError):
            needs = []
        try:
            incomplete = json.loads(row["query_incomplete_json"] or "[]")
        except (TypeError, ValueError, IndexError):
            incomplete = []
        item: dict[str, Any] = {
            "turn_id": row["turn_id"],
            "session_id": row["session_id"],
            "turn_seq": row["turn_seq"],
            "device_id": row["device_id"],
            "stage_id": row["stage_id"],
            "committed_at": row["committed_at"],
            "route": row["route"],
            "route_reason": row["route_reason"],
            "tool_name": row["tool_name"],
            "outcome": row["outcome"],
            "user_summary": row["user_summary"],
            "reply_summary": row["reply_summary"],
            "first_audio_ms": row["first_audio_ms"],
            "spans": spans if isinstance(spans, list) else [],
            "device_commands_sent": int(row["device_commands_sent"] or 0),
            "device_ack_status": row["device_ack_status"] or "",
            "error_kind": row["error_kind"] or "",
            "energy_envelope": envelope if isinstance(envelope, list) else None,
            "query_needs": needs if isinstance(needs, list) else [],
            "query_incomplete": (
                [str(item) for item in incomplete[:32]]
                if isinstance(incomplete, list)
                else []
            ),
            "query_elapsed_ms": int(row["query_elapsed_ms"] or 0),
            "query_dedup_hits": int(row["query_dedup_hits"] or 0),
        }
        if tool_calls is not None:
            item["tool_calls"] = tool_calls
        return item

    def list_turns(
        self,
        limit: int = 7,
        *,
        device_id: str = "",
        before: str = "",
    ) -> tuple[list[dict[str, Any]], str]:
        clauses: list[str] = []
        params: list[object] = []
        if device_id:
            clauses.append("device_id = ?")
            params.append(device_id)
        if before:
            # Cursor format: "<committed_at>|<turn_id>" or plain ISO timestamp.
            if "|" in before:
                b_at, b_id = before.split("|", 1)
                clauses.append("(committed_at < ? OR (committed_at = ? AND turn_id < ?))")
                params.extend([b_at, b_at, b_id])
            else:
                clauses.append("committed_at < ?")
                params.append(before)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        fetch_n = max(1, min(int(limit), 50))
        with self._connect() as connection:
            rows = connection.execute(
                f"""
                SELECT * FROM turn_traces{where}
                ORDER BY committed_at DESC, turn_id DESC
                LIMIT ?
                """,
                (*params, fetch_n + 1),
            ).fetchall()
        has_more = len(rows) > fetch_n
        sliced = rows[:fetch_n]
        turns = [self._row_to_turn(row) for row in sliced]
        next_cursor = (
            f"{sliced[-1]['committed_at']}|{sliced[-1]['turn_id']}"
            if has_more and sliced
            else ""
        )
        return turns, next_cursor

    def get_turn(self, turn_id: str) -> dict[str, Any] | None:
        key = str(turn_id or "").strip()
        if not key:
            return None
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM turn_traces WHERE turn_id = ?", (key,)
            ).fetchone()
            if row is None:
                return None
            calls = connection.execute(
                """
                SELECT call_id, tool_name, status, duration_ms,
                       arguments_digest, argument_keys_json, start_ms, end_ms, error_code
                FROM turn_tool_calls
                WHERE turn_id = ?
                ORDER BY id ASC
                """,
                (key,),
            ).fetchall()
        call_items: list[dict[str, Any]] = []
        for call in calls:
            item = dict(call)
            keys_json = item.pop("argument_keys_json", "[]")
            try:
                keys = json.loads(keys_json or "[]")
            except (TypeError, ValueError):
                keys = []
            item["argument_keys"] = keys if isinstance(keys, list) else []
            call_items.append(item)
        return self._row_to_turn(row, call_items)

    def list_devices_seen(self, limit: int = 50) -> list[str]:
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT DISTINCT device_id FROM turn_traces
                WHERE device_id != ''
                ORDER BY committed_at DESC
                LIMIT ?
                """,
                (max(1, min(int(limit), 100)),),
            ).fetchall()
        return [str(row["device_id"]) for row in rows]

    def stats_since(self, since_utc_iso: str, *, tz: ZoneInfo) -> dict[str, Any]:
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT committed_at, first_audio_ms, outcome
                FROM turn_traces
                WHERE committed_at >= ?
                ORDER BY committed_at ASC
                """,
                (since_utc_iso,),
            ).fetchall()
            tool_rows = connection.execute(
                """
                SELECT status FROM turn_tool_calls
                WHERE committed_at >= ?
                """,
                (since_utc_iso,),
            ).fetchall()

        latencies: list[int] = []
        hourly_turns: dict[str, int] = defaultdict(int)
        hourly_latencies: dict[str, list[int]] = defaultdict(list)

        for row in rows:
            outcome = str(row["outcome"] or "")
            raw_at = str(row["committed_at"] or "")
            try:
                local_dt = datetime.fromisoformat(raw_at).astimezone(tz)
                bucket = f"{local_dt.hour:02d}"
            except ValueError:
                bucket = ""
            if bucket:
                hourly_turns[bucket] += 1
            ms = row["first_audio_ms"]
            if ms is not None and outcome != "cancelled":
                val = int(ms)
                if val >= 0:
                    latencies.append(val)
                    if bucket:
                        hourly_latencies[bucket].append(val)

        latencies.sort()
        avg_ms = round(sum(latencies) / len(latencies)) if latencies else None
        p50_ms = _percentile(latencies, 0.5)
        p95_ms = _percentile(latencies, 0.95)

        success_n = 0
        failed_n = 0
        timeout_n = 0
        for row in tool_rows:
            st = str(row["status"] or "")
            if st == "success":
                success_n += 1
            elif st == "timeout":
                timeout_n += 1
            elif st == "failed":
                failed_n += 1
        denom = success_n + failed_n + timeout_n
        success_rate = round((success_n / denom) * 100.0, 1) if denom > 0 else None

        hours = sorted(hourly_turns.keys())
        trend_turns = [{"hour": h, "count": hourly_turns[h]} for h in hours]
        trend_latency = [
            {
                "hour": h,
                "avg_ms": round(sum(hourly_latencies[h]) / len(hourly_latencies[h])),
            }
            for h in hours
            if hourly_latencies[h]
        ]

        return {
            "window": "today",
            "timezone": str(tz),
            "updated_at": _utc_now_iso(),
            "total_turns": len(rows),
            "first_audio_samples": len(latencies),
            "avg_first_audio_ms": avg_ms,
            "p50_first_audio_ms": p50_ms,
            "p95_first_audio_ms": p95_ms,
            "tool_success_count": success_n,
            "tool_failed_count": failed_n,
            "tool_timeout_count": timeout_n,
            "tool_success_rate": success_rate,
            "dropped_count": self.dropped_count,
            "trend_turns": trend_turns,
            "trend_latency": trend_latency,
        }
