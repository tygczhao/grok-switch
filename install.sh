#!/usr/bin/env bash
# grok-switch 一键安装脚本
#
# 用法：
#   curl -fsSL https://raw.githubusercontent.com/tygczhao/grok-switch/main/install.sh | bash
#
# 环境变量（可选）：
#   GROK_SWITCH_REPO   覆盖仓库地址（默认本仓库）
#   GROK_SWITCH_REF    安装分支/tag（默认 main）
#   GROK_SWITCH_FORCE  设为 1 时强制重装

set -euo pipefail

REPO="${GROK_SWITCH_REPO:-https://github.com/tygczhao/grok-switch.git}"
REF="${GROK_SWITCH_REF:-main}"
FORCE="${GROK_SWITCH_FORCE:-0}"
BIN_NAME="grok-switch"
LOCAL_BIN="${HOME}/.local/bin"

# 终端颜色（非 TTY 时降级）
if [[ -t 1 ]]; then
  C_INFO='\033[1;34m'
  C_OK='\033[1;32m'
  C_WARN='\033[1;33m'
  C_ERR='\033[1;31m'
  C_RST='\033[0m'
else
  C_INFO=''; C_OK=''; C_WARN=''; C_ERR=''; C_RST=''
fi

info()  { printf "${C_INFO}==>${C_RST} %s\n" "$*"; }
ok()    { printf "${C_OK}OK${C_RST}  %s\n" "$*"; }
warn()  { printf "${C_WARN}!!${C_RST}  %s\n" "$*"; }
die()   { printf "${C_ERR}ERROR${C_RST} %s\n" "$*" >&2; exit 1; }

need_cmd() {
  command -v "$1" >/dev/null 2>&1
}

# ---------- 前置检查 ----------
info "安装 grok-switch（ref=${REF}）"

if ! need_cmd python3; then
  die "需要 python3（建议 3.10+），请先安装 Python"
fi

PY_VER="$(python3 -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")' 2>/dev/null || true)"
if [[ -n "${PY_VER}" ]]; then
  # 粗略校验：主.次 版本号
  major="${PY_VER%%.*}"
  minor="${PY_VER#*.}"
  if (( major < 3 || (major == 3 && minor < 10) )); then
    die "需要 Python >= 3.10，当前为 ${PY_VER}"
  fi
  ok "Python ${PY_VER}"
fi

# ---------- 确保 ~/.local/bin 在 PATH 提示里 ----------
ensure_local_bin_hint() {
  mkdir -p "${LOCAL_BIN}"
  case ":${PATH}:" in
    *":${LOCAL_BIN}:"*) ;;
    *)
      warn "${LOCAL_BIN} 不在 PATH 中"
      echo "    请把下面一行加入 ~/.bashrc 或 ~/.zshrc 后重新打开终端："
      echo "      export PATH=\"\$HOME/.local/bin:\$PATH\""
      ;;
  esac
}

# ---------- 安装 uv（优先） ----------
install_uv_if_needed() {
  if need_cmd uv; then
    ok "已检测到 uv: $(command -v uv)"
    return 0
  fi
  info "未找到 uv，正在安装 uv…"
  if need_cmd curl; then
    curl -LsSf https://astral.sh/uv/install.sh | sh
  elif need_cmd wget; then
    wget -qO- https://astral.sh/uv/install.sh | sh
  else
    die "需要 curl 或 wget 来安装 uv"
  fi
  # 新装 uv 通常在 ~/.local/bin 或 ~/.cargo/bin
  export PATH="${HOME}/.local/bin:${HOME}/.cargo/bin:${PATH}"
  if ! need_cmd uv; then
    die "uv 安装后仍不可用，请手动安装: https://docs.astral.sh/uv/"
  fi
  ok "uv 安装完成: $(command -v uv)"
}

# ---------- 用 uv tool 安装（首选路径） ----------
install_with_uv() {
  local git_url="${REPO}@${REF}"
  # uv 支持 git+https://...@ref 与 git+ssh
  if [[ "${REPO}" == git+* ]]; then
    git_url="${REPO}"
  elif [[ "${REPO}" == http*://* ]]; then
    git_url="git+${REPO}@${REF}"
  else
    git_url="git+${REPO}@${REF}"
  fi

  info "使用 uv tool 安装: ${git_url}"
  local args=(tool install "${git_url}")
  if [[ "${FORCE}" == "1" ]]; then
    args+=(--force)
  fi
  # 已安装时默认 force，避免「已存在」中断一键脚本
  if uv tool list 2>/dev/null | grep -qE "^${BIN_NAME} "; then
    args+=(--force)
    info "检测到已安装，执行强制更新…"
  fi
  uv "${args[@]}"
}

# ---------- 回退：pipx ----------
install_with_pipx() {
  if ! need_cmd pipx; then
    return 1
  fi
  local git_url="git+${REPO}@${REF}"
  if [[ "${REPO}" == git+* ]]; then
    git_url="${REPO}"
  elif [[ "${REPO}" != http*://* ]]; then
    git_url="git+https://github.com/tygczhao/grok-switch.git@${REF}"
  else
    git_url="git+${REPO}@${REF}"
  fi
  info "使用 pipx 安装: ${git_url}"
  if pipx list 2>/dev/null | grep -qi "${BIN_NAME}"; then
    pipx reinstall "${BIN_NAME}" 2>/dev/null || pipx install --force "${git_url}"
  else
    pipx install "${git_url}"
  fi
}

# ---------- 回退：pip --user ----------
install_with_pip_user() {
  info "使用 python3 -m pip --user 安装（最后回退）"
  local git_url="git+${REPO}@${REF}"
  if [[ "${REPO}" == http*://* ]]; then
    git_url="git+${REPO}@${REF}"
  fi
  python3 -m pip install --user --upgrade "${git_url}"
  export PATH="${LOCAL_BIN}:$(python3 -m site --user-base)/bin:${PATH}"
}

# ---------- 主流程 ----------
ensure_local_bin_hint

INSTALLED=0
if install_uv_if_needed; then
  if install_with_uv; then
    INSTALLED=1
  else
    warn "uv tool 安装失败，尝试其它方式…"
  fi
fi

if [[ "${INSTALLED}" -eq 0 ]]; then
  if install_with_pipx; then
    INSTALLED=1
  fi
fi

if [[ "${INSTALLED}" -eq 0 ]]; then
  if install_with_pip_user; then
    INSTALLED=1
  fi
fi

if [[ "${INSTALLED}" -eq 0 ]]; then
  die "所有安装方式均失败。可手动执行: uv tool install git+${REPO}@${REF}"
fi

# 验证
export PATH="${LOCAL_BIN}:${PATH}"
if need_cmd "${BIN_NAME}"; then
  ok "安装成功: $(command -v "${BIN_NAME}")"
  "${BIN_NAME}" --version || true
else
  warn "命令已安装，但当前 shell 找不到 ${BIN_NAME}"
  warn "请执行: export PATH=\"\$HOME/.local/bin:\$PATH\" 后重试"
fi

cat <<EOF

下一步：
  ${BIN_NAME} import --alias main   # 导入当前 grok 登录
  ${BIN_NAME}                       # 打开 TUI
  ${BIN_NAME} list --refresh        # 查看周/月额度

更新：
  curl -fsSL https://raw.githubusercontent.com/tygczhao/grok-switch/main/install.sh | bash
  # 或: uv tool upgrade ${BIN_NAME}
  # 或: uv tool install git+${REPO}@${REF} --force

EOF
