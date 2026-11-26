#!/usr/bin/env bash
#
# Javis — 查看服务状态
#
# 用法：bash status.sh

PROJECT_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$PROJECT_DIR"
# shellcheck source=scripts/env_lib.sh
. "$PROJECT_DIR/scripts/env_lib.sh"

# Ports: BIND_PORT / JAVIS_FRONTEND_PORT from the environment or .env (defaults 6333 / 7333).
BACKEND_PORT="$(dotenv_get BIND_PORT)"; BACKEND_PORT="${BACKEND_PORT:-6333}"
FRONTEND_PORT="$(dotenv_get JAVIS_FRONTEND_PORT)"; FRONTEND_PORT="${FRONTEND_PORT:-7333}"
export BIND_PORT="$BACKEND_PORT" JAVIS_FRONTEND_PORT="$FRONTEND_PORT"

GREEN='\033[0;32m'
RED='\033[0;31m'
YELLOW='\033[1;33m'
NC='\033[0m'

echo "============================================"
echo " Javis — 服务状态"
echo "============================================"
echo ""

# 后端
echo -n "后端 (:${BACKEND_PORT})  "
if curl -sf http://127.0.0.1:${BACKEND_PORT}/health > /dev/null 2>&1; then
    echo -e "${GREEN}运行中 ✓${NC}"
    if [ -f logs/backend.pid ]; then
        pid=$(cat logs/backend.pid)
        echo "  PID: $pid  | 日志: logs/backend.log"
    fi
else
    echo -e "${RED}未运行 ✗${NC}"
fi

echo ""

# 前端
echo -n "前端 (:${FRONTEND_PORT})  "
if curl -sf http://127.0.0.1:${FRONTEND_PORT} > /dev/null 2>&1; then
    echo -e "${GREEN}运行中 ✓${NC}"
    if [ -f logs/frontend.pid ]; then
        pid=$(cat logs/frontend.pid)
        echo "  PID: $pid  | 日志: logs/frontend.log"
    fi
else
    echo -e "${RED}未运行 ✗${NC}"
fi

echo ""
echo "============================================"
