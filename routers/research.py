"""
Running a research turn: /DeepResearchAgent (SSE, detached runs + persistence),
/runs re-attach + cancel, /events, desktop takeover / human answers, compaction log.
"""

import asyncio
import json
import os
import time
from typing import Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from agent import turn_checkpoints
from agent.agent_loop import non_stream_qa, stream_qa
from agent.prompts import get_system_prompt, javis_turn_context
from agent.vision import detect_vision_uploads
from core import run_registry, segments as segments_mod, user_events
from core.auth import get_api_or_jwt_user, is_user_disabled
from core.config import (
    config,
    default_reasoning_effort,
    logger,
    reasoning_efforts,
    redact_secrets,
    safe_filename,
    strip_upload_prefix,
)
from core.db import (
    add_message,
    delete_turn,
    find_replace_target,
    get_compaction,
    get_conversation,
    get_desktop_snapshot_keys,
    get_history_rows,
    get_snapshot_keys,
    get_subagent_trace,
    list_compactions,
    prepare_retry,
    retitle_if_derived,
    set_conversations_archived,
    set_title_if_empty,
    touch_conversation,
    update_conversation_desktop_snapshot,
    update_conversation_snapshot,
)
from features import mcp_connectors as mcp_mod, memory as memory_mod, skills as skills_mod
from javis import javis as javis_mod
from routers.common import (
    _is_own_oss_url,
    _notify,
    _owned_conversation,
    _owns,
    _server_history,
    _token_usage_json,
)
from routers.projects import _project_context
from sandbox import docker_sandbox, e2b_persist, workspace_saves
from sandbox.sandbox_manager import (
    _cloud_enabled,
    adopt_cloud_workspace,
    delete_snapshot_object,
    merge_unsaved_manifest,
    rotate_snapshot_keys,
    upload_thumb_name,
    upload_thumb_url,
)

router = APIRouter()


# ── Main Chat Endpoint ────────────────────────────────────────────────────


class Question(BaseModel):
    user_question: str
    model_name: str = config.model_name
    history: Optional[List] = None
    stream: bool = False
    file_name: Optional[List[str]] = None
    # Preview URLs returned by /upload for image uploads ({prefixed_name: url}).
    # Cosmetic (attachment chips / share pages) — values are validated against
    # our own OSS bucket before they reach the DB, and are NEVER fetched
    # server-side (the browser loads them directly).
    file_urls: Optional[Dict[str, str]] = None
    prior_files: Optional[Dict[str, str]] = None
    conversation_id: Optional[str] = None
    # Re-run of a question whose user message is already persisted (the
    # previous attempt failed before an assistant row was written). Skips the
    # user-message insert so the transcript doesn't show the question twice.
    retry: bool = False
    # Reasoning depth for a model with the knob (top-level `reasoning_effort`
    # API param; see /model-info). None → the model's default; ignored for a
    # model without one.
    thinking_effort: Optional[str] = None
    # Skills the user picked for this turn (names). Their SKILL.md rides the
    # question; unknown names are dropped (a retry after a deletion still runs).
    skills: Optional[List[str]] = None
    # Edit-and-resend of the last turn: the question it replaces, exactly as it
    # was sent. That turn (its question and everything after it) is deleted
    # and this one takes its place (db.find_replace_target); 412 when it is no
    # longer the last turn. Only the last turn: the workspace cannot be rolled
    # back past the turns that changed it.
    replace_question: Optional[str] = None
    # The replaced turn's attachments (names as the user sees them) to send
    # again — they are already on the host disk.
    keep_files: Optional[List[str]] = None
    # The web UI holds only the turns on screen (frontend.md "Loading a
    # conversation"): the history and the earlier turns' files come from the
    # database, not from `history` / `prior_files`. Needs a conversation_id.
    server_history: bool = False


def _kept_uploads(target: dict, keep: Optional[List[str]]):
    """The replaced turn's attachments the user kept: ([host-side names],
    {host-side name: chip URL}). Names come from the row (its `uploads`, or for
    a row older than that column an image's thumbnail URL), never from the
    client; a file gone from the disk is dropped."""
    if not keep:
        return [], {}
    try:
        chips = json.loads(target.get("files_url") or "{}")
        stored = json.loads(target.get("uploads") or "[]")
    except (json.JSONDecodeError, TypeError):
        chips, stored = {}, []
    chips = chips if isinstance(chips, dict) else {}
    stored = stored if isinstance(stored, list) else []
    by_name: Dict[str, str] = {}
    for n in [*stored, *(upload_thumb_name(u) for u in chips.values())]:
        safe = safe_filename(n) if isinstance(n, str) else None
        if safe:
            by_name.setdefault(strip_upload_prefix(safe), safe)
    names: List[str] = []
    urls: Dict[str, str] = {}
    for shown in dict.fromkeys(keep):
        host = by_name.get(shown)
        if host and os.path.isfile(os.path.join(config.upload_file_path, host)):
            names.append(host)
            if isinstance(chips.get(shown), str) and chips[shown]:
                urls[host] = chips[shown]
    return names, urls


@router.get("/model-info")
async def model_info(current: tuple = Depends(get_api_or_jwt_user)):
    """What this deployment offers: its models and each one's reasoning
    levels (the composer's model / thinking badges), and where the code
    sandbox runs, which decides some of the workspace panel's wording.
    Endpoints and keys stay server-side.

    `workspace_root` (the host directory holding each conversation's
    workspace) only on the docker backend, which is single-user by contract:
    the user is the machine's owner, and the path lets them open the files in
    their own editor. `workspace_opener` ("finder" / "files" / None): the
    host can show that directory in its file manager (POST /workspace-open).

    `configured`: the model has an endpoint and a key, the same test the
    agent loop's client makes (`get_async_client`); a new install with an
    unfilled .env shows it in the home band instead of "all ready"."""
    local = docker_sandbox.enabled()
    return {
        "default_model": config.model_name,
        "models": [{
            "name": m,
            "reasoning_efforts": list(reasoning_efforts(m)),
            "default_reasoning_effort": default_reasoning_effort(m),
            "configured": bool(config.models_key.get(m) and config.models_api.get(m)),
        } for m in config.models_list],
        "sandbox_backend": config.sandbox_backend,
        "workspace_root": config.workspace_root if local else None,
        "workspace_opener": docker_sandbox.folder_opener() if local else None,
    }


