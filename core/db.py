"""
SQLite database module.

Uses aiosqlite for async access. WAL mode enabled for concurrent read/write.
"""

import json
import os
import secrets
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

import aiosqlite

from core import segments as _segments
from core.data_layout import path as _data_path

DB_PATH = _data_path("conversations.db")


class UnknownUserError(Exception):
    """A conversation was created for a user_id that has no users row (e.g. the
    DB was reset while JWT_SECRET survived, so an old token still verifies)."""


@asynccontextmanager
async def _connect():
    """Open a connection with foreign keys ON.

    SQLite's `foreign_keys` pragma is per-connection and defaults to OFF, so
    setting it once in init_db() did nothing for any later connection — every
    `ON DELETE CASCADE` silently never fired and a deleted conversation left all
    of its messages behind. Every connection must go through here.
    """
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("PRAGMA foreign_keys=ON")
        yield db


TITLE_MAX_CHARS = 50


def derive_title(text: str) -> str:
    """Turn a first user message into a sidebar title.

    Whitespace is collapsed before truncation: slicing the raw text kept
    literal newlines, so a question typed across lines landed in the sidebar as
    a multi-line title.
    """
    return " ".join((text or "").split())[:TITLE_MAX_CHARS]


async def init_db():
    """Create tables and enable WAL + foreign keys if not already done."""
    async with _connect() as db:
        await db.execute("PRAGMA journal_mode=WAL")
        for path in (DB_PATH, DB_PATH + "-wal", DB_PATH + "-shm"):
            try:
                os.chmod(path, 0o600)  # conversations and password hashes: this user's alone
            except OSError:
                pass

        await db.executescript("""
            CREATE TABLE IF NOT EXISTS users (
                id TEXT PRIMARY KEY,
                username TEXT NOT NULL UNIQUE,
                password_hash TEXT NOT NULL,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS conversations (
                id TEXT PRIMARY KEY,
                title TEXT NOT NULL DEFAULT '',
                user_id TEXT REFERENCES users(id),
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
                role TEXT NOT NULL CHECK(role IN ('user','assistant','system')),
                content TEXT NOT NULL DEFAULT '',
                segments TEXT NOT NULL DEFAULT '[]',
                files_url TEXT NOT NULL DEFAULT '{}',
                pics_url TEXT NOT NULL DEFAULT '[]',
                search_count INTEGER,
                processing_time REAL,
                created_at TEXT NOT NULL
            );
        """)

        # Migration: add user_id column if it doesn't exist (Phase 2 upgrade)
        try:
            await db.execute("ALTER TABLE conversations ADD COLUMN user_id TEXT REFERENCES users(id)")
        except aiosqlite.OperationalError:
            pass  # Column already exists

        # Migration: add pinned column for sidebar pinning feature
        try:
            await db.execute("ALTER TABLE conversations ADD COLUMN pinned INTEGER NOT NULL DEFAULT 0")
        except aiosqlite.OperationalError:
            pass  # Column already exists

        # Migration: workspace snapshot state for cross-turn inheritance.
        # snapshot_keys: JSON array of OSS object keys, newest first.
        # snapshot_manifest: JSON manifest ({files, git_repos, ...}) of the latest.
        try:
            await db.execute("ALTER TABLE conversations ADD COLUMN snapshot_keys TEXT NOT NULL DEFAULT '[]'")
        except aiosqlite.OperationalError:
            pass  # Column already exists
        try:
            await db.execute("ALTER TABLE conversations ADD COLUMN snapshot_manifest TEXT NOT NULL DEFAULT '{}'")
        except aiosqlite.OperationalError:
            pass  # Column already exists

        # Snapshot objects whose GC (rotation / conversation delete) failed.
        # The startup audit retries exactly these — it may NOT simply delete
        # every unreferenced object: the snapshot bucket can be shared with
        # another deployment (its own DB), whose live snapshots look exactly
        # like our orphans.
        await db.execute(
            "CREATE TABLE IF NOT EXISTS snapshot_gc_pending ("
            "key TEXT PRIMARY KEY, created_at TEXT NOT NULL)"
        )

        # Migration: desktop-sandbox snapshot state (JSON array of OSS keys,
        # newest first) — persists the browser session across turns. No
        # manifest column: the desktop has no workspace panel, keys suffice.
        try:
            await db.execute("ALTER TABLE conversations ADD COLUMN desktop_snapshot_keys TEXT NOT NULL DEFAULT '[]'")
        except aiosqlite.OperationalError:
            pass  # Column already exists
        # The backup of a paused e2b workspace (javis.md §P3.27 P3): one OSS
        # object per conversation, at most daily, kept apart from
        # snapshot_keys (which name the paused sandbox); `sig` is the listing
        # it was taken of, so an unchanged workspace is not backed up again.
        for col in ("workspace_backup_key", "workspace_backup_at", "workspace_backup_sig"):
            try:
                await db.execute(f"ALTER TABLE conversations ADD COLUMN {col} TEXT")
            except aiosqlite.OperationalError:
                pass

        # Migration: per-turn token accounting (JSON:
        # {prompt_tokens, completion_tokens, total_tokens, cached_tokens,
        #  image_tokens}). Nullable — pre-token messages and failed turns
        # stay NULL.
        try:
            await db.execute("ALTER TABLE messages ADD COLUMN token_usage TEXT")
        except aiosqlite.OperationalError:
            pass  # Column already exists

        # Migration: failed turns. A turn that errored is still persisted (so a
        # refresh keeps its partial steps, the error and the retry button), but
        # flagged here — history building skips it and `retry` replaces it.
        try:
            await db.execute("ALTER TABLE messages ADD COLUMN error TEXT")
        except aiosqlite.OperationalError:
            pass  # Column already exists

        # Context compaction log: one row per compression of the agent's
        # context, kept OUT of the message segments on purpose — a note is
        # 2-3k tokens and every conversation load would carry all of them.
        # The row is the durable record of what the agent's memory was
        # replaced with (and of a `trim` fallback, whose `error` says why the
        # summary call failed), readable long after the turn's in-memory
        # message list is gone — including for a CANCELLED turn, which
        # persists no message row at all.
        await db.execute(
            "CREATE TABLE IF NOT EXISTS context_compactions ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT,"
            "conversation_id TEXT REFERENCES conversations(id) ON DELETE CASCADE,"
            "created_at TEXT NOT NULL,"
            "mode TEXT NOT NULL,"
            "rounds INTEGER,"
            "before_tokens INTEGER,"
            "after_tokens INTEGER,"
            "note TEXT NOT NULL DEFAULT '',"
            "error TEXT,"
            "meta TEXT NOT NULL DEFAULT '{}')"
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_compactions_conversation "
            "ON context_compactions(conversation_id, id)"
        )

        # Sub-agent trajectories (subagent_trace.py): every step a sub-agent
        # took, per main-agent tool call. Like compaction notes, kept OUT of
        # the message segments (hundreds of steps per sub-agent) — the
        # tool_call segment carries `traceId` + a summary, and the panel
        # fetches the steps when it opens.
        await db.execute(
            "CREATE TABLE IF NOT EXISTS subagent_traces ("
            "id TEXT PRIMARY KEY,"
            "conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,"
            "tool_index INTEGER,"
            "created_at TEXT NOT NULL,"
            "events TEXT NOT NULL DEFAULT '[]')"
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_subagent_traces_conversation "
            "ON subagent_traces(conversation_id)"
        )

        # Scheduled tasks (定时任务). `schedule` is the normalized JSON spec
        # (scheduler.normalize_schedule); `next_run_at` is UTC ISO and is the
        # only thing the due-query looks at. `conversation_id` is the task's
        # own conversation in `continue` mode — no FK: if the user deletes
        # it, the next fire simply starts a fresh one.
        await db.execute(
            "CREATE TABLE IF NOT EXISTS scheduled_tasks ("
            "id TEXT PRIMARY KEY,"
            "user_id TEXT REFERENCES users(id) ON DELETE CASCADE,"
            "name TEXT NOT NULL,"
            "prompt TEXT NOT NULL,"
            "schedule TEXT NOT NULL,"
            "timezone TEXT NOT NULL,"
            "conversation_mode TEXT NOT NULL DEFAULT 'new',"
            "conversation_id TEXT,"
            "enabled INTEGER NOT NULL DEFAULT 1,"
            "next_run_at TEXT,"
            "last_run_at TEXT,"
            "last_status TEXT,"
            "consecutive_failures INTEGER NOT NULL DEFAULT 0,"
            "disabled_reason TEXT,"
            "created_at TEXT NOT NULL,"
            "updated_at TEXT NOT NULL)"
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_scheduled_tasks_due "
            "ON scheduled_tasks(enabled, next_run_at)"
        )
        # One row per fire (or non-fire: skipped / missed). `read` drives the
        # in-app inbox; only finished runs worth a notification start unread.
        await db.execute(
            "CREATE TABLE IF NOT EXISTS scheduled_task_runs ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT,"
            "task_id TEXT NOT NULL REFERENCES scheduled_tasks(id) ON DELETE CASCADE,"
            "user_id TEXT,"
            "conversation_id TEXT,"
            "trigger TEXT NOT NULL,"
            "status TEXT NOT NULL,"
            "scheduled_for TEXT,"
            "started_at TEXT NOT NULL,"
            "finished_at TEXT,"
            "error TEXT,"
            "answer_preview TEXT,"
            "token_usage TEXT,"
            "processing_time REAL,"
            "read INTEGER NOT NULL DEFAULT 1)"
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_scheduled_runs_task "
            "ON scheduled_task_runs(task_id, id)"
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_scheduled_runs_unread "
            "ON scheduled_task_runs(user_id, read)"
        )
        # Migration: which scheduled task produced a conversation (sidebar
        # clock icon + the chat banner). Nulled when the task is deleted.
        try:
            await db.execute("ALTER TABLE conversations ADD COLUMN scheduled_task_id TEXT")
        except aiosqlite.OperationalError:
            pass  # Column already exists
        # Migration: who sent a user message — NULL (the user typed it) or
        # 'scheduled' (a scheduled task fired it). Display only.
        try:
            await db.execute("ALTER TABLE messages ADD COLUMN source TEXT")
        except aiosqlite.OperationalError:
            pass  # Column already exists

        # Every per-conversation read (open, delete cascade, search join,
        # unread subquery) filtered messages by conversation_id with no index —
        # a full-table scan each time.
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_messages_conversation "
            "ON messages(conversation_id, id)"
        )

        # Migration: unread results. The newest message id the user has had
        # on screen; an assistant row past it finished while they were away.
        # Backfilled to the current max on creation so the deploy itself does
        # not light up every conversation.
        try:
            await db.execute("ALTER TABLE conversations ADD COLUMN seen_message_id INTEGER")
            await db.execute(
                "UPDATE conversations SET seen_message_id = "
                "(SELECT MAX(m.id) FROM messages m WHERE m.conversation_id = conversations.id)"
            )
        except aiosqlite.OperationalError:
            pass  # Column already exists

        # Share links. Each public share page is recorded so its owner can
        # list and revoke it; the token is random (the file used to be named
        # after a millisecond timestamp — guessable on a public-read bucket).
        # conversation_id is NULL for the legacy client-rendered /share.
        await db.execute(
            "CREATE TABLE IF NOT EXISTS shares ("
            " token TEXT PRIMARY KEY,"
            " user_id TEXT REFERENCES users(id) ON DELETE CASCADE,"
            " conversation_id TEXT REFERENCES conversations(id) ON DELETE CASCADE,"
            " scope TEXT NOT NULL,"
            " turn INTEGER,"
            " title TEXT NOT NULL DEFAULT '',"
            " url TEXT NOT NULL,"
            " storage TEXT NOT NULL,"
            " created_at TEXT NOT NULL,"
            " updated_at TEXT NOT NULL)"
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_shares_conversation ON shares(conversation_id)"
        )
        # Migration: a share is a read-only page in the app. `snapshot` is the
        # JSON message list the public endpoint serves (routers/shares.py builds
        # it from a field whitelist); NULL for a page published as an HTML file.
        for column in ("snapshot TEXT", "include_process INTEGER NOT NULL DEFAULT 0"):
            try:
                await db.execute(f"ALTER TABLE shares ADD COLUMN {column}")
            except aiosqlite.OperationalError:
                pass  # Column already exists

        # Projects: a group of conversations sharing instructions + reference
        # files. `files_version` is bumped on every file change — it keys the
        # cached sandbox bundle. Deleting a project keeps its conversations
        # (`ON DELETE SET NULL` on conversations.project_id).
        await db.execute(
            "CREATE TABLE IF NOT EXISTS projects ("
            " id TEXT PRIMARY KEY,"
            " user_id TEXT REFERENCES users(id) ON DELETE CASCADE,"
            " name TEXT NOT NULL,"
            " instructions TEXT NOT NULL DEFAULT '',"
            " files_version INTEGER NOT NULL DEFAULT 0,"
            " created_at TEXT NOT NULL,"
            " updated_at TEXT NOT NULL)"
        )
        await db.execute(
            "CREATE TABLE IF NOT EXISTS project_files ("
            " id TEXT PRIMARY KEY,"
            " project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,"
            " name TEXT NOT NULL,"
            " stored_name TEXT NOT NULL,"
            " size INTEGER NOT NULL,"
            " created_at TEXT NOT NULL,"
            " UNIQUE(project_id, name))"
        )
        try:
            await db.execute(
                "ALTER TABLE conversations ADD COLUMN project_id TEXT "
                "REFERENCES projects(id) ON DELETE SET NULL")
        except aiosqlite.OperationalError:
            pass  # Column already exists
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_conversations_project ON conversations(project_id)"
        )
        # Migration: where a project file came from when it was added from a
        # conversation's output ("加入项目资料") — lets the project page say
        # "来自《…》" and offer an update when that output has a newer version.
        # NULL for files the user uploaded (and cleared when one replaces it).
        for col in ("source_conversation_id TEXT REFERENCES conversations(id) ON DELETE SET NULL",
                    "source_path TEXT", "source_url TEXT"):
            try:
                await db.execute(f"ALTER TABLE project_files ADD COLUMN {col}")
            except aiosqlite.OperationalError:
                pass  # Column already exists
        # Migration: a scheduled task can belong to a project — the
        # conversations it creates are filed there.
        try:
            await db.execute(
                "ALTER TABLE scheduled_tasks ADD COLUMN project_id TEXT "
                "REFERENCES projects(id) ON DELETE SET NULL")
        except aiosqlite.OperationalError:
            pass  # Column already exists

        # Migration: archive. NULL = in the sidebar list; a timestamp = put
        # away by the user (hidden from the list, still searchable/openable).
        # New activity clears it again (touch_conversation).
        try:
            await db.execute("ALTER TABLE conversations ADD COLUMN archived_at TEXT")
        except aiosqlite.OperationalError:
            pass  # Column already exists

        # Memory (memory.py): Markdown files that outlive a conversation.
        # `scope_key` is '' for the user's own memory and the project id for a
        # project's — a real column because SQLite's UNIQUE treats NULLs as
        # distinct, so (user_id, NULL, name) would not be unique. Project
        # memory dies with its project; user memory with its user.
        for col in ("memory_enabled INTEGER NOT NULL DEFAULT 1",
                    "memory_auto_write INTEGER NOT NULL DEFAULT 1"):
            try:
                await db.execute(f"ALTER TABLE users ADD COLUMN {col}")
            except aiosqlite.OperationalError:
                pass  # Column already exists
        await db.execute(
            "CREATE TABLE IF NOT EXISTS memory_files ("
            " id TEXT PRIMARY KEY,"
            " user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,"
            " project_id TEXT REFERENCES projects(id) ON DELETE CASCADE,"
            " scope_key TEXT NOT NULL,"
            " name TEXT NOT NULL,"
            " content TEXT NOT NULL,"
            " created_at TEXT NOT NULL,"
            " updated_at TEXT NOT NULL,"
            " UNIQUE(user_id, scope_key, name))"
        )
        # One row per write, holding the content AFTER it (history + undo).
        # actor: agent | scheduled | user; actor_ref: the scheduled task id.
        await db.execute(
            "CREATE TABLE IF NOT EXISTS memory_revisions ("
            " id INTEGER PRIMARY KEY AUTOINCREMENT,"
            " file_id TEXT NOT NULL REFERENCES memory_files(id) ON DELETE CASCADE,"
            " content TEXT NOT NULL,"
            " actor TEXT NOT NULL,"
            " actor_ref TEXT,"
            " conversation_id TEXT,"
            " created_at TEXT NOT NULL)"
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_memory_revisions_file ON memory_revisions(file_id, id)"
        )
        # Skills (skills.py): the user's own skills — one row per skill, its
        # files as BLOBs (a skill is a few small files; the whole set is
        # zipped into every turn's sandbox). Built-in skills live on disk;
        # `builtin_skill_prefs` only records a user switching one off/on.
        await db.execute(
            "CREATE TABLE IF NOT EXISTS skills ("
            " id TEXT PRIMARY KEY,"
            " user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,"
            " name TEXT NOT NULL,"
            " description TEXT NOT NULL,"
            " enabled INTEGER NOT NULL DEFAULT 1,"
            " source TEXT NOT NULL,"
            " version INTEGER NOT NULL DEFAULT 1,"
            " size INTEGER NOT NULL DEFAULT 0,"
            " file_count INTEGER NOT NULL DEFAULT 0,"
            " created_at TEXT NOT NULL,"
            " updated_at TEXT NOT NULL,"
            " UNIQUE(user_id, name))"
        )
        await db.execute(
            "CREATE TABLE IF NOT EXISTS skill_files ("
            " skill_id TEXT NOT NULL REFERENCES skills(id) ON DELETE CASCADE,"
            " path TEXT NOT NULL,"
            " content BLOB NOT NULL,"
            " executable INTEGER NOT NULL DEFAULT 0,"
            " PRIMARY KEY(skill_id, path))"
        )
        await db.execute(
            "CREATE TABLE IF NOT EXISTS builtin_skill_prefs ("
            " user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,"
            " name TEXT NOT NULL,"
            " enabled INTEGER NOT NULL,"
            " PRIMARY KEY(user_id, name))"
        )
        # Skills phase 2: a skill may belong to one project (only that project's
        # conversations get it). Deleting the project switches such skills off
        # first (delete_project_endpoint) — SET NULL alone would turn a
        # project-only skill into an everywhere skill.
        try:
            await db.execute(
                "ALTER TABLE skills ADD COLUMN project_id TEXT "
                "REFERENCES projects(id) ON DELETE SET NULL")
        except aiosqlite.OperationalError:
            pass  # Column already exists
        # One row per saved state of a skill (the whole skill as a zip) —
        # history + 恢复到此版本. Pruned to config.skill_versions_keep.
        await db.execute(
            "CREATE TABLE IF NOT EXISTS skill_versions ("
            " id INTEGER PRIMARY KEY AUTOINCREMENT,"
            " skill_id TEXT NOT NULL REFERENCES skills(id) ON DELETE CASCADE,"
            " version INTEGER NOT NULL,"
            " name TEXT NOT NULL,"
            " description TEXT NOT NULL,"
            " source TEXT NOT NULL,"
            " archive BLOB NOT NULL,"
            " size INTEGER NOT NULL,"
            " file_count INTEGER NOT NULL,"
            " created_at TEXT NOT NULL)"
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_skill_versions_skill ON skill_versions(skill_id, version)"
        )
        # Skills phase 3. Where an own skill came from (JSON: {type: url|share,
        # url | owner}) — 来源 on its page, 从来源更新 for url imports.
        try:
            await db.execute("ALTER TABLE skills ADD COLUMN source_info TEXT")
        except aiosqlite.OperationalError:
            pass  # Column already exists
        # An import the user is reviewing: the exact bytes they see are the
        # bytes that get saved (a URL or a shared skill could change between
        # review and confirm). Purged after SKILL_IMPORT_TTL_SECONDS.
        await db.execute(
            "CREATE TABLE IF NOT EXISTS skill_imports ("
            " token TEXT PRIMARY KEY,"
            " user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,"
            " kind TEXT NOT NULL,"
            " source_info TEXT NOT NULL,"
            " archive BLOB NOT NULL,"
            " created_at TEXT NOT NULL)"
        )
        # A skill's share link (one per skill; revoking deletes the row).
        await db.execute(
            "CREATE TABLE IF NOT EXISTS skill_shares ("
            " token TEXT PRIMARY KEY,"
            " skill_id TEXT NOT NULL UNIQUE REFERENCES skills(id) ON DELETE CASCADE,"
            " user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,"
            " created_at TEXT NOT NULL)"
        )
        # Per-skill credentials, injected by the e2b egress proxy into HTTPS
        # requests to `host` (never into the sandbox). Value encrypted at rest.
        await db.execute(
            "CREATE TABLE IF NOT EXISTS skill_secrets ("
            " skill_id TEXT NOT NULL REFERENCES skills(id) ON DELETE CASCADE,"
            " name TEXT NOT NULL,"
            " host TEXT NOT NULL,"
            " header TEXT NOT NULL,"
            " format TEXT NOT NULL,"
            " value_enc BLOB NOT NULL,"
            " updated_at TEXT NOT NULL,"
            " PRIMARY KEY(skill_id, name))"
        )
        # One row per (turn, skill, kind): picked | read | run, and whether
        # that turn succeeded — the skills pages' usage numbers.
        await db.execute(
            "CREATE TABLE IF NOT EXISTS skill_usage ("
            " id INTEGER PRIMARY KEY AUTOINCREMENT,"
            " user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,"
            " skill_name TEXT NOT NULL,"
            " conversation_id TEXT,"
            " kind TEXT NOT NULL,"
            " ok INTEGER,"
            " created_at TEXT NOT NULL)"
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_skill_usage_user ON skill_usage(user_id, created_at)"
        )

        # A scheduled task can pin skills (JSON list of names) — every fire
        # picks them, like the composer's / picker.
        try:
            await db.execute("ALTER TABLE scheduled_tasks ADD COLUMN skills TEXT NOT NULL DEFAULT '[]'")
        except aiosqlite.OperationalError:
            pass  # Column already exists

        # A scheduled task uses only the connectors it selected (JSON list of
        # ids; none by default) — the others' credentials stay out of its sandbox.
        try:
            await db.execute("ALTER TABLE scheduled_tasks ADD COLUMN connectors TEXT NOT NULL DEFAULT '[]'")
        except aiosqlite.OperationalError:
            pass  # Column already exists

        # A task created from the agent's 定时任务草稿 card remembers where it
        # came from: the card shows 已创建 (and is not created twice), and the
        # task links back. No FK: deleting the conversation unlinks it.
        for col in ("origin_conversation_id TEXT", "origin_proposal_id TEXT"):
            try:
                await db.execute(f"ALTER TABLE scheduled_tasks ADD COLUMN {col}")
            except aiosqlite.OperationalError:
                pass  # Column already exists

        # Migration: skills the user picked for a turn (JSON list of names) on
        # its user row — chips in the transcript, and a retry replays them.
        try:
            await db.execute("ALTER TABLE messages ADD COLUMN skills TEXT")
        except aiosqlite.OperationalError:
            pass  # Column already exists

        # Migration: a user row's uploads as stored on the host disk (JSON list
        # of the random-prefixed names). Never served: get_messages leaves it
        # out, the prefix stays host-side. Replacing the last turn reads it to
        # send the same attachments again (find_replace_target).
        try:
            await db.execute("ALTER TABLE messages ADD COLUMN uploads TEXT")
        except aiosqlite.OperationalError:
            pass  # Column already exists

        # How many memory writes a scheduled run made (shown in the run list).
        try:
            await db.execute(
                "ALTER TABLE scheduled_task_runs ADD COLUMN memory_writes INTEGER NOT NULL DEFAULT 0")
        except aiosqlite.OperationalError:
            pass  # Column already exists

        # MCP connectors (mcp.py): one remote MCP server per row, per user.
        # The credential (optional) is a header value the egress proxy adds to
        # HTTPS requests to the server's host — encrypted at rest, never
        # returned by the API. `tools` caches the last 测试连接 ([{name,
        # description}]) for the page and the prompt.
        await db.execute(
            "CREATE TABLE IF NOT EXISTS mcp_servers ("
            " id TEXT PRIMARY KEY,"
            " user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,"
            " name TEXT NOT NULL,"
            " url TEXT NOT NULL,"
            " description TEXT NOT NULL DEFAULT '',"
            " enabled INTEGER NOT NULL DEFAULT 1,"
            " auth_header TEXT,"
            " auth_format TEXT,"
            " auth_value_enc BLOB,"
            " tools TEXT,"
            " server_info TEXT,"
            " checked_at TEXT,"
            " check_error TEXT,"
            " created_at TEXT NOT NULL,"
            " updated_at TEXT NOT NULL,"
            " UNIQUE(user_id, name))"
        )
        # OAuth sign-in for a connector (mcp_oauth.py): `oauth` = non-secret
        # JSON (status, endpoints, client id, expiry, how it was checked);
        # `oauth_secret_enc` = encrypted JSON {client_secret, access_token,
        # refresh_token}.
        # disabled_tools: JSON list of tool names the user switched off.
        for col in ("oauth TEXT", "oauth_secret_enc BLOB", "disabled_tools TEXT"):
            try:
                await db.execute(f"ALTER TABLE mcp_servers ADD COLUMN {col}")
            except aiosqlite.OperationalError:
                pass  # Column already exists
        # A sign-in in progress: `state` → (server, user, PKCE verifier),
        # single use, short-lived (config.mcp_oauth_state_ttl_seconds).
        await db.execute(
            "CREATE TABLE IF NOT EXISTS mcp_oauth_states ("
            " state TEXT PRIMARY KEY,"
            " server_id TEXT NOT NULL REFERENCES mcp_servers(id) ON DELETE CASCADE,"
            " user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,"
            " verifier_enc BLOB NOT NULL,"
            " created_at TEXT NOT NULL)"
        )

        # Cleanup: messages orphaned while FK enforcement was (accidentally)
        # off — every conversation ever deleted left its rows behind.
        await db.execute(
            "DELETE FROM messages WHERE conversation_id NOT IN (SELECT id FROM conversations)"
        )
        # Same for compaction rows. The NULL guard is required (unlike the
        # messages purge): a run without a conversation_id still logs its
        # compactions, and those rows belong to nobody by design.
        await db.execute(
            "DELETE FROM context_compactions WHERE conversation_id IS NOT NULL "
            "AND conversation_id NOT IN (SELECT id FROM conversations)"
        )
        await db.execute(
            "DELETE FROM subagent_traces "
            "WHERE conversation_id NOT IN (SELECT id FROM conversations)"
        )

        # Migration: backfill sidebar titles. Titling used to be a frontend side
        # effect of the SSE `complete` event, so every turn whose completion never
        # reached the browser (refresh / closed tab / sleep — routine on multi-minute
        # research runs) left the conversation titled '' permanently. Idempotent:
        # only rows that are still untitled and have a user message are touched.
        cursor = await db.execute(
            """SELECT c.id,
                      (SELECT m.content FROM messages m
                        WHERE m.conversation_id = c.id AND m.role = 'user'
                        ORDER BY m.id ASC LIMIT 1)
                 FROM conversations c
                WHERE c.title = ''
                  AND EXISTS (SELECT 1 FROM messages m
                               WHERE m.conversation_id = c.id AND m.role = 'user')"""
        )
        for conv_id, first_user in await cursor.fetchall():
            title = derive_title(first_user)
            if title:
                await db.execute(
                    "UPDATE conversations SET title = ? WHERE id = ? AND title = ''",
                    (title, conv_id),
                )

        # Migration: when the password last changed. JWTs issued before it stop
        # verifying (auth.load_token_floors) — stateless tokens otherwise stay
        # valid for their full 7 days, the very thing a password change is for.
        try:
            await db.execute("ALTER TABLE users ADD COLUMN password_changed_at TEXT")
        except aiosqlite.OperationalError:
            pass  # Column already exists

        # Migration: an admin disabled this account (auth.load_disabled_users).
        # Its data stays; clearing the column restores it.
        try:
            await db.execute("ALTER TABLE users ADD COLUMN disabled_at TEXT")
        except aiosqlite.OperationalError:
            pass  # Column already exists

        # Invite codes: registration needs one once the first account exists.
        # Single-use. Kept readable (not hashed): 96 random bits expiring in a
        # week, shown only to admins so they can re-copy a link.
        await db.execute(
            "CREATE TABLE IF NOT EXISTS invites ("
            "code TEXT PRIMARY KEY,"
            "note TEXT NOT NULL DEFAULT '',"
            "created_by TEXT REFERENCES users(id) ON DELETE SET NULL,"
            "created_at TEXT NOT NULL,"
            "expires_at TEXT NOT NULL,"
            "used_by TEXT REFERENCES users(id) ON DELETE SET NULL,"
            "used_at TEXT,"
            "revoked_at TEXT)"
        )

        # ── Javis (docs/architecture/javis.md) ──
        # The event inbox: producers only insert here; the worker folds the
        # pending events of an owner into one main-line turn. `dedup_key`
        # makes intake exactly-once (a timer fire replayed after a crash).
        await db.execute(
            "CREATE TABLE IF NOT EXISTS javis_events ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT,"
            "owner TEXT NOT NULL,"
            "source TEXT NOT NULL,"
            "kind TEXT NOT NULL,"
            "payload TEXT NOT NULL DEFAULT '{}',"
            "dedup_key TEXT,"
            "status TEXT NOT NULL DEFAULT 'pending',"
            "attempts INTEGER NOT NULL DEFAULT 0,"
            "error TEXT,"
            "created_at TEXT NOT NULL,"
            "claimed_at TEXT,"
            "finished_at TEXT)"
        )
        await db.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_javis_events_dedup "
            "ON javis_events(owner, dedup_key) WHERE dedup_key IS NOT NULL")
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_javis_events_pending ON javis_events(owner, status, id)")
        # Migration: not before this time (a failed try backs off).
        try:
            await db.execute("ALTER TABLE javis_events ADD COLUMN retry_at TEXT")
        except aiosqlite.OperationalError:
            pass  # Column already exists
        # Notices for the owner (`dra-notify`): the web UI shows each unread one
        # (a toast, and a desktop notification when the tab is in the
        # background) and marks them read when the main line is opened.
        await db.execute(
            "CREATE TABLE IF NOT EXISTS javis_notifications ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT,"
            "owner TEXT NOT NULL,"
            "text TEXT NOT NULL,"
            "conversation_id TEXT,"
            "created_at TEXT NOT NULL,"
            "read_at TEXT)"
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_javis_notifications_unread ON javis_notifications(owner, read_at)")
        # Attachments (`dra-notify --file`, javis.md §P3.19): JSON
        # [{conversation_id, path, name}] — a task's file points at the task's
        # own conversation, so the owner opens the original.
        cursor = await db.execute("PRAGMA table_info(javis_notifications)")
        notice_cols = {r[1] for r in await cursor.fetchall()}
        if "files" not in notice_cols:
            await db.execute("ALTER TABLE javis_notifications ADD COLUMN files TEXT NOT NULL DEFAULT '[]'")
        # The owner's rating (javis.md §P3.24): useful | unwanted | NULL, an
        # optional note, when; and where the notice came from (typed | event |
        # task), read on the host when it was sent.
        for col, ddl in (("feedback", "TEXT"), ("feedback_note", "TEXT"), ("feedback_at", "TEXT"), ("source", "TEXT")):
            if col not in notice_cols:
                await db.execute(f"ALTER TABLE javis_notifications ADD COLUMN {col} {ddl}")
        # Web Push subscriptions of the owner's browsers (javis_push.py, javis.md
        # §P3.23). `endpoint` is the push service URL (unique: a browser that
        # logs into another account moves); `updated_at` is when that browser
        # last re-sent it, and the least recent goes at the cap.
        await db.execute(
            "CREATE TABLE IF NOT EXISTS javis_push_subscriptions ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT,"
            "owner TEXT NOT NULL,"
            "endpoint TEXT NOT NULL UNIQUE,"
            "p256dh TEXT NOT NULL,"
            "auth TEXT NOT NULL,"
            "user_agent TEXT NOT NULL DEFAULT '',"
            "created_at TEXT NOT NULL,"
            "updated_at TEXT NOT NULL,"
            "last_ok_at TEXT,"
            "failures INTEGER NOT NULL DEFAULT 0)"
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_javis_push_owner ON javis_push_subscriptions(owner)")
        # Never shipped: an outbox for external chat channels (removed 2026-11-16).
        await db.execute("DROP TABLE IF EXISTS javis_outbox")
        # Small key/value state (the owner's main-line conversation id).
        await db.execute(
            "CREATE TABLE IF NOT EXISTS javis_state ("
            "key TEXT PRIMARY KEY,"
            "value TEXT NOT NULL,"
            "updated_at TEXT NOT NULL)"
        )
        # dra-watch: deterministic checks Javis set for itself (javis_watch.py).
        # `state` is the checker's memory (last value / condition / seen feed
        # ids); the row never holds fetched page content beyond that.
        await db.execute(
            "CREATE TABLE IF NOT EXISTS javis_watches ("
            "id TEXT PRIMARY KEY,"
            "owner TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,"
            "note TEXT NOT NULL,"
            "kind TEXT NOT NULL,"
            "url TEXT NOT NULL,"
            "extract TEXT NOT NULL DEFAULT '{}',"
            "condition TEXT NOT NULL DEFAULT '{}',"
            "interval_seconds INTEGER NOT NULL,"
            "once INTEGER NOT NULL DEFAULT 0,"
            "status TEXT NOT NULL DEFAULT 'active',"
            "state TEXT NOT NULL DEFAULT '{}',"
            "next_check_at TEXT,"
            "last_checked_at TEXT,"
            "last_value TEXT,"
            "last_error TEXT,"
            "errors INTEGER NOT NULL DEFAULT 0,"
            "triggers INTEGER NOT NULL DEFAULT 0,"
            "last_triggered_at TEXT,"
            "created_at TEXT NOT NULL)"
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_javis_watches_due ON javis_watches(status, next_check_at)")
        # dra-task (javis_tasks.py): long work delegated from the main line to
        # a linked ordinary conversation. `full_access`: started in a turn the
        # owner typed (connectors as usual) or in an event turn (read-only).
        await db.execute(
            "CREATE TABLE IF NOT EXISTS javis_tasks ("
            "id TEXT PRIMARY KEY,"
            "owner TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,"
            "conversation_id TEXT REFERENCES conversations(id) ON DELETE SET NULL,"
            "title TEXT NOT NULL,"
            "brief TEXT NOT NULL,"
            "project_id TEXT,"
            "full_access INTEGER NOT NULL DEFAULT 0,"
            "status TEXT NOT NULL DEFAULT 'queued',"
            "summary TEXT,"
            "files TEXT NOT NULL DEFAULT '[]',"
            "error TEXT,"
            "created_at TEXT NOT NULL,"
            "started_at TEXT,"
            "finished_at TEXT,"
            "seen_at TEXT)"
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_javis_tasks_owner ON javis_tasks(owner, status, created_at)")
        # Migration: a queued `dra-task retry` (the round it starts, and its
        # connector access), how many event turns have asked for one, and the
        # model + thinking depth of the main-line turn that started the task.
        for col in ("pending_message TEXT", "pending_access INTEGER", "retries INTEGER NOT NULL DEFAULT 0",
                    "model_name TEXT", "reasoning_effort TEXT"):
            try:
                await db.execute(f"ALTER TABLE javis_tasks ADD COLUMN {col}")
            except aiosqlite.OperationalError:
                pass  # Column already exists
        # The process of turns running now (turn_checkpoints.py).
        # `after_message_id`: the newest message when it was saved — the
        # turn's question; an assistant row after it means the turn answered.
        await db.execute(
            "CREATE TABLE IF NOT EXISTS turn_checkpoints ("
            "id TEXT PRIMARY KEY,"
            "conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,"
            "segments TEXT NOT NULL,"
            "token_usage TEXT,"
            "processing_time REAL,"
            "after_message_id INTEGER,"
            "updated_at TEXT NOT NULL)"
        )
        try:
            await db.execute("ALTER TABLE conversations ADD COLUMN javis_task_id TEXT")
        except aiosqlite.OperationalError:
            pass  # Column already exists
        # Migration: who made a scheduled task — NULL (the user) or 'agent'
        # (a `dra-later` follow-up Javis set for itself).
        try:
            await db.execute("ALTER TABLE scheduled_tasks ADD COLUMN created_by TEXT")
        except aiosqlite.OperationalError:
            pass  # Column already exists

        await db.commit()

        # Usage ledger: one append-only row per turn that spent tokens. No FKs
        # on purpose — deleting a conversation or retrying a failed turn removes
        # its messages, but the tokens were still spent.
        cursor = await db.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'usage_events'"
        )
        if not await cursor.fetchone():
            # One transaction: a crash mid-backfill must not leave the table
            # existing (the check above would then skip the backfill forever).
            await db.execute("BEGIN")
            await db.execute(
                "CREATE TABLE usage_events ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT,"
                "user_id TEXT,"  # NULL: the API key
                "conversation_id TEXT,"
                "task_id TEXT,"  # set when a scheduled task fired the turn
                "model TEXT,"
                "prompt_tokens INTEGER NOT NULL DEFAULT 0,"
                "completion_tokens INTEGER NOT NULL DEFAULT 0,"
                "total_tokens INTEGER NOT NULL DEFAULT 0,"
                "cached_tokens INTEGER NOT NULL DEFAULT 0,"
                "image_tokens INTEGER NOT NULL DEFAULT 0,"
                "created_at TEXT NOT NULL)"
            )
            await db.execute(
                "CREATE INDEX idx_usage_events_user_time ON usage_events(user_id, created_at)"
            )
            await _backfill_usage_events(db)
            await db.commit()
        # What work nobody watches costs (javis.md §P3.29): the turn's origin
        # and how long it held a code sandbox / the e2b desktop. Older rows
        # have no source ("unknown") and zero seconds.
        cursor = await db.execute("PRAGMA table_info(usage_events)")
        have = {row[1] for row in await cursor.fetchall()}
        for col, decl in (("source", "TEXT"), ("sandbox_seconds", "REAL NOT NULL DEFAULT 0"),
                          ("sandbox_backend", "TEXT"), ("desktop_seconds", "REAL NOT NULL DEFAULT 0")):
            if col not in have:
                await db.execute(f"ALTER TABLE usage_events ADD COLUMN {col} {decl}")
        await db.commit()
        await _compact_stored_segments(db)


# `PRAGMA user_version` once stored segments are in core/segments.py's form.
SEGMENTS_COMPACT_VERSION = 1


async def _compact_stored_segments(db) -> None:
    """Once: rewrite the stored segments without their duplicate fields and
    as UTF-8 (core/segments.py; lossless). In batches, so a large database
    is not held in memory at once."""
    cursor = await db.execute("PRAGMA user_version")
    if (await cursor.fetchone())[0] >= SEGMENTS_COMPACT_VERSION:
        return
    last = 0
    while True:
        cursor = await db.execute(
            "SELECT id, segments FROM messages WHERE id > ? AND role = 'assistant' ORDER BY id LIMIT 200", (last,))
        rows = await cursor.fetchall()
        if not rows:
            break
        for row_id, raw in rows:
            last = row_id
            try:
                segs = json.loads(raw or "[]")
            except (json.JSONDecodeError, TypeError):
                continue
            if not isinstance(segs, list):
                continue
            new = _segments.dumps(segs)
            if new != raw:
                await db.execute("UPDATE messages SET segments = ? WHERE id = ?", (new, row_id))
        await db.commit()
    await db.execute(f"PRAGMA user_version = {SEGMENTS_COMPACT_VERSION}")
    await db.commit()


# A turn's origin in the ledger, from its newest user row's messages.source.
USAGE_SOURCES = ("typed", "event", "javis_task", "scheduled")


def usage_source(message_source: Optional[str]) -> str:
    if message_source is None:
        return "typed"
    return message_source if message_source in USAGE_SOURCES else "other"


_USAGE_COLUMNS = ("prompt_tokens", "completion_tokens", "total_tokens", "cached_tokens", "image_tokens")


async def _backfill_usage_events(db) -> None:
    """Seed the ledger from what history survives: every assistant row, plus
    scheduled runs whose conversation was deleted (their usage lives on in the
    run record; a run whose conversation exists is already counted by its
    assistant row)."""
    def stored(column: str) -> str:
        return f"CAST(COALESCE(json_extract(src.token_usage, '$.{column}'), 0) AS INTEGER)"

    # MIN: rows from before the cached-count fix hold cached > prompt, which is
    # impossible (cached ⊆ prompt) and would rate the cache above 100%.
    tokens = ", ".join(
        f"MIN({stored(c)}, {stored('prompt_tokens')})" if c == "cached_tokens" else stored(c)
        for c in _USAGE_COLUMNS
    )
    has_usage = (
        "src.token_usage IS NOT NULL AND json_valid(src.token_usage) "
        "AND CAST(COALESCE(json_extract(src.token_usage, '$.total_tokens'), 0) AS INTEGER) > 0"
    )
    columns = ", ".join(_USAGE_COLUMNS)
    await db.execute(
        f"""INSERT INTO usage_events (user_id, conversation_id, task_id, {columns}, created_at)
            SELECT c.user_id, src.conversation_id,
                   CASE WHEN (SELECT u.source FROM messages u
                               WHERE u.conversation_id = src.conversation_id
                                 AND u.role = 'user' AND u.id < src.id
                               ORDER BY u.id DESC LIMIT 1) = 'scheduled'
                        THEN c.scheduled_task_id END,
                   {tokens}, src.created_at
              FROM messages src JOIN conversations c ON c.id = src.conversation_id
             WHERE src.role = 'assistant' AND {has_usage}"""
    )
    await db.execute(
        f"""INSERT INTO usage_events (user_id, conversation_id, task_id, {columns}, created_at)
            SELECT src.user_id, NULL, src.task_id, {tokens},
                   COALESCE(src.finished_at, src.started_at)
              FROM scheduled_task_runs src
             WHERE src.conversation_id IS NULL AND {has_usage}"""
    )


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _new_id() -> str:
    return uuid.uuid4().hex[:12]


# ============================================================================
# User CRUD
# ============================================================================


async def create_user(username: str, password_hash: str) -> Dict[str, Any]:
    """Create a new user with no invite check (tests and internal setup; the
    endpoint uses register_user). Returns user dict or raises on duplicate username."""
    user_id = _new_id()
    now = _now()
    async with _connect() as db:
        try:
            await db.execute(
                "INSERT INTO users (id, username, password_hash, created_at) VALUES (?, ?, ?, ?)",
                (user_id, username, password_hash, now),
            )
            await db.commit()
        except aiosqlite.IntegrityError:
            raise ValueError(f"Username '{username}' already exists")
    return {"id": user_id, "username": username, "created_at": now}


async def get_user_by_username(username: str) -> Optional[Dict[str, Any]]:
    """Return user dict by username, or None."""
    async with _connect() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            "SELECT id, username, password_hash, created_at, disabled_at FROM users WHERE username = ?",
            (username,),
        )
        row = await cursor.fetchone()
    return dict(row) if row else None


async def get_user_by_id(user_id: str) -> Optional[Dict[str, Any]]:
    """Return user dict by id, or None."""
    async with _connect() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            "SELECT id, username, password_hash, created_at, disabled_at FROM users WHERE id = ?",
            (user_id,),
        )
        row = await cursor.fetchone()
    return dict(row) if row else None


class InviteRequiredError(Exception):
    """Registration without a valid invite code, when one is needed."""


class SetupCodeRequiredError(Exception):
    """The deployment's first account without the setup code (setup_code.py)."""


async def register_user(
    username: str,
    password_hash: str,
    invite_code: Optional[str] = None,
    open_registration: bool = False,
    bootstrap_usernames: frozenset = frozenset(),
    setup_code: Optional[str] = None,
) -> Dict[str, Any]:
    """Create an account, consuming an invite when one is needed.

    The first account of a deployment takes the setup code instead (in
    `invite_code`; `setup_code` is the expected one, and with none nobody can
    take that slot), in open mode too: it becomes the owner and admin. When
    `bootstrap_usernames` is set, only those names may take it. Everything
    runs under one write lock, so two concurrent "first" registrations can't
    both get in, a code can't be redeemed twice, and a taken username doesn't
    burn the code.

    Raises SetupCodeRequiredError, InviteRequiredError, or ValueError on a
    duplicate username.
    """
    user_id = _new_id()
    now = _now()
    async with _connect() as db:
        await db.execute("BEGIN IMMEDIATE")
        cursor = await db.execute("SELECT 1 FROM users LIMIT 1")
        has_users = await cursor.fetchone() is not None
        needs_invite = has_users and not open_registration
        if not has_users:
            given = (invite_code or "").encode()
            if not setup_code or not secrets.compare_digest(given, setup_code.encode()):
                raise SetupCodeRequiredError()
            if not open_registration and bootstrap_usernames and username not in bootstrap_usernames:
                raise InviteRequiredError()
        try:
            await db.execute(
                "INSERT INTO users (id, username, password_hash, created_at) VALUES (?, ?, ?, ?)",
                (user_id, username, password_hash, now),
            )
        except aiosqlite.IntegrityError:
            raise ValueError(f"Username '{username}' already exists")
        if needs_invite:
            cursor = await db.execute(
                "UPDATE invites SET used_by = ?, used_at = ? "
                "WHERE code = ? AND used_at IS NULL AND revoked_at IS NULL AND expires_at > ?",
                (user_id, now, invite_code or "", now),
            )
            if cursor.rowcount != 1:
                raise InviteRequiredError()  # leaving the block rolls the insert back
        await db.commit()
    return {"id": user_id, "username": username, "created_at": now}


async def registration_needs_invite(open_registration: bool = False) -> bool:
    """Whether a new account would need an invite right now (a UI hint only:
    register_user decides, atomically)."""
    if open_registration:
        return False
    async with _connect() as db:
        cursor = await db.execute("SELECT 1 FROM users LIMIT 1")
        return await cursor.fetchone() is not None


async def has_users() -> bool:
    async with _connect() as db:
        cursor = await db.execute("SELECT 1 FROM users LIMIT 1")
        return await cursor.fetchone() is not None


async def first_user_id() -> Optional[str]:
    """The deployment's first account: its admin unless config names others."""
    async with _connect() as db:
        cursor = await db.execute("SELECT id FROM users ORDER BY created_at, rowid LIMIT 1")
        row = await cursor.fetchone()
    return row[0] if row else None


async def update_password(user_id: str, password_hash: str) -> str:
    """Store a new password hash; returns the change time."""
    now = _now()
    async with _connect() as db:
        await db.execute(
            "UPDATE users SET password_hash = ?, password_changed_at = ? WHERE id = ?",
            (password_hash, now, user_id),
        )
        await db.commit()
    return now


async def password_change_times() -> Dict[str, str]:
    """{user_id: password_changed_at} for every user who has changed theirs."""
    async with _connect() as db:
        cursor = await db.execute(
            "SELECT id, password_changed_at FROM users WHERE password_changed_at IS NOT NULL"
        )
        return {row[0]: row[1] for row in await cursor.fetchall()}


async def set_user_disabled(user_id: str, disabled: bool) -> None:
    """Disable or restore an account. Idempotent: re-disabling keeps the
    original time."""
    async with _connect() as db:
        if disabled:
            await db.execute(
                "UPDATE users SET disabled_at = ? WHERE id = ? AND disabled_at IS NULL",
                (_now(), user_id),
            )
        else:
            await db.execute("UPDATE users SET disabled_at = NULL WHERE id = ?", (user_id,))
        await db.commit()


async def disabled_user_ids() -> List[str]:
    async with _connect() as db:
        cursor = await db.execute("SELECT id FROM users WHERE disabled_at IS NOT NULL")
        return [row[0] for row in await cursor.fetchall()]


# ============================================================================
# Invites
# ============================================================================


async def create_invite(code: str, created_by: Optional[str], note: str, expires_at: str) -> None:
    async with _connect() as db:
        await db.execute(
            "INSERT INTO invites (code, note, created_by, created_at, expires_at) VALUES (?, ?, ?, ?, ?)",
            (code, note, created_by, _now(), expires_at),
        )
        await db.commit()


async def list_invites(limit: int = 100) -> List[Dict[str, Any]]:
    """Newest first, with the username that redeemed each one."""
    async with _connect() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            """SELECT i.code, i.note, i.created_at, i.expires_at, i.used_at, i.revoked_at,
                      u.username AS used_by_username
                 FROM invites i LEFT JOIN users u ON u.id = i.used_by
                ORDER BY i.created_at DESC, i.rowid DESC LIMIT ?""",
            (limit,),
        )
        return [dict(r) for r in await cursor.fetchall()]


