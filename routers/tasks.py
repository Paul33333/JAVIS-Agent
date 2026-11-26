"""
Scheduled tasks (定时任务): CRUD, preview, inbox, manual run, and the
scheduler launch hook `_launch_scheduled_turn`.
"""

import json
import re
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from core import run_registry
from core.auth import get_api_or_jwt_user, is_user_disabled
from core.config import config, logger
from core.db import (
    UnknownUserError,
    add_message,
    count_scheduled_tasks,
    create_conversation,
    create_scheduled_task,
    delete_conversation,
    delete_scheduled_task,
    get_conversation,
    get_project,
    get_scheduled_task,
    inbox_runs,
    latest_task_runs,
    list_mcp_servers,
    list_scheduled_tasks,
    list_task_runs,
    mark_task_runs_read,
    recent_conversation_messages,
    scheduled_task_from_proposal,
    set_conversation_project,
    touch_conversation,
    update_scheduled_task,
)
from features import mcp_connectors as mcp_mod, memory as memory_mod, scheduler as sched_mod, skills as skills_mod
from features.scheduler import (
    RunSkipped,
    ScheduleError,
    TaskScheduler,
    compute_next_run,
    normalize_schedule,
    normalize_task_input,
    resolve_timezone,
    to_iso,
    upcoming_runs,
    utcnow,
)
from routers.common import (
    _local_stamp,
    _notify,
    _notify_conversations,
    _owner_id_of,
    _owns,
)
from routers.projects import (
    _assert_same_owner,
    _owned_project,
    _project_context,
)
from routers.research import (
    _desktop_restore_key,
    _desktop_snapshot_callback,
    _restore_state,
    _snapshot_callback,
    _stream_with_persistence,
    _system_prompt_for,
    _workspace_refresher,
)

router = APIRouter()


# ============================================================================
# Scheduled Tasks (定时任务)
# ============================================================================
#
# CRUD + run-now + inbox. The firing itself lives in scheduler.py; the one
# piece it cannot own is turning a task into a turn, which needs the
# persistence wrapper (`routers.research._stream_with_persistence`) — so it is
# injected as `_launch_scheduled_turn`.


def _server_history(rows: List[dict], max_chars: Optional[int] = None):
    """(history, prior_files) for a `continue` run, rebuilt from the DB the
    way the browser's buildHistory does: user rows + successful assistant
    answers (failed turns name files the next turn won't have), and the
    cumulative deliverables as the no-snapshot restore fallback.

    `max_chars` drops the OLDEST messages until the rest fit: history sits in
    the turn's head, which compaction never folds."""
    history: List[dict] = []
    prior_files: Dict[str, str] = {}
    for r in rows:
        if r["role"] == "user":
            history.append({"role": "user", "content": r["content"] or ""})
        elif r["role"] == "assistant" and not r.get("error"):
            if r["content"]:
                history.append({"role": "assistant", "content": r["content"]})
            try:
                files = json.loads(r.get("files_url") or "{}")
            except (json.JSONDecodeError, TypeError):
                files = {}
            if isinstance(files, dict):
                prior_files.update({k: v for k, v in files.items()
                                    if isinstance(k, str) and isinstance(v, str) and v})
    if max_chars is not None:
        total = sum(len(h["content"]) for h in history)
        while history and total > max_chars:
            total -= len(history.pop(0)["content"])
    return history, prior_files or None


async def _launch_scheduled_turn(task: dict, trigger: str):
    """Turn a scheduled task into an ordinary detached run. Returns
    (conversation_id, Run); raises scheduler.RunSkipped when the target
    conversation is busy.

    Differences from a browser turn, all deliberate: history is rebuilt
    server-side (`continue` mode only), the human broker is unavailable (no
    one is there to answer a dra-ask), and the system prompt carries the
    unattended-run contract."""
    user_id = task.get("user_id")
    tz_name = task.get("timezone") or config.scheduled_default_timezone
    mode = task.get("conversation_mode") or "new"
    if mode == "javis":
        from javis import javis
        return await javis.enqueue_scheduled(task, trigger)
    conv = None
    if mode == "continue" and task.get("conversation_id"):
        conv = await get_conversation(task["conversation_id"])
    created = conv is None
    if created:
        title = task["name"] if mode == "continue" else f"{task['name']} · {_local_stamp(tz_name)}"
        project_id = None
        if task.get("project_id"):
            # Validated on save; re-checked because this files a conversation.
            project = await get_project(task["project_id"])
            if project and project.get("user_id") == user_id:
                project_id = project["id"]
        conv = await create_conversation(title=title[:120], user_id=user_id,
                                         scheduled_task_id=task["id"], project_id=project_id)
    conv_id = conv["id"]
    if run_registry.is_active(conv_id):
        raise RunSkipped("任务对话中已有正在进行的运行，本次已跳过")
    try:
        run = await _start_scheduled_run(task, conv, mode, tz_name)
    except BaseException:
        # A conversation made for this fire would otherwise be left in the
        # sidebar empty (or holding a question nobody is answering).
        if created:
            try:
                await delete_conversation(conv_id)
            except Exception as e:
                logger.warning(f"Failed to clean up conversation {conv_id}: {e}")
        raise
    if created and mode == "continue":
        await update_scheduled_task(task["id"], touch=False, conversation_id=conv_id)
    return conv_id, run


