"""
The owner's desktop stays alive between runs (javis.md §P3.28 — closes E4).

One e2b desktop per owner, paused between the runs the owner started
(typed turns, full-access tasks — the attended rule of §P3.22). Pausing keeps
the browser as it was: every tab, session cookies included, which the
profile zip never could (it must close the browser first). Measured: pause
~0.4 s, resume ~0.5 s with Chrome open (javis.md E4, experiment).

- The record: `javis_state["desktop:<owner>"]` = {sid, fp, backup_at, used_at}.
  `fp` picks which of `config.e2b_api_keys` owns it (a paused sandbox resumes
  only under its own key); the key itself is never stored.
- One run at a time holds an owner's desktop (`claim`, in-process). A second
  attended run meanwhile gets a fresh desktop restored from the profile that
  saves nothing back (decision 1).
- A resumed desktop first loses any stream a crash left running: the old VNC
  password would otherwise still open it (seen in the experiment).
- Turn end (`park`): `~/outputs` removed (already handed to this turn's
  workspace; the next run may be another conversation's), then pause. Tabs
  stay (decision 2).
- The profile in its store (`local:<owner>` / `desktop-profiles/<owner>.zip`)
  is the fallback: restored into a new desktop when the paused one is gone,
  refreshed by a live copy at most every `desktop_backup_interval_hours`.
- Housekeeping: `kind=desktop` sandboxes of this deployment that are not
  their owner's recorded one are killed; an owner's desktop idle for
  `e2b_idle_kill_days` gets a clean backup (browser closed) and is killed.
"""

import asyncio
import json
from datetime import datetime, timezone
from typing import Any, Dict, Optional, Tuple

from core.config import config, logger

STATE_PREFIX = "desktop:"
KIND = "desktop"

# A stream a crash left running (its old password still opens it), and
# noVNC, which a resumed SDK object has no handle on. The [x] brackets keep
# `pkill -f` from matching this command's own shell.
STREAM_RESET = ("pkill -x x11vnc 2>/dev/null; pkill -f '[n]ovnc_proxy' 2>/dev/null; "
                "pkill -f '[w]ebsockify' 2>/dev/null; true")
# Turn end, before the pause: the stream, the outputs already handed to this
# turn's workspace, and whatever a snapshot left — a job still zipping, the
# zip, its parts (they hold the profile). Only the bracketed pattern spells
# the job's name here, or pkill would match this command's own shell.
PARK_CLEANUP = (STREAM_RESET + "; pkill -9 -f '[d]esktop_snapshot_job' 2>/dev/null; "
                "rm -rf /home/user/outputs /tmp/desktop_snapshot* /tmp/desktop_restore.zip 2>/dev/null; true")

# A desktop younger than this is never an orphan (its record may not be
# written yet).
ORPHAN_GRACE = 3600

# owner -> the DesktopContext using the owner's desktop now
_claims: Dict[str, Any] = {}


class Unavailable(Exception):
    """The recorded desktop could not be reached for now (kept for later)."""


def enabled() -> bool:
    return config.desktop_persist == "pause" and bool(config.e2b_api_keys)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


# ── claims ───────────────────────────────────────────────────────────────

def claim(owner: str, holder: Any) -> bool:
    cur = _claims.get(owner)
    if cur is not None and cur is not holder:
        return False
    _claims[owner] = holder
    return True


def release(owner: Optional[str], holder: Any) -> None:
    if owner and _claims.get(owner) is holder:
        del _claims[owner]


def claimed_sandboxes() -> set:
    return {getattr(h, "sandbox_id", None) for h in _claims.values()} - {None}


# ── the record ───────────────────────────────────────────────────────────

async def get_record(owner: str) -> Optional[Dict[str, Any]]:
    from javis import javis_db
    raw = await javis_db.get_state(STATE_PREFIX + owner)
    try:
        rec = json.loads(raw) if raw else None
    except ValueError:
        return None
    return rec if isinstance(rec, dict) and rec.get("sid") and rec.get("fp") else None


