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
