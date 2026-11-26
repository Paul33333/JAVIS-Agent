#!/usr/bin/env python3
"""List — and with --apply, move — paused e2b workspaces whose sandbox was
made from an older template (javis.md §P3.27 P3).

After rebuilding the code-sandbox template (scripts/build_sandbox_templates.py),
bump DRA_E2B_TEMPLATE_VERSION and run this from the deployment's directory
(the database is ./conversations.db). Each listed workspace is zipped in its
old sandbox, unpacked into a new one of the current template, checked file by
file count, and the conversation pointed at it; the old sandbox is killed.

Only this deployment's sandboxes are touched (their `deployment` metadata),
and only conversations idle for --idle-minutes (default 10): a turn must not
run while its workspace moves. Stopping the backend first is the safe way.

    python scripts/migrate_e2b_workspaces.py                    # list only
    python scripts/migrate_e2b_workspaces.py --apply            # move them
    python scripts/migrate_e2b_workspaces.py --apply --conversation ID
"""

import argparse
import asyncio
import os
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import db  # noqa: E402
from core.config import config  # noqa: E402
from sandbox import e2b_persist  # noqa: E402


async def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--apply", action="store_true", help="move them (default: list only)")
    ap.add_argument("--conversation", help="only this conversation")
    ap.add_argument("--idle-minutes", type=float, default=10)
    args = ap.parse_args()
    if not e2b_persist.enabled():
        print("e2b pause / resume is not on here (DRA_SANDBOX_BACKEND=e2b, DRA_E2B_PERSIST=pause).")
        return 2
    await db.init_db()
    await e2b_persist.load_deployment()
    current = config.e2b_template_version
    stale = []
    for api_key in config.e2b_api_keys:
        for info in await asyncio.to_thread(e2b_persist._list_own_blocking, api_key):
            md = info.metadata or {}
            if md.get("template") != current and md.get("conversation"):
                stale.append((md["conversation"], info.sandbox_id, md.get("template")))
    if args.conversation:
        stale = [s for s in stale if s[0] == args.conversation]
    if not stale:
        print(f"No workspace on a template older than {current!r}.")
        return 0
    now = datetime.now(timezone.utc)
    rc = 0
    for conv_id, sid, version in stale:
        conv = await db.get_conversation(conv_id)
        if conv is None:
            print(f"- {conv_id}: sandbox {sid} (template {version}) — conversation gone; the housekeeping audit kills it")
            continue
        newest = e2b_persist.parse_key(await e2b_persist.newest_key(conv_id))
        if not newest or newest[1] != sid:
            print(f"- {conv_id}: sandbox {sid} is not its current one — skipped")
            continue
        idle_min = (now - datetime.fromisoformat(conv["updated_at"])).total_seconds() / 60
        line = f"- {conv_id} 「{(conv.get('title') or '')[:30]}」: sandbox {sid}, template {version} → {current}"
        if idle_min < args.idle_minutes:
            print(line + f" — active {idle_min:.0f} min ago, skipped")
            continue
        if not args.apply:
            print(line)
            continue
        try:
            key = await e2b_persist.migrate(conv_id)
            print(line + f" — moved to {e2b_persist.parse_key(key)[1]}")
        except Exception as e:
            print(line + f" — FAILED: {e}")
            rc = 1
    if not args.apply:
        print("\nDry run. Add --apply to move them.")
    return rc


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
