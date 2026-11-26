"""
Skills (技能) management API — the user's side of skills.py.

Built-in skills are read-only (a user can switch one off, download it, or
shadow it with an own skill of the same name). Own skills are created in the
app (name + description + instructions → SKILL.md), imported from a zip /
`.skill` archive, saved from a draft the agent wrote into a conversation's
`outputs/skills/<dir>/` (skill-creator → 保存为技能, after the user has seen
it), edited (SKILL.md, files added or removed), bound to one project or
global, switched on/off, rolled back to an earlier version, downloaded and
deleted.

Phase 3: imports from a URL / GitHub link and from another user's share
link go through a REVIEW — the fetched bytes are stored as a pending import,
shown with a static risk scan (skills.scan_risks), and only those bytes are
saved on confirm. A skill can be shared by a revocable link (the recipient
saves a copy). Per-skill credentials are stored encrypted and injected by
the egress proxy (skills.network_rules). Usage numbers come from skill_usage.

Skills belong to a user account: the API key has none to manage (403), like
personal memory. Every write is validated and redacted by skills.build_skill
and published as a `skills` live event.
"""

import asyncio
import json
import posixpath
import uuid
from typing import Any, Dict, List, Optional
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel

from core import db
from core.auth import get_api_or_jwt_user
from core.config import config
from features import skill_fetch, skills as skills_mod
from features.skills import SKILL_FILE, SkillError
from routers.common import _notify, _owns
from routers.projects import (
    _assert_same_owner,
    _output_size,
    _OutputTooLarge,
    _owned_project,
    _read_output_bytes,
)

router = APIRouter()


def _jwt_user(current: tuple) -> str:
    user_id, _username = current
    if user_id == "api":
        raise HTTPException(status_code=403, detail="技能属于用户账号，API key 不能管理技能")
    return user_id


def _user_view(row: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "id": row["id"], "ref": row["id"], "name": row["name"], "description": row["description"],
        "source": "user", "origin": row["source"], "enabled": row["enabled"],
        "project_id": row.get("project_id"),
        "size": row["size"], "file_count": row["file_count"], "version": row["version"],
        "created_at": row["created_at"], "updated_at": row["updated_at"],
        "path": f"{config.sandbox_skills_dir}/{row['name']}/",
        "source_info": _source_info(row.get("source_info")),
    }


def _source_info(raw: Optional[str]) -> Optional[Dict[str, Any]]:
    try:
        info = json.loads(raw) if raw else None
    except (json.JSONDecodeError, TypeError):
        return None
    return info if isinstance(info, dict) else None


def _builtin_view(sk: skills_mod.Skill, enabled: bool, shadowed: bool) -> Dict[str, Any]:
    return {
        "id": f"builtin:{sk.name}", "ref": f"builtin/{sk.name}", "name": sk.name,
        "description": sk.description, "source": "builtin", "origin": "builtin",
        "enabled": enabled, "shadowed": shadowed, "project_id": None,
        "size": sum(len(f["content"]) for f in sk.files), "file_count": len(sk.files),
        "version": None, "created_at": None, "updated_at": None,
        "path": f"{config.sandbox_skills_dir}/{sk.name}/",
    }


