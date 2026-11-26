"""
Conversation CRUD: list / search / create / get / rename / pin / seen /
delete / batch, plus the shared purge and the startup empty-conversation sweep.
"""

import asyncio
import json
import os
from typing import List, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from core import run_registry
from core.auth import get_api_or_jwt_user
from core.config import config, logger, redact_secrets
from core.db import (
    UnknownUserError,
    create_conversation,
    delete_conversation,
    get_conversation,
    get_messages,
    list_abandoned_empty_conversations,
    list_conversations,
    mark_conversation_seen,
    search_conversations,
    set_conversation_project,
    set_conversations_archived,
    shares_of_conversation,
    update_conversation,
)
from javis import javis_handover
from routers.common import (
    _notify,
    _notify_conversations,
    _owned_conversation,
    _owns,
)
from routers.projects import (
    _assert_same_owner,
    _owned_project,
)
from routers.shares import _remove_share_files
from sandbox import docker_sandbox, e2b_persist, preview_store
from sandbox.sandbox_manager import (
    _cloud_enabled,
    delete_private_objects,
    delete_snapshot_object,
    upload_thumb_key,
    upload_thumb_name,
)

router = APIRouter()


# ============================================================================
# Conversation CRUD Endpoints (Phase 1 — sidebar + persistence)
# ============================================================================

class CreateConversationRequest(BaseModel):
    title: str = ""
    project_id: Optional[str] = None


class UpdateConversationRequest(BaseModel):
    title: Optional[str] = None
    pinned: Optional[bool] = None
    archived: Optional[bool] = None
    # Sent → move into that project; sent as null → move out. Absent → untouched.
    project_id: Optional[str] = None


BATCH_MAX_IDS = 200


class BatchConversationsRequest(BaseModel):
    action: Literal["archive", "unarchive", "move", "delete"]
    ids: List[str] = Field(min_length=1, max_length=BATCH_MAX_IDS)
    # `move` only: the target project, or null to move out of any project.
    project_id: Optional[str] = None


@router.get("/conversations")
async def list_conversations_endpoint(current: tuple = Depends(get_api_or_jwt_user)):
    user_id, _username = current
    convs = await list_conversations(user_id=user_id if user_id != "api" else None)
    # Runs continue in the background while the user is elsewhere — the
    # sidebar marks those conversations so the work isn't invisible.
    for c in convs:
        c["running"] = run_registry.is_active(c["id"])
    return {"conversations": convs}


# Declared before /conversations/{conversation_id}, which would otherwise
# take "search" for a conversation id.
@router.get("/conversations/search")
async def search_conversations_endpoint(q: str = Query("", max_length=200),
                                        limit: int = Query(30, ge=1, le=50),
                                        current: tuple = Depends(get_api_or_jwt_user),
                                        project_id: Optional[str] = None):
    """Search titles, questions and final answers (not thinking / tool output).
    `project_id` narrows it to that project's conversations."""
    user_id, _username = current
    if project_id:
        await _owned_project(project_id, current)
    results = await search_conversations(user_id if user_id != "api" else None, q, limit=limit,
                                         project_id=project_id)
    return {"results": results}


@router.post("/conversations")
async def create_conversation_endpoint(request: CreateConversationRequest, current: tuple = Depends(get_api_or_jwt_user)):
    user_id, _username = current
    owner = user_id if user_id != "api" else None
    if request.project_id:
        project = await _owned_project(request.project_id, current)
        _assert_same_owner(project, owner)
    try:
        conv = await create_conversation(title=request.title, user_id=owner,
                                         project_id=request.project_id or None)
    except UnknownUserError:
        # Valid signature, but the account no longer exists (DB reset with
        # JWT_SECRET kept) — a session problem, so 401 → the client re-logs in.
        raise HTTPException(status_code=401, detail="User no longer exists")
    _notify(owner, "conversations", [conv["id"]])
    return {"conversation": conv}


async def _with_local_manifest(conv: dict) -> dict:
    """Docker backend: the workspace panel shows the directory as it is now
    (also mid-turn, after a stopped or killed turn, and with files put there
    by hand), not the listing the last finished turn stored. No directory
    yet (a conversation of the e2b days): the stored listing stays, and the
    first file request imports its snapshot (adopt_cloud_workspace)."""
    root = docker_sandbox.workspace_dir(conv.get("id"))
    if not root or not await asyncio.to_thread(os.path.isdir, root):
        return conv
    try:
        manifest = await asyncio.to_thread(docker_sandbox.live_manifest, conv.get("id"))
    except Exception as e:
        logger.warning(f"Workspace of {conv.get('id')} not listed: {e}")
        return conv
    # As the stored one: a file name can embed a credential.
    return {**conv, "snapshot_manifest": redact_secrets(json.dumps(manifest or {}, ensure_ascii=False))}


