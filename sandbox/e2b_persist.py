"""
e2b workspaces that stay alive between turns (javis.md §P3.27 — closes E1).

On the e2b backend a conversation keeps ONE code sandbox, paused between
turns, instead of a fresh sandbox per turn restored from an OSS snapshot:

- turn start: `connect` (resume ~1 s, independent of the workspace size),
  then this turn's network rules replace the last turn's — always, even when
  they are empty (a credential must never carry into the next turn);
- turn end: leftover user processes are killed, `/tmp` and the turn's
  read-only mirrors are removed (the prompt's contract, as on docker: files
  carry over, processes and `/tmp` do not), then `pause`;
- sandboxes are created with `lifecycle={"on_timeout": "pause"}`, so a
  backend that dies mid-turn leaves a paused sandbox, never a killed one.

The conversation's snapshot key records the sandbox, like docker's `local/…`
keys: `e2bsbx/<conversation>/<sandbox id>/<api key fingerprint>/<ms>.zip`.
The fingerprint picks which of `config.e2b_api_keys` owns it (a paused
sandbox resumes only under its own team's key); the key itself is never
stored. The timestamp keeps the existing key rotation ordered. Rotating an
`e2bsbx` key out deletes nothing: older keys usually name the same sandbox.
"""

import asyncio
import hashlib
import json
import re
import shlex
import time
from contextlib import asynccontextmanager
from typing import Any, Dict, Optional, Tuple

from core.config import config, logger

PREFIX = "e2bsbx"
_KEY_RE = re.compile(r"^e2bsbx/([^/]+)/([A-Za-z0-9_-]+)/([0-9a-f]{12})/(\d+)\.zip$")

# Turn end, before the pause: what docker gets for free from a new container.
# Every process of the sandbox user but this shell, then /tmp and the turn's
# read-only mirrors ($@: their names). Best effort: a failure must not stop
# the pause.
TURN_END_CLEANUP = r"""
me=$$
for p in $(ps -u "$(id -u)" -o pid= 2>/dev/null); do
  [ "$p" = "$me" ] && continue
  [ "$p" = "$PPID" ] && continue
  kill -9 "$p" 2>/dev/null || true
done
find /tmp -mindepth 1 -maxdepth 1 -user "$(id -u)" -exec rm -rf {} + 2>/dev/null || true
cd /home/user
for d in "$@"; do
  case "$d" in ""|.|..|*/*) continue;; esac
  if [ -e "$d" ]; then chmod -R u+w "$d" 2>/dev/null || true; rm -rf "$d"; fi
done
exit 0
"""


def enabled() -> bool:
    """Pause / resume is the e2b workspace (DRA_E2B_PERSIST=pause, default)."""
    from sandbox import docker_sandbox
    return (not docker_sandbox.enabled()) and config.e2b_persist == "pause" and bool(config.e2b_api_keys)


def fingerprint(api_key: str) -> str:
    return hashlib.sha256(api_key.encode()).hexdigest()[:12]


def make_key(conversation_id: str, sandbox_id: str, api_key: str) -> str:
    return f"{PREFIX}/{conversation_id}/{sandbox_id}/{fingerprint(api_key)}/{int(time.time() * 1000)}.zip"


def parse_key(key) -> Optional[Tuple[str, str, str]]:
    """(conversation id, sandbox id, key fingerprint), or None."""
    m = _KEY_RE.match(key) if isinstance(key, str) else None
    return (m.group(1), m.group(2), m.group(3)) if m else None


def is_key(key) -> bool:
    return isinstance(key, str) and key.startswith(PREFIX + "/")


def api_key_for(fp: str) -> Optional[str]:
    for k in config.e2b_api_keys:
        if fingerprint(k) == fp:
            return k
    return None


