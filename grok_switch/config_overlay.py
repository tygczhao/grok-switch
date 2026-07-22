"""向 ~/.grok/config.toml 注入/撤销第三方 API 配置。

Grok 凭证优先级（高→低）：
  1. [model.<id>] 的 api_key / env_key
  2. 登录 session（auth.json）
  3. 环境变量 XAI_API_KEY

切换到第三方 API 时：
  - 设置 [endpoints].models_base_url = base_url（强制走 API Key 鉴权）
  - 写入 [model.grok-switch-proxy] 的 base_url + api_key
  - 把 [models].default 指到该代理模型

撤销时按 config_overlay_state.json 恢复被改动的字段。
重写 TOML 会丢失注释；首次修改前备份到 ~/.grok-switch/config.toml.backup。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .paths import (
    GROK_SWITCH_PROXY_MODEL_ID,
    config_overlay_state_path,
    config_toml_path,
    switch_home,
)

try:
    import tomllib  # py3.11+
except ModuleNotFoundError:  # pragma: no cover
    tomllib = None  # type: ignore


class ConfigOverlayError(RuntimeError):
    """配置覆盖失败。"""


def apply_api_profile(
    *,
    base_url: str,
    api_key: str,
    model: str = "",
    api_backend: str = "chat_completions",
    profile_name: str = "",
    context_window: int = 128000,
) -> Path:
    """把第三方 API 配置写入 config.toml。"""
    base_url = _normalize_base_url(base_url)
    if not base_url:
        raise ConfigOverlayError("base_url 不能为空")
    if not api_key:
        raise ConfigOverlayError("api_key 不能为空")

    path = config_toml_path()
    _ensure_backup(path)

    data = _load_toml(path)
    state = _load_overlay_state()

    # 首次注入时记录原值，便于回滚
    if not state.get("active"):
        state["previous"] = {
            "endpoints_models_base_url": _dig(data, "endpoints", "models_base_url"),
            "models_default": _dig(data, "models", "default"),
            "proxy_model_existed": GROK_SWITCH_PROXY_MODEL_ID
            in _as_dict(data.get("model")),
            "proxy_model_prev": _as_dict(data.get("model")).get(GROK_SWITCH_PROXY_MODEL_ID),
        }

    endpoints = _as_dict(data.get("endpoints"))
    data["endpoints"] = endpoints
    endpoints["models_base_url"] = base_url

    models = _as_dict(data.get("models"))
    data["models"] = models

    model_table = _as_dict(data.get("model"))
    data["model"] = model_table

    # 上游真实 model id；未指定时尽量沿用当前 default 或 grok-4.5
    current_default = str(models.get("default") or "")
    if current_default == GROK_SWITCH_PROXY_MODEL_ID:
        # 已在代理模式，沿用 state 里的 upstream
        upstream_model = (model or state.get("upstream_model") or "grok-4.5").strip()
    else:
        upstream_model = (model or current_default or "grok-4.5").strip()

    model_table[GROK_SWITCH_PROXY_MODEL_ID] = {
        "model": upstream_model,
        "name": profile_name or f"Switch: {upstream_model}",
        "description": "Managed by grok-switch (third-party API)",
        "base_url": base_url,
        "api_key": api_key,
        "api_backend": api_backend or "chat_completions",
        "context_window": int(context_window),
    }
    # 切到代理模型，确保请求走我们注入的 base_url/api_key
    models["default"] = GROK_SWITCH_PROXY_MODEL_ID

    _write_toml(path, data)

    state["active"] = True
    state["profile_name"] = profile_name
    state["base_url"] = base_url
    state["upstream_model"] = upstream_model
    state["updated_at"] = datetime.now(timezone.utc).isoformat()
    state["api_key_hint"] = _key_hint(api_key)
    _save_overlay_state(state)
    return path


def clear_api_overlay() -> Path | None:
    """撤销第三方 API 覆盖，恢复注入前字段。"""
    path = config_toml_path()
    state = _load_overlay_state()
    if not state.get("active"):
        return None

    data = _load_toml(path)
    prev = state.get("previous") or {}

    # endpoints.models_base_url
    endpoints = _as_dict(data.get("endpoints"))
    if endpoints:
        old = prev.get("endpoints_models_base_url")
        if old is None:
            endpoints.pop("models_base_url", None)
        else:
            endpoints["models_base_url"] = old
        if endpoints:
            data["endpoints"] = endpoints
        else:
            data.pop("endpoints", None)

    # models.default
    models = _as_dict(data.get("models"))
    if models:
        old_default = prev.get("models_default")
        if old_default is None:
            if models.get("default") == GROK_SWITCH_PROXY_MODEL_ID:
                models.pop("default", None)
        else:
            models["default"] = old_default
        if models:
            data["models"] = models
        else:
            data.pop("models", None)

    # proxy model section
    model_table = _as_dict(data.get("model"))
    if model_table:
        if prev.get("proxy_model_existed") and prev.get("proxy_model_prev") is not None:
            model_table[GROK_SWITCH_PROXY_MODEL_ID] = prev["proxy_model_prev"]
        else:
            model_table.pop(GROK_SWITCH_PROXY_MODEL_ID, None)
        if model_table:
            data["model"] = model_table
        else:
            data.pop("model", None)

    _write_toml(path, data)
    state["active"] = False
    state["cleared_at"] = datetime.now(timezone.utc).isoformat()
    _save_overlay_state(state)
    return path


def overlay_status() -> dict[str, Any]:
    """当前覆盖状态（脱敏）。"""
    state = _load_overlay_state()
    return {
        "active": bool(state.get("active")),
        "profile_name": state.get("profile_name"),
        "base_url": state.get("base_url"),
        "upstream_model": state.get("upstream_model"),
        "api_key_hint": state.get("api_key_hint"),
        "updated_at": state.get("updated_at"),
    }


# ---------- 内部：读写 ----------

def _load_toml(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    if tomllib is None:
        raise ConfigOverlayError("当前 Python 缺少 tomllib，需要 3.11+")
    try:
        return tomllib.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise ConfigOverlayError(f"解析 {path} 失败: {exc}") from exc


def _write_toml(path: Path, data: dict[str, Any]) -> None:
    text = _dumps_toml(data)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".config.toml.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            if not text.endswith("\n"):
                f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _ensure_backup(path: Path) -> None:
    """首次修改前备份一份完整 config.toml。"""
    if not path.exists():
        return
    switch_home().mkdir(parents=True, exist_ok=True)
    backup = switch_home() / "config.toml.backup"
    if not backup.exists():
        shutil.copy2(path, backup)


def _load_overlay_state() -> dict[str, Any]:
    p = config_overlay_state_path()
    if not p.exists():
        return {"active": False}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"active": False}


def _save_overlay_state(state: dict[str, Any]) -> None:
    p = config_overlay_state_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".overlay.", dir=str(p.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, p)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _dig(data: dict[str, Any], *keys: str) -> Any:
    cur: Any = data
    for k in keys:
        if not isinstance(cur, dict) or k not in cur:
            return None
        cur = cur[k]
    return cur


def _as_dict(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, dict) else {}


def _normalize_base_url(url: str) -> str:
    return (url or "").strip().rstrip("/")


def _key_hint(api_key: str) -> str:
    if len(api_key) <= 8:
        return "***"
    return f"{api_key[:4]}…{api_key[-4:]}"


# ---------- TOML 序列化（支持 array of tables） ----------

def _dumps_toml(data: dict[str, Any]) -> str:
    """把嵌套 dict 写成 TOML（支持 [[a.b]] 数组表）。"""
    lines: list[str] = [
        "# Rewritten by grok-switch when switching third-party API profiles.",
        "# Comments may be lost; backup: ~/.grok-switch/config.toml.backup",
        "",
    ]
    _dump_table(lines, data, path_keys=[])
    return "\n".join(lines).rstrip() + "\n"


def _dump_table(lines: list[str], table: dict[str, Any], path_keys: list[str]) -> None:
    # 分类：简单值 / 子表 / 数组表
    simple: dict[str, Any] = {}
    subtables: dict[str, dict[str, Any]] = {}
    aot: dict[str, list[dict[str, Any]]] = {}  # array of tables

    for k, v in table.items():
        if isinstance(v, dict):
            subtables[k] = v
        elif isinstance(v, list) and v and all(isinstance(i, dict) for i in v):
            aot[k] = v
        else:
            simple[k] = v

    # 非根表需要 header
    if path_keys:
        lines.append(f"[{'.'.join(_fmt_key(k) for k in path_keys)}]")
    for k in sorted(simple.keys()):
        lines.append(f"{_fmt_key(k)} = {_fmt_value(simple[k])}")
    if path_keys or simple:
        lines.append("")

    # 子表（纯 table）
    for k in sorted(subtables.keys()):
        _dump_table(lines, subtables[k], path_keys + [k])

    # 数组表 [[path.key]]
    for k in sorted(aot.keys()):
        for item in aot[k]:
            header = ".".join(_fmt_key(x) for x in path_keys + [k])
            lines.append(f"[[{header}]]")
            # 数组表项内再分简单/嵌套
            item_simple = {ik: iv for ik, iv in item.items() if not isinstance(iv, dict)}
            item_nested = {ik: iv for ik, iv in item.items() if isinstance(iv, dict)}
            for ik in sorted(item_simple.keys()):
                lines.append(f"{_fmt_key(ik)} = {_fmt_value(item_simple[ik])}")
            lines.append("")
            for ik in sorted(item_nested.keys()):
                _dump_table(lines, item_nested[ik], path_keys + [k, ik])


def _fmt_key(key: str) -> str:
    if re.fullmatch(r"[A-Za-z0-9_-]+", str(key)):
        return str(key)
    return json.dumps(str(key), ensure_ascii=False)


def _fmt_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    if isinstance(value, float):
        return repr(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, list):
        return "[ " + ", ".join(_fmt_value(x) for x in value) + " ]"
    if isinstance(value, dict):
        inner = ", ".join(f"{_fmt_key(k)} = {_fmt_value(v)}" for k, v in value.items())
        return "{ " + inner + " }"
    return json.dumps(str(value), ensure_ascii=False)
