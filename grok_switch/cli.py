"""命令行入口。

用法：
  grok-switch                 # 启动 TUI
  grok-switch list            # 列出账号与缓存额度
  grok-switch import [--alias NAME]
  grok-switch login [--device] [--alias NAME]
  grok-switch add-api --base-url URL --api-key KEY [--alias NAME] [--model ID]
  grok-switch use <id|email|alias>
  grok-switch refresh [id]
  grok-switch rename <id> <alias>
  grok-switch remove <id>
  grok-switch status          # 当前活动凭证摘要
"""

from __future__ import annotations

import argparse
import sys

from . import __version__, authio
from .service import AccountService


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="grok-switch",
        description="Grok Build CLI 多账号切换与额度查看工具",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command")

    # 无子命令 = TUI
    sub.add_parser("tui", help="启动 TUI（默认）")

    p_list = sub.add_parser("list", help="列出已托管账号")
    p_list.add_argument("--refresh", action="store_true", help="同时拉取最新额度")

    p_import = sub.add_parser("import", help="导入当前 ~/.grok/auth.json")
    p_import.add_argument("--alias", default=None, help="账号别名")

    p_login = sub.add_parser("login", help="登录新账号并导入")
    p_login.add_argument(
        "--device",
        action="store_true",
        help="使用设备码登录（适合 SSH/无浏览器环境）",
    )
    p_login.add_argument("--alias", default=None, help="账号别名")

    p_api = sub.add_parser("add-api", help="添加第三方 API（base_url + api_key）")
    p_api.add_argument("--base-url", required=True, help="OpenAI 兼容接口根路径，如 https://api.example.com/v1")
    p_api.add_argument("--api-key", required=True, help="API Key")
    p_api.add_argument("--alias", default="", help="别名")
    p_api.add_argument("--model", default="", help="上游 model id（可选）")
    p_api.add_argument(
        "--backend",
        default="chat_completions",
        choices=["chat_completions", "responses", "messages"],
        help="API 协议（默认 chat_completions）",
    )
    p_api.add_argument("--activate", action="store_true", help="添加后立即切换为活动")

    p_use = sub.add_parser("use", help="切换活动账号")
    p_use.add_argument("target", help="账号 id / 邮箱 / 别名")

    p_refresh = sub.add_parser("refresh", help="刷新额度")
    p_refresh.add_argument("target", nargs="?", default=None, help="可选：指定账号")

    p_rename = sub.add_parser("rename", help="设置别名")
    p_rename.add_argument("target", help="账号 id / 邮箱 / 别名")
    p_rename.add_argument("alias", help="新别名")

    p_remove = sub.add_parser("remove", help="删除本地托管账号")
    p_remove.add_argument("target", help="账号 id / 邮箱 / 别名")

    sub.add_parser("status", help="显示当前活动凭证（脱敏）")

    return parser


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    parser = build_parser()
    # 无参数或仅 --version 已由 argparse 处理；空参数走 TUI
    if not argv:
        return _run_tui()

    args = parser.parse_args(argv)
    cmd = args.command or "tui"
    service = AccountService()

    try:
        if cmd == "tui":
            return _run_tui()
        if cmd == "list":
            return cmd_list(service, refresh=bool(args.refresh))
        if cmd == "import":
            acc = service.import_current(alias=args.alias)
            print(f"已导入: {acc.display_name()}  (id={acc.id})")
            return 0
        if cmd == "login":
            acc = service.login_and_import(device=bool(args.device), alias=args.alias)
            print(f"登录并导入成功: {acc.display_name()}  (id={acc.id})")
            return 0
        if cmd == "add-api":
            acc = service.add_api_account(
                base_url=args.base_url,
                api_key=args.api_key,
                alias=args.alias or "",
                model=args.model or "",
                api_backend=args.backend,
                activate=bool(args.activate),
            )
            print(f"已添加第三方 API: {acc.display_name()}  (id={acc.id})")
            print(f"  base_url : {acc.base_url}")
            print(f"  api_key  : {acc.api_key_hint()}")
            print(f"  model    : {acc.default_model or '(default)'}")
            if args.activate:
                print("  已切换为活动配置（已写入 ~/.grok/config.toml）")
            else:
                print(f"  切换: grok-switch use {acc.alias or acc.id}")
            return 0
        if cmd == "use":
            result = service.switch_to(args.target)
            kind = "API" if result.account.is_api() else "OAuth"
            print(f"已切换到 [{kind}]: {result.account.display_name()}")
            print(f"写入: {result.path}")
            return 0
        if cmd == "refresh":
            return cmd_refresh(service, args.target)
        if cmd == "rename":
            acc = service.rename(args.target, args.alias)
            print(f"已重命名: {acc.display_name()}")
            return 0
        if cmd == "remove":
            acc = service.remove(args.target)
            print(f"已删除本地快照: {acc.display_name()}")
            return 0
        if cmd == "status":
            return cmd_status(service)
    except KeyboardInterrupt:
        print("\n已取消", file=sys.stderr)
        return 130
    except Exception as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 1

    parser.print_help()
    return 2


