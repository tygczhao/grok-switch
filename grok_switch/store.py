"""多账号本地持久化。

目录结构：
  ~/.grok-switch/
    state.json              # active_id 等
    accounts/<id>.json      # 单个账号快照（含完整 auth_blob）

安全注意：
  账号文件含 access/refresh token，权限设为 0o600。
"""

from __future__ import annotations

import json
import os
import tempfile
import uuid
from pathlib import Path
from typing import Any

from .models import Account, utc_now_iso
from .paths import accounts_dir, state_path, switch_home


class AccountStore:
    """读写本地账号仓库。"""

    def __init__(self) -> None:
        switch_home().mkdir(parents=True, mode=0o700, exist_ok=True)
        accounts_dir().mkdir(parents=True, mode=0o700, exist_ok=True)
        # 尽量收紧目录权限（已存在时也可能被用户改宽）
        try:
            os.chmod(switch_home(), 0o700)
            os.chmod(accounts_dir(), 0o700)
        except OSError:
            pass

    # ---------- state ----------

    def load_state(self) -> dict[str, Any]:
        path = state_path()
        if not path.exists():
            return {"active_id": None, "version": 1}
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {"active_id": None, "version": 1}

    def save_state(self, state: dict[str, Any]) -> None:
        _atomic_write_json(state_path(), state, mode=0o600)

    def get_active_id(self) -> str | None:
        return self.load_state().get("active_id")

    def set_active_id(self, account_id: str | None) -> None:
        state = self.load_state()
        state["active_id"] = account_id
        self.save_state(state)

    # ---------- accounts ----------

    def list_accounts(self) -> list[Account]:
        items: list[Account] = []
        for path in sorted(accounts_dir().glob("*.json")):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                items.append(Account.from_dict(data))
            except (OSError, json.JSONDecodeError, KeyError, TypeError):
                # 损坏文件跳过，避免整表不可用
                continue
        # 稳定排序：别名/邮箱
        items.sort(key=lambda a: (a.alias or a.email or a.id).lower())
        return items

    def get(self, account_id: str) -> Account | None:
        path = self._account_path(account_id)
        if not path.exists():
            return None
        try:
            return Account.from_dict(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, json.JSONDecodeError, KeyError, TypeError):
            return None

    def find(self, query: str) -> Account | None:
        """按 id / 邮箱 / 别名 / base_url 查找（大小写不敏感）。"""
        q = query.strip().lower()
        if not q:
            return None
        accounts = self.list_accounts()
        for a in accounts:
            if a.id.lower() == q:
                return a
        for a in accounts:
            if a.email.lower() == q or (a.alias and a.alias.lower() == q):
                return a
        for a in accounts:
            if a.base_url and a.base_url.rstrip("/").lower() == q.rstrip("/"):
                return a
        # 前缀匹配邮箱
        matches = [a for a in accounts if a.email.lower().startswith(q)]
        if len(matches) == 1:
            return matches[0]
        return None

    def find_api_by_endpoint(self, *, base_url: str, api_key: str = "") -> Account | None:
        """按 base_url（及可选 api_key）查找第三方账号。"""
        bu = base_url.rstrip("/").lower()
        for a in self.list_accounts():
            if not a.is_api():
                continue
            if a.base_url.rstrip("/").lower() != bu:
                continue
            if api_key and a.api_key != api_key:
                continue
            return a
        return None

    def save(self, account: Account) -> Account:
        account.updated_at = utc_now_iso()
        path = self._account_path(account.id)
        _atomic_write_json(path, account.to_dict(), mode=0o600)
        return account

    def delete(self, account_id: str) -> bool:
        path = self._account_path(account_id)
        if not path.exists():
            return False
        path.unlink()
        if self.get_active_id() == account_id:
            self.set_active_id(None)
        return True

    def upsert_from_auth_blob(
        self,
        auth_blob: dict[str, Any],
        *,
        alias: str | None = None,
        prefer_id: str | None = None,
    ) -> Account:
        """从完整 auth.json 内容创建或更新账号。

        以 user_id（优先）或 email 去重；同一用户重复导入会覆盖凭证。
        """
        scope_key, entry = _extract_primary_entry(auth_blob)
        email = str(entry.get("email") or "")
        user_id = str(entry.get("user_id") or entry.get("principal_id") or "")
        team_id = str(entry.get("team_id") or "")

        existing = self._find_by_identity(user_id=user_id, email=email)
        account_id = prefer_id or (existing.id if existing else str(uuid.uuid4()))

        if existing:
            account = existing
            account.kind = "oauth"
            account.auth_blob = auth_blob
            account.scope_key = scope_key
            account.email = email or account.email
            account.user_id = user_id or account.user_id
            account.team_id = team_id or account.team_id
            if alias is not None:
                account.alias = alias
        else:
            account = Account(
                id=account_id,
                email=email,
                alias=alias or "",
                user_id=user_id,
                team_id=team_id,
                scope_key=scope_key,
                auth_blob=auth_blob,
                kind="oauth",
            )
        return self.save(account)

    def _find_by_identity(self, *, user_id: str, email: str) -> Account | None:
        # 仅匹配 OAuth 账号，避免 API 账号的 email=host 误碰撞
        for a in self.list_accounts():
            if a.is_api():
                continue
            if user_id and a.user_id and a.user_id == user_id:
                return a
            if email and a.email and a.email.lower() == email.lower():
                return a
        return None

    def _account_path(self, account_id: str) -> Path:
        # 防止路径穿越：只允许简单 id
        safe = account_id.replace("/", "_").replace("..", "_")
        return accounts_dir() / f"{safe}.json"


def _extract_primary_entry(auth_blob: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """从 auth.json 对象中取出主凭证条目。"""
    if not auth_blob:
        raise ValueError("auth.json 为空")
    # 优先 OIDC 风格 scope key
    for key, value in auth_blob.items():
        if isinstance(value, dict) and (value.get("key") or value.get("refresh_token")):
            return key, value
    # 退化：取第一个 dict 值
    for key, value in auth_blob.items():
        if isinstance(value, dict):
            return key, value
    raise ValueError("auth.json 中没有可用的凭证条目")


def _atomic_write_json(path: Path, data: dict[str, Any], *, mode: int = 0o600) -> None:
    """原子写入 JSON，避免半写损坏。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp_name, mode)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
