# The local code sandbox (DRA_SANDBOX_BACKEND=docker) — what a turn's bash runs in.
# Build with scripts/build_docker_sandbox.sh (it assembles the build context).
#
# Shaped like the e2b sandbox the prompts and CLI tools were written for:
# Debian, a non-root `user` with passwordless sudo, home /home/user (the
# conversation's workspace directory is mounted there), python3 + pip + node.
# No secret and none of our own CLI scripts are baked in: the scripts go in at
# the start of every turn, so an old image never runs old tools.
# DRA_DOCKER_BASE_IMAGE: the same image from a mirror, where Docker Hub is
# unreachable (scripts/build_docker_sandbox.sh passes it).
ARG BASE_IMAGE=python:3.12-slim-bookworm
FROM ${BASE_IMAGE}

# The host user's uid on Linux, so files in the mounted workspace belong to
# the person running the backend. Irrelevant on macOS (Docker maps ownership).
ARG USER_UID=1000

RUN apt-get update && apt-get install -y --no-install-recommends \
        bash ca-certificates curl wget git sudo procps unzip zip jq less file \
        tzdata build-essential nodejs npm fonts-wqy-microhei \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --home-dir /home/user --shell /bin/bash --uid ${USER_UID} user \
    && echo 'user ALL=(ALL) NOPASSWD:ALL' > /etc/sudoers.d/user \
    && chmod 0440 /etc/sudoers.d/user

COPY sandbox_requirements.txt requirements-extra.txt /tmp/build/
RUN pip install --no-cache-dir -r /tmp/build/sandbox_requirements.txt -r /tmp/build/requirements-extra.txt \
    && rm -rf /tmp/build \
    # install.sh copies the CLI tools into /usr/local/bin and the agent runs
    # `pip install` as `user` — both write here, as they can in e2b.
    && chown -R user:user /usr/local

# USER / LOGNAME: e2b sets them, and `docker exec` does not (some tools read
# $USER rather than calling whoami).
ENV PATH=/home/user/.local/bin:$PATH \
    USER=user \
    LOGNAME=user \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_ROOT_USER_ACTION=ignore

USER user
WORKDIR /home/user
CMD ["sleep", "infinity"]