async def revoke_invite(code: str) -> bool:
    """Revoke a code nobody has redeemed. False when there is no such code."""
    async with _connect() as db:
        cursor = await db.execute(
            "UPDATE invites SET revoked_at = ? WHERE code = ? AND used_at IS NULL AND revoked_at IS NULL",
            (_now(), code),
        )
        await db.commit()
        return cursor.rowcount == 1


# ============================================================================
# Usage ledger
# ============================================================================


async def usage_context(conversation_id: str) -> Optional[Dict[str, Any]]:
    """Who a turn's spend belongs to, read when the turn starts: the
    conversation may be deleted before it ends. The task is set only when the
    task fired this turn, not when the user follows up in its conversation.
    None when the conversation doesn't exist."""
    async with _connect() as db:
        cursor = await db.execute(
            """SELECT c.user_id, c.scheduled_task_id,
                      (SELECT m.source FROM messages m
                        WHERE m.conversation_id = c.id AND m.role = 'user'
                        ORDER BY m.id DESC LIMIT 1)
                 FROM conversations c WHERE c.id = ?""",
            (conversation_id,),
        )
        row = await cursor.fetchone()
    if not row:
        return None
    return {"user_id": row[0], "task_id": row[1] if row[2] == "scheduled" else None,
            "source": usage_source(row[2])}