def kill(key: str) -> bool:
    """Kill the sandbox a key names (blocking; best effort). For a deleted
    conversation — never for a rotated key (older keys name the same one)."""
    parsed = parse_key(key)
    if not parsed:
        return False
    _conv, sandbox_id, fp = parsed
    api_key = api_key_for(fp)
    if not api_key:
        logger.warning(f"e2b sandbox {sandbox_id}: its API key is no longer configured — not killed")
        return False
    try:
        from e2b_code_interpreter import Sandbox
        Sandbox.kill(sandbox_id, api_key=api_key)
        logger.info(f"🗑️ e2b sandbox {sandbox_id} killed (conversation deleted)")
        return True
    except Exception as e:
        logger.warning(f"e2b sandbox {sandbox_id} not killed: {e}")
        return False


def resume(sandbox_id: str, api_key: str, timeout: int):
    """Connect to (and so resume) a paused sandbox. A sandbox paused while
    its agent was unresponsive refuses a plain resume (409); it is booted
    from disk instead — files kept, processes gone, which is what a turn
    expects anyway. Raises when it cannot be resumed at all (blocking)."""
    from e2b_code_interpreter import Sandbox
    try:
        return Sandbox.connect(sandbox_id, api_key=api_key, timeout=timeout)
    except Exception as e:
        if "409" not in str(e) and "unresponsive" not in str(e).lower():
            raise
        logger.warning(f"e2b sandbox {sandbox_id} needs a reboot to resume: {e}")
        return Sandbox.connect(sandbox_id, api_key=api_key, timeout=timeout, on_resume="reboot")


# ── host-side access to a paused workspace (P2, closes E2) ───────────────
#
# The workspace panel, /workspace-file, /workspace-archive, `dra-task files /
# get` and `dra-notify --file` read a conversation's files from the host. On
# e2b they live in its (usually paused) sandbox: `lease` hands out the
# running turn's own sandbox when there is one, else resumes it, and pauses it
# again `e2b_host_pause_after` seconds after the last holder lets go.
#
# Holders are counted per sandbox, turns included (SharedSandboxContext holds
# from before its resume until its turn-end pause): a turn ending while the
# host reads leaves the pause to the read, and a delayed pause never fires on
# a sandbox a turn has just taken.

_holds: Dict[str, int] = {}
_pausers: Dict[str, "asyncio.Task"] = {}
# conversation → (sandbox id, api key) of the turn running in it now: its key
# reaches the DB only at turn end, and a host write (`dra-task get` into the
# main line) happens mid-turn — the first turn included.
_bound: Dict[str, Tuple[str, str]] = {}


def bind(conversation_id: Optional[str], sandbox_id: str, api_key: str) -> None:
    if conversation_id:
        _bound[conversation_id] = (sandbox_id, api_key)


def unbind(conversation_id: Optional[str], sandbox_id: str) -> None:
    if conversation_id and _bound.get(conversation_id, (None,))[0] == sandbox_id:
        _bound.pop(conversation_id, None)


class NoWorkspace(Exception):
    """The conversation has no paused e2b workspace (or it cannot be reached)."""


def hold(sandbox_id: str) -> None:
    _holds[sandbox_id] = _holds.get(sandbox_id, 0) + 1
    t = _pausers.pop(sandbox_id, None)
    if t is not None:
        t.cancel()


def release(sandbox_id: str) -> int:
    """Drop one holder; returns how many are left."""
    n = max(0, _holds.get(sandbox_id, 0) - 1)
    if n:
        _holds[sandbox_id] = n
    else:
        _holds.pop(sandbox_id, None)
    return n


def holders(sandbox_id: str) -> int:
    return _holds.get(sandbox_id, 0)


def _registered(sandbox_id: str):
    from sandbox.sandbox_manager import _sandbox_registry
    return _sandbox_registry.get(sandbox_id)


async def _pause_later(sandbox_id: str, sbx) -> None:
    await asyncio.sleep(config.e2b_host_pause_after)
    if holders(sandbox_id) or _registered(sandbox_id) is not None:
        return
    try:
        await asyncio.to_thread(sbx.pause)
        logger.info(f"⏸️ Sandbox {sandbox_id} paused after a host read")
    except Exception as e:
        # Its short timeout pauses it anyway (on_timeout: pause).
        logger.info(f"Sandbox {sandbox_id}: pause after a host read failed ({e})")
    finally:
        _pausers.pop(sandbox_id, None)


