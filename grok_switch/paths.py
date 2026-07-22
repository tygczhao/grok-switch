"""路径与环境常量。

说明：
- Grok CLI 默认把活动凭证写在 ~/.grok/auth.json（或 GROK_AUTH_PATH / GROK_HOME 覆盖）。
- 本工具额外在 ~/.grok-switch/ 下保存多账号快照，避免 grok login 覆盖时丢失其它账号。
"""

from __future__ import annotations

import os
from pathlib import Path


def grok_home() -> Path:
    """返回 Grok CLI 主目录（默认为 ~/.grok）。"""
    env = os.environ.get("GROK_HOME")
    if env:
        return Path(env).expanduser()
    return Path.home() / ".grok"


def auth_json_path() -> Path:
    """返回当前 Grok 活动凭证文件路径。

    优先级：GROK_AUTH_PATH > $GROK_HOME/auth.json > ~/.grok/auth.json
    """
    env = os.environ.get("GROK_AUTH_PATH")
    if env:
        return Path(env).expanduser()
    return grok_home() / "auth.json"


def switch_home() -> Path:
    """返回本工具的数据目录。"""
    env = os.environ.get("GROK_SWITCH_HOME")
    if env:
        return Path(env).expanduser()
    return Path.home() / ".grok-switch"


def accounts_dir() -> Path:
    """多账号快照目录。"""
    return switch_home() / "accounts"


def state_path() -> Path:
    """全局状态（当前活动账号 id 等）。"""
    return switch_home() / "state.json"


def config_toml_path() -> Path:
    """Grok CLI 主配置文件。"""
    return grok_home() / "config.toml"


def config_overlay_state_path() -> Path:
    """第三方 API 覆盖 config.toml 时的回滚状态。"""
    return switch_home() / "config_overlay_state.json"


# 注入到 config.toml 的代理模型 id（避免与用户已有 model 段冲突时仍可定位）
GROK_SWITCH_PROXY_MODEL_ID = "grok-switch-proxy"

# 默认 CLI 聊天代理与 OIDC 参数（与官方 Grok Build 一致）
# 月额度：默认 GET 此 URL
# 周额度：追加 ?format=credits（见 billing.py）
DEFAULT_BILLING_URL = "https://cli-chat-proxy.grok.com/v1/billing"
DEFAULT_OIDC_ISSUER = "https://auth.x.ai"
DEFAULT_OIDC_CLIENT_ID = "b1a00492-073a-47ea-816f-4c329264a828"
