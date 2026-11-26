"""
Projects (项目): CRUD, project files + bundle, outputs flowing back, and
`_project_context` (read fresh at the start of every turn).
"""

import asyncio
import glob
import mimetypes
import os
import shutil
import time
import uuid
import zipfile
from typing import Dict, List, Optional
from urllib.parse import quote, unquote, urlparse

from fastapi import APIRouter, Depends, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel

from core.auth import get_api_or_jwt_user
from core.config import config, logger, redact_secret_bytes, safe_filename
from core.db import (
    UnknownUserError,
    create_project,
    delete_project,
    delete_project_file,
    disable_project_skills,
    find_conversation_output,
    get_conversation,
    get_project,
    get_project_file,
    list_project_files,
    list_project_output_rows,
    list_projects,
    output_sources,
    put_project_file,
    update_project,
)
from routers.common import (
    _is_own_oss_url,
    _notify,
    _owner_id_of,
    _owns,
    _remove_local_file,
    _write_bytes,
)
from sandbox import docker_sandbox
from sandbox.sandbox_manager import (
    _cloud_enabled,
    _oss_bucket,
)

router = APIRouter()


# ============================================================================
# Projects — shared instructions + reference files for a group of conversations
# ============================================================================
#
# A conversation's project is read fresh at the start of every turn
# (`_project_context`): the instructions go into the system prompt, the files
# into `project/` in the sandbox (one cached zip per project version). Editing
# a project therefore applies from the next turn of every conversation in it.


async def _owned_project(project_id: str, current: tuple) -> dict:
    user_id, _username = current
    project = await get_project(project_id)
    if not project or not _owns(project, user_id):
        raise HTTPException(status_code=404, detail="Project not found")
    return project


def _assert_same_owner(project: dict, conv_owner: Optional[str]) -> None:
    """A conversation may only join a project of ITS OWN owner: otherwise B's
    instructions and files would be injected into A's turns. `_owns` on both
    implies it today; checked on its own so it does not depend on that rule."""
    if project.get("user_id") != conv_owner:
        raise HTTPException(status_code=400, detail="Project belongs to a different user")


def _project_dir(project_id: str) -> str:
    # project ids are server-generated hex — never client text — but keep the
    # join honest anyway.
    return os.path.join(config.project_files_path, safe_filename(project_id))


def _project_file_view(f: dict, titles: Optional[dict] = None, latest: Optional[dict] = None) -> dict:
    view = {k: f[k] for k in ("id", "name", "size", "created_at")}
    cid, path = f.get("source_conversation_id"), f.get("source_path")
    # A copied output whose conversation was deleted keeps no source (FK SET
    # NULL); one whose output was re-generated since offers an update.
    if cid and path:
        newest = (latest or {}).get((cid, path))
        has_newer = bool(newest and newest != f.get("source_url"))
        view["source"] = {
            "conversation_id": cid, "path": path,
            "title": (titles or {}).get(cid, ""),
            "has_newer": has_newer,
            # What 更新 sends back to /files/from-output (re-verified there).
            "latest_url": newest if has_newer else None,
        }
    else:
        view["source"] = None
    return view


async def _project_file_views(files: List[dict]) -> List[dict]:
    titles, latest = await output_sources([f.get("source_conversation_id") for f in files])
    return [_project_file_view(f, titles, latest) for f in files]


def _project_view(p: dict, files: Optional[List[dict]] = None) -> dict:
    """`files` are already views (see _project_file_views)."""
    view = {k: p.get(k) for k in ("id", "name", "instructions", "created_at", "updated_at",
                                  "file_count", "files_size", "conversation_count")}
    if files is not None:
        view["files"] = files
    return view


async def _project_payload(project_id: str) -> dict:
    project = await get_project(project_id)
    return _project_view(project, await _project_file_views(await list_project_files(project_id)))


def _normalize_project_name(name) -> str:
    name = " ".join(str(name or "").split())
    if not name:
        raise HTTPException(status_code=400, detail="项目名称不能为空")
    if len(name) > config.project_name_max_chars:
        raise HTTPException(status_code=400, detail=f"项目名称最多 {config.project_name_max_chars} 个字")
    return name


def _check_instructions(text) -> str:
    text = str(text or "")
    if len(text) > config.project_instructions_max_chars:
        raise HTTPException(status_code=400,
                            detail=f"项目指令最多 {config.project_instructions_max_chars} 个字符")
    return text


PROJECT_BUNDLE_GRACE_SECONDS = 600


