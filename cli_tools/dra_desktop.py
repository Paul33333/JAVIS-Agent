#!/usr/bin/env python3
"""
dra-desktop / dra-computer-use — the virtual desktop, from inside the sandbox.

These are ordinary sandbox commands (the same shape as dra-look): the shell
does the composing, so redirects, `&&` chains and quoting all work. What they
cannot do is reach the desktop machine — that is a SECOND e2b sandbox owned by
the backend, and only the backend holds the credentials for it.

So they validate their arguments and report them on stderr:

    __DRA_DESKTOP__ {"action": "click", "x": 512, "y": 360}
    __DRA_CU__ {"name": "gh_login", "task": "...", "timeout": 1200}

Whoever launched the command (the backend's main-agent loop) picks the marker
up, runs the action / the computer-use loop against the desktop sandbox, and
REPLACES this command's output with the real result — plus a fresh screenshot,
attached to the tool message. The marker itself is stripped and never reaches
the model.

Two consequences of that split, both deliberate:
  * exit codes here describe only the ARGUMENTS (0 accepted, 2 bad usage).
    Whether the desktop action then succeeded comes back in the replaced
    output — so do not branch on `dra-desktop … && …` expecting the action's
    result. One action per bash call is the intended shape.
  * markers are only understood by the backend. Inside a sub-agent
    (DRA_IN_SUBAGENT=1) there is no such reader, so these commands refuse
    rather than print a line nothing will ever consume.

Installed under both names; the behaviour is chosen by argv[0].
"""

import json
import os
import sys

DESKTOP_MARKER = "__DRA_DESKTOP__"
CU_MARKER = "__DRA_CU__"

# Actions the backend's desktop layer implements (see desktop_manager.execute_action).
ACTIONS = {
    "screenshot": 0, "open-url": 1, "launch": 1, "click": 2, "right-click": 2,
    "double-click": 2, "type": -1, "press": -1, "scroll": -1, "drag": 4,
    "status": 0, "ask-human": -1,
}

USAGE = """usage:
  dra-desktop screenshot
  dra-desktop open-url URL
  dra-desktop launch APP
  dra-desktop click X Y | right-click X Y | double-click X Y
  dra-desktop type "text"
  dra-desktop press KEY | press "ctrl, c"
  dra-desktop scroll up|down [N]
  dra-desktop drag X Y X2 Y2
  dra-desktop status
  dra-desktop ask-human "what the user should do"

  dra-computer-use NAME --task "..." [--context "..."] [--timeout SECONDS] [--output text|json]

One desktop action per command: each action returns its own fresh screenshot,
so chaining them buys nothing and the exit code describes only the arguments.
"""


def _in_subagent() -> bool:
    return os.environ.get("DRA_IN_SUBAGENT") == "1"


def _refuse_in_subagent(tool: str) -> int:
    print(
        f"{tool}: the virtual desktop is driven by the main agent, not by a "
        "sub-agent — a marker printed here would never be executed. Do this "
        "step yourself from the main agent (dra-desktop / dra-computer-use), "
        "or have the main agent do it before/after this sub-task.",
        file=sys.stderr,
    )
    return 2


def _parse_desktop(argv):
    """(payload, error). Coordinates arrive as strings and are validated here
    for SHAPE only — the desktop layer re-checks them against the real screen
    size, which is the authority."""
    if not argv:
        return None, "missing action"
    action = argv[0].strip()
    rest = argv[1:]
    if action not in ACTIONS:
        return None, f"unknown action '{action}'"
    payload = {"action": action.replace("-", "_")}
    if action == "open-url":
        if not rest:
            return None, "open-url needs a URL"
        payload["url"] = rest[0]
    elif action == "launch":
        if not rest:
            return None, "launch needs an app name"
        payload["app"] = rest[0]
    elif action in ("click", "right-click", "double-click"):
        if len(rest) < 2:
            return None, f"{action} needs X Y"
        try:
            payload["x"], payload["y"] = int(rest[0]), int(rest[1])
        except ValueError:
            return None, f"{action} coordinates must be integers (got {rest[0]!r} {rest[1]!r})"
    elif action == "type":
        text = " ".join(rest)
        if not text:
            return None, "type needs the text to type"
        payload["text"] = text
    elif action == "press":
        keys = [k for k in ",".join(rest).split(",") if k.strip()]
        if not keys:
            return None, "press needs a key"
        payload["keys"] = ",".join(k.strip() for k in keys)
    elif action == "scroll":
        direction = rest[0] if rest else "down"
        if direction not in ("up", "down"):
            return None, "scroll direction must be up or down"
        payload["direction"] = direction
        if len(rest) > 1:
            try:
                payload["amount"] = int(rest[1])
            except ValueError:
                return None, "scroll amount must be an integer"
    elif action == "drag":
        if len(rest) < 4:
            return None, "drag needs X Y X2 Y2"
        try:
            payload.update(x=int(rest[0]), y=int(rest[1]),
                           x2=int(rest[2]), y2=int(rest[3]))
        except ValueError:
            return None, "drag coordinates must be integers"
    elif action == "ask-human":
        text = " ".join(rest).strip()
        if not text:
            return None, "ask-human needs a short instruction for the user"
        payload["text"] = text
    return payload, None


def _parse_cu(argv):
    name, task, context, timeout, output = None, None, None, None, "text"
    i = 0
    while i < len(argv):
        w = argv[i]
        if w == "--task":
            if i + 1 >= len(argv) or task is not None:
                return None, "duplicate or missing --task"
            task = argv[i + 1]
            i += 2
        elif w == "--context":
            if i + 1 >= len(argv):
                return None, "missing --context value"
            context = argv[i + 1]
            i += 2
        elif w == "--timeout":
            if i + 1 >= len(argv) or not (argv[i + 1].isascii() and argv[i + 1].isdigit()):
                return None, "--timeout needs a whole number of seconds"
            timeout = int(argv[i + 1])
            i += 2
        elif w == "--output":
            if i + 1 >= len(argv) or argv[i + 1] not in ("text", "json"):
                return None, "--output must be text or json"
            output = argv[i + 1]
            i += 2
        elif w.startswith("--"):
            return None, f"unknown flag {w}"
        elif name is None:
            name = w
            i += 1
        else:
            return None, "only one NAME is allowed"
    if not name:
        return None, "a NAME is required (e.g. gh_login)"
    if not task:
        return None, 'a --task "..." is required'
    payload = {"name": name, "task": task}
    if context:
        payload["context"] = context
    if timeout:
        payload["timeout"] = timeout
    if output:
        payload["output"] = output
    return payload, None


def main(argv, prog):
    if not argv or argv[0] in ("-h", "--help"):
        print(USAGE, file=sys.stderr)
        return 0 if argv else 2
    if _in_subagent():
        return _refuse_in_subagent(prog)

    if prog == "dra-computer-use":
        payload, err = _parse_cu(argv)
        marker = CU_MARKER
    else:
        payload, err = _parse_desktop(argv)
        marker = DESKTOP_MARKER
    if err:
        print(f"{prog}: {err}\n\n{USAGE}", file=sys.stderr)
        return 2

    # stderr, like dra-look: stdout stays clean so the backend's replacement
    # text is the whole of what the model reads for this command.
    print(f"{marker} {json.dumps(payload, ensure_ascii=False)}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    prog = os.path.basename(sys.argv[0])
    sys.exit(main(sys.argv[1:], prog))