async def _start_scheduled_run(task: dict, conv: dict, mode: str, tz_name: str):
    conv_id = conv["id"]

    history: List[dict] = []
    prior_files = None
    if mode == "continue":
        rows = await recent_conversation_messages(conv_id, config.scheduled_history_max_messages)
        history, prior_files = _server_history(rows, config.scheduled_history_max_chars)
    restore_key, workspace_manifest, restore_overlay = await _restore_state(conv)
    project_info, project_bundle = await _project_context(conv)
    # Scheduled runs read AND write memory (a dossier the next fire continues
    # from); their writes are tagged with the task so the user can tell.
    memory_ctx = await memory_mod.memory_context(conv, actor="scheduled", actor_ref=task["id"])
    # The task's pinned skills are picked on every fire (their SKILL.md rides
    # the prompt); a pinned skill deleted since is simply dropped.
    skills_ctx = await skills_mod.skills_context(conv, task.get("skills") or [])
    # Unattended, so only the connectors this task selected: the others get no
    # proxy rule, and nothing in this sandbox can use their credentials.
    mcp_ctx = await mcp_mod.mcp_context(conv, only=task.get("connectors") or [])
    prompt_args = dict(
        file_name=None,
        has_history=bool(history),
        vision_files=[],
        human_ask_available=False,
        scheduled_task={
            "name": task["name"],
            "fired_at": f"{_local_stamp(tz_name, '%Y-%m-%d %H:%M')} ({tz_name})",
            "continuing": bool(history),
        },
        project=project_info,
        memory=memory_mod.prompt_info(memory_ctx),
        skills=skills_mod.prompt_info(skills_ctx),
        mcp=mcp_mod.prompt_info(mcp_ctx),
        turn_records=bool(history),
    )
    system_prompt = _system_prompt_for(prompt_args, prior_files, restore_key, workspace_manifest)
    history.insert(0, {"role": "system", "content": system_prompt})
    desktop_restore_key = await _desktop_restore_key(conv_id, attended=False)

    # Last await before the run starts: anything that can fail runs first,
    # so a failed launch never leaves an unanswered question behind.
    picked = skills_ctx.invoked if skills_ctx else []
    await add_message(conv_id, "user", task["prompt"], source="scheduled",
                      skills=json.dumps(picked) if picked else None)
    await touch_conversation(conv_id)

    events = _stream_with_persistence(
        user_question=task["prompt"], model_name=config.model_name,
        history=history, file_name=None, prior_files=prior_files,
        conversation_id=conv_id, restore_snapshot_key=restore_key,
        restore_overlay=restore_overlay,
        # A fire landing while the previous turn's workspace still saves
        # waits for it inside the run, then restores what it saved.
        workspace_refresh=_workspace_refresher(conv_id, prompt_args, prior_files, True,
                                               desktop_attended=False),
        owner=conv.get("user_id"),
        snapshot_cb=_snapshot_callback(conv_id),
        desktop_restore_key=desktop_restore_key,
        desktop_snapshot_cb=_desktop_snapshot_callback(conv_id),
        include_history=False,
        project_bundle=project_bundle,
        memory=memory_ctx,
        skills=skills_ctx,
        mcp=mcp_ctx,
    )
    # The due-query already skips disabled accounts; this covers one disabled
    # during the launch, whose runs were cancelled before this one existed.
    if is_user_disabled(conv.get("user_id")):
        await events.aclose()
        raise RunSkipped("账号已被停用，本次已跳过")
    try:
        return run_registry.start_run(conv_id, events, human_available=False,
                                      owner=conv.get("user_id"))
    except run_registry.RunConflict:
        await events.aclose()
        raise RunSkipped("任务对话中已有正在进行的运行，本次已跳过")


