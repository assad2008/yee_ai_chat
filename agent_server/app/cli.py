"""Small admin-account CLI.

Examples::

    python -m app.cli list-users
    python -m app.cli create-admin --username admin
    python -m app.cli reset-password --username admin
    python -m app.cli preflight

The web first-run form and ``ADMIN_USERNAME``/``ADMIN_PASSWORD`` cover most
cases; this CLI is the recovery path when the password is lost.
"""
from __future__ import annotations

import argparse
import getpass
import sys
from pathlib import Path

from .core.admin_auth import AdminAuthError, AdminStore
from .core.settings import Settings


def _store() -> AdminStore:
    """打开与 Web 后台完全相同的数据目录，避免 CLI 改到另一个库里。"""
    settings = Settings.from_env()
    settings.ensure_dirs()
    store = AdminStore(settings.data_dir / "admin.db")
    store.init()
    return store


def _password(prompt: str, supplied: str | None) -> str:
    """读取密码：命令行已给出就直接用（便于脚本/CI），否则交互输入两遍。"""
    if supplied:
        return supplied
    first = getpass.getpass(prompt)
    second = getpass.getpass("再次输入密码：")
    if first != second:
        raise SystemExit("两次输入的密码不一致")
    return first


def _cmd_list(store: AdminStore) -> int:
    users = store.list_users()
    if not users:
        print("还没有管理员账号。")
        return 1
    for user in users:
        # 以中文短标签把账号状态追加在行尾，方便运维一眼看出异常账号。
        flags = []
        if user["disabled"]:
            flags.append("已停用")
        if user["must_change_password"]:
            flags.append("需改密")
        suffix = f" [{'，'.join(flags)}]" if flags else ""
        print(
            f"{user['id']:>3}  {user['username']:<20} {user['role']:<12}"
            f" {user['display_name'] or '-'}{suffix}"
        )
    return 0


def _cmd_create(args: argparse.Namespace, store: AdminStore) -> int:
    try:
        user = store.create_user(
            args.username,
            _password("设置密码：", args.password),
            role=args.role,
            display_name=args.display_name,
        )
    except AdminAuthError as exc:
        print(f"创建失败：{exc}", file=sys.stderr)
        return 1
    print(f"已创建管理员：{user['username']}（{user['role']}）")
    return 0


def _cmd_reset(args: argparse.Namespace, store: AdminStore) -> int:
    user = store.get_user_by_username(args.username)
    if user is None:
        print(f"账号不存在：{args.username}", file=sys.stderr)
        return 1
    try:
        store.set_password(
            int(user["id"]),
            _password("设置新密码：", args.password),
            must_change_password=not args.no_force_change,
        )
        # 改密后清空该账号的登录会话，让旧 cookie 立即失效。
        store.delete_user_sessions(int(user["id"]))
    except AdminAuthError as exc:
        print(f"修改失败：{exc}", file=sys.stderr)
        return 1
    print(f"已重置 {user['username']} 的密码，所有登录会话已失效。")
    return 0


def _cmd_preflight() -> int:
    """Run the same static checks the service performs before startup."""
    from .core.preflight import find_compile_errors, find_conflict_markers

    root = Path(__file__).resolve().parent
    issues = find_conflict_markers(root) + find_compile_errors(root)
    if not issues:
        print("preflight ok: no merge markers, all modules compile")
        return 0
    for issue in issues:
        print(issue, file=sys.stderr)
    return 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m app.cli",
        description="管理 Yee Agent Server 管理后台的管理员账号",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("list-users", help="列出管理员账号")
    sub.add_parser("preflight", help="启动前检查合并标记与语法")

    create = sub.add_parser("create-admin", help="创建管理员账号")
    create.add_argument("--username", required=True)
    create.add_argument("--password")
    create.add_argument("--display-name", default="")
    create.add_argument(
        "--role",
        default="superadmin",
        choices=("superadmin", "operator", "viewer"),
    )

    reset = sub.add_parser("reset-password", help="重置密码并清空登录会话")
    reset.add_argument("--username", required=True)
    reset.add_argument("--password")
    reset.add_argument(
        "--no-force-change",
        action="store_true",
        help="不要求下次登录后修改密码",
    )

    args = parser.parse_args(argv)
    if args.command == "preflight":
        return _cmd_preflight()
    store = _store()
    if args.command == "list-users":
        return _cmd_list(store)
    if args.command == "create-admin":
        return _cmd_create(args, store)
    if args.command == "reset-password":
        return _cmd_reset(args, store)
    parser.error("unknown command")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
