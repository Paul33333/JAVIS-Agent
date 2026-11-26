"""
Memory (记忆) management API — the user's side of memory.py.

The agent writes memory through edit_file; the user reads, edits, deletes and
rolls back here. Settings ("使用记忆" / "自动记忆") belong to the user account.

Ownership: a memory file belongs to its user. A JWT user reaches only their
own files; the API key reaches project memory through the project (whose
owner it is) but has no user memory of its own — that is a person's.
"""

from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel

from core import db
from core.auth import get_api_or_jwt_user
from core.config import config
from features import memory as memory_mod
from routers.common import _notify
from routers.projects import _owned_project
from shared.file_editor import EditError

router = APIRouter()


def _jwt_user(current: tuple) -> str:
    user_id, _username = current
    if user_id == "api":
        raise HTTPException(status_code=403, detail="记忆属于用户账号，API key 不能管理个人记忆")
    return user_id


def _zh(e: EditError) -> str:
    """The memory module speaks to the model (English); the UI speaks Chinese."""
    msg = str(e)
    if msg.startswith("memory is full"):
        return f"记忆已满（每个范围最多 {config.memory_scope_max_files} 个文件、" \
               f"{config.memory_scope_max_bytes // 1024} KB），请先精简或删除旧文件"
    if msg.startswith("invalid memory file name") or msg.startswith("memory file name"):
        return "文件名无效，请用类似 notes.md 的简短名称"
    if "must be .md or .txt" in msg:
        return "记忆文件只能是 .md 或 .txt"
    if "can be at most" in msg:
        return f"单个记忆文件最大 {config.memory_file_max_bytes // 1024} KB"
    if "changed since this write" in msg:
        return "这之后记忆又被修改过，不能单独撤销这一次；请到「记忆」页的历史里选择要恢复的版本"
    if "pruned" in msg or "no longer exists" in msg:
        return "这个版本已不在历史记录中，无法回滚"
    return msg


def _view(row: Dict[str, Any]) -> Dict[str, Any]:
    scope = "project" if row.get("project_id") else "user"
    return {
        "id": row["id"], "scope": scope, "project_id": row.get("project_id"),
        "name": row["name"], "content": row["content"],
        "size": len(row["content"].encode("utf-8")),
        "description": memory_mod.describe(row["content"]),
        "core": row["name"] == memory_mod.CORE_FILES[scope],
        "path": f"{config.sandbox_memory_dir}/{scope}/{row['name']}",
        "created_at": row["created_at"], "updated_at": row["updated_at"],
    }


async def _owned_memory(file_id: str, current: tuple) -> Dict[str, Any]:
    user_id, _username = current
    row = await db.get_memory_file_by_id(file_id)
    if not row:
        raise HTTPException(status_code=404, detail="Memory file not found")
    if user_id == "api":
        if not row.get("project_id"):  # user memory is a person's, not the API key's
            raise HTTPException(status_code=404, detail="Memory file not found")
        await _owned_project(row["project_id"], current)
    elif row["user_id"] != user_id:
        raise HTTPException(status_code=404, detail="Memory file not found")
    return row


async def _scope_owner(project_id: Optional[str], current: tuple) -> str:
    """The user whose memory a scope is: the project's owner, or the caller."""
    if project_id:
        project = await _owned_project(project_id, current)
        if not project.get("user_id"):
            raise HTTPException(status_code=400, detail="这个项目没有所属用户，不能使用记忆")
        return project["user_id"]
    return _jwt_user(current)


class MemorySettingsPatch(BaseModel):
    enabled: Optional[bool] = None
    auto_write: Optional[bool] = None


class MemoryCreate(BaseModel):
    name: str
    content: str = ""
    project_id: Optional[str] = None


class MemoryUpdate(BaseModel):
    content: Optional[str] = None
    name: Optional[str] = None


class MemoryRestore(BaseModel):
    revision_id: int
    # True: undo that write (the transcript's 撤销); False: go back to it.
    before: bool = False


@router.get("/memory/settings")
async def get_memory_settings(current: tuple = Depends(get_api_or_jwt_user)):
    return await db.get_memory_settings(_jwt_user(current))


