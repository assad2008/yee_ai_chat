from __future__ import annotations

import json

import pytest

from app.core.prompt_presets import PromptPresetError, PromptPresetStore
from app.core.prompt_stages import (
    COMMON_PROMPT,
    STAGE_IDS,
    STAGE_PROFILES,
    StagePromptError,
    compose_stage_prompt,
    get_stage,
    require_stage,
    stage_public_list,
)

EXPECTED = (
    "stage-general",
    "stage-preschool",
    "stage-primary",
    "stage-junior",
    "stage-senior",
    "stage-university",
)


def test_exactly_six_reviewed_stages(tmp_path) -> None:
    store = PromptPresetStore(tmp_path / "prompt_presets.json")
    presets = store.list()
    assert tuple(item["id"] for item in presets) == EXPECTED
    assert {item["id"] for item in presets} == STAGE_IDS
    assert all(item["read_only"] and item["builtin"] for item in presets)
    assert [item["stage_id"] for item in stage_public_list()] == list(EXPECTED)


def test_prompt_is_common_body_plus_one_role() -> None:
    for profile in STAGE_PROFILES:
        prompt = compose_stage_prompt(profile.id)
        assert prompt == COMMON_PROMPT + "\n\n" + profile.role
        assert prompt.startswith("【身份与交流对象】")
        # The shared guardrails appear exactly once and the role once.
        assert prompt.count("【所有学段共同遵守的安全护栏】") == 1
        assert prompt.count(f"【{profile.name}】") == 1
        assert len(prompt) <= 4000
        # No other role body leaked in.
        for other in STAGE_PROFILES:
            if other.id != profile.id:
                assert f"【{other.name}】" not in prompt


def test_unknown_stage_falls_back_or_raises() -> None:
    assert get_stage("stage-unknown").id == "stage-general"
    assert get_stage("").id == "stage-general"
    with pytest.raises(PromptPresetError):
        # The preset store is a read-only facade.
        PromptPresetStore().create("任意角色", "你是测试角色")
    with pytest.raises(PromptPresetError):
        PromptPresetStore().delete("stage-general")
    with pytest.raises(StagePromptError):
        require_stage("builtin-teacher")


def test_legacy_custom_file_is_never_loaded(tmp_path) -> None:
    path = tmp_path / "prompt_presets.json"
    path.write_text(
        json.dumps(
            [
                {
                    "id": "custom-legacy",
                    "name": "恐龙博士",
                    "prompt": "你是恐龙博士，只回答恐龙问题。",
                    "description": "自定义",
                }
            ],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    store = PromptPresetStore(path)
    ids = {item["id"] for item in store.list()}
    assert ids == set(EXPECTED)
    assert "custom-legacy" not in ids
    # The file is left in place for the operator; it is simply not read.
    assert path.exists()

def test_prompt_lengths_match_the_review_table() -> None:
    # Section 11.1 of docs/角色模板提示词方案.md fixes these totals.
    expected = {
        "stage-general": 3255,
        "stage-preschool": 3367,
        "stage-primary": 3503,
        "stage-junior": 3465,
        "stage-senior": 3485,
        "stage-university": 3520,
    }
    for stage_id, total in expected.items():
        assert len(compose_stage_prompt(stage_id)) == total
    assert len(COMMON_PROMPT) == 2363
