"""SQLite persistence for authorized profiles, memory and daily-life records.

Phase-three data is deliberately separate from session logs and turn
diagnostics.  A row is only usable through a currently authorized profile
binding; deleting a profile or one of its scopes removes the corresponding
records, caches are not authoritative, and every mutating API commits a short
SQLite transaction.  No audio, raw transcripts or free-form medical data are
stored here.
"""
from __future__ import annotations

import json
import re
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

PROFILE_SCOPES = ("preferences", "learning", "story", "schedule")
PROFILE_SCOPE_ALIASES = {
    "偏好": "preferences",
    "记忆": "preferences",
    "偏好记忆": "preferences",
    "学习": "learning",
    "学习记录": "learning",
    "故事": "story",
    "故事存档": "story",
    "日程": "schedule",
    "待办": "schedule",
    "课程": "schedule",
}
SCHEMA_VERSION = 1
_ALIAS_RE = re.compile(r"[\x00-\x1f\x7f]")
_KEY_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
_ITEM_KINDS = frozenset(
    {"todo", "course", "countdown", "reading", "event", "note", "study_plan"}
)
_OUTCOMES = frozenset(
    {
        "correct",
        "incorrect",
        "skipped",
        "revealed",
        "uncertain",
        "technical_error",
    }
)


class ProfileStoreError(ValueError):
    """A user-safe persistence error; the message contains no private values."""


class ProfileStoreConflict(ProfileStoreError):
    """Optimistic revision conflict while updating a saved activity/story."""


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _normalize_now(now: str | datetime | None = None) -> datetime:
    if isinstance(now, datetime):
        value = now
    elif isinstance(now, str) and now:
        try:
            value = datetime.fromisoformat(now.replace("Z", "+00:00"))
        except ValueError:
            value = datetime.now(timezone.utc)
    else:
        value = datetime.now(timezone.utc)
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _iso_now(now: str | datetime | None = None) -> str:
    return _normalize_now(now).isoformat(timespec="seconds")


def _expiry(ttl_s: float, now: str | datetime | None = None) -> str:
    return (
        _normalize_now(now) + timedelta(seconds=max(0.001, float(ttl_s)))
    ).isoformat(timespec="milliseconds")


def _iso_expiry(value: object) -> str:
    if isinstance(value, datetime):
        return _iso_now(value)
    if isinstance(value, str) and value.strip():
        try:
            parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError as exc:
            raise ProfileStoreError("到期时间格式不正确，应使用 ISO 8601 时间。") from exc
        return _iso_now(parsed)
    raise ProfileStoreError("到期时间格式不正确，应使用 ISO 8601 时间。")


def _expired(value: str | None, now: str | datetime | None = None) -> bool:
    if not value:
        return False
    try:
        return _normalize_now(value) <= _normalize_now(now)
    except (TypeError, ValueError):
        return True


def _clean_alias(value: object) -> str:
    text = _ALIAS_RE.sub("", str(value or "")).strip()
    if not text:
        raise ProfileStoreError("档案名称不能为空。")
    if len(text) > 40:
        raise ProfileStoreError("档案名称不能超过 40 个字。")
    return text


def _journal(value: Any) -> str:
    try:
        text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError) as exc:
        raise ProfileStoreError("记录内容无法保存为 JSON。") from exc
    if len(text.encode("utf-8")) > 12000:
        raise ProfileStoreError("记录内容过长，请缩短或拆分成多个条目。")
    return text


def _loads(value: str | None, default: Any) -> Any:
    try:
        return json.loads(value) if value else default
    except (TypeError, ValueError):
        return default


def _scope(value: object) -> str:
    text = str(value or "").strip().lower()
    text = PROFILE_SCOPE_ALIASES.get(text, text)
    if text not in PROFILE_SCOPES:
        raise ProfileStoreError(
            "授权范围只能是 preferences、learning、story 或 schedule。"
        )
    return text


