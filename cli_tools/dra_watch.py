#!/usr/bin/env python3
"""
dra-watch — keep an eye on something without spending model calls (Javis main line only).

The BACKEND runs the watch: it fetches the URL on an interval, extracts a
value and tests the condition deterministically, and only when the condition
holds does it start a main-line turn (`[盯梢触发]`). This stub validates its
arguments and reports them on stderr

    __DRA_JAVIS__ {"tool": "watch", "action": "add", "kind": "url", "url": "…", …}

and the main-agent loop REPLACES this command's output with the outcome.
Must be a standalone command.

Exit codes describe only the arguments (0 accepted, 2 bad usage).
"""

import json
import os
import sys

JAVIS_MARKER = "__DRA_JAVIS__"
MAX_NOTE = 2000

USAGE = """usage:
  dra-watch test --url URL [--json PATH | --regex RE] [CONDITION]
                                  fetch once and show what would be watched (nothing saved)
  dra-watch add  --url URL [--json PATH | --regex RE] [CONDITION] [--every 30m] [--once] "note"
  dra-watch add  --feed URL [--every 1h] [--once] "note"
                                  fire on new RSS / Atom entries (e.g. GitHub .../releases.atom)
  dra-watch list                  your active watches
  dra-watch cancel ID

CONDITION (default --changed):
  --changed            the extracted value changes
  --above N | --below N  a number crosses N (fires when it BECOMES true)
  --contains TEXT      the value starts to contain TEXT

--json PATH  a value from a JSON API, e.g. bitcoin.usd or data[0].price (prefer
             an API over a web page: pages change for unrelated reasons)
--regex RE   from the page text; the first group if it has one
--every      how often to check (minimum 5 minutes; default 30m)
--once       remove the watch after it fires once

Always `dra-watch test` first and check the value is the one you mean. The
note is what you will read when it fires: say what to do and why.
Only in Javis's main line. Must be a standalone command.
"""

_FLAGS_WITH_VALUE = {"--url": "url", "--feed": "url", "--json": "json", "--regex": "regex",
                     "--above": "above", "--below": "below", "--contains": "contains", "--every": "every"}


def _parse(argv):
    if not argv:
        return None, "missing action"
    action, rest = argv[0], argv[1:]
    if action == "list":
        return ({"tool": "watch", "action": "list"}, None) if not rest else (None, "list takes no arguments")
    if action == "cancel":
        return ({"tool": "watch", "action": "cancel", "id": rest[0]}, None) if len(rest) == 1 else \
            (None, "cancel needs exactly one ID")
    if action not in ("add", "test"):
        return None, f"unknown action {action!r}"
    p = {"tool": "watch", "action": action}
    words = []
    ops = []
    i = 0
    while i < len(rest):
        w = rest[i]
        if w in _FLAGS_WITH_VALUE:
            if i + 1 >= len(rest):
                return None, f"{w} needs a value"
            key, val = _FLAGS_WITH_VALUE[w], rest[i + 1]
            if w in ("--url", "--feed"):
                if "kind" in p:
                    return None, "give one --url or --feed"
                p["kind"] = w[2:]
            if key in ("above", "below", "contains"):
                ops.append(key)
                p["value"] = val
            else:
                p[key] = val
            i += 2
        elif w == "--changed":
            ops.append("changed")
            i += 1
        elif w == "--once":
            p["once"] = True
            i += 1
        elif w.startswith("--"):
            return None, f"unknown flag {w}"
        else:
            words.append(w)
            i += 1
    if "kind" not in p:
        return None, "give --url URL or --feed URL"
    if "json" in p and "regex" in p:
        return None, "give --json or --regex, not both"
    if len(ops) > 1:
        return None, "give one condition"
    if ops:
        p["op"] = ops[0]
    note = " ".join(words).strip()
    if action == "add" and not note:
        return None, "the watch needs a note: what to do when it fires"
    if len(note) > MAX_NOTE:
        return None, f"note too long ({len(note)} chars, max {MAX_NOTE})"
    p["note"] = note
    return p, None


def main(argv, prog):
    if not argv or argv[0] in ("-h", "--help"):
        print(USAGE, file=sys.stderr)
        return 0 if argv else 2
    if os.environ.get("DRA_IN_SUBAGENT") == "1":
        print(f"{prog}: only the main agent sets watches.", file=sys.stderr)
        return 2
    payload, err = _parse(argv)
    if err:
        print(f"{prog}: {err}\n\n{USAGE}", file=sys.stderr)
        return 2
    print(f"{JAVIS_MARKER} {json.dumps(payload, ensure_ascii=False)}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:], os.path.basename(sys.argv[0])))
