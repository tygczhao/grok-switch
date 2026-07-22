"""Grok 多账号切换 Textual TUI。

快捷键：
  ↑/↓ 或 j/k   选择账号
  Enter        切换为活动账号
  r            刷新全部额度
  i            导入当前 auth.json
  l            登录新账号（OAuth）
  d            设备码登录新账号
  p            添加第三方 API（base_url + api_key）
  n            给选中账号设别名
  x            删除选中账号
  q            退出
"""

from __future__ import annotations

from textual import on, work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import (
    Button,
    DataTable,
    Footer,
    Header,
    Input,
    Label,
    Static,
)

from .models import Account
from .service import AccountService


class AliasModal(ModalScreen[str | None]):
    """输入别名的简单模态框。"""

    BINDINGS = [
        Binding("escape", "cancel", "取消", show=True),
    ]

    def __init__(self, current: str = "") -> None:
        super().__init__()
        self.current = current

    def compose(self) -> ComposeResult:
        with Vertical(id="alias-dialog"):
            yield Label("设置账号别名（回车确认，Esc 取消）")
            yield Input(value=self.current, placeholder="例如 work / personal", id="alias-input")
            with Horizontal(id="alias-actions"):
                yield Button("确定", variant="primary", id="alias-ok")
                yield Button("取消", id="alias-cancel")

    def on_mount(self) -> None:
        self.query_one("#alias-input", Input).focus()

    @on(Input.Submitted, "#alias-input")
    def submit_input(self, event: Input.Submitted) -> None:
        self.dismiss(event.value.strip())

    @on(Button.Pressed, "#alias-ok")
    def ok(self) -> None:
        value = self.query_one("#alias-input", Input).value.strip()
        self.dismiss(value)

    @on(Button.Pressed, "#alias-cancel")
    def cancel_btn(self) -> None:
        self.dismiss(None)

    def action_cancel(self) -> None:
        self.dismiss(None)


class ConfirmModal(ModalScreen[bool]):
    """确认危险操作。"""

    def __init__(self, message: str) -> None:
        super().__init__()
        self.message = message

    def compose(self) -> ComposeResult:
        with Vertical(id="confirm-dialog"):
            yield Label(self.message)
            with Horizontal(id="confirm-actions"):
                yield Button("确认", variant="error", id="confirm-yes")
                yield Button("取消", id="confirm-no")

    @on(Button.Pressed, "#confirm-yes")
    def yes(self) -> None:
        self.dismiss(True)

    @on(Button.Pressed, "#confirm-no")
    def no(self) -> None:
        self.dismiss(False)


class ApiModal(ModalScreen[dict | None]):
    """添加第三方 API 配置。"""

    BINDINGS = [
        Binding("escape", "cancel", "取消", show=True),
    ]

    def compose(self) -> ComposeResult:
        with Vertical(id="api-dialog"):
            yield Label("添加第三方 API（OpenAI 兼容：base_url + api_key）")
            yield Input(placeholder="别名，如 openrouter / local", id="api-alias")
            yield Input(placeholder="base_url，如 https://api.example.com/v1", id="api-base")
            yield Input(placeholder="api_key", password=True, id="api-key")
            yield Input(placeholder="model id（可选，如 grok-4.5）", id="api-model")
            with Horizontal(id="api-actions"):
                yield Button("添加并切换", variant="primary", id="api-ok-activate")
                yield Button("仅添加", id="api-ok")
                yield Button("取消", id="api-cancel")

    def on_mount(self) -> None:
        self.query_one("#api-base", Input).focus()

    def _collect(self) -> dict | None:
        base = self.query_one("#api-base", Input).value.strip()
        key = self.query_one("#api-key", Input).value.strip()
        if not base or not key:
            return None
        return {
            "alias": self.query_one("#api-alias", Input).value.strip(),
            "base_url": base,
            "api_key": key,
            "model": self.query_one("#api-model", Input).value.strip(),
            "activate": False,
        }

    @on(Button.Pressed, "#api-ok")
    def ok(self) -> None:
        data = self._collect()
        if data is None:
            return
        self.dismiss(data)

    @on(Button.Pressed, "#api-ok-activate")
    def ok_activate(self) -> None:
        data = self._collect()
        if data is None:
            return
        data["activate"] = True
        self.dismiss(data)

    @on(Button.Pressed, "#api-cancel")
    def cancel_btn(self) -> None:
        self.dismiss(None)

    def action_cancel(self) -> None:
        self.dismiss(None)


