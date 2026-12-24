#!/usr/bin/env bash
# One-click deploy / update. Usage:
#   bash deploy.sh [repo_url] [install_dir]
set -euo pipefail
REPO_URL="${1:-https://github.com/psen888/telegram-keepalive-web.git}"
INSTALL_DIR="${2:-$HOME/telegram-keepalive-web}"
if ! command -v git >/dev/null 2>&1; then
  echo "未检测到 git，尝试自动安装..."
  if command -v apt-get >/dev/null 2>&1; then
    export DEBIAN_FRONTEND=noninteractive
    apt-get update -qq && apt-get install -y -qq --no-install-recommends git curl ca-certificates
  elif command -v dnf >/dev/null 2>&1; then
    dnf install -y git curl ca-certificates
  elif command -v yum >/dev/null 2>&1; then
    yum install -y git curl ca-certificates
  elif command -v apk >/dev/null 2>&1; then
    apk add --no-cache git curl ca-certificates bash
  fi
fi
if ! command -v git >/dev/null 2>&1; then
  echo "git 安装失败，请手动安装 git 后重试。" >&2; exit 1
fi
if [ -d "$INSTALL_DIR/.git" ]; then
  echo "检测到已有安装，拉取最新代码（.env 和 data 不会被覆盖）..."
  if ! git -C "$INSTALL_DIR" pull --ff-only </dev/null; then
    echo "历史已分叉，自动重置到最新 main（.env 和 data 保留）..."
    git -C "$INSTALL_DIR" fetch origin main </dev/null
    git -C "$INSTALL_DIR" reset --hard origin/main </dev/null
  fi
else
  git clone --depth 1 "$REPO_URL" "$INSTALL_DIR" </dev/null
fi
cd "$INSTALL_DIR"
echo "开始安装..."
if { exec 3</dev/tty; } 2>/dev/null; then
  bash install.sh <&3
else
  bash install.sh
fi