async def record_usage_event(
    user_id: Optional[str], conversation_id: Optional[str], task_id: Optional[str],
    model: Optional[str], usage: Dict[str, Any], source: Optional[str] = None,
    sandbox_seconds: float = 0.0, sandbox_backend: Optional[str] = None,
    desktop_seconds: float = 0.0,
) -> None:
    def tokens(key: str) -> int:
        value = usage.get(key)
        return int(value) if isinstance(value, (int, float)) else 0

    # The sub-agent share is self-reported from the sandbox, so hold the ledger's
    # invariant here rather than trust it: cached ⊆ prompt.
    values = [
        min(tokens(c), tokens("prompt_tokens")) if c == "cached_tokens" else tokens(c)
        for c in _USAGE_COLUMNS
    ]
    async with _connect() as db:
        await db.execute(
            f"""INSERT INTO usage_events
                (user_id, conversation_id, task_id, model, {", ".join(_USAGE_COLUMNS)}, created_at,
                 source, sandbox_seconds, sandbox_backend, desktop_seconds)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (user_id, conversation_id, task_id, model, *values, _now(),
             source, round(max(0.0, float(sandbox_seconds or 0)), 1), sandbox_backend,
             round(max(0.0, float(desktop_seconds or 0)), 1)),
        )
        await db.commit()


async def usage_summary(user_id: Optional[str], today_start: str, month_start: str) -> Dict[str, int]:
    """One user's today / this-month / all-time totals. NULL is the API key."""
    async with _connect() as db:
        cursor = await db.execute(
            """SELECT COALESCE(SUM(CASE WHEN created_at >= ? THEN total_tokens END), 0),
                      COALESCE(SUM(CASE WHEN created_at >= ? THEN total_tokens END), 0),
                      COALESCE(SUM(total_tokens), 0), COUNT(*)
                 FROM usage_events WHERE user_id IS ?""",
            (today_start, month_start, user_id),
        )
        today, month, total, turns = await cursor.fetchone()
    return {"today": today, "month": month, "total": total, "turns": turns}


async def usage_events_since(user_id: Optional[str], since: str) -> List[Dict[str, Any]]:
    async with _connect() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            "SELECT created_at, prompt_tokens, completion_tokens, total_tokens, cached_tokens "
            "FROM usage_events WHERE user_id IS ? AND created_at >= ?",
            (user_id, since),
        )
        return [dict(r) for r in await cursor.fetchall()]


async def usage_top_conversations(user_id: Optional[str], since: str, limit: int = 5) -> List[Dict[str, Any]]:
    """Biggest spenders. A deleted conversation keeps its spend but not its
    title: the ledger stores none, so `title` is NULL for those."""
    async with _connect() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            """SELECT e.conversation_id AS id, c.title AS title, SUM(e.total_tokens) AS total_tokens,
                      c.id IS NOT NULL AS exists_now
                 FROM usage_events e LEFT JOIN conversations c ON c.id = e.conversation_id
                WHERE e.user_id IS ? AND e.created_at >= ? AND e.conversation_id IS NOT NULL
                GROUP BY e.conversation_id ORDER BY total_tokens DESC LIMIT ?""",
            (user_id, since, limit),
        )
        return [dict(r) for r in await cursor.fetchall()]


async def usage_top_tasks(user_id: Optional[str], since: str, limit: int = 5) -> List[Dict[str, Any]]:
    async with _connect() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            """SELECT e.task_id AS id, t.name AS name, SUM(e.total_tokens) AS total_tokens,
                      COUNT(*) AS turns
                 FROM usage_events e LEFT JOIN scheduled_tasks t ON t.id = e.task_id
                WHERE e.user_id IS ? AND e.created_at >= ? AND e.task_id IS NOT NULL
                GROUP BY e.task_id ORDER BY total_tokens DESC LIMIT ?""",
            (user_id, since, limit),
        )
        return [dict(r) for r in await cursor.fetchall()]


async def usage_by_source(user_id: Optional[str], since: str, today_start: str) -> List[Dict[str, Any]]:
    """Per origin (javis.md §P3.29): turns, tokens, and the billed seconds —
    e2b code sandboxes (docker's are free) and the e2b desktop — over the
    range and today. Older rows without a source group as NULL."""
    async with _connect() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            """SELECT source, COUNT(*) AS turns, COALESCE(SUM(total_tokens), 0) AS total_tokens,
                      COALESCE(SUM(CASE WHEN sandbox_backend = 'e2b' THEN sandbox_seconds END), 0) AS sandbox_seconds,
                      COALESCE(SUM(desktop_seconds), 0) AS desktop_seconds,
                      COALESCE(SUM(CASE WHEN created_at >= ? THEN 1 END), 0) AS today_turns,
                      COALESCE(SUM(CASE WHEN created_at >= ? THEN total_tokens END), 0) AS today_tokens
                 FROM usage_events WHERE user_id IS ? AND created_at >= ?
                GROUP BY source ORDER BY total_tokens DESC""",
            (today_start, today_start, user_id, since),
        )
        return [dict(r) for r in await cursor.fetchall()]


