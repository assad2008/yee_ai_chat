"""Per-device tokens and configuration.

Every physical device gets its own row in ``data/devices.db``:

* a dedicated URL-safe token used by ``/ws``, ``/device`` and the other
  device endpoints;
* optional per-device overrides for voice, persona, LLM model and the other
  user-facing agent settings.

Token and identity are the same thing: the firmware only sends
``Authorization: Bearer <token>`` and does not include a MAC address in its
hello message.  The device row therefore determines both the session's
``device_id`` and which settings apply.

Overrides are stored sparsely.  Fields that are not overridden inherit the
global runtime settings from ``data/agent_settings.json``, so changing the
global defaults still affects devices that have never been customised.
Credentials (NLS AccessKey, LLM API key, endpoints) stay global.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import secrets
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

from .prompt_stages import PROMPT_POLICY_VERSION, STAGE_IDS, get_stage
from .runtime_settings import (
    RuntimeSettingsError,
    copy_with_config,
    infer_llm_provider,
    snapshot_settings,
    validate_settings_config,
)
from .settings import Settings

logger = logging.getLogger(__name__)
PRESENCE_TTL_S = 65

# Fields an individual device may override.  Credentials and provider
# endpoints are deliberately excluded; they are managed globally.
DEVICE_CONFIG_FIELDS: tuple[str, ...] = (
    "voice",
    "speech_rate",
    "volume",
    "nls_tts_pitch",
    "stage_id",
    "greeting_text",
    "idle_timeout_s",
    "max_history",
    "tools_enabled",
    "disabled_tools",
    "default_city",
    "timezone",
    "vad_provider",
    "vad_end_ms",
    "vad_short_end_ms",
    "vad_slow_end_ms",
    "vad_min_speech_ms",
    "vad_text_assist",
    "stream_reply",
    "tool_routing",
    "llm_model",
    "llm_temperature",
    "thinking",
)

# The subset the firmware's own web page reads and pushes via
# ``GET/POST /device/agent-config`` and the ``agent.config`` WebSocket message.
# ``system_prompt`` is deliberately absent: old firmware can still send it, but
# it is reported as ignored and never enters the effective configuration.
BOARD_CONFIG_FIELDS: tuple[str, ...] = (
    "voice",
    "speech_rate",
    "volume",
    "stage_id",
    "llm_model",
    "thinking",
)
LEGACY_BOARD_FIELDS: tuple[str, ...] = ("system_prompt",)

_NAME_MAX = 40
_DEVICE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


class DeviceError(ValueError):
    """A user-facing device validation error."""


class DeviceNotFound(DeviceError):
    pass


class DeviceConflict(DeviceError):
    pass


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def new_device_id() -> str:
    return "dev-" + secrets.token_hex(4)


def new_device_token() -> str:
    # "yxz_" makes tokens recognisable in logs/config; the rest is random.
    return "yxz_" + secrets.token_urlsafe(24)


def mask_token(token: str) -> str:
    if not token:
        return ""
    if len(token) <= 12:
        return "***"
    return f"{token[:7]}...{token[-4:]}"


def _check_name(name: str) -> str:
    value = str(name or "").strip()
    if not value:
        raise DeviceError("设备名称不能为空")
    if len(value) > _NAME_MAX:
        raise DeviceError(f"设备名称不能超过 {_NAME_MAX} 个字符")
    return value


def _check_device_id(device_id: str) -> str:
    value = str(device_id or "").strip()
    if not _DEVICE_ID_RE.match(value):
        raise DeviceError(
            "设备 ID 需为 1-64 位字母、数字、点、下划线或短横线，且以字母或数字开头"
        )
    return value


def _device_agent_config(settings: Settings) -> dict[str, Any]:
    stage = get_stage(settings.stage_id)
    return {
        "voice": settings.nls_tts_voice,
        "speech_rate": int(settings.nls_tts_speed),
        "volume": int(settings.nls_tts_volume),
        "stage_id": stage.id,
        "stage_name": stage.name,
        "policy_version": PROMPT_POLICY_VERSION,
        "llm_model": settings.llm_model,
        "thinking": bool(settings.llm_thinking),
        # Compatibility for the old board page: show the prompt that is
        # actually in use, but never accept it back.  The server composes it
        # from the controlled stage and reports any pushed value as ignored.
        "system_prompt": settings.system_prompt,
        "prompt_read_only": True,
    }


def device_config_payload(settings: Settings) -> dict[str, Any]:
    """All per-device settings, in the admin UI's naming."""
    stage = get_stage(settings.stage_id)
    return {
        "voice": settings.nls_tts_voice,
        "speech_rate": int(settings.nls_tts_speed),
        "volume": int(settings.nls_tts_volume),
        "nls_tts_pitch": int(settings.nls_tts_pitch),
        "stage_id": stage.id,
        "stage_name": stage.name,
        "policy_version": PROMPT_POLICY_VERSION,
        "greeting_text": settings.greeting_text,
        "idle_timeout_s": int(settings.idle_timeout_s),
        "max_history": int(settings.max_history),
        "tools_enabled": bool(settings.tools_enabled),
        "disabled_tools": list(settings.disabled_tools),
        "default_city": settings.default_city,
        "timezone": settings.timezone,
        "vad_provider": settings.vad_provider,
        "vad_end_ms": int(settings.vad_end_ms),
        "vad_short_end_ms": int(settings.vad_short_end_ms),
        "vad_slow_end_ms": int(settings.vad_slow_end_ms),
        "vad_min_speech_ms": int(settings.vad_min_speech_ms),
        "vad_text_assist": bool(settings.vad_text_assist),
        "stream_reply": bool(settings.voice_stream_reply),
        "tool_routing": bool(settings.tool_routing),
        "llm_model": settings.llm_model,
        "llm_temperature": float(settings.llm_temperature),
        "thinking": bool(settings.llm_thinking),
    }


