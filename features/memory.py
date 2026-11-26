"""
Memory (记忆) — what the agent keeps across conversations.

Two scopes of Markdown files, stored in the DB (`memory_files` +
`memory_revisions`):

  memories/user/<name>.md     about the person — follows them into every
                              conversation. Core file: profile.md
  memories/project/<name>.md  about one project — only in that project's
                              conversations. Core file: overview.md

How a turn sees them (`memory_context`, read fresh at turn start like the
project context): the two core files ride the system prompt in full, every
other file is listed (path, size, date, first line) and read on demand. The
files are also mirrored READ-ONLY into the sandbox's `memories/` so `cat` /
`grep` / sub-agents can read them; the mirror is never part of the workspace
snapshot.

How they are written: ONLY through the main agent's `edit_file`, which
`AgentLoop.execute_edit` routes here for `memories/` paths. The edit runs
against the DB's latest content (two conversations editing different
passages of one file merge instead of clobbering), is redacted, capped,
recorded as a revision (history + undo), and written through to the
sandbox mirror. Bash cannot write the mirror (`chmod a-w`, and bash runs as
the sandbox user), sub-agents' edit_file refuses the path, and sandbox output
has no channel to the DB — nothing in the sandbox can plant a memory.
"""

import io
import posixpath
import re
import zipfile
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from core import db
from core.config import config, logger, redact_secrets
from shared import file_editor
from shared.file_editor import EditError

SCOPES = ("user", "project")
CORE_FILES = {"user": "profile.md", "project": "overview.md"}
ALLOWED_EXTS = (".md", ".txt")
NAME_MAX_CHARS = 80
_NAME_RE = re.compile(r"[^\s/\\\x00-\x1f][^/\\\x00-\x1f]*")


@dataclass
class MemoryContext:
    """One turn's view of memory. `files` is the turn-start snapshot (prompt +
    mirror); writes always go to the DB's latest version."""
    user_id: str
    conversation_id: Optional[str]
    project_id: Optional[str] = None
    project_name: Optional[str] = None
    auto_write: bool = True
    actor: str = "agent"              # agent | scheduled | javis_task
    actor_ref: Optional[str] = None   # scheduled task id
    files: List[Dict[str, Any]] = field(default_factory=list)

    def scope_of(self, row: Dict[str, Any]) -> str:
        return "project" if row.get("project_id") else "user"


def memory_dir() -> str:
    return config.sandbox_memory_dir


def is_memory_rel(rel: str) -> bool:
    d = memory_dir()
    return rel == d or rel.startswith(d + "/")


def memory_rel_of(path: Any) -> Optional[str]:
    """The workspace-relative path when `path` points into memories/, else
    None. Never raises — a malformed path is edit_file's to report."""
    try:
        _norm, rel = file_editor.resolve_path(path)
    except EditError:
        return None
    return rel if is_memory_rel(rel) else None


def check_name(name: Any) -> str:
    """A memory file name: one path segment, .md/.txt, printable."""
    if not isinstance(name, str):
        raise EditError("memory file name must be a string")
    name = name.strip()
    if not name or len(name) > NAME_MAX_CHARS or not _NAME_RE.fullmatch(name) or name.startswith("."):
        raise EditError(f"invalid memory file name {name!r} — use a short name like ev-batteries.md")
    if not name.lower().endswith(ALLOWED_EXTS):
        raise EditError(f"{name}: memory files must be .md or .txt")
    return name


def parse_memory_rel(rel: str) -> Tuple[str, str]:
    """`memories/user/x.md` → ("user", "x.md")."""
    parts = rel.split("/")
    if len(parts) != 3 or parts[1] not in SCOPES:
        raise EditError(f"{rel}: memory files live at {memory_dir()}/user/<name>.md "
                        f"or {memory_dir()}/project/<name>.md (no subfolders)")
    return parts[1], check_name(parts[2])


def describe(content: str, limit: int = 80) -> str:
    """First non-empty line, Markdown heading marks dropped — what the file
    list in the prompt shows."""
    for line in (content or "").splitlines():
        line = line.strip().lstrip("#").strip()
        if line:
            return line if len(line) <= limit else line[:limit] + "…"
    return ""


# ── turn start ──────────────────────────────────────────────────────────

