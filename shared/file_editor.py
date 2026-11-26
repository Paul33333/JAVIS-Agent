"""
`edit_file` — the agents' text-editor tool, the pure half.

Everything else the agent does goes through `execute_bash`, but editing text
is the one job bash does badly: a multi-line `old_str` / `new_str` inside shell
quoting breaks on the first quote or `$`, and rewriting a whole report via
heredoc to change one paragraph re-emits every token of it (and streams it, char
by char, into the activity feed). So the model gets a second native tool with
the same four actions as Anthropic's text editor: view / create / str_replace /
insert.

This module holds the parts that need no I/O — the tool schema, path
resolution, decoding, the edits and their result text (`apply_edit`), and the
display string the UI shows for a call — so they can be tested directly.

It has TWO importers, like context_compaction.py: the host (the main agent;
I/O in `sandbox_manager.edit_file_async`: e2b round trips, workspace scan,
outputs/ upload, redaction) and `dra-subagent` inside the sandbox (I/O in
`edit_file_local`: plain local files). The identical file is shipped into the
sandbox, so it must stay stdlib-only and import nothing from the backend.
"""

import posixpath
from typing import Any, Dict, Iterable, List, Optional, Tuple

SANDBOX_HOME = "/home/user"
ACTIONS = ("view", "create", "str_replace", "insert")
WRITE_ACTIONS = ("create", "str_replace", "insert")

# Lines of context around an edit in the result snippet, and the most lines a
# snippet shows — a 300-line replacement is echoed by its head, not in full
# (the model just wrote it).
SNIPPET_CONTEXT = 4
SNIPPET_MAX_LINES = 40

# Occurrence lines listed when an old_str is ambiguous.
MAX_LISTED_OCCURRENCES = 10


# The tool schema — shared by the main agent (config.TOOLS_DEFINITION) and the
# sub-agent CLI, so both models are taught the same tool.
EDIT_FILE_TOOL = {
    "type": "function",
    "function": {
        "name": "edit_file",
        "description": (
            "View, create or edit a UTF-8 text file in the sandbox (paths relative to /home/user). "
            "Prefer this over heredocs / sed for writing and revising reports, notes, code and TODO.md: "
            "a str_replace changes one passage without re-sending the whole file. "
            "Actions: `view` (numbered lines; optional view_range [start, end], end -1 = EOF), "
            "`create` (write file_text, creating parent dirs; overwrites an existing file), "
            "`str_replace` (replace old_str, which must match the file EXACTLY — whitespace and "
            "indentation included — and be unique unless replace_all is true; never include the "
            "line-number prefixes shown by view), "
            "`insert` (insert new_str after line insert_line; 0 = top of file). "
            "Use execute_bash for everything else (binary files, moving/deleting, bulk edits)."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": list(ACTIONS),
                },
                "path": {
                    "type": "string",
                    "description": "File path, e.g. outputs/report.md (relative to /home/user, or absolute under it).",
                },
                "file_text": {"type": "string", "description": "create: the full file content."},
                "old_str": {"type": "string", "description": "str_replace: the exact text to replace."},
                "new_str": {"type": "string", "description": "str_replace: the replacement; insert: the text to insert."},
                "replace_all": {"type": "boolean", "description": "str_replace: replace every occurrence (default false)."},
                "insert_line": {"type": "integer", "description": "insert: line number to insert after (0 = top)."},
                "view_range": {
                    "type": "array", "items": {"type": "integer"},
                    "description": "view: [start, end] 1-based inclusive; end -1 = to end of file.",
                },
            },
            "required": ["action", "path"],
        },
    },
}


class EditError(Exception):
    """A refusal the model can act on — rendered as the tool's stderr."""


