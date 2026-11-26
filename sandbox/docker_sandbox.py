"""Local code sandbox: one Docker container per turn (DRA_SANDBOX_BACKEND=docker).

For a single-user machine. `DockerSandbox` offers the part of e2b's `Sandbox`
this backend uses — `commands.run` (foreground / background handle),
`files.read / write / write_files / remove`, `kill`, `set_timeout`,
`update_network`, `sandbox_id` — with the same results and exceptions, so the
call sites do not branch on the backend.

What differs from e2b, and why this file also holds the workspace helpers:
the conversation's workspace is a HOST directory mounted at /home/user. It
simply persists between turns, so there is no snapshot to take or restore and
no object storage: the manifest is a listing of that directory, and files are
served from it (`/workspace-file`, whose URL is also a deliverable's card URL).

Isolation is Docker's default (a shared kernel, no egress rules): fine for
your own machine, not for strangers' code. Multi-user deployments stay on e2b.

Driven through the `docker` CLI — no extra Python dependency, and it works
with Docker Desktop, OrbStack, colima and rootless engines alike.
"""

import codecs
import hashlib
import logging
import os
import re
import shutil
import stat
import subprocess
import sys
import threading
import time
import uuid
from typing import IO, Any, Callable, Dict, List, Optional, Tuple, Union
from urllib.parse import parse_qs, quote, urlparse

from e2b import CommandExitException
from e2b.sandbox.commands.command_handle import CommandResult

from core.config import config, listing_size, newest_files, private_dir
from core.data_layout import path as data_path

logger = logging.getLogger(__name__)

HOME = "/home/user"
# Snapshot keys of a local workspace: `local/<conv>/<ms>.zip`. Nothing is
# stored under them — the key only says "this manifest lists a directory".
LOCAL_KEY_PREFIX = "local"
ADHOC_DIR = "_adhoc"
_PID_DIR = "/tmp/.dra_exec"
# $1 = pid file, $2 = the command. The shell leads its own session (setsid),
# so a timeout / kill can end everything the command started.
_WRAP = 'mkdir -p "${1%/*}"; echo $$ > "$1"; exec bash -c "$2"'
# A command too long for one argument (Linux allows 128 KiB each — inside the
# container too, whatever the host is): it arrives on stdin, is saved beside
# the pid file and run from there, with stdin closed as for any command.
_WRAP_STDIN = 'mkdir -p "${1%/*}"; echo $$ > "$1"; cat > "$1.sh"; exec bash "$1.sh" < /dev/null'
_ARG_MAX_BYTES = 96 * 1024
_CONV_ID = re.compile(r"^[A-Za-z0-9_-]{1,80}$")
_DOCKER_CALL_TIMEOUT = 120
_EXCL_FILES = {".DS_Store", "Thumbs.db", ".profile", ".bashrc", ".bash_logout",
               ".sudo_as_admin_successful", ".wget-hsts"}


class DockerError(Exception):
    """The Docker engine (not the command) failed."""


# docker's own words for "that container does not exist (any more)": the
# exec was never created, so the command did not start and may run again.
_GONE = ("No such container", "is not running")


def _container_gone(stderr: str) -> bool:
    return any(m in stderr for m in _GONE)


def mirror_dirs() -> Tuple[str, ...]:
    """Top-level names the turn's read-only mirrors use (project/,
    memories/, skills/). Each is a tmpfs of the container (`create`), never
    the host directory: Docker Desktop's file sharing keeps a chmod made in
    the container as an attribute and does not enforce it (measured: the
    agent wrote into a `chmod -R a-w` mirror), and a mirror on the host
    outlived any turn whose cleanup did not run. Also why these names are
    never the workspace's content (listing, archive)."""
    return (config.sandbox_project_dir, config.sandbox_memory_dir, config.sandbox_skills_dir)


def _rmtree(path: str) -> None:
    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=_make_writable)
    else:
        shutil.rmtree(path, onerror=_make_writable)


def enabled() -> bool:
    return config.sandbox_backend == "docker"


# ============================================================================
# The conversation's workspace directory
# ============================================================================

def adhoc_workspace_dir() -> str:
    """A throwaway workspace for a turn without a conversation (removed in
    cleanup; under this backend's own label so the boot sweep can clear what
    a killed backend left without touching another backend's)."""
    return os.path.join(config.workspace_root, ADHOC_DIR, _owner_label(), uuid.uuid4().hex)


def workspace_dir(conversation_id: Optional[str]) -> Optional[str]:
    """Host directory of a conversation's workspace, or None for an id that
    is not a plain token (the id becomes a path component)."""
    if not conversation_id or not _CONV_ID.match(conversation_id) or conversation_id == ADHOC_DIR:
        return None
    return os.path.join(config.workspace_root, conversation_id)