async def newest_key(conversation_id: str) -> Optional[str]:
    from core import db
    keys = await db.get_snapshot_keys(conversation_id)
    return keys[0] if keys and is_key(keys[0]) else None


async def _where(conversation_id: str) -> Optional[Tuple[str, str]]:
    """(sandbox id, api key) of the conversation's workspace: the running
    turn's, else the newest stored key's."""
    if conversation_id in _bound:
        return _bound[conversation_id]
    parsed = parse_key(await newest_key(conversation_id))
    api_key = api_key_for(parsed[2]) if parsed else None
    return (parsed[1], api_key) if parsed and api_key else None


async def has_workspace(conversation_id: str) -> bool:
    return await _where(conversation_id) is not None


@asynccontextmanager
async def lease(conversation_id: str):
    """The conversation's workspace sandbox, running, for a host read or
    write. Raises NoWorkspace when it has none or it cannot be resumed."""
    where = await _where(conversation_id)
    if not where:
        raise NoWorkspace(conversation_id)
    sid, api_key = where
    others = holders(sid)
    hold(sid)
    sbx = None
    try:
        sbx = _registered(sid)
        if sbx is None and others:
            # A turn is resuming it right now: use its sandbox rather than
            # resume with our short timeout over its long one.
            for _ in range(30):
                await asyncio.sleep(0.5)
                sbx = _registered(sid)
                if sbx is not None:
                    break
        if sbx is None:
            try:
                sbx = await asyncio.to_thread(resume, sid, api_key, config.e2b_host_read_timeout)
            except Exception as e:
                logger.warning(f"Workspace sandbox {sid} of {conversation_id} not resumable for a host read: {e}")
                raise NoWorkspace(conversation_id) from e
        yield sbx
    finally:
        if release(sid) == 0 and sbx is not None and _registered(sid) is None:
            old = _pausers.pop(sid, None)
            if old is not None:
                old.cancel()
            _pausers[sid] = asyncio.get_running_loop().create_task(_pause_later(sid, sbx))


# Run inside the sandbox: is REL a regular file of the workspace, after
# symlinks, outside the read-only mirrors? Prints its real path and size.
_STAT_PY = r"""
import json, os, sys
root = os.path.realpath('/home/user')
rel, excl = sys.argv[1], set(json.loads(sys.argv[2]))
full = os.path.realpath(os.path.join(root, rel))
inside = os.path.commonpath([root, full]) == root and full != root
top = os.path.relpath(full, root).split(os.sep)[0] if inside else ''
if inside and top not in excl and os.path.isfile(full):
    print('STAT:' + json.dumps([full, os.path.getsize(full)]))
"""


def _mirrors() -> list:
    from sandbox import docker_sandbox
    return list(docker_sandbox.mirror_dirs())


def _stat_blocking(sbx, rel: str):
    cmd = (f"python3 -c {shlex.quote(_STAT_PY)} {shlex.quote(rel)} "
           f"{shlex.quote(json.dumps(_mirrors()))}")
    try:
        out = sbx.commands.run(cmd, timeout=30).stdout or ""
    except Exception:
        return None
    for line in out.splitlines():
        if line.startswith("STAT:"):
            real, size = json.loads(line[5:])
            return real, int(size)
    return None


async def stat_file(conversation_id: str, rel: str):
    """(real path in the sandbox, size) of a workspace file, or None."""
    async with lease(conversation_id) as sbx:
        return await asyncio.to_thread(_stat_blocking, sbx, rel)


async def read_file(conversation_id: str, rel: str, max_bytes: int) -> Optional[bytes]:
    """A workspace file's raw bytes (the caller redacts), None when it is not
    a file of the workspace. Raises ValueError when it is over `max_bytes`."""
    async with lease(conversation_id) as sbx:
        st = await asyncio.to_thread(_stat_blocking, sbx, rel)
        if st is None:
            return None
        if st[1] > max_bytes:
            raise ValueError(f"{rel} is {st[1]} bytes (max {max_bytes})")
        data = await asyncio.to_thread(sbx.files.read, st[0], format="bytes")
        return bytes(data)