class GrokSwitchApp(App[None]):
    """主 TUI 应用。"""

    TITLE = "Grok Account Switcher"
    SUB_TITLE = "多账号切换 · 额度查看"
    CSS = """
    Screen {
        background: $surface;
    }

    #status {
        height: auto;
        padding: 0 1;
        color: $text-muted;
    }

    #active-banner {
        height: auto;
        max-height: 4;
        padding: 0 1;
        background: $boost;
        color: $text;
    }

    #hint {
        height: auto;
        padding: 0 1 1 1;
        color: $text-muted;
    }

    DataTable {
        height: 1fr;
        border: solid $primary;
    }

    #alias-dialog, #confirm-dialog, #api-dialog {
        width: 72;
        height: auto;
        border: thick $primary;
        background: $surface;
        padding: 1 2;
        margin: 2 4;
    }

    #alias-actions, #confirm-actions, #api-actions {
        height: auto;
        align: right middle;
        padding-top: 1;
    }

    #alias-actions Button, #confirm-actions Button, #api-actions Button {
        margin-left: 1;
    }

    #api-dialog Input {
        margin-bottom: 1;
    }
    """

    BINDINGS = [
        Binding("q", "quit", "退出"),
        Binding("r", "refresh", "刷新额度"),
        Binding("i", "import_current", "导入当前"),
        Binding("l", "login_oauth", "OAuth登录"),
        Binding("d", "login_device", "设备码登录"),
        Binding("p", "add_api", "第三方API"),
        Binding("n", "rename", "别名"),
        Binding("x", "delete", "删除"),
        # Enter 由 DataTable.RowSelected 处理，避免与表格默认行为重复触发
        Binding("j", "cursor_down", "下", show=False),
        Binding("k", "cursor_up", "上", show=False),
    ]

    def __init__(self, service: AccountService | None = None) -> None:
        super().__init__()
        self.service = service or AccountService()
        self._accounts: list[Account] = []
        self._busy = False

    def compose(self) -> ComposeResult:
        yield Header()
        yield Static("活动账号: 加载中…", id="active-banner")
        yield Static("", id="status")
        yield DataTable(id="accounts", zebra_stripes=True, cursor_type="row")
        yield Static(
            "Enter 切换  ·  r 刷新  ·  i 导入  ·  l/d 登录  ·  p 第三方API  ·  "
            "n 别名  ·  x 删除  ·  q 退出",
            id="hint",
        )
        yield Footer()

    def on_mount(self) -> None:
        table = self.query_one("#accounts", DataTable)
        # 周/月分列展示，并带已用/剩余百分比
        table.add_columns(" ", "类型", "别名/邮箱", "周额度", "月额度", "备注")
        table.focus()
        # 启动先同步 live auth.json：覆盖「外部 grok login 后仓库仍是废票」
        sync = self.service.sync_from_active_auth()
        if sync.created and sync.account:
            self.set_status(f"已自动导入当前登录: {sync.account.display_name()}")
        elif sync.updated and sync.account:
            self.set_status(f"已同步更新凭证: {sync.account.display_name()}（外部 re-login）")
        self.reload_table()
        # 启动时后台刷一次额度
        self.action_refresh()

    # ---------- 表格 ----------

    def reload_table(self, *, keep_cursor: bool = True) -> None:
        table = self.query_one("#accounts", DataTable)
        cursor_row = table.cursor_row if keep_cursor else 0
        self._accounts = self.service.list_accounts()
        active = self.service.active_account()
        active_id = active.id if active else None

        table.clear()
        for acc in self._accounts:
            mark = "★" if acc.id == active_id else " "
            name = acc.display_name()
            typ = "api" if acc.is_api() else "oauth"
            q = acc.last_quota
            if acc.is_api():
                if q.error:
                    week = f"! {' '.join(q.error.split())[:20]}"
                elif q.fetched_at:
                    week = "连通 ✓"
                else:
                    week = "API"
                month = (acc.base_url or "")[:28]
                note = acc.default_model or acc.api_key_hint()
            elif q.error and not q.weekly.has_quota_data() and not q.monthly.has_quota_data():
                week = f"! {' '.join(q.error.split())[:24]}"
                month = "-"
                note = (acc.user_id or "")[:8]
            elif not q.fetched_at and not q.weekly.has_quota_data() and not q.monthly.has_quota_data():
                week = "未拉取"
                month = "未拉取"
                note = (acc.user_id or "")[:8]
            else:
                week = q.format_compact_weekly()
                month = q.format_compact_monthly()
                note = (acc.user_id or "")[:8]
            table.add_row(mark, typ, name, week, month, note, key=acc.id)

        if self._accounts:
            row = min(max(cursor_row, 0), len(self._accounts) - 1)
            table.move_cursor(row=row)

        self._update_active_banner(active)

    def _update_active_banner(self, active: Account | None) -> None:
        banner = self.query_one("#active-banner", Static)
        if not active:
            banner.update("活动账号: （无 / 未导入）  —  按 i 导入 / l 登录 / p 第三方 API")
            return
        if active.is_api():
            banner.update(
                f"活动账号: [API] {active.display_name()}\n"
                f"base_url: {active.base_url}  key: {active.api_key_hint()}  "
                f"model: {active.default_model or '(default)'}"
            )
            return
        q = active.last_quota.format_summary()
        banner.update(f"活动账号: [OAuth] {active.display_name()}\n{q}")

    def _selected(self) -> Account | None:
        table = self.query_one("#accounts", DataTable)
        if not self._accounts:
            return None
        row = table.cursor_row
        if row is None or row < 0 or row >= len(self._accounts):
            return None
        return self._accounts[row]

    def set_status(self, message: str) -> None:
        self.query_one("#status", Static).update(message)

    # ---------- 动作 ----------

    def action_cursor_down(self) -> None:
        self.query_one("#accounts", DataTable).action_cursor_down()

    def action_cursor_up(self) -> None:
        self.query_one("#accounts", DataTable).action_cursor_up()

    def action_switch(self) -> None:
        acc = self._selected()
        if not acc:
            self.set_status("没有可选账号")
            return
        if self._busy:
            self.set_status("忙碌中，请稍候…")
            return
        try:
            result = self.service.switch_account(acc)
            self.set_status(f"已切换到 {result.account.display_name()} → {result.path}")
            self.reload_table()
            # 切换后刷新该账号额度
            self._refresh_one(result.account.id)
        except Exception as exc:
            self.set_status(f"切换失败: {exc}")

    def action_import_current(self) -> None:
        if self._busy:
            return
        try:
            acc = self.service.import_current()
            self.set_status(f"已导入: {acc.display_name()}")
            self.reload_table()
            self._refresh_one(acc.id)
        except Exception as exc:
            self.set_status(f"导入失败: {exc}")

    def action_add_api(self) -> None:
        if self._busy:
            return

        def handle(data: dict | None) -> None:
            if not data:
                return
            try:
                acc = self.service.add_api_account(
                    base_url=str(data.get("base_url") or ""),
                    api_key=str(data.get("api_key") or ""),
                    alias=str(data.get("alias") or ""),
                    model=str(data.get("model") or ""),
                    activate=bool(data.get("activate")),
                )
                msg = f"已添加 API: {acc.display_name()}"
                if data.get("activate"):
                    msg += "（已切换为活动）"
                self.set_status(msg)
                self.reload_table()
            except Exception as exc:
                self.set_status(f"添加 API 失败: {exc}")

        self.push_screen(ApiModal(), handle)

    def action_login_oauth(self) -> None:
        self._run_login(device=False)

    def action_login_device(self) -> None:
        self._run_login(device=True)

    def _run_login(self, *, device: bool) -> None:
        if self._busy:
            return
        mode = "设备码" if device else "OAuth"
        self.set_status(f"即将启动 {mode} 登录…（完成后返回此界面）")
        # 登录需要完整终端：用 Textual suspend 让出 TTY 给 grok login
        self._login_worker(device=device)

    @work(exclusive=True)
    async def _login_worker(self, device: bool) -> None:
        """在 suspend 的终端里跑交互式登录（须在主线程事件循环侧执行）。"""
        self._busy = True
        try:
            # suspend() 会暂时退出 application mode；期间阻塞跑子进程是预期行为
            with self.suspend():
                print("\n=== grok-switch: 启动 grok login ===\n")
                acc = self.service.login_and_import(device=device)
                print(f"\n登录成功: {acc.display_name()}\n")
            self.set_status(f"登录成功: {acc.display_name()}")
            self.reload_table()
            self._refresh_one(acc.id)
        except Exception as exc:
            self.set_status(f"登录失败: {exc}")
        finally:
            self._busy = False
            self.refresh()

    def action_refresh(self) -> None:
        if self._busy:
            self.set_status("正在刷新…")
            return
        if not self._accounts:
            # 若仓库空但磁盘有凭证，尝试自动导入
            try:
                self.service.import_current()
                self.reload_table()
            except Exception:
                self.set_status("仓库为空：先 i 导入或 l 登录")
                return
        self._refresh_all()

    @work(exclusive=True, thread=True)
    def _refresh_all(self) -> None:
        self._busy = True
        try:
            accounts = self.service.list_accounts()
            total = len(accounts)
            for idx, acc in enumerate(accounts, start=1):
                self.call_from_thread(
                    self.set_status, f"刷新额度 {idx}/{total}: {acc.display_name()}"
                )
                self.service.refresh_quota(acc)
                self.call_from_thread(self.reload_table)
            self.call_from_thread(self.set_status, f"已刷新 {total} 个账号额度")
        except Exception as exc:
            self.call_from_thread(self.set_status, f"刷新失败: {exc}")
        finally:
            self._busy = False

    @work(thread=True)
    def _refresh_one(self, account_id: str) -> None:
        acc = self.service.store.get(account_id)
        if not acc:
            return
        try:
            self.service.refresh_quota(acc)
            self.call_from_thread(self.reload_table)
        except Exception as exc:
            self.call_from_thread(self.set_status, f"额度刷新失败: {exc}")

    def action_rename(self) -> None:
        acc = self._selected()
        if not acc:
            return

        def handle(result: str | None) -> None:
            if result is None:
                return
            try:
                updated = self.service.rename(acc.id, result)
                self.set_status(f"已更新别名: {updated.display_name()}")
                self.reload_table()
            except Exception as exc:
                self.set_status(f"重命名失败: {exc}")

        self.push_screen(AliasModal(acc.alias), handle)

    def action_delete(self) -> None:
        acc = self._selected()
        if not acc:
            return

        def handle(ok: bool | None) -> None:
            if not ok:
                return
            try:
                self.service.remove(acc.id)
                self.set_status(f"已删除: {acc.display_name()}")
                self.reload_table()
            except Exception as exc:
                self.set_status(f"删除失败: {exc}")

        self.push_screen(
            ConfirmModal(f"确认删除账号「{acc.display_name()}」？\n（不会注销远程会话，仅删除本地快照）"),
            handle,
        )

    @on(DataTable.RowSelected, "#accounts")
    def on_row_selected(self, event: DataTable.RowSelected) -> None:
        # 鼠标双击行时也切换
        self.action_switch()


def run_tui() -> None:
    """启动 TUI。"""
    app = GrokSwitchApp()
    app.run()