def snapshot_key(conversation_id: str) -> str:
    return f"{LOCAL_KEY_PREFIX}/{conversation_id}/{int(time.time() * 1000)}.zip"


def is_local_key(key: Any) -> bool:
    return isinstance(key, str) and key.startswith(LOCAL_KEY_PREFIX + "/")


def file_url(conversation_id: str, path: str) -> str:
    """The URL the frontend itself builds for a workspace file."""
    return f"/api/workspace-file/{conversation_id}?path={quote(path, safe='')}"


def parse_file_url(url: Any) -> Optional[Tuple[str, str]]:
    """(conversation id, workspace path) of a `file_url`, else None."""
    if not isinstance(url, str) or not url.startswith("/api/workspace-file/"):
        return None
    parsed = urlparse(url)
    conv = parsed.path[len("/api/workspace-file/"):]
    path = (parse_qs(parsed.query).get("path") or [""])[0]
    if not conv or "/" in conv or not path:
        return None
    return conv, path


def resolve_file(conversation_id: Optional[str], rel: str) -> Optional[str]:
    """Host path of a workspace file, confined to the conversation's
    directory after symlinks are resolved (the agent can create links, and a
    link to /etc/passwd or to another conversation must not be served)."""
    root = workspace_dir(conversation_id)
    if not root or not rel or rel.startswith(("/", "\\")) or "\\" in rel:
        return None
    if any(part in ("", ".", "..") for part in rel.split("/")):
        return None
    real_root = os.path.realpath(root)
    full = os.path.realpath(os.path.join(real_root, rel))
    if os.path.commonpath([real_root, full]) != real_root or not os.path.isfile(full):
        return None
    return full


def open_file(conversation_id: Optional[str], rel: str) -> Optional[IO]:
    """A workspace file opened for reading: `resolve_file`'s rule, held at the
    open too (each directory of the resolved path with O_NOFOLLOW, so a link
    swapped in after the check is refused). Blocking."""
    full = resolve_file(conversation_id, rel)
    if not full:
        return None
    real_root = os.path.realpath(workspace_dir(conversation_id))
    parts = os.path.relpath(full, real_root).split(os.sep)
    fd = out = None
    try:
        fd = os.open(real_root, os.O_RDONLY | os.O_DIRECTORY)
        for part in parts[:-1]:
            nxt = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = nxt
        out = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        if not stat.S_ISREG(os.fstat(out).st_mode):
            return None
        f, out = os.fdopen(out, "rb"), None
        return f
    except OSError:
        return None
    finally:
        for d in (fd, out):
            if d is not None:
                os.close(d)


def write_file(conversation_id: Optional[str], rel: str, data: Union[bytes, IO]) -> bool:
    """Write a workspace file from the host (`data`: bytes or an open file). Never through a symlink the agent
    made: each directory is opened with O_NOFOLLOW under the previous one, so
    a link swapped in at any moment is refused rather than followed out of the
    workspace (2026-11-23: `ln -s <host dir> tasks` made `dra-task get` write
    there). Atomic: a reader sees the old file or the new one. False when it
    cannot be written. Blocking."""
    root = workspace_dir(conversation_id)
    parts = rel.split("/") if rel else []
    if not root or not parts or "\\" in rel or any(p in ("", ".", "..") for p in parts):
        return False
    dir_flags = os.O_RDONLY | os.O_DIRECTORY
    fd = tmp = None
    try:
        os.makedirs(root, exist_ok=True)
        fd = os.open(root, dir_flags)
        for part in parts[:-1]:
            try:
                os.mkdir(part, 0o755, dir_fd=fd)
            except FileExistsError:
                pass
            nxt = os.open(part, dir_flags | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = nxt
        name = f".{uuid.uuid4().hex}.tmp"
        out = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644, dir_fd=fd)
        tmp = name
        with os.fdopen(out, "wb") as f:
            if isinstance(data, (bytes, bytearray)):
                f.write(data)
            else:
                shutil.copyfileobj(data, f, 1 << 20)
            os.fchmod(f.fileno(), 0o644)
        os.replace(tmp, parts[-1], src_dir_fd=fd, dst_dir_fd=fd)   # replaces a link, never follows it
        tmp = None
        return True
    except OSError as e:
        logger.warning(f"Workspace file {rel!r} of {conversation_id} not written: {e}")
        return False
    finally:
        if fd is not None:
            if tmp is not None:
                try:
                    os.unlink(tmp, dir_fd=fd)
                except OSError:
                    pass
            os.close(fd)