def _build_project_bundle(project_id: str, version: int, files: List[dict]) -> Optional[str]:
    """Blocking: the project's files as one zip, cached per files_version.
    Older versions of the same project are removed. Returns None when there
    is nothing to mirror."""
    os.makedirs(config.project_bundle_path, exist_ok=True)
    stem = f"{safe_filename(project_id)}_v"
    path = os.path.join(config.project_bundle_path, f"{stem}{int(version)}.zip")
    if not os.path.exists(path):
        src_dir = _project_dir(project_id)
        tmp = f"{path}.{uuid.uuid4().hex[:8]}.tmp"
        written = 0
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as zf:
            for f in files:
                src = os.path.join(src_dir, safe_filename(f["stored_name"]))
                name = safe_filename(f["name"])
                if not name or not os.path.isfile(src):
                    logger.warning(f"Project {project_id}: file missing on disk: {f['stored_name']}")
                    continue
                zf.write(src, name)
                written += 1
        if not written:
            os.remove(tmp)
            return None
        os.replace(tmp, path)  # atomic: a concurrent turn sees all or nothing
    # Older versions go once they are stale — not at once: a turn that read
    # the previous version a moment ago may still be about to copy it.
    cutoff = time.time() - PROJECT_BUNDLE_GRACE_SECONDS
    for old in glob.glob(os.path.join(config.project_bundle_path, f"{stem}*.zip")):
        if old != path:
            try:
                if os.path.getmtime(old) < cutoff:
                    os.remove(old)
            except OSError:
                pass
    return path


async def _project_context(conv: Optional[dict]):
    """(prompt info, bundle path) for a conversation's project, read fresh
    for this turn — or (None, None) when it has none. Never raises: a
    project problem must not stop the turn."""
    if not conv or not conv.get("project_id"):
        return None, None
    try:
        project = await get_project(conv["project_id"])
        # Same-owner is enforced on link; re-checked here because this is the
        # point where another user's text would enter the prompt.
        if not project or project.get("user_id") != conv.get("user_id"):
            return None, None
        files = await list_project_files(project["id"])
        bundle = None
        if files:
            bundle = await asyncio.to_thread(
                _build_project_bundle, project["id"], project["files_version"], files)
        titles, _latest = await output_sources([f.get("source_conversation_id") for f in files])
        info = {
            "name": project["name"],
            "instructions": project["instructions"],
            "files": [{"name": f["name"], "size": f["size"],
                       "source_title": titles.get(f.get("source_conversation_id") or "")}
                      for f in files],
        }
        return info, bundle
    except Exception as e:
        logger.warning(f"Project context failed for {conv.get('id')}: {e}")
        return None, None


def _remove_project_storage(project_id: str) -> None:
    """Blocking: the project's files and bundles on disk."""
    shutil.rmtree(_project_dir(project_id), ignore_errors=True)
    for old in glob.glob(os.path.join(config.project_bundle_path, f"{safe_filename(project_id)}_v*.zip")):
        try:
            os.remove(old)
        except OSError:
            pass


class ProjectCreate(BaseModel):
    name: str
    instructions: str = ""


class ProjectUpdate(BaseModel):
    name: Optional[str] = None
    instructions: Optional[str] = None


@router.get("/projects")
async def list_projects_endpoint(current: tuple = Depends(get_api_or_jwt_user)):
    projects = await list_projects(_owner_id_of(current))
    return {"projects": [_project_view(p) for p in projects], "limits": {
        "max_files": config.project_max_files,
        "file_max_bytes": config.project_file_max_bytes,
        "total_max_bytes": config.project_total_max_bytes,
        "instructions_max_chars": config.project_instructions_max_chars,
        "name_max_chars": config.project_name_max_chars,
    }}


@router.post("/projects")
async def create_project_endpoint(body: ProjectCreate, current: tuple = Depends(get_api_or_jwt_user)):
    name = _normalize_project_name(body.name)
    instructions = _check_instructions(body.instructions)
    try:
        project = await create_project(_owner_id_of(current), name, instructions)
    except UnknownUserError:
        raise HTTPException(status_code=401, detail="User no longer exists")
    _notify(project.get("user_id"), "projects", [project["id"]])
    return {"project": _project_view(project, [])}


@router.get("/projects/{project_id}")
async def get_project_endpoint(project_id: str, current: tuple = Depends(get_api_or_jwt_user)):
    await _owned_project(project_id, current)
    return {"project": await _project_payload(project_id)}