async def _history_from_db(conv_id: str, request: Question, replace_target: Optional[dict]):
    """(history, prior_files) of the turns before this one, rebuilt from the
    database as for an event or scheduled turn (`_server_history`). Read
    before this turn changes the rows: an edited last turn is left out (it is
    deleted below), and so is a retried question already stored (with the
    failed attempt's error rows after it)."""
    rows = await get_history_rows(conv_id)
    if replace_target is not None and replace_target["mode"] == "replace":
        rows = [r for r in rows if r["id"] < replace_target["id"]]
    elif request.retry or replace_target is not None:
        last_user = next((i for i in range(len(rows) - 1, -1, -1) if rows[i]["role"] == "user"), None)
        if (last_user is not None and rows[last_user]["content"] == request.user_question
                and all(r["role"] == "assistant" and r.get("error") for r in rows[last_user + 1:])):
            rows = rows[:last_user]
    return _server_history(rows)


@router.post("/DeepResearchAgent")
async def deep_research_agent(request: Question, current: tuple = Depends(get_api_or_jwt_user)):
    if not request.user_question:
        raise HTTPException(status_code=400, detail="user_question is required")
    if request.history and not isinstance(request.history, list):
        raise HTTPException(status_code=400, detail="history must be a list")
    if request.model_name not in config.models_list:
        raise HTTPException(status_code=400, detail=f"Unsupported model. Available: {config.models_list}")
    try:
        picked_skills = skills_mod.check_invoked(request.skills)
    except skills_mod.SkillError as e:
        raise HTTPException(status_code=400, detail=str(e))
    efforts = reasoning_efforts(request.model_name)
    if request.thinking_effort is not None and efforts and request.thinking_effort not in efforts:
        raise HTTPException(status_code=400, detail=f"Unsupported thinking_effort. Available: {list(efforts)}")
    reasoning_effort = request.thinking_effort if efforts else None

    # Drop any upload names that would traverse outside the upload dir before
    # they reach the system prompt or the agent's disk reads (see prepare()).
    if request.file_name:
        request.file_name = [n for n in (safe_filename(f) for f in request.file_name) if n]

    # Ownership check — the CRUD endpoints enforce this, but without it here
    # any authenticated user could inject messages into (and run the agent
    # against) another user's conversation by supplying its id (IDOR).
    conv_id = request.conversation_id
    conv = None
    if conv_id:
        user_id, _username = current
        conv = await get_conversation(conv_id)
        if not conv:
            raise HTTPException(status_code=404, detail="Conversation not found")
        if not _owns(conv, user_id):
            raise HTTPException(status_code=404, detail="Conversation not found")
        # One turn at a time per conversation — checked before anything is
        # persisted, so a rejected request leaves no stray user row.
        if request.stream and run_registry.is_active(conv_id):
            raise HTTPException(status_code=409, detail="A run is already in progress for this conversation")
        # The previous turn's workspace may still be saving (it runs after
        # that turn's answer). A streaming turn waits inside its run, where
        # the user sees why (_stream_with_persistence); this call has no
        # stream to say so on, so it simply waits here.
        if not request.stream and workspace_saves.is_pending(conv_id):
            await workspace_saves.wait(conv_id, config.snapshot_wait_max)
            conv = await get_conversation(conv_id) or conv

    # Edit-and-resend of the last turn: checked here, before anything is
    # persisted; the old turn is deleted only where the new question is
    # inserted, below.
    replace_target = None
    kept_urls: Dict[str, str] = {}
    if request.replace_question is not None:
        if not conv_id:
            raise HTTPException(status_code=400, detail="replace_question needs a conversation_id")
        replace_target = await find_replace_target(conv_id, request.replace_question, request.user_question)
        if replace_target is None:
            raise HTTPException(status_code=412, detail="The edited question is no longer the conversation's last turn")
        kept, kept_urls = await asyncio.to_thread(_kept_uploads, replace_target, request.keep_files)
        if kept:
            # A new upload of the same name replaces the kept one.
            new_names = {strip_upload_prefix(n) for n in request.file_name or []}
            request.file_name = [n for n in kept if strip_upload_prefix(n) not in new_names] + (request.file_name or [])

    if request.server_history and conv_id:
        request.history, request.prior_files = await _history_from_db(conv_id, request, replace_target)

    # Vision: which of this turn's uploads are REAL images (magic sniff)?
    # The names only inform the system prompt (what the model is about to
    # see); the base64 attachment itself happens in AgentLoop.prepare().
    vision_display = []
    if request.file_name:
        prefixed_images = await asyncio.to_thread(
            detect_vision_uploads, request.file_name, config.upload_file_path)
        vision_display = [strip_upload_prefix(n) for n in prefixed_images]

    # Client-supplied preview URLs are cosmetic and untrusted: keep only
    # entries for this turn's sanitized names that are exactly that name's
    # /upload-thumb URL (or, from a client loaded before thumbnails went
    # private, a URL on our own bucket).
    file_urls: Dict[str, str] = {}
    if request.file_urls and request.file_name:
        allowed = set(request.file_name)
        file_urls = {k: v for k, v in request.file_urls.items()
                     if k in allowed and (v == upload_thumb_url(k) or _is_own_oss_url(v))}
    # A kept attachment's chip URL comes from its stored row, not the client.
    file_urls.update({k: v for k, v in kept_urls.items() if k in (request.file_name or [])})

    # Workspace snapshot state — server-side lookup. When the conversation has
    # a snapshot, it supersedes the client-supplied prior_files: the snapshot
    # is complete (whole tree incl. .git) and restores in O(1) commands.
    # prior_files is still passed down as a fallback for when restore fails,
    # and remains the primary path for pre-snapshot conversations.
    restore_key, workspace_manifest, restore_overlay = await _restore_state(conv)
    project_info, project_bundle = await _project_context(conv)
    memory_ctx = await memory_mod.memory_context(conv)
    skills_ctx = await skills_mod.skills_context(conv, picked_skills)
    mcp_ctx = await mcp_mod.mcp_context(conv)
    # Javis main line (None for every other conversation). Its history is
    # capped the same way as an event turn's: the browser sends the whole
    # conversation, and the main line never ends (javis.cap_history).
    javis_info = await javis_mod.prompt_info(conv) if conv else None
    if javis_info is not None and request.history:
        head = request.history[:1] if request.history[0].get("role") == "system" else []
        request.history = head + javis_mod.cap_history(request.history[len(head):])

    prompt_args = dict(
        file_name=request.file_name,
        has_history=bool(request.history),
        replaced_turn=replace_target is not None,
        vision_files=vision_display,
        # Only a conversation-backed streaming run has an answer endpoint;
        # advertising dra-ask on a non-streaming/connection-bound call would
        # park a question nobody can answer.
        human_ask_available=config.human_ask_enabled and bool(request.stream and conv_id),
        # dra-schedule needs the same: someone who can confirm the card.
        schedule_available=bool(request.stream and conv_id),
        project=project_info,
        memory=memory_mod.prompt_info(memory_ctx),
        skills=skills_mod.prompt_info(skills_ctx),
        mcp=mcp_mod.prompt_info(mcp_ctx),
        turn_records=bool(conv_id and request.history),
        javis=javis_info,
    )
    system_prompt = _system_prompt_for(prompt_args, request.prior_files, restore_key, workspace_manifest)
    turn_context = _turn_context_for(prompt_args, restore_key, workspace_manifest)

    history = request.history or []
    own_system_prompt = not history or history[0].get("role") != 'system'
    if own_system_prompt:
        history.insert(0, {"role": "system", "content": system_prompt})

    # A stopped turn may still be unwinding: its process goes under its own
    # question, before this one is stored.
    if conv_id:
        await turn_checkpoints.settle_conversation(conv_id)

    # Persist user message if conversation_id is provided. `retry` is only a
    # hint (see db.prepare_retry): it drops the failed attempt's error rows and
    # still inserts the question when the failed attempt never persisted it.
    insert_user_row = bool(conv_id)
    if replace_target is not None and replace_target["mode"] == "replace":
        # No try: a turn that could not be deleted must not get a second copy.
        await delete_turn(conv_id, replace_target["id"])
        if replace_target.get("first"):
            try:
                await retitle_if_derived(conv_id, request.replace_question, request.user_question)
            except Exception as e:
                logger.warning(f"Failed to re-title {conv_id}: {e}")
    elif conv_id and (request.retry or replace_target is not None):
        try:
            insert_user_row = await prepare_retry(conv_id, request.user_question)
        except Exception as e:
            logger.warning(f"Failed to prepare retry for {conv_id}: {e}")
            insert_user_row = False
    if insert_user_row:
        try:
            # Attachment names ride in files_url so the frontend can show
            # which files were uploaded with this turn; images carry their
            # validated OSS preview URL as the value (labels only for the
            # rest). Strip the /upload random prefix — chips should show the
            # name the user recognizes.
            user_files = (
                json.dumps({strip_upload_prefix(n): file_urls.get(n, "")
                            for n in request.file_name})
                if request.file_name else "{}"
            )
            await add_message(conv_id, "user", request.user_question, files_url=user_files,
                              skills=json.dumps(picked_skills) if picked_skills else None,
                              uploads=json.dumps(request.file_name) if request.file_name else None)
            await touch_conversation(conv_id)
        except Exception as e:
            logger.warning(f"Failed to persist user message for {conv_id}: {e}")

    if conv_id:
        try:
            # Sidebar title derived here, at the *start* of the turn: the browser
            # used to PATCH it when `complete` arrived, so any turn whose completion
            # never reached it (refresh / closed tab / sleep) stayed "新对话" forever.
            # Outside the block above because a retry skips the message insert but
            # must still be able to title a conversation that lost its first turn.
            await set_title_if_empty(conv_id, request.user_question)
        except Exception as e:
            logger.warning(f"Failed to title conversation {conv_id}: {e}")
        if conv and conv.get("archived"):
            # A turn in an archived conversation brings it back to the list.
            # The insert above already did (touch_conversation); a retry
            # skips that insert, so do it explicitly.
            try:
                await set_conversations_archived([conv_id], False)
            except Exception as e:
                logger.warning(f"Failed to unarchive conversation {conv_id}: {e}")

    snapshot_cb = _snapshot_callback(conv_id) if conv_id else None
    desktop_snapshot_cb = _desktop_snapshot_callback(conv_id) if conv_id else None
    desktop_restore_key = await _desktop_restore_key(conv_id) if conv_id and conv else None

    if request.stream:
        events = _stream_with_persistence(
            user_question=request.user_question, model_name=request.model_name,
            history=history, file_name=request.file_name,
            prior_files=request.prior_files, conversation_id=conv_id,
            restore_snapshot_key=restore_key, restore_overlay=restore_overlay,
            snapshot_cb=snapshot_cb,
            desktop_restore_key=desktop_restore_key,
            desktop_snapshot_cb=desktop_snapshot_cb,
            workspace_refresh=(_workspace_refresher(conv_id, prompt_args, request.prior_files,
                                                    own_system_prompt)
                               if conv_id else None),
            owner=conv.get("user_id") if conv else None,
            include_history=not conv_id,
            project_bundle=project_bundle,
            memory=memory_ctx,
            skills=skills_ctx,
            mcp=mcp_ctx,
            reasoning_effort=reasoning_effort,
            usage_owner=current[0],
            turn_context=turn_context,
            keep_process=bool(conv and conv.get("javis_task_id")),
        )
        if conv_id:
            # Detached run: the turn lives in a background task, this response
            # is just its first subscriber. A disconnect (refresh / sleep /
            # network blip) no longer cancels the agent — the client re-attaches
            # via GET /runs/{id}; stopping is an explicit POST /runs/{id}/cancel.
            # Auth ran many awaits ago: an account disabled since then must not
            # start a run after its runs were cancelled. No await until start_run.
            if is_user_disabled(conv.get("user_id")):
                await events.aclose()
                raise HTTPException(status_code=401, detail="Invalid authentication credentials")
            try:
                run = run_registry.start_run(conv_id, events, owner=conv.get("user_id"))
            except run_registry.RunConflict:
                await events.aclose()
                raise HTTPException(status_code=409, detail="A run is already in progress for this conversation")
            if javis_info or conv.get("javis_task_id"):
                javis_mod.watch_waiting(run, conv["user_id"])
            return StreamingResponse(run.subscribe(0), media_type="text/event-stream")
        return StreamingResponse(events, media_type="text/event-stream")
    else:
        if conv_id:
            _notify(conv.get("user_id"), "conversations", [conv_id])
        result = await non_stream_qa(
            request.user_question, history=history,
            model_name=request.model_name, file_name=request.file_name,
            prior_files=request.prior_files, conversation_id=conv_id,
            restore_snapshot_key=restore_key, restore_overlay=restore_overlay,
            snapshot_cb=snapshot_cb,
            desktop_restore_key=desktop_restore_key,
            desktop_snapshot_cb=desktop_snapshot_cb,
            project_bundle=project_bundle,
            memory=memory_ctx,
            skills=skills_ctx,
            mcp=mcp_ctx,
            reasoning_effort=reasoning_effort,
            usage_owner=current[0],
            turn_context=turn_context,
        )
        # Persist assistant message for non-streaming
        if conv_id:
            try:
                await add_message(
                    conv_id, "assistant", result.get("answer", ""),
                    files_url=json.dumps(result.get("files_url", {})),
                    pics_url=json.dumps(result.get("pics_url", [])),
                    search_count=result.get("search_count"),
                    processing_time=result.get("processing_time"),
                    token_usage=_token_usage_json(result.get("token_usage")),
                    error=None if result.get("ok", True) else (result.get("error") or "Error"),
                )
                await touch_conversation(conv_id)
            except Exception as e:
                logger.warning(f"Failed to persist assistant message for {conv_id}: {e}")
            _notify(conv.get("user_id"), "conversations", [conv_id])
        return result


