#!/usr/bin/env bash
#
# Javis — 停止后台服务
#
# 用法：
#   bash stop.sh              # 停止全部
#   bash stop.sh --backend    # 仅停止后端
#   bash stop.sh --frontend   # 仅停止前端

set -euo pipefail

GREEN='\033[0;32m'
YELLOW='\033[1;33m'
RED='\033[0;31m'
NC='\033[0m'

MODE="${1:-all}"
PROJECT_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$PROJECT_DIR"
# shellcheck source=scripts/env_lib.sh
. "$PROJECT_DIR/scripts/env_lib.sh"

# Ports: BIND_PORT / JAVIS_FRONTEND_PORT from the environment or .env (defaults 6333 / 7333).
BACKEND_PORT="$(dotenv_get BIND_PORT)"; BACKEND_PORT="${BACKEND_PORT:-6333}"
FRONTEND_PORT="$(dotenv_get JAVIS_FRONTEND_PORT)"; FRONTEND_PORT="${FRONTEND_PORT:-7333}"
export BIND_PORT="$BACKEND_PORT" JAVIS_FRONTEND_PORT="$FRONTEND_PORT"

# 按端口清理（pids_on_port：lsof，没有就用 ss / fuser）。
# 只认【监听】该端口的进程：`lsof -ti :PORT` 还会匹配所有连到该端口的客户端——
# 停后端时连着 /api 的 vite 开发代理（以及服务器上的 nginx worker）会被一起杀掉。
#
# 要等进程真正退出才算停止：后端一收到信号就关闭监听，但还要优雅退出约 10 秒
# （timeout_graceful_shutdown）。提前返回的话，紧接着的 start.sh 会截断日志，而旧进程
# 还在按原来的偏移写入，日志中间会出现一段空字节，tail 看到的也还是旧进程的内容。
EXIT_WAIT_SECONDS=15

wait_for_exit() {
    local pids=$1 waited=0 pid alive
    while :; do
        alive=""
        for pid in $pids; do
            if kill -0 "$pid" 2>/dev/null; then alive="$alive $pid"; fi
        done
        [ -n "$alive" ] || return 0
        [ "$waited" -lt "$EXIT_WAIT_SECONDS" ] || break
        sleep 1
        waited=$((waited + 1))
    done
    # 超时仍未退出的强制 SIGKILL
    kill -9 $alive 2>/dev/null || true
}

stop_by_port() {
    local port=$1 name=$2
    local pids
    pids=$(pids_on_port "$port")
    if [ -z "$pids" ] && port_in_use "$port"; then
        echo -e "${RED}${name} 占着端口 ${port}，但找不到它的进程（可能是别的用户启动的，或本机没有 lsof / ss / fuser）${NC}"
        return 0
    fi
    if [ -n "$pids" ]; then
        echo -e "${YELLOW}正在停止 ${name} (端口 $port)...${NC}"
        echo "$pids" | xargs kill 2>/dev/null || true
        wait_for_exit "$pids"
        echo -e "${GREEN}${name} 已停止 ✓${NC}"
    else
        echo -e "${YELLOW}${name} (端口 $port) 未在运行${NC}"
    fi
    # 清理可能残留的 PID 文件
    case "$name" in
        "后端") rm -f logs/backend.pid ;;
        "前端") rm -f logs/frontend.pid ;;
    esac
}

# 同时尝试按 PID 文件清理（处理进程已退出但端口未释放的极端情况）
kill_pid_file() {
    local pid_file=$1
    [ -f "$pid_file" ] || return 0
    local pid
    pid=$(cat "$pid_file" 2>/dev/null || true)
    [ -n "$pid" ] || { rm -f "$pid_file"; return 0; }
    if kill -0 "$pid" 2>/dev/null; then
        kill -- -"$pid" 2>/dev/null || kill "$pid" 2>/dev/null || true
    fi
    rm -f "$pid_file"
}

case "$MODE" in
    --backend)
        stop_by_port ${BACKEND_PORT} "后端"
        kill_pid_file logs/backend.pid
        ;;
    --frontend)
        stop_by_port ${FRONTEND_PORT} "前端"
        kill_pid_file logs/frontend.pid
        ;;
    all)
        stop_by_port ${BACKEND_PORT} "后端"
        stop_by_port ${FRONTEND_PORT} "前端"
        kill_pid_file logs/backend.pid
        kill_pid_file logs/frontend.pid
        ;;
    *)
        echo "用法: bash stop.sh [--backend|--frontend]"
        exit 1
        ;;
esac
