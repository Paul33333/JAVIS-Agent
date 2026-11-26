"""
Host-side access to a conversation's workspace, whichever backend holds it
(javis.md §P3.27 P2 — closes E2).

- **docker**: the host directory (`docker_sandbox.resolve_file`,
  `live_manifest`, `workspace_dir`), as before;
- **e2b with pause / resume**: the conversation's paused sandbox, through
  `e2b_persist.lease` (resumed for the read, paused again after);
- anything else (e2b in snapshot mode, a conversation with no workspace):
  `available()` is False and callers say so.

Reads return raw bytes: redaction stays with the caller, as before. Paths are
workspace-relative and checked by the caller (`javis_tasks._rel_ok`, the
endpoints' traversal checks); both backends confine them again after
symlinks are resolved, and never serve the read-only mirrors.
"""

import asyncio
import os
from typing import Any, Callable, Dict, Iterable, Optional

from sandbox import docker_sandbox, e2b_persist


class TooLarge(ValueError):
    pass


async def backend(conversation_id: Optional[str]) -> Optional[str]:
    """"docker", "e2b" or None for this conversation's workspace."""
    if not conversation_id:
        return None
    if docker_sandbox.enabled():
        return "docker"
    if e2b_persist.enabled() and await e2b_persist.has_workspace(conversation_id):
        return "e2b"
    return None


def available() -> bool:
    """Can this deployment read workspaces from the host at all?"""
    return docker_sandbox.enabled() or e2b_persist.enabled()


async def list_files(conversation_id: str) -> Optional[Dict[str, Any]]:
    kind = await backend(conversation_id)
    if kind == "docker":
        return await asyncio.to_thread(docker_sandbox.live_manifest, conversation_id)
    if kind == "e2b":
        try:
            return await e2b_persist.list_files(conversation_id)
        except e2b_persist.NoWorkspace:
            return None
    return None


async def stat(conversation_id: str, rel: str) -> Optional[int]:
    """The size of a workspace file, or None when it is not one."""
    kind = await backend(conversation_id)
    if kind == "docker":
        full = docker_sandbox.resolve_file(conversation_id, rel)
        return await asyncio.to_thread(os.path.getsize, full) if full else None
    if kind == "e2b":
        try:
            st = await e2b_persist.stat_file(conversation_id, rel)
        except e2b_persist.NoWorkspace:
            return None
        return st[1] if st else None
    return None


async def read(conversation_id: str, rel: str, max_bytes: int) -> Optional[bytes]:
    """A workspace file's raw bytes, None when it is not one; TooLarge over
    `max_bytes`."""
    kind = await backend(conversation_id)
    if kind == "docker":
        def _read():
            f = docker_sandbox.open_file(conversation_id, rel)
            if f is None:
                return None
            with f:
                if os.fstat(f.fileno()).st_size > max_bytes:
                    raise TooLarge(rel)
                return f.read()
        return await asyncio.to_thread(_read)
    if kind == "e2b":
        try:
            return await e2b_persist.read_file(conversation_id, rel, max_bytes)
        except e2b_persist.NoWorkspace:
            return None
        except ValueError as e:
            raise TooLarge(str(e))
    return None


def _copy(chunks: Iterable[bytes], dst: str, max_bytes: int,
          transform: Optional[Callable[[Iterable[bytes]], Iterable[bytes]]]) -> int:
    """Chunks into a new owner-only file at `dst`; its size. The cap is on
    what is read (a file still growing must not fill the disk). Blocking."""
    def capped():
        n = 0
        for c in chunks:
            n += len(c)
            if n > max_bytes:
                raise TooLarge(dst)
            yield c
    fd = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as out:
        for c in (transform(capped()) if transform else capped()):
            out.write(c)
        return out.tell()


async def export(conversation_id: str, rel: str, dst: str, max_bytes: int,
                 transform: Optional[Callable[[Iterable[bytes]], Iterable[bytes]]] = None) -> Optional[int]:
    """Copy a workspace file to a new host file as a stream (`transform`: the
    caller's redaction). Its size, None when it is not a file; TooLarge over
    `max_bytes`. On an error `dst` may be left half-written: the caller's."""
    kind = await backend(conversation_id)
    if kind == "docker":
        def _run():
            f = docker_sandbox.open_file(conversation_id, rel)
            if f is None:
                return None
            with f:
                return _copy(iter(lambda: f.read(1 << 20), b""), dst, max_bytes, transform)
        return await asyncio.to_thread(_run)
    if kind == "e2b":
        try:
            return await e2b_persist.export_file(
                conversation_id, rel, lambda chunks: _copy(chunks, dst, max_bytes, transform))
        except e2b_persist.NoWorkspace:
            return None
    return None


async def write_from(conversation_id: str, rel: str, src: str) -> bool:
    """`write` from a host file, as a stream."""
    kind = await backend(conversation_id)

    def _docker():
        with open(src, "rb") as f:
            return docker_sandbox.write_file(conversation_id, rel, f)
    if kind == "docker":
        return await asyncio.to_thread(_docker)
    if kind == "e2b":
        try:
            await e2b_persist.write_file_from(conversation_id, rel, src)
            return True
        except e2b_persist.NoWorkspace:
            return False
    return False


async def write(conversation_id: str, rel: str, data: bytes) -> bool:
    """Write a file into a workspace (the main line's `tasks/<id>/` reading
    copies, a running task's `from_javis/`). False when there is no workspace
    to write into, or the path cannot be written (a symlink in the way)."""
    kind = await backend(conversation_id)
    if kind == "docker":
        return await asyncio.to_thread(docker_sandbox.write_file, conversation_id, rel, data)
    if kind == "e2b":
        try:
            await e2b_persist.write_file(conversation_id, rel, data)
            return True
        except e2b_persist.NoWorkspace:
            return False
    return False