def _snapshot_restore_state(conv: Optional[dict]):
    """(restore_key, workspace_manifest, overlay) for a conversation's newest
    code snapshot, or (None, None, None) when it has none / OSS is off.

    `overlay` ({path: url}) is set when later turns' workspaces were not saved
    (merge_unsaved_manifest): their files are laid over the restored snapshot,
    and the manifest's `stale` flag makes the prompt say what is older."""
    if not conv:
        return None, None, None
    try:
        snapshot_keys = [k for k in json.loads(conv.get("snapshot_keys") or "[]")
                         if isinstance(k, str)]
    except (json.JSONDecodeError, TypeError):
        snapshot_keys = []
    if not snapshot_keys:
        return None, None, None
    # A key says where its workspace lives: `local/…` is a directory of the
    # docker backend, anything else an OSS object. After a backend switch the
    # other kind is not there to restore.
    if docker_sandbox.is_local_key(snapshot_keys[0]):
        if not docker_sandbox.enabled():
            return None, None, None
    elif e2b_persist.is_key(snapshot_keys[0]):
        # A paused e2b sandbox (javis.md §P3.27): resumable only on e2b with
        # pause / resume on.
        if not e2b_persist.enabled():
            return None, None, None
    elif docker_sandbox.enabled() or not _cloud_enabled():
        return None, None, None
    try:
        manifest = json.loads(conv.get("snapshot_manifest") or "{}") or None
    except json.JSONDecodeError:
        manifest = None
    overlay = None
    if isinstance(manifest, dict) and manifest.get("stale"):
        ov = manifest.get("overlay")
        if isinstance(ov, dict):
            overlay = {p: u for p, u in ov.items() if isinstance(p, str) and isinstance(u, str)} or None
    return snapshot_keys[0], manifest, overlay