def board_config_payload(settings: Settings) -> dict[str, Any]:
    """The six agent settings supported by the device management page."""
    return _device_agent_config(settings)


def _merged_config(
    base: Settings, overrides: dict[str, Any]
) -> tuple[dict[str, Any], dict[str, Any]]:
    merged = snapshot_settings(base)
    applied = {
        key: overrides[key]
        for key in DEVICE_CONFIG_FIELDS
        if key in overrides
    }
    # A legacy or mistyped stage override must not invalidate the rest of the
    # device settings (voice, tools, model).  Drop it and inherit the global.
    if "stage_id" in applied and (
        applied["stage_id"] in (None, "")
        or str(applied["stage_id"]).strip() not in STAGE_IDS
    ):
        logger.warning(
            "ignoring invalid device stage_id %r", applied.pop("stage_id")
        )
    merged.update(applied)
    # The thinking payload depends on the provider.  A per-device model may
    # differ from the global one, so infer the dialect from the effective
    # model instead of inheriting the global provider blindly.
    if "llm_model" in applied:
        merged["llm_provider"] = infer_llm_provider(
            str(merged.get("llm_base_url") or ""),
            str(merged.get("llm_model") or ""),
        )
    config = validate_settings_config(merged)
    return config, applied


def normalize_device_overrides(
    base: Settings, overrides: dict[str, Any]
) -> dict[str, Any]:
    """Validate sparse overrides and return their normalised values."""
    if "system_prompt" in overrides:
        raise DeviceError(
            "新版不再接受自由提示词，请为设备选择 stage_id（六套审核模板之一）"
        )
    config, applied = _merged_config(base, overrides)
    return {key: config[key] for key in applied}


def build_device_settings(base: Settings, overrides: dict[str, Any]) -> Settings:
    """Effective settings for one device (global defaults + overrides)."""
    try:
        config, _ = _merged_config(base, overrides)
    except RuntimeSettingsError as exc:
        logger.warning("ignoring invalid device config overrides: %s", exc)
        return base
    return copy_with_config(base, config)


def _row_to_device(row: sqlite3.Row) -> dict[str, Any]:
    try:
        config = json.loads(row["config_json"] or "{}")
    except (TypeError, ValueError):
        config = {}
    if not isinstance(config, dict):
        config = {}
    # A retired free-form prompt may still be stored.  It never takes effect;
    # only the stage id does.  Other unrelated fields are preserved.
    legacy = "system_prompt" in config
    config = {
        key: value for key, value in config.items() if key in DEVICE_CONFIG_FIELDS
    }
    return {
        "id": int(row["id"]),
        "device_id": str(row["device_id"]),
        "name": str(row["name"]),
        "token": str(row["token"]),
        "enabled": bool(row["enabled"]),
        "config": config,
        "legacy_prompt_ignored": legacy,
        "created_at": str(row["created_at"]),
        "updated_at": str(row["updated_at"]),
        "last_seen_at": str(row["last_seen_at"] or ""),
        "last_connected_at": str(row["last_connected_at"] or ""),
        "last_ip": str(row["last_ip"] or ""),
        "connect_count": int(row["connect_count"] or 0),
    }