async def usage_top_javis_tasks(user_id: Optional[str], since: str, limit: int = 5) -> List[Dict[str, Any]]:
    """The dra-task tasks that cost the most: their own runs (source
    javis_task), by the task's conversation. A deleted task conversation keeps
    its spend; its title is then NULL."""
    async with _connect() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            """SELECT e.conversation_id AS id, c.title AS title, COUNT(*) AS turns,
                      SUM(e.total_tokens) AS total_tokens,
                      COALESCE(SUM(CASE WHEN e.sandbox_backend = 'e2b' THEN e.sandbox_seconds END), 0) AS sandbox_seconds,
                      COALESCE(SUM(e.desktop_seconds), 0) AS desktop_seconds,
                      c.id IS NOT NULL AS exists_now
                 FROM usage_events e LEFT JOIN conversations c ON c.id = e.conversation_id
                WHERE e.user_id IS ? AND e.created_at >= ? AND e.source = 'javis_task'
                GROUP BY e.conversation_id ORDER BY total_tokens DESC LIMIT ?""",
            (user_id, since, limit),
        )
        return [dict(r) for r in await cursor.fetchall()]


async def usage_by_user(today_start: str, month_start: str) -> List[Dict[str, Any]]:
    """Every account's totals (zero rows included) plus the API key's when it
    has spent anything. Numbers only: an admin sees how much, never what about."""
    totals = """COALESCE(SUM(CASE WHEN e.created_at >= ? THEN e.total_tokens END), 0) AS today,
                COALESCE(SUM(CASE WHEN e.created_at >= ? THEN e.total_tokens END), 0) AS month,
                COALESCE(SUM(e.total_tokens), 0) AS total,
                COUNT(e.id) AS turns, MAX(e.created_at) AS last_active"""
    async with _connect() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            f"""SELECT u.id, u.username, u.created_at, u.disabled_at, {totals}
                  FROM users u LEFT JOIN usage_events e ON e.user_id = u.id
                 GROUP BY u.id ORDER BY month DESC, total DESC, u.created_at""",
            (today_start, month_start),
        )
        rows = [dict(r) for r in await cursor.fetchall()]
        cursor = await db.execute(
            f"""SELECT NULL AS id, NULL AS username, NULL AS created_at, NULL AS disabled_at, {totals}
                  FROM usage_events e WHERE e.user_id IS NULL GROUP BY e.user_id""",
            (today_start, month_start),
        )
        rows += [dict(r) for r in await cursor.fetchall()]
    return rows


# ============================================================================
# Conversation CRUD (with user_id support)
# ============================================================================


async def create_conversation(title: str = "", user_id: Optional[str] = None,
                              scheduled_task_id: Optional[str] = None,
                              project_id: Optional[str] = None,
                              javis_task_id: Optional[str] = None) -> Dict[str, Any]:
    """Create a new conversation and return it. The caller has checked that
    `project_id` (if any) belongs to `user_id`."""
    conv_id = _new_id()
    now = _now()
    async with _connect() as db:
        try:
            await db.execute(
                "INSERT INTO conversations (id, title, user_id, pinned, scheduled_task_id, project_id, "
                "javis_task_id, created_at, updated_at) VALUES (?, ?, ?, 0, ?, ?, ?, ?, ?)",
                (conv_id, title, user_id, scheduled_task_id, project_id, javis_task_id, now, now),
            )
        except aiosqlite.IntegrityError:
            raise UnknownUserError(user_id)
        await db.commit()
    return {"id": conv_id, "title": title, "user_id": user_id, "pinned": False,
            "scheduled_task_id": scheduled_task_id, "project_id": project_id,
            "javis_task_id": javis_task_id,
            "archived": False, "created_at": now, "updated_at": now}


_LAST_ANSWER = (
    "(SELECT {col} FROM messages m WHERE m.conversation_id = c.id AND m.role = 'assistant' "
    "ORDER BY m.id DESC LIMIT 1)"
)
_LIST_SELECT = (
    "SELECT c.id, c.title, c.user_id, c.pinned, c.scheduled_task_id, c.project_id, c.javis_task_id, "
    "c.archived_at, c.created_at, c.updated_at, c.seen_message_id, "
    + _LAST_ANSWER.format(col="m.id") + " AS last_answer_id, "
    + _LAST_ANSWER.format(col="m.error IS NOT NULL") + " AS last_answer_failed "
    "FROM conversations c "
)


async def list_conversations(user_id: Optional[str] = None) -> List[Dict[str, Any]]:
    """Return all conversations for a user ordered by pinned DESC, updated_at DESC.

    `user_id` None — here and in every per-owner list below — is the API key:
    the OWNER-LESS rows, never everyone's (`IS ?` matches NULL to NULL)."""
    async with _connect() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            _LIST_SELECT + "WHERE c.user_id IS ? ORDER BY c.pinned DESC, c.updated_at DESC",
            (user_id,),
        )
        rows = await cursor.fetchall()
    result = []
    for r in rows:
        d = dict(r)
        d["pinned"] = bool(d.get("pinned", 0))
        d["archived"] = bool(d.get("archived_at"))
        result.append(_with_unread(d))
    return result


def _with_unread(d: Dict[str, Any]) -> Dict[str, Any]:
    """Fold the unread subquery columns into `unread`: 'done' / 'failed' when
    the newest answer arrived after the last time the user had it on screen,
    else None."""
    last_id = d.pop("last_answer_id", None)
    last_failed = d.pop("last_answer_failed", None)
    seen = d.pop("seen_message_id", None) or 0
    d["unread"] = ("failed" if last_failed else "done") if last_id and last_id > seen else None
    return d


async def get_conversation(conv_id: str) -> Optional[Dict[str, Any]]:
    """Return a single conversation or None."""
    async with _connect() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            "SELECT id, title, user_id, pinned, scheduled_task_id, project_id, javis_task_id, archived_at, "
            "created_at, updated_at, snapshot_keys, snapshot_manifest, desktop_snapshot_keys, "
            "workspace_backup_key, workspace_backup_at, workspace_backup_sig "
            "FROM conversations WHERE id = ?",
            (conv_id,),
        )
        row = await cursor.fetchone()
    if row:
        d = dict(row)
        d["pinned"] = bool(d.get("pinned", 0))
        d["archived"] = bool(d.get("archived_at"))
        return d
    return None


async def update_conversation(conv_id: str, title: Optional[str] = None, pinned: Optional[bool] = None) -> Optional[Dict[str, Any]]:
    """Update conversation title / pinned flag. Returns updated row.

    Leaves updated_at alone: the sidebar orders and groups by it, and it used
    to be refreshed here — pinning a two-week-old conversation moved it to
    「今天」, and it stayed there after unpinning. Activity is touch_conversation.
    """
    conv = await get_conversation(conv_id)
    if not conv:
        return None
    new_title = title if title is not None else conv["title"]
    new_pinned = 1 if pinned else 0 if pinned is False else conv.get("pinned", 0)
    async with _connect() as db:
        await db.execute(
            "UPDATE conversations SET title = ?, pinned = ? WHERE id = ?",
            (new_title, new_pinned, conv_id),
        )
        await db.commit()
    conv["title"] = new_title
    conv["pinned"] = bool(new_pinned)
    return conv


async def set_conversation_project(conv_id: str, project_id: Optional[str]) -> None:
    """Move a conversation into a project (or out, with None). Not activity:
    updated_at stays, like pin and rename. Takes effect from the next turn."""
    async with _connect() as db:
        await db.execute("UPDATE conversations SET project_id = ? WHERE id = ?", (project_id, conv_id))
        await db.commit()


async def touch_conversation(conv_id: str) -> None:
    """Mark activity (a message was persisted): refresh updated_at.

    Also brings an archived conversation back to the list — archive means
    "put away until something happens", like a mail archive: a new question,
    a scheduled `continue` fire or a run finishing in the background must not
    land somewhere the user never looks.
    """
    async with _connect() as db:
        await db.execute("UPDATE conversations SET updated_at = ?, archived_at = NULL WHERE id = ?",
                         (_now(), conv_id))
        await db.commit()


async def set_conversations_archived(conv_ids: List[str], archived: bool) -> None:
    """Archive / restore conversations. Not activity: updated_at stays, so a
    restored conversation returns to the date group it left.

    Archiving also marks it seen (and its scheduled runs read): it is the
    "done with this" gesture, and an unread dot on a row the list no longer
    shows could never be cleared from the sidebar.
    """
    if not conv_ids:
        return
    marks = ",".join("?" * len(conv_ids))
    async with _connect() as db:
        if archived:
            await db.execute(
                f"UPDATE conversations SET archived_at = ?, seen_message_id = "
                f"(SELECT MAX(m.id) FROM messages m WHERE m.conversation_id = conversations.id) "
                f"WHERE id IN ({marks})",
                (_now(), *conv_ids))
            await db.execute(
                f"UPDATE scheduled_task_runs SET read = 1 WHERE read = 0 AND conversation_id IN ({marks})",
                tuple(conv_ids))
        else:
            await db.execute(f"UPDATE conversations SET archived_at = NULL WHERE id IN ({marks})",
                             tuple(conv_ids))
        await db.commit()


async def set_title_if_empty(conv_id: str, text: str) -> bool:
    """Title an untitled conversation from its first message. Returns True if set.

    Runs server-side when the user message is persisted, not when the turn
    finishes: the browser used to PATCH the title on the `complete` event, so a
    refresh mid-run lost it forever. Never overwrites a real title (a manual
    rename, or an earlier turn), and leaves updated_at alone — the caller that
    persists the message already refreshes it.
    """
    title = derive_title(text)
    if not title:
        return False
    async with _connect() as db:
        cursor = await db.execute(
            "UPDATE conversations SET title = ? WHERE id = ? AND title = ''",
            (title, conv_id),
        )
        await db.commit()
        return cursor.rowcount > 0


async def retitle_if_derived(conv_id: str, old_text: str, new_text: str) -> bool:
    """Re-title a conversation whose first question was edited, but only while
    its title is still the one derived from the old question (a manual rename
    stays). Returns True if changed."""
    old_title, new_title = derive_title(old_text), derive_title(new_text)
    if not old_title or not new_title or old_title == new_title:
        return False
    async with _connect() as db:
        cursor = await db.execute(
            "UPDATE conversations SET title = ? WHERE id = ? AND title = ?",
            (new_title, conv_id, old_title),
        )
        await db.commit()
        return cursor.rowcount > 0


async def update_conversation_snapshot(conv_id: str, snapshot_keys: str, snapshot_manifest: str) -> None:
    """Persist workspace-snapshot state (both args are JSON strings).

    Deliberately does not touch updated_at — saving a snapshot is bookkeeping,
    not user activity, and must not reorder the sidebar.
    """
    async with _connect() as db:
        await db.execute(
            "UPDATE conversations SET snapshot_keys = ?, snapshot_manifest = ? WHERE id = ?",
            (snapshot_keys, snapshot_manifest, conv_id),
        )
        await db.commit()


async def delete_conversation(conv_id: str) -> bool:
    """Delete a conversation and its messages. Returns True if deleted.

    Scheduled-task bookkeeping that points at it is unlinked (not deleted):
    the run history stays, it just no longer opens a dead conversation, and a
    `continue` task starts a fresh conversation on its next fire.
    """
    async with _connect() as db:
        cursor = await db.execute("DELETE FROM conversations WHERE id = ?", (conv_id,))
        await db.execute(
            "UPDATE scheduled_task_runs SET conversation_id = NULL WHERE conversation_id = ?",
            (conv_id,))
        await db.execute(
            "UPDATE scheduled_tasks SET conversation_id = NULL WHERE conversation_id = ?",
            (conv_id,))
        await db.execute(
            "UPDATE scheduled_tasks SET origin_conversation_id = NULL WHERE origin_conversation_id = ?",
            (conv_id,))
        await db.commit()
        return cursor.rowcount > 0


async def list_abandoned_empty_conversations(older_than_hours: float) -> List[str]:
    """Ids of new chats that were opened and left without a message.

    The web client used to create the conversation the moment 新对话 was
    clicked; it now creates it on the first send, so these are leftovers (and
    the rare create whose first send then failed). Only rows nobody can miss:
    no message at all, never titled or pinned by hand, older than the cutoff,
    and owned by a user — an API caller creates conversations ahead of its
    request and holds on to the id.
    """
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=older_than_hours)).isoformat()
    async with _connect() as db:
        cursor = await db.execute(
            "SELECT c.id FROM conversations c WHERE c.user_id IS NOT NULL AND c.title = '' "
            "AND c.pinned = 0 AND c.created_at < ? "
            "AND NOT EXISTS (SELECT 1 FROM messages m WHERE m.conversation_id = c.id)",
            (cutoff,))
        return [row[0] for row in await cursor.fetchall()]


async def mark_conversation_seen(conv_id: str) -> None:
    """The user has the conversation on screen: everything in it is seen.

    Also marks its scheduled-run records read, so the 定时任务 badge and the
    sidebar dot clear together instead of being two read states to reconcile.
    """
    async with _connect() as db:
        await db.execute(
            "UPDATE conversations SET seen_message_id = "
            "(SELECT MAX(id) FROM messages WHERE conversation_id = ?) WHERE id = ?",
            (conv_id, conv_id),
        )
        await db.execute(
            "UPDATE scheduled_task_runs SET read = 1 WHERE conversation_id = ? AND read = 0",
            (conv_id,),
        )
        await db.commit()


# ============================================================================
# Search (title + question + final answer)
# ============================================================================

SEARCH_QUERY_MAX_CHARS = 100
SEARCH_HITS_PER_CONVERSATION = 2
_SNIPPET_BEFORE = 40
_SNIPPET_LEN = 160


def _like_pattern(q: str) -> str:
    return "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def _snippet(fragment: str, cut_before: bool, cut_after: bool) -> str:
    """Whitespace-collapsed window around the match, with ellipses where cut.
    Plain text — the client highlights; nothing here is ever HTML."""
    text = " ".join(fragment.split())
    return ("…" if cut_before else "") + text + ("…" if cut_after else "")


# An event row's head sent with a search hit: its first two lines (the
# bracketed head, and a reminder's note), enough for the client's label.
_EVENT_HEAD_CHARS = 300


async def search_conversations(user_id: Optional[str], q: str, limit: int = 30,
                               project_id: Optional[str] = None) -> List[Dict[str, Any]]:
    """Conversations whose title, user questions or final answers contain `q`.

    Deliberately NOT segments (thinking + tool output): ~100x the text, and
    mostly fetched web pages that match everything. LIKE, not FTS: measured
    at ~1 ms on real data (and ~0.1 s at 100x), and FTS5's trigram tokenizer
    cannot match the two-character Chinese words people search most.
    LIKE / lower() fold ASCII case only — consistently, so positions agree.

    Returns [{conversation_id, title, updated_at, pinned, project_id, archived,
    title_hit, kind, task_status, hits: [{role, snippet, turn}]}]: title hits
    first, then most recent. `kind` is mainline / task / chat; an event
    turn's hit adds `source`, `head` and `match_in_head`.
    `turn` is the 0-based index of the user message that opened the hit's
    turn — the client scrolls to it (it holds no DB message ids).
    """
    q = (q or "").strip()[:SEARCH_QUERY_MAX_CHARS]
    if not q:
        return []
    pattern = _like_pattern(q)
    scope, scope_args = "c.user_id IS ? AND ", (user_id,)
    if project_id:
        scope, scope_args = scope + "c.project_id = ? AND ", (*scope_args, project_id)
    async with _connect() as db:
        cursor = await db.execute(
            f"""SELECT h.conversation_id, h.role, h.frag, h.start, h.total,
                       (SELECT COUNT(*) FROM messages u
                         WHERE u.conversation_id = h.conversation_id AND u.role = 'user'
                           AND u.id <= h.id) - 1 AS turn,
                       h.source, h.head, h.pos
                  FROM (SELECT m.id, m.conversation_id, m.role, m.source,
                               CASE WHEN m.source = 'event' THEN substr(m.content, 1, {_EVENT_HEAD_CHARS}) END AS head,
                               MAX(instr(lower(m.content), lower(?)) - {_SNIPPET_BEFORE}, 1) AS start,
                               length(m.content) AS total,
                               substr(m.content,
                                      MAX(instr(lower(m.content), lower(?)) - {_SNIPPET_BEFORE}, 1),
                                      {_SNIPPET_LEN}) AS frag,
                               instr(lower(m.content), lower(?)) AS pos,
                               ROW_NUMBER() OVER (PARTITION BY m.conversation_id ORDER BY m.id DESC) AS rn
                          FROM messages m JOIN conversations c ON c.id = m.conversation_id
                         WHERE {scope}m.role IN ('user', 'assistant')
                           AND m.content LIKE ? ESCAPE '\\') h
                 WHERE h.rn <= ?""",
            (q, q, q, *scope_args, pattern, SEARCH_HITS_PER_CONVERSATION),
        )
        hit_rows = await cursor.fetchall()
        cursor = await db.execute(
            f"SELECT c.id FROM conversations c WHERE {scope}c.title LIKE ? ESCAPE '\\'",
            (*scope_args, pattern),
        )
        title_ids = {r[0] for r in await cursor.fetchall()}

        hits: Dict[str, List[Dict[str, Any]]] = {}
        for conv_id, role, frag, start, total, turn, source, head, pos in hit_rows:
            hit = {
                "role": role,
                "snippet": _snippet(frag or "", start > 1, start - 1 + len(frag or "") < total),
                "turn": max(int(turn), 0),
            }
            if source == "event" and role == "user":
                # A Javis event turn (javis.md §P3.31): the client shows its
                # label (from the head), not the text written for the model,
                # and the snippet only when the match is past the head.
                lines = (head or "").split("\n")[:2]
                hit.update(source="event", head="\n".join(lines),
                           match_in_head=0 < pos <= len("\n".join(lines)))
            hits.setdefault(conv_id, []).append(hit)
        ids = title_ids | set(hits)
        if not ids:
            return []
        # What kind of conversation each one is (javis.md §P3.31): a main
        # line, a Javis task (with its status), or an independent chat.
        cursor = await db.execute(
            f"""SELECT c.id, c.title, c.pinned, c.updated_at, c.project_id, c.archived_at,
                       t.status,
                       EXISTS (SELECT 1 FROM javis_state s WHERE s.key LIKE 'mainline:%' AND s.value = c.id)
                  FROM conversations c LEFT JOIN javis_tasks t ON t.id = c.javis_task_id
                 WHERE c.id IN ({','.join('?' * len(ids))})""",
            tuple(ids),
        )
        convs = await cursor.fetchall()

    results = [{
        "conversation_id": cid, "title": title, "pinned": bool(pinned), "updated_at": updated_at,
        "project_id": project_id, "archived": bool(archived_at),
        "title_hit": cid in title_ids,
        "kind": "mainline" if is_main else ("task" if task_status else "chat"),
        "task_status": task_status,
        # Newest row first from the window — show them in reading order.
        "hits": sorted(hits.get(cid, []), key=lambda h: (h["turn"], h["role"] != "user")),
    } for cid, title, pinned, updated_at, project_id, archived_at, task_status, is_main in convs]
    results.sort(key=lambda r: r["updated_at"], reverse=True)
    results.sort(key=lambda r: not r["title_hit"])  # stable: title hits first
    return results[:limit]


