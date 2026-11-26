#!/usr/bin/env python3
"""List / sync / prune the e2b egress secrets this checkout uses.

    python scripts/sandbox_secrets.py                  # list (dry run)
    python scripts/sandbox_secrets.py --sync           # create the missing ones now
    python scripts/sandbox_secrets.py --prune          # show stale ones it would delete
    python scripts/sandbox_secrets.py --prune --apply  # delete them

Names are `dra-<kind>-<sha256(value)[:12]>` (see sandbox_secrets.py), so a
rotated key leaves its old secret behind — and the project quota is small
(Hobby: 10). `--prune` deletes `dra-` secrets of the kinds THIS checkout uses
(tavily / model) whose value is no longer configured here. Another checkout
sharing the e2b project with DIFFERENT keys of the same kind would lose its
secrets — run it from a checkout whose .env matches the others (it then just
re-creates nothing). Nothing is deleted without --apply. Values are never
printed: the API does not return them.
"""

import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.config import config  # noqa: E402  (loads .env)
from sandbox import sandbox_secrets as ss  # noqa: E402


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--sync", action="store_true", help="create the secrets this checkout needs")
    ap.add_argument("--prune", action="store_true", help="find stale dra- secrets of this checkout's kinds")
    ap.add_argument("--apply", action="store_true", help="with --prune: actually delete")
    args = ap.parse_args()

    try:
        from e2b import Secret
    except ImportError:
        sys.exit("e2b SDK >= 2.61 required")

    pairs, _host, _model, _tavily = ss.wanted_secrets()
    wanted = {name for name, _ in pairs}
    kinds = {name.split("-")[1] for name in wanted}
    if args.sync:
        config.sandbox_secrets = True
        ss.reset()
        print("sync:", "ok" if ss.ensure_secrets() else "FAILED (see log)")

    for api_key in dict.fromkeys(config.e2b_api_keys):
        names = ss.existing_secret_names(api_key)
        print(f"\ne2b project …{api_key[-4:]}: {len(names)} secret(s)")
        stale = []
        for name in sorted(names):
            parts = name.split("-")
            ours = name.startswith(ss.NAME_PREFIX) and len(parts) == 3 and parts[1] in kinds
            mark = "in use here" if name in wanted else ("STALE" if ours else "not managed here")
            print(f"  {name:32} {mark}")
            if ours and name not in wanted:
                stale.append(name)
        missing = sorted(wanted - set(names))
        if missing:
            print("  missing (created on the next sandbox, or --sync):", ", ".join(missing))
        if args.prune:
            for name in stale:
                if args.apply:
                    Secret.destroy(name, api_key=api_key)
                    print(f"  deleted {name}")
                else:
                    print(f"  would delete {name}  (add --apply)")


if __name__ == "__main__":
    main()