async def write_file(conversation_id: str, rel: str, data: bytes) -> None:
    async with lease(conversation_id) as sbx:
        await asyncio.to_thread(sbx.files.write, f"/home/user/{rel}", data)


async def export_file(conversation_id: str, rel: str, sink) -> Optional[int]:
    """Stream a workspace file into `sink(chunks)` (run in a thread); its
    result, None when it is not a file of the workspace."""
    async with lease(conversation_id) as sbx:
        st = await asyncio.to_thread(_stat_blocking, sbx, rel)
        if st is None:
            return None
        return await asyncio.to_thread(lambda: sink(sbx.files.read(st[0], format="stream")))


async def write_file_from(conversation_id: str, rel: str, src: str) -> None:
    def _run(sbx):
        with open(src, "rb") as f:
            sbx.files.write(f"/home/user/{rel}", f)
    async with lease(conversation_id) as sbx:
        await asyncio.to_thread(_run, sbx)


async def list_files(conversation_id: str) -> Optional[Dict[str, Any]]:
    """The workspace's listing as it is now (the snapshot manifest's shape,
    no zip), or None when it holds nothing."""
    from sandbox.sandbox_manager import _snapshot_create_script
    async with lease(conversation_id) as sbx:
        try:
            out = (await asyncio.to_thread(
                sbx.commands.run, _snapshot_create_script(_mirrors(), list_only=True),
                timeout=config.snapshot_create_timeout)).stdout or ""
        except Exception as e:
            logger.warning(f"Workspace of {conversation_id} not listed: {e}")
            return None
    for line in out.splitlines():
        if line.startswith("SNAPSHOT_MANIFEST_JSON:"):
            manifest = json.loads(line[len("SNAPSHOT_MANIFEST_JSON:"):])
            return manifest if manifest.get("total_files") else None
    return None


async def archive_zip(conversation_id: str, dst_path: str, max_bytes: int) -> None:
    """The whole workspace as a zip on the host at `dst_path` (unredacted —
    the caller rebuilds it redacted). Raises ValueError when it is too big."""
    from sandbox.sandbox_manager import SNAPSHOT_ZIP_PATH, _snapshot_create_script
    async with lease(conversation_id) as sbx:
        out = (await asyncio.to_thread(
            sbx.commands.run, _snapshot_create_script(_mirrors()),
            timeout=config.snapshot_create_timeout)).stdout or ""
        try:
            if "SNAPSHOT_ERROR:size_limit_exceeded" in out:
                raise ValueError("workspace too large")
            manifest = next((json.loads(line[len("SNAPSHOT_MANIFEST_JSON:"):]) for line in out.splitlines()
                             if line.startswith("SNAPSHOT_MANIFEST_JSON:")), None)
            if not manifest:
                raise NoWorkspace(conversation_id)
            if (manifest.get("zip_size") or 0) > max_bytes:
                raise ValueError("workspace too large")
            data = await asyncio.to_thread(sbx.files.read, SNAPSHOT_ZIP_PATH, format="bytes")
        finally:
            try:
                await asyncio.to_thread(sbx.commands.run, f"rm -f {SNAPSHOT_ZIP_PATH}", timeout=30)
            except Exception:
                pass
    with open(dst_path, "wb") as f:
        f.write(bytes(data))


# ── P3: backups, housekeeping, template migration ─────────────────────────
#
# - Backup: with a private bucket configured, a paused workspace that changed
#   is zipped to OSS at most every `e2b_backup_interval_hours` (a turn's tail,
#   and before an idle kill). One object per conversation
#   (`conversations.workspace_backup_key`), referenced for the snapshot audit.
#   A sandbox that cannot be resumed is restored from it.
# - Housekeeping (`housekeeping_loop`, every `e2b_housekeeping_interval`):
#   kills THIS deployment's sandboxes whose conversation is gone, or which a
#   newer sandbox replaced; and, with a bucket only, backs up then kills
#   workspaces idle for `e2b_idle_kill_days` (never a main line). Without a
#   bucket nothing idle is killed: that would lose the workspace, and a
#   paused sandbox costs no compute.
# - Every sandbox carries metadata {app, deployment, conversation, template}:
#   `deployment` keeps one deployment's audit off another's sandboxes on a
#   shared e2b team; `template` lets `migrate` move an old one.