async def set_record(owner: str, sandbox_id: str, api_key: str) -> None:
    from javis import javis_db
    from sandbox import e2b_persist
    await javis_db.set_state(STATE_PREFIX + owner, json.dumps(
        {"sid": sandbox_id, "fp": e2b_persist.fingerprint(api_key), "backup_at": None, "used_at": _now()}))


async def _update(owner: str, **fields) -> None:
    from javis import javis_db
    rec = await get_record(owner)
    if rec is None:
        return
    rec.update(fields)
    await javis_db.set_state(STATE_PREFIX + owner, json.dumps(rec))


async def clear_record(owner: str) -> None:
    from javis import javis_db
    await javis_db.delete_state(STATE_PREFIX + owner)


def metadata(owner: str) -> Dict[str, str]:
    from sandbox import e2b_persist
    return {"app": "javis", "deployment": e2b_persist._deployment or "unknown", "kind": KIND, "owner": owner}


# ── resume / park ────────────────────────────────────────────────────────

def _lost(e: Exception) -> bool:
    """The sandbox is gone, or refuses a plain resume: a reboot would bring
    it back without its display (Xvfb, XFCE are started by create())."""
    from e2b.exceptions import NotFoundException
    text = str(e).lower()
    return isinstance(e, NotFoundException) or "not found" in text or "409" in text or "unresponsive" in text


def _connect_blocking(sandbox_id: str, api_key: str):
    from e2b_desktop import Sandbox as DesktopSandbox
    from e2b_desktop.main import _VNCServer
    sbx = DesktopSandbox.connect(sandbox_id, api_key=api_key, timeout=config.computer_use_desktop_timeout)
    # connect() does not run create(): set what create() would have.
    sbx._display = ":0"
    sbx._Sandbox__vnc_server = _VNCServer(sbx)
    sbx.commands.run(STREAM_RESET, timeout=30)
    return sbx


def _kill_blocking(sandbox_id: str, api_key: str) -> None:
    from e2b import Sandbox
    try:
        Sandbox.kill(sandbox_id, api_key=api_key)
    except Exception as e:
        logger.info(f"Desktop {sandbox_id} not killed: {e}")


async def resume(owner: str):
    """The owner's paused desktop, resumed; None when there is none (or it
    is gone — the record is then cleared). Raises Unavailable when it exists
    but cannot be reached now."""
    from sandbox import e2b_persist
    rec = await get_record(owner)
    if rec is None:
        return None
    api_key = e2b_persist.api_key_for(rec["fp"])
    if not api_key:
        logger.warning(f"Desktop of {owner}: its e2b key is no longer configured — starting a new one")
        await clear_record(owner)
        return None
    try:
        sbx = await asyncio.to_thread(_connect_blocking, rec["sid"], api_key)
    except Exception as e:
        if not _lost(e):
            raise Unavailable(str(e)) from e
        logger.warning(f"Desktop {rec['sid']} of {owner} is lost ({e}) — starting a new one")
        await asyncio.to_thread(_kill_blocking, rec["sid"], api_key)
        await clear_record(owner)
        return None
    await _update(owner, used_at=_now())
    logger.info(f"▶️ Desktop {rec['sid']} of {owner} resumed")
    return sbx


async def park(owner: str, sbx) -> None:
    """Turn end: stream, outputs and snapshot zips gone, then pause. A failed
    pause is left to the sandbox's own timeout (on_timeout: pause)."""
    try:
        await asyncio.to_thread(sbx.commands.run, PARK_CLEANUP, timeout=30)
    except Exception as e:
        logger.warning(f"Desktop turn-end cleanup failed: {e}")
    try:
        await asyncio.to_thread(sbx.pause)
        await _update(owner, used_at=_now())
        logger.info(f"⏸️ Desktop {sbx.sandbox_id} of {owner} paused")
    except Exception as e:
        logger.warning(f"Desktop {getattr(sbx, 'sandbox_id', '?')} pause failed ({e}) — its timeout pauses it")


