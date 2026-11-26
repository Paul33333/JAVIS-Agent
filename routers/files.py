"""
Files: /upload, /file-content (SSRF-guarded), /download-all, and the
snapshot-backed /workspace-archive + /workspace-file (redacted).
"""

import asyncio
import hashlib
import ipaddress
import json
import mimetypes
import os
import socket
import subprocess
import tempfile
import time
import uuid
import zipfile
from typing import Dict, List, Optional
from urllib.parse import quote, urlparse

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel
from starlette.background import BackgroundTask

from agent.vision import make_thumbnail, sniff_image_mime
from core.auth import get_api_or_jwt_user
from core.config import config, logger, redact_secret_bytes, safe_filename
from core.db import get_conversation
from routers.common import (
    _owns,
    _write_bytes,
)
from sandbox import (
    docker_sandbox,
    e2b_persist,
    preview_store,
    workspace_io,
    workspace_saves,
)
from sandbox.sandbox_manager import (
    _REDACT_FILE_MAX_BYTES,
    _cloud_enabled,
    adopt_cloud_workspace,
    download_snapshot_to_file,
    look_image_key,
    look_image_name_ok,
    upload_thumb_key,
    upload_thumb_url,
)

router = APIRouter()


# ============================================================================
# File Upload
# ============================================================================


def _make_upload_thumb(unique: str, owner: str) -> Optional[str]:
    """Blocking: store a small JPEG preview of an image upload (preview_store:
    the PRIVATE bucket, or this host's disk without OSS) and return the URL the chat chip renders (/upload-thumb, owner
    only). The model-side base64 attachment is a separate path entirely
    (AgentLoop.prepare()). Cosmetic only: any failure returns None, the
    upload itself never fails because of a thumbnail."""
    try:
        path = os.path.join(config.upload_file_path, unique)
        with open(path, "rb") as fh:
            if not sniff_image_mime(fh.read(16)):
                return None
            fh.seek(0)
            raw = fh.read(config.vision_decode_max_bytes)
        thumb = make_thumbnail(raw)
        if not thumb:
            return None
        preview_store.put(upload_thumb_key(owner, unique), thumb)
        return upload_thumb_url(unique)
    except Exception as e:
        logger.warning(f"Upload thumbnail failed for {unique}: {e}")
        return None


@router.post("/upload")
async def upload_files(files: List[UploadFile], current: tuple = Depends(get_api_or_jwt_user)):
    """Upload files for the next conversation turn. Saves to config.upload_file_path.
    Returns preview URLs for image uploads ({prefixed_name: url})."""
    saved = []
    for file in files:
        # Reject path-traversal filenames: os.path.join drops the base dir on an
        # absolute name, and '../' escapes it — either would let a caller write
        # anywhere on the host. Keep only the basename.
        safe = safe_filename(file.filename)
        if not safe:
            raise HTTPException(status_code=400, detail=f"Invalid filename: {file.filename!r}")

        # Random prefix: the upload dir is shared across users and was keyed by
        # the original basename, so (a) same-name uploads clobbered each other
        # and (b) any user could pass another user's filename in `file_name`
        # and have the agent read that file into their own sandbox.
        unique = f"{uuid.uuid4().hex[:8]}_{safe}"
        save_path = os.path.join(config.upload_file_path, unique)

        # Read in chunks with a size cap — an unbounded file.read() buffers the
        # whole upload in memory.
        content = bytearray()
        while chunk := await file.read(1024 * 1024):
            content.extend(chunk)
            if len(content) > config.upload_max_bytes:
                raise HTTPException(
                    status_code=413,
                    detail=f"File too large (max {config.upload_max_bytes // (1024 * 1024)}MB): {safe}",
                )
        await asyncio.to_thread(_write_bytes, save_path, bytes(content))
        saved.append(unique)
        logger.info(f"Uploaded file: {unique}")
    urls: Dict[str, str] = {}
    for unique in saved:
        url = await asyncio.to_thread(_make_upload_thumb, unique, current[0])
        if url:
            urls[unique] = url
    return {"files": saved, "urls": urls}


