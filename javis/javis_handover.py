"""
Files the main line hands to a task (`dra-task start / send --file`,
docs/architecture/javis.md §P3.35) — the way back of `dra-task get`.

The files are copied on the host at the moment of the command: read from the
workspace they are in (the main line's, or a task's original as
`tasks/ID/PATH`), scrubbed of secrets, and put into the task's `from_javis/`,
the one directory of a task's workspace the main line writes.

- **The task is not running** (a new or queued one, an ended one sent more
  work): they wait on this machine under `config.javis_handover_dir/<conv>/`
  (owner-only) and the next turn of that conversation copies them in
  (`AgentLoop._install_handover`), whatever starts it. A queued task has no
  workspace yet on e2b, and what it gets is the file as it was when handed over.
- **It is running**: straight into its workspace (`workspace_io.write`).

All or nothing: one bad path, and nothing is started or sent.
"""

import asyncio
import os
import re
import shutil
import uuid
from typing import Any, List, Optional, Tuple

from core.config import (
    config,
    logger,
    redact_secret_bytes,
    redact_secret_stream,
    safe_filename,
)

_CONV = re.compile(r"^[A-Za-z0-9_-]+$")
_TMP_PREFIX = ".tmp-"


class BadFile(ValueError):
    """Why the files cannot be handed over (for the model)."""


class Stage:
    """Files copied from their workspaces, not yet handed to anyone."""

    def __init__(self, path: str):
        self.path = path
        self.files: List[Tuple[str, int]] = []      # (name in from_javis/, bytes)

    def note(self) -> str:
        """What the task reads, under its brief / message."""
        lines = "\n".join(f"- {config.sandbox_handover_dir}/{n}（{_size(s)}）" for n, s in self.files)
        return f"\n\n[Javis 交来的文件]\n{lines}"

    def discard(self) -> None:
        shutil.rmtree(self.path, ignore_errors=True)


def _size(n: int) -> str:
    return f"{n / 1024 ** 3:.1f} GB" if n >= 1024 ** 3 else f"{n / 1024 / 1024:.1f} MB" if n >= 1024 * 1024 else f"{max(1, round(n / 1024))} KB" if n >= 1024 else f"{n} B"


def _conv_dir(conversation_id: Optional[str]) -> Optional[str]:
    if not conversation_id or not _CONV.match(conversation_id):
        return None
    return os.path.join(config.javis_handover_dir, conversation_id)


def _free_name(name: str, taken: set) -> str:
    """`name`, or `name-2`, … (two reports called report.md in one call)."""
    name = "".join(c for c in safe_filename(name) if c.isprintable()).strip() or "file"
    stem, ext = os.path.splitext(name)
    out, n = name, 1
    while out.casefold() in taken:
        n += 1
        out = f"{stem}-{n}{ext}"
    taken.add(out.casefold())
    return out


def _new_stage() -> Stage:
    os.makedirs(config.javis_handover_dir, mode=0o700, exist_ok=True)
    os.chmod(config.javis_handover_dir, 0o700)
    path = os.path.join(config.javis_handover_dir, _TMP_PREFIX + uuid.uuid4().hex)
    os.mkdir(path, 0o700)
    return Stage(path)


def _write(path: str, data: bytes) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)


def _max_bytes(backend: Optional[str]) -> int:
    return config.javis_handover_max_bytes_e2b if backend == "e2b" else config.javis_handover_max_bytes


