"""读写 Grok CLI 的 auth.json，并按需刷新 OIDC access token。

切换账号的本质：把选中账号的 auth_blob 原子写回 ~/.grok/auth.json。
Grok CLI 支持 hot reload，正在运行的会话下次请求会用上新凭证。
"""

from __future__ import annotations

import json
import os
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .models import utc_now_iso
from .paths import (
    DEFAULT_OIDC_CLIENT_ID,
    DEFAULT_OIDC_ISSUER,
    auth_json_path,
)


class AuthError(RuntimeError):
    """凭证读写 / 刷新失败。"""


def read_active_auth() -> dict[str, Any] | None:
    """读取当前活动 auth.json；不存在则返回 None。"""
    path = auth_json_path()
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise AuthError(f"无法读取 {path}: {exc}") from exc
    if not isinstance(data, dict) or not data:
        return None
    return data


def write_active_auth(auth_blob: dict[str, Any]) -> Path:
    """原子写入活动 auth.json（权限 0o600）。"""
    path = auth_json_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".auth.json.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(auth_blob, f, ensure_ascii=False, indent=2)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, path)
    except Exception as exc:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise AuthError(f"写入 {path} 失败: {exc}") from exc
    return path


def primary_entry(auth_blob: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """取出主凭证 (scope_key, entry)。"""
    for key, value in auth_blob.items():
        if isinstance(value, dict) and (value.get("key") or value.get("refresh_token")):
            return key, value
    for key, value in auth_blob.items():
        if isinstance(value, dict):
            return key, value
    raise AuthError("auth blob 中没有凭证条目")


def access_token(auth_blob: dict[str, Any]) -> str:
    """返回 access token 字符串。"""
    _, entry = primary_entry(auth_blob)
    token = entry.get("key") or entry.get("access_token")
    if not token:
        raise AuthError("凭证中缺少 access token (key)")
    return str(token)


def credential_fingerprint(auth_blob: dict[str, Any]) -> str:
    """用于比较两份凭证是否同一登录态（不含完整 token 落盘）。

    用 access + refresh + expires_at 拼接，足够判断「是否被 grok login 换过」。
    """
    try:
        _, entry = primary_entry(auth_blob)
    except AuthError:
        return ""
    access = str(entry.get("key") or entry.get("access_token") or "")
    refresh = str(entry.get("refresh_token") or "")
    expires = str(entry.get("expires_at") or "")
    # 只取前后缀，避免日志误打整串；比较时仍用完整串
    return f"{access}|{refresh}|{expires}"


def identity_of(auth_blob: dict[str, Any]) -> tuple[str, str, str]:
    """从 auth blob 提取 (user_id, email, scope_key)。"""
    scope_key, entry = primary_entry(auth_blob)
    user_id = str(entry.get("user_id") or entry.get("principal_id") or "")
    email = str(entry.get("email") or "")
    return user_id, email, scope_key


def is_expired(auth_blob: dict[str, Any], *, skew_seconds: int = 120) -> bool:
    """判断 access token 是否已过期（带时钟偏移缓冲）。"""
    _, entry = primary_entry(auth_blob)
    expires_at = entry.get("expires_at")
    if not expires_at:
        # 无过期字段时不主动判定过期
        return False
    try:
        exp = _parse_dt(str(expires_at))
    except ValueError:
        return False
    return datetime.now(timezone.utc) >= exp - timedelta(seconds=skew_seconds)


def refresh_auth_blob(auth_blob: dict[str, Any]) -> dict[str, Any]:
    """使用 refresh_token 刷新 access token，返回更新后的 auth_blob。

    注意：OIDC refresh 通常会轮换 refresh_token，调用方必须把返回值持久化，
    否则旧 refresh_token 会失效导致账号锁死。
    """
    scope_key, entry = primary_entry(auth_blob)
    refresh_token = entry.get("refresh_token")
    if not refresh_token:
        raise AuthError("没有 refresh_token，无法静默刷新，请重新登录该账号")

    issuer = str(entry.get("oidc_issuer") or DEFAULT_OIDC_ISSUER).rstrip("/")
    client_id = str(entry.get("oidc_client_id") or DEFAULT_OIDC_CLIENT_ID)
    token_endpoint = f"{issuer}/oauth2/token"

    body = urllib.parse.urlencode(
        {
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": client_id,
        }
    ).encode("utf-8")

    req = urllib.request.Request(
        token_endpoint,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
            "User-Agent": "grok-switch/0.1",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:300]
        raise AuthError(f"刷新 token 失败 HTTP {exc.code}: {detail}") from exc
    except Exception as exc:
        raise AuthError(f"刷新 token 网络错误: {exc}") from exc

    new_access = payload.get("access_token")
    if not new_access:
        raise AuthError(f"刷新响应缺少 access_token: {payload!r}")

    new_entry = dict(entry)
    new_entry["key"] = new_access
    if payload.get("refresh_token"):
        # 轮换：必须保存新 refresh_token
        new_entry["refresh_token"] = payload["refresh_token"]

    expires_in = payload.get("expires_in")
    if expires_in is not None:
        try:
            exp = datetime.now(timezone.utc) + timedelta(seconds=int(expires_in))
            new_entry["expires_at"] = exp.isoformat().replace("+00:00", "Z")
        except (TypeError, ValueError):
            pass

    # 标记更新时间，便于排查
    new_entry["create_time"] = entry.get("create_time") or utc_now_iso()

    return {scope_key: new_entry}


def ensure_fresh(auth_blob: dict[str, Any], *, force: bool = False) -> tuple[dict[str, Any], bool]:
    """确保 access token 可用；必要时刷新。

    返回 (可能更新后的 blob, 是否发生了刷新)。
    """
    if force or is_expired(auth_blob):
        return refresh_auth_blob(auth_blob), True
    return auth_blob, False


def describe_active() -> dict[str, Any]:
    """描述当前活动账号（不含敏感 token）。"""
    blob = read_active_auth()
    if not blob:
        return {"present": False}
    try:
        scope_key, entry = primary_entry(blob)
    except AuthError as exc:
        return {"present": True, "error": str(exc)}
    return {
        "present": True,
        "path": str(auth_json_path()),
        "scope_key": scope_key,
        "email": entry.get("email"),
        "user_id": entry.get("user_id") or entry.get("principal_id"),
        "team_id": entry.get("team_id"),
        "expires_at": entry.get("expires_at"),
        "auth_mode": entry.get("auth_mode"),
    }


def _parse_dt(value: str) -> datetime:
    """解析常见 ISO8601 / RFC3339 时间。"""
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    # 兼容纳秒：截到微秒
    if "." in text:
        head, rest = text.split(".", 1)
        frac = ""
        tz = ""
        for i, ch in enumerate(rest):
            if ch.isdigit():
                frac += ch
            else:
                tz = rest[i:]
                break
        frac = (frac + "000000")[:6]
        text = f"{head}.{frac}{tz}"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)