@router.get("/upload-thumb/{name}")
async def upload_thumb(name: str, current: tuple = Depends(get_api_or_jwt_user)):
    """An image upload's chat-chip thumbnail. The key is derived from the
    caller's own id, so a name — even a correct one — never reaches another
    user's thumbnail."""
    if not name or safe_filename(name) != name:
        raise HTTPException(status_code=404, detail="Not found")
    try:
        data = await asyncio.to_thread(preview_store.get, upload_thumb_key(current[0], name))
    except Exception:
        raise HTTPException(status_code=404, detail="Not found")
    return Response(content=data, media_type="image/jpeg",
                    headers={"Cache-Control": "private, max-age=86400"})


@router.get("/look-image/{conversation_id}/{name}")
async def look_image(conversation_id: str, name: str, current: tuple = Depends(get_api_or_jwt_user)):
    """The image a dra-look showed the model (the activity feed's preview).
    Same 404 for a foreign conversation as for a missing one."""
    if not look_image_name_ok(name):
        raise HTTPException(status_code=404, detail="Not found")
    conv = await get_conversation(conversation_id)
    if not conv or not _owns(conv, current[0]):
        raise HTTPException(status_code=404, detail="Not found")
    try:
        data = await asyncio.to_thread(preview_store.get, look_image_key(conversation_id, name))
    except Exception:
        raise HTTPException(status_code=404, detail="Not found")
    return Response(content=data, media_type="image/jpeg",
                    headers={"Cache-Control": "private, max-age=86400"})


# ============================================================================
# File Content Proxy (bypasses OSS CORS for in-browser preview)
# ============================================================================


def _assert_fetchable(url: str) -> None:
    """
    Guards the proxy against being used to reach the server's own network.

    Without this the endpoint is an open SSRF relay: it fetches any URL a caller
    supplies, with the backend's network position and credentials-free trust.
    """
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise HTTPException(status_code=400, detail="Only http/https URLs can be previewed")
    if not parsed.hostname:
        raise HTTPException(status_code=400, detail="Malformed URL")

    try:
        infos = socket.getaddrinfo(parsed.hostname, None)
    except socket.gaierror:
        raise HTTPException(status_code=400, detail="Cannot resolve host")

    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved:
            raise HTTPException(status_code=403, detail="Refusing to fetch an internal address")


@router.get("/file-content")
async def file_content_proxy(
    url: str = Query(..., description="File URL to fetch"),
    current: tuple = Depends(get_api_or_jwt_user),
):
    # getaddrinfo blocks — resolve off the event loop.
    await asyncio.to_thread(_assert_fetchable, url)
    try:
        # follow_redirects=False so a 3xx to an internal address can't bypass
        # the _assert_fetchable check that only vetted the original host.
        async with httpx.AsyncClient(timeout=30.0, follow_redirects=False) as client:
            resp = await client.get(url)
            resp.raise_for_status()
            content_type = resp.headers.get('content-type', 'application/octet-stream')
            return Response(content=resp.content, media_type=content_type)
    except httpx.HTTPStatusError as e:
        raise HTTPException(status_code=e.response.status_code, detail="Upstream fetch failed")
    except Exception as e:
        logger.warning(f"file-content proxy failed for {url}: {e}")
        raise HTTPException(status_code=502, detail="Failed to fetch file")


# ============================================================================
# Download-All Endpoint (zip bundle of all result files)
# ============================================================================

class DownloadAllRequest(BaseModel):
    files: Dict[str, str]

