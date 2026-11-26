#!/usr/bin/env python3
"""
dra-task — hand long work to a task of its own (Javis main line only).

A task is an ordinary conversation linked to the main line, with its own
context and workspace; it runs in the background and its end comes back to
you as a `[任务完成]` / `[任务失败]` event. This stub only validates its
arguments and reports them on stderr

    __DRA_JAVIS__ {"tool": "task", "action": "start", "title": "…", "brief": "…"}

and the main-agent loop REPLACES this command's output with the outcome.
Must be a standalone command.

Exit codes describe only the arguments (0 accepted, 2 bad usage).
"""

import json
import os
import sys

JAVIS_MARKER = "__DRA_JAVIS__"
MAX_BRIEF = 12000      # config.javis_task_brief_max_chars (drift-guarded by a test)
MAX_TITLE = 80         # config.javis_task_title_max_chars
MAX_MESSAGE = 4000     # config.javis_task_send_max_chars
MAX_GET = 20           # config.javis_task_get_max_files
MAX_FILES = 20         # config.javis_handover_max_files

USAGE = """usage:
  dra-task start --title "short title" [--project NAME] [--file PATH]... "brief"
  dra-task start --title "short title" [--project NAME] [--file PATH]... --brief-file BRIEF.md
  dra-task list                 running, queued and recently ended tasks
  dra-task result ID            a finished task's full answer and result files
  dra-task cancel ID            stop a running task / drop a queued one
  dra-task retry ID             carry on a failed / interrupted task: same conversation,
                                workspace, brief and access (a stopped one: only when the
                                owner asks)
  dra-task files ID [DIR]       list a task's workspace (all of it, or one directory)
  dra-task get ID PATH...       copy files from a task's workspace into yours (tasks/ID/...)
  dra-task send ID [--file PATH]... "message"
                                more instructions: reaches a running task at its next
                                step, or continues an ended one (or --message-file F)
  dra-task answer ID [--file PATH]... "text"
                                answer the question a task asked you ([任务提问])
  dra-task ask-owner ID         pass that question on to the owner

--file hands the task a copy of a file (repeatable, at most 20 and 2 GB per
command, 1 GB each; 200 MB each in a cloud sandbox); it finds them in its
from_javis/. No need to split a file under that. PATH is a file of your own
workspace (`upload/x.pdf`, `outputs/x.md`) or another task's original
(`tasks/ID/outputs/x.md`). One bad path and nothing is started or sent. A
directory is not a file: zip it first.

The task cannot see your workspace. The brief is all it gets besides memory,
the project and these files: make it self-contained — the goal, what the owner said, constraints, what "done"
looks like. Use a task for long work (research, multi-step builds); keep
quick things in the main line. Only in Javis's main line; a standalone
command (no pipes, redirects, `;`, `&&`).
"""


def _parse(argv):
    if argv and argv[0] == "list":
        if len(argv) != 1:
            return None, "list takes no arguments"
        return {"tool": "task", "action": "list"}, None
    if len(argv) > 2 and argv[0] == "ask-owner":
        argv = argv[:2]        # the task's own question is what the owner sees
    if argv and argv[0] in ("result", "cancel", "retry", "ask-owner"):
        if len(argv) != 2:
            return None, f"{argv[0]} needs exactly one ID"
        return {"tool": "task", "action": argv[0], "id": argv[1]}, None
    if argv and argv[0] == "files":
        if len(argv) not in (2, 3):
            return None, "files needs an ID (and optionally one directory)"
        payload = {"tool": "task", "action": "files", "id": argv[1]}
        if len(argv) == 3:
            payload["dir"] = argv[2]
        return payload, None
    if argv and argv[0] == "get":
        if len(argv) < 3:
            return None, "get needs an ID and at least one path"
        if len(argv) - 2 > MAX_GET:
            return None, f"at most {MAX_GET} paths per call"
        return {"tool": "task", "action": "get", "id": argv[1], "paths": argv[2:]}, None
    if argv and argv[0] in ("send", "answer"):
        if len(argv) < 3:
            return None, f"{argv[0]} needs an ID and a message"
        words, files, message_file = [], [], None
        i = 2
        while i < len(argv):
            w = argv[i]
            if w in ("--file", "--message-file"):
                if i + 1 >= len(argv) or not argv[i + 1].strip():
                    return None, f"{w} needs a path"
                if w == "--file":
                    files.append(argv[i + 1].strip())
                else:
                    message_file = argv[i + 1]
                i += 2
            else:
                words.append(w)
                i += 1
        message = " ".join(words).strip()
        if message_file:
            if message:
                return None, "give the message either inline or with --message-file, not both"
            try:
                with open(message_file, encoding="utf-8") as f:
                    message = f.read().strip()
            except OSError as e:
                return None, f"cannot read {message_file}: {e.strerror}"
        if len(files) > MAX_FILES:
            return None, f"at most {MAX_FILES} --file per command"
        if not message:
            return None, f"{argv[0]} needs a message"
        if len(message) > MAX_MESSAGE:
            return None, f"message too long ({len(message)} chars, max {MAX_MESSAGE})"
        payload = {"tool": "task", "action": argv[0], "id": argv[1], "message": message}
        if files:
            payload["files"] = files
        return payload, None
    if not argv or argv[0] != "start":
        return None, "unknown command"
    title = project = brief_file = None
    words, files = [], []
    i = 1
    while i < len(argv):
        w = argv[i]
        if w in ("--title", "--project", "--brief-file", "--file"):
            if i + 1 >= len(argv) or (w == "--file" and not argv[i + 1].strip()):
                return None, f"{w} needs a value"
            v = argv[i + 1]
            if w == "--file":
                files.append(v.strip())
            elif w == "--title":
                title = v
            elif w == "--project":
                project = v
            else:
                brief_file = v
            i += 2
        elif w.startswith("--"):
            return None, f"unknown flag {w}"
        else:
            words.append(w)
            i += 1
    title = " ".join((title or "").split())
    if not title:
        return None, "start needs --title"
    if len(title) > MAX_TITLE:
        return None, f"title too long ({len(title)} chars, max {MAX_TITLE})"
    brief = " ".join(words).strip()
    if brief_file:
        if brief:
            return None, "give the brief either inline or with --brief-file, not both"
        try:
            with open(brief_file, encoding="utf-8") as f:
                brief = f.read().strip()
        except OSError as e:
            return None, f"cannot read {brief_file}: {e.strerror}"
    if not brief:
        return None, "start needs a brief"
    if len(brief) > MAX_BRIEF:
        return None, f"brief too long ({len(brief)} chars, max {MAX_BRIEF})"
    if len(files) > MAX_FILES:
        return None, f"at most {MAX_FILES} --file per command"
    payload = {"tool": "task", "action": "start", "title": title, "brief": brief}
    if project:
        payload["project"] = project
    if files:
        payload["files"] = files
    return payload, None


def main(argv, prog):
    if not argv or argv[0] in ("-h", "--help"):
        print(USAGE, file=sys.stderr)
        return 0 if argv else 2
    if os.environ.get("DRA_IN_SUBAGENT") == "1":
        print(f"{prog}: only the main agent starts tasks.", file=sys.stderr)
        return 2
    payload, err = _parse(argv)
    if err:
        print(f"{prog}: {err}\n\n{USAGE}", file=sys.stderr)
        return 2
    print(f"{JAVIS_MARKER} {json.dumps(payload, ensure_ascii=False)}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:], os.path.basename(sys.argv[0])))
