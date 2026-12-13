from __future__ import annotations

import pytest

from app.core.prompt_presets import PromptPresetError, PromptPresetStore


def test_builtin_and_custom_presets(tmp_path) -> None:
    store = PromptPresetStore(tmp_path / "prompt_presets.json")
    presets = store.list()
    assert any(item["id"] == "builtin-teacher" for item in presets)
    assert all(item["builtin"] for item in presets)

    created = store.create("恐龙博士", "你是恐龙博士，喜欢回答恐龙问题。")
    assert created["builtin"] is False
    assert created["id"].startswith("custom-")

    presets = store.list()
    assert any(item["id"] == created["id"] for item in presets)

    reloaded = PromptPresetStore(tmp_path / "prompt_presets.json")
    assert any(item["id"] == created["id"] for item in reloaded.list())

    assert store.delete("builtin-teacher") is False
    assert store.delete(created["id"]) is True
    assert not any(item["id"] == created["id"] for item in store.list())


def test_preset_validation(tmp_path) -> None:
    store = PromptPresetStore(tmp_path / "prompt_presets.json")
    with pytest.raises(PromptPresetError):
        store.create("", "你是测试角色")
    with pytest.raises(PromptPresetError):
        store.create("测试角色", "")
    with pytest.raises(PromptPresetError):
        store.create("名" * 41, "你是测试角色")
    with pytest.raises(PromptPresetError):
        store.create("测试角色", "提示" * 2001)