@router.post("/download-all")
async def download_all(request: DownloadAllRequest, current: tuple = Depends(get_api_or_jwt_user)):
    # On disk, not in memory: a local workspace's result file has no size cap.
    out_fd, out_path = tempfile.mkstemp(suffix=".zip", prefix="dra_files_")
    os.close(out_fd)
    with zipfile.ZipFile(out_path, 'w', zipfile.ZIP_DEFLATED) as zf:
        # follow_redirects=False so a 3xx can't smuggle a fetch past the per-URL
        # _assert_fetchable SSRF check below.
        async with httpx.AsyncClient(timeout=120.0, follow_redirects=False) as client:
            for filename, url in request.files.items():
                try:
                    local = docker_sandbox.parse_file_url(url)
                    if local:
                        # A local workspace's deliverable: read from disk
                        # (after the same ownership check as /workspace-file).
                        data = await _read_local_workspace_file(local[0], local[1], current)
                        arcname = safe_filename(filename) or "file"
                        if isinstance(data, str):  # too large to scrub: straight from disk
                            await asyncio.to_thread(zf.write, data, arcname)
                        else:
                            zf.writestr(arcname, data)
                        continue
                    # Same SSRF guard as /file-content — without it this endpoint
                    # is an open relay that fetches any URL the caller names.
                    await asyncio.to_thread(_assert_fetchable, url)
                    resp = await client.get(url)
                    resp.raise_for_status()
                    zf.writestr(safe_filename(filename) or "file", resp.content)
                except Exception as e:
                    logger.warning(f"Skipping {filename} in download-all: {e}")
    return FileResponse(out_path, media_type="application/zip", filename="files.zip",
                        background=BackgroundTask(os.remove, out_path))

# ============================================================================
# Workspace Endpoints (snapshot-backed browse / download)
# ============================================================================
#
# Snapshot zips are an unredacted sandbox→sandbox channel. Anything leaving
# them toward a user is a redaction chokepoint (the 4th, after bash output,
# per-file uploads, and TODO reads) — every member served below goes through
# redact_secret_bytes before it reaches the response.

_SNAPSHOT_CACHE_DIR = os.path.join(tempfile.gettempdir(), "dra_snapshot_cache")
_SNAPSHOT_CACHE_TTL = 2 * 3600  # seconds; snapshots rotate per turn, so caches age out fast


def _snapshot_cache_path(key: str) -> str:
    os.makedirs(_SNAPSHOT_CACHE_DIR, exist_ok=True)
    return os.path.join(_SNAPSHOT_CACHE_DIR, hashlib.sha1(key.encode()).hexdigest() + ".zip")


def _sweep_snapshot_cache() -> None:
    """Drop cached zips older than the TTL. Lazy — runs on each access."""
    try:
        now = time.time()
        for name in os.listdir(_SNAPSHOT_CACHE_DIR):
            p = os.path.join(_SNAPSHOT_CACHE_DIR, name)
            if now - os.path.getmtime(p) > _SNAPSHOT_CACHE_TTL:
                os.remove(p)
    except OSError:
        pass


async def _ensure_snapshot_cached(key: str) -> str:
    """Local path of the snapshot zip, downloading it at most once per key —
    without the cache, every file click would re-fetch the whole archive."""
    path = _snapshot_cache_path(key)
    await asyncio.to_thread(_sweep_snapshot_cache)
    if not os.path.isfile(path):
        tmp = f"{path}.part{uuid.uuid4().hex[:6]}"
        await asyncio.to_thread(download_snapshot_to_file, key, tmp)
        os.replace(tmp, path)  # atomic — concurrent requests never see a partial file
    else:
        os.utime(path)  # keep hot entries alive across the TTL sweep
    return path


async def _owned_conversation(conversation_id: str, current: tuple) -> dict:
    user_id, _username = current
    conv = await get_conversation(conversation_id)
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found")
    if not _owns(conv, user_id):
        raise HTTPException(status_code=404, detail="Conversation not found")
    return conv


# ── Docker backend: the workspace is a host directory, served directly (and
# live — a file is readable while its turn still runs). Same chokepoint rule:
# every byte goes through redact_secret_bytes.

def _read_local_file(conversation_id: str, path: str):
    """Blocking. The file's scrubbed bytes — or, for a file over the scrub's
    cap, its host path (a str) for the caller to stream: the file is already
    on this machine, so there is no size limit to serve it, and a file that
    large was never scrubbed on the snapshot path either. KeyError = not a
    file of this workspace."""
    full = docker_sandbox.resolve_file(conversation_id, path)
    if not full:
        raise KeyError(path)
    if os.path.getsize(full) > _REDACT_FILE_MAX_BYTES:
        return full
    with open(full, "rb") as fh:
        return redact_secret_bytes(fh.read())