class ProfileStore:
    """Short-lived SQLite transactions over profile-scoped records."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._write_lock = threading.RLock()
        self.init()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(self.path, timeout=5)
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("PRAGMA foreign_keys=ON")
            yield connection
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        with self._write_lock:
            with self._connect() as connection:
                yield connection

    def init(self) -> None:
        with self._write() as connection:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS profiles (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    alias TEXT NOT NULL,
                    stage_id TEXT NOT NULL DEFAULT '',
                    enabled INTEGER NOT NULL DEFAULT 1,
                    revision INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS profile_permissions (
                    profile_id INTEGER NOT NULL REFERENCES profiles(id) ON DELETE CASCADE,
                    scope TEXT NOT NULL,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    updated_at TEXT NOT NULL,
                    expires_at TEXT,
                    PRIMARY KEY (profile_id, scope)
                );
                CREATE TABLE IF NOT EXISTS profile_preferences (
                    profile_id INTEGER NOT NULL REFERENCES profiles(id) ON DELETE CASCADE,
                    key TEXT NOT NULL,
                    value_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    expires_at TEXT,
                    PRIMARY KEY (profile_id, key)
                );
                CREATE TABLE IF NOT EXISTS practice_attempts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    profile_id INTEGER NOT NULL REFERENCES profiles(id) ON DELETE CASCADE,
                    activity_id TEXT NOT NULL,
                    item_id TEXT NOT NULL,
                    attempt_no INTEGER NOT NULL,
                    skill TEXT NOT NULL DEFAULT '',
                    outcome TEXT NOT NULL,
                    hint_count INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    UNIQUE (profile_id, activity_id, item_id, attempt_no)
                );
                CREATE INDEX IF NOT EXISTS idx_practice_profile_time
                    ON practice_attempts (profile_id, created_at DESC);
                CREATE TABLE IF NOT EXISTS activity_saves (
                    profile_id INTEGER NOT NULL REFERENCES profiles(id) ON DELETE CASCADE,
                    activity_id TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    schema_version INTEGER NOT NULL DEFAULT 1,
                    state_json TEXT NOT NULL,
                    revision INTEGER NOT NULL DEFAULT 1,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (profile_id, activity_id)
                );
                CREATE TABLE IF NOT EXISTS schedule_items (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    profile_id INTEGER NOT NULL REFERENCES profiles(id) ON DELETE CASCADE,
                    kind TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    local_date TEXT NOT NULL DEFAULT '',
                    local_time TEXT NOT NULL DEFAULT '',
                    timezone TEXT NOT NULL DEFAULT '',
                    repeat_rule TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'active',
                    revision INTEGER NOT NULL DEFAULT 1,
                    metadata_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_schedule_profile_kind
                    ON schedule_items (profile_id, kind, status, local_date);
                CREATE TABLE IF NOT EXISTS operation_receipts (
                    owner_scope TEXT NOT NULL,
                    operation_id TEXT NOT NULL,
                    type TEXT NOT NULL,
                    result_code TEXT NOT NULL,
                    object_id INTEGER,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (owner_scope, operation_id)
                );
                CREATE TABLE IF NOT EXISTS profile_bindings (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    profile_id INTEGER NOT NULL REFERENCES profiles(id) ON DELETE CASCADE,
                    device_id TEXT NOT NULL DEFAULT '',
                    session_key TEXT NOT NULL DEFAULT '',
                    expires_at TEXT NOT NULL,
                    active INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL,
                    created_by TEXT NOT NULL DEFAULT ''
                );
                CREATE INDEX IF NOT EXISTS idx_bindings_lookup
                    ON profile_bindings (active, device_id, session_key);
                CREATE TABLE IF NOT EXISTS content_history (
                    profile_id INTEGER NOT NULL REFERENCES profiles(id) ON DELETE CASCADE,
                    content_kind TEXT NOT NULL,
                    content_id TEXT NOT NULL,
                    shown_at TEXT NOT NULL,
                    PRIMARY KEY (profile_id, content_kind, content_id)
                );
                """
            )
            version = int(connection.execute("PRAGMA user_version").fetchone()[0])
            if version < SCHEMA_VERSION:
                connection.execute(f"PRAGMA user_version={SCHEMA_VERSION}")

    # -- profiles/permissions ------------------------------------------------ #
    @staticmethod
    def _profile_row(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": int(row["id"]),
            "alias": str(row["alias"]),
            "stage_id": str(row["stage_id"] or ""),
            "enabled": bool(row["enabled"]),
            "revision": int(row["revision"]),
            "created_at": str(row["created_at"]),
            "updated_at": str(row["updated_at"]),
        }

    def create_profile(
        self, alias: object, stage_id: str = "", *, enabled: bool = True
    ) -> dict[str, Any]:
        clean = _clean_alias(alias)
        stage = _ALIAS_RE.sub("", str(stage_id or "")).strip()[:40]
        now = _now_iso()
        with self._write() as connection:
            cursor = connection.execute(
                "INSERT INTO profiles(alias, stage_id, enabled, revision, created_at, updated_at) "
                "VALUES (?, ?, ?, 1, ?, ?)",
                (clean, stage, 1 if enabled else 0, now, now),
            )
            row = connection.execute(
                "SELECT * FROM profiles WHERE id=?", (cursor.lastrowid,)
            ).fetchone()
        return {**self._profile_row(row), "permissions": {}}

    def get_profile(self, profile_id: int) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM profiles WHERE id=?", (int(profile_id),)
            ).fetchone()
        if row is None:
            return None
        return {**self._profile_row(row), "permissions": self.permissions(profile_id)}

    def list_profiles(self, *, now: str | datetime | None = None) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM profiles ORDER BY id ASC"
            ).fetchall()
        return [
            {
                **self._profile_row(row),
                "permissions": self.permissions(row["id"], now=now),
                "binding": self.active_binding(row["id"], now=now),
            }
            for row in rows
        ]

    def update_profile(
        self,
        profile_id: int,
        *,
        alias: object | None = None,
        stage_id: str | None = None,
        enabled: bool | None = None,
    ) -> dict[str, Any] | None:
        with self._write() as connection:
            row = connection.execute(
                "SELECT * FROM profiles WHERE id=?", (int(profile_id),)
            ).fetchone()
            if row is None:
                return None
            changes: list[str] = []
            values: list[Any] = []
            if alias is not None:
                changes.append("alias=?")
                values.append(_clean_alias(alias))
            if stage_id is not None:
                changes.append("stage_id=?")
                values.append(_ALIAS_RE.sub("", str(stage_id)).strip()[:40])
            if enabled is not None:
                changes.append("enabled=?")
                values.append(1 if enabled else 0)
            if not changes:
                return {**self._profile_row(row), "permissions": self.permissions(int(profile_id))}
            changes.append("revision=revision+1")
            changes.append("updated_at=?")
            values.extend([_now_iso(), int(profile_id)])
            connection.execute(
                f"UPDATE profiles SET {', '.join(changes)} WHERE id=?", values
            )
        return self.get_profile(int(profile_id))

    def delete_profile(self, profile_id: int) -> bool:
        """Delete all profile-owned rows atomically; no cache can recreate them."""
        with self._write() as connection:
            exists = connection.execute(
                "SELECT 1 FROM profiles WHERE id=?", (int(profile_id),)
            ).fetchone()
            if exists is None:
                return False
            owner = f"profile:{int(profile_id)}"
            connection.execute(
                "DELETE FROM operation_receipts WHERE owner_scope=?", (owner,)
            )
            connection.execute(
                "DELETE FROM profile_bindings WHERE profile_id=?", (int(profile_id),)
            )
            connection.execute(
                "DELETE FROM profiles WHERE id=?", (int(profile_id),)
            )
        return True

    def set_permission(
        self,
        profile_id: int,
        scope: str,
        *,
        enabled: bool = True,
        expires_at: str | datetime | None = None,
    ) -> bool:
        resolved = _scope(scope)
        expiry = _iso_expiry(expires_at) if expires_at is not None else None
        with self._write() as connection:
            exists = connection.execute(
                "SELECT 1 FROM profiles WHERE id=?", (int(profile_id),)
            ).fetchone()
            if exists is None:
                return False
            connection.execute(
                """
                INSERT INTO profile_permissions(profile_id, scope, enabled, updated_at, expires_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(profile_id, scope) DO UPDATE SET
                    enabled=excluded.enabled,
                    updated_at=excluded.updated_at,
                    expires_at=excluded.expires_at
                """,
                (int(profile_id), resolved, 1 if enabled else 0, _now_iso(), expiry),
            )
        return True

    def revoke_permission(self, profile_id: int, scope: str) -> bool:
        return self.set_permission(profile_id, scope, enabled=False)

    def permissions(
        self, profile_id: int, *, now: str | datetime | None = None
    ) -> dict[str, bool]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT scope, enabled, expires_at FROM profile_permissions WHERE profile_id=?",
                (int(profile_id),),
            ).fetchall()
        result: dict[str, bool] = {}
        for row in rows:
            result[str(row["scope"])] = bool(row["enabled"]) and not _expired(
                row["expires_at"], now
            )
        return result

    def has_permission(
        self,
        profile_id: int,
        scope: str,
        *,
        now: str | datetime | None = None,
    ) -> bool:
        try:
            resolved = _scope(scope)
        except ProfileStoreError:
            return False
        profile = self.get_profile(profile_id)
        if profile is None or not profile["enabled"]:
            return False
        with self._connect() as connection:
            row = connection.execute(
                "SELECT enabled, expires_at FROM profile_permissions "
                "WHERE profile_id=? AND scope=?",
                (int(profile_id), resolved),
            ).fetchone()
        return bool(
            row is not None
            and row["enabled"]
            and not _expired(row["expires_at"], now)
        )

    # -- preferences ---------------------------------------------------------
    def set_preference(
        self,
        profile_id: int,
        key: str,
        value: Any,
        *,
        expires_at: str | datetime | None = None,
    ) -> dict[str, Any]:
        name = str(key or "").strip()
        if not _KEY_RE.match(name):
            raise ProfileStoreError("偏好键格式不正确。")
        encoded = _journal(value)
        expiry = _iso_expiry(expires_at) if expires_at is not None else None
        with self._write() as connection:
            exists = connection.execute(
                "SELECT 1 FROM profiles WHERE id=?", (int(profile_id),)
            ).fetchone()
            if exists is None:
                raise ProfileStoreError("档案不存在。")
            connection.execute(
                """
                INSERT INTO profile_preferences(profile_id, key, value_json, updated_at, expires_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(profile_id, key) DO UPDATE SET
                    value_json=excluded.value_json,
                    updated_at=excluded.updated_at,
                    expires_at=excluded.expires_at
                """,
                (int(profile_id), name, encoded, _now_iso(), expiry),
            )
        return {
            "profile_id": int(profile_id),
            "key": name,
            "value": _loads(encoded, value),
            "expires_at": expiry,
        }

    def list_preferences(
        self, profile_id: int, *, now: str | datetime | None = None
    ) -> dict[str, Any]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT key, value_json, expires_at FROM profile_preferences "
                "WHERE profile_id=? ORDER BY key ASC",
                (int(profile_id),),
            ).fetchall()
        result: dict[str, Any] = {}
        for row in rows:
            if _expired(row["expires_at"], now):
                continue
            result[str(row["key"])] = _loads(row["value_json"], None)
        return result

    def delete_preference(self, profile_id: int, key: str) -> bool:
        with self._write() as connection:
            cursor = connection.execute(
                "DELETE FROM profile_preferences WHERE profile_id=? AND key=?",
                (int(profile_id), str(key)),
            )
            return bool(cursor.rowcount)

    def clear_preferences(self, profile_id: int) -> int:
        with self._write() as connection:
            cursor = connection.execute(
                "DELETE FROM profile_preferences WHERE profile_id=?",
                (int(profile_id),),
            )
            return int(cursor.rowcount or 0)

    # -- learning records ----------------------------------------------------
    def record_attempt(
        self,
        profile_id: int,
        activity_id: str,
        item_id: str,
        outcome: str,
        *,
        skill: str = "",
        hint_count: int = 0,
        attempt_no: int | None = None,
        created_at: str | datetime | None = None,
    ) -> dict[str, Any]:
        activity = str(activity_id or "").strip()[:96]
        item = str(item_id or "").strip()[:160]
        if not activity or not item:
            raise ProfileStoreError("学习记录缺少活动或题目编号。")
        normalized_outcome = str(outcome or "").strip().lower()
        if normalized_outcome not in _OUTCOMES:
            raise ProfileStoreError("学习结果代码不正确。")
        try:
            hints = max(0, min(100, int(hint_count or 0)))
        except (TypeError, ValueError):
            hints = 0
        with self._write() as connection:
            if connection.execute(
                "SELECT 1 FROM profiles WHERE id=?", (int(profile_id),)
            ).fetchone() is None:
                raise ProfileStoreError("档案不存在。")
            if attempt_no is None:
                row = connection.execute(
                    "SELECT COALESCE(MAX(attempt_no), 0) AS n FROM practice_attempts "
                    "WHERE profile_id=? AND activity_id=? AND item_id=?",
                    (int(profile_id), activity, item),
                ).fetchone()
                number = int(row["n"] or 0) + 1
            else:
                number = max(1, int(attempt_no))
            stamp = _iso_now(created_at)
            try:
                cursor = connection.execute(
                    """
                    INSERT INTO practice_attempts(
                        profile_id, activity_id, item_id, attempt_no,
                        skill, outcome, hint_count, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        int(profile_id),
                        activity,
                        item,
                        number,
                        str(skill or "")[:40],
                        normalized_outcome,
                        hints,
                        stamp,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise ProfileStoreError("学习记录已存在，不能重复写入。") from exc
            attempt_id = int(cursor.lastrowid)
        return {
            "id": attempt_id,
            "profile_id": int(profile_id),
            "activity_id": activity,
            "item_id": item,
            "attempt_no": number,
            "skill": str(skill or "")[:40],
            "outcome": normalized_outcome,
            "hint_count": hints,
            "created_at": stamp,
        }

    def list_attempts(
        self, profile_id: int, *, limit: int = 500
    ) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM practice_attempts WHERE profile_id=? "
                "ORDER BY created_at DESC, id DESC LIMIT ?",
                (int(profile_id), max(1, min(int(limit), 500))),
            ).fetchall()
        return [
            {
                "id": int(row["id"]),
                "profile_id": int(row["profile_id"]),
                "activity_id": str(row["activity_id"]),
                "item_id": str(row["item_id"]),
                "attempt_no": int(row["attempt_no"]),
                "skill": str(row["skill"] or ""),
                "outcome": str(row["outcome"]),
                "hint_count": int(row["hint_count"] or 0),
                "created_at": str(row["created_at"]),
            }
            for row in rows
        ]

    def clear_attempts(self, profile_id: int) -> int:
        with self._write() as connection:
            cursor = connection.execute(
                "DELETE FROM practice_attempts WHERE profile_id=?", (int(profile_id),)
            )
            return int(cursor.rowcount or 0)

    # -- story/activity saves ------------------------------------------------
    def save_activity(
        self,
        profile_id: int,
        activity_id: str,
        kind: str,
        state: dict[str, Any],
        *,
        schema_version: int = 1,
        expected_revision: int | None = None,
    ) -> dict[str, Any]:
        activity = str(activity_id or "").strip()[:96]
        clean_kind = str(kind or "").strip().lower()[:32]
        if not activity or not clean_kind:
            raise ProfileStoreError("存档缺少活动或类型。")
        if not isinstance(state, dict):
            raise ProfileStoreError("存档内容必须是对象。")
        encoded = _journal(state)
        with self._write() as connection:
            row = connection.execute(
                "SELECT revision FROM activity_saves WHERE profile_id=? AND activity_id=?",
                (int(profile_id), activity),
            ).fetchone()
            if expected_revision is not None and row is not None:
                if int(expected_revision) != int(row["revision"]):
                    raise ProfileStoreConflict("故事存档已经变化，请先重新读取。")
            elif expected_revision is not None and row is None and int(expected_revision) != 0:
                raise ProfileStoreConflict("故事存档已不存在，请重新选择。")
            revision = int(row["revision"]) + 1 if row is not None else 1
            now = _now_iso()
            connection.execute(
                """
                INSERT INTO activity_saves(
                    profile_id, activity_id, kind, schema_version,
                    state_json, revision, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(profile_id, activity_id) DO UPDATE SET
                    kind=excluded.kind,
                    schema_version=excluded.schema_version,
                    state_json=excluded.state_json,
                    revision=excluded.revision,
                    updated_at=excluded.updated_at
                """,
                (
                    int(profile_id),
                    activity,
                    clean_kind,
                    max(1, int(schema_version)),
                    encoded,
                    revision,
                    now,
                ),
            )
        return {
            "profile_id": int(profile_id),
            "activity_id": activity,
            "kind": clean_kind,
            "schema_version": max(1, int(schema_version)),
            "revision": revision,
            "updated_at": now,
        }

    def get_activity(
        self, profile_id: int, activity_id: str, *, include_state: bool = True
    ) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM activity_saves WHERE profile_id=? AND activity_id=?",
                (int(profile_id), str(activity_id)),
            ).fetchone()
        if row is None:
            return None
        result = {
            "profile_id": int(row["profile_id"]),
            "activity_id": str(row["activity_id"]),
            "kind": str(row["kind"]),
            "schema_version": int(row["schema_version"]),
            "revision": int(row["revision"]),
            "updated_at": str(row["updated_at"]),
        }
        if include_state:
            loaded = _loads(row["state_json"], {})
            result["state"] = loaded if isinstance(loaded, dict) else {}
        return result

    def list_activities(
        self, profile_id: int, *, kind: str | None = None
    ) -> list[dict[str, Any]]:
        with self._connect() as connection:
            if kind:
                rows = connection.execute(
                    "SELECT * FROM activity_saves WHERE profile_id=? AND kind=? "
                    "ORDER BY updated_at DESC",
                    (int(profile_id), str(kind)),
                ).fetchall()
            else:
                rows = connection.execute(
                    "SELECT * FROM activity_saves WHERE profile_id=? "
                    "ORDER BY updated_at DESC",
                    (int(profile_id),),
                ).fetchall()
        result: list[dict[str, Any]] = []
        for row in rows:
            state = _loads(row["state_json"], {})
            result.append(
                {
                    "profile_id": int(row["profile_id"]),
                    "activity_id": str(row["activity_id"]),
                    "kind": str(row["kind"]),
                    "schema_version": int(row["schema_version"]),
                    "revision": int(row["revision"]),
                    "updated_at": str(row["updated_at"]),
                    "state": state if isinstance(state, dict) else {},
                }
            )
        return result

    def delete_activity(self, profile_id: int, activity_id: str) -> bool:
        with self._write() as connection:
            cursor = connection.execute(
                "DELETE FROM activity_saves WHERE profile_id=? AND activity_id=?",
                (int(profile_id), str(activity_id)),
            )
            return bool(cursor.rowcount)

    def clear_activities(self, profile_id: int, *, kind: str | None = None) -> int:
        with self._write() as connection:
            if kind:
                cursor = connection.execute(
                    "DELETE FROM activity_saves WHERE profile_id=? AND kind=?",
                    (int(profile_id), str(kind)),
                )
            else:
                cursor = connection.execute(
                    "DELETE FROM activity_saves WHERE profile_id=?", (int(profile_id),)
                )
            return int(cursor.rowcount or 0)

    # -- schedule / daily life ----------------------------------------------
    @staticmethod
    def _schedule_row(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": int(row["id"]),
            "profile_id": int(row["profile_id"]),
            "kind": str(row["kind"]),
            "summary": str(row["summary"]),
            "local_date": str(row["local_date"] or ""),
            "local_time": str(row["local_time"] or ""),
            "timezone": str(row["timezone"] or ""),
            "repeat_rule": str(row["repeat_rule"] or ""),
            "status": str(row["status"] or "active"),
            "revision": int(row["revision"]),
            "metadata": _loads(row["metadata_json"], {}),
            "created_at": str(row["created_at"]),
            "updated_at": str(row["updated_at"]),
        }

    def add_schedule_item(
        self,
        profile_id: int,
        kind: str,
        summary: object,
        *,
        local_date: str = "",
        local_time: str = "",
        timezone: str = "",
        repeat_rule: str = "",
        status: str = "active",
        metadata: dict[str, Any] | None = None,
        operation_id: str = "",
        operation_type: str = "schedule_create",
    ) -> dict[str, Any]:
        item_kind = str(kind or "todo").strip().lower()
        if item_kind not in _ITEM_KINDS:
            raise ProfileStoreError("日程类型不正确。")
        text = _ALIAS_RE.sub("", str(summary or "")).strip()
        if not text:
            raise ProfileStoreError("日程内容不能为空。")
        if len(text) > 200:
            raise ProfileStoreError("日程内容不能超过 200 个字。")
        date_text = str(local_date or "").strip()
        if date_text and not _DATE_RE.match(date_text):
            raise ProfileStoreError("日期格式应为 YYYY-MM-DD。")
        if date_text:
            try:
                datetime.strptime(date_text, "%Y-%m-%d")
            except ValueError as exc:
                raise ProfileStoreError("日期不是有效的自然日。") from exc
        time_text = str(local_time or "").strip()
        if time_text and not _TIME_RE.match(time_text):
            raise ProfileStoreError("时间格式应为 HH:MM。")
        tz_text = str(timezone or "").strip()[:64]
        repeat_text = str(repeat_rule or "").strip()[:64]
        meta = metadata if isinstance(metadata, dict) else {}
        encoded = _journal(meta)
        clean_status = str(status or "active").strip().lower()
        if clean_status not in {"active", "done", "cancelled"}:
            raise ProfileStoreError("日程状态不正确。")
        owner = f"profile:{int(profile_id)}"
        with self._write() as connection:
            if connection.execute(
                "SELECT 1 FROM profiles WHERE id=?", (int(profile_id),)
            ).fetchone() is None:
                raise ProfileStoreError("档案不存在。")
            if operation_id:
                receipt = connection.execute(
                    "SELECT object_id FROM operation_receipts "
                    "WHERE owner_scope=? AND operation_id=?",
                    (owner, str(operation_id)[:96]),
                ).fetchone()
                if receipt is not None and receipt["object_id"] is not None:
                    existing = connection.execute(
                        "SELECT * FROM schedule_items WHERE id=? AND profile_id=?",
                        (int(receipt["object_id"]), int(profile_id)),
                    ).fetchone()
                    if existing is not None:
                        return {
                            "ok": True,
                            "duplicate": True,
                            "item": self._schedule_row(existing),
                        }
            now = _now_iso()
            cursor = connection.execute(
                """
                INSERT INTO schedule_items(
                    profile_id, kind, summary, local_date, local_time, timezone,
                    repeat_rule, status, revision, metadata_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?)
                """,
                (
                    int(profile_id),
                    item_kind,
                    text,
                    date_text,
                    time_text,
                    tz_text,
                    repeat_text,
                    clean_status,
                    encoded,
                    now,
                    now,
                ),
            )
            object_id = int(cursor.lastrowid)
            if operation_id:
                connection.execute(
                    """
                    INSERT INTO operation_receipts(
                        owner_scope, operation_id, type, result_code, object_id, created_at
                    ) VALUES (?, ?, ?, 'created', ?, ?)
                    """,
                    (
                        owner,
                        str(operation_id)[:96],
                        str(operation_type or "schedule_create")[:48],
                        object_id,
                        now,
                    ),
                )
            row = connection.execute(
                "SELECT * FROM schedule_items WHERE id=?", (object_id,)
            ).fetchone()
        return {"ok": True, "duplicate": False, "item": self._schedule_row(row)}

    def add_schedule_items(
        self,
        profile_id: int,
        items: list[dict[str, Any]],
        *,
        operation_id_prefix: str = "",
    ) -> list[dict[str, Any]]:
        """Persist a small batch item-by-item; return one real result per item."""
        results: list[dict[str, Any]] = []
        for index, item in enumerate(items[:20]):
            op_id = (
                f"{operation_id_prefix}:{index}"
                if operation_id_prefix
                else str(item.get("operation_id") or "")
            )
            try:
                outcome = self.add_schedule_item(
                    profile_id,
                    str(item.get("kind") or "todo"),
                    item.get("summary"),
                    local_date=str(item.get("local_date") or ""),
                    local_time=str(item.get("local_time") or ""),
                    timezone=str(item.get("timezone") or ""),
                    repeat_rule=str(item.get("repeat_rule") or ""),
                    metadata=item.get("metadata") if isinstance(item.get("metadata"), dict) else None,
                    operation_id=op_id,
                    operation_type=str(item.get("operation_type") or "schedule_create"),
                )
                results.append(
                    {
                        "ok": True,
                        "index": index,
                        "duplicate": bool(outcome.get("duplicate")),
                        "item": outcome.get("item"),
                        "error": "",
                    }
                )
            except Exception as exc:  # one storage failure must not erase other items
                results.append(
                    {
                        "ok": False,
                        "index": index,
                        "duplicate": False,
                        "item": None,
                        "error": "该条没有保存成功，请稍后再试。",
                        "error_code": type(exc).__name__,
                    }
                )
        return results

    def get_schedule_item(self, profile_id: int, item_id: int) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM schedule_items WHERE id=? AND profile_id=?",
                (int(item_id), int(profile_id)),
            ).fetchone()
        return self._schedule_row(row) if row is not None else None

    def list_schedule_items(
        self,
        profile_id: int,
        *,
        kind: str | None = None,
        status: str | None = "active",
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        clauses = ["profile_id=?"]
        args: list[Any] = [int(profile_id)]
        if kind:
            clauses.append("kind=?")
            args.append(str(kind))
        if status:
            clauses.append("status=?")
            args.append(str(status))
        args.append(max(1, min(int(limit), 200)))
        with self._connect() as connection:
            rows = connection.execute(
                f"SELECT * FROM schedule_items WHERE {' AND '.join(clauses)} "
                "ORDER BY "
                "CASE WHEN local_date='' THEN '9999-12-31' ELSE local_date END ASC, "
                "local_time ASC, id ASC LIMIT ?",
                args,
            ).fetchall()
        return [self._schedule_row(row) for row in rows]

    def update_schedule_item(
        self,
        profile_id: int,
        item_id: int,
        *,
        summary: object | None = None,
        local_date: str | None = None,
        local_time: str | None = None,
        repeat_rule: str | None = None,
        status: str | None = None,
        metadata: dict[str, Any] | None = None,
        expected_revision: int | None = None,
        operation_id: str = "",
    ) -> dict[str, Any] | None:
        current = self.get_schedule_item(profile_id, item_id)
        if current is None:
            return None
        if expected_revision is not None and int(expected_revision) != int(current["revision"]):
            raise ProfileStoreConflict("该条记录已被修改，请先重新读取。")
        changes: list[str] = []
        values: list[Any] = []
        if summary is not None:
            text = _ALIAS_RE.sub("", str(summary)).strip()
            if not text or len(text) > 200:
                raise ProfileStoreError("日程内容长度不正确。")
            changes.append("summary=?")
            values.append(text)
        if local_date is not None:
            if local_date and not _DATE_RE.match(local_date):
                raise ProfileStoreError("日期格式应为 YYYY-MM-DD。")
            changes.append("local_date=?")
            values.append(local_date)
        if local_time is not None:
            if local_time and not _TIME_RE.match(local_time):
                raise ProfileStoreError("时间格式应为 HH:MM。")
            changes.append("local_time=?")
            values.append(local_time)
        if repeat_rule is not None:
            changes.append("repeat_rule=?")
            values.append(str(repeat_rule)[:64])
        if status is not None:
            clean = str(status).lower()
            if clean not in {"active", "done", "cancelled"}:
                raise ProfileStoreError("日程状态不正确。")
            changes.append("status=?")
            values.append(clean)
        if metadata is not None:
            changes.append("metadata_json=?")
            values.append(_journal(metadata))
        if not changes:
            return current
        changes.extend(["revision=revision+1", "updated_at=?"])
        values.append(_now_iso())
        values.extend([int(item_id), int(profile_id)])
        with self._write() as connection:
            cursor = connection.execute(
                f"UPDATE schedule_items SET {', '.join(changes)} "
                "WHERE id=? AND profile_id=?",
                values,
            )
            if operation_id:
                owner = f"profile:{int(profile_id)}"
                connection.execute(
                    """
                    INSERT OR IGNORE INTO operation_receipts(
                        owner_scope, operation_id, type, result_code, object_id, created_at
                    ) VALUES (?, ?, 'schedule_update', 'updated', ?, ?)
                    """,
                    (owner, str(operation_id)[:96], int(item_id), _now_iso()),
                )
            if not cursor.rowcount:
                return None
        return self.get_schedule_item(profile_id, item_id)

    def cancel_schedule_item(self, profile_id: int, item_id: int) -> bool:
        try:
            return bool(
                self.update_schedule_item(profile_id, item_id, status="cancelled")
            )
        except Exception:
            return False

    def clear_schedule(self, profile_id: int) -> int:
        with self._write() as connection:
            cursor = connection.execute(
                "DELETE FROM schedule_items WHERE profile_id=?", (int(profile_id),)
            )
            return int(cursor.rowcount or 0)

    # -- recent content IDs (optional profile-level dedupe) ------------------
    def record_content_seen(
        self,
        profile_id: int,
        content_kind: str,
        content_id: str,
        *,
        seen_at: str | datetime | None = None,
    ) -> bool:
        kind = str(content_kind or "").strip()[:40]
        rid = str(content_id or "").strip()[:120]
        if not kind or not rid:
            raise ProfileStoreError("内容去重记录缺少类型或编号。")
        with self._write() as connection:
            if connection.execute(
                "SELECT 1 FROM profiles WHERE id=?", (int(profile_id),)
            ).fetchone() is None:
                return False
            connection.execute(
                """
                INSERT INTO content_history(profile_id, content_kind, content_id, shown_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(profile_id, content_kind, content_id) DO UPDATE SET
                    shown_at=excluded.shown_at
                """,
                (int(profile_id), kind, rid, _iso_now(seen_at)),
            )
        return True

    def recent_content_ids(
        self, profile_id: int, content_kind: str, *, limit: int = 20
    ) -> list[str]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT content_id FROM content_history "
                "WHERE profile_id=? AND content_kind=? "
                "ORDER BY shown_at DESC LIMIT ?",
                (int(profile_id), str(content_kind), max(1, min(int(limit), 100))),
            ).fetchall()
        return [str(row["content_id"]) for row in rows]

    def clear_content_history(
        self, profile_id: int, *, content_kind: str | None = None
    ) -> int:
        with self._write() as connection:
            if content_kind:
                cursor = connection.execute(
                    "DELETE FROM content_history WHERE profile_id=? AND content_kind=?",
                    (int(profile_id), str(content_kind)),
                )
            else:
                cursor = connection.execute(
                    "DELETE FROM content_history WHERE profile_id=?",
                    (int(profile_id),),
                )
            return int(cursor.rowcount or 0)

    def get_receipt(self, profile_id: int, operation_id: str) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM operation_receipts WHERE owner_scope=? AND operation_id=?",
                (f"profile:{int(profile_id)}", str(operation_id)),
            ).fetchone()
        if row is None:
            return None
        return {
            "owner_scope": str(row["owner_scope"]),
            "operation_id": str(row["operation_id"]),
            "type": str(row["type"]),
            "result_code": str(row["result_code"]),
            "object_id": int(row["object_id"]) if row["object_id"] is not None else None,
            "created_at": str(row["created_at"]),
        }

    # -- short-lived bindings ------------------------------------------------
    def activate_binding(
        self,
        profile_id: int,
        *,
        device_id: str = "",
        session_key: str = "",
        ttl_s: float = 7200.0,
        created_by: str = "",
        now: str | datetime | None = None,
    ) -> dict[str, Any]:
        device = str(device_id or "").strip()[:120]
        session = str(session_key or "").strip()[:96]
        if not device and not session:
            raise ProfileStoreError("绑定需要设备或当前会话标识。")
        ttl = max(0.05, min(float(ttl_s), 24 * 3600.0))
        now_dt = _normalize_now(now)
        expires = (now_dt + timedelta(seconds=ttl)).isoformat(timespec="milliseconds")
        with self._write() as connection:
            profile = connection.execute(
                "SELECT * FROM profiles WHERE id=?", (int(profile_id),)
            ).fetchone()
            if profile is None or not bool(profile["enabled"]):
                raise ProfileStoreError("档案不存在或已停用，不能绑定。")
            # One active identity per current session/device; rebinding
            # deactivates the previous profile so it cannot leak on next turn.
            if session:
                connection.execute(
                    "UPDATE profile_bindings SET active=0 "
                    "WHERE active=1 AND session_key=?",
                    (session,),
                )
            if device:
                connection.execute(
                    "UPDATE profile_bindings SET active=0 WHERE active=1 AND device_id=?",
                    (device,),
                )
            cursor = connection.execute(
                """
                INSERT INTO profile_bindings(
                    profile_id, device_id, session_key, expires_at,
                    active, created_at, created_by
                ) VALUES (?, ?, ?, ?, 1, ?, ?)
                """,
                (
                    int(profile_id),
                    device,
                    session,
                    expires,
                    now_dt.isoformat(timespec="seconds"),
                    str(created_by or "")[:80],
                ),
            )
            row = connection.execute(
                "SELECT b.*, p.alias, p.enabled FROM profile_bindings b "
                "JOIN profiles p ON p.id=b.profile_id WHERE b.id=?",
                (cursor.lastrowid,),
            ).fetchone()
        return {
            "id": int(row["id"]),
            "profile_id": int(row["profile_id"]),
            "alias": str(row["alias"]),
            "device_id": str(row["device_id"]),
            "session_key": str(row["session_key"]),
            "expires_at": str(row["expires_at"]),
            "active": True,
            "created_by": str(row["created_by"]),
            "created_at": str(row["created_at"]),
        }

    def resolve_binding(
        self,
        device_id: str = "",
        session_key: str = "",
        *,
        now: str | datetime | None = None,
    ) -> dict[str, Any] | None:
        """Resolve the newest active, unexpired, enabled profile binding."""
        device = str(device_id or "").strip()[:120]
        session = str(session_key or "").strip()[:96]
        if not device and not session:
            return None
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT b.*, p.alias, p.stage_id, p.enabled, p.revision
                FROM profile_bindings b JOIN profiles p ON p.id=b.profile_id
                WHERE b.active=1 AND p.enabled=1
                  AND ((b.session_key<>'' AND b.session_key=?)
                       OR (b.session_key='' AND b.device_id=?))
                ORDER BY CASE WHEN b.session_key<>'' THEN 0 ELSE 1 END,
                         b.id DESC
                """,
                (session, device),
            ).fetchall()
        for row in rows:
            if _expired(row["expires_at"], now):
                continue
            return {
                "binding_id": int(row["id"]),
                "id": int(row["profile_id"]),
                "profile_id": int(row["profile_id"]),
                "alias": str(row["alias"]),
                "stage_id": str(row["stage_id"] or ""),
                "device_id": str(row["device_id"] or ""),
                "session_key": str(row["session_key"] or ""),
                "expires_at": str(row["expires_at"]),
                "created_by": str(row["created_by"] or ""),
            }
        return None

    def list_bindings(
        self, *, profile_id: int | None = None, include_inactive: bool = False
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        args: list[Any] = []
        if profile_id is not None:
            clauses.append("b.profile_id=?")
            args.append(int(profile_id))
        if not include_inactive:
            clauses.append("b.active=1")
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT b.*, p.alias FROM profile_bindings b "
                "JOIN profiles p ON p.id=b.profile_id" + where +
                " ORDER BY b.id DESC",
                args,
            ).fetchall()
        return [
            {
                "id": int(row["id"]),
                "profile_id": int(row["profile_id"]),
                "alias": str(row["alias"]),
                "device_id": str(row["device_id"]),
                "session_key": str(row["session_key"]),
                "expires_at": str(row["expires_at"]),
                "active": bool(row["active"]),
                "created_by": str(row["created_by"]),
                "created_at": str(row["created_at"]),
            }
            for row in rows
        ]

    def active_binding(
        self, profile_id: int, *, now: str | datetime | None = None
    ) -> dict[str, Any] | None:
        for item in self.list_bindings(profile_id=profile_id, include_inactive=False):
            if not _expired(item["expires_at"], now):
                return item
        return None

    def revoke_bindings(
        self,
        *,
        profile_id: int | None = None,
        device_id: str = "",
        session_key: str = "",
        binding_id: int | None = None,
    ) -> int:
        clauses: list[str] = []
        args: list[Any] = []
        if binding_id is not None:
            clauses.append("id=?")
            args.append(int(binding_id))
        if profile_id is not None:
            clauses.append("profile_id=?")
            args.append(int(profile_id))
        if device_id:
            clauses.append("device_id=?")
            args.append(str(device_id))
        if session_key:
            clauses.append("session_key=?")
            args.append(str(session_key))
        if not clauses:
            return 0
        with self._write() as connection:
            cursor = connection.execute(
                f"UPDATE profile_bindings SET active=0 WHERE active=1 AND {' AND '.join(clauses)}",
                args,
            )
            return int(cursor.rowcount or 0)

    def clear_profile_data(
        self, profile_id: int, *, scopes: tuple[str, ...] | list[str] | None = None
    ) -> dict[str, int]:
        """Clear selected profile data scopes (no-op for unlisted scopes)."""
        selected = (
            {_scope(item) for item in scopes}
            if scopes
            else set(PROFILE_SCOPES)
        )
        removed: dict[str, int] = {}
        with self._write() as connection:
            if "preferences" in selected:
                removed["preferences"] = int(
                    connection.execute(
                        "DELETE FROM profile_preferences WHERE profile_id=?",
                        (int(profile_id),),
                    ).rowcount or 0
                )
            if "learning" in selected:
                removed["learning"] = int(
                    connection.execute(
                        "DELETE FROM practice_attempts WHERE profile_id=?",
                        (int(profile_id),),
                    ).rowcount or 0
                )
            if "story" in selected:
                removed["story"] = int(
                    connection.execute(
                        "DELETE FROM activity_saves WHERE profile_id=?",
                        (int(profile_id),),
                    ).rowcount or 0
                )
            if "schedule" in selected:
                removed["schedule"] = int(
                    connection.execute(
                        "DELETE FROM schedule_items WHERE profile_id=?",
                        (int(profile_id),),
                    ).rowcount or 0
                )
                try:
                    removed["content_history"] = int(
                        connection.execute(
                            "DELETE FROM content_history WHERE profile_id=?",
                            (int(profile_id),),
                        ).rowcount
                        or 0
                    )
                except sqlite3.Error:
                    pass
                connection.execute(
                    "DELETE FROM operation_receipts WHERE owner_scope=?",
                    (f"profile:{int(profile_id)}",),
                )
        return removed

    def schema_version(self) -> int:
        with self._connect() as connection:
            return int(connection.execute("PRAGMA user_version").fetchone()[0])

    def purge_expired(
        self,
        *,
        now: str | datetime | None = None,
        retention_days: int = 0,
    ) -> dict[str, int]:
        """Remove expired bindings/grants and optionally records past retention.

        Retention is measured from each row's last update/creation time.  A
        zero/negative ``retention_days`` keeps records until an administrator
        deletes them.  The operation is one short transaction.
        """
        current = _normalize_now(now)
        now_iso = current.isoformat(timespec="seconds")
        cutoff = ""
        try:
            days = int(retention_days or 0)
        except (TypeError, ValueError):
            days = 0
        if days > 0:
            cutoff = (
                current - timedelta(days=min(days, 36500))
            ).isoformat(timespec="seconds")
        counts: dict[str, int] = {}
        with self._write() as connection:
            counts["bindings_expired"] = int(
                connection.execute(
                    "DELETE FROM profile_bindings "
                    "WHERE expires_at <= ? OR active=0",
                    (now_iso,),
                ).rowcount
                or 0
            )
            counts["permissions_expired"] = int(
                connection.execute(
                    "DELETE FROM profile_permissions "
                    "WHERE expires_at IS NOT NULL AND expires_at <= ?",
                    (now_iso,),
                ).rowcount
                or 0
            )
            counts["preferences_expired"] = int(
                connection.execute(
                    "DELETE FROM profile_preferences "
                    "WHERE expires_at IS NOT NULL AND expires_at <= ?",
                    (now_iso,),
                ).rowcount
                or 0
            )
            if cutoff:
                for table, column, key in (
                    ("profile_preferences", "updated_at", "preferences_retention"),
                    ("practice_attempts", "created_at", "attempts_retention"),
                    ("activity_saves", "updated_at", "saves_retention"),
                    ("schedule_items", "updated_at", "schedule_retention"),
                    ("operation_receipts", "created_at", "receipts_retention"),
                    ("content_history", "shown_at", "content_history_retention"),
                ):
                    counts[key] = int(
                        connection.execute(
                            f"DELETE FROM {table} WHERE {column} < ?", (cutoff,)
                        ).rowcount
                        or 0
                    )
        return counts

    def export_profile(self, profile_id: int) -> dict[str, Any] | None:
        """Export one profile's owned rows as JSON-ready data (no credentials)."""
        profile = self.get_profile(profile_id)
        if profile is None:
            return None
        permissions = self.permissions(profile_id)
        with self._connect() as connection:
            permission_rows = connection.execute(
                "SELECT scope, enabled, updated_at, expires_at "
                "FROM profile_permissions WHERE profile_id=? ORDER BY scope",
                (int(profile_id),),
            ).fetchall()
            preference_rows = connection.execute(
                "SELECT key, value_json, updated_at, expires_at "
                "FROM profile_preferences WHERE profile_id=? ORDER BY key",
                (int(profile_id),),
            ).fetchall()
        return {
            "export_version": 1,
            "exported_at": _now_iso(),
            "profile": {
                "id": profile["id"],
                "alias": profile["alias"],
                "stage_id": profile["stage_id"],
                "enabled": profile["enabled"],
                "revision": profile["revision"],
                "created_at": profile["created_at"],
                "updated_at": profile["updated_at"],
            },
            "permissions": [
                {
                    "scope": str(row["scope"]),
                    "enabled": bool(row["enabled"]),
                    "updated_at": str(row["updated_at"]),
                    "expires_at": row["expires_at"],
                }
                for row in permission_rows
            ],
            "effective_permissions": permissions,
            "preferences": [
                {
                    "key": str(row["key"]),
                    "value": _loads(row["value_json"], None),
                    "updated_at": str(row["updated_at"]),
                    "expires_at": row["expires_at"],
                }
                for row in preference_rows
            ],
            "learning": {
                "attempts": self.list_attempts(profile_id, limit=500),
            },
            "stories": self.list_activities(profile_id, kind="story"),
            "schedule": self.list_schedule_items(profile_id, status=None, limit=200),
            "excluded": "原始录音、密码、凭据、完整对话日志不在档案数据中。",
        }

    def ping(self) -> bool:
        try:
            with self._connect() as connection:
                connection.execute("SELECT 1").fetchone()
            return True
        except sqlite3.Error:
            return False


__all__ = [
    "PROFILE_SCOPES",
    "ProfileStore",
    "ProfileStoreConflict",
    "ProfileStoreError",
    "SCHEMA_VERSION",
]
