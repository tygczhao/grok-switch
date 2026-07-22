# grok-switch

Grok Build CLI 多账号切换与额度查看工具，带 TUI。

## 功能

- **多账号托管**：把多个 Grok 登录凭证保存在 `~/.grok-switch/`，避免 `grok login` 覆盖丢失
- **一键切换**：把选中账号写回 `~/.grok/auth.json`（Grok 支持 hot reload）
- **第三方 API**：配置 `base_url` + `api_key`（OpenAI 兼容），切换时写入 `~/.grok/config.toml`
- **额度查看**：周额度（`/v1/billing?format=credits`）+ 月额度（`/v1/billing`），含已用/剩余百分比
- **TUI + CLI**：交互界面与脚本友好的子命令

## 一键安装

```bash
curl -fsSL https://raw.githubusercontent.com/tygczhao/grok-switch/main/install.sh | bash
```

脚本会自动：

1. 检测 Python（≥3.10）
2. 安装 `uv`（若缺失）
3. 用 `uv tool install` 装到 `~/.local/bin`（失败则回退 pipx / pip --user）

验证：

```bash
grok-switch --version
```

若提示找不到命令，把 `~/.local/bin` 加入 PATH：

```bash
echo 'export PATH="$HOME/.local/bin:$PATH"' >> ~/.bashrc
source ~/.bashrc
```

### 更新 / 重装

```bash
curl -fsSL https://raw.githubusercontent.com/tygczhao/grok-switch/main/install.sh | bash
# 或
uv tool upgrade grok-switch
uv tool install git+https://github.com/tygczhao/grok-switch.git --force
```

### 其它安装方式

```bash
# uv（推荐）
uv tool install git+https://github.com/tygczhao/grok-switch.git

# pipx
pipx install git+https://github.com/tygczhao/grok-switch.git

# 从源码开发
git clone https://github.com/tygczhao/grok-switch.git
cd grok-switch
uv tool install -e .
```

可选环境变量（给 install.sh）：

| 变量 | 说明 | 默认 |
|------|------|------|
| `GROK_SWITCH_REF` | 分支或 tag | `main` |
| `GROK_SWITCH_REPO` | 仓库 URL | 本仓库 |
| `GROK_SWITCH_FORCE` | `1` 强制重装 | `0` |

```bash
GROK_SWITCH_REF=main curl -fsSL https://raw.githubusercontent.com/tygczhao/grok-switch/main/install.sh | bash
```

## 快速开始

```bash
# 1) 导入当前已登录账号
grok-switch import --alias main

# 2) 登录第二个账号并导入（会先自动备份当前号）
grok-switch login --alias work
# SSH / 无浏览器：
grok-switch login --device --alias work

# 3) 添加第三方 API（OpenAI 兼容）
grok-switch add-api \
  --alias openrouter \
  --base-url https://openrouter.ai/api/v1 \
  --api-key sk-or-... \
  --model grok-4.5 \
  --activate

# 4) 打开 TUI
grok-switch

# 或命令行切换
grok-switch list --refresh
grok-switch use work          # 切回 OAuth
grok-switch use openrouter    # 切到第三方 API
grok-switch status
```

### 第三方 API 说明

| 项 | 行为 |
|----|------|
| 添加 | `add-api` 或 TUI 按 `p` |
| 切换 | 写入 `~/.grok/config.toml`：`[endpoints].models_base_url` + `[model.grok-switch-proxy]` |
| 切回 OAuth | 撤销上述覆盖，恢复 `auth.json` |
| 备份 | 首次修改 config 前备份到 `~/.grok-switch/config.toml.backup` |
| 额度 | 无官方周/月额度；`refresh` 会探测 `{base_url}/models` 连通性 |

`base_url` 需指向 **OpenAI 兼容** 根路径（通常以 `/v1` 结尾）。

## TUI 快捷键

| 按键 | 动作 |
|------|------|
| `↑` `↓` / `j` `k` | 移动光标 |
| `Enter` | 切换到选中账号 |
| `r` | 刷新全部账号额度 |
| `i` | 导入当前 `~/.grok/auth.json` |
| `l` | OAuth 登录新账号 |
| `d` | 设备码登录新账号 |
| `p` | 添加第三方 API |
| `n` | 设置别名 |
| `x` | 删除本地快照 |
| `q` | 退出 |

## CLI 子命令

```text
grok-switch                 # TUI
grok-switch tui
grok-switch list [--refresh]
grok-switch import [--alias NAME]
grok-switch login [--device] [--alias NAME]
grok-switch add-api --base-url URL --api-key KEY [--alias NAME] [--model ID] [--activate]
grok-switch use <id|email|alias>
grok-switch refresh [target]
grok-switch rename <target> <alias>
grok-switch remove <target>
grok-switch status
```

## 数据位置

| 路径 | 说明 |
|------|------|
| `~/.grok/auth.json` | Grok CLI 当前活动凭证（本工具切换时写入） |
| `~/.grok-switch/accounts/*.json` | 多账号快照（含 token，权限 600） |
| `~/.grok-switch/state.json` | 当前活动账号 id |

可用环境变量覆盖：

- `GROK_HOME` / `GROK_AUTH_PATH` — 与官方 Grok CLI 一致
- `GROK_SWITCH_HOME` — 本工具数据目录（默认 `~/.grok-switch`）

## 工作原理

1. **导入**：读取活动 `auth.json`，按 `user_id` / `email` 去重后存入仓库  
2. **登录新号**：先把旧号导入仓库 → 运行 `grok login` → 再导入新号  
3. **自动同步**：启动 / list / refresh / status 时对比 `~/.grok/auth.json` 与仓库快照；若外部 `grok login` 换了 token，自动更新对应账号（不再继续用废票）  
4. **切换**：可选 OIDC refresh → 原子写回 `auth.json`  
5. **额度**（两路合并）：
   - **周**：`GET .../v1/billing?format=credits` → `creditUsagePercent` + `currentPeriod(WEEKLY)`
   - **月**：`GET .../v1/billing` → `monthlyLimit` / `used`，剩余 = 上限 − 已用
   - 展示同时包含**已用百分比**与**剩余百分比**（用量为 0 时显示 `0%`，不会变成 `-`）

## 注意

- 本工具只管理**本地凭证快照**，删除账号不会远程注销
- refresh token 轮换后会自动回写仓库；请勿手工复制过期的账号 JSON
- 正在运行的 `grok` 会话会在下一次 API 请求时使用新凭证（hot reload）
- 请勿把 `~/.grok-switch/` 提交到 Git 或同步到不可信位置

## License

MIT