async def collect(owner: str, mainline_id: str, refs: Any,
                  target_task: Optional[str] = None) -> Optional[Stage]:
    """The files `refs` name, staged; None when there are none. Raises BadFile."""
    from javis import javis_tasks
    from sandbox import workspace_io
    refs = [str(r).strip() for r in refs if str(r).strip()] if isinstance(refs, list) else []
    if not refs:
        return None
    if len(refs) > config.javis_handover_max_files:
        raise BadFile(f"at most {config.javis_handover_max_files} --file per command")
    sources, total = [], 0
    for ref in refs:
        src, why = await javis_tasks.resolve_ref(owner, mainline_id, ref)
        if src is None:
            raise BadFile(why)
        if target_task and src.get("task_id") == target_task:
            raise BadFile(f"{ref}: already task `{target_task}`'s own file; just name `{src['path']}` in the message")
        # Every size is checked before anything is copied.
        size = await workspace_io.stat(src["conversation_id"], src["path"])
        if size is None:
            raise BadFile(f"{ref}: cannot be read")
        cap = _max_bytes(await workspace_io.backend(src["conversation_id"]))
        if size > cap:
            raise BadFile(f"{ref}: too large ({_size(size)}, max {_size(cap)} per file)")
        total += size
        sources.append((ref, src, size, cap))
    if total > config.javis_handover_max_total_bytes:
        raise BadFile(f"{_size(total)} together (max {_size(config.javis_handover_max_total_bytes)} per command)")
    stage = await asyncio.to_thread(_new_stage)
    taken: set = set()
    try:
        # The parked copy and the task's own exist together for a moment.
        free = (await asyncio.to_thread(shutil.disk_usage, stage.path)).free
        if free - 2 * total < config.javis_handover_keep_free_bytes:
            raise BadFile(f"{_size(total)} would not leave enough free disk on the backend")
        for ref, src, size, cap in sources:
            name = _free_name(src["name"], taken)
            dst = os.path.join(stage.path, name)
            try:
                if size <= config.javis_task_get_max_bytes:      # whole: the full check, wrapped forms too
                    raw = await workspace_io.read(src["conversation_id"], src["path"], cap)
                    n = None
                    if raw is not None:
                        data = await asyncio.to_thread(redact_secret_bytes, raw)
                        await asyncio.to_thread(_write, dst, data)
                        n = len(data)
                else:
                    n = await workspace_io.export(src["conversation_id"], src["path"], dst, cap, redact_secret_stream)
            except workspace_io.TooLarge:
                raise BadFile(f"{ref}: grew over {_size(cap)} while it was copied")
            if n is None:
                raise BadFile(f"{ref}: cannot be read")
            stage.files.append((name, n))
    except BaseException as e:
        stage.discard()
        if isinstance(e, OSError):
            logger.warning(f"Handing files to a task failed: {e}")
            raise BadFile("the files could not be copied on the backend") from e
        raise
    return stage


def commit(stage: Stage, conversation_id: str) -> None:
    """Park the files for the conversation's next turn. A file of the same
    name handed over earlier and not picked up yet is replaced. Blocking."""
    dst = _conv_dir(conversation_id)
    if dst is None:
        raise ValueError(f"not a conversation id: {conversation_id!r}")
    os.makedirs(dst, mode=0o700, exist_ok=True)
    for name, _ in stage.files:
        os.replace(os.path.join(stage.path, name), os.path.join(dst, name))
    stage.discard()


async def deliver(stage: Stage, conversation_id: str) -> bool:
    """Into a running task's workspace, now."""
    from sandbox import workspace_io
    for name, _ in stage.files:
        if not await workspace_io.write_from(conversation_id, f"{config.sandbox_handover_dir}/{name}",
                                             os.path.join(stage.path, name)):
            return False
    return True


def pending(conversation_id: Optional[str]) -> List[Tuple[str, str]]:
    """(name, host path) of the files waiting for this conversation. Blocking."""
    d = _conv_dir(conversation_id)
    try:
        return [(n, os.path.join(d, n)) for n in sorted(os.listdir(d))] if d else []
    except (FileNotFoundError, NotADirectoryError):
        return []


def taken(conversation_id: str, path: str) -> None:
    """One waiting file is in the workspace now. Blocking."""
    try:
        os.unlink(path)
        os.rmdir(os.path.dirname(path))       # only once empty
    except OSError:
        pass


def discard(conversation_id: Optional[str]) -> None:
    """The conversation is gone, or its queued task will not start. Blocking."""
    d = _conv_dir(conversation_id)
    if d:
        shutil.rmtree(d, ignore_errors=True)


def sweep() -> None:
    """Half-made stages of a backend that stopped mid-command. Blocking."""
    try:
        names = os.listdir(config.javis_handover_dir)
    except OSError:
        return
    for n in names:
        if n.startswith(_TMP_PREFIX):
            shutil.rmtree(os.path.join(config.javis_handover_dir, n), ignore_errors=True)