# ============================================================================
# Projects (shared instructions + reference files for a group of conversations)
# ============================================================================

_PROJECT_SELECT = (
    "SELECT p.id, p.user_id, p.name, p.instructions, p.files_version, p.created_at, p.updated_at, "
    "(SELECT COUNT(*) FROM project_files f WHERE f.project_id = p.id) AS file_count, "
    "(SELECT COALESCE(SUM(f.size), 0) FROM project_files f WHERE f.project_id = p.id) AS files_size, "
    "(SELECT COUNT(*) FROM conversations c WHERE c.project_id = p.id) AS conversation_count "
    "FROM projects p "
)


async def create_project(user_id: Optional[str], name: str, instructions: str = "") -> Dict[str, Any]:
    project_id = _new_id()
    now = _now()
    async with _connect() as db:
        try:
            await db.execute(
                "INSERT INTO projects (id, user_id, name, instructions, files_version, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, 0, ?, ?)",
                (project_id, user_id, name, instructions, now, now),
            )
        except aiosqlite.IntegrityError:
            raise UnknownUserError(user_id)
        await db.commit()
    return await get_project(project_id)


async def get_project(project_id: str) -> Optional[Dict[str, Any]]:
    async with _connect() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(_PROJECT_SELECT + "WHERE p.id = ?", (project_id,))
        row = await cursor.fetchone()
    return dict(row) if row else None


async def list_projects(user_id: Optional[str] = None) -> List[Dict[str, Any]]:
    """A user's projects (None: the owner-less ones), newest activity first."""
    async with _connect() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            _PROJECT_SELECT + "WHERE p.user_id IS ? ORDER BY p.updated_at DESC", (user_id,))
        rows = await cursor.fetchall()
    return [dict(r) for r in rows]


async def update_project(project_id: str, name: Optional[str] = None,
                         instructions: Optional[str] = None) -> Optional[Dict[str, Any]]:
    sets, args = [], []
    if name is not None:
        sets.append("name = ?")
        args.append(name)
    if instructions is not None:
        sets.append("instructions = ?")
        args.append(instructions)
    if sets:
        async with _connect() as db:
            await db.execute(
                f"UPDATE projects SET {', '.join(sets)}, updated_at = ? WHERE id = ?",
                (*args, _now(), project_id),
            )
            await db.commit()
    return await get_project(project_id)


async def delete_project(project_id: str) -> bool:
    """Delete a project and its file rows. Its conversations stay — the FK's
    ON DELETE SET NULL moves them back to the plain list. The caller removes
    the files on disk."""
    async with _connect() as db:
        cursor = await db.execute("DELETE FROM projects WHERE id = ?", (project_id,))
        await db.commit()
        return cursor.rowcount > 0


_PF_COLUMNS = ("id, project_id, name, stored_name, size, created_at, "
               "source_conversation_id, source_path, source_url")


async def list_project_files(project_id: str) -> List[Dict[str, Any]]:
    async with _connect() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            f"SELECT {_PF_COLUMNS} FROM project_files "
            "WHERE project_id = ? ORDER BY name COLLATE NOCASE",
            (project_id,),
        )
        rows = await cursor.fetchall()
    return [dict(r) for r in rows]


async def get_project_file(file_id: str) -> Optional[Dict[str, Any]]:
    async with _connect() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            f"SELECT {_PF_COLUMNS} FROM project_files WHERE id = ?",
            (file_id,),
        )
        row = await cursor.fetchone()
    return dict(row) if row else None


async def put_project_file(project_id: str, name: str, stored_name: str,
                           size: int, source: Optional[Dict[str, str]] = None) -> tuple:
    """Add a file, replacing a same-named one. Returns (file row, replaced
    row or None) — the caller deletes the replaced file from disk. Bumps the
    project's files_version (the bundle cache key) and updated_at.

    `source` ({conversation_id, path, url}) records the conversation output
    the file was copied from; None (an upload) clears any earlier one."""
    file_id = _new_id()
    now = _now()
    src = source or {}
    async with _connect() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            f"SELECT {_PF_COLUMNS} FROM project_files WHERE project_id = ? AND name = ?",
            (project_id, name),
        )
        old = await cursor.fetchone()
        if old:
            await db.execute("DELETE FROM project_files WHERE id = ?", (old["id"],))
        await db.execute(
            f"INSERT INTO project_files ({_PF_COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (file_id, project_id, name, stored_name, size, now,
             src.get("conversation_id"), src.get("path"), src.get("url")),
        )
        await db.execute(
            "UPDATE projects SET files_version = files_version + 1, updated_at = ? WHERE id = ?",
            (now, project_id),
        )
        await db.commit()
    return ({"id": file_id, "project_id": project_id, "name": name, "stored_name": stored_name,
             "size": size, "created_at": now, "source_conversation_id": src.get("conversation_id"),
             "source_path": src.get("path"), "source_url": src.get("url")},
            dict(old) if old else None)


async def delete_project_file(file_id: str) -> Optional[Dict[str, Any]]:
    """Delete a file row; returns it (for disk cleanup) or None."""
    row = await get_project_file(file_id)
    if not row:
        return None
    async with _connect() as db:
        await db.execute("DELETE FROM project_files WHERE id = ?", (file_id,))
        await db.execute(
            "UPDATE projects SET files_version = files_version + 1, updated_at = ? WHERE id = ?",
            (_now(), row["project_id"]),
        )
        await db.commit()
    return row


async def list_project_output_rows(project_id: str, limit: int = 2000) -> List[Dict[str, Any]]:
    """Assistant rows carrying result files in the project's conversations,
    newest first: [{message_id, conversation_id, title, files_url (dict),
    created_at, turn}]. `turn` is the 0-based user-message index the row
    answers (same rule as search). The caller filters paths and dedupes."""
    async with _connect() as db:
        cursor = await db.execute(
            """SELECT m.id, m.conversation_id, c.title, m.files_url, m.created_at,
                      (SELECT COUNT(*) FROM messages u
                        WHERE u.conversation_id = m.conversation_id AND u.role = 'user'
                          AND u.id < m.id) - 1 AS turn
                 FROM messages m JOIN conversations c ON c.id = m.conversation_id
                WHERE c.project_id = ? AND m.role = 'assistant'
                  AND m.files_url NOT IN ('', '{}', 'null')
                ORDER BY m.id DESC LIMIT ?""",
            (project_id, limit),
        )
        rows = await cursor.fetchall()
    out = []
    for mid, cid, title, files_url, created_at, turn in rows:
        try:
            files = json.loads(files_url or "{}")
        except (json.JSONDecodeError, TypeError):
            continue
        if isinstance(files, dict) and files:
            out.append({"message_id": mid, "conversation_id": cid, "title": title or "",
                        "files_url": files, "created_at": created_at, "turn": max(int(turn), 0)})
    return out


async def output_sources(conv_ids: List[str]) -> tuple:
    """For project files copied from outputs: ({conv_id: title},
    {(conv_id, path): newest url}) over the given conversations."""
    ids = sorted({c for c in conv_ids if c})
    if not ids:
        return {}, {}
    marks = ",".join("?" * len(ids))
    async with _connect() as db:
        cursor = await db.execute(f"SELECT id, title FROM conversations WHERE id IN ({marks})", ids)
        titles = {cid: title or "" for cid, title in await cursor.fetchall()}
        cursor = await db.execute(
            f"SELECT conversation_id, files_url FROM messages WHERE role = 'assistant' "
            f"AND conversation_id IN ({marks}) AND files_url NOT IN ('', '{{}}', 'null') ORDER BY id ASC",
            ids,
        )
        rows = await cursor.fetchall()
    latest: Dict[tuple, str] = {}
    for cid, files_url in rows:
        try:
            files = json.loads(files_url or "{}")
        except (json.JSONDecodeError, TypeError):
            continue
        if isinstance(files, dict):
            for path, url in files.items():
                if url:
                    latest[(cid, path)] = url  # ascending ids: the newest wins
    return titles, latest


async def find_conversation_output(conv_id: str, path: str, url: str) -> Optional[Dict[str, Any]]:
    """The assistant row of `conv_id` whose files_url maps `path` to exactly
    `url` (newest first), as {message_id, created_at, url} — or None. This is
    how a client-named output is verified: the URL must be one this
    conversation really produced, it is never fetched as given."""
    async with _connect() as db:
        cursor = await db.execute(
            "SELECT id, files_url, created_at FROM messages "
            "WHERE conversation_id = ? AND role = 'assistant' ORDER BY id DESC",
            (conv_id,),
        )
        rows = await cursor.fetchall()
    for mid, files_url, created_at in rows:
        try:
            files = json.loads(files_url or "{}")
        except (json.JSONDecodeError, TypeError):
            continue
        if isinstance(files, dict) and files.get(path) == url:
            return {"message_id": mid, "created_at": created_at, "url": url}
    return None


# ============================================================================
# Shares (public share pages, owned + revocable)
# ============================================================================


# Everything but `snapshot`, which can run to megabytes and is only ever needed
# by the public page (get_share_snapshot).
_SHARE_COLUMNS = ("token, user_id, conversation_id, scope, turn, title, url, storage, "
                  "include_process, created_at, updated_at")


async def find_share(conversation_id: str, scope: str, turn: Optional[int]) -> Optional[Dict[str, Any]]:
    """The existing share of this conversation (and turn) — re-sharing updates
    it in place instead of minting another public link."""
    async with _connect() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            f"SELECT {_SHARE_COLUMNS} FROM shares WHERE conversation_id = ? AND scope = ? AND turn IS ?",
            (conversation_id, scope, turn),
        )
        row = await cursor.fetchone()
    return dict(row) if row else None


async def create_share(token: str, user_id: Optional[str], conversation_id: Optional[str],
                       scope: str, turn: Optional[int], title: str, url: str,
                       storage: str, snapshot: Optional[str] = None,
                       include_process: bool = False) -> Dict[str, Any]:
    now = _now()
    async with _connect() as db:
        await db.execute(
            "INSERT INTO shares (token, user_id, conversation_id, scope, turn, title, url, storage, "
            "snapshot, include_process, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (token, user_id, conversation_id, scope, turn, title, url, storage,
             snapshot, int(include_process), now, now),
        )
        await db.commit()
    return await get_share(token)


async def refresh_share(token: str, title: str, url: str, storage: str,
                        snapshot: Optional[str] = None, include_process: bool = False) -> Optional[Dict[str, Any]]:
    async with _connect() as db:
        await db.execute(
            "UPDATE shares SET title = ?, url = ?, storage = ?, snapshot = ?, include_process = ?, "
            "updated_at = ? WHERE token = ?",
            (title, url, storage, snapshot, int(include_process), _now(), token),
        )
        await db.commit()
    return await get_share(token)


async def get_share(token: str) -> Optional[Dict[str, Any]]:
    async with _connect() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(f"SELECT {_SHARE_COLUMNS} FROM shares WHERE token = ?", (token,))
        row = await cursor.fetchone()
    return dict(row) if row else None


async def get_share_snapshot(token: str) -> Optional[Dict[str, Any]]:
    """What the public page needs, snapshot included."""
    async with _connect() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            "SELECT user_id, scope, turn, title, include_process, updated_at, snapshot "
            "FROM shares WHERE token = ?",
            (token,),
        )
        row = await cursor.fetchone()
    return dict(row) if row else None


async def _select_shares(where: str, arg: Optional[str]) -> List[Dict[str, Any]]:
    async with _connect() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            f"SELECT {_SHARE_COLUMNS} FROM shares WHERE {where} ORDER BY updated_at DESC", (arg,))
        rows = await cursor.fetchall()
    return [dict(r) for r in rows]


async def list_shares(user_id: Optional[str]) -> List[Dict[str, Any]]:
    """A user's shares (None: the owner-less ones), newest first."""
    return await _select_shares("user_id IS ?", user_id)


async def shares_of_conversation(conversation_id: str) -> List[Dict[str, Any]]:
    """A conversation's shares, newest first. The caller has checked who owns it."""
    return await _select_shares("conversation_id = ?", conversation_id)


async def delete_share(token: str) -> bool:
    async with _connect() as db:
        cursor = await db.execute("DELETE FROM shares WHERE token = ?", (token,))
        await db.commit()
        return cursor.rowcount > 0


async def add_message(
    conv_id: str,
    role: str,
    content: str,
    segments: str = "[]",
    files_url: str = "{}",
    pics_url: str = "[]",
    search_count: Optional[int] = None,
    processing_time: Optional[float] = None,
    token_usage: Optional[str] = None,
    error: Optional[str] = None,
    source: Optional[str] = None,
    skills: Optional[str] = None,
    uploads: Optional[str] = None,
) -> Dict[str, Any]:
    """Insert a message and return it as a dict.

    token_usage is a JSON string ({prompt_tokens, completion_tokens,
    total_tokens, cached_tokens, image_tokens}) or None when the run reported
    no usage. `error` is set for a turn that failed (see the messages.error
    migration). `source` is 'scheduled' for a user row a scheduled task
    fired, None when the user typed it. `skills` is the JSON list of skill
    names the user picked for the turn (user rows only), None for none.
    `uploads` is the JSON list of the turn's host-side upload names (user
    rows only); it is left out of the returned dict, like out of get_messages.
    """
    now = _now()
    async with _connect() as db:
        cursor = await db.execute(
            """INSERT INTO messages
               (conversation_id, role, content, segments, files_url, pics_url,
                search_count, processing_time, token_usage, error, source, skills, uploads, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (conv_id, role, content, segments, files_url, pics_url,
             search_count, processing_time, token_usage, error, source, skills, uploads, now),
        )
        await db.commit()
        msg_id = cursor.lastrowid
    return {
        "id": msg_id,
        "conversation_id": conv_id,
        "role": role,
        "content": content,
        "segments": segments,
        "files_url": files_url,
        "pics_url": pics_url,
        "search_count": search_count,
        "processing_time": processing_time,
        "token_usage": token_usage,
        "error": error,
        "source": source,
        "skills": skills,
        "created_at": now,
    }


async def get_messages(conv_id: str) -> List[Dict[str, Any]]:
    """Return all messages for a conversation ordered by id ASC."""
    async with _connect() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            """SELECT id, conversation_id, role, content, segments, files_url, pics_url,
                      search_count, processing_time, token_usage, error, source, skills, created_at
               FROM messages WHERE conversation_id = ? ORDER BY id ASC""",
            (conv_id,),
        )
        rows = await cursor.fetchall()
    return [dict(r) for r in rows]


_MESSAGE_COLUMNS = ("id, conversation_id, role, content, segments, files_url, pics_url, "
                    "search_count, processing_time, token_usage, error, source, skills, created_at")


async def get_messages_page(conv_id: str, *, turns: Optional[int] = None, before: Optional[int] = None,
                            after: Optional[int] = None) -> List[Dict[str, Any]]:
    """Part of a conversation, oldest first. `after`: the rows after that id.
    Otherwise the last `turns` turns (a turn starts at a user row) before
    `before` — every earlier row when there are no more turns than that."""
    async with _connect() as db:
        db.row_factory = aiosqlite.Row
        if after is not None:
            cursor = await db.execute(
                f"SELECT {_MESSAGE_COLUMNS} FROM messages WHERE conversation_id = ? AND id > ? ORDER BY id ASC",
                (conv_id, after))
            return [dict(r) for r in await cursor.fetchall()]
        upper = before if before is not None else 2 ** 62
        start = 0
        if turns is not None:
            if turns <= 0:
                return []
            cursor = await db.execute(
                "SELECT id FROM messages WHERE conversation_id = ? AND role = 'user' AND id < ? "
                "ORDER BY id DESC LIMIT 1 OFFSET ?", (conv_id, upper, turns - 1))
            row = await cursor.fetchone()
            # Fewer turns than that: everything before `before`.
            start = row["id"] if row else 0
        cursor = await db.execute(
            f"SELECT {_MESSAGE_COLUMNS} FROM messages WHERE conversation_id = ? AND id >= ? AND id < ? "
            "ORDER BY id ASC", (conv_id, start, upper))
        return [dict(r) for r in await cursor.fetchall()]


async def get_turn_index(conv_id: str, before: int) -> List[Dict[str, Any]]:
    """The questions before message `before`, oldest first: what the turn
    outline lists for the turns a page has not loaded."""
    async with _connect() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            "SELECT id, content, source, created_at FROM messages "
            "WHERE conversation_id = ? AND role = 'user' AND id < ? ORDER BY id ASC", (conv_id, before))
        return [dict(r) for r in await cursor.fetchall()]


async def get_message_segments(conv_id: str, message_id: int) -> Optional[str]:
    """One message's stored segments (None: no such message here)."""
    async with _connect() as db:
        cursor = await db.execute(
            "SELECT segments FROM messages WHERE conversation_id = ? AND id = ?", (conv_id, message_id))
        row = await cursor.fetchone()
    return row[0] if row else None


async def message_exists(conv_id: str, message_id: int) -> bool:
    async with _connect() as db:
        cursor = await db.execute(
            "SELECT 1 FROM messages WHERE conversation_id = ? AND id = ?", (conv_id, message_id))
        return await cursor.fetchone() is not None


async def get_history_rows(conv_id: str) -> List[Dict[str, Any]]:
    """Every row without its process: what a turn's history and the
    conversation's result files are rebuilt from (routers.common._server_history)."""
    async with _connect() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            "SELECT id, role, content, files_url, error FROM messages "
            "WHERE conversation_id = ? ORDER BY id ASC", (conv_id,))
        return [dict(r) for r in await cursor.fetchall()]