async def _read_local_workspace_file(conversation_id: str, path: str, current: tuple):
    conv = await _owned_conversation(conversation_id, current)
    await adopt_cloud_workspace(conv)  # a conversation of the e2b days: once
    try:
        return await asyncio.to_thread(_read_local_file, conversation_id, path)
    except KeyError:
        raise HTTPException(status_code=404, detail="File not in the workspace")


def _build_local_archive(root: str, dst_path: str) -> None:
    """Zip a workspace directory with per-file redaction. Blocking. Skips
    what a snapshot skips (caches, the mirrors' names — not the workspace's
    content, as in the listing) and symlinks (they may point outside)."""
    excl = set(config.snapshot_exclude_dirs)
    excl_root = set(docker_sandbox.mirror_dirs())
    total = 0
    with zipfile.ZipFile(dst_path, "w", zipfile.ZIP_DEFLATED) as zout:
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in excl
                           and not os.path.islink(os.path.join(dirpath, d))
                           and not (dirpath == root and (docker_sandbox.is_home_clutter(d)
                                                         or d in excl_root))]
            for fn in filenames:
                full = os.path.join(dirpath, fn)
                if os.path.islink(full) or not os.path.isfile(full):
                    continue
                total += os.path.getsize(full)
                if total > config.workspace_archive_max_bytes:
                    raise HTTPException(status_code=413,
                                        detail="Workspace too large to download as one archive")
                arcname = os.path.relpath(full, root).replace(os.sep, "/")
                if os.path.getsize(full) > _REDACT_FILE_MAX_BYTES:
                    zout.write(full, arcname)  # streamed, never held in memory
                    continue
                with open(full, "rb") as fh:
                    data = redact_secret_bytes(fh.read())
                info = zipfile.ZipInfo.from_file(full, arcname)
                info.compress_type = zipfile.ZIP_DEFLATED
                zout.writestr(info, data)


async def _paused_workspace(conversation_id: str, current: tuple) -> bool:
    """Owner-checked: is this conversation's workspace a paused e2b sandbox
    the host can read (javis.md §P3.27 P2)? Waits for a turn's end first, as
    the snapshot path does, so its last files are listed."""
    conv = await _owned_conversation(conversation_id, current)
    if not e2b_persist.enabled():
        return False
    if workspace_saves.is_pending(conversation_id):
        await workspace_saves.wait(conversation_id, config.workspace_file_wait)
    try:
        newest = (json.loads(conv.get("snapshot_keys") or "[]") or [None])[0]
    except (json.JSONDecodeError, TypeError):
        newest = None
    return e2b_persist.is_key(newest) or await e2b_persist.has_workspace(conversation_id)


async def _conv_snapshot_key(conversation_id: str, current: tuple) -> str:
    """Shared ownership check + latest-snapshot lookup for workspace endpoints."""
    conv = await _owned_conversation(conversation_id, current)
    try:
        newest = (json.loads(conv.get("snapshot_keys") or "[]") or [None])[0]
    except (json.JSONDecodeError, TypeError):
        newest = None
    if e2b_persist.is_key(newest):
        # A paused e2b workspace (javis.md §P3.27) is read through its sandbox
        # (workspace_io) before this is reached — unless pause / resume is off
        # on this deployment now.
        raise HTTPException(status_code=404, detail="这个对话的工作区在暂停的 e2b 沙箱里，而本服务器没有开启暂停模式")
    if not _cloud_enabled():
        raise HTTPException(status_code=404, detail="No workspace snapshot available")
    # The last turn saves its workspace after its answer: serving now would
    # hand out the snapshot before it (stale content, or a 404 for a file
    # that turn created). Briefly wait for it, else say so.
    if workspace_saves.is_pending(conversation_id):
        if not await workspace_saves.wait(conversation_id, config.workspace_file_wait):
            raise HTTPException(status_code=409, detail="工作区正在保存，请稍后再试")
        conv = await get_conversation(conversation_id) or conv
    try:
        keys = [k for k in json.loads(conv.get("snapshot_keys") or "[]") if isinstance(k, str)]
    except (json.JSONDecodeError, TypeError):
        keys = []
    if not keys:
        raise HTTPException(status_code=404, detail="No workspace snapshot available")
    return keys[0]