async def _restore_state(conv: Optional[dict]):
    """`_snapshot_restore_state`, and with the docker backend the workspace
    as it is on disk NOW rather than the listing the last turn stored: a
    stopped turn stores none, and files put into the directory by hand are
    part of the workspace too. No stored key is needed — a directory with
    files is a workspace (a first turn that was stopped left one). A
    conversation begun on e2b gets its last snapshot unpacked there first."""
    if not conv or not docker_sandbox.enabled():
        return _snapshot_restore_state(conv)
    await adopt_cloud_workspace(conv)
    key, stored, _overlay = _snapshot_restore_state(conv)
    try:
        manifest = await asyncio.to_thread(docker_sandbox.live_manifest, conv.get("id"))
    except Exception as e:
        logger.warning(f"Workspace of {conv.get('id')} not listed: {e}")
        return key, stored, None
    if not manifest:
        return None, None, None
    # As the stored one: a file name can embed a credential.
    manifest = json.loads(redact_secrets(json.dumps(manifest, ensure_ascii=False)))
    return key or docker_sandbox.snapshot_key(conv["id"]), manifest, None


def _system_prompt_for(prompt_args: dict, prior_files, restore_key, workspace_manifest) -> str:
    """The turn's system prompt. Only the workspace section depends on the
    snapshot state — which can change while a turn waits for the previous
    turn's save, so the prompt is rebuilt from these args then."""
    return get_system_prompt(
        **prompt_args,
        prior_files=None if restore_key else prior_files,
        workspace_manifest=workspace_manifest if restore_key else None,
    )


