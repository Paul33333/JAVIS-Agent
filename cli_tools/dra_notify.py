#!/usr/bin/env python3
"""
dra-notify — send the owner a notice (Javis main line only).

The notice is kept by the BACKEND and shown by the owner's web UI: a toast,
a desktop notification when the tab is in the background, and an unread
count on the Javis entry until they open the main line. This stub validates
its arguments and reports them on stderr

    __DRA_JAVIS__ {"tool": "notify", "text": "…", "files": ["…"]}

and the main-agent loop REPLACES this command's output with the outcome.
Like dra-ask it must be a standalone command.

Exit codes describe only the arguments (0 accepted, 2 bad usage).
"""

import json
import os
import sys

JAVIS_MARKER = "__DRA_JAVIS__"
MAX_TEXT = 2000
MAX_FILES = 5        # mirrors config.javis_notify_max_files (drift-guarded)

USAGE = """usage:
  dra-notify "message"                 notify the owner now
  dra-notify --message-file NOTE.md    the message from a file
  dra-notify --file PATH "message"     attach a deliverable (repeatable, at most 5)

Only in Javis's main line. Keep it short (a notification shows ~2 lines):
say what happened and what, if anything, they should do. Details belong in
the main line or a file under outputs/. Must be a standalone command (no
pipes, redirects, `;`, `&&`).

--file attaches a file the owner opens with one click: `outputs/x.md` (your
own workspace) or `tasks/ID/outputs/x.html` (a task's file — the owner gets
the task's original, never a copy). It must exist, or nothing is sent.
Attach deliverables instead of spelling their paths in the message.
"""


def _parse(argv):
    words, message_file, files = [], None, []
    i = 0
    while i < len(argv):
        w = argv[i]
        if w == "--file":
            if i + 1 >= len(argv) or not argv[i + 1].strip():
                return None, "--file needs a path"
            files.append(argv[i + 1].strip())
            i += 2
        elif w == "--message-file":
            if i + 1 >= len(argv):
                return None, "--message-file needs a path"
            message_file = argv[i + 1]
            i += 2
        elif w.startswith("--"):
            return None, f"unknown flag {w}"
        else:
            words.append(w)
            i += 1
    text = " ".join(words).strip()
    if message_file:
        if text:
            return None, "give the message either inline or with --message-file, not both"
        try:
            with open(message_file, encoding="utf-8") as f:
                text = f.read().strip()
        except OSError as e:
            return None, f"cannot read {message_file}: {e.strerror}"
    if not text:
        return None, "empty message"
    if len(text) > MAX_TEXT:
        return None, f"message too long ({len(text)} chars, max {MAX_TEXT}); put details in the main line"
    if len(files) > MAX_FILES:
        return None, f"at most {MAX_FILES} --file attachments"
    payload = {"tool": "notify", "text": text}
    if files:
        payload["files"] = files
    return payload, None


def main(argv, prog):
    if not argv or argv[0] in ("-h", "--help"):
        print(USAGE, file=sys.stderr)
        return 0 if argv else 2
    if os.environ.get("DRA_IN_SUBAGENT") == "1":
        print(f"{prog}: only the main agent talks to the owner.", file=sys.stderr)
        return 2
    payload, err = _parse(argv)
    if err:
        print(f"{prog}: {err}\n\n{USAGE}", file=sys.stderr)
        return 2
    print(f"{JAVIS_MARKER} {json.dumps(payload, ensure_ascii=False)}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:], os.path.basename(sys.argv[0])))