def resolve_path(path: Any, read_only_dirs: Iterable[str] = (),
                 write: bool = False) -> Tuple[str, str]:
    """(absolute, workspace-relative) path for `path`, confined to /home/user.

    The sandbox is the agent's own machine, so confinement is not a security
    boundary — bash reaches everywhere. It keeps edit_file inside the tree the
    workspace scan, the outputs/ upload and the snapshot cover.

    `read_only_dirs` are root-level dirs the turn manages itself (the project
    mirror). They are `chmod a-w` in the sandbox, but e2b's files.write ignores
    that (verified live 2026-10-27: it overwrote a 444 file in a 555 dir), so
    the refusal has to happen here.
    """
    if not isinstance(path, str) or not path.strip():
        raise EditError("`path` is required, e.g. outputs/report.md")
    raw = path.strip()
    norm = posixpath.normpath(raw if raw.startswith("/") else f"{SANDBOX_HOME}/{raw}")
    if not norm.startswith(SANDBOX_HOME + "/"):
        raise EditError(f"{raw}: path must be inside {SANDBOX_HOME}/ — use execute_bash for other locations")
    rel = norm[len(SANDBOX_HOME) + 1:]
    top = rel.split("/", 1)[0]
    if write and top in set(read_only_dirs):
        raise EditError(f"{rel}: " + _READ_ONLY_REASONS.get(
            top, f"{top}/ is read-only in this conversation"))
    return norm, rel


# Why a managed root dir refuses writes (keyed by the dir names the host uses:
# config.sandbox_project_dir / config.sandbox_memory_dir).
_READ_ONLY_REASONS = {
    "project": ("project/ is a read-only mirror of the project files — "
                "copy the file elsewhere (e.g. outputs/) and edit the copy"),
    "memories": ("memories/ is long-term memory — only the main agent's edit_file can write it; "
                 "put what should be remembered in your result instead"),
}


def check_stat(rel: str, *, exists: bool, is_dir: bool = False, is_file: bool = True,
               size: int = 0, max_bytes: int, kind: str = "") -> None:
    """Refuse what edit_file must not read, from a stat — BEFORE the read, which
    would pull the whole file into memory (on the host: the single worker)."""
    if not exists:
        raise EditError(f"{rel} does not exist (use action `create` to make it)")
    if is_dir:
        raise EditError(f"{rel} is a directory — use execute_bash (ls / find) to list it")
    if not is_file:
        raise EditError(f"{rel} is not a regular file" + (f" ({kind})" if kind else ""))
    if size > max_bytes:
        raise EditError(f"{rel} is {size} bytes — too large for edit_file "
                        f"(max {max_bytes}); use execute_bash (sed, python3) instead")


def decode_text(raw: bytes, rel: str, max_bytes: int) -> str:
    """The file as text, or an EditError naming why it is not editable."""
    if len(raw) > max_bytes:
        raise EditError(f"{rel} is {len(raw)} bytes — too large for edit_file "
                        f"(max {max_bytes}); use execute_bash (sed, python3) instead")
    if b"\x00" in raw:
        raise EditError(f"{rel} looks like a binary file — edit_file only handles text; use execute_bash")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        raise EditError(f"{rel} is not valid UTF-8 — edit_file only handles UTF-8 text; use execute_bash")


def _lines(text: str) -> List[str]:
    """Lines without terminators; a trailing newline does not add an empty line."""
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    return lines


def line_count(text: str) -> int:
    return len(_lines(text))


def _numbered(lines: List[str], first: int) -> List[str]:
    """`cat -n` style — the prefix the tool description tells the model to drop."""
    return [f"{n:6}\t{line.rstrip(chr(13))}" for n, line in enumerate(lines, start=first)]