async def memory_context(conv: Optional[dict], actor: str = "agent",
                         actor_ref: Optional[str] = None) -> Optional[MemoryContext]:
    """The turn's memory, or None when memory is off for it: kill switch,
    no owner (API-created / pre-auth rows belong to nobody), or the user
    turned "使用记忆" off. Never raises — memory must not stop a turn."""
    if not config.memory_enabled or not conv or not conv.get("user_id"):
        return None
    user_id = conv["user_id"]
    try:
        settings = await db.get_memory_settings(user_id)
        if not settings["enabled"]:
            return None
        project_id = project_name = None
        if conv.get("project_id"):
            project = await db.get_project(conv["project_id"])
            # Same rule as _project_context: only the owner's own project.
            if project and project.get("user_id") == user_id:
                project_id, project_name = project["id"], project["name"]
        files = await db.list_memory_files(user_id, [None] + ([project_id] if project_id else []))
        return MemoryContext(user_id=user_id, conversation_id=conv.get("id"),
                             project_id=project_id, project_name=project_name,
                             auto_write=settings["auto_write"], actor=actor,
                             actor_ref=actor_ref, files=files)
    except Exception as e:
        logger.warning(f"Memory context failed for {conv.get('id')}: {e}")
        return None


def prompt_info(mctx: Optional[MemoryContext]) -> Optional[Dict[str, Any]]:
    """What prompts._memory_section renders: core files in full (capped),
    the rest listed."""
    if mctx is None:
        return None
    core: Dict[str, Optional[str]] = {}
    listed: List[Dict[str, Any]] = []
    scopes = ["user"] + (["project"] if mctx.project_id else [])
    for row in mctx.files:
        scope = mctx.scope_of(row)
        if scope not in scopes:
            continue
        if row["name"] == CORE_FILES[scope]:
            text = row["content"]
            if len(text) > config.memory_core_max_chars:
                text = (text[:config.memory_core_max_chars]
                        + f"\n…[truncated — `cat {memory_dir()}/{scope}/{row['name']}` for the rest]")
            core[scope] = text
        else:
            listed.append({"path": f"{memory_dir()}/{scope}/{row['name']}",
                           "size": len(row["content"].encode("utf-8")),
                           "updated": (row.get("updated_at") or "")[:10],
                           "description": describe(row["content"])})
    return {
        "dir": memory_dir(),
        "scopes": scopes,
        "core_files": dict(CORE_FILES),
        "core": core,
        "files": listed[:config.memory_prompt_max_listed],
        "more_files": max(0, len(listed) - config.memory_prompt_max_listed),
        "project_name": mctx.project_name,
        "auto_write": mctx.auto_write,
        "actor": mctx.actor,
        "scheduled": mctx.actor == "scheduled",
    }