def _turn_context_for(prompt_args: dict, restore_key, workspace_manifest,
                      mcp_blocked: Optional[dict] = None) -> Optional[str]:
    """The Javis main line's per-turn state (prompts.javis_turn_context),
    appended to the turn's message; None for every other conversation."""
    if not prompt_args.get("javis"):
        return None
    return javis_turn_context(prompt_args["javis"], prompt_args.get("memory"),
                              workspace_manifest if restore_key else None, mcp_blocked)


def _workspace_refresher(conv_id: str, prompt_args: dict, prior_files, rebuild_prompt: bool,
                         mcp_blocked: Optional[dict] = None, desktop_attended: bool = True):
    """For _stream_with_persistence: after waiting for the previous turn's
    workspace save, re-read what this turn restores. Returns the new
    restore_key / overlay / desktop key, and the system prompt when this turn
    wrote it (a client-supplied system message is the client's)."""
    async def refresh() -> dict:
        conv = await get_conversation(conv_id)
        key, manifest, overlay = await _restore_state(conv)
        return {
            "restore_snapshot_key": key,
            "restore_overlay": overlay,
            "desktop_restore_key": await _desktop_restore_key(conv_id, desktop_attended) if conv else None,
            "system_prompt": (_system_prompt_for(prompt_args, prior_files, key, manifest)
                              if rebuild_prompt else None),
            "turn_context": _turn_context_for(prompt_args, key, manifest, mcp_blocked),
        }
    return refresh


def _snapshot_callback(conv_id: str):
    async def _on_snapshot(new_key, manifest, overlay=None):
        """Persist rotated snapshot state; with new_key None, record that the
        turn's workspace is not in a snapshot (AgentLoop._mark_workspace_unsaved):
        the newest existing snapshot stays the restore point and `overlay`
        (the turn's files) is merged into its manifest. Nothing is deleted —
        the older snapshot is all that is left of the rest of the workspace.

        The manifest is redacted before storage: it flows into future system
        prompts and the workspace panel, and a filename can embed a credential
        just as file content can.
        """
        # Re-read, don't trust the request-start copy: a cancelled previous
        # run can still have rotated keys since, and rotating a stale list
        # drops an object from the DB without ever GC-ing it.
        current_keys = await get_snapshot_keys(conv_id)
        if new_key is None:
            if not current_keys:
                # No older snapshot to fall back on: the prior_files path
                # (the client's files of every turn) restores the deliverables.
                await update_conversation_snapshot(conv_id, "[]", "{}")
                return
            conv = await get_conversation(conv_id)
            try:
                current = json.loads((conv or {}).get("snapshot_manifest") or "{}")
            except json.JSONDecodeError:
                current = {}
            merged = merge_unsaved_manifest(current if isinstance(current, dict) else {}, overlay or {})
            await update_conversation_snapshot(
                conv_id, json.dumps(current_keys),
                redact_secrets(json.dumps(merged, ensure_ascii=False)))
            return
        keys, dropped = rotate_snapshot_keys(current_keys, new_key)
        manifest_json = redact_secrets(json.dumps(manifest, ensure_ascii=False))
        await update_conversation_snapshot(conv_id, json.dumps(keys), manifest_json)
        for old in dropped:
            await delete_snapshot_object(old)
    return _on_snapshot


# Desktop-snapshot state (cross-turn browser session): restore the newest
# on this turn's first desktop creation; a new one is persisted at turn
# end. The desktop restore key is independent of the code-sandbox one —
# the machines are separate, and a conversation may have only one of them.
def _desktop_snapshot_callback(conv_id: str):
    async def _on_desktop_snapshot(new_key):
        """Persist a new desktop snapshot key: rotate with its own keep count
        and GC the dropped objects. Called only on SUCCESS — a failed
        snapshot keeps the previous state (an old browser session is merely
        "log in again", never a workspace regression)."""
        current_keys = await get_desktop_snapshot_keys(conv_id)
        keys, dropped = rotate_snapshot_keys(
            current_keys, new_key, keep=config.desktop_snapshot_keep)
        await update_conversation_desktop_snapshot(conv_id, json.dumps(keys))
        for old in dropped:
            await delete_snapshot_object(old)
    return _on_desktop_snapshot


async def _desktop_restore_key(conv_id: str, attended: bool = True) -> Optional[str]:
    """The owner's browser profile this run restores and saves back to
    (javis.md §P3.22, §P3.28): `local:<owner>` or, with the bucket,
    `desktop-profiles/<owner>.zip` — one per owner, not per conversation.
    Only for a run the owner started (`attended`): a logged-in browser is a
    credential, and unattended runs get only read-only connectors for the
    same reason. The key also picks the owner's paused desktop
    (desktop_persist)."""
    from desktop import desktop_manager
    if not attended or desktop_manager.desktop_store() == "off":
        return None
    conv = await get_conversation(conv_id)
    return desktop_manager.profile_key((conv or {}).get("user_id"))


