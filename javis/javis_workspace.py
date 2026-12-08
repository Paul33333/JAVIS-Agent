"""The main line's workspace, swept by the host (javis.md §P3.6).

The main line never ends, so its workspace only grew: 540 MB after three weeks
(scratch at the top level, reading copies, a package cache, rescued files), and
a daily model turn deciding file by file what to keep could not keep up — it
erred on keeping, and once deleted what was still in use. Here the place a file
is in says how long it lives, and nothing is judged:

- `temp/` and loose files at the top (TODO.md and dotfiles aside): scratch,
  gone `javis_sweep_scratch_hours` after their last change;
- `tasks/`: reading copies of a task's files (`dra-task get` fetches them
  again), gone `javis_sweep_copies_days` after they were fetched;
- `~/.cache`: package caches, files untouched for `javis_sweep_cache_days`.

`outputs/`, `research/`, `upload/` and the mirrors are never touched: what
must last is put there (the main-line prompt says so). The sweep runs inside
the sandbox at the start of a main-line turn, at most every
`javis_sweep_interval_hours`, so it is the same on docker and e2b. `find`
does not follow links (`-P`), so nothing outside these folders can be reached.
"""
import time
from typing import Dict

from core.config import config

_last: Dict[str, float] = {}


def due(conversation_id: str) -> bool:
    """Whether this turn sweeps (and from now on, the next one waits)."""
    now = time.monotonic()
    last = _last.get(conversation_id)
    if last is not None and now - last < config.javis_sweep_interval_hours * 3600:
        return False
    _last[conversation_id] = now
    return True


def sweep_script() -> str:
    """The shell command: prints one line per removed file, never fails."""
    scratch = max(1, int(config.javis_sweep_scratch_hours * 60))
    copies = max(1, int(config.javis_sweep_copies_days))
    cache = max(1, int(config.javis_sweep_cache_days))
    return (
        "cd /home/user 2>/dev/null || exit 0\n"
        f"[ -d temp ] && find -P temp -mindepth 1 -type f -mmin +{scratch} -print -delete\n"
        f"find -P . -maxdepth 1 -type f ! -name TODO.md ! -name '.*' -mmin +{scratch} -print -delete\n"
        f"[ -d tasks ] && find -P tasks -mindepth 1 -type f -mtime +{copies} -print -delete\n"
        f"[ -d .cache ] && find -P .cache -mindepth 1 -type f -mtime +{cache} -delete\n"
        "for d in temp tasks .cache; do [ -d $d ] && find -P $d -mindepth 1 -type d -empty -delete; done\n"
        "exit 0\n"
    )
