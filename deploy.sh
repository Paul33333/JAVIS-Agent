#!/usr/bin/env bash
#
# Javis — 服务器一键部署（方案 A：nginx 直接服务静态产物 + 后端常驻）
#
# 用法：
#   bash deploy.sh                 # 完整部署：拉代码 → 装依赖 → 构建前端 → 发布产物 → 重启后端
#   bash deploy.sh --no-pull       # 不拉代码（服务器上直接改过代码时用）
#   bash deploy.sh --no-deps       # 跳过 pip install
#   bash deploy.sh --no-build      # 只更新后端，不碰前端
#   bash deploy.sh --no-restart    # 只更新代码与产物，不重启后端
#   bash deploy.sh --fresh         # npm ci（清空 node_modules 重装）
#   bash deploy.sh --web-root DIR  # 指定静态产物发布目录
#   bash deploy.sh --help
#
# 可覆盖的环境变量：
#   WEB_ROOT      静态产物发布目录（默认 /var/www/javis，须与 nginx root 一致）
#   PORT          后端端口        （默认 6333，须与 nginx proxy_pass 一致）
#   PYTHON        解释器          （默认本目录的 .venv，否则已激活的环境，否则 python3；也可显式指定，
#                                  例如 PYTHON=/opt/javis/.venv/bin/python）
#   SYSTEMD_UNIT  systemd 单元名  （默认 javis.service）
#
# 后端怎么重启：装了 SYSTEMD_UNIT 这个 unit 就交给 systemd（开机自启、崩了自动拉起），
#   没装则还是 nohup 常驻（日志 logs/backend.log）。装法见 javis.service。
#
# 两条硬约束（都踩过坑，脚本已内置防护与自检）：
#   1) WEB_ROOT 不要放在 /root 下 —— nginx 以 www-data 身份运行，对 /root 没有穿行权限，
#      表现是浏览器 500（error.log 里 rewrite or internal redirection cycle）。
#   2) 后端依赖必须齐 —— 缺 e2b-desktop / python-multipart 时后端启动即崩，
#      脚本在装完依赖后会实际 import 自检一次。

set -euo pipefail

GREEN='\033[0;32m'
YELLOW='\033[1;33m'
RED='\033[0;31m'
CYAN='\033[0;36m'
NC='\033[0m'

PROJECT_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$PROJECT_DIR"

WEB_ROOT="${WEB_ROOT:-/var/www/javis}"
PORT="${PORT:-6333}"
# shellcheck source=scripts/env_lib.sh
. "$PROJECT_DIR/scripts/env_lib.sh"
PYTHON="$(project_python)"

DO_PULL=1
DO_DEPS=1
DO_BUILD=1
DO_RESTART=1
FRESH_NPM=0

usage() {
    # 打印文件头注释：第 3 行到第一个非注释行为止（不写死行号，改头部不会截断）
    awk 'NR > 2 { if ($0 !~ /^#/) exit; sub(/^# ?/, ""); print }' "$0"
}

while [ $# -gt 0 ]; do
    case "$1" in
        --no-pull)    DO_PULL=0; shift ;;
        --no-deps)    DO_DEPS=0; shift ;;
        --no-build)   DO_BUILD=0; shift ;;
        --no-restart) DO_RESTART=0; shift ;;
        --fresh)      FRESH_NPM=1; shift ;;
        --web-root)   WEB_ROOT="${2:?--web-root 需要一个目录参数}"; shift 2 ;;
        -h|--help)    usage; exit 0 ;;
        *) echo -e "${RED}未知参数: $1${NC}"; echo; usage; exit 1 ;;
    esac
done

# 发布目录的写权限：root 直接用；目标本身可写就不用 sudo（本地自测走这条）；
# 其余情况先 sudo -v 授权（有终端会提示输密码），拿不到就早失败，别等构建完才炸
# ---- 后端管理方式：装了这个 unit 就交给 systemd，否则还是 nohup 常驻 ----
SYSTEMD_UNIT="${SYSTEMD_UNIT:-javis.service}"
USE_SYSTEMD=0
if command -v systemctl >/dev/null 2>&1 && systemctl cat "$SYSTEMD_UNIT" >/dev/null 2>&1; then
    USE_SYSTEMD=1
fi

# ---- 权限：发布产物要能写 WEB_ROOT；用 systemd 管后端时重启也需要 root ----
SUDO=""
NEED_SUDO=0
if [ "$DO_BUILD" = "1" ] && [ "$(id -u)" -ne 0 ] \
   && [ ! -w "$WEB_ROOT" ] 2>/dev/null \
   && [ ! -w "$(dirname "$WEB_ROOT")" ] 2>/dev/null; then
    NEED_SUDO=1