@router.get("/conversations/{conversation_id}")
async def get_conversation_endpoint(conversation_id: str, current: tuple = Depends(get_api_or_jwt_user)):
    user_id, _username = current
    conv = await get_conversation(conversation_id)
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found")
    if not _owns(conv, user_id):
        raise HTTPException(status_code=404, detail="Conversation not found")
    msgs = await get_messages(conversation_id)
    if docker_sandbox.enabled():
        conv = await _with_local_manifest(conv)
    # `running`: a detached turn is still in flight — the client re-attaches
    # to it via GET /runs/{id} instead of showing a turn with no answer.
    return {"conversation": conv, "messages": msgs,
            "running": run_registry.is_active(conversation_id)}


@router.post("/conversations/{conversation_id}/seen")
async def mark_conversation_seen_endpoint(conversation_id: str, current: tuple = Depends(get_api_or_jwt_user)):
    """The conversation is on the user's screen — clears its unread dot (and
    its scheduled-run inbox entries)."""
    conv = await _owned_conversation(conversation_id, current)
    await mark_conversation_seen(conversation_id)
    _notify_conversations([conv], inbox=True)
    return {"ok": True}


@router.patch("/conversations/{conversation_id}")
async def update_conversation_endpoint(conversation_id: str, request: UpdateConversationRequest, current: tuple = Depends(get_api_or_jwt_user)):
    user_id, _username = current
    conv = await get_conversation(conversation_id)
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found")
    if not _owns(conv, user_id):
        raise HTTPException(status_code=404, detail="Conversation not found")
    if "project_id" in request.model_fields_set:
        if request.project_id:
            project = await _owned_project(request.project_id, current)
            _assert_same_owner(project, conv.get("user_id"))
        await set_conversation_project(conversation_id, request.project_id or None)
    if request.archived is not None:
        await set_conversations_archived([conversation_id], request.archived)
    updated = await update_conversation(conversation_id, title=request.title, pinned=request.pinned)
    _notify_conversations([conv], inbox=bool(request.archived))
    return {"conversation": updated}


@router.delete("/conversations/{conversation_id}")
async def delete_conversation_endpoint(conversation_id: str, current: tuple = Depends(get_api_or_jwt_user)):
    user_id, _username = current
    conv = await get_conversation(conversation_id)
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found")
    if not _owns(conv, user_id):
        raise HTTPException(status_code=404, detail="Conversation not found")
    await _purge_conversation(conv)
    _notify_conversations([conv], inbox=True)
    return {"ok": True}


async def _purge_conversation(conv: dict) -> None:
    """Delete a conversation and everything hanging off it. Shared by the
    single and the batch delete, so a batch can never skip a step."""
    conversation_id = conv["id"]
    # A run still going for it would otherwise keep a sandbox (and model
    # calls) alive for a conversation that no longer exists.
    run_registry.cancel_run(conversation_id)
    # Its public share pages go with it (the rows cascade; the files and OSS
    # objects don't). Best-effort: a failed OSS delete is logged — the user
    # asked for the conversation to be gone, not to keep it around for that.
    for share in await shares_of_conversation(conversation_id):
        try:
            await _remove_share_files(share)
        except Exception as e:
            logger.warning(f"Share revoke failed for {share['token']} on conversation delete: {e}")
    # Its uploads' chip thumbnails are named by its user rows — read them
    # before the rows go.
    thumb_keys: List[str] = []
    for m in await get_messages(conversation_id):
        if m.get("role") != "user":
            continue
        try:
            for url in (json.loads(m.get("files_url") or "{}") or {}).values():
                if name := upload_thumb_name(url):
                    thumb_keys.append(upload_thumb_key(conv.get("user_id") or "api", name))
        except (json.JSONDecodeError, TypeError, AttributeError):
            pass
    await delete_conversation(conversation_id)
    # GC its thumbnails + dra-look previews, then its private upload originals
    # (best-effort).
    await asyncio.to_thread(preview_store.delete_for_conversation, conversation_id, tuple(thumb_keys))
    await asyncio.to_thread(javis_handover.discard, conversation_id)
    if _cloud_enabled():
        try:
            await asyncio.to_thread(
                delete_private_objects,
                prefix=f"{config.upload_object_prefix}/{conversation_id}/")
        except Exception as e:
            logger.warning(f"Upload object GC failed for {conversation_id}: {e}")
    # GC the conversation's snapshot objects (best-effort — rotation on save
    # keeps this list complete, so nothing else references them). Both
    # machines' snapshots: the code sandbox's workspace and the desktop's
    # browser session are separate objects in separate columns.
    for col in ("snapshot_keys", "desktop_snapshot_keys"):
        try:
            for key in json.loads(conv.get(col) or "[]"):
                if isinstance(key, str):
                    await delete_snapshot_object(key)
        except (json.JSONDecodeError, TypeError):
            pass
    if conv.get("workspace_backup_key"):
        await delete_snapshot_object(conv["workspace_backup_key"])
    # e2b (javis.md §P3.27): the workspace is a paused sandbox — kill each
    # one its keys name (older keys usually name the same sandbox).
    try:
        killed = set()
        for key in json.loads(conv.get("snapshot_keys") or "[]"):
            parsed = e2b_persist.parse_key(key)
            if parsed and parsed[1] not in killed:
                killed.add(parsed[1])
                await asyncio.to_thread(e2b_persist.kill, key)
    except (json.JSONDecodeError, TypeError):
        pass
    # Docker backend: the workspace is a directory on this machine.
    if docker_sandbox.enabled():
        try:
            if await asyncio.to_thread(docker_sandbox.remove_workspace, conversation_id):
                logger.info(f"🗑️ Workspace directory of {conversation_id} removed")
        except Exception as e:
            logger.warning(f"Workspace directory of {conversation_id} not removed: {e}")


