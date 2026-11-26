"""scripts/env_lib.sh reads .env for setup.sh / start.sh / build_docker_sandbox.sh.
It must see what config.py's load_dotenv() sees, or the scripts check a
different sandbox backend / image than the one the backend runs."""
import os
import shutil
import subprocess

import pytest
from dotenv import dotenv_values

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LIB = os.path.join(ROOT, "scripts", "env_lib.sh")

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")

ENV_FILE = """\
# DRA_T_COMMENTED=no
DRA_T_PLAIN=docker
export DRA_T_EXPORT=docker
DRA_T_DQ="dra sandbox:local"
DRA_T_SQ='single # not a comment'
DRA_T_COMMENT=docker   # inline comment
DRA_T_HASH=value#kept
DRA_T_SPACES = spaced
DRA_T_DUP=first
DRA_T_DUP=second
DRA_T_EMPTY=
"""


def _get(name, env_file, extra_env=None):
    env = {"PATH": os.environ["PATH"], **(extra_env or {})}
    out = subprocess.run(
        ["bash", "-c", '. "$1"; dotenv_get "$2" "$3"', "_", LIB, name, str(env_file)],
        capture_output=True, text=True, env=env, check=True)
    return out.stdout


def test_matches_python_dotenv(tmp_path):
    f = tmp_path / ".env"
    f.write_text(ENV_FILE)
    expected = dotenv_values(f)
    names = [ln.split("=")[0].replace("export ", "").strip()
             for ln in ENV_FILE.splitlines() if ln and not ln.startswith("#")]
    for name in dict.fromkeys(names):
        assert _get(name, f) == (expected[name] or ""), name
    assert _get("DRA_T_COMMENTED", f) == ""
    assert _get("DRA_T_MISSING", f) == ""


def test_shell_env_wins_even_when_empty(tmp_path):
    # load_dotenv() never overrides a variable that is already set.
    f = tmp_path / ".env"
    f.write_text("DRA_T_PLAIN=docker\n")
    assert _get("DRA_T_PLAIN", f, {"DRA_T_PLAIN": "e2b"}) == "e2b"
    assert _get("DRA_T_PLAIN", f, {"DRA_T_PLAIN": ""}) == ""


def test_sandbox_backend_default_and_case(tmp_path):
    def backend(extra):
        env = {"PATH": os.environ["PATH"], **extra}
        return subprocess.run(["bash", "-c", '. "$1"; sandbox_backend', "_", LIB],
                              capture_output=True, text=True, env=env, check=True).stdout
    # The repository's own .env decides when nothing is set, so pin the variable.
    assert backend({"DRA_SANDBOX_BACKEND": ""}) == "e2b"
    assert backend({"DRA_SANDBOX_BACKEND": " Docker "}) == "docker"


# ── project_python / port_in_use ──────────────────────────────────────────

def _sh(script, root=None, **env):
    """Run with the library copied into `root`, so its .venv is the test's."""
    lib = LIB
    if root is not None:
        (root / "scripts").mkdir(exist_ok=True)
        lib = shutil.copy(LIB, root / "scripts" / "env_lib.sh")
    out = subprocess.run(["bash", "-c", f'. "{lib}"; {script}'], capture_output=True, text=True,
                         env={"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", **env})
    return out.returncode, out.stdout.strip()


def _fake_python(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n")
    path.chmod(0o755)
    return str(path)


def test_project_python_prefers_explicit_then_venv_then_the_active_env(tmp_path):
    env_py = _fake_python(tmp_path / "conda" / "bin" / "python")
    path = f"{tmp_path}/conda/bin:/usr/bin:/bin"
    conda = {"CONDA_PREFIX": str(tmp_path / "conda"), "PATH": path}
    assert _sh("project_python", tmp_path) == (0, "python3")
    assert _sh("project_python", tmp_path, **conda, CONDA_DEFAULT_ENV="work")[1] == env_py
    assert _sh("project_python", tmp_path, **conda, CONDA_DEFAULT_ENV="base")[1] == "python3"
    assert _sh("project_python", tmp_path, VIRTUAL_ENV="/x", PATH=path)[1] == env_py
    venv_py = _fake_python(tmp_path / ".venv" / "bin" / "python")
    assert _sh("project_python", tmp_path, **conda, CONDA_DEFAULT_ENV="work")[1] == venv_py
    assert _sh("project_python", tmp_path, PYTHON="/opt/py")[1] == "/opt/py"


def test_port_in_use():
    import socket
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        s.listen()
        port = s.getsockname()[1]
        assert _sh(f"port_in_use {port}")[0] == 0
        # Without lsof and ss too: the plain connect.
        assert _sh(f"command() {{ return 1; }}; port_in_use {port}")[0] == 0
    assert _sh(f"port_in_use {port}")[0] != 0


def test_pids_on_port_names_the_listener_only():
    import socket
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        s.listen()
        port = s.getsockname()[1]
        code, out = _sh(f"pids_on_port {port}")
        assert code == 0 and out.split() in ([str(os.getpid())], [])  # []: no lsof / ss / fuser here
        if shutil.which("ss"):  # …and the way a machine without lsof takes
            hide = 'command() { [ "$2" = lsof ] && return 1; builtin command "$@"; }'
            assert _sh(f"{hide}; pids_on_port {port}")[1].split() == [str(os.getpid())]
    assert _sh(f"pids_on_port {port}") == (0, "")


def test_runtime_files_are_this_users_alone(tmp_path, monkeypatch):
    import asyncio

    from core import config, db
    d = tmp_path / "data"
    d.mkdir(mode=0o755)
    assert os.stat(config.private_dir(str(d), adopt=False)).st_mode & 0o777 == 0o755  # the user's own
    assert os.stat(config.private_dir(str(d))).st_mode & 0o777 == 0o700
    assert os.stat(config.private_dir(str(tmp_path / "new"))).st_mode & 0o777 == 0o700
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "t.db"))
    asyncio.run(db.init_db())
    assert os.stat(db.DB_PATH).st_mode & 0o777 == 0o600