async def _stream_with_persistence(
    user_question: str,
    history: List,
    model_name: str = config.model_name,
    file_name: Optional[List[str]] = None,
    prior_files: Optional[Dict[str, str]] = None,
    conversation_id: Optional[str] = None,
    restore_snapshot_key: Optional[str] = None,
    snapshot_cb=None,
    desktop_restore_key: Optional[str] = None,
    desktop_snapshot_cb=None,
    include_history: bool = True,
    project_bundle: Optional[str] = None,
    memory=None,
    skills=None,
    mcp=None,
    reasoning_effort: Optional[str] = None,
    usage_owner: Optional[str] = None,
    restore_overlay: Optional[Dict[str, str]] = None,
    workspace_refresh=None,
    owner: Optional[str] = None,
    turn_context: Optional[str] = None,
    keep_process: bool = False,
):
    """Wrap stream_qa and persist the assistant row for the turn.

    Two ordering rules:
    - The row is written BEFORE `complete` is forwarded. The client re-fetches
      and may send its follow-up the moment it sees `complete`; persisting
      afterwards (behind the multi-MB log write) left a window where the DB had
      no answer yet and the run still counted as active (→ 409).
    - A failed turn is persisted too, flagged with `error` (partial segments,
      files and token spend are real). Persisting it as a plain answer made
      the last intermediate narration look like the reply, and a retry then
      added a second answer row; not persisting it at all lost the error and
      the retry button on refresh. `retry` replaces the flagged row.

    Workspace saves (workspace_saves): the turn snapshots its workspace after
    `complete`/[DONE], in the rest of the stream. From `complete` until the
    stream ends the conversation's save counts as pending; a turn starting
    meanwhile first waits for it here, then re-reads what to restore
    (`workspace_refresh`) — otherwise it would restore the older snapshot.

    `keep_process` (a Javis task's conversation): the process is saved as the
    turn goes, so a turn that is stopped or dies with the backend keeps it
    (turn_checkpoints.py).
    """
    seen_complete = False
    checkpoint = None
    save_token = None
    # Docker backend: every turn of a conversation works in the same
    # directory, so a turn holds it from its start to the end of its cleanup
    # — not only from `complete` on. A stopped run frees the conversation at
    # once (cancel_run) while it still unwinds: its last command may be
    # writing, and its cleanup removes the mirror directories — the next
    # turn's, if that one did not wait here.
    local_ws = bool(conversation_id) and docker_sandbox.enabled()
    try:
        if conversation_id and workspace_saves.is_pending(conversation_id):
            yield _sse_line({"type": "workspace_wait"})
            t0 = time.time()
            done = await workspace_saves.wait(conversation_id, config.snapshot_wait_max)
            logger.info(f"Waited {time.time() - t0:.1f}s for the previous turn's workspace save"
                        f" of {conversation_id}{'' if done else ' (gave up)'}")
            # The turn's own setup (sandbox, restore) emits nothing for a
            # while: end the notice now, not at the first round.
            yield _sse_line({"type": "workspace_wait", "done": True})
            if workspace_refresh is not None:
                fresh = await workspace_refresh()
                restore_snapshot_key = fresh["restore_snapshot_key"]
                restore_overlay = fresh["restore_overlay"]
                desktop_restore_key = fresh["desktop_restore_key"]
                if fresh.get("system_prompt") and history and history[0].get("role") == "system":
                    history[0] = {**history[0], "content": fresh["system_prompt"]}
                if turn_context and fresh.get("turn_context"):
                    turn_context = fresh["turn_context"]
        if local_ws:
            save_token = workspace_saves.begin(conversation_id)
        if keep_process and conversation_id:
            checkpoint = turn_checkpoints.TurnCheckpoint(conversation_id)
        async for event in stream_qa(
            user_question=user_question,
            history=history,
            model_name=model_name,
            file_name=file_name,
            prior_files=prior_files,
            conversation_id=conversation_id,
            restore_snapshot_key=restore_snapshot_key,
            restore_overlay=restore_overlay,
            snapshot_cb=snapshot_cb,
            desktop_restore_key=desktop_restore_key,
            desktop_snapshot_cb=desktop_snapshot_cb,
            include_history=include_history,
            project_bundle=project_bundle,
            memory=memory,
            skills=skills,
            mcp=mcp,
            reasoning_effort=reasoning_effort,
            usage_owner=usage_owner,
            turn_context=turn_context,
            **({"checkpoint": checkpoint} if checkpoint is not None else {}),
        ):
            if event.startswith("data: ") and '"type": "complete"' in event:
                seen_complete = True
                try:
                    payload = json.loads(event[6:].strip())
                except json.JSONDecodeError:
                    payload = None
                if conversation_id:
                    # Before the event goes out: the client may send its
                    # follow-up the moment it sees `complete`.
                    if save_token is None:
                        save_token = workspace_saves.begin(conversation_id)
                    if isinstance(payload, dict):
                        await _persist_assistant(conversation_id, payload)
                    if checkpoint is not None:
                        await checkpoint.discard()
                    if keep_process and conversation_id and isinstance(payload, dict) and payload.get("ok", True) is not False:
                        from javis import javis_tasks
                        await javis_tasks.note_owner_round(conversation_id, payload.get("files_url"))
            yield event
    except asyncio.CancelledError:
        if checkpoint is not None:
            # Stopped by someone → the process becomes a row now. The backend
            # going down → the newest state, for the next boot to settle.
            run = run_registry.get_run(conversation_id)
            if run is not None and run.closed:
                await checkpoint.settle(turn_checkpoints.STOPPED)
            else:
                await checkpoint.tick(force=True)
        raise
    except Exception as e:
        # Failure before `complete` (sandbox creation, workspace init, …):
        # surface it on the stream and keep a flagged row so a refresh still
        # shows the error and the retry button.
        logger.error(f"Stream failed for {conversation_id}: {e}")
        message = f"\n\n⚠️ Error: {e}"
        yield "data: " + json.dumps({"type": "error", "message": message}, ensure_ascii=False) + "\n\n"
        if conversation_id and not seen_complete:
            # With a checkpoint: the same row, with what was done before it.
            if checkpoint is None or not await checkpoint.settle(message.strip()):
                await _persist_assistant(conversation_id, {"ok": False, "error": message})
        yield "data: [DONE]\n\n"
    finally:
        if save_token is not None:
            workspace_saves.end(conversation_id, save_token)
            # The workspace panel serves files outside outputs/ from the
            # snapshot; tell the owner's open tabs it is there now.
            user_events.publish(owner, "workspace", conversation_id=conversation_id)


