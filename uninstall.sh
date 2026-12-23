#!/usr/bin/env bash
# One-click uninstall: removes containers, images, project files and data.
set -uo pipefail
INSTALL_DIR="$(cd "$(dirname "$0")" && pwd)"
echo "将卸载 Telegram 挂机版：停止并删除容器、镜像、项目文件和账号数据。"
echo "目录: $INSTALL_DIR"
read -r -p "确认卸载请输入 yes: " CONFIRM
if [ "$CONFIRM" != "yes" ]; then
  echo "已取消。"
  exit 0
fi
cd "$INSTALL_DIR" 2>/dev/null || true
if command -v docker >/dev/null 2>&1; then
  docker compose down -v --rmi all --remove-orphans 2>/dev/null || true
  docker image rm -f ghcr.io/psen888/telegram-keepalive-web:latest 2>/dev/null || true
  docker images --format '{{.Repository}}:{{.Tag}} {{.ID}}' 2>/dev/null | grep -i telegram-keepalive | awk '{print $2}' | xargs -r docker image rm -f 2>/dev/null || true
fi
read -r -p "同时卸载 Docker 和 git 依赖吗？(y/N): " PURGE
if [ "$PURGE" = "y" ] || [ "$PURGE" = "Y" ]; then
  systemctl stop docker 2>/dev/null || true
  if command -v apt-get >/dev/null 2>&1; then
    export DEBIAN_FRONTEND=noninteractive
    apt-get purge -y -qq docker.io docker-compose-v2 docker-compose-plugin docker-compose git 2>/dev/null || true
    apt-get autoremove -y -qq 2>/dev/null || true
  elif command -v dnf >/dev/null 2>&1; then
    dnf remove -y docker docker-compose-plugin git 2>/dev/null || true
  elif command -v yum >/dev/null 2>&1; then
    yum remove -y docker docker-compose-plugin git 2>/dev/null || true
  fi
  rm -rf /var/lib/docker /var/lib/containerd /etc/docker 2>/dev/null || true
  rm -f /usr/local/lib/docker/cli-plugins/docker-compose 2>/dev/null || true
fi
cd /
case "$INSTALL_DIR" in
  *telegram-keepalive-web*)
    rm -rf "$INSTALL_DIR"
    ;;
  *)
    echo "目录名不匹配，未删除文件: $INSTALL_DIR" >&2
    ;;
esac
echo "卸载完成。"
