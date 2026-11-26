#!/usr/bin/env python3
"""
dra-schedule — propose a scheduled task (定时任务) to the user, or list the
user's existing ones (main agent only).

The agent cannot create a scheduled task. It proposes one: this command
validates the arguments and reports them on stderr,

    __DRA_SCHEDULE__ {"action": "propose", "name": "…", "prompt": "…",
                      "schedule": {"type": "daily", "time": "09:00"}, …}

and the backend's main-agent loop re-validates them with the scheduler's own
rules, puts a 定时任务草稿 card into the conversation and REPLACES this
command's output with the outcome. Only the user's click on the card (then
保存 in the task editor) creates the task — the connectors it may use are
chosen there too. Like dra-ask it must be a standalone command, and inside a
sub-agent (DRA_IN_SUBAGENT=1) nothing reads the marker, so it refuses.

Exit codes describe only the arguments (0 accepted, 2 bad usage).
"""

import json
import os
import re
import sys

SCHEDULE_MARKER = "__DRA_SCHEDULE__"
MAX_PAYLOAD_CHARS = 64_000
# The backend's caps (config.scheduled_prompt_max_chars / name_max_chars) are
# the real limit; this only keeps a pathological file out of the marker line.
MAX_PROMPT_FILE_CHARS = 32_000

USAGE = """usage:
  dra-schedule list                   the user's existing scheduled tasks (read-only)
  dra-schedule propose --name NAME (--prompt TEXT | --prompt-file PATH) WHEN
                       [--mode javis|new|continue] [--timezone ZONE]

  WHEN is one of:
    --daily HH:MM                     every day
    --weekly DAYS@HH:MM               DAYS: mon,wed,fri | weekdays | weekends | 0-6 (0 = Monday)
    --monthly DAY@HH:MM               DAY: 1-31 (short months use their last day)
    --once YYYY-MM-DDTHH:MM           one run, local wall time
    --every N[h|d]                    every N hours (or days)

  --mode javis      each run comes back to Javis's main line as an event
                    (the default in the main line)
  --mode new        each run starts a fresh conversation (the default elsewhere)
  --mode continue   every run continues one conversation: it sees the previous
                    results and workspace files (good for tracking changes)
  --timezone ZONE   IANA zone, e.g. Asia/Shanghai (default: the user's)

Proposes a recurring or later task to the USER: a card appears in the chat and
nothing is created until the user confirms it there. Use it only when the user
asks for something to run on a schedule or at a later time. Run `list` first
when the request may duplicate an existing task, or when the user asks about
their tasks; the agent cannot edit or delete tasks (the user does, on the
定时任务 page). The prompt runs
unattended without this conversation, so make it self-contained (goal, scope,
sources, output format). Must be a standalone command (no pipes, redirects,
`;`, `&&`); write a long prompt to a file first and pass --prompt-file.

Exit codes: 0 = arguments accepted, 2 = bad usage.
"""

_DAY_NAMES = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6,
              "monday": 0, "tuesday": 1, "wednesday": 2, "thursday": 3, "friday": 4,
              "saturday": 5, "sunday": 6}
_TIME_RE = re.compile(r"^([01]?\d|2[0-3]):[0-5]\d$")
_WHEN_FLAGS = ("--daily", "--weekly", "--monthly", "--once", "--every")


def _time(s):
    s = s.strip()
    if not _TIME_RE.match(s):
        raise ValueError(f"time {s!r} must be HH:MM (24-hour)")
    return s.zfill(5)


def _days(s):
    s = s.strip().lower()
    if s in ("weekdays", "workdays"):
        return [0, 1, 2, 3, 4]
    if s == "weekends":
        return [5, 6]
    out = set()
    for part in s.split(","):
        part = part.strip()
        if part in _DAY_NAMES:
            out.add(_DAY_NAMES[part])
        elif part.isascii() and part.isdigit() and 0 <= int(part) <= 6:
            out.add(int(part))
        else:
            raise ValueError(f"unknown day {part!r} (mon..sun or 0-6, 0 = Monday)")
    if not out:
        raise ValueError("no days given")
    return sorted(out)


def _split_at(value, flag):
    if "@" not in value:
        raise ValueError(f"{flag} needs WHAT@HH:MM, e.g. {flag} {'mon,thu' if flag == '--weekly' else '1'}@09:00")
    what, _, t = value.rpartition("@")
    return what, _time(t)


