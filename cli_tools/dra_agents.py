#!/usr/bin/env python3
"""
dra-agents — manage this turn's BACKGROUND sub-agents (main agent only).

Background sub-agents (`dra-subagent NAME --task "…" --background`) are jobs
the BACKEND runs and tracks, so this command cannot see them from inside the
sandbox. It validates its arguments and reports them on stderr:

    __DRA_AGENTS__ {"action": "wait", "names": ["market"], "timeout": 600}

The backend's main-agent loop extracts the marker, does the work (waits,
cancels, continues a finished agent…) and REPLACES this command's output with
the answer. The marker itself never reaches the model. Like dra-ask, it must
be a standalone command: the stub returns at once, so anything chained after
it would run before the backend acted.

Exit codes describe only the arguments (0 accepted, 2 bad usage).
"""

import json
import os
import sys

AGENTS_MARKER = "__DRA_AGENTS__"
MAX_PAYLOAD_CHARS = 64_000

USAGE = """usage:
  dra-agents list                         status of every background sub-agent of this turn
  dra-agents wait [NAME ...] [--all] [--timeout SECONDS]
                                          wait until one of them (or --all) finishes and get
                                          the results; returns early if the user sends you a
                                          message, or at the timeout (default 600)
  dra-agents result NAME                  the full result of a finished sub-agent
  dra-agents cancel NAME                  stop a running sub-agent
  dra-agents send NAME "message" [--timeout SECONDS]
                                          give a FINISHED sub-agent a follow-up instruction:
                                          it continues in the background with its whole
                                          previous context and work directory

Start one with: dra-subagent NAME --task "..." --background
You are notified automatically when a background sub-agent finishes — you do
not need to poll. Must be a standalone command (no pipes, redirects, `;`, `&&`).
"""


def _parse(argv):
    if not argv:
        return None, "missing action"
    action, rest = argv[0], argv[1:]
    if action in ("list", "status"):
        if rest:
            return None, f"{action} takes no arguments"
        return {"action": "list"}, None

    timeout, wait_all = None, False
    words = []
    i = 0
    while i < len(rest):
        w = rest[i]
        if w == "--timeout":
            if i + 1 >= len(rest) or not (rest[i + 1].isascii() and rest[i + 1].isdigit()):
                return None, "--timeout needs a whole number of seconds"
            timeout = int(rest[i + 1])
            i += 2
        elif w == "--all":
            wait_all = True
            i += 1
        elif w.startswith("--"):
            return None, f"unknown flag {w}"
        else:
            words.append(w)
            i += 1

    if action == "wait":
        payload = {"action": "wait", "names": words, "all": wait_all}
        if timeout is not None:
            payload["timeout"] = timeout
        return payload, None
    if wait_all:
        return None, "--all is only for wait"
    if action in ("result", "cancel"):
        if len(words) != 1:
            return None, f"{action} needs exactly one NAME"
        return {"action": action, "name": words[0]}, None
    if action == "send":
        if len(words) < 2:
            return None, 'send needs NAME and a message: dra-agents send NAME "message"'
        payload = {"action": "send", "name": words[0], "message": " ".join(words[1:]).strip()}
        if not payload["message"]:
            return None, "empty message"
        if timeout is not None:
            payload["timeout"] = timeout
        return payload, None
    return None, f"unknown action {action!r}"


def main(argv, prog):
    if not argv or argv[0] in ("-h", "--help"):
        print(USAGE, file=sys.stderr)
        return 0 if argv else 2
    if os.environ.get("DRA_IN_SUBAGENT") == "1":
        print(f"{prog}: only the main agent manages background sub-agents.", file=sys.stderr)
        return 2
    payload, err = _parse(argv)
    if err:
        print(f"{prog}: {err}\n\n{USAGE}", file=sys.stderr)
        return 2
    line = json.dumps(payload, ensure_ascii=False)
    if len(line) > MAX_PAYLOAD_CHARS:
        print(f"{prog}: arguments too long ({len(line)} chars)", file=sys.stderr)
        return 2
    print(f"{AGENTS_MARKER} {line}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:], os.path.basename(sys.argv[0])))