# New chats opened and left without a message (created by the old web client
# on 新对话; it now creates them on the first send). A day of grace keeps a
# row someone is about to use.
EMPTY_CONVERSATION_TTL_HOURS = 24


async def _sweep_empty_conversations() -> int:
    """Delete abandoned empty conversations (see
    db.list_abandoned_empty_conversations); runs at startup. Through
    _purge_conversation like any other delete."""
    n = 0
    for conv_id in await list_abandoned_empty_conversations(EMPTY_CONVERSATION_TTL_HOURS):
        if run_registry.is_active(conv_id):
            continue
        conv = await get_conversation(conv_id)
        if conv:
            await _purge_conversation(conv)
            n += 1
    return n


# No route clash: there is no POST /conversations/{conversation_id}.
@router.post("/conversations/batch")
async def batch_conversations_endpoint(request: BatchConversationsRequest,
                                       current: tuple = Depends(get_api_or_jwt_user)):
    """Archive / restore / move / delete several conversations at once (the
    sidebar's multi-select and drag & drop).

    Every id goes through the same ownership check as the single-item
    endpoints, and one bad id fails only itself: an id that does not exist or
    is not the caller's is reported `not_found` (no hint which), so the client
    can keep the rest of the selection's result. Returns
    {done: [ids], failed: [{id, error}]}.
    """
    user_id, _username = current
    ids = list(dict.fromkeys(request.ids))  # dedupe, keep order
    project = None
    if request.action == "move" and request.project_id:
        project = await _owned_project(request.project_id, current)

    done: List[str] = []
    failed: List[dict] = []
    owned: List[dict] = []
    for cid in ids:
        conv = await get_conversation(cid)
        if not conv or not _owns(conv, user_id):
            failed.append({"id": cid, "error": "not_found"})
        elif project is not None and project.get("user_id") != conv.get("user_id"):
            # _assert_same_owner, per item. _owns already implies it; kept so
            # a wider ownership rule can't file A's conversation under B's project.
            failed.append({"id": cid, "error": "owner_mismatch"})
        else:
            owned.append(conv)

    if request.action in ("archive", "unarchive"):
        await set_conversations_archived([c["id"] for c in owned], request.action == "archive")
        done = [c["id"] for c in owned]

    elif request.action == "move":
        for conv in owned:
            await set_conversation_project(conv["id"], request.project_id or None)
            done.append(conv["id"])
    else:  # delete
        for conv in owned:
            try:
                await _purge_conversation(conv)
                done.append(conv["id"])
            except Exception as e:
                logger.warning(f"Batch delete failed for {conv['id']}: {e}")
                failed.append({"id": conv["id"], "error": "delete_failed"})
    # One event per owner for the whole batch, not one per row — a 200-row
    # delete would otherwise flood every open tab.
    done_set = set(done)
    _notify_conversations([c for c in owned if c["id"] in done_set],
                          inbox=request.action in ("archive", "delete"))
    return {"done": done, "failed": failed}
