#!/bin/bash
# install.sh - Install the dra-* CLI tools into the sandbox

set -e

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
BIN_DIR="/usr/local/bin"

echo "=== Installing CLI tools ==="

install_tool() {
    local src="$1"
    local cmd="$2"
    
    if [ ! -f "$src" ]; then
        echo "WARNING: $src not found, skipping $cmd"
        return
    fi
    
    cp "$src" "$BIN_DIR/$cmd"
    chmod 755 "$BIN_DIR/$cmd"
    echo "  ✅ $cmd installed"
}

install_tool "$SCRIPT_DIR/dra_search.py"    "dra-search"
install_tool "$SCRIPT_DIR/dra_open_url.py"  "dra-open-url"
install_tool "$SCRIPT_DIR/dra_subagent.py"  "dra-subagent"
install_tool "$SCRIPT_DIR/dra_look.py"      "dra-look"
install_tool "$SCRIPT_DIR/dra_tools.py"     "dra-tools"
# The virtual desktop, from the main agent's shell. One file, two names: the
# backend installs both, and it dispatches on argv[0].
install_tool "$SCRIPT_DIR/dra_desktop.py"   "dra-desktop"
install_tool "$SCRIPT_DIR/dra_desktop.py"   "dra-computer-use"
# General human-in-the-loop question (marker consumed by the backend).
install_tool "$SCRIPT_DIR/dra_ask.py"       "dra-ask"
# Background sub-agent management (marker consumed by the backend).
install_tool "$SCRIPT_DIR/dra_agents.py"    "dra-agents"
# Scheduled-task proposals (marker consumed by the backend; the user confirms).
install_tool "$SCRIPT_DIR/dra_schedule.py"  "dra-schedule"
# The user's MCP connectors (remote MCP servers; credentials added by the
# egress proxy, never in the sandbox).
install_tool "$SCRIPT_DIR/dra_mcp.py"       "dra-mcp"
# Javis main line: message the owner / set a follow-up (markers consumed by
# the backend).
install_tool "$SCRIPT_DIR/dra_notify.py"    "dra-notify"
install_tool "$SCRIPT_DIR/dra_later.py"     "dra-later"
install_tool "$SCRIPT_DIR/dra_watch.py"     "dra-watch"
install_tool "$SCRIPT_DIR/dra_task.py"      "dra-task"

# Shared context-compaction module: dra-subagent imports it from its own
# directory (it is the SAME file the host runs — see context_compaction.py),
# so the notes a sub-agent continues from have exactly the host's shape.
install_tool "$SCRIPT_DIR/context_compaction.py" "context_compaction.py"
# Shared edit_file logic: dra-subagent's edit_file tool imports it the same
# way (the host's main agent runs the identical file).
install_tool "$SCRIPT_DIR/file_editor.py" "file_editor.py"
# Which failed model calls go again: dra-subagent shares the host's rules.
install_tool "$SCRIPT_DIR/model_retry.py" "model_retry.py"

# Python dependencies: the pinned list in sandbox_requirements.txt. A custom
# template (DRA_SANDBOX_TEMPLATE) already has them — then this is a ~0.1 s
# check instead of a ~4 s pip run; any mismatch (default template, a template
# built before a pin changed) installs exactly the pinned versions.
REQ="$SCRIPT_DIR/sandbox_requirements.txt"
if python3 - "$REQ" <<'PY'
import re, sys
from importlib.metadata import PackageNotFoundError, version
ok = True
for line in open(sys.argv[1]):
    m = re.match(r"\s*([A-Za-z0-9_.-]+)==([^\s#]+)", line)
    if not m:
        continue
    try:
        ok = ok and version(m.group(1)) == m.group(2)
    except PackageNotFoundError:
        ok = False
sys.exit(0 if ok else 1)
PY
then
    echo "  ✅ Python deps already installed (pinned)"
else
    pip install -r "$REQ" --quiet --break-system-packages 2>/dev/null \
        || pip install -r "$REQ" --quiet 2>/dev/null || true
fi

mkdir -p /home/user/outputs /home/user/research /home/user/data /home/user/temp /home/user/agents /home/user/logs/subagents
chmod -R 777 /home/user/outputs /home/user/research /home/user/data /home/user/temp /home/user/agents /home/user/logs

echo "=== CLI tools installation complete ==="
echo "Available commands: dra-search, dra-open-url, dra-subagent, dra-look, dra-tools, dra-desktop, dra-computer-use, dra-ask, dra-agents, dra-schedule, dra-mcp, dra-notify, dra-later, dra-watch, dra-task"
echo "Run 'dra-tools' for a full overview."