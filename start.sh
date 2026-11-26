#!/usr/bin/env bash
#
# Javis — 一键启动服务（后台常驻）
#
# 用法：
#   bash start.sh              # 启动全部服务
#   bash start.sh --backend    # 仅启动后端
#   bash start.sh --frontend   # 仅启动前端
#   bash stop.sh               # 停止全部服务
#   bash status.sh             # 查看服务状态
#
# 端口：
#   后端 (FastAPI)  : BIND_PORT (默认 6333)
#   前端 (React)    : JAVIS_FRONTEND_PORT (默认 7333)
#
# 日志：
#   logs/backend.log
#   logs/frontend.log
#   logs/backend.pid
#   logs/frontend.pid

set -euo pipefail

GREEN='\033[0;32m'
YELLOW='\033[1;33m'
RED='\033[0;31m'
CYAN='\033[0;36m'
NC='\033[0m'

MODE="${1:-all}"

PROJECT_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$PROJECT_DIR"
# shellcheck source=scripts/env_lib.sh
. "$PROJECT_DIR/scripts/env_lib.sh"

# Ports: BIND_PORT / JAVIS_FRONTEND_PORT from the environment or .env (defaults 6333 / 7333).
BACKEND_PORT="$(dotenv_get BIND_PORT)"; BACKEND_PORT="${BACKEND_PORT:-6333}"
FRONTEND_PORT="$(dotenv_get JAVIS_FRONTEND_PORT)"; FRONTEND_PORT="${FRONTEND_PORT:-7333}"
# 前端默认只监听本机；要从手机等其他设备打开，在 .env 设 JAVIS_FRONTEND_HOST=0.0.0.0
FRONTEND_HOST="$(dotenv_get JAVIS_FRONTEND_HOST)"; FRONTEND_HOST="${FRONTEND_HOST:-127.0.0.1}"
JAVIS_ALLOWED_HOSTS="$(dotenv_get JAVIS_ALLOWED_HOSTS)"
export BIND_PORT="$BACKEND_PORT" JAVIS_FRONTEND_PORT="$FRONTEND_PORT" JAVIS_FRONTEND_HOST="$FRONTEND_HOST" JAVIS_ALLOWED_HOSTS

mkdir -p logs && chmod 700 logs

# -------------------------------------------------------------------
# 健康检查
# -------------------------------------------------------------------
health_check() {
    local url=$1 name=$2 max_retries=${3:-30} interval=${4:-1}
    local i=0
    while [ $i -lt $max_retries ]; do
        if curl -sf "$url" > /dev/null 2>&1; then
            echo -e "${GREEN}${name} 已就绪 ✓${NC} (${url})"
            return 0
        fi
        sleep "$interval"
        i=$((i + 1))
    done
    echo -e "${RED}${name} 启动超时 ✗${NC} (${url})，请查看 logs 目录"
    return 1
}

# -------------------------------------------------------------------
# .env 检查
# -------------------------------------------------------------------
if [ ! -f "$PROJECT_DIR/.env" ]; then
    echo -e "${RED}[ERROR]${NC} 未找到 .env 文件，请先运行 bash setup.sh 并配置 .env"
    exit 1
fi

# -------------------------------------------------------------------
# 本机 Docker 沙箱检查（仅 DRA_SANDBOX_BACKEND=docker）
# 只警告不拦：没有 Docker 后端照样能起、能看历史对话，而且每轮都重新调用
# docker，Docker 之后再启动也能直接用。拦下来的只是这里看得见的提示——
# 否则要到发第一条消息才在 logs/backend.log 里报错。
# -------------------------------------------------------------------
check_docker_sandbox() {
    [ "$(sandbox_backend)" = "docker" ] || return 0
    local rc=0 out
    out=$(bash "$PROJECT_DIR/scripts/build_docker_sandbox.sh" --check 2>&1) || rc=$?
    case $rc in
        0) echo -e "${GREEN}代码沙箱：本机 Docker ✓${NC}" ;;
        1) echo -e "${YELLOW}[WARN]${NC} DRA_SANDBOX_BACKEND=docker，但没找到 docker 命令：先安装 Docker 再运行 bash setup.sh，然后重启后端"
           echo "         在那之前对话会失败（说明见 docs/local-docker.md）" ;;
        2) echo -e "${YELLOW}[WARN]${NC} Docker 未运行：先启动 Docker Desktop / OrbStack / colima，否则对话会失败（后端不用重启）" ;;
        3) echo -e "${YELLOW}[WARN]${NC} 沙箱镜像还没构建：运行 bash scripts/build_docker_sandbox.sh（后端不用重启），否则对话会失败" ;;
        *) echo -e "${YELLOW}[WARN]${NC} Docker 检查失败（退出码 ${rc}）：$out" ;;
    esac
}