def _run_tui() -> int:
    from .tui import run_tui

    # TUI 内部 on_mount 也会 sync；此处再兜一层无妨
    run_tui()
    return 0


def _maybe_report_sync(service: AccountService, *, quiet: bool = False) -> None:
    """入口同步 live auth；有变更时打印一行提示。"""
    sync = service.sync_from_active_auth()
    if quiet or not sync.changed or not sync.account:
        return
    if sync.created:
        print(f"已自动导入当前登录: {sync.account.display_name()}")
    elif sync.updated:
        print(f"已同步更新凭证: {sync.account.display_name()}（检测到外部 re-login）")


def cmd_list(service: AccountService, *, refresh: bool) -> int:
    _maybe_report_sync(service)
    accounts = service.list_accounts()
    if not accounts:
        print("（仓库为空）可执行: grok-switch import  或  grok-switch login")
        return 0

    if refresh:
        print("正在拉取额度…")
        accounts = service.refresh_all_quotas()

    active = service.active_account()
    active_id = active.id if active else None

    # 周/月分列 + 百分比；第三方 API 单独标注
    headers = ("*", "TYPE", "ALIAS/EMAIL", "WEEKLY", "MONTHLY", "ID")
    rows: list[tuple[str, str, str, str, str, str]] = []
    for a in accounts:
        mark = "*" if a.id == active_id else " "
        name = a.display_name()
        typ = "api" if a.is_api() else "oauth"
        q = a.last_quota
        if a.is_api():
            if q.error:
                week = f"ERR:{_one_line(q.error, 28)}"
            elif q.fetched_at:
                week = "probe ok"
            else:
                week = "api (no quota)"
            month = a.base_url[:32] if a.base_url else "-"
        elif q.error and not q.weekly.has_quota_data() and not q.monthly.has_quota_data():
            week = f"ERR:{_one_line(q.error, 20)}"
            month = "-"
        elif not q.fetched_at and not q.weekly.has_quota_data() and not q.monthly.has_quota_data():
            week = "n/a"
            month = "n/a"
        else:
            week = _fmt_period_cli(q.weekly, kind="week")
            month = _fmt_period_cli(q.monthly, kind="month")
        rows.append((mark, typ, name, week, month, a.id[:8]))

    widths = [len(h) for h in headers]
    for row in rows:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], len(cell))

    def fmt(row: tuple[str, ...]) -> str:
        return "  ".join(cell.ljust(widths[i]) for i, cell in enumerate(row))

    print(fmt(headers))
    print("  ".join("-" * w for w in widths))
    for row in rows:
        print(fmt(row))
    print(f"\n共 {len(rows)} 个账号；* 表示当前活动")
    print("oauth: WEEKLY=周额度  MONTHLY=月额度")
    print("api  : WEEKLY=连通性   MONTHLY=base_url")
    return 0


