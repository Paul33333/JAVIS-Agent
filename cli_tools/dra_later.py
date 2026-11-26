#!/usr/bin/env python3
"""
dra-later — set a follow-up for yourself (Javis main line only).

The backend keeps the timer (a one-time scheduled task); when it is due, the
note comes back to you as a `[定时提醒]` event in a new main-line turn. This
stub only validates its arguments and reports them on stderr

    __DRA_JAVIS__ {"tool": "later", "action": "add", "at": "2026-11-20 09:00", "note": "…"}

and the main-agent loop REPLACES this command's output with the outcome.
Must be a standalone command.

Exit codes describe only the arguments (0 accepted, 2 bad usage).
"""

import json
import os
import sys

JAVIS_MARKER = "__DRA_JAVIS__"
MAX_NOTE = 4000

USAGE = """usage:
  dra-later --at "YYYY-MM-DD HH:MM" "note"   follow up at a wall-clock time (the owner's time zone)
  dra-later --in 2h "note"                   follow up after a delay: 90s, 30m, 2h, 3d
  dra-later list                             your pending follow-ups (id, due time, note)
  dra-later cancel ID                        drop one

The note is what your future self will read when it is due: make it
self-contained — what to do, why, what to check. Only in Javis's main line.
Must be a standalone command (no pipes, redirects, `;`, `&&`).
"""


def _parse(argv):
    if argv and argv[0] == "list" and len(argv) == 1:
        return {"tool": "later", "action": "list"}, None
    if argv and argv[0] == "cancel":
        if len(argv) != 2:
            return None, "cancel needs exactly one ID"
        return {"tool": "later", "action": "cancel", "id": argv[1]}, None
    at = within = None
    words = []
    i = 0
    while i < len(argv):
        w = argv[i]
        if w in ("--at", "--in"):
            if i + 1 >= len(argv):
                return None, f"{w} needs a value"
            if w == "--at":
                at = argv[i + 1]
            else:
                within = argv[i + 1]
            i += 2
        elif w.startswith("--"):
            return None, f"unknown flag {w}"
        else:
            words.append(w)
            i += 1
    if bool(at) == bool(within):
        return None, "give exactly one of --at or --in"
    note = " ".join(words).strip()
    if not note:
        return None, "the follow-up needs a note"
    if len(note) > MAX_NOTE:
        return None, f"note too long ({len(note)} chars, max {MAX_NOTE})"
    payload = {"tool": "later", "action": "add", "note": note}
    if at:
        payload["at"] = at
    else:
        payload["in"] = within
    return payload, None


def main(argv, prog):
    if not argv or argv[0] in ("-h", "--help"):
        print(USAGE, file=sys.stderr)
        return 0 if argv else 2
    if os.environ.get("DRA_IN_SUBAGENT") == "1":
        print(f"{prog}: only the main agent sets follow-ups.", file=sys.stderr)
        return 2
    payload, err = _parse(argv)
    if err:
        print(f"{prog}: {err}\n\n{USAGE}", file=sys.stderr)
        return 2
    print(f"{JAVIS_MARKER} {json.dumps(payload, ensure_ascii=False)}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:], os.path.basename(sys.argv[0])))