_deployment: Optional[str] = None


async def load_deployment() -> str:
    """This database's deployment id (made once, kept in javis_state)."""
    global _deployment
    from javis import javis_db
    dep = await javis_db.get_state("e2b_deployment")
    if not dep:
        import secrets
        dep = secrets.token_hex(6)
        await javis_db.set_state("e2b_deployment", dep)
    _deployment = dep
    return dep


def metadata(conversation_id: Optional[str]) -> Dict[str, str]:
    return {"app": "javis", "deployment": _deployment or "unknown",
            "conversation": conversation_id or "", "template": config.e2b_template_version}


def workspace_sig(manifest: Optional[Dict[str, Any]]) -> str:
    files = (manifest or {}).get("files") or {}
    return hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()[:16]


def backup_due(conv: Dict[str, Any], manifest: Optional[Dict[str, Any]]) -> bool:
    from sandbox.sandbox_manager import _cloud_enabled
    if not _cloud_enabled() or not manifest or not manifest.get("total_files"):
        return False
    if conv.get("workspace_backup_sig") == workspace_sig(manifest):
        return False
    at = conv.get("workspace_backup_at")
    if not at:
        return True
    from datetime import datetime, timezone
    try:
        age = (datetime.now(timezone.utc) - datetime.fromisoformat(at)).total_seconds()
    except ValueError:
        return True
    return age >= config.e2b_backup_interval_hours * 3600


async def backup_now(conversation_id: str, sbx, excluded_root_dirs=()) -> bool:
    """Zip the workspace to OSS as the conversation's backup (replacing the
    previous one). True on success."""
    from core import db
    from sandbox.sandbox_manager import delete_snapshot_object, zip_and_upload
    key = f"{config.snapshot_prefix}/{conversation_id}/backup-{int(time.time() * 1000)}.zip"
    manifest = await zip_and_upload(sbx, key, excluded_root_dirs)
    if not manifest:
        return False
    old = await db.set_workspace_backup(conversation_id, key, workspace_sig(manifest))
    if old and old != key:
        await delete_snapshot_object(old)
    logger.info(f"💾 Workspace backup of {conversation_id}: {key}")
    return True


def _forget_pause(sandbox_id: str) -> None:
    t = _pausers.pop(sandbox_id, None)
    if t is not None:
        t.cancel()


def _list_own_blocking(api_key: str, extra: Optional[Dict[str, str]] = None):
    """This deployment's sandboxes (running or paused) under one key; `extra`
    narrows the metadata match (the owners' desktops: {"kind": "desktop"})."""
    from e2b.sandbox.sandbox_api import SandboxQuery, SandboxState
    from e2b_code_interpreter import Sandbox
    q = SandboxQuery(metadata={"app": "javis", "deployment": _deployment or "unknown", **(extra or {})},
                     state=[SandboxState.RUNNING, SandboxState.PAUSED])
    pager = Sandbox.list(api_key=api_key, query=q, limit=100)
    out = []
    while True:
        out.extend(pager.next_items())
        if not pager.has_next:
            return out