def _build_redacted_archive(src_path: str, dst_path: str) -> None:
    """Re-zip a snapshot with per-member secret redaction. Blocking — to_thread.

    writestr(info, ...) keeps each member's ZipInfo, so permission bits in
    external_attr survive the re-pack.
    """
    with zipfile.ZipFile(src_path) as zin, \
         zipfile.ZipFile(dst_path, "w", zipfile.ZIP_DEFLATED) as zout:
        for info in zin.infolist():
            if info.is_dir():
                zout.writestr(info, b"")
                continue
            data = zin.read(info)
            if len(data) <= _REDACT_FILE_MAX_BYTES:
                data = redact_secret_bytes(data)
            zout.writestr(info, data)


def _read_zip_member(zip_path: str, member: str) -> bytes:
    """Read one member from a snapshot zip. Blocking — to_thread.
    Raises KeyError for unknown members (mapped to 404 by the caller)."""
    with zipfile.ZipFile(zip_path) as zf:
        info = zf.getinfo(member)
        if info.file_size > config.workspace_file_max_bytes:
            raise HTTPException(status_code=413, detail="File too large to preview")
        return zf.read(info)


@router.get("/workspace-archive/{conversation_id}")
async def workspace_archive(conversation_id: str, current: tuple = Depends(get_api_or_jwt_user)):
    """Download the whole workspace (latest snapshot) as a redacted zip."""
    local_root = None
    if docker_sandbox.enabled():
        await adopt_cloud_workspace(await _owned_conversation(conversation_id, current))
        local_root = docker_sandbox.workspace_dir(conversation_id)
        if not local_root or not os.path.isdir(local_root):
            raise HTTPException(status_code=404, detail="No workspace available")
    elif await _paused_workspace(conversation_id, current):
        # A paused e2b workspace (javis.md §P3.27 P2): zipped in its sandbox,
        # rebuilt redacted here like a snapshot.
        in_fd, zip_path = tempfile.mkstemp(suffix=".zip", prefix="dra_ws_raw_")
        os.close(in_fd)
        try:
            await e2b_persist.archive_zip(conversation_id, zip_path, config.workspace_archive_max_bytes)
        except ValueError:
            os.remove(zip_path)
            raise HTTPException(status_code=413, detail="Workspace too large to download as one archive")
        except e2b_persist.NoWorkspace:
            os.remove(zip_path)
            raise HTTPException(status_code=404, detail="No workspace available")
        out_fd, out_path = tempfile.mkstemp(suffix=".zip", prefix="dra_ws_")
        os.close(out_fd)
        try:
            await asyncio.to_thread(_build_redacted_archive, zip_path, out_path)
        except Exception:
            os.remove(out_path)
            raise
        finally:
            os.remove(zip_path)
        return FileResponse(out_path, media_type="application/zip", filename="workspace.zip",
                            background=BackgroundTask(os.remove, out_path))
    else:
        key = await _conv_snapshot_key(conversation_id, current)
        zip_path = await _ensure_snapshot_cached(key)
        if os.path.getsize(zip_path) > config.workspace_archive_max_bytes:
            raise HTTPException(status_code=413, detail="Workspace too large to download as one archive")

    out_fd, out_path = tempfile.mkstemp(suffix=".zip", prefix="dra_ws_")
    os.close(out_fd)
    try:
        if local_root:
            await asyncio.to_thread(_build_local_archive, local_root, out_path)
        else:
            await asyncio.to_thread(_build_redacted_archive, zip_path, out_path)
    except Exception:
        try:
            os.remove(out_path)
        except OSError:
            pass
        raise
    return FileResponse(
        out_path,
        media_type="application/zip",
        filename="workspace.zip",
        background=BackgroundTask(os.remove, out_path),
    )


_LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}