def render_view(text: str, view_range: Any, max_chars: int) -> str:
    lines = _lines(text)
    total = len(lines)
    if total == 0:
        return "(empty file)"
    start, end = 1, total
    if view_range is not None:
        if (not isinstance(view_range, list) or len(view_range) != 2
                or not all(isinstance(v, int) and not isinstance(v, bool) for v in view_range)):
            raise EditError("view_range must be two integers [start, end] (end -1 = to end of file)")
        start, end = view_range
        if end == -1:
            end = total
        if not 1 <= start <= total:
            raise EditError(f"view_range start {start} is outside the file (1–{total})")
        if end < start:
            raise EditError(f"view_range end {end} is before start {start}")
        end = min(end, total)
    out: List[str] = []
    used = 0
    shown_to = start - 1
    for row in _numbered(lines[start - 1:end], start):
        if out and used + len(row) + 1 > max_chars:
            break
        out.append(row)
        used += len(row) + 1
        shown_to += 1
    body = "\n".join(out)
    if shown_to < end:
        body += (f"\n[showing lines {start}–{shown_to} of {total}; "
                 f"view with view_range [{shown_to + 1}, -1] to continue]")
    return body


def _line_of(text: str, idx: int) -> int:
    return text.count("\n", 0, idx) + 1


def snippet(text: str, first_line: int, n_lines: int) -> str:
    """Numbered lines around an edit: what the file looks like there now."""
    lines = _lines(text)
    if not lines:
        return "(empty file)"
    lo = max(1, first_line - SNIPPET_CONTEXT)
    hi = min(len(lines), first_line + max(n_lines, 1) - 1 + SNIPPET_CONTEXT)
    rows = _numbered(lines[lo - 1:hi], lo)
    if len(rows) > SNIPPET_MAX_LINES:
        rows = rows[:SNIPPET_MAX_LINES] + [f"     …\t[{len(rows) - SNIPPET_MAX_LINES} more lines]"]
    return "\n".join(rows)


def apply_str_replace(text: str, old: Any, new: Any,
                      replace_all: Any = False) -> Tuple[str, int, int, int]:
    """(new_text, replacements, first changed line, lines in the replacement)."""
    if not isinstance(old, str) or old == "":
        raise EditError("str_replace needs a non-empty old_str")
    if new is None:
        new = ""
    if not isinstance(new, str):
        raise EditError("new_str must be a string")
    if old == new:
        raise EditError("old_str and new_str are identical — nothing to change")
    count = text.count(old)
    if count == 0 and "\r\n" in text and "\n" in old and "\r\n" not in old:
        # A CRLF file viewed through numbered lines reads like LF text; match
        # the model's LF version against it and keep the file's own endings.
        old, new = old.replace("\n", "\r\n"), new.replace("\n", "\r\n")
        count = text.count(old)
    if count == 0:
        hint = ("leading/trailing whitespace differs — copy the exact text from a view"
                if old.strip() and old.strip() in text
                else "view the file and copy the exact text (whitespace and indentation included, "
                     "without the line-number prefixes)")
        raise EditError(f"old_str not found; {hint}")
    if count > 1 and not replace_all:
        lines, pos = [], text.find(old)
        while pos != -1 and len(lines) < MAX_LISTED_OCCURRENCES:
            lines.append(_line_of(text, pos))
            pos = text.find(old, pos + 1)
        more = "…" if count > len(lines) else ""
        raise EditError(f"old_str appears {count} times (lines {', '.join(map(str, lines))}{more}); "
                        "include more surrounding text to make it unique, or set replace_all: true")
    idx = text.find(old)
    if replace_all:
        new_text = text.replace(old, new)
    else:
        new_text = text[:idx] + new + text[idx + len(old):]
        count = 1
    return new_text, count, _line_of(text, idx), new.count("\n") + 1


def apply_insert(text: str, insert_line: Any, new: Any) -> Tuple[str, int, int]:
    """(new_text, first inserted line, lines inserted)."""
    if not isinstance(new, str) or new == "":
        raise EditError("insert needs a non-empty new_str")
    total = len(_lines(text))
    if not isinstance(insert_line, int) or isinstance(insert_line, bool):
        raise EditError(f"insert needs insert_line: an integer 0–{total} (0 = top of file)")
    if not 0 <= insert_line <= total:
        raise EditError(f"insert_line {insert_line} is outside the file (0–{total})")
    eol = "\r\n" if "\r\n" in text else "\n"
    chunks = text.splitlines(keepends=True)
    if insert_line == total and chunks and not chunks[-1].endswith(("\n", "\r")):
        chunks[-1] += eol  # appending after an unterminated last line
    block = new if new.endswith("\n") else new + eol
    new_text = "".join(chunks[:insert_line]) + block + "".join(chunks[insert_line:])
    return new_text, insert_line + 1, len(_lines(block))


