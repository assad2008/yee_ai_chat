from __future__ import annotations

from app.core.store import SessionStore


def test_session_filters_and_stats(tmp_path) -> None:
    store = SessionStore(tmp_path / "sessions.db")
    store.init()

    first = store.start("192.0.2.10:1000")
    store.turn(first, "你好")
    store.turn(first, "今天天气怎么样")
    store.end(first)
    store.start("192.0.2.11:2000")

    assert store.count() == 2
    assert len(store.list()) == 2
    assert len(store.list(limit=1, offset=1)) == 1

    assert store.count(device_id="192.0.2.10") == 1
    rows = store.list(device_id="192.0.2.11")
    assert len(rows) == 1
    assert rows[0]["device_id"] == "192.0.2.11:2000"

    stats = store.stats_since("2000-01-01T00:00:00+00:00")
    assert stats == {"sessions": 2, "turns": 2}
    assert store.stats_since("2999-01-01T00:00:00+00:00") == {
        "sessions": 0,
        "turns": 0,
    }


def test_session_firmware_version_and_schema_migration(tmp_path) -> None:
    import sqlite3

    path = tmp_path / "sessions.db"
    # 模拟升级前没有 firmware_version 列的旧数据库。
    connection = sqlite3.connect(path)
    connection.execute(
        """
        CREATE TABLE sessions (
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
        "INSERT INTO sessions (device_id, started_at, turns) "
        "VALUES ('old-device', '2026-01-01T00:00:00+00:00', 1)"
    )
    connection.commit()
    connection.close()

    store = SessionStore(path)
    store.init()
    store.init()  # 重复初始化保持幂等

    old = store.get(1)
    assert old is not None and old["firmware_version"] == ""

    current = store.start("new-device", "0.3.2")
    assert store.get(current)["firmware_version"] == "0.3.2"
    store.set_firmware_version(current, "0.3.3")
    assert store.get(current)["firmware_version"] == "0.3.3"

    rows = {row["id"]: row for row in store.list()}
    assert rows[1]["firmware_version"] == ""
    assert rows[current]["firmware_version"] == "0.3.3"