def scan(root: str) -> Dict[str, list]:
    """path → [mtime, size], the shape of the in-sandbox scan
    (sandbox_manager.RECURSIVE_FILE_SCAN_CODE), without the home's clutter."""
    out: Dict[str, list] = {}
    exclude_dirs = {".git", "__pycache__", ".ipynb_checkpoints", "node_modules", ".cache"}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in exclude_dirs]
        if dirpath == root:
            # pip --user, npm, matplotlib … pile up in this HOME across turns
            # (thousands of files after one `pip install --user`).
            dirnames[:] = [d for d in dirnames if not is_home_clutter(d)]
        for fn in filenames:
            if fn in _EXCL_FILES:
                continue
            full = os.path.join(dirpath, fn)
            try:
                st = os.stat(full)
            except OSError:
                continue
            out[os.path.relpath(full, root).replace(os.sep, "/")] = [st.st_mtime, st.st_size]
    return out


def is_home_clutter(name: str) -> bool:
    """A top-level dot directory other than `.git`. The workspace is the
    container's HOME, so tools leave `.local`, `.npm`, `.config`, `.cache` …
    in it: kept on disk (a later turn finds its `pip install --user`), but
    not the workspace's content — out of the listing and the archive."""
    return name.startswith(".") and name != ".git"


def live_manifest(conversation_id: Optional[str]) -> Optional[Dict[str, Any]]:
    """The workspace directory as it is now, or None when it holds nothing.
    Blocking."""
    root = workspace_dir(conversation_id)
    if not root or not os.path.isdir(root):
        return None
    manifest = build_manifest(root, mirror_dirs())
    return manifest if manifest["total_files"] else None


def build_manifest(root: str, exclude_root_dirs=()) -> Dict[str, Any]:
    """The snapshot manifest's shape (sandbox_manager._SNAPSHOT_CREATE_PY) for
    a directory: same exclusions, `.git` contents counted but not listed."""
    excl_dirs = set(config.snapshot_exclude_dirs)
    excl_root = set(exclude_root_dirs)
    files: Dict[str, list] = {}
    git_repos: List[str] = []
    total = count = 0
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in excl_dirs]
        rel_dir = os.path.relpath(dirpath, root).replace(os.sep, "/")
        if rel_dir == ".":
            dirnames[:] = [d for d in dirnames if d not in excl_root and not is_home_clutter(d)]
        if ".git" in dirnames:
            git_repos.append("" if rel_dir == "." else rel_dir)
        in_git = "/.git/" in f"/{rel_dir}/"
        for fn in filenames:
            if fn in _EXCL_FILES or fn.endswith(".pyc"):
                continue
            full = os.path.join(dirpath, fn)
            if os.path.islink(full):
                continue
            try:
                st = os.stat(full)
            except OSError:
                continue
            total += st.st_size
            count += 1
            if not in_git:
                files[fn if rel_dir == "." else f"{rel_dir}/{fn}"] = [round(st.st_mtime, 3), st.st_size]
    listable, listable_size = len(files), listing_size(files)
    files, truncated = newest_files(files, config.workspace_list_max_files)
    return {"files": files, "git_repos": git_repos, "total_files": count, "total_size": total,
            "zip_size": 0, "files_truncated": truncated, "files_total": listable,
            "files_size": listable_size,
            "generated_at": round(time.time(), 3),
            "local": True}


def folder_opener() -> Optional[str]:
    """Which file manager can show a workspace directory on the machine
    running the backend: "finder" (macOS), "files" (a Linux desktop session
    with xdg-open), or None (headless, other systems). The workspace panel
    offers its open-folder button only then."""
    if sys.platform == "darwin":
        return "finder"
    if (sys.platform.startswith("linux") and shutil.which("xdg-open")
            and (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))):
        return "files"
    return None


def open_in_file_manager(path: str) -> None:
    """Show `path` in the host's file manager (a server-derived workspace
    directory, passed as one argv item, no shell). Raises OSError /
    subprocess.SubprocessError when that fails. Blocking."""
    kind = folder_opener()
    if kind is None:
        raise OSError("no file manager on this machine")
    cmd = ["open", path] if kind == "finder" else ["xdg-open", path]
    subprocess.run(cmd, check=True, timeout=15, stdin=subprocess.DEVNULL,
                   stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)


def has_content(root: Optional[str]) -> bool:
    """A workspace directory that holds anything (empty mount-point
    directories of a turn that never cleaned up do not count)."""
    if not root or not os.path.isdir(root):
        return False
    for name in os.listdir(root):
        path = os.path.join(root, name)
        if name in mirror_dirs() and os.path.isdir(path) and not os.listdir(path):
            continue
        return True
    return False


def cloud_snapshot_key(conv: Optional[dict]) -> Optional[str]:
    """The conversation's newest snapshot when it is an OSS object of the
    e2b days (its workspace is not in a directory yet), else None."""
    import json
    try:
        keys = [k for k in json.loads((conv or {}).get("snapshot_keys") or "[]") if isinstance(k, str)]
    except (ValueError, TypeError):
        return None
    # An e2bsbx key (javis.md §P3.27) names a paused e2b sandbox, not an
    # object: nothing to import from here (moving it is P3's migration).
    return keys[0] if keys and not is_local_key(keys[0]) and not keys[0].startswith("e2bsbx/") else None