def _sse_line(payload: dict) -> str:
    return "data: " + json.dumps({**payload, "ts": round(time.time(), 3)}, ensure_ascii=False) + "\n\n"


async def _persist_assistant(conversation_id: str, payload: dict) -> None:
    ok = payload.get("ok", True) is not False
    answer = payload.get("answer", "") or ""
    segments = payload.get("segments") or []
    if ok and not answer:
        return  # nothing to show — same as before
    try:
        await add_message(
            conversation_id, "assistant", answer,
            segments=segments_mod.dumps(segments),
            files_url=json.dumps(payload.get("files_url") or {}),
            pics_url=json.dumps(payload.get("pics_url") or []),
            search_count=payload.get("search_count"),
            processing_time=payload.get("processing_time"),
            token_usage=_token_usage_json(payload.get("token_usage")),
            error=None if ok else (str(payload.get("error") or "").strip() or "Error"),
        )
        await touch_conversation(conversation_id)
    except Exception as e:
        logger.warning(f"Failed to persist assistant message for {conversation_id}: {e}")


# ── Detached runs: re-attach / cancel ──────────────────────────────────────


@router.get("/runs/{conversation_id}")
async def attach_run(conversation_id: str, after: int = Query(0, ge=0),
                     current: tuple = Depends(get_api_or_jwt_user)):
    """Re-attach to a conversation's in-flight (or just-finished) run and
    stream its SSE events from index `after` (count of `data:` events the
    client already processed). 404 when no run is held for it."""
    await _owned_conversation(conversation_id, current)
    run = run_registry.get_run(conversation_id)
    if not run:
        raise HTTPException(status_code=404, detail="No active run")
    return StreamingResponse(run.subscribe(after), media_type="text/event-stream")