async def save_turn_checkpoint(cp_id: str, conv_id: str, segments: str, token_usage: Optional[str],
                               processing_time: Optional[float]) -> None:
    async with _connect() as db:
        await db.execute(
            "INSERT INTO turn_checkpoints (id, conversation_id, segments, token_usage, processing_time, "
            "after_message_id, updated_at) VALUES (?, ?, ?, ?, ?, "
            "(SELECT MAX(id) FROM messages WHERE conversation_id = ?), ?) "
            "ON CONFLICT(id) DO UPDATE SET segments = excluded.segments, token_usage = excluded.token_usage, "
            "processing_time = excluded.processing_time, updated_at = excluded.updated_at",
            (cp_id, conv_id, segments, token_usage, processing_time, conv_id, _now()))
        await db.commit()


async def delete_turn_checkpoint(cp_id: str) -> None:
    async with _connect() as db:
        await db.execute("DELETE FROM turn_checkpoints WHERE id = ?", (cp_id,))
        await db.commit()


async def settle_turn_checkpoint(cp_id: str, conv_id: str, error: str, segments: str,
                                 token_usage: Optional[str], processing_time: Optional[float]) -> None:
    """One transaction: the checkpoint becomes an assistant row."""
    async with _connect() as db:
        await db.execute("DELETE FROM turn_checkpoints WHERE id = ?", (cp_id,))
        await db.execute(
            "INSERT INTO messages (conversation_id, role, content, segments, token_usage, processing_time, "
            "error, created_at) VALUES (?, 'assistant', '', ?, ?, ?, ?, ?)",
            (conv_id, segments, token_usage, processing_time, error, _now()))
        await db.commit()


async def list_turn_checkpoints() -> List[Dict[str, Any]]:
    async with _connect() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute("SELECT id, conversation_id FROM turn_checkpoints ORDER BY updated_at")
        return [dict(r) for r in await cursor.fetchall()]


async def recover_turn_checkpoint(cp_id: str, error: str) -> bool:
    """A dead process's checkpoint becomes a message, unless its turn's own
    row made it (the process died between the two)."""
    async with _connect() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute("SELECT * FROM turn_checkpoints WHERE id = ?", (cp_id,))
        cp = await cursor.fetchone()
        if cp is None:
            return False
        cursor = await db.execute(
            "SELECT 1 FROM messages WHERE conversation_id = ? AND id > ? LIMIT 1",
            (cp["conversation_id"], cp["after_message_id"] or 0))
        kept = await cursor.fetchone() is None
        await db.execute("DELETE FROM turn_checkpoints WHERE id = ?", (cp_id,))
        if kept:
            await db.execute(
                "INSERT INTO messages (conversation_id, role, content, segments, token_usage, processing_time, "
                "error, created_at) VALUES (?, 'assistant', '', ?, ?, ?, ?, ?)",
                (cp["conversation_id"], cp["segments"], cp["token_usage"], cp["processing_time"], error, _now()))
        await db.commit()
        return kept


async def prepare_retry(conv_id: str, question: str) -> bool:
    """Make a retried turn land exactly once. Returns True when the user row
    for `question` still has to be inserted.

    `retry: true` from the client is only a hint: it assumed the failed
    attempt's user row was already persisted, which is false whenever the
    attempt never reached the server (upload failure, network error) or was
    rejected before persisting (409) — trusting it lost the question for good.
    So: drop the failed attempt's assistant rows (flagged with `error`) that
    follow the last user row, then skip the insert only when that last row
    really is this question.
    """
    async with _connect() as db:
        cursor = await db.execute(
            "SELECT id, content FROM messages WHERE conversation_id = ? AND role = 'user' "
            "ORDER BY id DESC LIMIT 1",
            (conv_id,),
        )
        last_user = await cursor.fetchone()
        if last_user is not None:
            await db.execute(
                "DELETE FROM messages WHERE conversation_id = ? AND id > ? "
                "AND role = 'assistant' AND error IS NOT NULL",
                (conv_id, last_user[0]),
            )
            await db.commit()
        cursor = await db.execute(
            "SELECT role, content FROM messages WHERE conversation_id = ? ORDER BY id DESC LIMIT 1",
            (conv_id,),
        )
        last = await cursor.fetchone()
    return not (last is not None and last[0] == "user" and last[1] == question)


async def find_replace_target(conv_id: str, original: str, question: str) -> Optional[Dict[str, Any]]:
    """The last turn that an edited question replaces, or None when the
    conversation moved on (another tab, a scheduled run) and it is not last.

    `mode` is "replace" when the last user row is still `original`: that row
    and everything after it go (delete_turn), the new question is inserted.
    It is "retry" when the last user row already is `question`: an earlier
    attempt replaced it and then failed, so this is a plain retry
    (prepare_retry). The row's `files_url` and `uploads` let the caller send
    the same attachments again; `first` says no earlier turn exists.
    """
    async with _connect() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            "SELECT id, content, files_url, uploads FROM messages "
            "WHERE conversation_id = ? AND role = 'user' ORDER BY id DESC LIMIT 1",
            (conv_id,),
        )
        row = await cursor.fetchone()
        if row is None:
            return None
        cursor = await db.execute(
            "SELECT 1 FROM messages WHERE conversation_id = ? AND role = 'user' AND id < ? LIMIT 1",
            (conv_id, row["id"]),
        )
        first = await cursor.fetchone() is None
    if row["content"] == original:
        return {**dict(row), "mode": "replace", "first": first}
    if row["content"] == question:
        return {**dict(row), "mode": "retry", "first": first}
    return None


async def delete_turn(conv_id: str, user_row_id: int) -> int:
    """Delete a turn: its user row and every row after it. Returns the count.
    The usage ledger is a separate table, so the tokens it cost still count."""
    async with _connect() as db:
        cursor = await db.execute(
            "DELETE FROM messages WHERE conversation_id = ? AND id >= ?",
            (conv_id, user_row_id),
        )
        await db.commit()
        return cursor.rowcount


async def get_snapshot_keys(conv_id: str) -> List[str]:
    """Current snapshot keys (newest first), read fresh from the DB."""
    conv = await get_conversation(conv_id)
    if not conv:
        return []
    try:
        return [k for k in json.loads(conv.get("snapshot_keys") or "[]") if isinstance(k, str)]
    except (json.JSONDecodeError, TypeError):
        return []


async def get_desktop_snapshot_keys(conv_id: str) -> List[str]:
    """Desktop-sandbox snapshot keys (newest first) — the browser session."""
    conv = await get_conversation(conv_id)
    if not conv:
        return []
    try:
        return [k for k in json.loads(conv.get("desktop_snapshot_keys") or "[]")
                if isinstance(k, str)]
    except (json.JSONDecodeError, TypeError):
        return []


async def update_conversation_desktop_snapshot(conv_id: str, keys_json: str) -> None:
    async with _connect() as db:
        await db.execute(
            "UPDATE conversations SET desktop_snapshot_keys = ? WHERE id = ?",
            (keys_json, conv_id),
        )
        await db.commit()


async def all_referenced_snapshot_keys() -> set:
    """Union of every snapshot key any conversation still references (code +
    desktop columns). The startup audit's definition of "not an orphan": any
    snapshot object outside this set was left behind by a failed GC and is
    safe to delete."""
    async with _connect() as db:
        cursor = await db.execute(
            "SELECT snapshot_keys, desktop_snapshot_keys, workspace_backup_key FROM conversations")
        rows = await cursor.fetchall()
    out: set = set()
    for sk, dk, bk in rows:
        for col in (sk, dk):
            try:
                out.update(k for k in json.loads(col or "[]") if isinstance(k, str))
            except (json.JSONDecodeError, TypeError):
                pass
        if bk:
            out.add(bk)   # a paused e2b workspace's backup (§P3.27 P3)
    return out


async def set_workspace_backup(conv_id: str, key: str, sig: str) -> Optional[str]:
    """Record a new workspace backup; returns the one it replaces (to GC)."""
    async with _connect() as db:
        cursor = await db.execute("SELECT workspace_backup_key FROM conversations WHERE id = ?", (conv_id,))
        row = await cursor.fetchone()
        if row is None:
            return None
        await db.execute(
            "UPDATE conversations SET workspace_backup_key = ?, workspace_backup_at = ?, workspace_backup_sig = ? "
            "WHERE id = ?", (key, _now(), sig, conv_id))
        await db.commit()
        return row[0]


async def e2b_workspace_conversations() -> List[Dict[str, Any]]:
    """Conversations whose newest snapshot key names a paused e2b sandbox,
    with what housekeeping needs (javis.md §P3.27 P3)."""
    async with _connect() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            "SELECT id, user_id, updated_at, snapshot_keys, snapshot_manifest, workspace_backup_key, "
            "workspace_backup_at, workspace_backup_sig FROM conversations WHERE snapshot_keys LIKE '[\"e2bsbx/%'")
        return [dict(r) for r in await cursor.fetchall()]


async def add_pending_snapshot_gc(keys: List[str]) -> None:
    """Remember snapshot objects whose deletion failed, for the audit to retry."""
    if not keys:
        return
    now = datetime.now(timezone.utc).isoformat()
    async with _connect() as db:
        await db.executemany(
            "INSERT OR IGNORE INTO snapshot_gc_pending (key, created_at) VALUES (?, ?)",
            [(k, now) for k in keys],
        )
        await db.commit()


async def remove_pending_snapshot_gc(keys: List[str]) -> None:
    if not keys:
        return
    async with _connect() as db:
        await db.executemany(
            "DELETE FROM snapshot_gc_pending WHERE key = ?", [(k,) for k in keys])
        await db.commit()


async def snapshot_audit_state() -> Dict[str, set]:
    """Everything the startup audit needs to tell OUR orphans from objects it
    must not touch: referenced keys, this DB's conversation ids, and the keys
    whose GC failed earlier."""
    async with _connect() as db:
        cursor = await db.execute("SELECT id FROM conversations")
        convs = {r[0] for r in await cursor.fetchall()}
        cursor = await db.execute("SELECT key FROM snapshot_gc_pending")
        pending = {r[0] for r in await cursor.fetchall()}
    return {
        "referenced": await all_referenced_snapshot_keys(),
        "conversations": convs,
        "pending": pending,
    }


# ============================================================================
# Context compaction log
# ============================================================================


async def add_compaction(
    conversation_id: Optional[str],
    mode: str,
    rounds: int,
    before_tokens: int,
    after_tokens: int,
    note: str = "",
    error: Optional[str] = None,
    meta: Optional[Dict[str, Any]] = None,
) -> int:
    """Record one compaction of the agent's context. Returns the row id, which
    rides the `context_compacted` SSE event and the persisted segment so the
    frontend can fetch the note on demand.

    `conversation_id` is None for runs without one (API-key callers); such
    rows are kept — they are the only durable trace of those compactions —
    and the init_db orphan purge leaves them alone.
    """
    async with _connect() as db:
        cursor = await db.execute(
            "INSERT INTO context_compactions "
            "(conversation_id, created_at, mode, rounds, before_tokens, "
            " after_tokens, note, error, meta) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (conversation_id, _now(), mode, rounds, before_tokens, after_tokens,
             note, error, json.dumps(meta or {}, ensure_ascii=False)),
        )
        await db.commit()
        return cursor.lastrowid


async def get_compaction(conversation_id: str, compaction_id: int) -> Optional[Dict[str, Any]]:
    """One compaction WITH its note text. Scoped by conversation_id, so the
    endpoint's ownership check on the conversation is sufficient."""
    async with _connect() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            "SELECT * FROM context_compactions WHERE id = ? AND conversation_id = ?",
            (compaction_id, conversation_id),
        )
        row = await cursor.fetchone()
    return dict(row) if row else None


async def save_subagent_trace(trace_id: str, conversation_id: str, tool_index: Optional[int],
                              events: List[Dict[str, Any]]) -> None:
    """Store (or replace) one tool call's sub-agent trajectory."""
    async with _connect() as db:
        await db.execute(
            "INSERT OR REPLACE INTO subagent_traces "
            "(id, conversation_id, tool_index, created_at, events) VALUES (?, ?, ?, ?, ?)",
            (trace_id, conversation_id, tool_index, _now(),
             json.dumps(events, ensure_ascii=False)),
        )
        await db.commit()


async def get_subagent_trace(conversation_id: str, trace_id: str) -> Optional[Dict[str, Any]]:
    """One trajectory, scoped by conversation_id (the endpoint's ownership
    check on the conversation is then sufficient)."""
    async with _connect() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            "SELECT id, tool_index, events FROM subagent_traces "
            "WHERE id = ? AND conversation_id = ?",
            (trace_id, conversation_id),
        )
        row = await cursor.fetchone()
    if not row:
        return None
    try:
        events = json.loads(row["events"])
    except ValueError:
        events = []
    return {"id": row["id"], "tool_index": row["tool_index"], "events": events}


async def list_compactions(conversation_id: str, limit: int = 100) -> List[Dict[str, Any]]:
    """Compaction history of a conversation: metadata only (`note_chars`
    instead of the note body) — this is the tuning/forensics view, newest
    first."""
    async with _connect() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            "SELECT id, created_at, mode, rounds, before_tokens, after_tokens, "
            "length(note) AS note_chars, error, meta FROM context_compactions "
            "WHERE conversation_id = ? ORDER BY id DESC LIMIT ?",
            (conversation_id, limit),
        )
        rows = await cursor.fetchall()
    return [dict(r) for r in rows]


# ============================================================================
# Scheduled tasks (定时任务)
# ============================================================================

_TASK_COLUMNS = (
    "id, user_id, name, prompt, schedule, timezone, conversation_mode, "
    "conversation_id, enabled, next_run_at, last_run_at, last_status, "
    "consecutive_failures, disabled_reason, created_at, updated_at, project_id, skills, connectors, "
    "created_by, origin_conversation_id, origin_proposal_id"
)
# Whitelist for update_scheduled_task — the column names are interpolated.
_TASK_UPDATABLE = {
    "name", "prompt", "schedule", "timezone", "conversation_mode",
    "conversation_id", "enabled", "next_run_at", "consecutive_failures",
    "disabled_reason", "project_id", "skills", "connectors",
}


def _task_row(row) -> Dict[str, Any]:
    d = dict(row)
    d["enabled"] = bool(d.get("enabled", 0))
    try:
        d["schedule"] = json.loads(d.get("schedule") or "{}")
    except (json.JSONDecodeError, TypeError):
        d["schedule"] = {}
    for key in ("skills", "connectors"):
        try:
            names = json.loads(d.get(key) or "[]")
        except (json.JSONDecodeError, TypeError):
            names = []
        d[key] = [n for n in names if isinstance(n, str)] if isinstance(names, list) else []
    return d


async def create_scheduled_task(
    user_id: Optional[str], name: str, prompt: str, schedule: Dict[str, Any],
    timezone_name: str, conversation_mode: str, enabled: bool,
    next_run_at: Optional[str], project_id: Optional[str] = None,
    skills: Optional[List[str]] = None,
    connectors: Optional[List[str]] = None,
    created_by: Optional[str] = None,
    origin_conversation_id: Optional[str] = None,
    origin_proposal_id: Optional[str] = None,
) -> Dict[str, Any]:
    task_id = _new_id()
    now = _now()
    async with _connect() as db:
        try:
            await db.execute(
                f"INSERT INTO scheduled_tasks ({_TASK_COLUMNS}) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, NULL, NULL, 0, NULL, ?, ?, ?, ?, ?, ?, ?, ?)",
                (task_id, user_id, name, prompt, json.dumps(schedule, ensure_ascii=False),
                 timezone_name, conversation_mode, 1 if enabled else 0, next_run_at, now, now,
                 project_id, json.dumps(skills or []), json.dumps(connectors or []), created_by,
                 origin_conversation_id, origin_proposal_id),
            )
        except aiosqlite.IntegrityError:
            raise UnknownUserError(user_id)
        await db.commit()
    return await get_scheduled_task(task_id)


async def get_scheduled_task(task_id: str) -> Optional[Dict[str, Any]]:
    async with _connect() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            f"SELECT {_TASK_COLUMNS} FROM scheduled_tasks WHERE id = ?", (task_id,))
        row = await cursor.fetchone()
    return _task_row(row) if row else None


async def list_scheduled_tasks(user_id: Optional[str] = None,
                               project_id: Optional[str] = None) -> List[Dict[str, Any]]:
    """A user's tasks (None: the owner-less ones), optionally only those of one project."""
    where, args = ["user_id IS ?"], [user_id]
    if project_id:
        where.append("project_id = ?")
        args.append(project_id)
    clause = f"WHERE {' AND '.join(where)} "
    async with _connect() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            f"SELECT {_TASK_COLUMNS} FROM scheduled_tasks {clause}ORDER BY created_at DESC", args)
        rows = await cursor.fetchall()
    return [_task_row(r) for r in rows]


async def scheduled_task_from_proposal(user_id: Optional[str], proposal_id: str) -> Optional[Dict[str, Any]]:
    """The caller's task already created from this 定时任务草稿 card, if any."""
    async with _connect() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            f"SELECT {_TASK_COLUMNS} FROM scheduled_tasks WHERE origin_proposal_id = ? "
            + ("AND user_id = ?" if user_id else "AND user_id IS NULL"),
            (proposal_id, user_id) if user_id else (proposal_id,))
        row = await cursor.fetchone()
    return _task_row(row) if row else None


async def count_scheduled_tasks(user_id: Optional[str]) -> int:
    async with _connect() as db:
        if user_id:
            cursor = await db.execute(
                "SELECT COUNT(*) FROM scheduled_tasks WHERE user_id = ?", (user_id,))
        else:
            cursor = await db.execute(
                "SELECT COUNT(*) FROM scheduled_tasks WHERE user_id IS NULL")
        return (await cursor.fetchone())[0]


