#!/usr/bin/env bash
# 一键部署脚本（在 Windows Git Bash 中执行）
# 用法: bash deploy.sh
set -e

HOST="192.168.3.29"
USER="gfdr"
KEY="$HOME/.ssh/id_ed25519"
DIR="$(cd "$(dirname "$0")" && pwd)"

echo "[1/4] 上传程序文件..."
ssh -i "$KEY" -o StrictHostKeyChecking=no "$USER@$HOST" "mkdir -p ~/surveillance/logs"
scp -i "$KEY" -o StrictHostKeyChecking=no \
  "$DIR/app.py" "$DIR/config.ini" "$USER@$HOST:~/surveillance/"

echo "[2/4] 安装 ffmpeg（如已安装会跳过）..."
ssh -i "$KEY" "$USER@$HOST" \
  "command -v ffmpeg >/dev/null || (echo 'SUDO_PASSWORD_HERE' | sudo -S DEBIAN_FRONTEND=noninteractive apt-get install -y ffmpeg)"

echo "[3/4] 安装并启用 systemd 服务..."
scp -i "$KEY" "$DIR/surveillance.service" "$USER@$HOST:/tmp/surveillance.service"
ssh -i "$KEY" "$USER@$HOST" "
  echo 'SUDO_PASSWORD_HERE' | sudo -S sh -c '
    cp /tmp/surveillance.service /etc/systemd/system/surveillance.service &&
    systemctl daemon-reload &&
    systemctl enable surveillance &&
    systemctl restart surveillance
  '
"

echo "[4/4] 检查服务状态..."
ssh -i "$KEY" "$USER@$HOST" "systemctl status surveillance --no-pager | head -12"
echo ""
echo "完成！浏览器访问: http://$HOST:8080"