@router.patch("/projects/{project_id}")
async def update_project_endpoint(project_id: str, body: ProjectUpdate,
                                  current: tuple = Depends(get_api_or_jwt_user)):
    project = await _owned_project(project_id, current)
    name = _normalize_project_name(body.name) if body.name is not None else None
    instructions = _check_instructions(body.instructions) if body.instructions is not None else None
    await update_project(project_id, name=name, instructions=instructions)
    _notify(project.get("user_id"), "projects", [project_id])
    return {"project": await _project_payload(project_id)}


@router.delete("/projects/{project_id}")
async def delete_project_endpoint(project_id: str, current: tuple = Depends(get_api_or_jwt_user)):
    """Delete a project. Its conversations stay and move back to the plain
    list; a turn already running keeps the files it was given."""
    project = await _owned_project(project_id, current)
    # Its skills become global when the FK nulls project_id — switched off
    # first, so a project-only skill never starts applying everywhere.
    skill_owners = await disable_project_skills(project_id)
    await delete_project(project_id)
    await asyncio.to_thread(_remove_project_storage, project_id)
    for owner in skill_owners:
        _notify(owner, "skills")
    _notify(project.get("user_id"), "projects", [project_id])
    _notify(project.get("user_id"), "conversations")  # moved back to the plain list
    return {"ok": True, "conversations_unlinked": project.get("conversation_count", 0)}


@router.post("/projects/{project_id}/files")
async def upload_project_files(project_id: str, files: List[UploadFile],
                               current: tuple = Depends(get_api_or_jwt_user)):
    """Add reference files; a same-named file is replaced. Every turn of the
    project's conversations carries the whole set, so count, per-file size
    and total are capped — checked before anything is written."""
    project = await _owned_project(project_id, current)
    existing = {f["name"]: f for f in await list_project_files(project_id)}
    mb = 1024 * 1024
    staged: Dict[str, bytes] = {}
    too_big = HTTPException(
        status_code=413, detail=f"项目资料总大小最多 {config.project_total_max_bytes // mb} MB")
    for file in files:
        name = safe_filename(file.filename)
        if not name:
            raise HTTPException(status_code=400, detail=f"Invalid filename: {file.filename!r}")
        content = bytearray()
        while chunk := await file.read(1024 * 1024):
            content.extend(chunk)
            if len(content) > config.project_file_max_bytes:
                raise HTTPException(
                    status_code=413,
                    detail=f"单个项目资料最大 {config.project_file_max_bytes // mb} MB：{name}")
        staged[name] = bytes(content)
        # Bail out as soon as the batch alone is over the total — don't
        # buffer 30 × 20 MB first.
        if sum(len(v) for v in staged.values()) > config.project_total_max_bytes:
            raise too_big
    if not staged:
        raise HTTPException(status_code=400, detail="No files")
    names = set(existing) | set(staged)
    if len(names) > config.project_max_files:
        raise HTTPException(status_code=400, detail=f"每个项目最多 {config.project_max_files} 份资料")
    total = sum(len(v) for v in staged.values()) + sum(
        f["size"] for n, f in existing.items() if n not in staged)
    if total > config.project_total_max_bytes:
        raise too_big

    d = _project_dir(project["id"])
    await asyncio.to_thread(os.makedirs, d, exist_ok=True)
    added, replaced = [], []
    for name, data in staged.items():
        stored = f"{uuid.uuid4().hex[:8]}_{name}"
        await asyncio.to_thread(_write_bytes, os.path.join(d, stored), data)
        row, old = await put_project_file(project["id"], name, stored, len(data))
        added.append(_project_file_view(row))
        if old:
            replaced.append(name)
            await asyncio.to_thread(_remove_local_file, os.path.join(d, safe_filename(old["stored_name"])))
    return {"project": await _project_payload(project_id), "added": added, "replaced": replaced}


async def _owned_project_file(project_id: str, file_id: str, current: tuple) -> dict:
    await _owned_project(project_id, current)
    f = await get_project_file(file_id)
    if not f or f["project_id"] != project_id:
        raise HTTPException(status_code=404, detail="File not found")
    return f


@router.get("/projects/{project_id}/files/{file_id}")
async def get_project_file_endpoint(project_id: str, file_id: str, download: bool = Query(False),
                                    current: tuple = Depends(get_api_or_jwt_user)):
    f = await _owned_project_file(project_id, file_id, current)
    path = os.path.join(_project_dir(project_id), safe_filename(f["stored_name"]))
    if not os.path.isfile(path):
        raise HTTPException(status_code=404, detail="File not found")
    media = mimetypes.guess_type(f["name"])[0] or "application/octet-stream"
    disposition = "attachment" if download else "inline"
    return FileResponse(path, media_type=media, headers={
        "Content-Disposition": f"{disposition}; filename*=UTF-8''{quote(f['name'])}",
        "X-Content-Type-Options": "nosniff",
    })