@router.patch("/memory/settings")
async def patch_memory_settings(body: MemorySettingsPatch,
                                current: tuple = Depends(get_api_or_jwt_user)):
    user_id = _jwt_user(current)
    out = await db.set_memory_settings(user_id, enabled=body.enabled, auto_write=body.auto_write)
    _notify(user_id, "memories")
    return out


@router.get("/memories")
async def list_memories(project_id: Optional[str] = Query(None),
                        current: tuple = Depends(get_api_or_jwt_user)):
    owner = await _scope_owner(project_id, current)
    rows = await db.list_memory_files(owner, [project_id])
    usage = await db.memory_scope_usage(owner, project_id)
    return {
        "files": [_view(r) for r in rows],
        "usage": {**usage, "max_files": config.memory_scope_max_files,
                  "max_bytes": config.memory_scope_max_bytes},
        "core_file": memory_mod.CORE_FILES["project" if project_id else "user"],
    }


@router.post("/memories")
async def create_memory(body: MemoryCreate, current: tuple = Depends(get_api_or_jwt_user)):
    owner = await _scope_owner(body.project_id, current)
    try:
        name = memory_mod.check_name(body.name)
    except EditError as e:
        raise HTTPException(status_code=400, detail=_zh(e))
    if await db.get_memory_file(owner, body.project_id, name):
        raise HTTPException(status_code=409, detail="同名记忆文件已存在")
    try:
        row = await memory_mod.write_by_user(owner, body.project_id, name, body.content)
    except EditError as e:
        raise HTTPException(status_code=400, detail=_zh(e))
    _notify(owner, "memories")
    return _view(row)


@router.get("/memories/{file_id}")
async def get_memory(file_id: str, current: tuple = Depends(get_api_or_jwt_user)):
    return _view(await _owned_memory(file_id, current))


@router.put("/memories/{file_id}")
async def update_memory(file_id: str, body: MemoryUpdate,
                        current: tuple = Depends(get_api_or_jwt_user)):
    row = await _owned_memory(file_id, current)
    try:
        if body.name is not None and body.name.strip() != row["name"]:
            name = memory_mod.check_name(body.name)
            try:
                row = await db.rename_memory_file(file_id, name)
            except ValueError:
                raise HTTPException(status_code=409, detail="同名记忆文件已存在")
        if body.content is not None and body.content != row["content"]:
            row = await memory_mod.write_by_user(row["user_id"], row.get("project_id"),
                                                 row["name"], body.content)
    except EditError as e:
        raise HTTPException(status_code=400, detail=_zh(e))
    _notify(row["user_id"], "memories")
    return _view(row)


@router.delete("/memories/{file_id}")
async def delete_memory(file_id: str, current: tuple = Depends(get_api_or_jwt_user)):
    row = await _owned_memory(file_id, current)
    await db.delete_memory_file(file_id)
    _notify(row["user_id"], "memories")
    return {"ok": True}


@router.get("/memories/{file_id}/revisions")
async def list_memory_revisions(file_id: str, current: tuple = Depends(get_api_or_jwt_user)):
    await _owned_memory(file_id, current)
    revs = await db.list_memory_revisions(file_id)
    task_names = await _task_names([r["actor_ref"] for r in revs if r["actor"] == "scheduled"])
    return {"revisions": [
        {**r, "size": len(r["content"].encode("utf-8")),
         "task_name": task_names.get(r.get("actor_ref") or "")}
        for r in revs]}


@router.post("/memories/{file_id}/restore")
async def restore_memory(file_id: str, body: MemoryRestore,
                         current: tuple = Depends(get_api_or_jwt_user)):
    row = await _owned_memory(file_id, current)
    try:
        restored = await memory_mod.restore(row, body.revision_id, body.before)
    except EditError as e:
        raise HTTPException(status_code=400, detail=_zh(e))
    _notify(row["user_id"], "memories")
    return {"deleted": restored is None, "file": _view(restored) if restored else None}


async def _task_names(task_ids: List[Optional[str]]) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for tid in {t for t in task_ids if t}:
        task = await db.get_scheduled_task(tid)
        if task:
            out[tid] = task["name"]
    return out
