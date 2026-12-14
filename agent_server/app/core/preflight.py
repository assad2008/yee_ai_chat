"""Cheap pre-start checks for a merged workspace.

A half-merged ``.py`` file still parses as text but cannot be imported, which
used to surface only when the service was restarted.  These checks run before
the app opens storage or sockets and fail with the exact file and line.

中文说明：启动前先扫描应用源码，发现未解决的合并标记或无法编译的模块就
直接报错退出，保留正在运行的旧实例，避免“更新后服务起不来”。
"""
from __future__ import annotations

from pathlib import Path

_SKIP_PARTS = {"__pycache__", ".venv", "venv", "dist", "build", "node_modules"}


def find_conflict_markers(root: Path) -> list[str]:
    """Return ``path:line: marker`` for every unresolved merge marker."""
    issues: list[str] = []
    for path in sorted(root.rglob("*.py")):
        if any(part in _SKIP_PARTS for part in path.parts):
            continue
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError as exc:  # pragma: no cover - unreadable source
            issues.append(f"{path}: cannot read ({exc})")
            continue
        for number, line in enumerate(lines, start=1):
            if line.startswith(("<<<<<<< ", ">>>>>>> ")) or line.rstrip() == "=======":
                issues.append(f"{path}:{number}: {line[:80]}")
    return issues


def find_compile_errors(root: Path) -> list[str]:
    """Compile every module in ``root`` without writing bytecode or importing."""
    errors: list[str] = []
    for path in sorted(root.rglob("*.py")):
        if any(part in _SKIP_PARTS for part in path.parts):
            continue
        try:
            source = path.read_text(encoding="utf-8")
        except OSError as exc:  # pragma: no cover - unreadable source
            errors.append(f"{path}: cannot read ({exc})")
            continue
        try:
            compile(source, str(path), "exec")
        except SyntaxError as exc:
            errors.append(f"{path}:{exc.lineno}: {exc.msg}")
    return errors


def run_preflight(root: Path | None = None) -> None:
    """Raise ``RuntimeError`` when the workspace is not safe to start.

    中文说明：只做静态检查，不连接数据库、不请求外部服务；错误信息带上文件
    和行号，运维可以直接定位未合并的冲突块。
    """
    root = root or Path(__file__).resolve().parent.parent
    issues = find_conflict_markers(root)
    if issues:
        detail = "\n".join(issues[:20])
        raise RuntimeError(
            "source still contains unresolved merge markers:\n" + detail
        )
    errors = find_compile_errors(root)
    if errors:
        raise RuntimeError(
            "source failed to compile:\n" + "\n".join(errors[:20])
        )