def _file_list(files: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return [{"path": f["path"], "size": len(f["content"]) if "content" in f else f["size"],
             "executable": f["executable"]} for f in files]


def _detail(view: Dict[str, Any], files: List[Dict[str, Any]]) -> Dict[str, Any]:
    md = next((f for f in files if f["path"] == SKILL_FILE), None)
    text = md["content"].decode("utf-8", errors="replace") if md else ""
    return {**view, "files": _file_list(files), "skill_md": text,
            "risks": skills_mod.scan_risks(files),
            "secrets_declared": skills_mod.declared_secrets(text)}


def _file_payload(f: Dict[str, Any]) -> Dict[str, Any]:
    text = skills_mod.is_text(f["content"])
    return {"path": f["path"], "size": len(f["content"]), "executable": f["executable"],
            "text": text, "content": f["content"].decode("utf-8") if text else None}


def _zip_response(name: str, files: List[Dict[str, Any]]) -> Response:
    data = skills_mod.to_archive(name, files)
    return Response(data, media_type="application/zip", headers={
        "Content-Disposition": f"attachment; filename*=UTF-8''{quote(name)}.zip"})


def _builtin(name: str) -> skills_mod.Skill:
    sk = skills_mod.builtin_skills().get(name)
    if sk is None:
        raise HTTPException(status_code=404, detail="Skill not found")
    return sk


async def _owned_skill(skill_id: str, current: tuple) -> Dict[str, Any]:
    user_id = _jwt_user(current)
    row = await db.get_skill(skill_id)
    if not row or row["user_id"] != user_id:
        raise HTTPException(status_code=404, detail="Skill not found")
    return row


async def _check_caps(user_id: str, size: int, replacing: Optional[Dict[str, Any]]) -> None:
    usage = await db.skill_usage(user_id)
    if replacing is None and usage["skills"] >= config.user_skills_max:
        raise HTTPException(status_code=400, detail=f"最多 {config.user_skills_max} 个技能，请先删除不用的")
    total = usage["bytes"] - (replacing["size"] if replacing else 0) + size
    if total > config.user_skills_max_bytes:
        raise HTTPException(status_code=413, detail=f"所有技能合计最大 {config.user_skills_max_bytes // (1024 * 1024)} MB")


async def _save(user_id: str, files: List[Dict[str, Any]], origin: str,
                replacing: Optional[Dict[str, Any]] = None,
                project_id: Optional[str] = None,
                source_info: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Validate + store a skill's whole file set (create, or replace
    `replacing`) and record it as a version."""
    try:
        meta, files = await asyncio.to_thread(skills_mod.build_skill, files)
    except SkillError as e:
        raise HTTPException(status_code=400, detail=str(e))
    await _check_caps(user_id, sum(len(f["content"]) for f in files), replacing)
    archive = await asyncio.to_thread(skills_mod.to_archive, meta["name"], files)
    try:
        row = await db.put_skill(user_id, meta["name"], meta["description"], origin, files,
                                 skill_id=replacing["id"] if replacing else None,
                                 archive=archive, keep_versions=config.skill_versions_keep,
                                 project_id=project_id,
                                 source_info=json.dumps(source_info, ensure_ascii=False) if source_info else None)
    except ValueError:
        raise HTTPException(status_code=409, detail=f"已有名为 {meta['name']} 的技能")
    _notify(user_id, "skills")
    return row


async def _read_upload(file: UploadFile, limit: int) -> bytes:
    data = await file.read(limit + 1)
    if len(data) > limit:
        raise HTTPException(status_code=413, detail=f"文件最大 {limit // (1024 * 1024)} MB")
    return data


async def _skill_project(project_id: Optional[str], current: tuple, owner: str) -> Optional[str]:
    """Validate the project a skill is bound to: the caller's own."""
    if not project_id:
        return None
    project = await _owned_project(project_id, current)
    _assert_same_owner(project, owner)
    return project["id"]


class SkillCreate(BaseModel):
    name: str
    description: str
    instructions: str = ""
    project_id: Optional[str] = None


class SkillUpdate(BaseModel):
    skill_md: Optional[str] = None
    enabled: Optional[bool] = None
    # Explicit null makes the skill global again (model_fields_set).
    project_id: Optional[str] = None


class SkillRestore(BaseModel):
    version_id: int


class UrlImport(BaseModel):
    url: str


class ImportConfirm(BaseModel):
    replace: bool = False
    project_id: Optional[str] = None


class SecretPut(BaseModel):
    host: str
    header: Optional[str] = None
    format: Optional[str] = None
    value: str


class DraftSave(BaseModel):
    conversation_id: str
    dir: str
    replace: bool = False
    project_id: Optional[str] = None


class BuiltinPatch(BaseModel):
    enabled: bool


@router.get("/skills")
async def list_skills(current: tuple = Depends(get_api_or_jwt_user)):
    user_id = _jwt_user(current)
    mine = await db.list_skills(user_id)
    prefs = await db.get_builtin_skill_prefs(user_id)
    # Only a global own skill hides a built-in everywhere; a project-bound one
    # replaces it inside its project only.
    own_names = {r["name"] for r in mine if not r.get("project_id")}
    builtin = [_builtin_view(sk, prefs.get(name, True), name in own_names)
               for name, sk in skills_mod.builtin_skills().items()]
    usage = await db.skill_usage(user_id)
    return {
        "enabled": config.skills_enabled,
        "builtin": builtin,
        "mine": [_user_view(r) for r in mine],
        "usage": {**usage, "max_skills": config.user_skills_max,
                  "max_bytes": config.user_skills_max_bytes},
        "limits": {"max_files": config.skill_max_files, "max_bytes": config.skill_max_bytes,
                   "versions_keep": config.skill_versions_keep,
                   "upload_max_bytes": config.skill_upload_max_bytes,
                   "invoke_max": config.skill_invoke_max},
    }


@router.post("/skills")
async def create_skill(body: SkillCreate, current: tuple = Depends(get_api_or_jwt_user)):
    user_id = _jwt_user(current)
    try:
        text = skills_mod.compose_skill_md(body.name, body.description, body.instructions)
    except SkillError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if await db.get_skill_by_name(user_id, body.name.strip()):
        raise HTTPException(status_code=409, detail=f"已有名为 {body.name.strip()} 的技能")
    project_id = await _skill_project(body.project_id, current, user_id)
    row = await _save(user_id, [{"path": SKILL_FILE, "content": text.encode("utf-8")}], "created",
                      project_id=project_id)
    return _user_view(row)


@router.post("/skills/import")
async def import_skill(file: UploadFile = File(...), replace: bool = Query(False),
                       project_id: Optional[str] = Query(None),
                       current: tuple = Depends(get_api_or_jwt_user)):
    """A zip / .skill archive holding one skill. Same name as an own skill →
    409 unless `replace` (then that skill's files are replaced; its project
    binding is kept)."""
    user_id = _jwt_user(current)
    project_id = await _skill_project(project_id, current, user_id)
    data = await _read_upload(file, config.skill_upload_max_bytes)
    try:
        files = await asyncio.to_thread(skills_mod.read_archive, data)
        meta, _ = await asyncio.to_thread(skills_mod.build_skill, files)
    except SkillError as e:
        raise HTTPException(status_code=400, detail=str(e))
    existing = await db.get_skill_by_name(user_id, meta["name"])
    if existing and not replace:
        raise HTTPException(status_code=409, detail=f"已有名为 {meta['name']} 的技能")
    row = await _save(user_id, files, "imported", replacing=existing, project_id=project_id)
    return _user_view(row)


# ── drafts: skill-creator wrote outputs/skills/<dir>/ in a conversation ──

async def _conversation_drafts(conversation_id: str, current: tuple):
    user_id = _jwt_user(current)
    conv = await db.get_conversation(conversation_id)
    if not conv or not _owns(conv, user_id):
        raise HTTPException(status_code=404, detail="Conversation not found")
    return user_id, skills_mod.find_drafts(await db.conversation_result_files(conversation_id))


async def _draft_files(files: Dict[str, str]) -> List[Dict[str, Any]]:
    """The draft's bytes, from OUR copies of the conversation's result files
    (server-derived names, never a client URL), size-capped."""
    if len(files) > config.skill_max_files:
        raise HTTPException(status_code=400, detail=f"一个技能最多 {config.skill_max_files} 个文件")
    out, budget = [], config.skill_max_bytes
    for inner, url in sorted(files.items()):
        try:
            data = await asyncio.to_thread(_read_output_bytes, url, budget)
        except _OutputTooLarge:
            raise HTTPException(status_code=413, detail=f"技能解压后最大 {config.skill_max_bytes // (1024 * 1024)} MB")
        except FileNotFoundError:
            raise HTTPException(status_code=404, detail=f"草稿文件已不可用：{inner}")
        budget -= len(data)
        out.append({"path": inner, "content": data,
                    "executable": inner.startswith("scripts/") and inner.endswith((".py", ".sh"))})
    return out


@router.get("/skills/drafts")
async def list_skill_drafts(conversation_id: str = Query(...),
                            current: tuple = Depends(get_api_or_jwt_user)):
    """The skill drafts in a conversation's results: what 保存为技能 would
    save — SKILL.md in full, the file list, whether it is valid, and whether
    an own skill of that name exists (saving then replaces it)."""
    user_id, drafts = await _conversation_drafts(conversation_id, current)
    out = []
    for d, files in sorted(drafts.items()):
        entry: Dict[str, Any] = {"dir": d, "path": f"{skills_mod.DRAFT_PREFIX}{d}/", "name": None,
                                 "description": None, "skill_md": "", "error": None, "existing": None}
        sizes = await asyncio.to_thread(lambda: {p: _output_size(u) for p, u in files.items()})
        entry["files"] = [{"path": p, "size": sizes[p]} for p in sorted(files)]
        try:
            raw = await asyncio.to_thread(_read_output_bytes, files[SKILL_FILE], config.skill_max_bytes)
            entry["skill_md"] = raw.decode("utf-8", errors="replace")
            meta, _ = skills_mod.parse_skill_md(entry["skill_md"])
            entry["name"], entry["description"] = meta["name"], meta["description"]
            existing = await db.get_skill_by_name(user_id, meta["name"])
            if existing:
                entry["existing"] = _user_view(existing)
        except SkillError as e:
            entry["error"] = str(e)
        except (_OutputTooLarge, FileNotFoundError):
            entry["error"] = "SKILL.md 已不可用"
        out.append(entry)
    return {"drafts": out}


@router.post("/skills/from-draft")
async def save_skill_draft(body: DraftSave, current: tuple = Depends(get_api_or_jwt_user)):
    """保存为技能: the user saves a draft they have seen. Same name as an own
    skill → 409 unless `replace` (a new version of it)."""
    user_id, drafts = await _conversation_drafts(body.conversation_id, current)
    files = drafts.get(body.dir)
    if files is None:
        raise HTTPException(status_code=404, detail="该对话中没有这个技能草稿")
    data = await _draft_files(files)
    try:
        meta, _ = await asyncio.to_thread(skills_mod.build_skill, data)
    except SkillError as e:
        raise HTTPException(status_code=400, detail=str(e))
    existing = await db.get_skill_by_name(user_id, meta["name"])
    if existing and not body.replace:
        raise HTTPException(status_code=409, detail=f"已有名为 {meta['name']} 的技能")
    project_id = await _skill_project(body.project_id, current, user_id)
    row = await _save(user_id, data, "drafted", replacing=existing, project_id=project_id)
    return _user_view(row)


# ── phase 3: reviewed imports (URL / GitHub / a share link) ────────────

async def _pending_preview(user_id: str, kind: str, files: List[Dict[str, Any]],
                           source_info: Dict[str, Any]) -> Dict[str, Any]:
    """Validate, store the exact bytes as a pending import, and describe them
    for the review: SKILL.md in full, files, risks, credentials it asks for,
    and the own skill it would replace."""
    try:
        meta, files = await asyncio.to_thread(skills_mod.build_skill, files)
    except SkillError as e:
        raise HTTPException(status_code=400, detail=str(e))
    archive = await asyncio.to_thread(skills_mod.to_archive, meta["name"], files)
    if len(archive) > config.skill_upload_max_bytes:
        raise HTTPException(status_code=413, detail="技能太大")
    token = uuid.uuid4().hex
    await db.put_skill_import(token, user_id, kind, json.dumps(source_info, ensure_ascii=False),
                              archive, config.skill_import_ttl_seconds)
    md = next(f for f in files if f["path"] == SKILL_FILE)["content"].decode("utf-8", errors="replace")
    existing = await db.get_skill_by_name(user_id, meta["name"])
    return {
        "token": token, "name": meta["name"], "description": meta["description"],
        "skill_md": md, "files": _file_list(files), "risks": skills_mod.scan_risks(files),
        "secrets_declared": skills_mod.declared_secrets(md),
        "existing": _user_view(existing) if existing else None, "source": source_info,
        "builtin": meta["name"] in skills_mod.builtin_skills(),
    }


@router.post("/skills/import-url/preview")
async def preview_url_import(body: UrlImport, current: tuple = Depends(get_api_or_jwt_user)):
    """Fetch a skill from a GitHub / archive / SKILL.md link for review."""
    user_id = _jwt_user(current)
    try:
        files, source = await skill_fetch.fetch_skill(body.url)
    except SkillError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:  # network errors, malformed JSON, …
        raise HTTPException(status_code=502, detail=f"下载失败：{type(e).__name__}")
    return await _pending_preview(user_id, "url", files, source)


@router.post("/skills/imports/{token}/confirm")
async def confirm_import(token: str, body: ImportConfirm, current: tuple = Depends(get_api_or_jwt_user)):
    """Save exactly what was reviewed. Same name as an own skill → 409 unless
    `replace` (a new version of it)."""
    user_id = _jwt_user(current)
    pending = await db.take_skill_import(token, user_id, config.skill_import_ttl_seconds)
    if pending is None:
        raise HTTPException(status_code=404, detail="这次导入已过期，请重新打开链接")
    files = await asyncio.to_thread(skills_mod.read_archive, pending["archive"])
    meta, _ = await asyncio.to_thread(skills_mod.build_skill, files)
    existing = await db.get_skill_by_name(user_id, meta["name"])
    if existing and not body.replace:
        raise HTTPException(status_code=409, detail=f"已有名为 {meta['name']} 的技能")
    project_id = await _skill_project(body.project_id, current, user_id)
    origin = "url" if pending["kind"] == "url" else "shared"
    row = await _save(user_id, files, origin, replacing=existing, project_id=project_id,
                      source_info=json.loads(pending["source_info"]))
    await db.delete_skill_import(token)
    return _user_view(row)


@router.post("/skills/shared/{share_token}/preview")
async def preview_shared(share_token: str, current: tuple = Depends(get_api_or_jwt_user)):
    """Another user's shared skill, for review (its current version)."""
    user_id = _jwt_user(current)
    share = await db.get_skill_share(share_token)
    skill = await db.get_skill(share["skill_id"]) if share else None
    if not skill:
        raise HTTPException(status_code=404, detail="分享链接已失效")
    owner = await db.get_user_by_id(skill["user_id"])
    files = await db.get_skill_files(skill["id"])
    source = {"type": "share", "owner": (owner or {}).get("username") or "?",
              "own": skill["user_id"] == user_id}
    return await _pending_preview(user_id, "share", files, source)


@router.get("/skills/usage")
async def skills_usage(days: int = Query(None), current: tuple = Depends(get_api_or_jwt_user)):
    user_id = _jwt_user(current)
    days = max(1, min(days or config.skill_usage_days, 365))
    return {"days": days, "skills": await db.skill_usage_summary(user_id, days)}


# Built-in routes before /skills/{skill_id}/…: a built-in named e.g. `file`
# would otherwise be read as skill id "builtin".

@router.get("/skills/builtin/{name}")
async def get_builtin_skill(name: str, current: tuple = Depends(get_api_or_jwt_user)):
    user_id = _jwt_user(current)
    sk = _builtin(name)
    prefs = await db.get_builtin_skill_prefs(user_id)
    shadowed = await db.get_skill_by_name(user_id, name) is not None
    return _detail(_builtin_view(sk, prefs.get(name, True), shadowed), sk.files)


@router.patch("/skills/builtin/{name}")
async def patch_builtin_skill(name: str, body: BuiltinPatch,
                              current: tuple = Depends(get_api_or_jwt_user)):
    user_id = _jwt_user(current)
    sk = _builtin(name)
    await db.set_builtin_skill_pref(user_id, name, body.enabled)
    _notify(user_id, "skills")
    shadowed = await db.get_skill_by_name(user_id, name) is not None
    return _builtin_view(sk, body.enabled, shadowed)


@router.get("/skills/builtin/{name}/file")
async def get_builtin_skill_file(name: str, path: str = Query(...),
                                 current: tuple = Depends(get_api_or_jwt_user)):
    _jwt_user(current)
    f = next((f for f in _builtin(name).files if f["path"] == path), None)
    if f is None:
        raise HTTPException(status_code=404, detail="File not found")
    return _file_payload(f)


@router.get("/skills/builtin/{name}/download")
async def download_builtin_skill(name: str, current: tuple = Depends(get_api_or_jwt_user)):
    _jwt_user(current)
    sk = _builtin(name)
    return _zip_response(sk.name, sk.files)


@router.get("/skills/{skill_id}")
async def get_skill(skill_id: str, current: tuple = Depends(get_api_or_jwt_user)):
    row = await _owned_skill(skill_id, current)
    return _detail(_user_view(row), await db.get_skill_files(skill_id))


@router.put("/skills/{skill_id}")
async def update_skill(skill_id: str, body: SkillUpdate,
                       current: tuple = Depends(get_api_or_jwt_user)):
    """Edit SKILL.md (its frontmatter may rename the skill), switch it, and/or
    bind it to a project (null: every conversation)."""
    row = await _owned_skill(skill_id, current)
    if "project_id" in body.model_fields_set:
        project_id = await _skill_project(body.project_id, current, row["user_id"])
        if project_id != row.get("project_id"):
            row = await db.set_skill_project(skill_id, project_id)
            _notify(row["user_id"], "skills")
    if body.skill_md is not None:
        files = await db.get_skill_files(skill_id)
        files = [f for f in files if f["path"] != SKILL_FILE]
        files.append({"path": SKILL_FILE, "content": body.skill_md.encode("utf-8"), "executable": False})
        row = await _save(row["user_id"], files, row["source"], replacing=row)
    if body.enabled is not None and body.enabled != row["enabled"]:
        row = await db.set_skill_enabled(skill_id, body.enabled)
        _notify(row["user_id"], "skills")
    return _user_view(row)


@router.delete("/skills/{skill_id}")
async def delete_skill(skill_id: str, current: tuple = Depends(get_api_or_jwt_user)):
    row = await _owned_skill(skill_id, current)
    await db.delete_skill(skill_id)
    _notify(row["user_id"], "skills")
    return {"ok": True}


@router.get("/skills/{skill_id}/file")
async def get_skill_file(skill_id: str, path: str = Query(...),
                         current: tuple = Depends(get_api_or_jwt_user)):
    await _owned_skill(skill_id, current)
    f = await db.get_skill_file(skill_id, path)
    if f is None:
        raise HTTPException(status_code=404, detail="File not found")
    return _file_payload(f)


@router.post("/skills/{skill_id}/files")
async def add_skill_files(skill_id: str, files: List[UploadFile] = File(...),
                          dir: str = Query(""), current: tuple = Depends(get_api_or_jwt_user)):
    """Add files into the skill (into `dir`, e.g. scripts); a same path is replaced."""
    row = await _owned_skill(skill_id, current)
    try:
        base = skills_mod.normalize_path(dir) if dir.strip("/ ") else ""
    except SkillError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if base is None:
        raise HTTPException(status_code=400, detail="文件夹名称不合法")
    current_files = {f["path"]: f for f in await db.get_skill_files(skill_id)}
    for up in files:
        name = posixpath.basename((up.filename or "").replace("\\", "/"))
        if not name:
            raise HTTPException(status_code=400, detail="文件名不合法")
        path = posixpath.join(base, name) if base else name
        if path == SKILL_FILE:
            raise HTTPException(status_code=400, detail="SKILL.md 请直接在页面上编辑")
        content = await _read_upload(up, config.skill_max_bytes)
        current_files[path] = {"path": path, "content": content,
                               "executable": path.endswith((".sh", ".py")) and "scripts/" in f"/{path}"}
    row = await _save(row["user_id"], list(current_files.values()), row["source"], replacing=row)
    return _detail(_user_view(row), await db.get_skill_files(skill_id))


@router.delete("/skills/{skill_id}/files")
async def delete_skill_file(skill_id: str, path: str = Query(...),
                            current: tuple = Depends(get_api_or_jwt_user)):
    row = await _owned_skill(skill_id, current)
    if path == SKILL_FILE:
        raise HTTPException(status_code=400, detail="SKILL.md 不能删除")
    files = await db.get_skill_files(skill_id)
    if not any(f["path"] == path for f in files):
        raise HTTPException(status_code=404, detail="File not found")
    row = await _save(row["user_id"], [f for f in files if f["path"] != path], row["source"], replacing=row)
    return _detail(_user_view(row), await db.get_skill_files(skill_id))


@router.get("/skills/{skill_id}/versions")
async def list_skill_versions(skill_id: str, current: tuple = Depends(get_api_or_jwt_user)):
    row = await _owned_skill(skill_id, current)
    return {"versions": [{**v, "current": v["version"] == row["version"]}
                         for v in await db.list_skill_versions(skill_id)]}


@router.post("/skills/{skill_id}/restore")
async def restore_skill_version(skill_id: str, body: SkillRestore,
                                current: tuple = Depends(get_api_or_jwt_user)):
    """恢复到此版本: the skill becomes that version's files again — saved as
    a NEW version, so the restore itself can be undone the same way."""
    row = await _owned_skill(skill_id, current)
    v = await db.get_skill_version(skill_id, body.version_id)
    if v is None:
        raise HTTPException(status_code=404, detail="这个版本已不在历史记录中")
    try:
        files = await asyncio.to_thread(skills_mod.read_archive, v["archive"])
    except SkillError as e:
        raise HTTPException(status_code=400, detail=str(e))
    row = await _save(row["user_id"], files, row["source"], replacing=row)
    return _user_view(row)


@router.get("/skills/{skill_id}/share")
async def get_skill_share_link(skill_id: str, current: tuple = Depends(get_api_or_jwt_user)):
    await _owned_skill(skill_id, current)
    share = await db.get_skill_share_by_skill(skill_id)
    return {"token": share["token"] if share else None}


@router.post("/skills/{skill_id}/share")
async def share_skill(skill_id: str, current: tuple = Depends(get_api_or_jwt_user)):
    """A link other users open to review and copy this skill (its current
    version at the time they open it). One per skill; revocable."""
    row = await _owned_skill(skill_id, current)
    share = await db.create_skill_share(uuid.uuid4().hex, skill_id, row["user_id"])
    return {"token": share["token"]}


@router.delete("/skills/{skill_id}/share")
async def unshare_skill(skill_id: str, current: tuple = Depends(get_api_or_jwt_user)):
    await _owned_skill(skill_id, current)
    return {"revoked": await db.delete_skill_share(skill_id)}


def _secret_view(r: Dict[str, Any]) -> Dict[str, Any]:
    """Never the value — only whether it can still be decrypted."""
    return {"name": r["name"], "host": r["host"], "header": r["header"], "format": r["format"],
            "updated_at": r["updated_at"],
            "readable": skills_mod.decrypt_secret(r["value_enc"]) is not None}


@router.get("/skills/{skill_id}/secrets")
async def list_skill_secrets(skill_id: str, current: tuple = Depends(get_api_or_jwt_user)):
    await _owned_skill(skill_id, current)
    files = await db.get_skill_files(skill_id)
    md = next((f for f in files if f["path"] == SKILL_FILE), None)
    declared = skills_mod.declared_secrets(md["content"].decode("utf-8", errors="replace")) if md else []
    return {"declared": declared,
            "configured": [_secret_view(r) for r in await db.list_skill_secrets([skill_id])]}


@router.put("/skills/{skill_id}/secrets/{name}")
async def put_skill_secret(skill_id: str, name: str, body: SecretPut,
                           current: tuple = Depends(get_api_or_jwt_user)):
    row = await _owned_skill(skill_id, current)
    try:
        spec = skills_mod.check_secret_spec(name, body.host, body.header, body.format)
    except SkillError as e:
        raise HTTPException(status_code=400, detail=str(e))
    value = body.value.strip()
    if not value or len(value) > 4096 or any(c in value for c in "\r\n"):
        raise HTTPException(status_code=400, detail="密钥值不能为空、不能换行，最长 4096 个字符")
    existing = {r["name"] for r in await db.list_skill_secrets([skill_id])}
    if spec["name"] not in existing and len(existing) >= config.skill_secrets_max_per_skill:
        raise HTTPException(status_code=400, detail=f"每个技能最多 {config.skill_secrets_max_per_skill} 个密钥")
    await db.put_skill_secret(skill_id, spec["name"], spec["host"], spec["header"], spec["format"],
                              await asyncio.to_thread(skills_mod.encrypt_secret, value))
    _notify(row["user_id"], "skills")
    return {"configured": [_secret_view(r) for r in await db.list_skill_secrets([skill_id])]}


@router.delete("/skills/{skill_id}/secrets/{name}")
async def delete_skill_secret(skill_id: str, name: str, current: tuple = Depends(get_api_or_jwt_user)):
    row = await _owned_skill(skill_id, current)
    if not await db.delete_skill_secret(skill_id, name):
        raise HTTPException(status_code=404, detail="Secret not found")
    _notify(row["user_id"], "skills")
    return {"configured": [_secret_view(r) for r in await db.list_skill_secrets([skill_id])]}


@router.get("/skills/{skill_id}/download")
async def download_skill(skill_id: str, current: tuple = Depends(get_api_or_jwt_user)):
    row = await _owned_skill(skill_id, current)
    return _zip_response(row["name"], await db.get_skill_files(skill_id))