def import_snapshot_zip(zip_path: str, root: str) -> int:
    """Unpack an e2b workspace snapshot (paths relative to /home/user,
    regular files with their mode) into `root`, which must hold nothing yet.
    Built aside in this backend's throwaway area (cleared at boot if a crash
    interrupts it) and moved into place in one rename. Returns the file
    count. Blocking."""
    import zipfile
    tmp = os.path.join(config.workspace_root, ADHOC_DIR, _owner_label(), "import-" + uuid.uuid4().hex)
    os.makedirs(tmp)
    count = 0
    try:
        with zipfile.ZipFile(zip_path) as zf:
            for info in zf.infolist():
                name = info.filename
                parts = name.rstrip("/").split("/")
                if (not name or name.startswith("/") or "\\" in name
                        or any(p in ("", ".", "..") for p in parts)):
                    logger.warning(f"Snapshot member skipped: {name!r}")
                    continue
                target = os.path.join(tmp, *parts)
                if info.is_dir():
                    os.makedirs(target, exist_ok=True)
                    continue
                os.makedirs(os.path.dirname(target), exist_ok=True)
                with zf.open(info) as src, open(target, "wb") as dst:
                    shutil.copyfileobj(src, dst, 1024 * 1024)
                mode = (info.external_attr >> 16) & 0o777
                if mode:
                    os.chmod(target, mode | stat.S_IRUSR | stat.S_IWUSR)
                count += 1
        if os.path.isdir(root):
            if has_content(root):
                raise FileExistsError(root)
            _rmtree(root)
        os.makedirs(os.path.dirname(root), exist_ok=True)
        os.rename(tmp, root)
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    return count


def _make_writable(func, path, _exc):
    # Read-only mirrors (project/, memories/, skills/) are chmod a-w.
    try:
        os.chmod(os.path.dirname(path), stat.S_IRWXU)
        os.chmod(path, stat.S_IRWXU)
        func(path)
    except OSError:
        pass


def remove_workspace(conversation_id: Optional[str]) -> bool:
    """Delete a conversation's workspace directory (the conversation was
    deleted). Blocking."""
    root = workspace_dir(conversation_id)
    if not root or not os.path.isdir(root):
        return False
    _rmtree(root)
    return not os.path.exists(root)


def remove_mountpoints(workspace: str) -> None:
    """The empty directories Docker made on the host for the mirrors'
    tmpfs mount points. Only empty ones: a non-empty one is the
    workspace's own (the mount merely hid it for the turn). Blocking."""
    for name in mirror_dirs():
        path = os.path.join(workspace, name)
        try:
            if not os.path.islink(path) and os.path.isdir(path) and not os.listdir(path):
                os.rmdir(path)
        except OSError:
            pass


# ============================================================================
# Docker CLI
# ============================================================================

def _owner_label() -> str:
    """Containers of THIS backend: its workspace root and its port. Two
    checkouts may share one machine, and a second backend started from the
    same checkout (an isolated check on another port) must not sweep the
    first one's running turns."""
    return hashlib.sha1(f"{config.workspace_root}:{os.environ.get('BIND_PORT', '6333')}".encode()).hexdigest()[:12]


def _docker(args: List[str], *, data: Union[bytes, IO, None] = None,
            timeout: Optional[float] = _DOCKER_CALL_TIMEOUT,
            env: Optional[Dict[str, str]] = None) -> subprocess.CompletedProcess:
    kwargs: Dict[str, Any] = {"stdout": subprocess.PIPE, "stderr": subprocess.PIPE, "timeout": timeout}
    if env:
        kwargs["env"] = {**os.environ, **env}
    if data is None:
        kwargs["stdin"] = subprocess.DEVNULL
    elif isinstance(data, (bytes, bytearray)):
        kwargs["input"] = bytes(data)
    else:
        kwargs["stdin"] = data
    try:
        return subprocess.run([config.docker_bin, *args], **kwargs)
    except FileNotFoundError as e:
        raise DockerError(
            f"`{config.docker_bin}` not found — DRA_SANDBOX_BACKEND=docker needs a Docker engine "
            f"(Docker Desktop, OrbStack, colima …)") from e


def _text(raw: Optional[bytes]) -> str:
    return (raw or b"").decode("utf-8", "replace")


def _engine_failed(code: int, stderr: str) -> bool:
    """docker exec's own failure (container gone, daemon down) rather than
    the command's exit code."""
    head = stderr.lstrip()[:200]
    return code != 0 and (head.startswith("Error response from daemon")
                          or head.startswith("Cannot connect to the Docker daemon")
                          or "No such container" in head)


