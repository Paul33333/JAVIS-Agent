"""
Where a deployment keeps what it writes: one directory, `JAVIS_DATA_DIR`
(default ./data), so a backup is one copy and `git pull` never touches it.
Logs and pid files stay in ./logs; configuration (.env) in the checkout.

Until 2026-11-26 these lived in the checkout's root under other names.
`migrate()` moves what it finds there into place, once, when the backend
starts, before anything opens it: on one filesystem that is a rename, so a
large workspace tree moves at once. It runs before `config` is imported, so
it reads .env itself and logs nothing (the caller logs what it returns).
"""

import os
import socket
from typing import List, Optional, Tuple

from dotenv import load_dotenv

load_dotenv()

# The checkout: code, cli_tools/, builtin_skills/ (data paths below are relative
# to the working directory instead, which start.sh / systemd set to it).
CHECKOUT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

DATA_DIR = os.path.abspath(os.environ.get("JAVIS_DATA_DIR", "").strip() or "data")
LOG_DIR = os.path.abspath("logs")


def path(*parts: str) -> str:
    return os.path.join(DATA_DIR, *parts)


# (name under DATA_DIR, where it was in the checkout, the variable that puts
# it somewhere else — then it is not moved).
LEGACY: List[Tuple[str, str, Optional[str]]] = [
    ("conversations.db", "conversations.db", None),
    ("conversations.db-wal", "conversations.db-wal", None),   # with the DB, or its last writes are lost
    ("conversations.db-shm", "conversations.db-shm", None),
    ("javis_setup_code", "javis_setup_code", None),
    ("javis_vapid.pem", "javis_vapid.pem", "JAVIS_VAPID_KEY_FILE"),
    ("workspaces", "workspaces", "DRA_WORKSPACE_DIR"),
    ("uploads", "uploaded_files", None),
    ("project_files", "project_files", None),
    ("files", "Downloads", None),
    ("previews", "preview_images", "JAVIS_PREVIEW_DIR"),
    ("desktop_profiles", "desktop_profiles", "JAVIS_DESKTOP_PROFILE_DIR"),
    ("handover", "javis_handover", "JAVIS_HANDOVER_DIR"),
    ("turn_logs", "QA_DATA", None),
]
# Directories nothing writes any more: removed when empty.
OBSOLETE_DIRS = ("IMAGE", "javis_files")


def _port_in_use() -> bool:
    host = os.environ.get("BIND_HOST", "127.0.0.1").strip() or "127.0.0.1"
    if host in ("0.0.0.0", "::"):
        host = "127.0.0.1"
    port = int(os.environ.get("BIND_PORT", "6333") or 6333)
    try:
        with socket.create_connection((host, port), timeout=0.5):
            return True
    except OSError:
        return False


def migrate(root: Optional[str] = None) -> List[str]:
    """Move the old layout into DATA_DIR; lines saying what happened. Nothing
    is moved while a backend answers on our port (it may hold the database
    open: this start fails to bind anyway), and nothing is merged: when both
    places have an item, the old one stays and is named."""
    root = os.path.abspath(root or os.getcwd())
    found = [(new, old, env) for new, old, env in LEGACY
             if not (env and os.environ.get(env, "").strip()) and os.path.lexists(os.path.join(root, old))]
    if not found:
        return []
    if _port_in_use():
        return [f"Old data layout left as it is: a backend is running on this port ({len(found)} item(s) to move)"]
    os.makedirs(DATA_DIR, mode=0o700, exist_ok=True)
    out = []
    for new, old, _ in found:
        src, dst = os.path.join(root, old), path(new)
        if os.path.abspath(src) == dst:
            continue
        if os.path.lexists(dst):
            out.append(f"Not moved: {src} (already have {dst})")
            continue
        os.rename(src, dst)
        out.append(f"Moved {src} → {dst}")
    for name in OBSOLETE_DIRS:
        try:
            os.rmdir(os.path.join(root, name))
        except OSError:
            pass
    old_log = os.path.join(root, "javis.log")
    if os.path.isfile(old_log) and not os.path.exists(os.path.join(LOG_DIR, "javis.log")):
        os.makedirs(LOG_DIR, exist_ok=True)
        os.rename(old_log, os.path.join(LOG_DIR, "javis.log"))
        out.append(f"Moved {old_log} → {os.path.join(LOG_DIR, 'javis.log')}")
    return out
