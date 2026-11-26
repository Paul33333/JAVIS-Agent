"""
Where the private previews live: a dra-look's image (`look-images/<conv>/…`)
and an image upload's chip thumbnail (`upload-thumbs/<owner>/…`).

With Aliyun OSS configured they go to the private bucket, as in DRA. Without
it (Javis, javis.md §P3.34) they are files on the backend host under
`config.preview_dir`, owner-only (0700 / 0600). The keys are the same in both,
and so is the access check: the endpoints in routers/files.py, before any read.

A preview is cosmetic: callers treat any exception as "no preview".
All functions block (disk / OSS): call them through asyncio.to_thread.
"""

import hashlib
import os
import shutil
import uuid
from typing import Tuple

from core.config import config, logger
from sandbox import sandbox_manager

_NAME_MAX = 200  # bytes; a longer name (a long Chinese file name) is hashed


def _local_path(key: str) -> str:
    """The file of `key`, always inside config.preview_dir. Raises ValueError
    for a key that is not one of ours."""
    parts = key.split("/")
    if (len(parts) != 3
            or parts[0] not in (config.look_image_prefix, config.upload_thumb_prefix)
            or any(p in ("", ".", "..") or "\\" in p or "\0" in p for p in parts)):
        raise ValueError(f"not a preview key: {key!r}")
    raw = parts[2].encode("utf-8", "surrogatepass")
    name = parts[2] if len(raw) <= _NAME_MAX else hashlib.sha256(raw).hexdigest()
    return os.path.join(config.preview_dir, parts[0], parts[1], name)


def _write_local(path: str, data: bytes) -> None:
    """Atomic and owner-only."""
    d = os.path.dirname(path)
    os.makedirs(d, mode=0o700, exist_ok=True)
    os.chmod(config.preview_dir, 0o700)
    tmp = os.path.join(d, f".{uuid.uuid4().hex}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def put(key: str, data: bytes) -> None:
    if sandbox_manager._cloud_enabled():
        sandbox_manager.put_private_object(key, data=data)
    else:
        _write_local(_local_path(key), data)


def get(key: str) -> bytes:
    """Local first, so previews stored before a bucket was configured stay
    readable after it is. Raises when there is none."""
    try:
        with open(_local_path(key), "rb") as f:
            return f.read()
    except FileNotFoundError:
        if not sandbox_manager._cloud_enabled():
            raise
    return sandbox_manager.get_private_object(key)


def delete_for_conversation(conversation_id: str, thumb_keys: Tuple[str, ...] = ()) -> None:
    """A deleted conversation's previews, in both places. Best-effort."""
    try:
        # _local_path vets the id; "x" stands for any file of its directory.
        shutil.rmtree(os.path.dirname(_local_path(f"{config.look_image_prefix}/{conversation_id}/x")))
    except FileNotFoundError:
        pass
    except Exception as e:
        logger.warning(f"Local look previews of {conversation_id} not removed: {e}")
    for key in thumb_keys:
        try:
            os.unlink(_local_path(key))
        except FileNotFoundError:
            pass
        except Exception as e:
            logger.warning(f"Local thumbnail {key} not removed: {e}")
    if sandbox_manager._cloud_enabled():
        try:
            sandbox_manager.delete_private_objects(
                prefix=f"{config.look_image_prefix}/{conversation_id}/", keys=tuple(thumb_keys))
        except Exception as e:
            logger.warning(f"Preview GC failed for {conversation_id}: {e}")
