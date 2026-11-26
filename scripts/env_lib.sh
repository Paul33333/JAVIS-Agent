# Shared by setup.sh, start.sh and scripts/build_docker_sandbox.sh (sourced, not run).
#
# dotenv_get NAME [ENV_FILE]
#   Print the value the backend will see for NAME: the shell's own environment
#   first (config.py's load_dotenv() never overrides a set variable, even an
#   empty one), else the last `NAME=…` line of ENV_FILE (default: .env beside
#   this repository's root), read the way python-dotenv reads it — optional
#   `export `, quotes, an unquoted value's ` # comment`.
#   tests/test_env_lib.py keeps this in step with python-dotenv.

_DRA_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

dotenv_get() {
    local name=$1 file=${2:-"$_DRA_ROOT/.env"} line v
    if [ -n "${!name+x}" ]; then
        printf '%s' "${!name}"
        return 0
    fi
    [ -f "$file" ] || return 0
    line=$(grep -E "^[[:space:]]*(export[[:space:]]+)?${name}[[:space:]]*=" "$file" 2>/dev/null | tail -n 1) || true
    [ -n "$line" ] || return 0
    v=${line#*=}
    v=$(printf '%s' "$v" | sed -E 's/^[[:space:]]+//')
    case $v in
        \"*) v=${v#\"}; v=${v%%\"*} ;;
        \'*) v=${v#\'}; v=${v%%\'*} ;;
        *)   v=$(printf '%s' "$v" | sed -E 's/[[:space:]]+#.*$//; s/[[:space:]]+$//') ;;
    esac
    printf '%s' "$v"
}

# The code-sandbox backend, as config._sandbox_backend() reads it.
sandbox_backend() {
    local b
    b=$(dotenv_get DRA_SANDBOX_BACKEND | tr '[:upper:]' '[:lower:]' | sed -E 's/^[[:space:]]+//; s/[[:space:]]+$//')
    printf '%s' "${b:-e2b}"
}

# Where the backend keeps its runtime data, as core/data_layout.py reads it:
# JAVIS_DATA_DIR, else data/; a relative path is taken from the checkout, the
# directory start.sh and systemd run the backend in.
data_dir() {
    local d
    d=$(dotenv_get JAVIS_DATA_DIR | sed -E 's/^[[:space:]]+//; s/[[:space:]]+$//')
    d=${d:-data}
    case $d in
        /*) printf '%s' "$d" ;;
        *)  printf '%s/%s' "$_DRA_ROOT" "${d#./}" ;;
    esac
}

# The Python every script uses, so setup.sh installs where start.sh runs:
# $PYTHON, else this checkout's .venv, else an activated virtualenv / conda
# environment (not conda's `base`), else python3.
in_python_env() {
    [ -n "${VIRTUAL_ENV:-}" ] && return 0
    [ -n "${CONDA_PREFIX:-}" ] && [ "${CONDA_DEFAULT_ENV:-base}" != "base" ]
}
project_python() {
    if [ -n "${PYTHON:-}" ]; then printf '%s' "$PYTHON"
    elif [ -x "$_DRA_ROOT/.venv/bin/python" ]; then printf '%s' "$_DRA_ROOT/.venv/bin/python"
    elif in_python_env && command -v python >/dev/null 2>&1; then command -v python
    else printf 'python3'
    fi
}

# PIDs LISTENING on this TCP port (never those merely connected to it), one per
# line: lsof, else ss, else fuser. A plain Ubuntu or Debian has no lsof.
pids_on_port() {
    if command -v lsof >/dev/null 2>&1; then
        lsof -nP -tiTCP:"$1" -sTCP:LISTEN 2>/dev/null
    elif command -v ss >/dev/null 2>&1; then
        ss -tlnpH 2>/dev/null | awk -v p=":$1" 'substr($4, length($4) - length(p) + 1) == p' \
            | grep -oE 'pid=[0-9]+' | cut -d= -f2 | sort -u
    elif command -v fuser >/dev/null 2>&1; then
        fuser -n tcp "$1" 2>/dev/null | tr -s ' ' '\n' | grep -E '^[0-9]+$'
    fi
    return 0
}

# Is something listening on this TCP port? lsof (macOS and most Linux), ss, else
# just try to connect. (The old `netstat -tlnp` is Linux-only: on macOS it
# failed, so a taken port was never seen.)
port_in_use() {
    if command -v lsof >/dev/null 2>&1; then
        [ -n "$(lsof -nP -tiTCP:"$1" -sTCP:LISTEN 2>/dev/null)" ]
    elif command -v ss >/dev/null 2>&1; then
        ss -tln 2>/dev/null | grep -qE "[:.]$1[[:space:]]"
    else
        (exec 3<>"/dev/tcp/127.0.0.1/$1") 2>/dev/null
    fi
}