# ── backups ──────────────────────────────────────────────────────────────

async def backup_due(owner: str) -> bool:
    rec = await get_record(owner)
    if rec is None:
        return False
    if _age(rec.get("backup_at")) < config.desktop_backup_interval_hours * 3600:
        return False
    # A copy that just failed is not tried again by every turn.
    return _age(rec.get("backup_tried_at")) >= config.desktop_backup_retry_hours * 3600


def _age(stamp: Optional[str]) -> float:
    """Seconds since `stamp`; infinite when there is none."""
    try:
        return (datetime.now(timezone.utc) - datetime.fromisoformat(stamp)).total_seconds() if stamp else float("inf")
    except ValueError:
        return float("inf")


async def mark_backup(owner: str) -> None:
    await _update(owner, backup_at=_now(), backup_tried_at=None)


async def mark_backup_failed(owner: str) -> None:
    await _update(owner, backup_tried_at=_now())


# ── housekeeping ─────────────────────────────────────────────────────────

async def audit_orphans() -> int:
    """Kill this deployment's desktops that are not their owner's recorded
    one (an hour's grace; never one in use). Returns how many."""
    from sandbox import e2b_persist
    if not e2b_persist._deployment:
        return 0
    killed = 0
    busy = claimed_sandboxes()
    for api_key in config.e2b_api_keys:
        try:
            infos = await asyncio.to_thread(e2b_persist._list_own_blocking, api_key, {"kind": KIND})
        except Exception as e:
            logger.warning(f"Desktop orphan audit: listing failed: {e}")
            continue
        for info in infos:
            sid = info.sandbox_id
            owner = (info.metadata or {}).get("owner") or ""
            if sid in busy:
                continue
            rec = await get_record(owner) if owner else None
            if rec and rec.get("sid") == sid:
                continue
            started = getattr(info, "started_at", None)
            if started and (datetime.now(timezone.utc) - started).total_seconds() < ORPHAN_GRACE:
                continue
            await asyncio.to_thread(_kill_blocking, sid, api_key)
            killed += 1
            logger.info(f"🧹 Desktop orphan {sid} killed (owner {owner or '?'})")
    return killed


async def retire_idle() -> int:
    """Back up (browser closed) then kill owners' desktops idle for
    `e2b_idle_kill_days`. The next attended run starts a new desktop from
    that backup. Never with the store off. Returns how many."""
    from desktop import desktop_manager
    from javis import javis_db
    if desktop_manager.desktop_store() == "off":
        return 0
    now = datetime.now(timezone.utc)
    retired = 0
    for key, _raw in await javis_db.states_with_prefix(STATE_PREFIX):
        owner = key[len(STATE_PREFIX):]
        rec = await get_record(owner)
        if rec is None or owner in _claims:
            continue
        try:
            idle = (now - datetime.fromisoformat(rec.get("used_at") or "")).total_seconds()
        except ValueError:
            continue
        if idle < config.e2b_idle_kill_days * 86400:
            continue
        pkey = desktop_manager.profile_key(owner)
        if not pkey or not claim(owner, retire_idle):
            continue
        try:
            try:
                sbx = await resume(owner)
            except Unavailable as e:
                logger.warning(f"Idle desktop of {owner} not retired: {e}")
                continue
            if sbx is None:
                continue
            ctx = desktop_manager.DesktopContext()
            ctx.sbx, ctx.sandbox_id = sbx, sbx.sandbox_id
            if not await ctx.snapshot_desktop(pkey):
                logger.warning(f"Idle desktop of {owner}: backup failed — kept")
                await park(owner, sbx)
                continue
            await asyncio.to_thread(sbx.kill)
            await clear_record(owner)
            retired += 1
            logger.info(f"🗄️ Idle desktop of {owner} backed up and killed")
        finally:
            release(owner, retire_idle)
    return retired


async def housekeeping_once() -> Tuple[int, int]:
    if not enabled():
        return 0, 0
    return await audit_orphans(), await retire_idle()
