#!/usr/bin/env bash
# 一键启动脚本（Linux / Docker / Termux / 云主机通用）
#
#   ./start.sh          启动机器人
#   ./start.sh check    自检配置与连通性
#   ./start.sh ids      抓自己的 chat_id
#   ./start.sh bg       后台运行（日志写 logs/bot.log，pid 写 .bot.pid）
#   ./start.sh stop     停止后台实例
#   ./start.sh status   看后台是否在跑

set -u
cd "$(dirname "$0")" || exit 1

MODE="${1:-run}"
PY="${PYTHON:-python3}"

if ! command -v "$PY" >/dev/null 2>&1; then
  echo "找不到 $PY。请先装 Python 3.8+（Debian/Ubuntu: apt install -y python3）" >&2
  exit 1
fi

if [ ! -f .env ]; then
  echo "缺少 .env。先执行： cp .env.example .env  然后填 4 个必填项。" >&2
  exit 1
fi

mkdir -p logs

case "$MODE" in
  run)
    exec "$PY" -u bot.py
    ;;
  check|--check)
    exec "$PY" -u bot.py --check
    ;;
  ids|--ids)
    exec "$PY" -u bot.py --dump-updates
    ;;
  bg)
    if [ -f .bot.pid ] && kill -0 "$(cat .bot.pid)" 2>/dev/null; then
      echo "已在运行，pid=$(cat .bot.pid)"
      exit 0
    fi
    nohup "$PY" -u bot.py >> logs/bot.log 2>&1 &
    echo $! > .bot.pid
    sleep 1
    echo "已后台启动，pid=$(cat .bot.pid)，日志：logs/bot.log"
    ;;
  stop)
    if [ -f .bot.pid ] && kill -0 "$(cat .bot.pid)" 2>/dev/null; then
      kill "$(cat .bot.pid)" && echo "已停止 pid=$(cat .bot.pid)"
      rm -f .bot.pid
    else
      echo "没有运行中的后台实例"
      rm -f .bot.pid
    fi
    ;;
  status)
    if [ -f .bot.pid ] && kill -0 "$(cat .bot.pid)" 2>/dev/null; then
      echo "运行中，pid=$(cat .bot.pid)"
    else
      echo "未运行"
    fi
    ;;
  *)
    echo "未知参数：$MODE（可用：run / check / ids / bg / stop / status）" >&2
    exit 2
    ;;
esac