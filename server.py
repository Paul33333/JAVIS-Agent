"""
Javis — the FastAPI entry point: lifespan (boot recovery, background loops) and
app assembly only. The endpoints are in routers/, one module per domain; how
the parts fit together is in docs/architecture/.
"""

import asyncio
import os
from contextlib import asynccontextmanager

# Before anything opens the database: the old layout moves into data/ (data_layout.py).
from core import data_layout

_LAYOUT_MOVES = data_layout.migrate()

from fastapi import FastAPI

from agent import turn_checkpoints
from agent.agent_loop import get_async_client
from core import setup_code
from core.auth import load_disabled_users, load_token_floors
from core.config import VERSION, config, logger
from core.db import (
    disabled_user_ids,
    fail_interrupted_task_runs,
    init_db,
    password_change_times,
    remove_pending_snapshot_gc,
    snapshot_audit_state,
)
from desktop import desktop_persist
from features import mcp_relay, scheduler as sched_mod
from features.scheduler import TaskScheduler
from javis import javis
from routers import (
    accounts,
    conversations,
    files,
    javis as javis_router,
    mcp_servers,
    memories,
    projects,
    research,
    shares,
    skills,
    tasks,
    usage,
)
from routers.conversations import _sweep_empty_conversations
from routers.tasks import _launch_scheduled_turn
from sandbox import docker_sandbox, e2b_persist, sandbox_secrets
from sandbox.sandbox_manager import (
    _cloud_enabled,
    _sandbox_registry,
    audit_snapshot_storage,
)

# ============================================================================
# FastAPI Application
# ============================================================================

@asynccontextmanager
async def lifespan(app: FastAPI):
    # Blocking I/O runs in asyncio.to_thread, and a sandbox command holds its
    # thread for the whole run (see config.blocking_io_threads).
    from concurrent.futures import ThreadPoolExecutor
    asyncio.get_running_loop().set_default_executor(
        ThreadPoolExecutor(max_workers=config.blocking_io_threads, thread_name_prefix="io"))
    await init_db()
    load_token_floors(await password_change_times())
    load_disabled_users(await disabled_user_ids())
    for line in _LAYOUT_MOVES:
        logger.warning(f"📦 {line}")
    logger.info("Database initialized")
    try:
        await setup_code.prepare()
    except Exception as e:  # registration then makes it on demand
        logger.error(f"Setup code not prepared: {e}")
    try:
        # Before Javis starts: its "interrupted" events read what is kept here.
        n = await turn_checkpoints.recover()
        if n:
            logger.info(f"Kept the process of {n} turn(s) the restart interrupted")
    except Exception as e:
        logger.error(f"Turn checkpoints not recovered: {e}")
    try:
        n = await _sweep_empty_conversations()
        if n:
            logger.info(f"Removed {n} abandoned empty conversation(s)")
    except Exception as e:
        logger.error(f"Empty-conversation sweep failed: {e}")
    # Self-heal snapshot ACLs + orphans. The buckets may be public-read
    # (the fallback configuration), in which case a snapshot whose private
    # ACL was never set (legacy object, or a GC that failed at delete time)
    # is anonymously downloadable. Runs off the event loop and never blocks
    # boot.
    if _cloud_enabled():
        try:
            state = await snapshot_audit_state()

            async def _audit():
                deleted = await audit_snapshot_storage(state)
                await remove_pending_snapshot_gc(deleted)

            app.state.snapshot_audit = asyncio.get_running_loop().create_task(_audit())
        except Exception as e:
            logger.error(f"Snapshot audit failed to start: {e}")
    # e2b egress secrets: sync them now so the first turn does not pay for
    # it. Off the loop; failure only means env-var keys (logged inside).
    # (Not with the docker backend: its sandboxes are not e2b's.)
    if config.sandbox_secrets and not docker_sandbox.enabled():
        app.state.secret_sync = asyncio.get_running_loop().create_task(
            asyncio.to_thread(sandbox_secrets.ensure_secrets))
    # e2b workspaces that stay alive (javis.md §P3.27): this database's
    # deployment id (sandbox metadata), then housekeeping — orphans of this
    # deployment, and with a bucket the backup + kill of idle workspaces.
    # The owners' paused desktops (§P3.28) use the same id and loop.
    if e2b_persist.enabled() or desktop_persist.enabled():
        try:
            await e2b_persist.load_deployment()
            app.state.e2b_housekeeping = asyncio.get_running_loop().create_task(e2b_persist.housekeeping_loop())
        except Exception as e:
            logger.error(f"e2b workspace housekeeping failed to start: {e}")
    if docker_sandbox.enabled():
        # Containers a killed backend left behind (they would otherwise run
        # until their own timeout), and a missing image said now rather than
        # as the first turn's error.
        def _docker_boot():
            n = docker_sandbox.sweep_stale()
            if n:
                logger.info(f"Removed {n} leftover sandbox container(s)")
            if docker_sandbox.image_available():
                logger.info(f"🐳 Code sandbox: local Docker ({config.docker_image}), "
                            f"workspaces in {config.workspace_root}")
            else:
                logger.error(f"🐳 Docker image {config.docker_image!r} is not available — turns will fail. "
                             f"Start Docker and run `bash scripts/build_docker_sandbox.sh`.")
        app.state.docker_boot = asyncio.get_running_loop().create_task(asyncio.to_thread(_docker_boot))
    # Scheduled tasks. The scheduler object always exists (manual 立即运行
    # needs it); only its loop honours the DRA_SCHEDULER kill switch.
    try:
        n = await fail_interrupted_task_runs()
        if n:
            logger.warning(f"{n} scheduled run(s) were interrupted by the restart")
    except Exception as e:
        logger.error(f"Failed to close interrupted scheduled runs: {e}")
    scheduler = TaskScheduler(_launch_scheduled_turn)
    sched_mod.set_scheduler(scheduler)
    if config.scheduler_enabled:
        scheduler.start()
        logger.info("Task scheduler started")
    # Javis: the event worker, watch runner
    # (docs/architecture/javis.md). JAVIS_WORKER=0 keeps both off.
    try:
        await javis.start()
    except Exception as e:
        logger.error(f"Javis failed to start: {e}")
    yield
    await javis.stop()
    await scheduler.stop()
    sched_mod.set_scheduler(None)