async def audit_orphans() -> int:
    """Kill this deployment's sandboxes that no conversation uses: its
    conversation is gone, or a newer sandbox replaced it (an hour's grace,
    and never one a turn or a host read holds). Returns how many."""
    from datetime import datetime, timezone

    from e2b_code_interpreter import Sandbox

    from core import db
    if not _deployment:
        return 0
    killed = 0
    for api_key in config.e2b_api_keys:
        try:
            infos = await asyncio.to_thread(_list_own_blocking, api_key)
        except Exception as e:
            logger.warning(f"e2b orphan audit: listing failed: {e}")
            continue
        for info in infos:
            sid = info.sandbox_id
            conv_id = (info.metadata or {}).get("conversation") or ""
            if (info.metadata or {}).get("kind") == "desktop":
                continue   # an owner's desktop: desktop_persist.audit_orphans
            if holders(sid) or any(v[0] == sid for v in _bound.values()):
                continue
            conv = await db.get_conversation(conv_id) if conv_id else None
            if conv is not None:
                newest = parse_key(await newest_key(conv_id))
                if newest and newest[1] == sid:
                    continue
                started = getattr(info, "started_at", None)
                if started and (datetime.now(timezone.utc) - started).total_seconds() < 3600:
                    continue   # a first turn whose key is not stored yet
            try:
                await asyncio.to_thread(Sandbox.kill, sid, api_key=api_key)
                killed += 1
                logger.info(f"🧹 e2b orphan {sid} killed ({'conversation gone' if conv is None else 'replaced'})")
            except Exception as e:
                logger.warning(f"e2b orphan {sid} not killed: {e}")
    return killed


async def retire_idle() -> int:
    """With a bucket: back up, then kill, workspaces idle for
    `e2b_idle_kill_days` (never a main line, never one in use). The next
    turn finds the sandbox gone and restores the backup. Returns how many."""
    from datetime import datetime, timezone

    from e2b_code_interpreter import Sandbox

    from core import db, run_registry
    from javis import javis
    from sandbox.sandbox_manager import _cloud_enabled
    if not _cloud_enabled():
        return 0
    now = datetime.now(timezone.utc)
    retired = 0
    for conv in await db.e2b_workspace_conversations():
        try:
            idle = (now - datetime.fromisoformat(conv["updated_at"])).total_seconds()
        except (TypeError, ValueError):
            continue
        if idle < config.e2b_idle_kill_days * 86400 or run_registry.is_active(conv["id"]):
            continue
        if await javis.is_mainline_id(conv["id"]):
            continue
        parsed = parse_key(await newest_key(conv["id"]))
        if not parsed or holders(parsed[1]):
            continue
        sid, api_key = parsed[1], api_key_for(parsed[2])
        try:
            manifest = json.loads(conv.get("snapshot_manifest") or "{}")
        except (TypeError, ValueError):
            manifest = {}
        try:
            async with lease(conv["id"]) as sbx:
                if conv.get("workspace_backup_sig") != workspace_sig(manifest) or not conv.get("workspace_backup_key"):
                    if not await backup_now(conv["id"], sbx, _mirrors()):
                        logger.warning(f"Idle workspace {conv['id']}: backup failed — kept")
                        continue
            _forget_pause(sid)
            await asyncio.to_thread(Sandbox.kill, sid, api_key=api_key)
            retired += 1
            logger.info(f"🗄️ Idle workspace {conv['id']} backed up and its sandbox {sid} killed")
        except NoWorkspace:
            continue
        except Exception as e:
            logger.warning(f"Idle workspace {conv['id']} not retired: {e}")
    return retired


async def housekeeping_once() -> None:
    """Workspaces (this module) and the owners' desktops (desktop_persist,
    javis.md §P3.28), each when its persistence is on."""
    from desktop import desktop_persist
    if not (enabled() or desktop_persist.enabled()):
        return
    if _deployment is None:
        await load_deployment()
    n = r = 0
    if enabled():
        n = await audit_orphans()
        r = await retire_idle()
    dn, dr = await desktop_persist.housekeeping_once()
    if n or r or dn or dr:
        logger.info(f"e2b housekeeping: {n} orphan(s) killed, {r} idle workspace(s) retired; "
                    f"{dn} orphan desktop(s) killed, {dr} idle desktop(s) retired")


async def housekeeping_loop() -> None:
    """Started in the app's lifespan; a failure never ends it."""
    await asyncio.sleep(config.e2b_housekeeping_first_delay)
    while True:
        try:
            await housekeeping_once()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error(f"e2b housekeeping failed: {e}")
        await asyncio.sleep(config.e2b_housekeeping_interval)


