"""
The setup code: what the deployment's first account (its owner and admin)
registers with.

Without it, whoever reached a new deployment first became its owner: on a
server, a scanner could beat the person installing it. While the database
has no account, the code lives in one file beside it (0600: the account that
runs the backend, and root); the backend logs a register link carrying it at
boot, and start.sh prints that link. `db.register_user` compares it under its
write lock, so only one first account can use it, and the endpoint then
removes the file. A deployment that already has accounts never makes one.
"""

import asyncio
import os
import secrets
from typing import Optional

from core import db
from core.config import logger

FILE_NAME = "javis_setup_code"


def path() -> str:
    return os.path.join(os.path.dirname(os.path.abspath(db.DB_PATH)), FILE_NAME)


def read() -> Optional[str]:
    try:
        with open(path(), encoding="utf-8") as f:
            return f.read().strip() or None
    except FileNotFoundError:
        return None


def ensure() -> str:
    """The current code; one is made if there is none. Written to a private
    temporary file and linked into place, so a reader never sees half a code
    and two concurrent calls agree on one."""
    if code := read():
        return code
    p = path()
    tmp = f"{p}.{secrets.token_hex(4)}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(secrets.token_urlsafe(12) + "\n")   # 96 bits, like an invite
        try:
            os.link(tmp, p)
        except FileExistsError:
            pass
    finally:
        os.remove(tmp)
    return read() or ""


def remove() -> None:
    try:
        os.remove(path())
    except FileNotFoundError:
        pass


async def prepare() -> Optional[str]:
    """While the deployment has no account: the code (made if missing),
    logged with the register link. Otherwise None, and a stale file goes."""
    if await db.has_users():
        await asyncio.to_thread(remove)
        return None
    code = await asyncio.to_thread(ensure)
    logger.warning(f"🔑 No account yet. The first one to register becomes the owner and needs the setup code "
                   f"{code} (also in {path()}): open /register?invite={code} on this deployment's address.")
    return code
