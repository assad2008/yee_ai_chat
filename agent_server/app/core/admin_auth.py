"""Admin accounts, cookie sessions, login throttling and audit log.

The admin UI uses a username/password login instead of the old single
``ADMIN_TOKEN``.  Accounts live in ``data/admin.db``; passwords are hashed with
scrypt from the standard library so no extra dependency is required.

The legacy ``ADMIN_TOKEN`` is still accepted by the API dependencies for
scripts that have not migrated yet, but the browser never sends it.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import re
import secrets
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

logger = logging.getLogger(__name__)

ADMIN_COOKIE_NAME = "bk_admin_session"
ROLES = ("superadmin", "operator", "viewer")
ROLE_LABELS = {
    "superadmin": "超级管理员",
    "operator": "运营",
    "viewer": "只读",
}

_SCRYPT_N = 16384
_SCRYPT_R = 8
_SCRYPT_P = 1
_SCRYPT_DKLEN = 32
_PASSWORD_MIN = 8
_PASSWORD_MAX = 128
_USERNAME_RE = re.compile(r"^[\w.-]{2,32}$", re.UNICODE)
_DUMMY_HASH = ""  # created lazily to keep import time low


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _unb64(text: str) -> bytes:
    return base64.b64decode(text.encode("ascii"))


def _now_ts() -> int:
    return int(time.time())


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class AdminAuthError(ValueError):
    """A user-facing account validation error."""


def _check_username(username: str) -> str:
    username = str(username or "").strip()
    if not _USERNAME_RE.match(username):
        raise AdminAuthError("用户名需为 2-32 位字母、数字、下划线、点或短横线")
    return username


def _check_password(password: str) -> str:
    password = str(password or "")
    if len(password) < _PASSWORD_MIN:
        raise AdminAuthError(f"密码至少 {_PASSWORD_MIN} 位")
    if len(password) > _PASSWORD_MAX:
        raise AdminAuthError(f"密码不能超过 {_PASSWORD_MAX} 位")
    return password


def hash_password(password: str) -> str:
    """Hash a password as ``scrypt$n$r$p$salt$hash``."""
    password = _check_password(password)
    salt = secrets.token_bytes(16)
    derived = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=_SCRYPT_N,
        r=_SCRYPT_R,
        p=_SCRYPT_P,
        dklen=_SCRYPT_DKLEN,
    )
    return f"scrypt${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}${_b64(salt)}${_b64(derived)}"


def verify_password(password: str, encoded: str) -> bool:
    try:
        algorithm, n, r, p, salt, expected = str(encoded).split("$")
        if algorithm != "scrypt":
            return False
        derived = hashlib.scrypt(
            str(password).encode("utf-8"),
            salt=_unb64(salt),
            n=int(n),
            r=int(r),
            p=int(p),
            dklen=len(_unb64(expected)),
        )
        return hmac.compare_digest(derived, _unb64(expected))
    except (ValueError, TypeError):
        return False


def _dummy_hash() -> str:
    global _DUMMY_HASH
    if not _DUMMY_HASH:
        _DUMMY_HASH = hash_password(secrets.token_urlsafe(16))
    return _DUMMY_HASH


def _public_user(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": int(row["id"]),
        "username": str(row["username"]),
        "role": str(row["role"]),
        "display_name": str(row["display_name"] or ""),
        "disabled": bool(row["disabled"]),
        "must_change_password": bool(row["must_change_password"]),
        "created_at": str(row["created_at"]),
        "updated_at": str(row["updated_at"]),
        "last_login_at": str(row["last_login_at"] or ""),
    }


class AdminStore:
    """SQLite-backed accounts, sessions, login throttling and audit entries."""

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

    # ------------------------------------------------------------------
    # Schema
    # ------------------------------------------------------------------
    def init(self) -> None:
        with self._connect() as connection:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS users (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    username TEXT NOT NULL UNIQUE COLLATE NOCASE,
                    password_hash TEXT NOT NULL,
                    role TEXT NOT NULL DEFAULT 'superadmin',
                    display_name TEXT,
                    disabled INTEGER NOT NULL DEFAULT 0,
                    must_change_password INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    last_login_at TEXT
                );
                CREATE TABLE IF NOT EXISTS admin_sessions (
                    token_hash TEXT PRIMARY KEY,
                    user_id INTEGER NOT NULL,
                    created_at INTEGER NOT NULL,
                    last_seen_at INTEGER NOT NULL,
                    expires_at INTEGER NOT NULL,
                    idle_s INTEGER NOT NULL,
                    ip TEXT,
                    user_agent TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_admin_sessions_user
                    ON admin_sessions(user_id);
                CREATE TABLE IF NOT EXISTS login_attempts (
                    key TEXT PRIMARY KEY,
                    failures INTEGER NOT NULL DEFAULT 0,
                    locked_until INTEGER NOT NULL DEFAULT 0,
                    updated_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS audit_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    at TEXT NOT NULL,
                    username TEXT,
                    role TEXT,
                    action TEXT NOT NULL,
                    target TEXT,
                    detail TEXT,
                    ip TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_audit_at ON audit_log(at);
                """
            )
        self.cleanup()

    def cleanup(self) -> None:
        """Remove expired sessions and old login-attempt rows."""
        now = _now_ts()
        with self._connect() as connection:
            connection.execute(
                "DELETE FROM admin_sessions "
                "WHERE expires_at <= ? OR last_seen_at + idle_s <= ?",
                (now, now),
            )
            connection.execute(
                "DELETE FROM login_attempts WHERE updated_at < ?",
                (now - 7 * 24 * 3600,),
            )

    # ------------------------------------------------------------------
    # Users
    # ------------------------------------------------------------------
    def has_users(self) -> bool:
        with self._connect() as connection:
            row = connection.execute("SELECT 1 FROM users LIMIT 1").fetchone()
        return row is not None

    def user_count(self) -> int:
        with self._connect() as connection:
            row = connection.execute("SELECT COUNT(*) AS n FROM users").fetchone()
        return int(row["n"]) if row else 0

    def create_user(
        self,
        username: str,
        password: str,
        *,
        role: str = "superadmin",
        display_name: str | None = None,
        must_change_password: bool = False,
    ) -> dict[str, Any]:
        username = _check_username(username)
        password = _check_password(password)
        role = str(role or "superadmin")
        if role not in ROLES:
            raise AdminAuthError(f"未知角色：{role}")
        display_name = str(display_name or username).strip()[:40] or username
        now = _now_iso()
        try:
            with self._connect() as connection:
                cursor = connection.execute(
                    """
                    INSERT INTO users
                        (username, password_hash, role, display_name,
                         disabled, must_change_password, created_at, updated_at)
                    VALUES (?, ?, ?, ?, 0, ?, ?, ?)
                    """,
                    (
                        username,
                        hash_password(password),
                        role,
                        display_name,
                        1 if must_change_password else 0,
                        now,
                        now,
                    ),
                )
                row = connection.execute(
                    "SELECT * FROM users WHERE id = ?", (cursor.lastrowid,)
                ).fetchone()
        except sqlite3.IntegrityError as exc:
            raise AdminAuthError("用户名已存在") from exc
        logger.info("admin user created: %s (%s)", username, role)
        return _public_user(row)

    def bootstrap(
        self,
        username: str,
        password: str,
        *,
        display_name: str | None = None,
    ) -> dict[str, Any] | None:
        """Create the first superadmin only when no account exists."""
        if self.has_users():
            return None
        return self.create_user(
            username,
            password,
            role="superadmin",
            display_name=display_name,
        )

    def get_user(self, user_id: int) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM users WHERE id = ?", (int(user_id),)
            ).fetchone()
        return _public_user(row) if row else None

    def get_user_by_username(self, username: str) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM users WHERE username = ?", (str(username).strip(),)
            ).fetchone()
        return _public_user(row) if row else None

    def list_users(self) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM users ORDER BY id ASC"
            ).fetchall()
        return [_public_user(row) for row in rows]

    def verify_credentials(self, username: str, password: str) -> dict[str, Any] | None:
        username = str(username or "").strip()
        password = str(password or "")
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM users WHERE username = ?", (username,)
            ).fetchone()
        if row is None:
            # Keep the timing similar for unknown users.
            verify_password(password, _dummy_hash())
            return None
        if bool(row["disabled"]):
            verify_password(password, _dummy_hash())
            return None
        if not verify_password(password, str(row["password_hash"])):
            return None
        return _public_user(row)

    def mark_login(self, user_id: int) -> None:
        now = _now_iso()
        with self._connect() as connection:
            connection.execute(
                "UPDATE users SET last_login_at = ?, updated_at = ? WHERE id = ?",
                (now, now, int(user_id)),
            )

    def set_password(
        self,
        user_id: int,
        password: str,
        *,
        must_change_password: bool = False,
    ) -> None:
        password = _check_password(password)
        now = _now_iso()
        with self._connect() as connection:
            connection.execute(
                """
                UPDATE users
                SET password_hash = ?, must_change_password = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    hash_password(password),
                    1 if must_change_password else 0,
                    now,
                    int(user_id),
                ),
            )

    def change_password(self, user_id: int, old_password: str, new_password: str) -> None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT password_hash FROM users WHERE id = ?", (int(user_id),)
            ).fetchone()
        if row is None:
            raise AdminAuthError("账号不存在")
        if not verify_password(str(old_password or ""), str(row["password_hash"])):
            raise AdminAuthError("原密码不正确")
        _check_password(new_password)
        if hmac.compare_digest(str(old_password), str(new_password)):
            raise AdminAuthError("新密码不能与原密码相同")
        self.set_password(user_id, new_password)
        logger.info("admin password changed: user_id=%s", user_id)

    # ------------------------------------------------------------------
    # Sessions
    # ------------------------------------------------------------------
    @staticmethod
    def _token_hash(token: str) -> str:
        return hashlib.sha256(str(token).encode("utf-8")).hexdigest()

    def create_session(
        self,
        user_id: int,
        *,
        ttl_s: int,
        idle_s: int,
        ip: str = "",
        user_agent: str = "",
    ) -> str:
        token = secrets.token_urlsafe(32)
        now = _now_ts()
        ttl_s = max(60, int(ttl_s))
        idle_s = max(60, int(idle_s))
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO admin_sessions
                    (token_hash, user_id, created_at, last_seen_at, expires_at,
                     idle_s, ip, user_agent)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    self._token_hash(token),
                    int(user_id),
                    now,
                    now,
                    now + ttl_s,
                    idle_s,
                    str(ip or "")[:120],
                    str(user_agent or "")[:300],
                ),
            )
        return token

    def get_session(self, token: str, *, touch: bool = True) -> dict[str, Any] | None:
        if not token:
            return None
        token_hash = self._token_hash(token)
        now = _now_ts()
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT s.token_hash, s.user_id, s.expires_at, s.last_seen_at,
                       s.idle_s, u.username, u.role, u.display_name,
                       u.disabled, u.must_change_password, u.last_login_at
                FROM admin_sessions s
                JOIN users u ON u.id = s.user_id
                WHERE s.token_hash = ?
                """,
                (token_hash,),
            ).fetchone()
            if row is None:
                return None
            if bool(row["disabled"]):
                connection.execute(
                    "DELETE FROM admin_sessions WHERE token_hash = ?", (token_hash,)
                )
                return None
            if int(row["expires_at"]) <= now or (
                int(row["last_seen_at"]) + int(row["idle_s"]) <= now
            ):
                connection.execute(
                    "DELETE FROM admin_sessions WHERE token_hash = ?", (token_hash,)
                )
                return None
            if touch and now - int(row["last_seen_at"]) >= 30:
                connection.execute(
                    "UPDATE admin_sessions SET last_seen_at = ? WHERE token_hash = ?",
                    (now, token_hash),
                )
        return {
            "id": int(row["user_id"]),
            "username": str(row["username"]),
            "role": str(row["role"]),
            "display_name": str(row["display_name"] or ""),
            "must_change_password": bool(row["must_change_password"]),
            "last_login_at": str(row["last_login_at"] or ""),
            "session_hash": token_hash,
        }

    def delete_session(self, token: str) -> None:
        if not token:
            return
        with self._connect() as connection:
            connection.execute(
                "DELETE FROM admin_sessions WHERE token_hash = ?",
                (self._token_hash(token),),
            )

    def delete_user_sessions(self, user_id: int, *, keep_token: str = "") -> None:
        keep_hash = self._token_hash(keep_token) if keep_token else ""
        with self._connect() as connection:
            if keep_hash:
                connection.execute(
                    "DELETE FROM admin_sessions WHERE user_id = ? AND token_hash <> ?",
                    (int(user_id), keep_hash),
                )
            else:
                connection.execute(
                    "DELETE FROM admin_sessions WHERE user_id = ?", (int(user_id),)
                )

    # ------------------------------------------------------------------
    # Login throttling
    # ------------------------------------------------------------------
    @staticmethod
    def login_key(ip: str, username: str) -> str:
        ip_part = str(ip or "unknown").strip().lower()[:64]
        user_part = str(username or "").strip().lower()[:64]
        return f"{ip_part}|{user_part}"

    def login_locked(self, key: str) -> int:
        """Seconds remaining before another login attempt is allowed."""
        now = _now_ts()
        with self._connect() as connection:
            row = connection.execute(
                "SELECT locked_until FROM login_attempts WHERE key = ?", (key,)
            ).fetchone()
        if row is None:
            return 0
        locked_until = int(row["locked_until"] or 0)
        return max(0, locked_until - now)

    def record_login_failure(
        self, key: str, *, max_failures: int, lock_s: int
    ) -> int:
        now = _now_ts()
        max_failures = max(1, int(max_failures))
        lock_s = max(1, int(lock_s))
        with self._connect() as connection:
            row = connection.execute(
                "SELECT failures, locked_until FROM login_attempts WHERE key = ?", (key,)
            ).fetchone()
            failures = int(row["failures"]) if row else 0
            if row and int(row["locked_until"] or 0) and int(row["locked_until"]) <= now:
                failures = 0
            failures += 1
            locked_until = now + lock_s if failures >= max_failures else 0
            connection.execute(
                """
                INSERT INTO login_attempts (key, failures, locked_until, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    failures = excluded.failures,
                    locked_until = excluded.locked_until,
                    updated_at = excluded.updated_at
                """,
                (key, failures, locked_until, now),
            )
        return max(0, locked_until - now)

    def clear_login_failures(self, key: str) -> None:
        with self._connect() as connection:
            connection.execute("DELETE FROM login_attempts WHERE key = ?", (key,))

    # ------------------------------------------------------------------
    # Audit log
    # ------------------------------------------------------------------
    def audit(
        self,
        action: str,
        *,
        username: str = "",
        role: str = "",
        target: str = "",
        detail: str = "",
        ip: str = "",
    ) -> None:
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO audit_log
                    (at, username, role, action, target, detail, ip)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    _now_iso(),
                    str(username or "")[:64],
                    str(role or "")[:32],
                    str(action or "")[:64],
                    str(target or "")[:120],
                    str(detail or "")[:1000],
                    str(ip or "")[:120],
                ),
            )

    def list_audit(
        self,
        limit: int = 100,
        offset: int = 0,
        *,
        action: str = "",
        username: str = "",
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if action:
            clauses.append("action = ?")
            params.append(action)
        if username:
            clauses.append("username LIKE ?")
            params.append(f"%{username}%")
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        with self._connect() as connection:
            rows = connection.execute(
                f"""
                SELECT id, at, username, role, action, target, detail, ip
                FROM audit_log{where}
                ORDER BY id DESC LIMIT ? OFFSET ?
                """,
                (*params, int(limit), int(offset)),
            ).fetchall()
        return [dict(row) for row in rows]

    def count_audit(self, *, action: str = "", username: str = "") -> int:
        clauses: list[str] = []
        params: list[Any] = []
        if action:
            clauses.append("action = ?")
            params.append(action)
        if username:
            clauses.append("username LIKE ?")
            params.append(f"%{username}%")
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        with self._connect() as connection:
            row = connection.execute(
                f"SELECT COUNT(*) AS n FROM audit_log{where}", params
            ).fetchone()
        return int(row["n"]) if row else 0