async def update_scheduled_task(task_id: str, touch: bool = True, **fields) -> Optional[Dict[str, Any]]:
    """Set whitelisted columns. `schedule` may be passed as a dict. `touch`
    refreshes updated_at — False for scheduler bookkeeping (advancing
    next_run_at is not a user edit)."""
    sets, args = [], []
    for k, v in fields.items():
        if k not in _TASK_UPDATABLE:
            raise ValueError(f"not updatable: {k}")
        if k == "schedule" and not isinstance(v, str):
            v = json.dumps(v, ensure_ascii=False)
        if k == "enabled":
            v = 1 if v else 0
        if k in ("skills", "connectors") and not isinstance(v, str):
            v = json.dumps(v)
        sets.append(f"{k} = ?")
        args.append(v)
    if touch:
        sets.append("updated_at = ?")
        args.append(_now())
    if sets:
        async with _connect() as db:
            await db.execute(
                f"UPDATE scheduled_tasks SET {', '.join(sets)} WHERE id = ?", (*args, task_id))
            await db.commit()
    return await get_scheduled_task(task_id)


async def delete_scheduled_task(task_id: str) -> bool:
    """Delete a task and (cascade) its run records. Its conversations are the
    user's results and stay — only their link to the task is cleared."""
    async with _connect() as db:
        await db.execute(
            "UPDATE conversations SET scheduled_task_id = NULL WHERE scheduled_task_id = ?",
            (task_id,))
        cursor = await db.execute("DELETE FROM scheduled_tasks WHERE id = ?", (task_id,))
        await db.commit()
        return cursor.rowcount > 0


async def due_scheduled_tasks(now_iso: str) -> List[Dict[str, Any]]:
    """Enabled tasks whose next fire time has come, oldest first. ISO-8601
    UTC strings with the same offset suffix compare correctly as text. A
    disabled account's tasks stay due without firing; restoring the account
    sends them through the normal misfire rule, so nothing fires in a burst."""
    async with _connect() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            f"SELECT {_TASK_COLUMNS} FROM scheduled_tasks "
            "WHERE enabled = 1 AND next_run_at IS NOT NULL AND next_run_at <= ? "
            "AND (user_id IS NULL OR user_id NOT IN "
            "(SELECT id FROM users WHERE disabled_at IS NOT NULL)) "
            "ORDER BY next_run_at ASC",
            (now_iso,))
        rows = await cursor.fetchall()
    return [_task_row(r) for r in rows]


async def earliest_next_run_at(after: Optional[str] = None) -> Optional[str]:
    """The soonest enabled fire time (strictly after `after`, if given)."""
    async with _connect() as db:
        cursor = await db.execute(
            "SELECT MIN(next_run_at) FROM scheduled_tasks "
            "WHERE enabled = 1 AND next_run_at IS NOT NULL AND next_run_at > ?",
            (after or "",))
        row = await cursor.fetchone()
    return row[0] if row else None


async def record_task_outcome(task_id: str, status: str, max_failures: int) -> Optional[Dict[str, Any]]:
    """Fold a finished run into the task: last_run_at/last_status, the
    failure streak, and the auto-pause once the streak reaches max_failures.
    `cancelled` (the user pressed stop) is neither a success nor a failure."""
    task = await get_scheduled_task(task_id)
    if not task:
        return None
    failures = task["consecutive_failures"]
    if status == "succeeded":
        failures = 0
    elif status == "failed":
        failures += 1
    fields: Dict[str, Any] = {"consecutive_failures": failures}
    if status == "failed" and failures >= max_failures and task["enabled"]:
        fields.update(enabled=False, next_run_at=None,
                      disabled_reason=f"连续 {failures} 次运行失败，已自动暂停")
    async with _connect() as db:
        await db.execute(
            "UPDATE scheduled_tasks SET last_run_at = ?, last_status = ? WHERE id = ?",
            (_now(), status, task_id))
        await db.commit()
    return await update_scheduled_task(task_id, touch=False, **fields)


_RUN_COLUMNS = (
    "id, task_id, user_id, conversation_id, trigger, status, scheduled_for, "
    "started_at, finished_at, error, answer_preview, token_usage, "
    "processing_time, read, memory_writes"
)


def _run_row(row) -> Dict[str, Any]:
    d = dict(row)
    d["read"] = bool(d.get("read", 1))
    return d


async def create_task_run(
    task_id: str, user_id: Optional[str], trigger: str, status: str = "running",
    scheduled_for: Optional[str] = None, error: Optional[str] = None,
    conversation_id: Optional[str] = None,
) -> int:
    now = _now()
    terminal = status != "running"
    async with _connect() as db:
        cursor = await db.execute(
            "INSERT INTO scheduled_task_runs (task_id, user_id, conversation_id, trigger, "
            "status, scheduled_for, started_at, finished_at, error, read) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1)",
            (task_id, user_id, conversation_id, trigger, status, scheduled_for, now,
             now if terminal else None, error),
        )
        await db.commit()
        return cursor.lastrowid


async def set_task_run_conversation(run_id: int, conversation_id: str) -> None:
    async with _connect() as db:
        await db.execute(
            "UPDATE scheduled_task_runs SET conversation_id = ? WHERE id = ?",
            (conversation_id, run_id))
        await db.commit()


async def finish_task_run(
    run_id: int, status: str, error: Optional[str] = None,
    answer_preview: Optional[str] = None, token_usage: Optional[str] = None,
    processing_time: Optional[float] = None, unread: bool = False,
    memory_writes: int = 0,
) -> None:
    async with _connect() as db:
        await db.execute(
            "UPDATE scheduled_task_runs SET status = ?, finished_at = ?, error = ?, "
            "answer_preview = ?, token_usage = ?, processing_time = ?, read = ?, "
            "memory_writes = ? WHERE id = ?",
            (status, _now(), error, answer_preview, token_usage, processing_time,
             0 if unread else 1, int(memory_writes or 0), run_id))
        await db.commit()


async def get_task_run(run_id: int) -> Optional[Dict[str, Any]]:
    async with _connect() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            f"SELECT {_RUN_COLUMNS} FROM scheduled_task_runs WHERE id = ?", (run_id,))
        row = await cursor.fetchone()
    return _run_row(row) if row else None


async def list_task_runs(task_id: str, limit: int = 50) -> List[Dict[str, Any]]:
    async with _connect() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            f"SELECT {_RUN_COLUMNS} FROM scheduled_task_runs WHERE task_id = ? "
            "ORDER BY id DESC LIMIT ?", (task_id, limit))
        rows = await cursor.fetchall()
    return [_run_row(r) for r in rows]


async def latest_task_runs(task_ids: List[str]) -> Dict[str, Dict[str, Any]]:
    """The newest run record per task (for the list view's 上次运行 line)."""
    if not task_ids:
        return {}
    marks = ",".join("?" * len(task_ids))
    async with _connect() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            f"SELECT {_RUN_COLUMNS} FROM scheduled_task_runs WHERE id IN ("
            f"SELECT MAX(id) FROM scheduled_task_runs WHERE task_id IN ({marks}) "
            "GROUP BY task_id)", tuple(task_ids))
        rows = await cursor.fetchall()
    return {r["task_id"]: _run_row(r) for r in rows}


async def prune_task_runs(task_id: str, keep: int) -> None:
    async with _connect() as db:
        await db.execute(
            "DELETE FROM scheduled_task_runs WHERE task_id = ? AND status != 'running' AND id NOT IN ("
            "SELECT id FROM scheduled_task_runs WHERE task_id = ? ORDER BY id DESC LIMIT ?)",
            (task_id, task_id, keep))
        await db.commit()


async def fail_interrupted_task_runs() -> int:
    """At boot: a `running` record cannot still be running — runs live in
    this process's memory and died with the previous one."""
    async with _connect() as db:
        cursor = await db.execute(
            "UPDATE scheduled_task_runs SET status = 'failed', finished_at = ?, "
            "error = '服务重启，运行被中断', read = 0 WHERE status = 'running'",
            (_now(),))
        await db.commit()
        return cursor.rowcount


def _user_scope(user_id: Optional[str]):
    """SQL fragment + args scoping inbox queries to one owner (None: the owner-less rows)."""
    return "r.user_id IS ?", (user_id,)


async def inbox_runs(user_id: Optional[str], limit: int = 20) -> Dict[str, Any]:
    """Unread finished runs + runs in flight, each with its task's name."""
    where, args = _user_scope(user_id)
    cols = ", ".join(f"r.{c.strip()}" for c in _RUN_COLUMNS.split(","))
    async with _connect() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            f"SELECT {cols}, t.name AS task_name FROM scheduled_task_runs r "
            f"JOIN scheduled_tasks t ON t.id = r.task_id WHERE {where} AND r.read = 0 "
            "ORDER BY r.id DESC LIMIT ?", (*args, limit))
        unread = [_run_row(r) for r in await cursor.fetchall()]
        cursor = await db.execute(
            f"SELECT COUNT(*) FROM scheduled_task_runs r WHERE {where} AND r.read = 0", args)
        unread_count = (await cursor.fetchone())[0]
        cursor = await db.execute(
            f"SELECT {cols}, t.name AS task_name FROM scheduled_task_runs r "
            f"JOIN scheduled_tasks t ON t.id = r.task_id WHERE {where} AND r.status = 'running' "
            "ORDER BY r.id DESC", args)
        running = [_run_row(r) for r in await cursor.fetchall()]
    return {"unread": unread, "unread_count": unread_count, "running": running}


async def mark_task_runs_read(
    user_id: Optional[str], run_ids: Optional[List[int]] = None,
    conversation_id: Optional[str] = None, task_id: Optional[str] = None,
    all_runs: bool = False,
) -> int:
    where, args = _user_scope(user_id)
    where = where.replace("r.", "")
    cond: List[str] = []
    cargs: List[Any] = []
    if run_ids:
        cond.append(f"id IN ({','.join('?' * len(run_ids))})")
        cargs.extend(int(i) for i in run_ids)
    if conversation_id:
        cond.append("conversation_id = ?")
        cargs.append(conversation_id)
    if task_id:
        cond.append("task_id = ?")
        cargs.append(task_id)
    if not cond and not all_runs:
        return 0
    sql = f"UPDATE scheduled_task_runs SET read = 1 WHERE read = 0 AND {where}"
    if cond:
        sql += " AND (" + " OR ".join(cond) + ")"
    async with _connect() as db:
        cursor = await db.execute(sql, (*args, *cargs))
        await db.commit()
        return cursor.rowcount


async def recent_conversation_messages(conv_id: str, limit: int) -> List[Dict[str, Any]]:
    """The newest `limit` messages, oldest first — server-side history for a
    scheduled `continue` run (there is no browser to send one)."""
    async with _connect() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            "SELECT role, content, files_url, error FROM messages WHERE conversation_id = ? "
            "ORDER BY id DESC LIMIT ?", (conv_id, limit))
        rows = await cursor.fetchall()
    return [dict(r) for r in reversed(rows)]


# ============================================================================
# Memory (memory.py) — settings, files, revisions
# ============================================================================

def _scope_key(project_id: Optional[str]) -> str:
    return project_id or ""


async def get_memory_settings(user_id: str) -> Dict[str, bool]:
    async with _connect() as db:
        cursor = await db.execute(
            "SELECT memory_enabled, memory_auto_write FROM users WHERE id = ?", (user_id,))
        row = await cursor.fetchone()
    if not row:
        return {"enabled": False, "auto_write": False}
    return {"enabled": bool(row[0]), "auto_write": bool(row[1])}


async def set_memory_settings(user_id: str, enabled: Optional[bool] = None,
                              auto_write: Optional[bool] = None) -> Dict[str, bool]:
    sets, args = [], []
    if enabled is not None:
        sets.append("memory_enabled = ?")
        args.append(1 if enabled else 0)
    if auto_write is not None:
        sets.append("memory_auto_write = ?")
        args.append(1 if auto_write else 0)
    if sets:
        async with _connect() as db:
            await db.execute(f"UPDATE users SET {', '.join(sets)} WHERE id = ?", (*args, user_id))
            await db.commit()
    return await get_memory_settings(user_id)


_MF_COLUMNS = "id, user_id, project_id, scope_key, name, content, created_at, updated_at"


async def list_memory_files(user_id: str, project_ids: List[Optional[str]]) -> List[Dict[str, Any]]:
    """The user's memory files in the given scopes (None = user scope),
    user scope first, then by name."""
    keys = [_scope_key(p) for p in project_ids]
    if not keys:
        return []
    marks = ",".join("?" for _ in keys)
    async with _connect() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            f"SELECT {_MF_COLUMNS} FROM memory_files WHERE user_id = ? AND scope_key IN ({marks}) "
            "ORDER BY scope_key != '', name COLLATE NOCASE",
            (user_id, *keys))
        rows = await cursor.fetchall()
    return [dict(r) for r in rows]


async def get_memory_file(user_id: str, project_id: Optional[str], name: str) -> Optional[Dict[str, Any]]:
    async with _connect() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            f"SELECT {_MF_COLUMNS} FROM memory_files WHERE user_id = ? AND scope_key = ? AND name = ?",
            (user_id, _scope_key(project_id), name))
        row = await cursor.fetchone()
    return dict(row) if row else None


async def get_memory_file_by_id(file_id: str) -> Optional[Dict[str, Any]]:
    async with _connect() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(f"SELECT {_MF_COLUMNS} FROM memory_files WHERE id = ?", (file_id,))
        row = await cursor.fetchone()
    return dict(row) if row else None


async def memory_scope_usage(user_id: str, project_id: Optional[str]) -> Dict[str, int]:
    async with _connect() as db:
        cursor = await db.execute(
            "SELECT COUNT(*), COALESCE(SUM(LENGTH(CAST(content AS BLOB))), 0) FROM memory_files "
            "WHERE user_id = ? AND scope_key = ?", (user_id, _scope_key(project_id)))
        count, size = await cursor.fetchone()
    return {"files": int(count), "bytes": int(size)}


async def put_memory_file(user_id: str, project_id: Optional[str], name: str, content: str,
                          actor: str, actor_ref: Optional[str] = None,
                          conversation_id: Optional[str] = None,
                          keep_revisions: int = 20) -> Dict[str, Any]:
    """Create or overwrite a memory file and record the revision. Returns the
    file row plus `revision_id` and `created`. Older revisions beyond
    `keep_revisions` are pruned."""
    now = _now()
    key = _scope_key(project_id)
    async with _connect() as db:
        cursor = await db.execute(
            "SELECT id FROM memory_files WHERE user_id = ? AND scope_key = ? AND name = ?",
            (user_id, key, name))
        row = await cursor.fetchone()
        created = row is None
        file_id = _new_id() if created else row[0]
        if created:
            await db.execute(
                f"INSERT INTO memory_files ({_MF_COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (file_id, user_id, project_id, key, name, content, now, now))
        else:
            await db.execute(
                "UPDATE memory_files SET content = ?, updated_at = ? WHERE id = ?",
                (content, now, file_id))
        cursor = await db.execute(
            "INSERT INTO memory_revisions (file_id, content, actor, actor_ref, conversation_id, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (file_id, content, actor, actor_ref, conversation_id, now))
        revision_id = cursor.lastrowid
        await db.execute(
            "DELETE FROM memory_revisions WHERE file_id = ? AND id NOT IN "
            "(SELECT id FROM memory_revisions WHERE file_id = ? ORDER BY id DESC LIMIT ?)",
            (file_id, file_id, max(1, keep_revisions)))
        await db.commit()
    out = await get_memory_file_by_id(file_id)
    out.update(revision_id=revision_id, created=created)
    return out


async def rename_memory_file(file_id: str, name: str) -> Optional[Dict[str, Any]]:
    """Raises ValueError when the name is taken in the same scope."""
    async with _connect() as db:
        try:
            await db.execute("UPDATE memory_files SET name = ?, updated_at = ? WHERE id = ?",
                             (name, _now(), file_id))
        except aiosqlite.IntegrityError:
            raise ValueError(name)
        await db.commit()
    return await get_memory_file_by_id(file_id)


async def delete_memory_file(file_id: str) -> bool:
    async with _connect() as db:
        cursor = await db.execute("DELETE FROM memory_files WHERE id = ?", (file_id,))
        await db.commit()
        return cursor.rowcount > 0


async def list_memory_revisions(file_id: str) -> List[Dict[str, Any]]:
    """Newest first."""
    async with _connect() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            "SELECT id, file_id, content, actor, actor_ref, conversation_id, created_at "
            "FROM memory_revisions WHERE file_id = ? ORDER BY id DESC", (file_id,))
        rows = await cursor.fetchall()
    return [dict(r) for r in rows]


# ============================================================================
# Skills (skills.py) — the user's own skills + built-in switches
# ============================================================================

_SKILL_COLUMNS = ("id, user_id, name, description, enabled, source, version, size, "
                  "file_count, created_at, updated_at, project_id, source_info")


def _skill_row(row) -> Dict[str, Any]:
    out = dict(row)
    out["enabled"] = bool(out["enabled"])
    return out


async def list_skills(user_id: str, enabled_only: bool = False) -> List[Dict[str, Any]]:
    """The user's skills (metadata only), by name."""
    where = "user_id = ?" + (" AND enabled = 1" if enabled_only else "")
    async with _connect() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            f"SELECT {_SKILL_COLUMNS} FROM skills WHERE {where} ORDER BY name", (user_id,))
        rows = await cursor.fetchall()
    return [_skill_row(r) for r in rows]


async def get_skill(skill_id: str) -> Optional[Dict[str, Any]]:
    async with _connect() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(f"SELECT {_SKILL_COLUMNS} FROM skills WHERE id = ?", (skill_id,))
        row = await cursor.fetchone()
    return _skill_row(row) if row else None


async def get_skill_by_name(user_id: str, name: str) -> Optional[Dict[str, Any]]:
    async with _connect() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            f"SELECT {_SKILL_COLUMNS} FROM skills WHERE user_id = ? AND name = ?", (user_id, name))
        row = await cursor.fetchone()
    return _skill_row(row) if row else None


async def skill_usage(user_id: str) -> Dict[str, int]:
    async with _connect() as db:
        cursor = await db.execute(
            "SELECT COUNT(*), COALESCE(SUM(size), 0) FROM skills WHERE user_id = ?", (user_id,))
        count, size = await cursor.fetchone()
    return {"skills": int(count), "bytes": int(size)}