def _get_scheduler() -> TaskScheduler:
    s = sched_mod.get_scheduler()
    if s is None:
        raise HTTPException(status_code=503, detail="调度器未就绪")
    return s


def _schedule_400(e: Exception):
    return HTTPException(status_code=400, detail=str(e))


async def _owned_task(task_id: str, current: tuple) -> dict:
    user_id, _username = current
    task = await get_scheduled_task(task_id)
    if not task or not _owns(task, user_id):
        raise HTTPException(status_code=404, detail="Task not found")
    return task


def _task_view(task: dict, latest: Optional[dict] = None) -> dict:
    """A task as the client sees it: plus live state the DB doesn't hold."""
    s = sched_mod.get_scheduler()
    active = s.active_run(task["id"]) if s else None
    return {**task, "running": active is not None, "active_run": active, "last_run": latest}


class ScheduledTaskCreate(BaseModel):
    name: str
    prompt: str
    schedule: Dict[str, Any]
    timezone: Optional[str] = None
    conversation_mode: str = "new"
    enabled: bool = True
    project_id: Optional[str] = None
    # Skills every fire picks (names), like the composer's / picker.
    skills: Optional[List[str]] = None
    # Connector ids this task may use; none by default.
    connectors: Optional[List[str]] = None
    # Set when saved from the agent's 定时任务草稿 card (dra-schedule).
    origin_conversation_id: Optional[str] = None
    origin_proposal_id: Optional[str] = None


class ScheduledTaskUpdate(BaseModel):
    name: Optional[str] = None
    prompt: Optional[str] = None
    schedule: Optional[Dict[str, Any]] = None
    timezone: Optional[str] = None
    conversation_mode: Optional[str] = None
    enabled: Optional[bool] = None
    # Explicit null moves the task out of its project (model_fields_set).
    project_id: Optional[str] = None
    skills: Optional[List[str]] = None
    connectors: Optional[List[str]] = None


def _task_skills(names) -> List[str]:
    try:
        return skills_mod.check_invoked(names)
    except skills_mod.SkillError as e:
        raise HTTPException(status_code=400, detail=str(e))


async def _task_connectors(ids: Optional[List[str]], owner: Optional[str]) -> List[str]:
    """Only the owner's own connectors, in a stable order. An id that is gone
    (deleted since the editor opened) or foreign is dropped, not an error."""
    if not ids or not owner:
        return []
    own = {r["id"] for r in await list_mcp_servers(owner)}
    return sorted(own.intersection(ids))


class SchedulePreviewRequest(BaseModel):
    schedule: Dict[str, Any]
    timezone: Optional[str] = None
    count: int = 3


class InboxReadRequest(BaseModel):
    run_ids: Optional[List[int]] = None
    conversation_id: Optional[str] = None
    task_id: Optional[str] = None
    all: bool = False


async def _task_project_id(project_id: Optional[str], current: tuple, owner: Optional[str]) -> Optional[str]:
    """Validate a task's project: the caller's, and the task owner's own."""
    if not project_id:
        return None
    project = await _owned_project(project_id, current)
    _assert_same_owner(project, owner)
    return project["id"]


_PROPOSAL_ID_RE = re.compile(r"^[0-9a-f]{32}$")


async def _task_origin(body: "ScheduledTaskCreate", current: tuple, owner):
    """(origin_conversation_id, origin_proposal_id) of a task saved from a
    定时任务草稿 card, or (None, None). The conversation must be the caller's;
    a card creates at most one task (a double click, a second tab)."""
    if not body.origin_proposal_id and not body.origin_conversation_id:
        return None, None
    if not (body.origin_proposal_id and body.origin_conversation_id
            and _PROPOSAL_ID_RE.match(body.origin_proposal_id)):
        raise HTTPException(status_code=400, detail="任务来源无效")
    conv = await get_conversation(body.origin_conversation_id)
    if not conv or not _owns(conv, current[0]):
        raise HTTPException(status_code=404, detail="Conversation not found")
    if await scheduled_task_from_proposal(owner, body.origin_proposal_id):
        raise HTTPException(status_code=409, detail="这张草稿已经创建过定时任务")
    return conv["id"], body.origin_proposal_id


