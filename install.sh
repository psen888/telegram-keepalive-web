#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"

if ! command -v docker >/dev/null 2>&1 || ! docker compose version >/dev/null 2>&1; then
  echo "未检测到 Docker / Docker Compose，尝试自动安装..."
  if command -v apt-get >/dev/null 2>&1; then
    export DEBIAN_FRONTEND=noninteractive
    if [ -z "$(find /var/lib/apt/lists -maxdepth 1 -name '*_Packages*' -mmin -120 2>/dev/null | head -1)" ]; then
      apt-get update -qq
    fi
    apt-get install -y -qq --no-install-recommends docker.io docker-cli || apt-get install -y -qq --no-install-recommends docker.io || true
    apt-get install -y -qq --no-install-recommends docker-compose-v2 2>/dev/null || apt-get install -y -qq --no-install-recommends docker-compose 2>/dev/null || true
  elif command -v dnf >/dev/null 2>&1; then
    dnf install -y docker docker-compose-plugin || dnf install -y docker
  elif command -v yum >/dev/null 2>&1; then
    yum install -y docker docker-compose-plugin || yum install -y docker
  else
    echo "不支持自动安装此系统，请手动安装 Docker 和 Docker Compose 插件后重试。" >&2
    exit 1
  fi
  if ! command -v docker >/dev/null 2>&1; then
    echo "包管理器安装 Docker 失败，尝试官方安装脚本..."
    curl -fsSL https://get.docker.com | sh || true
  fi
  systemctl enable --now docker 2>/dev/null || service docker start 2>/dev/null || true
  if command -v docker >/dev/null 2>&1 && ! docker compose version >/dev/null 2>&1; then
    echo "下载官方 compose 插件..."
    ARCH="$(uname -m)"
    mkdir -p /usr/local/lib/docker/cli-plugins
    curl -fsSL "https://github.com/docker/compose/releases/latest/download/docker-compose-linux-$ARCH" -o /usr/local/lib/docker/cli-plugins/docker-compose && chmod +x /usr/local/lib/docker/cli-plugins/docker-compose || true
  fi
fi
if ! command -v docker >/dev/null 2>&1; then
  echo "Docker 安装失败，请手动安装后重试。" >&2
  exit 1
fi
if ! docker compose version >/dev/null 2>&1; then
  echo "未检测到 docker compose 插件，请手动安装 docker-compose-v2 后重试。" >&2
  exit 1
fi

random_secret() {
  if command -v openssl >/dev/null 2>&1; then
    openssl rand -hex 24
  else
    head -c 24 /dev/urandom | od -An -tx1 | tr -d ' \n'
  fi
}

if [ -f .env ]; then
  echo "检测到已有 .env，保留原配置，不覆盖。"
  GENERATED_PASSWORD=""
else
  read -r -p "请输入 TG_API_ID（数字）: " TG_API_ID
  case "$TG_API_ID" in
    ''|*[!0-9]*) echo "TG_API_ID 必须是数字。" >&2; exit 1 ;;
  esac
  read -r -s -p "请输入 TG_API_HASH（输入不显示）: " TG_API_HASH
  echo
  if [ -z "$TG_API_HASH" ]; then
    echo "TG_API_HASH 不能为空。" >&2
    exit 1
  fi
  read -r -s -p "请设置管理员密码（至少 12 位，输入不显示；直接回车随机生成）: " ADMIN_PASSWORD_INPUT
  echo
  CUSTOM_PASSWORD=0
  if [ -n "$ADMIN_PASSWORD_INPUT" ]; then
    if [ "${#ADMIN_PASSWORD_INPUT}" -lt 12 ]; then
      echo "管理员密码至少 12 位。" >&2; exit 1
    fi
    read -r -s -p "请再次输入管理员密码确认: " ADMIN_PASSWORD_CONFIRM
    echo
    if [ "$ADMIN_PASSWORD_INPUT" != "$ADMIN_PASSWORD_CONFIRM" ]; then
      echo "两次输入的管理员密码不一致。" >&2; exit 1
    fi
    CUSTOM_PASSWORD=1
  fi
  GENERATED_PASSWORD="$(random_secret)"
  if [ "$CUSTOM_PASSWORD" = "1" ]; then GENERATED_PASSWORD="$ADMIN_PASSWORD_INPUT"; fi
  COOKIE_SECRET="$(random_secret)$(random_secret)"
  read -r -p "请设置访问端口（直接回车默认 8080）: " HOST_PORT_INPUT
  HOST_PORT="${HOST_PORT_INPUT:-8080}"
  case "$HOST_PORT" in
    ''|*[!0-9]*) echo "端口必须是数字。" >&2; exit 1 ;;
  esac
  if [ "$HOST_PORT" -lt 1 ] || [ "$HOST_PORT" -gt 65535 ]; then
    echo "端口需在 1-65535 之间。" >&2; exit 1
  fi
  umask 077
  cat > .env <<EOF
TG_API_ID=$TG_API_ID
TG_API_HASH=$TG_API_HASH
ADMIN_PASSWORD=$GENERATED_PASSWORD
COOKIE_SECRET=$COOKIE_SECRET
COOKIE_SECURE=0
COOLDOWN_SECONDS=60
MAX_TRIGGERS_PER_HOUR=10
PORT=8080
HOST_PORT=$HOST_PORT
EOF
  chmod 600 .env
  echo "已生成 .env（权限 600）。"
fi

mkdir -p data/sessions
chmod 700 data data/sessions 2>/dev/null || true

if docker compose pull 2>/dev/null; then
  docker compose up -d
else
  echo "预构建镜像拉取失败，改为本地构建..."
  docker compose up -d --build
fi

echo
SHOW_PORT="$(grep -E '^HOST_PORT=' .env 2>/dev/null | cut -d= -f2)"
echo "启动完成。浏览器打开 http://你的VPS_IP:${SHOW_PORT:-8080} 即可访问（公网 HTTP 明文，请用强管理员密码，长期建议域名 + HTTPS 反向代理）。"
if [ -n "${GENERATED_PASSWORD:-}" ] && [ "${CUSTOM_PASSWORD:-0}" != "1" ]; then
  echo "管理员密码（随机生成，只显示这一次，请保存好）: $GENERATED_PASSWORD"
fi
echo "查看日志: docker compose logs -f"