def build_mirror_zip(mctx: MemoryContext) -> bytes:
    """The sandbox mirror as one zip: `user/` (and `project/` in a project)
    always present as directories, so the layout is visible even when empty."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as zf:
        zf.writestr("user/", "")
        if mctx.project_id:
            zf.writestr("project/", "")
        for row in mctx.files:
            scope = mctx.scope_of(row)
            if scope == "project" and not mctx.project_id:
                continue
            zf.writestr(f"{scope}/{row['name']}", row["content"])
    return buf.getvalue()


# ── edits (the main agent's edit_file on memories/…) ────────────────────

async def apply_edit(mctx: Optional[MemoryContext], args: Dict[str, Any],
                     rel: str) -> Tuple[Dict[str, Any], Optional[Dict[str, Any]]]:
    """Run one edit_file call on a memory path. Returns (result, write):
    result is the usual {exit_code, stdout, stderr}; write describes a saved
    change ({file_id, revision_id, scope, name, path, content, created}) or
    is None. Refusals are exit 1 with the reason, like any edit."""
    try:
        if mctx is None:
            raise EditError("memory is turned off for this conversation")
        action = file_editor.check_action(args.get("action"))
        scope, name = parse_memory_rel(rel)
        if scope == "project" and not mctx.project_id:
            raise EditError("this conversation is not in a project — there is no project memory; "
                            f"use {memory_dir()}/user/ for things about the user")
        project_id = mctx.project_id if scope == "project" else None
        row = await db.get_memory_file(mctx.user_id, project_id, name)
        if action == "view":
            if row is None:
                raise EditError(f"{rel} does not exist")
            out = file_editor.render_view(row["content"], args.get("view_range"),
                                          config.edit_view_max_chars)
            return _ok(out), None
        if not mctx.auto_write:
            if mctx.actor == "javis_task":
                raise EditError("memory is read-only in a Javis task — put what is worth remembering "
                                "in your final answer (a short note for Javis); the main line records it")
            raise EditError("automatic memory is turned off by the user — memory is read-only "
                            "in this conversation")
        if file_editor.needs_read(action) and row is None:
            raise EditError(f"{rel} does not exist (use action `create` to make it)")
        new_text, stdout = file_editor.apply_edit(
            args, row["content"] if row else None, rel, existed=row is not None,
            view_max_chars=config.edit_view_max_chars, max_bytes=config.memory_file_max_bytes)
        # Memory rides future prompts and sandboxes: never keep a credential.
        new_text = redact_secrets(new_text)
        await _check_caps(mctx.user_id, project_id, row, new_text)
        saved = await db.put_memory_file(
            mctx.user_id, project_id, name, new_text, actor=mctx.actor,
            actor_ref=mctx.actor_ref, conversation_id=mctx.conversation_id,
            keep_revisions=config.memory_revisions_keep)
        write = {"file_id": saved["id"], "revision_id": saved["revision_id"],
                 "scope": scope, "name": name, "path": rel, "content": new_text,
                 "created": saved["created"]}
        return _ok(stdout + _size_note(rel, row, new_text)), write
    except EditError as e:
        return {"exit_code": 1, "stdout": "", "stderr": redact_secrets(str(e))}, None


def _size_note(rel: str, row: Optional[dict], new_text: str) -> str:
    """A reminder appended to a write's result once the file is past the soft
    size — unless this write shrank it (the agent is already condensing).
    The only point where the model learns how big a memory file has got: it
    otherwise appends a little every run and never looks at the whole."""
    size = len(new_text.encode("utf-8"))
    old = len(row["content"].encode("utf-8")) if row else 0
    if size <= config.memory_file_soft_bytes or size < old:
        return ""
    return (f"\n\nNote: {rel} is now {_kb(size)} (keep memory files under "
            f"{_kb(config.memory_file_soft_bytes)}; hard limit {_kb(config.memory_file_max_bytes)}). "
            "A memory file is the current state worth continuing from, not a log: fold old entries "
            "into conclusions, drop what is already in a report or no longer true, and rewrite it "
            "with `create`.")


def _kb(n: int) -> str:
    return f"{n / 1024:.0f} KB" if n >= 10 * 1024 else f"{n / 1024:.1f} KB"


def _ok(stdout: str) -> Dict[str, Any]:
    return {"exit_code": 0, "stdout": redact_secrets(stdout), "stderr": ""}


async def _check_caps(user_id: str, project_id: Optional[str], row: Optional[dict],
                      new_text: str) -> None:
    usage = await db.memory_scope_usage(user_id, project_id)
    if row is None and usage["files"] >= config.memory_scope_max_files:
        raise EditError(f"memory is full ({config.memory_scope_max_files} files in this scope) — "
                        "fold this into an existing file instead")
    old = len(row["content"].encode("utf-8")) if row else 0
    total = usage["bytes"] - old + len(new_text.encode("utf-8"))
    if total > config.memory_scope_max_bytes:
        raise EditError(f"memory is full ({config.memory_scope_max_bytes} bytes in this scope) — "
                        "condense existing files before adding more")


# ── user-side operations (management API / undo) ────────────────────────

async def write_by_user(user_id: str, project_id: Optional[str], name: str,
                        content: str) -> Dict[str, Any]:
    """A manual create/edit from the management UI: same name rules, caps and
    redaction as the agent's writes, recorded as actor `user`."""
    name = check_name(name)
    if len(content.encode("utf-8")) > config.memory_file_max_bytes:
        raise EditError(f"a memory file can be at most {config.memory_file_max_bytes} bytes")
    content = redact_secrets(content)
    row = await db.get_memory_file(user_id, project_id, name)
    await _check_caps(user_id, project_id, row, content)
    return await db.put_memory_file(user_id, project_id, name, content, actor="user",
                                    keep_revisions=config.memory_revisions_keep)


async def restore(file: Dict[str, Any], revision_id: int, before: bool) -> Optional[Dict[str, Any]]:
    """Roll a file back. `before=False`: to that revision's content (history
    view). `before=True`: to what the file was before that revision — the
    transcript's 撤销, allowed only for the file's latest write; when that
    revision created the file, the file is deleted (returns None). Raises
    EditError when the target is gone or newer writes exist."""
    revs = await db.list_memory_revisions(file["id"])  # newest first
    idx = next((i for i, r in enumerate(revs) if r["id"] == revision_id), None)
    if idx is None:
        raise EditError("that version no longer exists")
    if before and idx != 0:
        # Undoing an older write would silently drop every write after it
        # (and leave their 撤销 buttons undoing the wrong thing).
        raise EditError("the file has changed since this write")
    if not before:
        target = revs[idx]["content"]
    elif idx + 1 < len(revs):
        target = revs[idx + 1]["content"]
    elif revs[idx]["created_at"] == file["created_at"]:
        await db.delete_memory_file(file["id"])  # this write created the file
        return None
    else:
        raise EditError("the version before this one has been pruned from history")
    return await db.put_memory_file(file["user_id"], file.get("project_id"), file["name"],
                                    target, actor="user",
                                    keep_revisions=config.memory_revisions_keep)


def sandbox_path(scope: str, name: str) -> str:
    return posixpath.join("/home/user", memory_dir(), scope, name)