@router.get("/scheduled-tasks")
async def list_scheduled_tasks_endpoint(current: tuple = Depends(get_api_or_jwt_user),
                                        project_id: Optional[str] = None):
    if project_id:
        await _owned_project(project_id, current)
    tasks = await list_scheduled_tasks(_owner_id_of(current), project_id=project_id)
    latest = await latest_task_runs([t["id"] for t in tasks])
    return {
        "tasks": [_task_view(t, latest.get(t["id"])) for t in tasks],
        "scheduler_enabled": config.scheduler_enabled,
        "default_timezone": config.scheduled_default_timezone,
        "limits": {
            "max_tasks": config.scheduled_max_tasks_per_user,
            "min_interval_hours": config.scheduled_min_interval_hours,
            "max_interval_hours": config.scheduled_max_interval_hours,
            "name_max_chars": config.scheduled_name_max_chars,
            "prompt_max_chars": config.scheduled_prompt_max_chars,
            "max_consecutive_failures": config.scheduled_max_consecutive_failures,
        },
    }


@router.post("/scheduled-tasks")
async def create_scheduled_task_endpoint(body: ScheduledTaskCreate,
                                         current: tuple = Depends(get_api_or_jwt_user)):
    owner = _owner_id_of(current)
    if await count_scheduled_tasks(owner) >= config.scheduled_max_tasks_per_user:
        raise HTTPException(status_code=400,
                            detail=f"最多创建 {config.scheduled_max_tasks_per_user} 个定时任务")
    try:
        fields = normalize_task_input(body.model_dump())
        schedule = normalize_schedule(body.schedule)
        tz_name = resolve_timezone(body.timezone)
        nxt = compute_next_run(schedule, tz_name, utcnow()) if body.enabled else None
    except ScheduleError as e:
        raise _schedule_400(e)
    if body.enabled and nxt is None:
        raise HTTPException(status_code=400, detail="运行时间已过，请选择将来的时间")
    project_id = await _task_project_id(body.project_id, current, owner)
    task_skills = _task_skills(body.skills)
    task_connectors = await _task_connectors(body.connectors, owner)
    origin_conv, origin_proposal = await _task_origin(body, current, owner)
    try:
        task = await create_scheduled_task(
            owner, fields["name"], fields["prompt"], schedule, tz_name,
            fields["conversation_mode"], body.enabled, to_iso(nxt), project_id=project_id,
            skills=task_skills, connectors=task_connectors,
            origin_conversation_id=origin_conv, origin_proposal_id=origin_proposal)
    except UnknownUserError:
        raise HTTPException(status_code=401, detail="User no longer exists")
    _get_scheduler().wake()
    return {"task": _task_view(task)}


@router.post("/scheduled-tasks/preview")
async def preview_schedule_endpoint(body: SchedulePreviewRequest,
                                    current: tuple = Depends(get_api_or_jwt_user)):
    """The next few fire times of a schedule being edited — the editor shows
    them so "每月 31 日" or a timezone surprise is visible before saving."""
    try:
        schedule = normalize_schedule(body.schedule)
        tz_name = resolve_timezone(body.timezone)
        runs = upcoming_runs(schedule, tz_name, utcnow(), max(1, min(body.count, 10)))
    except ScheduleError as e:
        raise _schedule_400(e)
    return {"next_runs": [to_iso(r) for r in runs], "timezone": tz_name}


@router.get("/scheduled-tasks/inbox")
async def scheduled_inbox_endpoint(current: tuple = Depends(get_api_or_jwt_user)):
    """Unread finished runs (notifications) + runs in flight. Polled by the
    app shell; cheap — two indexed queries."""
    return await inbox_runs(_owner_id_of(current))


@router.post("/scheduled-tasks/inbox/read")
async def scheduled_inbox_read_endpoint(body: InboxReadRequest,
                                        current: tuple = Depends(get_api_or_jwt_user)):
    n = await mark_task_runs_read(
        _owner_id_of(current), run_ids=body.run_ids, conversation_id=body.conversation_id,
        task_id=body.task_id, all_runs=body.all)
    if n:
        _notify(_owner_id_of(current), "inbox")
    return {"marked": n}


