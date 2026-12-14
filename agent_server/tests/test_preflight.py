"""Startup preflight: never boot on a half-merged workspace."""
from __future__ import annotations

import pytest

from app.core.preflight import find_compile_errors, find_conflict_markers, run_preflight


def test_merge_markers_and_syntax_errors_are_reported(tmp_path) -> None:
    (tmp_path / "merged.py").write_text(
        "<<<<<<< Updated upstream\nvalue = 1\n=======\nvalue = 2\n>>>>>>> Stashed changes\n",
        encoding="utf-8",
    )
    (tmp_path / "broken.py").write_text("def f(:\n    pass\n", encoding="utf-8")

    markers = find_conflict_markers(tmp_path)
    assert any("merged.py" in item for item in markers)
    assert find_compile_errors(tmp_path)
    with pytest.raises(RuntimeError, match="merge markers"):
        run_preflight(tmp_path)


def test_clean_workspace_passes(tmp_path) -> None:
    (tmp_path / "ok.py").write_text("VALUE = 1\n", encoding="utf-8")
    assert find_conflict_markers(tmp_path) == []
    assert find_compile_errors(tmp_path) == []
    run_preflight(tmp_path)
