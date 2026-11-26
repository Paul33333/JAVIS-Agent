#!/usr/bin/env bash
#
# Javis — 一键环境配置脚本
#
# 用法：
#   bash setup.sh         # 没有 .env 时会从 .env.example 创建一份
#
# 该脚本会安装 Python 和 Node.js 依赖，不修改系统级配置：没有激活 virtualenv / conda 环境时，
# Python 依赖装到本目录的 .venv。
# .env 里 DRA_SANDBOX_BACKEND=docker（本机 Docker 沙箱）时，还会检查 Docker 并构建沙箱镜像，
# 见 docs/local-docker.md。

set -euo pipefail

RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
NC='\033[0m'

log()  { echo -e "${GREEN}[SETUP]${NC} $*"; }
warn() { echo -e "${YELLOW}[WARN]${NC}  $*"; }
die()  { echo -e "${RED}[ERROR]${NC} $*" >&2; exit 1; }

PROJECT_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$PROJECT_DIR"
# shellcheck source=scripts/env_lib.sh
. "$PROJECT_DIR/scripts/env_lib.sh"

echo "============================================"
echo " Javis — 环境配置"
echo "============================================"
echo ""

# -------------------------------------------------------------------
# 0. 前置检查
# -------------------------------------------------------------------

# Python：本目录已有 .venv 就用它；激活了 virtualenv / conda 环境就用那个环境；
# 否则用 $PYTHON（默认 python3）在本目录建一个 .venv，不动系统 Python。
MAKE_VENV=0
if [ -x .venv/bin/python ]; then
    PY="$PROJECT_DIR/.venv/bin/python"
elif [ -z "${PYTHON:-}" ] && in_python_env; then
    PY="$(project_python)"
else
    PY="${PYTHON:-python3}"
    MAKE_VENV=1
fi
command -v "$PY" &>/dev/null || die "未找到 ${PY}，请先安装 Python 3.11+（或用 PYTHON=/path/to/python bash setup.sh 指定）"
PY_VER=$("$PY" -c 'import sys; print("%d.%d" % sys.version_info[:2])')
"$PY" -c 'import sys; sys.exit(sys.version_info < (3, 11))' \
    || die "Python 版本需 >= 3.11（e2b SDK 2.61+ 的要求），当前: ${PY_VER}（${PY}）。装好新版后用 PYTHON=/path/to/python3.x bash setup.sh"
log "Python $PY_VER ✓（${PY}）"

# Node.js
if ! command -v node &>/dev/null; then
    die "未找到 node，请先安装 Node.js 22.12+（推荐使用 nvm）"
fi
node -e 'const [a, b] = process.versions.node.split(".").map(Number); process.exit(a > 22 || (a === 22 && b >= 12) ? 0 : 1)' \
    || die "Node.js 版本需 >= 22.12，当前: $(node -v)"
log "Node.js $(node -v) ✓"

# npm
if ! command -v npm &>/dev/null; then
    die "未找到 npm"
fi
log "npm $(npm -v) ✓"

# -------------------------------------------------------------------
# 1. .env 检查
# -------------------------------------------------------------------
if [ ! -f "$PROJECT_DIR/.env" ]; then
    # 只有本人可读；JWT_SECRET 直接生成好（不设的话每次重启都会让登录失效）
    (umask 077 && cp .env.example .env)
    SECRET="$("$PY" -c 'import secrets; print(secrets.token_hex(32))')"
    sed -i.bak "s/^JWT_SECRET=\$/JWT_SECRET=$SECRET/" .env && rm -f .env.bak
    log "已从 .env.example 创建 .env（JWT_SECRET 已生成）"
    ENV_CREATED=1
else
    log ".env 已存在 ✓"
    ENV_CREATED=0
fi

# -------------------------------------------------------------------
# 2. Python 依赖
# -------------------------------------------------------------------
echo ""
if [ "$MAKE_VENV" = "1" ]; then
    log "创建虚拟环境 .venv ..."
    "$PY" -m venv .venv || { rm -rf .venv; die "创建 .venv 失败（Debian / Ubuntu 先 apt install python3-venv）"; }
    PY="$PROJECT_DIR/.venv/bin/python"
fi
log "安装 Python 依赖（${PY}）..."
"$PY" -m pip install --disable-pip-version-check -r requirements.txt
log "Python 依赖安装完成 ✓"

# -------------------------------------------------------------------
# 3. Node.js 依赖
# -------------------------------------------------------------------
echo ""
log "安装前端 Node.js 依赖..."
cd "$PROJECT_DIR/frontend"
npm ci
cd "$PROJECT_DIR"
log "Node.js 依赖安装完成 ✓"

# -------------------------------------------------------------------
# 4. 本机 Docker 沙箱（仅 DRA_SANDBOX_BACKEND=docker）
# -------------------------------------------------------------------
SANDBOX_BACKEND="$(sandbox_backend)"
if [ "$SANDBOX_BACKEND" = "docker" ]; then
    echo ""
    log "代码沙箱：本机 Docker，检查 Docker 与沙箱镜像..."
    rc=0
    bash "$PROJECT_DIR/scripts/build_docker_sandbox.sh" --check || rc=$?
    case $rc in
        0) log "沙箱镜像已存在 ✓（Dockerfile 改过后重跑 bash scripts/build_docker_sandbox.sh）" ;;
        3) log "首次构建沙箱镜像（约 1.8 GB，需要几分钟）..."
           bash "$PROJECT_DIR/scripts/build_docker_sandbox.sh" \
               || die "沙箱镜像构建失败，见上方输出；修好后重跑 bash scripts/build_docker_sandbox.sh"
           log "沙箱镜像构建完成 ✓" ;;
        1) die "DRA_SANDBOX_BACKEND=docker 需要先安装 Docker（Docker Desktop / OrbStack / colima），装好后重跑 bash setup.sh" ;;
        2) die "Docker 未运行：先启动 Docker Desktop / OrbStack / colima，再重跑 bash setup.sh" ;;
        *) die "Docker 检查失败（退出码 ${rc}）" ;;
    esac
elif [ "$SANDBOX_BACKEND" != "e2b" ]; then
    die "DRA_SANDBOX_BACKEND 只能是 e2b 或 docker，当前: $SANDBOX_BACKEND"
fi

echo ""
echo "============================================"
echo " 环境配置完成！"
echo "============================================"
echo ""
if [ "$ENV_CREATED" = "1" ]; then
    echo "下一步: 打开 .env 填好模型和 Tavily 的 key，然后 bash start.sh"
else
    echo "下一步: bash start.sh"
fi