def image_available() -> bool:
    try:
        return _docker(["image", "inspect", config.docker_image], timeout=30).returncode == 0
    except (DockerError, subprocess.TimeoutExpired):
        return False


def sweep_stale() -> int:
    """Remove this checkout's leftover sandbox containers (a backend that was
    killed mid-turn never ran its cleanup). Blocking; call at startup."""
    # Throwaway workspaces (turns without a conversation) of the same kind.
    shutil.rmtree(os.path.join(config.workspace_root, ADHOC_DIR, _owner_label()), ignore_errors=True)
    try:
        res = _docker(["ps", "-aq", "--filter", f"label=dra.owner={_owner_label()}"], timeout=30)
    except (DockerError, subprocess.TimeoutExpired):
        return 0
    ids = _text(res.stdout).split()
    if ids:
        try:
            _docker(["rm", "-f", *ids], timeout=60)
        except (DockerError, subprocess.TimeoutExpired):
            return 0
    return len(ids)


# ============================================================================
# The sandbox object
# ============================================================================

class _Handle:
    """A background command (e2b's CommandHandle: pid, wait, kill)."""

    def __init__(self, sbx: "DockerSandbox", proc: subprocess.Popen, pid_file: str,
                 timeout: Optional[float]):
        self._sbx = sbx
        self._proc = proc
        self._pid_file = pid_file
        self._killed = False
        self._result: Optional[CommandResult] = None
        self._lock = threading.Lock()
        self.pid = proc.pid
        self._timer: Optional[threading.Timer] = None
        if timeout:
            self._timer = threading.Timer(timeout, self.kill)
            self._timer.daemon = True
            self._timer.start()

    def wait(self, on_pty=None, on_stdout: Optional[Callable[[str], None]] = None,
             on_stderr: Optional[Callable[[str], None]] = None) -> CommandResult:
        with self._lock:
            if self._result is None:
                err: List[bytes] = []
                t = threading.Thread(target=lambda: err.append(self._proc.stderr.read()), daemon=True)
                t.start()
                out: List[str] = []
                # Incremental: a chunk can end in the middle of a multi-byte
                # character (30 U+FFFD in 200k CJK characters, measured).
                decoder = codecs.getincrementaldecoder("utf-8")("replace")
                while True:
                    chunk = self._proc.stdout.read1(65536)
                    text = decoder.decode(chunk, final=not chunk)
                    if text:
                        out.append(text)
                        if on_stdout:
                            on_stdout(text)
                    if not chunk:
                        break
                code = self._proc.wait()
                t.join(timeout=5)
                if self._timer:
                    self._timer.cancel()
                stderr = _text(err[0] if err else b"")
                if _engine_failed(code, stderr):
                    # The container is gone: say so (not as the command's
                    # exit code), and have the next command bring it back.
                    if _container_gone(stderr):
                        self._sbx._suspect = True
                    raise DockerError(stderr.strip()[:500])
                if on_stderr and stderr:
                    on_stderr(stderr)
                self._result = CommandResult(stderr=stderr, stdout="".join(out), exit_code=code,
                                             error="killed" if self._killed else None)
        r = self._result
        if r.exit_code != 0:
            raise CommandExitException(stderr=r.stderr, stdout=r.stdout, exit_code=r.exit_code, error=r.error)
        return r

    def kill(self) -> bool:
        self._killed = True
        self._sbx._kill_session(self._pid_file)
        try:
            self._proc.terminate()
        except OSError:
            pass
        return True

    def disconnect(self) -> None:
        pass


