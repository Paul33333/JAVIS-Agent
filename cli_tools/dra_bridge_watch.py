#!/usr/bin/env python3
"""
dra_bridge_watch — the sandbox half of the host sub-agent bridge's listening
side (backend: subagent_bridge.py). Not a user command.

In `host` sub-agent mode, `dra-subagent` cannot call the model from the
sandbox, so it drops a request file into <dir>/req/ and waits for the backend
to answer in <dir>/res/. This process runs for the turn as ONE background e2b
command and tells the backend about every request on stdout, one JSON line
each:

    {"req": {...the request...}}
    {"cancel": "<id>"}          the requesting process was told to stop
    {"bad": "<id>", "error": "…"}

Every pending request (and cancel) is reported again when the process starts:
after a dropped connection the backend restarts it, and requests it missed in
between are not lost (the backend deduplicates by id). Stdlib only.
"""

import json
import os
import sys
import time

POLL_SECONDS = 0.3
REQUEST_MAX_BYTES = 1_000_000


def _emit(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def scan(root, reported):
    """One pass: report what is new. `reported` holds (kind, id) pairs."""
    req_dir = os.path.join(root, "req")
    cancel_dir = os.path.join(root, "cancel")
    for d in (req_dir, cancel_dir):
        os.makedirs(d, exist_ok=True)
    for name in sorted(os.listdir(req_dir)):
        if not name.endswith(".json"):
            continue  # a request being written (`.tmp`, renamed into place)
        rid = name[:-5]
        if ("req", rid) in reported:
            continue
        reported.add(("req", rid))
        path = os.path.join(req_dir, name)
        try:
            if os.path.getsize(path) > REQUEST_MAX_BYTES:
                _emit({"bad": rid, "error": "request too large"})
                continue
            with open(path, encoding="utf-8") as fh:
                req = json.load(fh)
        except (OSError, ValueError) as e:
            _emit({"bad": rid, "error": f"unreadable request: {e}"})
            continue
        _emit({"req": req})
    for rid in sorted(os.listdir(cancel_dir)):
        if ("cancel", rid) not in reported:
            reported.add(("cancel", rid))
            _emit({"cancel": rid})


def main():
    root = sys.argv[1] if len(sys.argv) > 1 else "/tmp/dra_bridge"
    reported = set()
    while True:
        try:
            scan(root, reported)
        except OSError:
            pass
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