def _from_this_machine(request: Request) -> bool:
    """The page making the request is open on the machine running the
    backend: its Origin (a browser always sends one with a POST; behind the
    dev proxy the TCP peer is always loopback, so the peer says nothing) or,
    for a non-browser client without one, the peer address."""
    origin = request.headers.get("origin")
    if origin:
        return (urlparse(origin).hostname or "") in _LOOPBACK_HOSTS
    peer = request.client.host if request.client else ""
    return peer in _LOOPBACK_HOSTS


@router.post("/workspace-open/{conversation_id}")
async def workspace_open(conversation_id: str, request: Request,
                         current: tuple = Depends(get_api_or_jwt_user)):
    """Docker backend: show the conversation's workspace directory in the
    file manager of the machine running the backend (the panel's
    在访达中打开). Only for a page open on that machine — from a phone on the
    LAN it would pop a window on a screen nobody is looking at. The path is
    derived here from the owned conversation, never taken from the client."""
    if not docker_sandbox.enabled() or not docker_sandbox.folder_opener():
        raise HTTPException(status_code=404, detail="Not available on this deployment")
    conv = await _owned_conversation(conversation_id, current)
    if not _from_this_machine(request):
        raise HTTPException(status_code=403, detail="只能在运行服务的这台电脑上打开目录")
    await adopt_cloud_workspace(conv)
    root = docker_sandbox.workspace_dir(conversation_id)
    if not root or not await asyncio.to_thread(os.path.isdir, root):
        raise HTTPException(status_code=404, detail="No workspace available")
    try:
        await asyncio.to_thread(docker_sandbox.open_in_file_manager, root)
    except (OSError, subprocess.SubprocessError) as e:
        logger.warning(f"Opening workspace {conversation_id} in the file manager failed: {e}")
        raise HTTPException(status_code=500, detail="打不开目录")
    return {"ok": True}


@router.get("/workspace-file/{conversation_id}")
async def workspace_file(
    conversation_id: str,
    path: str = Query(..., description="Workspace-relative file path"),
    download: bool = Query(False),
    current: tuple = Depends(get_api_or_jwt_user),
):
    """Serve one file from the latest workspace snapshot (redacted)."""
    # Zip member lookup is by exact name — nothing is joined onto a host
    # directory — but reject traversal-shaped names anyway (defense in depth).
    if path.startswith(("/", "..")) or "/../" in path or "\\" in path:
        raise HTTPException(status_code=400, detail="Invalid path")
    if docker_sandbox.enabled():
        data = await _read_local_workspace_file(conversation_id, path, current)
    elif await _paused_workspace(conversation_id, current):
        # A paused e2b workspace (javis.md §P3.27 P2): read from its sandbox.
        try:
            data = await workspace_io.read(conversation_id, path, config.workspace_archive_max_bytes)
        except workspace_io.TooLarge:
            raise HTTPException(status_code=413, detail="File too large")
        if data is None:
            raise HTTPException(status_code=404, detail="File not in the workspace")
        if len(data) <= _REDACT_FILE_MAX_BYTES:
            data = await asyncio.to_thread(redact_secret_bytes, data)
    else:
        key = await _conv_snapshot_key(conversation_id, current)
        zip_path = await _ensure_snapshot_cached(key)
        try:
            data = await asyncio.to_thread(_read_zip_member, zip_path, path)
        except KeyError:
            raise HTTPException(status_code=404, detail="File not in the latest snapshot")
        if len(data) <= _REDACT_FILE_MAX_BYTES:
            data = await asyncio.to_thread(redact_secret_bytes, data)
    media = mimetypes.guess_type(path)[0] or "application/octet-stream"
    disposition = "attachment" if download else "inline"
    fname = quote(os.path.basename(path))
    if isinstance(data, str):
        return FileResponse(data, media_type=media,
                            headers={"Content-Disposition": f"{disposition}; filename*=UTF-8''{fname}"})
    return Response(
        content=data,
        media_type=media,
        headers={"Content-Disposition": f"{disposition}; filename*=UTF-8''{fname}"},
    )