fi
if [ "$DO_RESTART" = "1" ] && [ "$USE_SYSTEMD" = "1" ] && [ "$(id -u)" -ne 0 ]; then
    NEED_SUDO=1
fi
if [ "$(id -u)" -ne 0 ] && [ "$NEED_SUDO" = "1" ]; then
    if sudo -v 2>/dev/null; then
        SUDO="sudo"
    else
        echo -e "${RED}[ERROR] 需要 root/sudo 权限（写入 ${WEB_ROOT}，或管理 systemd 服务）${NC}"
        echo "  三种办法：用 root 运行 / 先执行 sudo -v 授权 / --web-root 指到可写的目录"
        exit 1
    fi
fi

info() { echo -e "${CYAN}▶ $*${NC}"; }
ok()   { echo -e "${GREEN}✓ $*${NC}"; }
warn() { echo -e "${YELLOW}[WARN] $*${NC}"; }
die()  { echo -e "${RED}[ERROR] $*${NC}"; exit 1; }

# -------------------------------------------------------------------
# 端口 / 进程
# -------------------------------------------------------------------
# 只返回【监听】该端口的进程（ss/netstat 分支的 -l 同理）：`lsof -ti :PORT`
# 还会匹配所有连到该端口的客户端——这里就是 nginx 的 worker（它们保持着到
# 后端的上游连接），重启后端时会被一起杀掉。
list_pids_on_port() { pids_on_port "$1"; }  # scripts/env_lib.sh

health_check() {
    local url=$1 name=$2 max_retries=${3:-30} interval=${4:-1}
    local i=0
    while [ "$i" -lt "$max_retries" ]; do
        if curl -sf "$url" > /dev/null 2>&1; then
            ok "${name} 已就绪 (${url})"
            return 0
        fi
        sleep "$interval"
        i=$((i + 1))
    done
    return 1
}

# 结束所有占着端口的进程（nohup 起的、或 systemd 之前手工起的残留）。
# $1=quiet 时只在真杀了东西时才说话——systemd 模式下这是清场，不是用户要的操作。
stop_backend() {
    local quiet="${1:-}" pids p
    pids="$(list_pids_on_port "$PORT" | tr '\n' ' ')"
    if [ -f logs/backend.pid ]; then
        p=$(cat logs/backend.pid 2>/dev/null || true)
        if [ -n "$p" ] && kill -0 "$p" 2>/dev/null; then pids="$pids $p"; fi
    fi
    pids="$(echo "$pids" | tr ' ' '\n' | sed '/^$/d' | sort -u | tr '\n' ' ')"

    if [ -z "${pids// /}" ]; then
        rm -f logs/backend.pid
        [ -n "$quiet" ] || ok "后端未在运行，无需停止"
        return 0
    fi

    info "停止占用端口 $PORT 的进程 (pid: ${pids})"
    kill $pids 2>/dev/null || true
    # 等进程真正退出，不是等端口释放：后端一收到信号就关闭监听，但还要优雅退出约 10 秒
    # （timeout_graceful_shutdown）。只等端口的话，新进程启动时旧进程还没结束，而且
    # start_backend 会截断日志，旧进程仍按原偏移写入，日志中间会出现一段空字节。
    local i alive=""
    for ((i = 0; i < 30; i++)); do
        alive=""
        for p in $pids; do
            if kill -0 "$p" 2>/dev/null; then alive="$alive $p"; fi
        done
        [ -n "$alive" ] || break
        sleep 0.5
    done
    if [ -n "$alive" ]; then
        warn "进程 15 秒内未退出，强制结束:${alive}"
        kill -9 $alive 2>/dev/null || true
        sleep 1
    fi
    rm -f logs/backend.pid
    ok "后端已停止"
}

start_backend() {
    if [ -n "$(list_pids_on_port "$PORT")" ]; then
        die "端口 $PORT 仍被占用，无法启动后端（手工处理：bash stop.sh）"
    fi
    mkdir -p logs
    info "启动后端（${PYTHON}，port ${PORT}）"
    BIND_PORT="$PORT" nohup "$PYTHON" server.py \
        > logs/backend.log 2>&1 < /dev/null &
    echo $! > logs/backend.pid
    if ! health_check "http://127.0.0.1:${PORT}/health" "后端" 40 1; then
        echo -e "${RED}---- logs/backend.log 末尾 ----${NC}"
        tail -n 20 logs/backend.log || true
        die "后端启动失败"
    fi
}