@router.get("/events")
async def live_events(current: tuple = Depends(get_api_or_jwt_user)):
    """The caller's live event stream (see user_events): invalidations only —
    `hello` / `resync` (re-read everything), `conversations`, `run`, `inbox`,
    `projects` — never content. One per browser: its tabs share it."""
    user_id, _username = current
    return StreamingResponse(user_events.subscribe(user_id), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@router.post("/runs/{conversation_id}/cancel")
async def cancel_run_endpoint(conversation_id: str, current: tuple = Depends(get_api_or_jwt_user)):
    """Stop a conversation's run. Closing the stream no longer does this."""
    await _owned_conversation(conversation_id, current)
    return {"cancelled": run_registry.cancel_run(conversation_id)}


# ── Desktop takeover (human-in-the-loop) ──────────────────────────────────


def _turn_desktop_context(conversation_id: str):
    """The live DesktopContext of a conversation's in-flight turn, or None.
    The desktop is turn-scoped (created by the first GUI action, killed at
    turn end), so a takeover is only possible mid-run with a live stream."""
    run = run_registry.get_run(conversation_id)
    loop = getattr(run, "agent_loop", None) if run else None
    dctx = getattr(loop, "dctx", None) if loop else None
    if dctx is None or dctx.sbx is None or dctx.stream_url is None:
        return None
    return dctx


@router.post("/conversations/{conversation_id}/desktop/takeover")
async def desktop_takeover_endpoint(conversation_id: str,
                                    current: tuple = Depends(get_api_or_jwt_user)):
    """Hand the mouse to the human (owner only). Waits briefly for an
    in-flight agent action to finish, then holds the desktop's input lock
    server-side until release — the agent keeps thinking but its next GUI
    action blocks. Returns the FULL-CONTROL noVNC URL (same server and
    password as the view-only stream; `view_only` is a client-side flag).
    The URL is a live credential: owner-only, never persisted."""
    await _owned_conversation(conversation_id, current)
    dctx = _turn_desktop_context(conversation_id)
    if dctx is None:
        raise HTTPException(status_code=409, detail="虚拟桌面当前未运行（需先有 GUI 任务启动桌面）")
    if dctx.takeover_active:
        url = dctx.get_control_url()  # idempotent — another tab, same takeover
    else:
        if not await dctx.start_takeover():
            raise HTTPException(status_code=409, detail="Javis 正在执行动作，请稍候再试")
        url = dctx.get_control_url()
    if not url:
        dctx.release_takeover()  # don't park the agent behind a takeover nobody can use
        raise HTTPException(status_code=500, detail="无法生成桌面控制地址")
    # The hold auto-releases after this long (a forgotten takeover must not
    # park the turn forever) — the client shows it.
    return {"url": url, "max_seconds": config.computer_use_takeover_max_seconds}


@router.post("/conversations/{conversation_id}/desktop/release")
async def desktop_release_endpoint(conversation_id: str,
                                   current: tuple = Depends(get_api_or_jwt_user)):
    """Return the mouse to the agent. Safe no-op when no takeover is held
    (the turn's cleanup releases it too, so an un-released takeover can't
    outlive its turn)."""
    await _owned_conversation(conversation_id, current)
    dctx = _turn_desktop_context(conversation_id)
    if dctx is None:
        return {"released": False}
    dctx.release_takeover()
    return {"released": True}


class HandoffAnswer(BaseModel):
    outcome: str = "done"   # done | skipped


def _turn_human_broker(conversation_id: str):
    """The live human broker of a conversation's in-flight run, or None.

    Reads Run.human directly (not run.agent_loop): start_run registers the Run
    before stream_qa builds the AgentLoop, so the endpoint can never race the
    loop attachment. Works for both dra-ask and desktop hand-offs.
    """
    run = run_registry.get_run(conversation_id)
    if run is None or run.closed or run.done:
        return None
    return getattr(run, "human", None)


@router.post("/conversations/{conversation_id}/desktop/handoff")
async def desktop_handoff_endpoint(conversation_id: str, body: HandoffAnswer,
                                   current: tuple = Depends(get_api_or_jwt_user)):
    """Legacy alias for a DESKTOP hand-off (owner only): `done` or `skipped`.

    Kept for pages loaded before the `human_request` event/endpoint existed.
    Kind-scoped: it can never answer a generic `dra-ask` question.
    """
    await _owned_conversation(conversation_id, current)
    if body.outcome not in ("done", "skipped"):
        raise HTTPException(status_code=422, detail="outcome must be done or skipped")
    broker = _turn_human_broker(conversation_id)
    if broker is None:
        return {"ok": False}
    pending = broker.pending
    if not pending or pending["kind"] != "desktop":
        return {"ok": False}
    return {"ok": broker.answer(
        pending["request_id"],
        "answered" if body.outcome == "done" else "skipped")}


class HumanAnswerRequest(BaseModel):
    outcome: str = "answered"   # answered | skipped
    answer: str = ""


@router.post("/conversations/{conversation_id}/human/{request_id}")
async def human_answer_endpoint(conversation_id: str, request_id: str,
                                body: HumanAnswerRequest,
                                current: tuple = Depends(get_api_or_jwt_user)):
    """The user's answer to a pending dra-ask / desktop hand-off (owner only).

    `outcome` is `answered` (with `answer`) or `skipped`. Returns 200 with
    `{"ok": false}` for a stale id / already answered / turn over, so the
    client can clear a dead card without treating it as a transport error.
    """
    await _owned_conversation(conversation_id, current)
    if body.outcome not in ("answered", "skipped"):
        raise HTTPException(status_code=422,
                            detail="outcome must be answered or skipped")
    broker = _turn_human_broker(conversation_id)
    if broker is None:
        return {"ok": False}
    answer = (body.answer or "")[:config.human_ask_answer_max_chars]
    return {"ok": broker.answer(request_id, body.outcome, answer)}


class SteerRequest(BaseModel):
    text: str = ""


@router.post("/conversations/{conversation_id}/steer")
async def steer_endpoint(conversation_id: str, body: SteerRequest,
                         current: tuple = Depends(get_api_or_jwt_user)):
    """A message for the turn that is RUNNING right now (owner only).

    Queued on the run and appended as a user message at the agent's next
    round boundary (`user_steer` SSE event once it is in). `{"ok": false,
    "reason": …}` when there is no run to take it (none, finished, closed,
    unattended, over the cap) — the client then keeps the text for a normal
    message instead of losing it.
    """
    await _owned_conversation(conversation_id, current)
    run = run_registry.get_run(conversation_id)
    if run is None or run.done or run.closed:
        return {"ok": False, "reason": "no_run"}
    sid = run.steer.post(body.text)
    if sid is None:
        return {"ok": False, "reason": "closed" if run.steer.closed else "rejected"}
    return {"ok": True, "id": sid}


# ── Context compaction log ─────────────────────────────────────────────────
#
# What the agent's memory was compressed into. The note text is deliberately
# NOT in the message segments (a 2-3k-token note per compaction would ride
# every conversation load); the segment carries the id and this serves the
# text on demand. Rows outlive the turn — including a cancelled one, which
# persists no message at all — so this is the durable record for tuning and
# for answering "the agent forgot X".


@router.get("/conversations/{conversation_id}/compactions")
async def list_compactions_endpoint(conversation_id: str,
                                    current: tuple = Depends(get_api_or_jwt_user)):
    """Compaction history of a conversation — metadata only, newest first."""
    await _owned_conversation(conversation_id, current)
    return {"compactions": await list_compactions(conversation_id)}


@router.get("/conversations/{conversation_id}/compactions/{compaction_id}")
async def get_compaction_endpoint(conversation_id: str, compaction_id: int,
                                  current: tuple = Depends(get_api_or_jwt_user)):
    """One compaction INCLUDING its note — the exact text the model continued
    from, with the live environment re-read appended."""
    await _owned_conversation(conversation_id, current)
    row = await get_compaction(conversation_id, compaction_id)
    if not row:
        raise HTTPException(status_code=404, detail="Compaction not found")
    return row


# ── Sub-agent trajectories ──────────────────────────────────────────────────
#
# Every step of the sub-agents one tool call started (subagent_trace.py). The
# tool_call segment carries the id; the tool panel fetches the steps on open.


@router.get("/conversations/{conversation_id}/subagent-traces/{trace_id}")
async def get_subagent_trace_endpoint(conversation_id: str, trace_id: str,
                                      current: tuple = Depends(get_api_or_jwt_user)):
    await _owned_conversation(conversation_id, current)
    row = await get_subagent_trace(conversation_id, trace_id)
    if not row:
        raise HTTPException(status_code=404, detail="Trace not found")
    return row
