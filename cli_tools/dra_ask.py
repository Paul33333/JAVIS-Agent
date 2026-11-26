#!/usr/bin/env python3
"""
dra-ask — ask the user a question from inside the sandbox.

This is an ordinary sandbox command, but it cannot reach the user: the human
answer arrives over the backend's own HTTP/SSE channel. So the command
validates its arguments and reports them on stderr:

    __DRA_ASK__ {"prompt": "Which market?", "options": ["中国", "美国"]}

The backend's main-agent loop extracts the marker, parks the tool call until
the user answers in the browser card (or the timeout fires), and REPLACES this
command's output with the answer. The marker itself never reaches the model.

Two consequences, both deliberate:
  * The command returns in milliseconds; the WAIT happens on the backend.
    Anything chained after it (`dra-ask … && next`) runs before any answer
    exists, which is why the prompt requires it to be a lone command and the
    backend rejects chained forms.
  * Markers are only understood by the backend. Inside a sub-agent
    (DRA_IN_SUBAGENT=1) there is no such reader, so this command refuses
    rather than print a line nothing will ever consume.

Exit codes describe only the arguments (0 accepted, 2 bad usage). The answer
and its status come back in the replaced output.
"""

import json
import os
import sys

ASK_MARKER = "__DRA_ASK__"
# The backend caps the prompt at 2000 chars; this is a transport sanity bound
# so a pathological argv cannot truncate the one-line marker.
MAX_PAYLOAD_CHARS = 64_000

USAGE = """usage:
  dra-ask "question"
  dra-ask "question" --options "A|B|C"
  dra-ask "question" --timeout SECONDS [--default "fallback answer"]
  dra-ask --javis "question"      (a Javis task only) ask Javis, not the user: for
                                  material you lack or a brief that is unclear; it
                                  goes to the user if Javis cannot answer

Ask the user a question and wait for the answer. Use it only when the answer
materially changes the work and you cannot determine it yourself. Write the
question in the user's language; prefer 2-5 short options (the user can always
type a free-form answer instead).

The command returns immediately in the sandbox; the backend parks the tool
call and replaces the output with the answer. Therefore it MUST be a
standalone command: no pipes, redirects, `&`, `;`, `&&`, loops, heredocs or
command substitution. Anything chained after it runs before the answer exists
and the question is rejected.

Exit codes: 0 = arguments accepted, 2 = bad usage.
"""


def _in_subagent() -> bool:
    return os.environ.get("DRA_IN_SUBAGENT") == "1"


def _refuse_in_subagent() -> int:
    print(
        "dra-ask: only the main agent can ask the user — a sub-agent's marker "
        "would never reach the backend. Continue with the most reasonable "
        "assumption and state it in your result.",
        file=sys.stderr,
    )
    return 2


def _parse(argv):
    """(payload, error). Flags may appear before or after the question; all
    non-flag words are joined into the question. `--` ends flag parsing."""
    prompt_parts = []
    options = None
    timeout = None
    default = None
    i = 0
    end_of_flags = False
    javis = False
    while i < len(argv):
        w = argv[i]
        if end_of_flags:
            prompt_parts.append(w)
            i += 1
        elif w == "--":
            end_of_flags = True
            i += 1
        elif w == "--javis":
            javis = True
            i += 1
        elif w == "--options":
            if i + 1 >= len(argv):
                return None, "missing --options value (e.g. --options \"A|B\")"
            if options is not None:
                return None, "duplicate --options"
            options = [o.strip() for o in argv[i + 1].split("|") if o.strip()]
            i += 2
        elif w == "--timeout":
            if i + 1 >= len(argv):
                return None, "missing --timeout value"
            if timeout is not None:
                return None, "duplicate --timeout"
            if not (argv[i + 1].isascii() and argv[i + 1].isdigit()):
                return None, "--timeout needs a whole number of seconds"
            timeout = int(argv[i + 1])
            i += 2
        elif w == "--default":
            if i + 1 >= len(argv):
                return None, "missing --default value"
            if default is not None:
                return None, "duplicate --default"
            default = argv[i + 1]
            i += 2
        elif w.startswith("-") and w != "-":
            return None, f"unknown flag {w}"
        else:
            prompt_parts.append(w)
            i += 1

    prompt = " ".join(prompt_parts).strip()
    if not prompt:
        return None, "missing question"

    payload = {"prompt": prompt}
    if javis:
        payload["to"] = "javis"
    if options:
        payload["options"] = options
    if timeout is not None:
        payload["timeout"] = timeout
    if default:
        payload["default"] = default
    return payload, None


def main(argv, prog):
    if not argv or argv[0] in ("-h", "--help"):
        print(USAGE, file=sys.stderr)
        return 0 if argv else 2
    if _in_subagent():
        return _refuse_in_subagent()

    payload, err = _parse(argv)
    if err:
        print(f"{prog}: {err}\n\n{USAGE}", file=sys.stderr)
        return 2

    line = json.dumps(payload, ensure_ascii=False)
    if len(line) > MAX_PAYLOAD_CHARS:
        print(
            f"{prog}: question is too long ({len(line)} chars, max "
            f"{MAX_PAYLOAD_CHARS}); shorten it.",
            file=sys.stderr,
        )
        return 2

    # stderr, like dra-look/dra-desktop: stdout stays clean so the backend's
    # replacement text is the whole of what the model reads for this command.
    print(f"{ASK_MARKER} {line}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:], os.path.basename(sys.argv[0])))