def check_action(action: Any) -> str:
    if action not in ACTIONS:
        raise EditError(f"unknown action {action!r} — use one of: {', '.join(ACTIONS)}")
    return action


def needs_read(action: str) -> bool:
    """Whether `apply_edit` needs the current file text (create does not)."""
    return action != "create"


def apply_edit(args: Dict[str, Any], text: Optional[str], rel: str, existed: bool,
               *, view_max_chars: int, max_bytes: int) -> Tuple[Optional[str], str]:
    """One edit_file call, minus the I/O: (content to write or None, stdout).

    `text` is the current file (None for create, which never reads it);
    `existed` only shapes create's message. Raises EditError on refusal —
    the callers turn that into exit 1 with the reason on stderr.
    """
    action = check_action(args.get("action"))
    if action == "view":
        return None, render_view(text or "", args.get("view_range"), view_max_chars)
    if action == "create":
        new_text = args.get("file_text")
        if not isinstance(new_text, str):
            raise EditError("create needs file_text (use an empty string for an empty file)")
        if len(new_text.encode("utf-8")) > max_bytes:
            raise EditError(f"file_text is larger than edit_file allows ({max_bytes} bytes); "
                            "write it with execute_bash")
        n = line_count(new_text)
        return new_text, (f"Overwrote {rel} ({n} lines)." if existed
                          else f"Created {rel} ({n} lines).")
    if action == "str_replace":
        new_text, count, line, n = apply_str_replace(
            text or "", args.get("old_str"), args.get("new_str"), args.get("replace_all"))
        head = (f"Replaced {count} occurrences in {rel}; the first now reads:"
                if count > 1 else f"Replaced in {rel}; it now reads:")
    else:
        new_text, line, n = apply_insert(text or "", args.get("insert_line"), args.get("new_str"))
        head = f"Inserted {n} line(s) into {rel} after line {line - 1}:"
    return new_text, head + "\n" + snippet(new_text, line, n)


def display_command(args: Dict[str, Any]) -> str:
    """What the activity feed shows for an edit_file call.

    The frontend renders every tool call from one `command` string (row icon +
    narrative, the detail panel's terminal box, persisted segments), so an edit
    is shown as a readable pseudo-command headed `edit_file <action> <path>` —
    the header is what `classifyCommand` keys on. It is built field by field in
    schema order, so while arguments stream in (partially extracted fields) the
    string only grows and can be sent as deltas. The model never sees it.
    """
    def s(key: str) -> Optional[str]:
        v = args.get(key)
        return v if isinstance(v, str) else None

    action = s("action") or ""
    path = s("path")
    out = f"edit_file {action}"
    if path is not None:
        out += f" {path}"
    if action == "view":
        rng = args.get("view_range")
        if isinstance(rng, list) and len(rng) == 2:
            out += f" [{rng[0]}, {rng[1]}]"
    elif action == "create":
        if s("file_text") is not None:
            out += "\n" + s("file_text")
    elif action == "str_replace":
        if s("old_str") is not None:
            out += "\n─── 原文 ───\n" + s("old_str")
        if s("new_str") is not None:
            out += "\n─── 替换为 ───\n" + s("new_str")
        if args.get("replace_all") is True:
            out += "\n─── 全部替换 ───"
    elif action == "insert":
        line = args.get("insert_line")
        if isinstance(line, int) and not isinstance(line, bool):
            out += f"\n─── 插入到第 {line} 行之后 ───"
        if s("new_str") is not None:
            out += "\n" + s("new_str")
    return out
