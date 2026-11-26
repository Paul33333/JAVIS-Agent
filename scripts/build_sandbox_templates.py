#!/usr/bin/env python3
"""Build the custom e2b templates the sandboxes start from.

    python -m venv .venv-templates
    .venv-templates/bin/pip install -r requirements-templates.txt
    .venv-templates/bin/python scripts/build_sandbox_templates.py            # both
    .venv-templates/bin/python scripts/build_sandbox_templates.py --only code

Building needs e2b SDK >= 2.3. The backend is on 2.x too, so its own
environment works; requirements-templates.txt is the minimal build-only set
for a separate venv.

What goes in, and why only this:
  * code    — e2b's `code-interpreter-v1` + cli_tools/sandbox_requirements.txt
              (pinned). Saves the ~4 s pip run every new sandbox did.
  * desktop — e2b's `desktop` + a CJK font (WenQuanYi Micro Hei). Saves the
              ~6 s apt install every computer-use turn did.
Our own CLI scripts are NOT baked in: they change with the backend, and a
template that lags a deploy would run stale tools. They are uploaded per
sandbox in one request instead. No secrets either — anything set at build time
stays in the image.

Afterwards put the printed names into .env (DRA_SANDBOX_TEMPLATE /
DRA_DESKTOP_TEMPLATE) and restart the backend. Rebuild whenever
sandbox_requirements.txt changes; until then install.sh notices the mismatch
and installs the pinned versions itself, so a stale template is slower, never
wrong. Checkouts that share one e2b team must use different names: the
defaults are <DRA_TEMPLATE_PREFIX>-sandbox / -desktop (prefix from the
environment or .env, default `dra`).
"""

import argparse
import os
import sys
import time

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REQUIREMENTS = os.path.join(REPO, "cli_tools", "sandbox_requirements.txt")
DESKTOP_APT = ["fonts-wqy-microhei"]


def pinned_requirements() -> list:
    out = []
    for line in open(REQUIREMENTS, encoding="utf-8"):
        line = line.split("#", 1)[0].strip()
        if line:
            out.append(line)
    return out


def e2b_api_key() -> str:
    key = os.environ.get("E2B_API_KEY", "")
    if not key:
        try:
            from dotenv import dotenv_values
            key = (dotenv_values(os.path.join(REPO, ".env")).get("e2b_api_keys") or "").split(",")[0]
        except ImportError:
            pass
    key = key.strip()
    if not key:
        sys.exit("No e2b API key: set E2B_API_KEY or e2b_api_keys in .env")
    return key


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    prefix = os.environ.get("DRA_TEMPLATE_PREFIX", "").strip()
    if not prefix:
        try:
            from dotenv import dotenv_values
            prefix = (dotenv_values(os.path.join(REPO, ".env")).get("DRA_TEMPLATE_PREFIX") or "").strip()
        except ImportError:
            pass
    prefix = prefix or "dra"
    ap.add_argument("--code-name", default=f"{prefix}-sandbox", help="template name for the code sandbox")
    ap.add_argument("--desktop-name", default=f"{prefix}-desktop", help="template name for the desktop sandbox")
    ap.add_argument("--only", choices=["code", "desktop"], help="build just one of them")
    args = ap.parse_args()

    try:
        from e2b import Template
    except ImportError:
        sys.exit("e2b SDK >= 2.3 required — use the separate venv (see the docstring)")

    key = e2b_api_key()
    builds = []
    if args.only in (None, "code"):
        builds.append(("DRA_SANDBOX_TEMPLATE", args.code_name,
                       Template().from_template("code-interpreter-v1")
                       .pip_install(pinned_requirements())))
    if args.only in (None, "desktop"):
        builds.append(("DRA_DESKTOP_TEMPLATE", args.desktop_name,
                       Template().from_template("desktop")
                       .apt_install(DESKTOP_APT)
                       .run_cmd("fc-cache -f", user="root")))

    env_lines = []
    for env_name, name, template in builds:
        print(f"building {name} …", flush=True)
        t0 = time.time()
        info = Template.build(template, name, api_key=key)
        print(f"  {name}: built in {time.time() - t0:.0f}s (template_id {info.template_id})", flush=True)
        env_lines.append(f"{env_name}={name}")
    print("\nAdd to .env, then restart the backend:\n  " + "\n  ".join(env_lines))


if __name__ == "__main__":
    main()