@router.delete("/projects/{project_id}/files/{file_id}")
async def delete_project_file_endpoint(project_id: str, file_id: str,
                                       current: tuple = Depends(get_api_or_jwt_user)):
    f = await _owned_project_file(project_id, file_id, current)
    await delete_project_file(file_id)
    await asyncio.to_thread(_remove_local_file, os.path.join(_project_dir(project_id), safe_filename(f["stored_name"])))
    return {"project": await _project_payload(project_id)}


# ── Outputs → project files (产出回流) ──────────────────────────────────────
#
# The result files a project's conversations produced, and copying one into
# the project's reference files so later conversations read it in
# `project/`. The client names an output by (conversation, path, url); the
# url is only an identifier — it must be one that conversation really
# produced (looked up in its messages) and is never fetched as given. The
# bytes come from the host's own copy in data/files/, falling back to the OSS
# object by its server-derived key.

PROJECT_OUTPUTS_LIMIT = 200


class _OutputTooLarge(Exception):
    def __init__(self, size: int):
        self.size = size


def _output_object_name(url: str) -> Optional[str]:
    """`files/<name>` object name of one of OUR result-file URLs, or None."""
    if not _is_own_oss_url(url):
        return None
    path = urlparse(url).path
    if not path.startswith("/files/"):
        return None
    name = unquote(path[len("/files/"):])
    return name if name and safe_filename(name) == name else None


def _local_output_path(url: str) -> Optional[str]:
    """Host path of a local workspace's result file (docker backend; the URL
    is the /workspace-file one), or None."""
    local = docker_sandbox.parse_file_url(url) if docker_sandbox.enabled() else None
    return docker_sandbox.resolve_file(local[0], local[1]) if local else None


def _output_size(url: str) -> Optional[int]:
    """Blocking: size of the host copy of an output (None when absent)."""
    local = _local_output_path(url)
    if local:
        return os.path.getsize(local)
    name = _output_object_name(url)
    if not name:
        return None
    try:
        return os.path.getsize(os.path.join(config.file_path, name))
    except OSError:
        return None


def _read_output_bytes(url: str, max_bytes: int) -> bytes:
    """Blocking: an output's bytes, size-checked before reading."""
    local = _local_output_path(url)
    if local:
        size = os.path.getsize(local)
        if size > max_bytes:
            raise _OutputTooLarge(size)
        with open(local, "rb") as fh:
            # Straight from the workspace: scrubbed here, as an upload to
            # OSS would have been.
            return redact_secret_bytes(fh.read())
    name = _output_object_name(url)
    if not name:
        raise FileNotFoundError(url)
    local = os.path.join(config.file_path, name)
    if os.path.isfile(local):
        size = os.path.getsize(local)
        if size > max_bytes:
            raise _OutputTooLarge(size)
        with open(local, "rb") as fh:
            return fh.read()
    if not _cloud_enabled():
        raise FileNotFoundError(url)
    bucket = _oss_bucket()
    key = f"files/{name}"
    try:
        size = bucket.head_object(key).content_length
    except Exception as e:
        raise FileNotFoundError(url) from e
    if size > max_bytes:
        raise _OutputTooLarge(size)
    return bucket.get_object(key).read()


def _numbered_name(name: str, taken) -> str:
    """`report.md` → `report (2).md`, the first one not in `taken`."""
    stem, ext = os.path.splitext(name)
    for i in range(2, 1000):
        candidate = f"{stem} ({i}){ext}"
        if candidate not in taken:
            return candidate
    raise HTTPException(status_code=409, detail=f"项目资料中同名文件过多：{name}")