class DeviceStore:
    """SQLite-backed device registry and per-device setting overrides."""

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
            connection.execute("PRAGMA journal_mode=WAL")
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS devices (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    device_id TEXT NOT NULL UNIQUE,
                    name TEXT NOT NULL,
                    token TEXT NOT NULL UNIQUE,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    config_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    last_seen_at TEXT,
                    last_connected_at TEXT,
                    last_ip TEXT,
                    connect_count INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS idx_devices_token ON devices(token);
                """
            )

    # ------------------------------------------------------------------
    # CRUD
    # ------------------------------------------------------------------
    def _insert(
        self,
        *,
        name: str,
        device_id: str,
        token: str,
        config: dict[str, Any],
        enabled: bool = True,
    ) -> dict[str, Any]:
        now = _now_iso()
        try:
            with self._connect() as connection:
                cursor = connection.execute(
                    """
                    INSERT INTO devices
                        (device_id, name, token, enabled, config_json,
                         created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        device_id,
                        name,
                        token,
                        1 if enabled else 0,
                        json.dumps(config, ensure_ascii=False),
                        now,
                        now,
                    ),
                )
                row = connection.execute(
                    "SELECT * FROM devices WHERE id = ?", (cursor.lastrowid,)
                ).fetchone()
        except sqlite3.IntegrityError as exc:
            message = str(exc).lower()
            if "device_id" in message:
                raise DeviceConflict(f"设备 ID 已存在：{device_id}") from exc
            raise DeviceConflict("设备 Token 冲突，请重试") from exc
        logger.info("device created: %s (%s) id=%s", name, device_id, row["id"])
        return _row_to_device(row)

    def create(
        self,
        name: str,
        *,
        device_id: str | None = None,
        config: dict[str, Any] | None = None,
        base: Settings | None = None,
        token: str | None = None,
    ) -> dict[str, Any]:
        name = _check_name(name)
        device_id = _check_device_id(device_id or new_device_id())
        overrides: dict[str, Any] = {}
        if config:
            if base is None:
                raise DeviceError("缺少全局配置，无法校验设备配置")
            try:
                overrides = normalize_device_overrides(base, config)
            except RuntimeSettingsError as exc:
                raise DeviceError(str(exc)) from exc
        return self._insert(
            name=name,
            device_id=device_id,
            token=(token or new_device_token()).strip(),
            config=overrides,
        )

    def list(self) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM devices ORDER BY id ASC"
            ).fetchall()
        return [_row_to_device(row) for row in rows]

    def get(self, device_pk: int) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM devices WHERE id = ?", (int(device_pk),)
            ).fetchone()
        return _row_to_device(row) if row else None

    def get_by_device_id(self, device_id: str) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM devices WHERE device_id = ?", (str(device_id).strip(),)
            ).fetchone()
        return _row_to_device(row) if row else None

    def find_by_token(self, token: str) -> dict[str, Any] | None:
        value = str(token or "").strip()
        if not value:
            return None
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM devices WHERE token = ?", (value,)
            ).fetchone()
        if row is None:
            return None
        # The SQL lookup is by unique index; compare again defensively.
        if not secrets.compare_digest(str(row["token"]), value):
            return None
        return _row_to_device(row)

    def update(
        self,
        device_pk: int,
        *,
        name: str | None = None,
        enabled: bool | None = None,
    ) -> dict[str, Any]:
        current = self.get(device_pk)
        if current is None:
            raise DeviceNotFound("设备不存在")
        fields: dict[str, Any] = {}
        if name is not None:
            fields["name"] = _check_name(name)
        if enabled is not None:
            fields["enabled"] = 1 if enabled else 0
        if fields:
            fields["updated_at"] = _now_iso()
            assignments = ", ".join(f"{key} = ?" for key in fields)
            with self._connect() as connection:
                connection.execute(
                    f"UPDATE devices SET {assignments} WHERE id = ?",
                    (*fields.values(), int(device_pk)),
                )
        row = self.get(device_pk)
        assert row is not None
        return row

    def delete(self, device_pk: int) -> bool:
        with self._connect() as connection:
            cursor = connection.execute(
                "DELETE FROM devices WHERE id = ?", (int(device_pk),)
            )
        return cursor.rowcount > 0

    def regenerate_token(self, device_pk: int) -> dict[str, Any]:
        if self.get(device_pk) is None:
            raise DeviceNotFound("设备不存在")
        token = new_device_token()
        with self._connect() as connection:
            connection.execute(
                "UPDATE devices SET token = ?, last_seen_at = NULL, updated_at = ? WHERE id = ?",
                (token, _now_iso(), int(device_pk)),
            )
        row = self.get(device_pk)
        assert row is not None
        logger.info("device token regenerated: id=%s", device_pk)
        return row

    # ------------------------------------------------------------------
    # Configuration
    # ------------------------------------------------------------------
    def update_config(
        self,
        device_pk: int,
        payload: dict[str, Any],
        *,
        base: Settings,
        replace_all: bool = False,
    ) -> dict[str, Any]:
        """Merge validated overrides into a device row.

        ``payload={"reset": true}`` clears every override so the device
        inherits the global runtime settings again.
        """
        current = self.get(device_pk)
        if current is None:
            raise DeviceNotFound("设备不存在")

        if payload.get("reset"):
            overrides: dict[str, Any] = {}
        else:
            if "system_prompt" in payload:
                raise DeviceError(
                    "新版不再接受自由提示词，请为设备选择 stage_id（六套审核模板之一）"
                )
            # An explicit null stage_id removes only the role override, so a
            # device can go back to inheriting the global role without clearing
            # its voice, tools or model overrides.
            clear_stage = "stage_id" in payload and payload["stage_id"] in (None, "")
            incoming = {
                key: payload[key]
                for key in DEVICE_CONFIG_FIELDS
                if key in payload and not (key == "stage_id" and clear_stage)
            }
            if not incoming and not clear_stage:
                raise DeviceError("没有可用的设备配置字段")
            overrides = {} if replace_all else dict(current["config"])
            overrides.update(incoming)
            if clear_stage:
                overrides.pop("stage_id", None)
            try:
                overrides = normalize_device_overrides(base, overrides)
            except RuntimeSettingsError as exc:
                raise DeviceError(str(exc)) from exc

        with self._connect() as connection:
            connection.execute(
                "UPDATE devices SET config_json = ?, updated_at = ? WHERE id = ?",
                (
                    json.dumps(overrides, ensure_ascii=False),
                    _now_iso(),
                    int(device_pk),
                ),
            )
        row = self.get(device_pk)
        assert row is not None
        logger.info(
            "device config updated: id=%s fields=%s",
            device_pk,
            ", ".join(sorted(overrides)) or "(inherit global)",
        )
        return row

    def effective_settings(
        self, device: dict[str, Any] | None, base: Settings
    ) -> Settings:
        """Effective settings for a device, or the global settings."""
        if device is None:
            return base
        # Read fresh so admin changes apply to the next utterance without
        # requiring the device to reconnect.
        row = self.get(int(device["id"])) or device
        return build_device_settings(base, row.get("config") or {})

    # ------------------------------------------------------------------
    # Presence / statistics
    # ------------------------------------------------------------------
    def presence(self, live_sessions: dict) -> dict[int, str]:
        """Deduplicate chat sockets and recent authenticated station heartbeats."""
        cutoff = (datetime.now(timezone.utc) - timedelta(seconds=PRESENCE_TTL_S)).isoformat(timespec="seconds")
        live = {item.get("device_pk") for item in live_sessions.values()}
        with self._connect() as db:
            rows = db.execute("SELECT id,last_seen_at FROM devices WHERE enabled=1")
            return {
                row["id"]: row["last_seen_at"] or "" for row in rows
                if row["id"] in live or (row["last_seen_at"] or "") >= cutoff
            }

    def mark_connected(self, device_pk: int, ip: str = "") -> None:
        now = _now_iso()
        with self._connect() as connection:
            connection.execute(
                """
                UPDATE devices
                SET last_seen_at = ?, last_connected_at = ?, last_ip = ?,
                    connect_count = connect_count + 1, updated_at = ?
                WHERE id = ?
                """,
                (now, now, str(ip or "")[:120], now, int(device_pk)),
            )

    def mark_seen(self, device_pk: int, ip: str = "") -> None:
        now = _now_iso()
        with self._connect() as connection:
            if ip:
                connection.execute(
                    "UPDATE devices SET last_seen_at = ?, last_ip = ? WHERE id = ?",
                    (now, str(ip)[:120], int(device_pk)),
                )
            else:
                connection.execute(
                    "UPDATE devices SET last_seen_at = ? WHERE id = ?",
                    (now, int(device_pk)),
                )

    def count(self) -> int:
        with self._connect() as connection:
            row = connection.execute("SELECT COUNT(*) AS n FROM devices").fetchone()
        return int(row["n"]) if row else 0

    def enabled_count(self) -> int:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT COUNT(*) AS n FROM devices WHERE enabled = 1"
            ).fetchone()
        return int(row["n"]) if row else 0

    # ------------------------------------------------------------------
    # Migration from DEVICE_TOKENS / DEVICE_TOKEN
    # ------------------------------------------------------------------
    def import_legacy_token(self, token: str, index: int) -> dict[str, Any] | None:
        """Make an environment token appear as a manageable device row."""
        value = str(token or "").strip()
        if not value:
            return None
        if self.find_by_token(value) is not None:
            return None
        digest = hashlib.sha256(value.encode("utf-8")).hexdigest()[:8]
        device_id = f"legacy-{digest}"
        if self.get_by_device_id(device_id) is not None:
            # Already imported (possibly with a regenerated token).  Do not
            # resurrect an old env token or create a duplicate row.
            return None
        try:
            device = self._insert(
                name=f"旧版设备 {index}",
                device_id=device_id,
                token=value,
                config={},
            )
        except DeviceConflict:
            logger.warning("could not import legacy device token #%s", index)
            return None
        logger.info(
            "legacy device token imported as device %s (%s)",
            device["name"],
            device["device_id"],
        )
        return device