# 重启后端：装了 systemd unit 就交给 systemd（开机自启 + 崩了自动拉起），否则 nohup 常驻
restart_backend() {
    if [ "$USE_SYSTEMD" != "1" ]; then
        stop_backend
        start_backend
        return 0
    fi

    info "重启后端（systemd: ${SYSTEMD_UNIT}）"
    # shellcheck disable=SC2086
    $SUDO systemctl stop "$SYSTEMD_UNIT" >/dev/null 2>&1 || true
    # 迁移场景：此前 nohup 起的进程还占着端口，不清掉 systemd 会起不来
    stop_backend quiet
    # shellcheck disable=SC2086
    if ! $SUDO systemctl start "$SYSTEMD_UNIT"; then
        die "systemctl start 失败（用 $SUDO systemctl status ${SYSTEMD_UNIT} 看原因）"
    fi

    if ! health_check "http://127.0.0.1:${PORT}/health" "后端" 40 1; then
        echo -e "${RED}---- journalctl -u ${SYSTEMD_UNIT} 末尾 ----${NC}"
        # shellcheck disable=SC2086
        $SUDO journalctl -u "$SYSTEMD_UNIT" -n 20 --no-pager 2>/dev/null || true
        die "后端启动失败"
    fi
}

# -------------------------------------------------------------------
# 各阶段
# -------------------------------------------------------------------
pull_code() {
    if [ ! -d .git ]; then
        warn "不是 git 仓库，跳过 git pull"
        return 0
    fi
    info "拉取最新代码"
    local before after
    before="$(git rev-parse --short HEAD)"
    if ! git pull --ff-only; then
        warn "git pull 失败（本地有改动或分支已分叉），继续用当前代码部署"
        warn "  排查：git status / git stash"
    fi
    after="$(git rev-parse --short HEAD)"
    if [ "$before" != "$after" ]; then
        ok "代码更新 $before → ${after}（$(git log --oneline -1 --format=%s)"
        echo "     $(git log -1 --format='%h %s' "$after"))"
    else
        ok "代码已是最新（${after}）"
    fi
}

install_deps() {
    info "安装 Python 依赖（${PYTHON}）"
    "$PYTHON" -m pip install -q -r requirements.txt \
        || die "pip install 失败（确认已 activate 正确的环境，或用 PYTHON=... 指定解释器）"

    # 曾经漏过：这两项不写进 requirements.txt 时，装依赖不会报错，起服务才崩。
    if ! "$PYTHON" -c "import e2b_desktop, multipart" >/dev/null 2>&1; then
        warn "关键依赖缺失，后端将无法启动："
        "$PYTHON" -c "import e2b_desktop" >/dev/null 2>&1 || warn "  ✗ e2b-desktop（桌面沙箱）"
        "$PYTHON" -c "import multipart"    >/dev/null 2>&1 || warn "  ✗ python-multipart（/upload 需要）"
        die "requirements.txt 可能不是最新的（git pull 后重试），或临时：$PYTHON -m pip install e2b-desktop python-multipart"
    fi
    ok "依赖就绪"
}

build_frontend() {
    command -v npm >/dev/null 2>&1 || die "未找到 npm（前端构建需要 Node ≥22.12；也可在本机构建后上传 dist）"
    info "构建前端（$(npm -v) / node $(node -v 2>/dev/null || echo '?')）"
    cd "$PROJECT_DIR/frontend"

    if [ "$FRESH_NPM" = "1" ] || [ ! -d node_modules ]; then
        npm ci
    else
        npm install --no-audit --no-fund
    fi
    npm run build
    cd "$PROJECT_DIR"

    [ -f "$PROJECT_DIR/frontend/dist/index.html" ] \
        || die "构建失败：frontend/dist/index.html 不存在"
    ok "构建完成（$(du -sh "$PROJECT_DIR/frontend/dist" | cut -f1)）"
}