app = FastAPI(
    title="Javis",
    description="An always-on personal agent.",
    version=VERSION,
    lifespan=lifespan,
    # The full endpoint list needs no login to read: off unless DRA_API_DOCS=1.
    openapi_url="/openapi.json" if config.api_docs else None,
)


# Registration order matters only where paths overlap, and every such pair
# lives inside one router (e.g. /conversations/search before
# /conversations/{conversation_id}, /scheduled-tasks/preview before
# /scheduled-tasks/{task_id}) — keep those orders inside the router files.
for _r in (accounts, research, conversations, projects, tasks, files, shares, memories, skills, mcp_servers, usage,
           javis_router, mcp_relay):
    app.include_router(_r.router)


# ============================================================================
# Health Endpoint
# ============================================================================

@app.get("/health")
async def health_check():
    return {
        "status": "healthy",
        "version": VERSION,
        "active_sandboxes": len(_sandbox_registry),
    }


# ============================================================================
# Entry Point
# ============================================================================

if __name__ == "__main__":
    import uvicorn
    for m in config.models_list:
        try:
            get_async_client(m)
        except Exception as e:
            logger.warning(f"Failed to init client for {m}: {e}")
    # Default to loopback: the documented deployment fronts this with Nginx on
    # 127.0.0.1:6333, and binding 0.0.0.0 lets LAN clients bypass it entirely.
    # Set BIND_HOST=0.0.0.0 to expose directly.
    uvicorn.run(
        app,
        host=os.environ.get("BIND_HOST", "127.0.0.1"),
        port=int(os.environ.get("BIND_PORT", "6333")),
        # A graceful shutdown waits for open responses to finish, and the
        # live event stream (GET /events) never finishes: with any tab open
        # the old process kept serving keepalives from a dead backend —
        # tabs never reconnected to the new one, and a restart sat out
        # systemd's TimeoutStopSec. Past this, open streams are cancelled
        # and clients reconnect (a restart loses in-flight runs anyway).
        # Keep it under the unit's TimeoutStopSec (20).
        timeout_graceful_shutdown=10,
    )