# -------------------------------------------------------------------
# 模型和 Tavily 的 key（只警告不拦：没有 key 也能起、能看历史对话）。
# 不提醒的话，要到发第一条消息才在页面上看到报错。
# 只认识公开的两个 profile，别的 profile 不检查。
# -------------------------------------------------------------------
check_keys() {
    local profile missing="" v
    profile=$(dotenv_get DRA_MODEL_PROFILE | tr '[:upper:]' '[:lower:]')
    case "${profile:-deepseek}" in
        deepseek) [ -n "$(dotenv_get deepseek_api_keys)" ] || missing="deepseek_api_keys" ;;
        openai)
            for v in DRA_MODEL_BASE_URL DRA_MODEL_API_KEY DRA_MODEL_NAME; do
                [ -n "$(dotenv_get "$v")" ] || missing="${missing:+${missing}、}$v"
            done ;;
    esac
    if [ -n "$missing" ]; then
        echo -e "${YELLOW}[WARN]${NC} .env 里还没填模型配置：${missing}。填好后重启后端（bash stop.sh && bash start.sh），否则对话会失败"
    fi
    if [ -z "$(dotenv_get TAVILY_API_KEYS)" ]; then
        echo -e "${YELLOW}[WARN]${NC} .env 里还没填 TAVILY_API_KEYS：联网搜索和读网页会失败"
    fi
}

# -------------------------------------------------------------------
# 启动后端
# -------------------------------------------------------------------
start_backend() {
    if port_in_use ${BACKEND_PORT}; then
        echo -e "${YELLOW}[WARN]${NC} 端口 ${BACKEND_PORT} 已被占用，后端可能已在运行"
        if [ -f logs/backend.pid ] && kill -0 "$(cat logs/backend.pid)" 2>/dev/null; then
            echo "         PID $(cat logs/backend.pid) 存活"
        fi
        return 0
    fi

    local PY; PY="$(project_python)"
    if ! "$PY" -c 'import fastapi' >/dev/null 2>&1; then
        echo -e "${RED}[ERROR]${NC} ${PY} 里没有装后端依赖，请先运行 bash setup.sh"
        return 1
    fi
    check_docker_sandbox
    check_keys
    echo -e "${CYAN}启动后端 (FastAPI, port ${BACKEND_PORT})...${NC}"
    nohup "$PY" server.py \
        > logs/backend.log 2>&1 < /dev/null &
    echo $! > logs/backend.pid
    health_check "http://127.0.0.1:${BACKEND_PORT}/health" "后端"
}

# -------------------------------------------------------------------
# 启动前端
# -------------------------------------------------------------------
start_frontend() {
    if port_in_use ${FRONTEND_PORT}; then
        echo -e "${YELLOW}[WARN]${NC} 端口 ${FRONTEND_PORT} 已被占用，前端可能已在运行"
        if [ -f logs/frontend.pid ] && kill -0 "$(cat logs/frontend.pid)" 2>/dev/null; then
            echo "         PID $(cat logs/frontend.pid) 存活"
        fi
        return 0
    fi

    echo -e "${CYAN}启动前端 (React + Vite, port ${FRONTEND_PORT})...${NC}"
    cd "$PROJECT_DIR/frontend"
    nohup npx vite \
        > "$PROJECT_DIR/logs/frontend.log" 2>&1 < /dev/null &
    echo $! > "$PROJECT_DIR/logs/frontend.pid"
    cd "$PROJECT_DIR"
    health_check "http://127.0.0.1:${FRONTEND_PORT}" "前端"
}

# -------------------------------------------------------------------
# 主流程
# -------------------------------------------------------------------
# 还没有账号时，后端会生成初始化码（setup_code.py）：第一个注册的人用它成为主人。
print_setup_link() {
    local code_file; code_file="$(data_dir)/javis_setup_code"
    [ -s "$code_file" ] || return 0
    echo ""
    echo -e " ${YELLOW}还没有账号。${NC}第一个注册的就是主人，用这个链接注册（带着初始化码）："
    echo -e " ${CYAN}http://localhost:${FRONTEND_PORT}/register?invite=$(tr -d '[:space:]' < "$code_file")${NC}"
}

echo "============================================"
echo " Javis — 启动服务（后台常驻）"
echo "============================================"
echo ""

case "$MODE" in
    --backend)
        start_backend
        echo ""
        echo -e "${GREEN}后端已启动:${NC} http://127.0.0.1:${BACKEND_PORT}"
        echo -e "日志文件: logs/backend.log"
        echo -e "停止服务: bash stop.sh"
        print_setup_link
        ;;
    --frontend)
        start_frontend
        echo ""
        echo -e "${GREEN}前端已启动:${NC} http://127.0.0.1:${FRONTEND_PORT}"
        echo -e "日志文件: logs/frontend.log"
        echo -e "停止服务: bash stop.sh"
        ;;
    all)
        start_backend
        start_frontend
        echo ""
        echo "============================================"
        echo -e " ${GREEN}所有服务已启动（后台常驻）${NC}"
        echo ""
        echo -e " 前端:  ${CYAN}http://127.0.0.1:${FRONTEND_PORT}${NC}"
        echo -e " 后端:  ${CYAN}http://127.0.0.1:${BACKEND_PORT}${NC}"
        echo -e " 健康:  ${CYAN}http://127.0.0.1:${BACKEND_PORT}/health${NC}"
        print_setup_link
        echo ""
        echo " bash stop.sh    — 停止所有服务"
        echo " bash status.sh  — 查看服务状态"
        echo "============================================"
        ;;
    *)
        echo "用法: bash start.sh [--backend|--frontend]"
        exit 1
        ;;
esac