async def get_skill_files(skill_id: str, with_content: bool = True) -> List[Dict[str, Any]]:
    """[{path, size, executable[, content]}], by path."""
    cols = "path, LENGTH(content) AS size, executable" + (", content" if with_content else "")
    async with _connect() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            f"SELECT {cols} FROM skill_files WHERE skill_id = ? ORDER BY path", (skill_id,))
        rows = await cursor.fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["executable"] = bool(d["executable"])
        if with_content:
            d["content"] = bytes(d["content"])
        out.append(d)
    return out


async def get_skill_file(skill_id: str, path: str) -> Optional[Dict[str, Any]]:
    async with _connect() as db:
        cursor = await db.execute(
            "SELECT content, executable FROM skill_files WHERE skill_id = ? AND path = ?",
            (skill_id, path))
        row = await cursor.fetchone()
    if not row:
        return None
    return {"path": path, "content": bytes(row[0]), "size": len(row[0]), "executable": bool(row[1])}


async def put_skill(user_id: str, name: str, description: str, source: str,
                    files: List[Dict[str, Any]], skill_id: Optional[str] = None,
                    archive: Optional[bytes] = None, keep_versions: int = 10,
                    project_id: Optional[str] = None,
                    source_info: Optional[str] = None) -> Dict[str, Any]:
    """Create a skill, or (skill_id given) replace its name/description/files
    in one transaction and bump its version. `files`: [{path, content: bytes,
    executable}]; `archive` (the same skill as a zip) is recorded as this
    version in skill_versions. `project_id` applies to a new skill only.
    Raises ValueError when another of the user's skills already has `name`."""
    now = _now()
    size = sum(len(f["content"]) for f in files)
    async with _connect() as db:
        try:
            if skill_id is None:
                skill_id = _new_id()
                await db.execute(
                    f"INSERT INTO skills ({_SKILL_COLUMNS}) VALUES (?, ?, ?, ?, 1, ?, 1, ?, ?, ?, ?, ?, ?)",
                    (skill_id, user_id, name, description, source, size, len(files), now, now,
                     project_id, source_info))
            else:
                await db.execute(
                    "UPDATE skills SET name = ?, description = ?, source = ?, version = version + 1, "
                    "size = ?, file_count = ?, updated_at = ?, "
                    "source_info = COALESCE(?, source_info) WHERE id = ?",
                    (name, description, source, size, len(files), now, source_info, skill_id))
                await db.execute("DELETE FROM skill_files WHERE skill_id = ?", (skill_id,))
        except aiosqlite.IntegrityError:
            raise ValueError(name)
        await db.executemany(
            "INSERT INTO skill_files (skill_id, path, content, executable) VALUES (?, ?, ?, ?)",
            [(skill_id, f["path"], f["content"], 1 if f.get("executable") else 0) for f in files])
        if archive is not None:
            cursor = await db.execute("SELECT version FROM skills WHERE id = ?", (skill_id,))
            (version,) = await cursor.fetchone()
            await db.execute(
                "INSERT INTO skill_versions (skill_id, version, name, description, source, archive, "
                "size, file_count, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (skill_id, version, name, description, source, archive, size, len(files), now))
            await db.execute(
                "DELETE FROM skill_versions WHERE skill_id = ? AND id NOT IN "
                "(SELECT id FROM skill_versions WHERE skill_id = ? ORDER BY id DESC LIMIT ?)",
                (skill_id, skill_id, max(1, keep_versions)))
        await db.commit()
    return await get_skill(skill_id)


async def list_skill_versions(skill_id: str) -> List[Dict[str, Any]]:
    """Newest first, without the archives."""
    async with _connect() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            "SELECT id, skill_id, version, name, description, source, size, file_count, created_at "
            "FROM skill_versions WHERE skill_id = ? ORDER BY id DESC", (skill_id,))
        rows = await cursor.fetchall()
    return [dict(r) for r in rows]


async def get_skill_version(skill_id: str, version_id: int) -> Optional[Dict[str, Any]]:
    async with _connect() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            "SELECT * FROM skill_versions WHERE skill_id = ? AND id = ?", (skill_id, version_id))
        row = await cursor.fetchone()
    if not row:
        return None
    out = dict(row)
    out["archive"] = bytes(out["archive"])
    return out


async def set_skill_project(skill_id: str, project_id: Optional[str]) -> Optional[Dict[str, Any]]:
    async with _connect() as db:
        await db.execute("UPDATE skills SET project_id = ? WHERE id = ?", (project_id, skill_id))
        await db.commit()
    return await get_skill(skill_id)


async def disable_project_skills(project_id: str) -> List[str]:
    """Before a project is deleted: switch its skills off (the FK then makes
    them global — off, so nothing starts applying everywhere). Returns the
    owners to notify."""
    async with _connect() as db:
        cursor = await db.execute(
            "SELECT DISTINCT user_id FROM skills WHERE project_id = ?", (project_id,))
        owners = [r[0] for r in await cursor.fetchall()]
        await db.execute("UPDATE skills SET enabled = 0 WHERE project_id = ?", (project_id,))
        await db.commit()
    return owners


async def set_skill_enabled(skill_id: str, enabled: bool) -> Optional[Dict[str, Any]]:
    async with _connect() as db:
        await db.execute("UPDATE skills SET enabled = ? WHERE id = ?", (1 if enabled else 0, skill_id))
        await db.commit()
    return await get_skill(skill_id)


async def delete_skill(skill_id: str) -> bool:
    async with _connect() as db:
        cursor = await db.execute("DELETE FROM skills WHERE id = ?", (skill_id,))
        await db.commit()
        return cursor.rowcount > 0


async def get_builtin_skill_prefs(user_id: str) -> Dict[str, bool]:
    """{name: enabled} for the built-in skills this user switched; absent = default."""
    async with _connect() as db:
        cursor = await db.execute(
            "SELECT name, enabled FROM builtin_skill_prefs WHERE user_id = ?", (user_id,))
        rows = await cursor.fetchall()
    return {r[0]: bool(r[1]) for r in rows}


async def set_builtin_skill_pref(user_id: str, name: str, enabled: bool) -> None:
    async with _connect() as db:
        await db.execute(
            "INSERT INTO builtin_skill_prefs (user_id, name, enabled) VALUES (?, ?, ?) "
            "ON CONFLICT(user_id, name) DO UPDATE SET enabled = excluded.enabled",
            (user_id, name, 1 if enabled else 0))
        await db.commit()


async def conversation_result_files(conv_id: str) -> Dict[str, str]:
    """A conversation's result files across all its assistant rows,
    path → url, the newest row winning (each row holds only that turn's)."""
    async with _connect() as db:
        cursor = await db.execute(
            "SELECT files_url FROM messages WHERE conversation_id = ? AND role = 'assistant' "
            "ORDER BY id ASC", (conv_id,))
        rows = await cursor.fetchall()
    out: Dict[str, str] = {}
    for (files_url,) in rows:
        try:
            files = json.loads(files_url or "{}")
        except (json.JSONDecodeError, TypeError):
            continue
        if isinstance(files, dict):
            out.update({k: v for k, v in files.items() if isinstance(k, str) and isinstance(v, str) and v})
    return out



# ── Skills phase 3: pending imports, share links, secrets, usage ─────────

async def put_skill_import(token: str, user_id: str, kind: str, source_info: str,
                           archive: bytes, ttl_seconds: int) -> None:
    cutoff = (datetime.now(timezone.utc) - timedelta(seconds=ttl_seconds)).isoformat()
    async with _connect() as db:
        await db.execute("DELETE FROM skill_imports WHERE created_at < ?", (cutoff,))
        await db.execute(
            "INSERT INTO skill_imports (token, user_id, kind, source_info, archive, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)", (token, user_id, kind, source_info, archive, _now()))
        await db.commit()


async def take_skill_import(token: str, user_id: str, ttl_seconds: int) -> Optional[Dict[str, Any]]:
    """The caller's pending import (fresh enough), or None. Not deleted here —
    a confirm that fails (409, caps) can be retried with replace."""
    cutoff = (datetime.now(timezone.utc) - timedelta(seconds=ttl_seconds)).isoformat()
    async with _connect() as db:
        cursor = await db.execute(
            "SELECT kind, source_info, archive FROM skill_imports "
            "WHERE token = ? AND user_id = ? AND created_at >= ?", (token, user_id, cutoff))
        row = await cursor.fetchone()
    if not row:
        return None
    return {"kind": row[0], "source_info": row[1], "archive": bytes(row[2])}


async def delete_skill_import(token: str) -> None:
    async with _connect() as db:
        await db.execute("DELETE FROM skill_imports WHERE token = ?", (token,))
        await db.commit()


async def get_skill_share_by_skill(skill_id: str) -> Optional[Dict[str, Any]]:
    async with _connect() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute("SELECT * FROM skill_shares WHERE skill_id = ?", (skill_id,))
        row = await cursor.fetchone()
    return dict(row) if row else None


async def get_skill_share(token: str) -> Optional[Dict[str, Any]]:
    async with _connect() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute("SELECT * FROM skill_shares WHERE token = ?", (token,))
        row = await cursor.fetchone()
    return dict(row) if row else None


async def create_skill_share(token: str, skill_id: str, user_id: str) -> Dict[str, Any]:
    """The skill's share link — the existing one if there is one."""
    existing = await get_skill_share_by_skill(skill_id)
    if existing:
        return existing
    async with _connect() as db:
        await db.execute(
            "INSERT INTO skill_shares (token, skill_id, user_id, created_at) VALUES (?, ?, ?, ?)",
            (token, skill_id, user_id, _now()))
        await db.commit()
    return await get_skill_share_by_skill(skill_id)


async def delete_skill_share(skill_id: str) -> bool:
    async with _connect() as db:
        cursor = await db.execute("DELETE FROM skill_shares WHERE skill_id = ?", (skill_id,))
        await db.commit()
        return cursor.rowcount > 0


async def list_skill_secrets(skill_ids: List[str]) -> List[Dict[str, Any]]:
    if not skill_ids:
        return []
    marks = ",".join("?" for _ in skill_ids)
    async with _connect() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            f"SELECT skill_id, name, host, header, format, value_enc, updated_at FROM skill_secrets "
            f"WHERE skill_id IN ({marks}) ORDER BY skill_id, name", tuple(skill_ids))
        rows = await cursor.fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["value_enc"] = bytes(d["value_enc"])
        out.append(d)
    return out


async def put_skill_secret(skill_id: str, name: str, host: str, header: str, fmt: str,
                           value_enc: bytes) -> None:
    async with _connect() as db:
        await db.execute(
            "INSERT INTO skill_secrets (skill_id, name, host, header, format, value_enc, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(skill_id, name) DO UPDATE SET "
            "host = excluded.host, header = excluded.header, format = excluded.format, "
            "value_enc = excluded.value_enc, updated_at = excluded.updated_at",
            (skill_id, name, host, header, fmt, value_enc, _now()))
        await db.commit()


async def delete_skill_secret(skill_id: str, name: str) -> bool:
    async with _connect() as db:
        cursor = await db.execute(
            "DELETE FROM skill_secrets WHERE skill_id = ? AND name = ?", (skill_id, name))
        await db.commit()
        return cursor.rowcount > 0


async def add_skill_usage(user_id: str, conversation_id: Optional[str],
                          uses: List[tuple], ok: Optional[bool]) -> None:
    """uses: [(skill_name, kind)] of one turn."""
    if not uses:
        return
    now = _now()
    async with _connect() as db:
        await db.executemany(
            "INSERT INTO skill_usage (user_id, skill_name, conversation_id, kind, ok, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            [(user_id, n, conversation_id, k, None if ok is None else (1 if ok else 0), now)
             for n, k in uses])
        await db.commit()


async def skill_usage_summary(user_id: str, days: int) -> Dict[str, Dict[str, Any]]:
    """Per skill name over the last `days`: turns used, by kind, ok rate, last use."""
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    async with _connect() as db:
        cursor = await db.execute(
            "SELECT skill_name, kind, ok, conversation_id, created_at FROM skill_usage "
            "WHERE user_id = ? AND created_at >= ? ORDER BY id", (user_id, cutoff))
        rows = await cursor.fetchall()
    out: Dict[str, Dict[str, Any]] = {}
    turns: Dict[str, Dict[tuple, Optional[int]]] = {}
    for name, kind, ok, conv, created in rows:
        s = out.setdefault(name, {"picked": 0, "read": 0, "run": 0, "turns": 0,
                                  "ok": 0, "failed": 0, "last_used": None, "recent": []})
        s[kind] = s.get(kind, 0) + 1
        s["last_used"] = created
        key = (conv, created)  # one turn = one write (same conversation + timestamp)
        if key not in turns.setdefault(name, {}):
            turns[name][key] = ok
            s["turns"] += 1
            if ok == 1:
                s["ok"] += 1
            elif ok == 0:
                s["failed"] += 1
            if conv:
                s["recent"].append({"conversation_id": conv, "at": created, "ok": ok})
    for s in out.values():
        s["recent"] = list(reversed(s["recent"]))[:10]
    return out


# ── MCP connectors ──────────────────────────────────────────────────────

_MCP_COLS = ("id, user_id, name, url, description, enabled, auth_header, auth_format, "
             "auth_value_enc, tools, server_info, checked_at, check_error, created_at, updated_at, "
             "oauth, oauth_secret_enc, disabled_tools")


def _mcp_row(row) -> Dict[str, Any]:
    d = dict(row)
    d["enabled"] = bool(d["enabled"])
    for blob in ("auth_value_enc", "oauth_secret_enc"):
        if d.get(blob) is not None:
            d[blob] = bytes(d[blob])
    for key in ("tools", "server_info", "oauth", "disabled_tools"):
        try:
            d[key] = json.loads(d[key]) if d.get(key) else None
        except (json.JSONDecodeError, TypeError):
            d[key] = None
    return d


async def list_mcp_servers(user_id: str, enabled_only: bool = False) -> List[Dict[str, Any]]:
    sql = f"SELECT {_MCP_COLS} FROM mcp_servers WHERE user_id = ?"
    if enabled_only:
        sql += " AND enabled = 1"
    async with _connect() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(sql + " ORDER BY name", (user_id,))
        return [_mcp_row(r) for r in await cursor.fetchall()]


async def get_mcp_server(server_id: str) -> Optional[Dict[str, Any]]:
    async with _connect() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(f"SELECT {_MCP_COLS} FROM mcp_servers WHERE id = ?", (server_id,))
        row = await cursor.fetchone()
    return _mcp_row(row) if row else None


async def count_mcp_servers(user_id: str) -> int:
    async with _connect() as db:
        cursor = await db.execute("SELECT COUNT(*) FROM mcp_servers WHERE user_id = ?", (user_id,))
        return (await cursor.fetchone())[0]


async def create_mcp_server(user_id: str, name: str, url: str, description: str,
                            auth_header: Optional[str], auth_format: Optional[str],
                            auth_value_enc: Optional[bytes]) -> Dict[str, Any]:
    """Raises aiosqlite.IntegrityError when the user already has `name`."""
    server_id, now = _new_id(), _now()
    async with _connect() as db:
        await db.execute(
            "INSERT INTO mcp_servers (id, user_id, name, url, description, enabled, auth_header, "
            "auth_format, auth_value_enc, created_at, updated_at) VALUES (?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?)",
            (server_id, user_id, name, url, description, auth_header, auth_format,
             auth_value_enc, now, now))
        await db.commit()
    return await get_mcp_server(server_id)


_MCP_UPDATABLE = {"name", "url", "description", "enabled", "auth_header", "auth_format",
                  "auth_value_enc", "tools", "server_info", "checked_at", "check_error",
                  "oauth", "oauth_secret_enc", "disabled_tools"}


async def update_mcp_server(server_id: str, **fields) -> Optional[Dict[str, Any]]:
    """Set the given columns (`tools` / `server_info` as Python values, JSON-
    encoded here). Raises aiosqlite.IntegrityError on a duplicate name."""
    unknown = set(fields) - _MCP_UPDATABLE
    if unknown:
        raise ValueError(f"unknown mcp_servers fields: {sorted(unknown)}")
    if not fields:
        return await get_mcp_server(server_id)
    values = []
    for key, value in fields.items():
        if key in ("tools", "server_info", "oauth", "disabled_tools") and value is not None:
            value = json.dumps(value, ensure_ascii=False)
        elif key == "enabled":
            value = 1 if value else 0
        values.append(value)
    sets = ", ".join(f"{k} = ?" for k in fields)
    async with _connect() as db:
        await db.execute(f"UPDATE mcp_servers SET {sets}, updated_at = ? WHERE id = ?",
                         (*values, _now(), server_id))
        await db.commit()
    return await get_mcp_server(server_id)


async def delete_mcp_server(server_id: str) -> bool:
    async with _connect() as db:
        cursor = await db.execute("DELETE FROM mcp_servers WHERE id = ?", (server_id,))
        await db.commit()
        return cursor.rowcount > 0


async def put_mcp_oauth_state(state: str, server_id: str, user_id: str, verifier_enc: bytes) -> None:
    async with _connect() as db:
        await db.execute(
            "INSERT INTO mcp_oauth_states (state, server_id, user_id, verifier_enc, created_at) "
            "VALUES (?, ?, ?, ?, ?)", (state, server_id, user_id, verifier_enc, _now()))
        await db.commit()


async def take_mcp_oauth_state(state: str, ttl_seconds: int) -> Optional[Dict[str, Any]]:
    """The pending sign-in for `state`, consumed (single use); None when
    unknown or older than the TTL. Expired rows are swept on the way."""
    cutoff = (datetime.now(timezone.utc) - timedelta(seconds=ttl_seconds)).isoformat()
    async with _connect() as db:
        db.row_factory = aiosqlite.Row
        await db.execute("DELETE FROM mcp_oauth_states WHERE created_at < ?", (cutoff,))
        cursor = await db.execute(
            "SELECT state, server_id, user_id, verifier_enc, created_at FROM mcp_oauth_states "
            "WHERE state = ?", (state,))
        row = await cursor.fetchone()
        if row:
            await db.execute("DELETE FROM mcp_oauth_states WHERE state = ?", (state,))
        await db.commit()
    if not row:
        return None
    d = dict(row)
    d["verifier_enc"] = bytes(d["verifier_enc"])
    return d