# ── .env.example ──────────────────────────────────────────────────────────

def test_env_example_is_a_safe_start():
    """Copied as it is, it must not open anything: no placeholder that looks
    like a key, no named admin to be claimed, loopback, invite-only."""
    values = {k: v for k, v in dotenv_values(os.path.join(ROOT, ".env.example")).items()}
    assert values == {"DRA_MODEL_PROFILE": "deepseek", "deepseek_api_keys": "", "TAVILY_API_KEYS": "",
                      "DRA_SANDBOX_BACKEND": "docker", "e2b_api_keys": "", "JWT_SECRET": ""}
    with open(os.path.join(ROOT, "setup.sh"), encoding="utf-8") as f:
        assert "s/^JWT_SECRET=" in f.read()  # …and setup.sh fills the one that must be secret


def test_no_bare_variable_before_a_non_ascii_character():
    """macOS's bash 3.2 reads `$PY（` as one variable name: unbound under `set -u`."""
    import pathlib
    import re
    bad = []
    for p in [*pathlib.Path(ROOT).glob("*.sh"), *pathlib.Path(ROOT).glob("scripts/*.sh")]:
        for i, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1):
            if not line.lstrip().startswith("#") and re.search(r"\$[A-Za-z_]\w*(?<![^\x00-\x7f])(?=[^\x00-\x7f])", line, re.A):
                bad.append(f"{p.name}:{i} {line.strip()[:80]}")
    assert not bad, bad


# ── data_dir / start.sh's first-run hints ─────────────────────────────────

def test_data_dir_reads_like_data_layout(tmp_path):
    """Relative to the checkout (where start.sh and systemd run the backend),
    default data/, absolute kept as it is."""
    root = tmp_path / "co"
    root.mkdir()
    assert _sh("data_dir", root, JAVIS_DATA_DIR="") == (0, f"{root}/data")
    assert _sh("data_dir", root, JAVIS_DATA_DIR="./var") == (0, f"{root}/var")
    assert _sh("data_dir", root, JAVIS_DATA_DIR="/srv/javis") == (0, "/srv/javis")
    (root / ".env").write_text("JAVIS_DATA_DIR=store\n")
    assert _sh("data_dir", root) == (0, f"{root}/store")


def _start_sh_function(name):
    import re
    with open(os.path.join(ROOT, "start.sh"), encoding="utf-8") as f:
        m = re.search(rf"^{name}\(\) \{{\n.*?^\}}\n", f.read(), re.S | re.M)
    assert m, name
    return m.group(0)


def _run_start_sh(name, root, **env):
    colours = "GREEN= YELLOW= RED= CYAN= NC= FRONTEND_PORT=7333 PROJECT_DIR=/nonexistent"
    return _sh(f"{colours}; {_start_sh_function(name)}\n{name}", root, **env)


def test_start_sh_prints_the_setup_link_from_the_data_dir(tmp_path):
    """The backend writes the code beside the database (setup_code.py), in the
    data directory: start.sh once looked in the checkout and printed nothing."""
    from core import setup_code
    root = tmp_path / "co"
    (root / "data").mkdir(parents=True)
    assert _run_start_sh("print_setup_link", root, JAVIS_DATA_DIR="") == (0, "")
    (root / "data" / setup_code.FILE_NAME).write_text("v_abc123\n")
    code, out = _run_start_sh("print_setup_link", root, JAVIS_DATA_DIR="")
    assert code == 0 and "http://localhost:7333/register?invite=v_abc123" in out


def test_start_sh_names_the_missing_keys(tmp_path):
    root = tmp_path / "co"
    root.mkdir()
    blank = {"DRA_MODEL_PROFILE": "", "deepseek_api_keys": "", "TAVILY_API_KEYS": "",
             "DRA_MODEL_BASE_URL": "", "DRA_MODEL_API_KEY": "", "DRA_MODEL_NAME": ""}
    out = _run_start_sh("check_keys", root, **blank)[1]
    assert "deepseek_api_keys" in out and "TAVILY_API_KEYS" in out
    out = _run_start_sh("check_keys", root, **{**blank, "DRA_MODEL_PROFILE": "openai", "DRA_MODEL_NAME": "m"})[1]
    assert "DRA_MODEL_BASE_URL、DRA_MODEL_API_KEY" in out and "DRA_MODEL_NAME" not in out
    full = {**blank, "deepseek_api_keys": "k", "TAVILY_API_KEYS": "t"}
    assert _run_start_sh("check_keys", root, **full) == (0, "")