class _Commands:
    def __init__(self, sbx: "DockerSandbox"):
        self._sbx = sbx

    def run(self, cmd: str, background: Optional[bool] = None, envs: Optional[Dict[str, str]] = None,
            user: Optional[str] = None, cwd: Optional[str] = None,
            on_stdout: Optional[Callable[[str], None]] = None,
            on_stderr: Optional[Callable[[str], None]] = None,
            stdin: Optional[bool] = None, timeout: Optional[float] = 60,
            request_timeout: Optional[float] = None):
        """e2b's `commands.run`: a CommandResult, CommandExitException for a
        non-zero exit, a handle when `background`. `timeout` 0/None = none.

        A container that is gone (Docker restarted, OOM, its lifetime ran
        out) is started again on the same workspace first — see
        DockerSandbox._revive — and a command docker refused for that reason
        runs once more: it never started."""
        sbx = self._sbx
        gen = sbx._generation
        if sbx._suspect:
            sbx._revive(gen)
            gen = sbx._generation
        try:
            return self._run_once(cmd, background, envs, user, cwd, on_stdout, on_stderr, timeout)
        except DockerError as e:
            if background or not sbx._may_revive(e):
                raise
            sbx._revive(gen)
            return self._run_once(cmd, background, envs, user, cwd, on_stdout, on_stderr, timeout)

    def _run_once(self, cmd, background, envs, user, cwd, on_stdout, on_stderr, timeout):
        sbx = self._sbx
        envs = {k: str(v) for k, v in (envs or {}).items()}
        pid_file = f"{_PID_DIR}/{uuid.uuid4().hex}"
        script = cmd.encode("utf-8", "replace")
        long = len(script) > _ARG_MAX_BYTES
        argv = [config.docker_bin, "exec", "-w", cwd or HOME] + (["-i"] if long else [])
        if user:
            argv += ["-u", user]
        for name in envs:
            # Name only: docker copies the value from this process's
            # environment, so a key never shows up in the host's `ps`.
            argv += ["-e", name]
        argv += [sbx.sandbox_id, "setsid", "-w", "bash", "-c"]
        argv += [_WRAP_STDIN, "dra-exec", pid_file] if long else [_WRAP, "dra-exec", pid_file, cmd]
        try:
            proc = subprocess.Popen(argv, stdin=subprocess.PIPE if long else subprocess.DEVNULL,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    env={**os.environ, **envs})
        except FileNotFoundError as e:
            raise DockerError(f"`{config.docker_bin}` not found") from e
        if long:
            # Nothing reads the command's output yet, but `cat` takes the
            # whole script before the command starts, so this cannot block.
            try:
                proc.stdin.write(script)
                proc.stdin.close()
            except OSError:
                pass  # the exec already failed; its exit code / stderr say why
            # communicate() flushes a stdin it finds; before 3.12 that raises on
            # a closed one, and the command's result was lost.
            proc.stdin = None
        if background:
            return _Handle(sbx, proc, pid_file, timeout)
        if on_stdout or on_stderr:
            return _Handle(sbx, proc, pid_file, timeout).wait(on_stdout=on_stdout, on_stderr=on_stderr)
        try:
            out, err = proc.communicate(timeout=timeout or None)
        except subprocess.TimeoutExpired:
            sbx._kill_session(pid_file)
            proc.kill()
            proc.communicate()
            raise TimeoutError(f"Command timeout: exceeded {timeout}s in sandbox {sbx.sandbox_id}")
        stdout, stderr = _text(out), _text(err)
        if _engine_failed(proc.returncode, stderr):
            raise DockerError(stderr.strip()[:500])
        if proc.returncode == 137 and not sbx._alive():
            # SIGKILL because the container went away under it (measured: a
            # bare 137 with empty output, which the model took for a timeout).
            sbx._suspect = True
            stderr = KILLED_NOTE + stderr
        if proc.returncode != 0:
            raise CommandExitException(stderr=stderr, stdout=stdout, exit_code=proc.returncode, error=None)
        return CommandResult(stderr=stderr, stdout=stdout, exit_code=0, error=None)


class _Files:
    """Through the container (not the mounted directory), so a path outside
    /home/user and the file's owner behave as in e2b."""

    def __init__(self, sbx: "DockerSandbox"):
        self._sbx = sbx

    def _exec(self, args: List[str], data: Union[bytes, IO, None] = None) -> subprocess.CompletedProcess:
        sbx = self._sbx
        gen = sbx._generation
        if sbx._suspect:
            sbx._revive(gen)
            gen = sbx._generation
        try:
            return self._exec_once(args, data)
        except DockerError as e:
            # A stream was consumed by the failed attempt: only bytes go again.
            if not sbx._may_revive(e) or not (data is None or isinstance(data, (bytes, bytearray))):
                raise
            sbx._revive(gen)
            return self._exec_once(args, data)

    def _exec_once(self, args: List[str], data: Union[bytes, IO, None]) -> subprocess.CompletedProcess:
        argv = ["exec"] + (["-i"] if data is not None else []) + ["-w", HOME, self._sbx.sandbox_id, *args]
        res = _docker(argv, data=data, timeout=600)
        if _engine_failed(res.returncode, _text(res.stderr)):
            raise DockerError(_text(res.stderr).strip()[:500])
        return res

    def read(self, path: str, format: str = "text", **_kw):
        res = self._exec(["cat", "--", path])
        if res.returncode != 0:
            raise FileNotFoundError(_text(res.stderr).strip() or path)
        return res.stdout if format == "bytes" else _text(res.stdout)

    def write(self, path: str, data: Union[str, bytes, IO], **_kw) -> None:
        if isinstance(data, str):
            data = data.encode("utf-8")
        elif not isinstance(data, (bytes, bytearray)):
            try:
                data.fileno()
            except (AttributeError, OSError, ValueError):
                data = data.read()
                if isinstance(data, str):
                    data = data.encode("utf-8")
        res = self._exec(["sh", "-c", 'mkdir -p -- "$(dirname -- "$1")" && cat > "$1"', "sh", path], data=data)
        if res.returncode != 0:
            raise OSError(f"write {path}: {_text(res.stderr).strip()[:300]}")

    def write_files(self, files: List[Dict[str, Any]], **_kw) -> None:
        for entry in files:
            self.write(entry["path"], entry["data"])

    def remove(self, path: str, **_kw) -> None:
        self._exec(["rm", "-rf", "--", path])