_UNZIP_PY = r"""
import os, sys, zipfile
z = zipfile.ZipFile(sys.argv[1])
os.chdir('/home/user')
z.extractall('.')
n = 0
for i in z.infolist():
    if i.is_dir():
        continue
    n += 1
    m = (i.external_attr >> 16) & 0o7777
    if m:
        try:
            os.chmod(i.filename, m)
        except OSError:
            pass
os.remove(sys.argv[1])
print('RESTORED:' + str(n))
"""


async def migrate(conversation_id: str) -> str:
    """Move a paused workspace into a sandbox of the current template
    (`e2b_template_version`): zip it in the old sandbox, unpack it in a new
    one, check the file count, point the conversation at the new sandbox and
    kill the old one. Returns the new key. The caller makes sure no turn
    runs in the conversation (scripts/migrate_e2b_workspaces.py)."""
    from core import db
    from core.config import redact_secrets
    from sandbox import sandbox_manager as sm
    where = await _where(conversation_id)
    if not where:
        raise NoWorkspace(conversation_id)
    old_sid, api_key = where
    async with lease(conversation_id) as old:
        out = (await asyncio.to_thread(old.commands.run, sm._snapshot_create_script(_mirrors()),
                                       timeout=config.snapshot_create_timeout)).stdout or ""
        manifest = next((json.loads(line[len("SNAPSHOT_MANIFEST_JSON:"):]) for line in out.splitlines()
                         if line.startswith("SNAPSHOT_MANIFEST_JSON:")), None)
        if not manifest:
            raise RuntimeError(f"workspace of {conversation_id} could not be zipped: {out[-300:]}")
        data = bytes(await asyncio.to_thread(old.files.read, sm.SNAPSHOT_ZIP_PATH, format="bytes"))
        await asyncio.to_thread(old.commands.run, f"rm -f {sm.SNAPSHOT_ZIP_PATH}", timeout=30)
    envs = {"TZ": config.sandbox_timezone, "SSL_CERT_FILE": sm.sandbox_secrets.SYSTEM_CA_BUNDLE,
            "REQUESTS_CA_BUNDLE": sm.sandbox_secrets.SYSTEM_CA_BUNDLE,
            "NODE_EXTRA_CA_CERTS": sm.sandbox_secrets.E2B_PROXY_CA}
    new = await asyncio.to_thread(sm._create_code_sandbox, api_key=api_key, timeout=config.sandbox_timeout,
                                  envs=envs, lifecycle={"on_timeout": "pause"},
                                  metadata=metadata(conversation_id))
    try:
        await asyncio.to_thread(new.files.write, "/tmp/migrate.zip", data)
        res = (await asyncio.to_thread(new.commands.run,
                                       f"python3 -c {shlex.quote(_UNZIP_PY)} /tmp/migrate.zip", timeout=600)).stdout or ""
        restored = next((int(line[9:]) for line in res.splitlines() if line.startswith("RESTORED:")), -1)
        if restored != manifest.get("total_files"):
            raise RuntimeError(f"restored {restored} of {manifest.get('total_files')} files")
        await asyncio.to_thread(new.pause)
    except Exception:
        await asyncio.to_thread(new.kill)
        raise
    new_key = make_key(conversation_id, new.sandbox_id, api_key)
    keys, _dropped = sm.rotate_snapshot_keys(await db.get_snapshot_keys(conversation_id), new_key)
    listing = {k: v for k, v in manifest.items() if k != "zip_size"}
    await db.update_conversation_snapshot(conversation_id, json.dumps(keys),
                                          redact_secrets(json.dumps(listing, ensure_ascii=False)))
    _forget_pause(old_sid)
    from e2b_code_interpreter import Sandbox
    try:
        await asyncio.to_thread(Sandbox.kill, old_sid, api_key=api_key)
    except Exception as e:
        logger.warning(f"Migrated {conversation_id}, but the old sandbox {old_sid} was not killed: {e}")
    logger.info(f"🚚 Workspace of {conversation_id} moved {old_sid} → {new.sandbox_id} "
                f"({manifest.get('total_files')} files, template {config.e2b_template_version})")
    return new_key
