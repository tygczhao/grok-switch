"""账号切换业务编排层。

把「导入 / 登录 / 切换 / 刷额度」等动作从 TUI 与 CLI 中抽离，
保证两种入口行为一致。
"""

from __future__ import annotations

import shutil
import subprocess
import time
from dataclasses import dataclass
from typing import Callable

from . import authio, billing
from .models import Account, QuotaInfo, utc_now_iso
from .paths import auth_json_path
from .store import AccountStore


@dataclass
class SwitchResult:
    account: Account
    path: str


@dataclass
class SyncResult:
    """sync_from_active_auth 的结果。"""

    updated: bool
    created: bool
    account: Account | None
    reason: str

    @property
    def changed(self) -> bool:
        return self.updated or self.created


class AccountService:
    """多账号管理服务。"""

    def __init__(self, store: AccountStore | None = None) -> None:
        self.store = store or AccountStore()

    # ---------- 查询 ----------

    def list_accounts(self) -> list[Account]:
        return self.store.list_accounts()

    def active_account(self) -> Account | None:
        """匹配当前 auth.json 对应的托管账号。

        优先级：
        1. 与 live auth.json 身份（user_id / email）一致的仓库账号
        2. state 里记录的 active_id
        避免「仓库标记 A，但磁盘 auth.json 已是 B」时仍显示 A。
        """
        blob = authio.read_active_auth()
        if blob:
            matched = self._find_by_auth_blob(blob)
            if matched:
                return matched
        active_id = self.store.get_active_id()
        if active_id:
            acc = self.store.get(active_id)
            if acc:
                return acc
        return None

    def _find_by_auth_blob(self, blob: dict) -> Account | None:
        """按 auth blob 中的 user_id / email 查找已托管账号。"""
        try:
            user_id, email, _ = authio.identity_of(blob)
        except authio.AuthError:
            return None
        for a in self.store.list_accounts():
            if user_id and a.user_id and a.user_id == user_id:
                return a
            if email and a.email and a.email.lower() == email.lower():
                return a
        return None

    # ---------- 同步 live auth.json ----------

    def sync_from_active_auth(self) -> SyncResult:
        """把当前 ~/.grok/auth.json 同步进仓库。

        典型场景：某账号登录态失效后，用户在外部执行 `grok login` 重登，
        再打开 grok-switch 时，必须自动更新该账号的 token，否则仍用废票。

        行为：
        - 身份已在仓库：若 access/refresh/expires 任一变化 → 覆盖更新并标为活动
        - 身份不在仓库：自动导入为新账号（避免重登后列表对不上）
        - 无 auth.json：no-op
        """
        try:
            blob = authio.read_active_auth()
        except authio.AuthError as exc:
            return SyncResult(False, False, None, f"read_error:{exc}")
        if not blob:
            return SyncResult(False, False, None, "no_auth_json")

        try:
            new_fp = authio.credential_fingerprint(blob)
            user_id, email, _ = authio.identity_of(blob)
        except authio.AuthError as exc:
            return SyncResult(False, False, None, f"parse_error:{exc}")

        existing = self._find_by_auth_blob(blob)
        if existing is not None:
            try:
                old_fp = authio.credential_fingerprint(existing.auth_blob)
            except authio.AuthError:
                old_fp = ""
            # 凭证变化：覆盖仓库快照（保留别名，由 upsert 处理）
            if new_fp and new_fp != old_fp:
                account = self.store.upsert_from_auth_blob(blob)
                self.store.set_active_id(account.id)
                account.last_switched_at = utc_now_iso()
                self.store.save(account)
                return SyncResult(True, False, account, "credentials_updated")
            # 凭证相同：至少对齐 active_id
            if self.store.get_active_id() != existing.id:
                self.store.set_active_id(existing.id)
                return SyncResult(False, False, existing, "active_id_aligned")
            return SyncResult(False, False, existing, "unchanged")

        # 新身份：自动导入，避免「刚 login 却列表里没有」
        account = self.store.upsert_from_auth_blob(blob)
        self.store.set_active_id(account.id)
        account.last_switched_at = utc_now_iso()
        self.store.save(account)
        created = True
        # upsert 对全新用户一定是创建；reason 区分一下便于 UI
        _ = (user_id, email)  # 身份信息已写入 account
        return SyncResult(True, created, account, "imported_new")

    # ---------- 导入 / 登录 ----------

    def import_current(self, *, alias: str | None = None) -> Account:
        """把当前 ~/.grok/auth.json 导入仓库。"""
        blob = authio.read_active_auth()
        if not blob:
            raise RuntimeError(f"未找到活动凭证: {auth_json_path()}")
        account = self.store.upsert_from_auth_blob(blob, alias=alias)
        # 导入即视为当前活动
        self.store.set_active_id(account.id)
        account.last_switched_at = utc_now_iso()
        self.store.save(account)
        return account

    def login_and_import(
        self,
        *,
        device: bool = False,
        alias: str | None = None,
        keep_previous: bool = True,
        grok_bin: str = "grok",
    ) -> Account:
        """调用 `grok login` 登录新账号并导入。

        流程：
        1. 若已有活动凭证且 keep_previous=True，先导入仓库（避免覆盖丢失）
        2. 备份当前 auth.json
        3. 运行 grok login（oauth 或 device-code）
        4. 将新的 auth.json 导入仓库并设为活动
        5. 若登录失败，尽量恢复备份
        """
        previous_blob = None
        if keep_previous:
            previous_blob = authio.read_active_auth()
            if previous_blob:
                # 登录前快照旧号，防止被 grok login 覆盖后丢失
                self.store.upsert_from_auth_blob(previous_blob)

        backup_path = auth_json_path().with_suffix(".json.bak-switch")
        if auth_json_path().exists():
            shutil.copy2(auth_json_path(), backup_path)

        cmd = [grok_bin, "login"]
        if device:
            cmd.append("--device-auth")
        else:
            cmd.append("--oauth")

        try:
            proc = subprocess.run(cmd, check=False)
            if proc.returncode != 0:
                raise RuntimeError(f"`{' '.join(cmd)}` 退出码 {proc.returncode}")
        except FileNotFoundError as exc:
            raise RuntimeError("找不到 grok 命令，请先安装 Grok Build CLI") from exc
        except Exception:
            # 登录失败则尝试恢复旧凭证
            if backup_path.exists():
                shutil.copy2(backup_path, auth_json_path())
            raise

        # 给文件系统一点时间（极少情况下原子替换尚未可见）
        time.sleep(0.2)
        new_blob = authio.read_active_auth()
        if not new_blob:
            if backup_path.exists():
                shutil.copy2(backup_path, auth_json_path())
            raise RuntimeError("登录后仍未检测到 auth.json")

        account = self.store.upsert_from_auth_blob(new_blob, alias=alias)
        self.store.set_active_id(account.id)
        account.last_switched_at = utc_now_iso()
        self.store.save(account)

        # 清理备份（旧账号已进仓库）
        try:
            if backup_path.exists():
                backup_path.unlink()
        except OSError:
            pass
        return account

    # ---------- 切换 ----------

    def switch_to(self, query: str) -> SwitchResult:
        account = self.store.find(query)
        if not account:
            raise RuntimeError(f"未找到账号: {query}")
        return self.switch_account(account)

    def switch_account(self, account: Account) -> SwitchResult:
        """把指定账号写入活动 auth.json。

        切换前若 token 将过期会先刷新，并把新 token 写回仓库，
        避免 refresh_token 轮换后仓库里是废票。
        """
        blob = dict(account.auth_blob)
        try:
            blob, refreshed = authio.ensure_fresh(blob)
            if refreshed:
                account.auth_blob = blob
                self.store.save(account)
        except authio.AuthError:
            # 刷新失败仍尝试写入现有 token（可能尚未过期或服务端仍接受）
            pass

        path = authio.write_active_auth(account.auth_blob)
        account.last_switched_at = utc_now_iso()
        self.store.save(account)
        self.store.set_active_id(account.id)
        return SwitchResult(account=account, path=str(path))

    # ---------- 额度 ----------

    def refresh_quota(self, account: Account, *, force_token_refresh: bool = False) -> Account:
        """刷新单个账号额度并写回 last_quota。

        若该账号身份与当前 auth.json 一致，优先使用磁盘 live 凭证
        （覆盖「外部 grok login 后仓库仍是旧 token」的情况）。
        """
        # 活动账号：先吃一次 live auth.json，避免废票刷额度
        live = authio.read_active_auth()
        if live and self._same_identity(account, live):
            try:
                live_fp = authio.credential_fingerprint(live)
                store_fp = authio.credential_fingerprint(account.auth_blob)
            except authio.AuthError:
                live_fp, store_fp = "x", "y"
            if live_fp != store_fp:
                account = self.store.upsert_from_auth_blob(live)
                self.store.set_active_id(account.id)

        blob = dict(account.auth_blob)
        try:
            blob, refreshed = authio.ensure_fresh(blob, force=force_token_refresh)
            if refreshed:
                account.auth_blob = blob
                # 若该账号当前是活动号，同步写回 auth.json
                if self.store.get_active_id() == account.id:
                    authio.write_active_auth(blob)
        except authio.AuthError as exc:
            account.last_quota = QuotaInfo(error=f"token: {exc}", fetched_at=utc_now_iso())
            return self.store.save(account)

        try:
            token = authio.access_token(blob)
        except authio.AuthError as exc:
            account.last_quota = QuotaInfo(error=str(exc), fetched_at=utc_now_iso())
            return self.store.save(account)

        quota = billing.fetch_quota(token)
        # 若 401，强制刷新 token 重试一次
        if quota.error and "401" in quota.error:
            try:
                blob, _ = authio.ensure_fresh(blob, force=True)
                account.auth_blob = blob
                if self.store.get_active_id() == account.id:
                    authio.write_active_auth(blob)
                token = authio.access_token(blob)
                quota = billing.fetch_quota(token)
            except authio.AuthError as exc:
                quota = QuotaInfo(error=f"token: {exc}", fetched_at=utc_now_iso())

        account.last_quota = quota
        return self.store.save(account)

    def refresh_all_quotas(
        self,
        *,
        on_progress: Callable[[Account, int, int], None] | None = None,
    ) -> list[Account]:
        """串行刷新全部账号额度（先同步 live auth.json）。"""
        self.sync_from_active_auth()
        accounts = self.store.list_accounts()
        total = len(accounts)
        updated: list[Account] = []
        for idx, acc in enumerate(accounts, start=1):
            updated.append(self.refresh_quota(acc))
            if on_progress:
                on_progress(acc, idx, total)
        return updated

    def _same_identity(self, account: Account, blob: dict) -> bool:
        """判断账号与 live auth 是否同一用户。"""
        try:
            user_id, email, _ = authio.identity_of(blob)
        except authio.AuthError:
            return False
        if user_id and account.user_id and user_id == account.user_id:
            return True
        if email and account.email and email.lower() == account.email.lower():
            return True
        return False

    def remove(self, query: str) -> Account:
        account = self.store.find(query)
        if not account:
            raise RuntimeError(f"未找到账号: {query}")
        self.store.delete(account.id)
        return account

    def rename(self, query: str, alias: str) -> Account:
        account = self.store.find(query)
        if not account:
            raise RuntimeError(f"未找到账号: {query}")
        account.alias = alias.strip()
        return self.store.save(account)