publish_static() {
    case "$WEB_ROOT" in
        ""|/|/*) : ;;
        *) die "WEB_ROOT 必须是绝对路径：$WEB_ROOT" ;;
    esac
    [ "$WEB_ROOT" != "/" ] || die "WEB_ROOT 不能是根目录"

    # 安全检查：目标非空且不像我们的产物时拒绝（防 rsync --delete 误删别的东西）
    if [ -d "$WEB_ROOT" ] && [ -n "$(ls -A "$WEB_ROOT" 2>/dev/null)" ] \
       && [ ! -f "$WEB_ROOT/index.html" ] && [ ! -d "$WEB_ROOT/assets" ]; then
        die "$WEB_ROOT 非空且不像前端产物目录，拒绝覆盖（确认路径无误后手工清理）"
    fi

    info "发布静态产物 → $WEB_ROOT"
    # shellcheck disable=SC2086  # $SUDO 为空时需要词分割
    $SUDO mkdir -p "$WEB_ROOT"
    if command -v rsync >/dev/null 2>&1; then
        # shellcheck disable=SC2086
        $SUDO rsync -a --delete "$PROJECT_DIR/frontend/dist/" "$WEB_ROOT/"
    else
        # shellcheck disable=SC2086
        $SUDO rm -rf "${WEB_ROOT:?}/"* "$WEB_ROOT"/.[!.]* 2>/dev/null || true
        # shellcheck disable=SC2086
        $SUDO cp -a "$PROJECT_DIR/frontend/dist/." "$WEB_ROOT/"
    fi

    if ! id www-data >/dev/null 2>&1; then
        warn "未找到 www-data 用户，请自行确认 nginx 运行用户可读 $WEB_ROOT"
    elif [ "$(id -u)" -eq 0 ] || [ -n "$SUDO" ]; then
        # shellcheck disable=SC2086
        $SUDO chown -R www-data:www-data "$WEB_ROOT"
    else
        warn "非 root 运行，跳过 chown www-data（部署到 /var/www 请用 root）"
    fi
    # shellcheck disable=SC2086
    $SUDO chmod -R a+rX "$WEB_ROOT" 2>/dev/null || chmod -R a+rX "$WEB_ROOT" 2>/dev/null || true
    ok "产物已发布（${WEB_ROOT}）"
}

verify_nginx() {
    if ! command -v nginx >/dev/null 2>&1; then
        warn "未找到 nginx，跳过配置检查"
        return 0
    fi
    local conf_root
    conf_root="$(nginx -T 2>/dev/null | awk '/^[[:space:]]*root[[:space:]]/{gsub(/;/,"",$2); print $2; exit}')"
    if [ -n "$conf_root" ] && [ "$conf_root" != "$WEB_ROOT" ]; then
        warn "nginx 的 root 指向 ${conf_root}，与本次发布目录 $WEB_ROOT 不一致"
        warn "  修正后 reload："
        warn "    sudo sed -i -E 's#^[[:space:]]*root[[:space:]]+.*#        root ${WEB_ROOT};#' /etc/nginx/conf.d/javis.conf"
        warn "    sudo nginx -t && sudo nginx -s reload"
    elif [ -n "$conf_root" ]; then
        ok "nginx root 指向正确（${conf_root}）"
    fi
}

# -------------------------------------------------------------------
# 主流程
# -------------------------------------------------------------------
echo "============================================"
echo " Javis — 部署"
echo "============================================"
if [ "$USE_SYSTEMD" = "1" ]; then BACKEND_MODE="systemd (${SYSTEMD_UNIT})"; else BACKEND_MODE="nohup 常驻"; fi

echo " 项目目录:   $PROJECT_DIR"
echo " 发布目录:   $WEB_ROOT"
echo " 后端端口:   $PORT  (解释器: $PYTHON)"
echo " 后端管理:   ${BACKEND_MODE}"
echo ""

SITE_URL="$(dotenv_get DRA_PUBLIC_BASE_URL)"
[ -f "$PROJECT_DIR/.env" ] || die "未找到 .env（API Keys）——参照 .env.example 配置，或先跑 bash setup.sh"

[ "$DO_PULL" = "1" ]    && pull_code
[ "$DO_DEPS" = "1" ]    && install_deps
[ "$DO_BUILD" = "1" ]   && { build_frontend; publish_static; verify_nginx; }
[ "$DO_RESTART" = "1" ] && restart_backend

echo ""
echo "============================================"
echo -e " ${GREEN}部署完成${NC}"
echo ""
echo -e " 后端:   ${CYAN}http://127.0.0.1:${PORT}/health${NC}"
echo -e " 站点:   ${CYAN}${SITE_URL:-你的域名}${NC}   （nginx 未 reload 时不会生效）"
echo ""
echo " bash status.sh   — 查看服务状态"
echo " bash stop.sh     — 停止服务"
if [ "$USE_SYSTEMD" = "1" ]; then
    echo " systemctl restart ${SYSTEMD_UNIT}"
    echo " journalctl -u ${SYSTEMD_UNIT} -f      — 跟日志"
elif [ -f "$PROJECT_DIR/javis.service" ] && command -v systemctl >/dev/null 2>&1; then
    echo " tail -f logs/backend.log"
    echo ""
    echo -e " ${YELLOW}提示：装成 systemd 服务可以开机自启、崩了自动拉起${NC}"
    echo "   sudo cp javis.service /etc/systemd/system/ && sudo systemctl daemon-reload"
    echo "   sudo systemctl enable --now ${SYSTEMD_UNIT}     # 装完 deploy.sh 会自动改用 systemctl"
else
    echo " tail -f logs/backend.log"
fi
echo "============================================"
