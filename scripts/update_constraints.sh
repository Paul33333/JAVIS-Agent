#!/usr/bin/env bash
#
# Re-lock constraints.txt and check it for known vulnerabilities (needs uv).
#   bash scripts/update_constraints.sh            # every package to its newest allowed version
#   bash scripts/update_constraints.sh pyjwt idna # only these; the rest stay as they are
# Then run the test suite in a fresh virtualenv before committing.

set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
command -v uv >/dev/null || { echo "需要 uv：https://docs.astral.sh/uv/" >&2; exit 1; }

tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
# Without the `-c constraints.txt` line: the lock must not constrain its own update.
for f in requirements.txt requirements-dev.txt; do grep -v '^-c ' "$f" > "$tmp/$f"; done
grep -v '^#' constraints.txt > "$tmp/constraints.txt"   # the current pins, kept unless upgraded
grep '^#' constraints.txt > "$tmp/head"

args=()
if [ $# -eq 0 ]; then args=(--upgrade); else for p in "$@"; do args+=(-P "$p"); done; fi
(cd "$tmp" && uv pip compile -q --universal --python-version 3.11 --no-header --no-annotate \
    "${args[@]}" requirements-dev.txt -o constraints.txt)
cat "$tmp/head" "$tmp/constraints.txt" > constraints.txt
uvx -q pip-audit -r "$tmp/constraints.txt" --no-deps --disable-pip