@router.get("/scheduled-tasks/{task_id}")
async def get_scheduled_task_endpoint(task_id: str, current: tuple = Depends(get_api_or_jwt_user)):
    task = await _owned_task(task_id, current)
    runs = await list_task_runs(task_id, 50)
    upcoming: List[str] = []
    if task["enabled"]:
        try:
            upcoming = [to_iso(r) for r in upcoming_runs(
                task["schedule"], task["timezone"], utcnow(), 3)]
        except ScheduleError:
            upcoming = []
    return {"task": _task_view(task, runs[0] if runs else None), "runs": runs, "upcoming": upcoming}


@router.patch("/scheduled-tasks/{task_id}")
async def update_scheduled_task_endpoint(task_id: str, body: ScheduledTaskUpdate,
                                         current: tuple = Depends(get_api_or_jwt_user)):
    task = await _owned_task(task_id, current)
    patch = {k: v for k, v in body.model_dump(exclude_unset=True).items() if v is not None}
    try:
        fields = normalize_task_input(patch, partial=True)
        schedule = normalize_schedule(patch["schedule"]) if "schedule" in patch else task["schedule"]
        tz_name = resolve_timezone(patch["timezone"]) if "timezone" in patch else task["timezone"]
        enabled = patch.get("enabled", task["enabled"])
        if "schedule" in patch:
            fields["schedule"] = schedule
        if "timezone" in patch:
            fields["timezone"] = tz_name
        if any(k in patch for k in ("schedule", "timezone", "enabled")):
            nxt = compute_next_run(schedule, tz_name, utcnow()) if enabled else None
            if enabled and nxt is None:
                raise ScheduleError("运行时间已过，请选择将来的时间")
            fields["next_run_at"] = to_iso(nxt)
            fields["enabled"] = enabled
            if enabled != task["enabled"]:
                # Re-enabling clears an auto-pause; a manual pause carries no reason.
                fields.update(consecutive_failures=0, disabled_reason=None)
    except ScheduleError as e:
        raise _schedule_400(e)
    if fields.get("conversation_mode") == "continue" and task["conversation_mode"] != "continue":
        fields["conversation_id"] = None  # start a fresh thread, not some old run's
    if "project_id" in body.model_fields_set:
        fields["project_id"] = await _task_project_id(body.project_id, current, task.get("user_id"))
    if body.skills is not None:
        fields["skills"] = _task_skills(body.skills)
    if body.connectors is not None:
        fields["connectors"] = await _task_connectors(body.connectors, task.get("user_id"))
    updated = await update_scheduled_task(task_id, **fields)
    if updated is None:  # deleted concurrently
        raise HTTPException(status_code=404, detail="Task not found")
    # A `continue` task's one conversation follows the task into (or out of)
    # the project; `new`-mode conversations already made stay where they are.
    if ("project_id" in fields and updated["conversation_mode"] == "continue"
            and updated.get("conversation_id")):
        conv = await get_conversation(updated["conversation_id"])
        if conv and conv.get("project_id") != fields["project_id"]:
            await set_conversation_project(conv["id"], fields["project_id"])
            _notify_conversations([conv])
    _get_scheduler().wake()
    latest = (await latest_task_runs([task_id])).get(task_id)
    return {"task": _task_view(updated, latest)}


@router.delete("/scheduled-tasks/{task_id}")
async def delete_scheduled_task_endpoint(task_id: str, current: tuple = Depends(get_api_or_jwt_user)):
    """Delete the task + its run records. Conversations it produced stay
    (they are the user's results); a run in flight finishes as a normal turn."""
    task = await _owned_task(task_id, current)
    await delete_scheduled_task(task_id)
    # Its conversations lose their clock icon; its runs leave the inbox.
    _notify(task.get("user_id"), "conversations")
    _notify(task.get("user_id"), "inbox")
    return {"ok": True}


@router.post("/scheduled-tasks/{task_id}/run")
async def run_scheduled_task_endpoint(task_id: str, current: tuple = Depends(get_api_or_jwt_user)):
    """立即运行 — fire the task now, outside its schedule (next_run_at is
    left alone). 409 when it is already running."""
    task = await _owned_task(task_id, current)
    try:
        result = await _get_scheduler().run_now(task)
    except RunSkipped as e:
        raise HTTPException(status_code=409, detail=str(e))
    except RuntimeError as e:
        raise HTTPException(status_code=502, detail=str(e))
    return result