@router.get("/projects/{project_id}/outputs")
async def project_outputs_endpoint(project_id: str, current: tuple = Depends(get_api_or_jwt_user)):
    """The deliverables (`outputs/…`) of the project's conversations, newest
    version per (conversation, path), newest first."""
    await _owned_project(project_id, current)
    rows = await list_project_output_rows(project_id)
    in_project = {(f["source_conversation_id"], f["source_path"]): f
                  for f in await list_project_files(project_id) if f.get("source_conversation_id")}
    prefixes = tuple(config.eager_upload_prefixes)
    seen: Dict[tuple, dict] = {}
    outputs: List[dict] = []
    truncated = False
    for row in rows:
        for path, url in row["files_url"].items():
            if not url or not str(path).startswith(prefixes):
                continue
            key = (row["conversation_id"], path)
            if key in seen:
                seen[key]["versions"] += 1
                continue
            if len(outputs) >= PROJECT_OUTPUTS_LIMIT:
                truncated = True
                continue
            pf = in_project.get(key)
            entry = {
                "conversation_id": row["conversation_id"], "title": row["title"],
                "path": path, "name": os.path.basename(path), "url": url,
                "created_at": row["created_at"], "turn": row["turn"], "versions": 1,
                "project_file": ({"id": pf["id"], "name": pf["name"],
                                  "current": pf.get("source_url") == url} if pf else None),
            }
            seen[key] = entry
            outputs.append(entry)
    sizes = await asyncio.to_thread(lambda: [_output_size(o["url"]) for o in outputs])
    for o, size in zip(outputs, sizes):
        o["size"] = size
    return {"outputs": outputs, "truncated": truncated}


class OutputToProjectRequest(BaseModel):
    conversation_id: str
    path: str
    url: str
    # A same-named project file that did NOT come from this output:
    # "ask" → 409, "replace" → overwrite it, "rename" → add as `name (2).ext`.
    on_conflict: str = "ask"


@router.post("/projects/{project_id}/files/from-output")
async def output_to_project_endpoint(project_id: str, body: OutputToProjectRequest,
                                     current: tuple = Depends(get_api_or_jwt_user)):
    """加入项目资料 — copy one of a conversation's result files into the
    project. Re-adding the same output updates the earlier copy in place."""
    user_id, _username = current
    project = await _owned_project(project_id, current)
    conv = await get_conversation(body.conversation_id)
    if not conv or not _owns(conv, user_id):
        raise HTTPException(status_code=404, detail="Conversation not found")
    _assert_same_owner(project, conv.get("user_id"))
    if body.on_conflict not in ("ask", "replace", "rename"):
        raise HTTPException(status_code=400, detail="Invalid on_conflict")
    if not await find_conversation_output(conv["id"], body.path, body.url):
        raise HTTPException(status_code=404, detail="该对话中没有这个结果文件")
    name = safe_filename(os.path.basename(body.path))
    if not name:
        raise HTTPException(status_code=400, detail=f"Invalid filename: {body.path!r}")

    existing = {f["name"]: f for f in await list_project_files(project_id)}
    same_source = next((f for f in existing.values()
                        if f.get("source_conversation_id") == conv["id"]
                        and f.get("source_path") == body.path), None)
    if same_source:
        name = same_source["name"]  # update the earlier copy, even if renamed
    elif name in existing:
        if body.on_conflict == "ask":
            raise HTTPException(status_code=409, detail=f"项目资料中已有同名文件「{name}」")
        if body.on_conflict == "rename":
            name = _numbered_name(name, existing)
    replacing = existing.get(name)

    mb = 1024 * 1024
    if not replacing and len(existing) >= config.project_max_files:
        raise HTTPException(status_code=400, detail=f"每个项目最多 {config.project_max_files} 份资料")
    try:
        data = await asyncio.to_thread(_read_output_bytes, body.url, config.project_file_max_bytes)
    except _OutputTooLarge:
        raise HTTPException(status_code=413,
                            detail=f"单个项目资料最大 {config.project_file_max_bytes // mb} MB：{name}")
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="结果文件已不可用")
    total = len(data) + sum(f["size"] for n, f in existing.items() if n != name)
    if total > config.project_total_max_bytes:
        raise HTTPException(status_code=413,
                            detail=f"项目资料总大小最多 {config.project_total_max_bytes // mb} MB")
    # Outputs were scrubbed when they left the sandbox; this copy will be
    # mirrored into every later turn's sandbox, so scrub again regardless.
    data = await asyncio.to_thread(redact_secret_bytes, data)

    d = _project_dir(project["id"])
    await asyncio.to_thread(os.makedirs, d, exist_ok=True)
    stored = f"{uuid.uuid4().hex[:8]}_{name}"
    await asyncio.to_thread(_write_bytes, os.path.join(d, stored), data)
    source = {"conversation_id": conv["id"], "path": body.path, "url": body.url}
    row, old = await put_project_file(project["id"], name, stored, len(data), source=source)
    if old:
        await asyncio.to_thread(_remove_local_file, os.path.join(d, safe_filename(old["stored_name"])))
    return {"project": await _project_payload(project_id),
            "file": _project_file_view(row), "replaced": bool(old) and not same_source,
            "updated": bool(same_source)}