def cmd_refresh(service: AccountService, target: str | None) -> int:
    _maybe_report_sync(service)
    if target:
        acc = service.store.find(target)
        if not acc:
            print(f"未找到账号: {target}", file=sys.stderr)
            return 1
        acc = service.refresh_quota(acc)
        print(f"{acc.display_name()}: {acc.last_quota.format_summary()}")
        return 0 if not acc.last_quota.error else 1

    accounts = service.refresh_all_quotas()
    for acc in accounts:
        print(f"{acc.display_name()}: {acc.last_quota.format_summary()}")
    return 0


def cmd_status(service: AccountService) -> int:
    _maybe_report_sync(service)
    from . import config_overlay

    managed = service.active_account()
    ov = config_overlay.overlay_status()
    info = authio.describe_active()

    if managed and managed.is_api():
        print("kind     : api")
        print(f"managed  : {managed.display_name()} (id={managed.id})")
        print(f"base_url : {managed.base_url}")
        print(f"api_key  : {managed.api_key_hint()}")
        print(f"model    : {managed.default_model or '(config default)'}")
        print(f"backend  : {managed.api_backend}")
        print(f"quota    : {managed.last_quota.format_summary()}")
        print(f"api_overlay: active={ov.get('active')} base_url={ov.get('base_url') or '-'}")
        if info.get("present"):
            print(f"oauth_auth.json: present email={info.get('email')} (API 模式下 per-model key 优先)")
        return 0

    if not info.get("present"):
        print("当前无 OAuth 活动凭证（~/.grok/auth.json 不存在或为空）")
        if managed:
            print(f"managed  : {managed.display_name()} kind={managed.kind}")
        print(f"api_overlay: active={ov.get('active')} base_url={ov.get('base_url') or '-'}")
        return 1 if not managed else 0
    if info.get("error"):
        print(f"凭证异常: {info['error']}")
        return 1
    print("kind     : oauth")
    print(f"path     : {info.get('path')}")
    print(f"email    : {info.get('email')}")
    print(f"user_id  : {info.get('user_id')}")
    print(f"team_id  : {info.get('team_id')}")
    print(f"expires  : {info.get('expires_at')}")
    print(f"auth_mode: {info.get('auth_mode')}")
    if managed:
        print(f"managed  : {managed.display_name()} (id={managed.id})")
        print(f"quota    : {managed.last_quota.format_summary()}")
    else:
        print("managed  : （当前凭证尚未导入仓库，可运行 grok-switch import）")
    print(f"api_overlay: active={ov.get('active')} base_url={ov.get('base_url') or '-'}")
    return 0


def _one_line(text: str, max_len: int = 40) -> str:
    """表格单元格：压成单行并截断。"""
    s = " ".join(str(text).split())
    if len(s) <= max_len:
        return s
    return s[: max_len - 1] + "…"


def _n(value: float | None) -> str:
    if value is None:
        return "?"
    if abs(value - round(value)) < 1e-9:
        return f"{int(round(value)):,}"
    return f"{value:,.1f}"


def _pct(value: float | None) -> str:
    if value is None:
        return "?"
    if abs(value - round(value)) < 0.05:
        return f"{int(round(value))}%"
    return f"{value:.1f}%"


def _fmt_period_cli(period, *, kind: str) -> str:
    """CLI 表格中的周期额度短文本。

    用量为 0 / 0% 必须正常显示，不能退化成「—」。
    """
    period.ensure_percents()
    if kind == "week":
        if period.used_percent is None and not period.has_quota_data():
            return "—"
        # 例: 0% used / 100% left；91% used / 9% left
        used_p = period.used_percent if period.used_percent is not None else 0.0
        left_p = (
            period.remaining_percent
            if period.remaining_percent is not None
            else max(0.0, 100.0 - used_p)
        )
        return f"{_pct(used_p)} used / {_pct(left_p)} left"
    # month
    if period.limit is None and period.used is None:
        if period.used_percent is not None:
            return f"{_pct(period.used_percent)} used / {_pct(period.remaining_percent)} left"
        return "—"
    used = period.used if period.used is not None else 0.0
    return f"{_n(used)}/{_n(period.limit)} ({_pct(period.used_percent if period.used_percent is not None else 0.0)})"


if __name__ == "__main__":
    raise SystemExit(main())