def _schedule(flag, value):
    if flag == "--daily":
        return {"type": "daily", "time": _time(value)}
    if flag == "--weekly":
        days, t = _split_at(value, flag)
        return {"type": "weekly", "days": _days(days), "time": t}
    if flag == "--monthly":
        day, t = _split_at(value, flag)
        if not (day.isascii() and day.isdigit() and 1 <= int(day) <= 31):
            raise ValueError("--monthly day must be 1-31")
        return {"type": "monthly", "day": int(day), "time": t}
    if flag == "--once":
        v = value.strip().replace(" ", "T")
        if not re.match(r"^\d{4}-\d{2}-\d{2}T\d{1,2}:\d{2}$", v):
            raise ValueError("--once needs YYYY-MM-DDTHH:MM (local wall time)")
        d, t = v.split("T")
        return {"type": "once", "run_at": f"{d}T{_time(t)}"}
    # --every
    m = re.match(r"^(\d+)\s*([hd]?)$", value.strip().lower())
    if not m:
        raise ValueError("--every needs N, Nh or Nd, e.g. --every 6h")
    hours = int(m.group(1)) * (24 if m.group(2) == "d" else 1)
    return {"type": "interval", "hours": hours}


def _parse(argv):
    if not argv:
        return None, "missing action"
    action, rest = argv[0], argv[1:]
    if action == "list":
        if rest:
            return None, "list takes no arguments"
        return {"action": "list"}, None
    if action != "propose":
        return None, f"unknown action {action!r} (list | propose)"
    opts = {}
    i = 0
    while i < len(rest):
        flag = rest[i]
        if flag not in ("--name", "--prompt", "--prompt-file", "--mode", "--timezone") + _WHEN_FLAGS:
            return None, f"unexpected argument {flag!r}"
        if i + 1 >= len(rest):
            return None, f"{flag} needs a value"
        if flag in opts or (flag in _WHEN_FLAGS and any(f in opts for f in _WHEN_FLAGS)):
            return None, f"{flag} given twice (one schedule per task)" if flag in _WHEN_FLAGS else f"{flag} given twice"
        opts[flag] = rest[i + 1]
        i += 2

    name = " ".join(opts.get("--name", "").split())
    if not name:
        return None, "--name is required"
    if "--prompt" in opts and "--prompt-file" in opts:
        return None, "give --prompt or --prompt-file, not both"
    if "--prompt-file" in opts:
        try:
            with open(opts["--prompt-file"], encoding="utf-8") as f:
                prompt = f.read(MAX_PROMPT_FILE_CHARS + 1)
        except OSError as e:
            return None, f"cannot read --prompt-file: {e.strerror or e}"
        if len(prompt) > MAX_PROMPT_FILE_CHARS:
            return None, f"--prompt-file is longer than {MAX_PROMPT_FILE_CHARS} characters"
    else:
        prompt = opts.get("--prompt", "")
    prompt = prompt.strip()
    if not prompt:
        return None, "--prompt (or --prompt-file) is required and must not be empty"

    when = [f for f in _WHEN_FLAGS if f in opts]
    if not when:
        return None, "a schedule is required: --daily, --weekly, --monthly, --once or --every"
    try:
        schedule = _schedule(when[0], opts[when[0]])
    except ValueError as e:
        return None, str(e)

    payload = {"action": "propose", "name": name, "prompt": prompt, "schedule": schedule}
    # No --mode: the backend picks the conversation's default (`javis` in
    # Javis's main line, else `new`).
    if "--mode" in opts:
        mode = opts["--mode"]
        if mode not in ("new", "continue", "javis"):
            return None, "--mode must be new, continue or javis"
        payload["conversation_mode"] = mode
    tz = opts.get("--timezone", "").strip()
    if tz:
        payload["timezone"] = tz
    return payload, None


def main(argv, prog):
    if not argv or argv[0] in ("-h", "--help"):
        print(USAGE, file=sys.stderr)
        return 0 if argv else 2
    if os.environ.get("DRA_IN_SUBAGENT") == "1":
        print(f"{prog}: only the main agent can use scheduled tasks — "
              "say in your result what should be scheduled.", file=sys.stderr)
        return 2
    payload, err = _parse(argv)
    if err:
        print(f"{prog}: {err}\n\n{USAGE}", file=sys.stderr)
        return 2
    line = json.dumps(payload, ensure_ascii=False)
    if len(line) > MAX_PAYLOAD_CHARS:
        print(f"{prog}: arguments too long ({len(line)} chars)", file=sys.stderr)
        return 2
    print(f"{SCHEDULE_MARKER} {line}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:], os.path.basename(sys.argv[0])))