KILLED_NOTE = ("[sandbox] The container stopped while this command was running (Docker engine) and "
               "the command was killed; the next command starts it again on the same workspace.\n")
REVIVED_NOTE = ("[sandbox] The container had stopped (Docker engine) and was started again on the same "
                "workspace: files are intact, but packages installed outside /home/user and background "
                "processes started earlier are gone.\n")


class DockerSandbox:
    def __init__(self, sandbox_id: str, workspace: str, run_args: Optional[List[str]] = None,
                 envs: Optional[Dict[str, str]] = None, proxy_ca: Optional[bytes] = None):
        self.sandbox_id = sandbox_id
        self.workspace = workspace
        self.commands = _Commands(self)
        self.files = _Files(self)
        # What `_revive` needs to start the same container again.
        self._run_args = run_args
        self._envs = envs or {}
        self._proxy_ca = proxy_ca
        self._provision: Dict[str, Callable[["DockerSandbox"], Any]] = {}
        self._revive_lock = threading.RLock()
        self._generation = 0      # bumped by every revival
        self._suspect = False     # a background command saw the container gone
        self._reviving: Optional[int] = None  # the thread replaying provisioning
        self._closed = False
        self._note: Optional[str] = None

    @classmethod
    def create(cls, workspace: str, envs: Optional[Dict[str, str]] = None,
               timeout: Optional[int] = None, proxy_ca: Optional[bytes] = None) -> "DockerSandbox":
        """Start the turn's container with `workspace` mounted at /home/user.
        It removes itself after `timeout` seconds even if nobody kills it.
        `proxy_ca`: this turn goes through the local egress proxy (envs carry
        HTTPS_PROXY) — make the host reachable and trust the proxy's CA.
        Blocking."""
        new_dir = not os.path.isdir(workspace)
        # Owner-only at the top: the files below are made by the container's
        # user with its own (wide) modes.
        private_dir(config.workspace_root,
                    adopt=config.workspace_root == data_path("workspaces"))  # not the user's own directory
        os.makedirs(workspace, exist_ok=True)
        if new_dir and hasattr(os, "geteuid") and os.geteuid() == 0:
            # A root backend on Linux: the container's `user` (uid 1000) must
            # be able to write its own home.
            try:
                os.chown(workspace, 1000, 1000)
            except OSError as e:
                logger.warning(f"Workspace {workspace} not chowned to the sandbox user: {e}")
        envs = {k: str(v) for k, v in (envs or {}).items()}
        name = f"dra-{uuid.uuid4().hex[:12]}"
        args = ["run", "-d", "--rm", "--init", "--pull=never", "--name", name,
                "--label", "dra.sandbox=1", "--label", f"dra.owner={_owner_label()}",
                "-v", f"{os.path.abspath(workspace)}:{HOME}", "-w", HOME]
        for d in mirror_dirs():
            # The read-only mirrors: container-only, enforced, gone with it.
            # `exec`: skills carry scripts (docker's tmpfs default is noexec).
            args += ["--tmpfs", f"{HOME}/{d}:exec,mode=0755"]
        if config.docker_memory:
            args += ["--memory", config.docker_memory]
        if config.docker_cpus:
            args += ["--cpus", config.docker_cpus]
        if config.docker_pids_limit:
            args += ["--pids-limit", config.docker_pids_limit]
        if proxy_ca:
            # Built into Docker Desktop; on Linux this maps it to the bridge gateway.
            args += ["--add-host", "host.docker.internal:host-gateway"]
        for key in envs:
            args += ["-e", key]
        args += [config.docker_image, "sleep", str(int(timeout or config.sandbox_timeout))]
        sbx = cls(name, workspace, run_args=args, envs=envs, proxy_ca=proxy_ca)
        sbx._start()
        logger.info(f"🐳 Container {name} started on {workspace}")
        return sbx

    def _start(self) -> None:
        res = _docker(self._run_args, env=self._envs)
        if res.returncode != 0:
            err = _text(res.stderr).strip()
            if "No such image" in err or "Unable to find image" in err:
                raise DockerError(
                    f"Docker image {config.docker_image!r} not found — build it once with "
                    f"`bash scripts/build_docker_sandbox.sh`")
            raise DockerError(f"docker run failed: {err[:500]}")
        try:
            self._own_mirrors()
            if self._proxy_ca:
                self._trust_ca(self._proxy_ca)
        except Exception:
            _docker(["rm", "-f", self.sandbox_id], timeout=60)  # no half-made container
            raise

    def _own_mirrors(self) -> None:
        """The tmpfs mount points are root's; the mirrors are written by
        `user` (each install lifts the bits on its own directory first).
        Read-only until then: a turn without, say, a memory mirror must not
        have a writable `memories/` that swallows writes (measured: the agent
        `touch`ed into the empty mount points)."""
        dirs = [f"{HOME}/{d}" for d in mirror_dirs()]
        res = _docker(["exec", "-u", "root", self.sandbox_id,
                       "install", "-d", "-o", "user", "-g", "user", "-m", "0555", *dirs], timeout=60)
        if res.returncode != 0:
            raise DockerError(f"mirror mounts not prepared: {_text(res.stderr).strip()[:300]}")

    def _trust_ca(self, pem: bytes) -> None:
        """Add a CA to the container's system bundle (the bundle the sandbox
        env points python / node / curl at)."""
        res = _docker(["exec", "-i", "-u", "root", self.sandbox_id, "sh", "-c",
                       "cat > /usr/local/share/ca-certificates/dra-egress-proxy.crt "
                       "&& update-ca-certificates >/dev/null 2>&1"], data=pem, timeout=60)
        if res.returncode != 0:
            raise DockerError(f"proxy CA not installed: {_text(res.stderr).strip()[:300]}")

    # ── Coming back after the container is gone ─────────────────────────

    def on_revive(self, key: str, fn: Callable[["DockerSandbox"], Any]) -> None:
        """Register a step that rebuilds container-side state (CLI tools, the
        init script, mirrors, the MCP list) after `_revive`. Same key =
        replaced (a mirror installed again). Run in registration order."""
        self._provision[key] = fn

    def _may_revive(self, e: Exception) -> bool:
        return (self._run_args is not None and not self._closed
                and self._reviving != threading.get_ident() and _container_gone(str(e)))

    def _revive(self, seen_generation: int) -> None:
        """Start this container again under the same name (every holder of
        this object — the bridge, background sub-agents — keeps working),
        then replay the provisioning steps. The workspace is the host
        directory, so nothing in it is lost; packages installed outside it
        and running processes are. A concurrent caller that saw the same
        generation waits here and finds it already done."""
        if self._run_args is None or self._closed:
            raise DockerError(f"sandbox {self.sandbox_id} is closed")
        with self._revive_lock:
            if self._generation != seen_generation or self._reviving == threading.get_ident():
                return
            self._suspect = False
            if self._alive():
                return
            logger.warning(f"🐳 Container {self.sandbox_id} is gone — starting it again on {self.workspace}")
            _docker(["rm", "-f", self.sandbox_id], timeout=60)
            self._reviving = threading.get_ident()
            try:
                self._start()
                self._generation += 1
                for key, fn in list(self._provision.items()):
                    try:
                        fn(self)
                    except Exception as e:
                        logger.warning(f"Re-provisioning step {key!r} failed in {self.sandbox_id}: {e}")
            finally:
                self._reviving = None
            self._note = REVIVED_NOTE

    def take_note(self) -> Optional[str]:
        """Once, after a revival: what the model should know was lost. Taken
        by the model's own bash path (sandbox_manager.execute_bash_async) —
        not by whichever internal command (the bridge watcher, a TODO read)
        happens to run first after the revival."""
        note, self._note = self._note, None
        return note

    def _alive(self) -> bool:
        try:
            res = _docker(["inspect", "-f", "{{.State.Running}}", self.sandbox_id], timeout=30)
        except (DockerError, subprocess.TimeoutExpired):
            return True  # cannot tell: say nothing
        return res.returncode == 0 and _text(res.stdout).strip() == "true"

    # ─────────────────────────────────────────────────────────────────────

    def _kill_session(self, pid_file: str) -> None:
        """End everything the command behind `pid_file` started."""
        script = (f'for i in 1 2 3 4 5; do [ -s {pid_file} ] && break; sleep 0.2; done; '
                  f'[ -s {pid_file} ] && pkill -KILL -s "$(cat {pid_file})"; rm -f {pid_file}')
        try:
            _docker(["exec", self.sandbox_id, "sh", "-c", script], timeout=30)
        except (DockerError, subprocess.TimeoutExpired) as e:
            logger.warning(f"Could not stop a command in {self.sandbox_id}: {e}")

    def scan_workspace(self) -> Dict[str, list]:
        return scan(self.workspace)

    def kill(self) -> bool:
        self._closed = True
        res = _docker(["rm", "-f", self.sandbox_id], timeout=60)
        return res.returncode == 0

    def set_timeout(self, timeout: int) -> None:
        """Nothing to extend: the workspace is a directory, so no save runs
        past the turn (and a container that outlives its `sleep` mid-turn is
        started again by the next command)."""

    def update_network(self, network: Dict) -> None:
        """Nothing to push: the local egress proxy reads the turn's rules
        (the context's own dict) on every request."""
