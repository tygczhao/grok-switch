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

from . import authio, billing, config_overlay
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
        """匹配当前活动账号。

        优先级：
        1. 第三方 API 覆盖激活 → 对应 API 账号
        2. live auth.json 身份匹配的 OAuth 账号
        3. state 里的 active_id
        """
        ov = config_overlay.overlay_status()
        if ov.get("active"):
            active_id = self.store.get_active_id()
            if active_id:
                acc = self.store.get(active_id)
                if acc and acc.is_api():
                    return acc
            base = str(ov.get("base_url") or "")
            if base:
                hit = self.store.find_api_by_endpoint(base_url=base)
                if hit:
                    return hit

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
        - 当前是第三方 API 活动态：跳过 OAuth 同步，避免抢 active_id
        """
        if config_overlay.overlay_status().get("active"):
            return SyncResult(False, False, self.active_account(), "api_overlay_active")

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
        # 导入 OAuth 时清掉第三方覆盖，保证 session 不被 models_base_url 干扰
        try:
            config_overlay.clear_api_overlay()
        except config_overlay.ConfigOverlayError:
            pass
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
        # 切回 OAuth 前清掉第三方 API 覆盖，避免 models_base_url 抢鉴权
        try:
            config_overlay.clear_api_overlay()
        except config_overlay.ConfigOverlayError:
            pass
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

    # ---------- 第三方 API ----------

    def add_api_account(
        self,
        *,
        base_url: str,
        api_key: str,
        alias: str = "",
        model: str = "",
        api_backend: str = "chat_completions",
        activate: bool = False,
    ) -> Account:
        """添加或更新第三方 API 配置账号。

        同一 base_url + api_key 视为同一账号（更新别名/model）。
        """
        base_url = (base_url or "").strip().rstrip("/")
        api_key = (api_key or "").strip()
        if not base_url:
            raise RuntimeError("base_url 不能为空")
        if not api_key:
            raise RuntimeError("api_key 不能为空")
        if not base_url.startswith("http://") and not base_url.startswith("https://"):
            raise RuntimeError("base_url 需以 http:// 或 https:// 开头")

        existing = self.store.find_api_by_endpoint(base_url=base_url, api_key=api_key)
        if existing is None:
            # 同 base_url 不同 key 也允许并存；若只给了 base_url 命中唯一则更新
            by_url = self.store.find_api_by_endpoint(base_url=base_url)
            if by_url is not None and alias and by_url.alias == alias:
                existing = by_url

        if existing is not None:
            account = existing
            account.kind = "api"
            account.base_url = base_url
            account.api_key = api_key
            account.default_model = (model or account.default_model or "").strip()
            account.api_backend = (api_backend or account.api_backend or "chat_completions").strip()
            if alias:
                account.alias = alias.strip()
            # 展示用 email 字段放 host，便于列表识别
            account.email = account.email or _host_of(base_url)
        else:
            import uuid

            account = Account(
                id=str(uuid.uuid4()),
                email=_host_of(base_url),
                alias=(alias or "").strip(),
                kind="api",
                base_url=base_url,
                api_key=api_key,
                default_model=(model or "").strip(),
                api_backend=(api_backend or "chat_completions").strip(),
            )
        account = self.store.save(account)
        if activate:
            self.switch_account(account)
        return account

    # ---------- 切换 ----------

    def switch_to(self, query: str) -> SwitchResult:
        account = self.store.find(query)
        if not account:
            raise RuntimeError(f"未找到账号: {query}")
        return self.switch_account(account)

    def switch_account(self, account: Account) -> SwitchResult:
        """切换到指定账号。

        - oauth：清掉第三方 API 覆盖，写回 auth.json
        - api：注入 config.toml（base_url + api_key），不改动 auth.json 内容
          （Grok 在 models_base_url + model.api_key 下走 API Key 鉴权）
        """
        if account.is_api():
            return self._switch_to_api(account)
        return self._switch_to_oauth(account)

    def _switch_to_oauth(self, account: Account) -> SwitchResult:
        """切换到 OAuth 账号。"""
        # 先撤销 API 覆盖，否则 models_base_url 会继续劫持请求
        try:
            config_overlay.clear_api_overlay()
        except config_overlay.ConfigOverlayError as exc:
            raise RuntimeError(f"撤销第三方 API 配置失败: {exc}") from exc

        if not account.auth_blob:
            raise RuntimeError(f"账号 {account.display_name()} 没有 OAuth 凭证，请先 import/login")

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

    def _switch_to_api(self, account: Account) -> SwitchResult:
        """切换到第三方 API 账号。"""
        if not account.base_url or not account.api_key:
            raise RuntimeError("第三方账号缺少 base_url 或 api_key")
        try:
            path = config_overlay.apply_api_profile(
                base_url=account.base_url,
                api_key=account.api_key,
                model=account.default_model,
                api_backend=account.api_backend or "chat_completions",
                profile_name=account.display_name(),
            )
        except config_overlay.ConfigOverlayError as exc:
            raise RuntimeError(f"写入第三方 API 配置失败: {exc}") from exc

        account.last_switched_at = utc_now_iso()
        self.store.save(account)
        self.store.set_active_id(account.id)
        return SwitchResult(account=account, path=str(path))

    # ---------- 额度 ----------

    def refresh_quota(self, account: Account, *, force_token_refresh: bool = False) -> Account:
        """刷新单个账号额度并写回 last_quota。

        第三方 API 账号无官方周/月额度接口，做连通性探测即可。
        OAuth：若身份与当前 auth.json 一致，优先使用磁盘 live 凭证。
        """
        if account.is_api():
            return self._refresh_api_quota(account)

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
        if account.is_api():
            return False
        try:
            user_id, email, _ = authio.identity_of(blob)
        except authio.AuthError:
            return False
        if user_id and account.user_id and user_id == account.user_id:
            return True
        if email and account.email and email.lower() == account.email.lower():
            return True
        return False

    def _refresh_api_quota(self, account: Account) -> Account:
        """第三方 API：探测 /models 是否可达，不展示官方额度。"""
        from .models import PeriodQuota

        ok, detail = _probe_openai_compatible(account.base_url, account.api_key)
        if ok:
            # 用 weekly 槽位展示状态，避免表格空白
            account.last_quota = QuotaInfo(
                weekly=PeriodQuota(
                    period_type="weekly",
                    used_percent=0.0,
                    remaining_percent=100.0,
                ),
                monthly=PeriodQuota(period_type="monthly"),
                fetched_at=utc_now_iso(),
                error=None,
            )
            # 在 product_usage 里塞探测信息，status 可读
            account.last_quota.product_usage = [
                {"product": "api_probe", "usage_percent": 0.0, "detail": detail}
            ]
        else:
            account.last_quota = QuotaInfo(
                error=f"API: {detail}",
                fetched_at=utc_now_iso(),
            )
        return self.store.save(account)

    def remove(self, query: str) -> Account:
        account = self.store.find(query)
        if not account:
            raise RuntimeError(f"未找到账号: {query}")
        # 若删的是当前活动 API 账号，顺带撤销覆盖
        if self.store.get_active_id() == account.id and account.is_api():
            try:
                config_overlay.clear_api_overlay()
            except config_overlay.ConfigOverlayError:
                pass
        self.store.delete(account.id)
        return account

    def rename(self, query: str, alias: str) -> Account:
        account = self.store.find(query)
        if not account:
            raise RuntimeError(f"未找到账号: {query}")
        account.alias = alias.strip()
        return self.store.save(account)


def _host_of(base_url: str) -> str:
    """从 URL 提取 host 作为展示标签。"""
    from urllib.parse import urlparse

    try:
        host = urlparse(base_url).netloc or base_url
        return host
    except Exception:
        return base_url


def _probe_openai_compatible(base_url: str, api_key: str) -> tuple[bool, str]:
    """探测 OpenAI 兼容端点是否可用（GET {base}/models）。"""
    import json
    import urllib.error
    import urllib.request

    base = (base_url or "").rstrip("/")
    url = f"{base}/models"
    req = urllib.request.Request(
        url,
        method="GET",
        headers={
            "Authorization": f"Bearer {api_key}",
            "Accept": "application/json",
            "User-Agent": "grok-switch/0.1",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            body = resp.read().decode("utf-8", errors="replace")
            try:
                data = json.loads(body)
                n = len(data.get("data") or []) if isinstance(data, dict) else 0
                return True, f"ok models={n}"
            except json.JSONDecodeError:
                return True, f"ok http={resp.status}"
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:120]
        return False, f"HTTP {exc.code}: {detail}"
    except Exception as exc:
        return False, str(exc)
