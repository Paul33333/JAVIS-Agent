#!/usr/bin/env bash
# Build the local code-sandbox image for DRA_SANDBOX_BACKEND=docker.
#
#   bash scripts/build_docker_sandbox.sh
#   bash scripts/build_docker_sandbox.sh --check   # no build: is the engine up and the image there?
#
# Re-run after changing docker/sandbox/* or cli_tools/sandbox_requirements.txt.
# DRA_DOCKER_BIN / DRA_DOCKER_IMAGE / DRA_DOCKER_BASE_IMAGE come from the environment or .env, as the
# backend reads them. --check exits 0 ready, 1 no docker CLI, 2 engine not
# running, 3 image missing (setup.sh / start.sh act on these).
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
# shellcheck source=env_lib.sh
. "$ROOT/scripts/env_lib.sh"
CHECK=0
case "${1:-}" in
    --check) CHECK=1 ;;
    "") ;;
    *) echo "usage: bash scripts/build_docker_sandbox.sh [--check]" >&2; exit 64 ;;
esac
DOCKER="$(dotenv_get DRA_DOCKER_BIN)"
if [ -z "$DOCKER" ]; then
    # Docker Desktop does not always put its CLI on PATH.
    for c in docker "$HOME/.docker/bin/docker" /usr/local/bin/docker /opt/homebrew/bin/docker \
             /Applications/Docker.app/Contents/Resources/bin/docker; do
        if command -v "$c" >/dev/null 2>&1; then DOCKER="$c"; break; fi
    done
    DOCKER="${DOCKER:-docker}"
fi
IMAGE="$(dotenv_get DRA_DOCKER_IMAGE)"
IMAGE="${IMAGE:-dra-sandbox:local}"

# Its helpers (docker-credential-desktop, buildx) sit beside it; pulling the
# base image fails without them on PATH.
case "$DOCKER" in */*) PATH="$(dirname "$DOCKER"):$PATH"; export PATH ;; esac

command -v "$DOCKER" >/dev/null 2>&1 \
    || { echo "[ERROR] '$DOCKER' not found — install a Docker engine (Docker Desktop, OrbStack, colima …)" >&2; exit 1; }
"$DOCKER" info >/dev/null 2>&1 \
    || { echo "[ERROR] the Docker engine is not running — start Docker Desktop / OrbStack / colima" >&2
         [ "$CHECK" = 1 ] && exit 2 || exit 1; }

if [ "$CHECK" = 1 ]; then
    if "$DOCKER" image inspect "$IMAGE" >/dev/null 2>&1; then
        echo "[CHECK] Docker engine running, image $IMAGE present"
        exit 0
    fi
    echo "[ERROR] Docker image $IMAGE not found — build it: bash scripts/build_docker_sandbox.sh" >&2
    exit 3
fi

# On Linux the workspace is a plain bind mount: the sandbox user gets the
# uid of whoever runs the backend (root → 1000; the backend chowns each new
# workspace). macOS maps ownership itself.
USER_UID=1000
if [ "$(uname -s)" = "Linux" ] && [ "$(id -u)" != "0" ]; then
    USER_UID="$(id -u)"
fi

# A context with just the three files, not the repository (which holds the
# database, .env and every workspace).
CTX="$(mktemp -d)"
trap 'rm -rf "$CTX"' EXIT
cp "$ROOT/docker/sandbox/Dockerfile" "$ROOT/docker/sandbox/requirements-extra.txt" \
   "$ROOT/cli_tools/sandbox_requirements.txt" "$CTX/"

echo "[BUILD] $IMAGE (sandbox uid $USER_UID)"
BASE="$(dotenv_get DRA_DOCKER_BASE_IMAGE)"
args=(--build-arg "USER_UID=$USER_UID")
[ -z "$BASE" ] || args+=(--build-arg "BASE_IMAGE=$BASE")
if ! "$DOCKER" build "${args[@]}" -t "$IMAGE" "$CTX"; then
    [ -n "$BASE" ] || echo "[HINT] 如果是拉取 python:3.12-slim-bookworm 失败（连不上 Docker Hub），在 .env 里设一个镜像源后重试，例如：
       DRA_DOCKER_BASE_IMAGE=public.ecr.aws/docker/library/python:3.12-slim-bookworm" >&2
    exit 1
fi
echo "[BUILD] done — set DRA_SANDBOX_BACKEND=docker in .env and restart the backend"
