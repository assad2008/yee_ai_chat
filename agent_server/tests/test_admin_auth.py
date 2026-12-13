from __future__ import annotations

import pytest

from app.core.admin_auth import (
    AdminAuthError,
    AdminStore,
    hash_password,
    verify_password,
)


def make_store(tmp_path) -> AdminStore:
    store = AdminStore(tmp_path / "admin.db")
    store.init()
    return store


def test_password_hash_roundtrip() -> None:
    encoded = hash_password("secret123")
    assert encoded.startswith("scrypt$")
    assert verify_password("secret123", encoded)
    assert not verify_password("wrong-password", encoded)


def test_bootstrap_only_once(tmp_path) -> None:
    store = make_store(tmp_path)
    user = store.bootstrap("admin", "secret123")
    assert user is not None
    assert user["role"] == "superadmin"
    assert store.bootstrap("other", "secret123") is None
    assert store.user_count() == 1


def test_user_validation_and_duplicate(tmp_path) -> None:
    store = make_store(tmp_path)
    store.create_user("admin", "secret123")

    with pytest.raises(AdminAuthError):
        store.create_user("Admin", "secret123")
    with pytest.raises(AdminAuthError):
        store.create_user("a", "secret123")
    with pytest.raises(AdminAuthError):
        store.create_user("bad name", "secret123")
    with pytest.raises(AdminAuthError):
        store.create_user("other", "short")
    with pytest.raises(AdminAuthError):
        store.create_user("other", "secret123", role="owner")


def test_session_lifecycle(tmp_path) -> None:
    store = make_store(tmp_path)
    user = store.bootstrap("admin", "secret123")
    token = store.create_session(user["id"], ttl_s=3600, idle_s=3600)
    session = store.get_session(token)
    assert session is not None
    assert session["username"] == "admin"
    assert session["role"] == "superadmin"

    store.delete_session(token)
    assert store.get_session(token) is None

    token = store.create_session(user["id"], ttl_s=3600, idle_s=3600)
    store.delete_user_sessions(user["id"])
    assert store.get_session(token) is None


def test_login_throttle(tmp_path) -> None:
    store = make_store(tmp_path)
    key = store.login_key("192.0.2.10", "admin")
    assert store.login_locked(key) == 0

    store.record_login_failure(key, max_failures=2, lock_s=60)
    assert store.login_locked(key) == 0
    store.record_login_failure(key, max_failures=2, lock_s=60)
    assert store.login_locked(key) > 0

    store.clear_login_failures(key)
    assert store.login_locked(key) == 0


def test_change_password(tmp_path) -> None:
    store = make_store(tmp_path)
    user = store.bootstrap("admin", "secret123")

    with pytest.raises(AdminAuthError):
        store.change_password(user["id"], "wrong", "newpass123")
    with pytest.raises(AdminAuthError):
        store.change_password(user["id"], "secret123", "secret123")

    store.change_password(user["id"], "secret123", "newpass123")
    assert store.verify_credentials("admin", "secret123") is None
    assert store.verify_credentials("admin", "newpass123") is not None


def test_audit_log(tmp_path) -> None:
    store = make_store(tmp_path)
    store.audit(
        "login_success",
        username="admin",
        role="superadmin",
        target="admin",
        detail="ok",
        ip="192.0.2.10",
    )
    entries = store.list_audit()
    assert len(entries) == 1
    assert entries[0]["action"] == "login_success"
    assert entries[0]["username"] == "admin"
    assert store.count_audit(action="login_success") == 1
    assert store.count_audit(action="logout") == 0
