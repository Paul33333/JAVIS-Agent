"""
Sandbox lifecycle management, bash execution, cloud storage.
Adds async context manager (__aenter__/__aexit__) to SharedSandboxContext for
guaranteed cleanup on any exit path (Priority 4).
"""

import asyncio
import datetime
import json
import os
import random
import re
import shlex
import shutil
import tempfile
import time
import uuid
from dataclasses import asdict
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote, unquote, urlparse

import backoff
from e2b import CommandExitException
from e2b_code_interpreter import Sandbox

from core.config import (
    config,
    logger,
    redact_secret_bytes,
    redact_secrets,
    register_runtime_secret,
    thinking_kwargs,
    unregister_runtime_secret,
)
from core.data_layout import CHECKOUT
from sandbox import docker_sandbox, e2b_persist, egress_proxy, sandbox_secrets
from shared import file_editor
from shared.file_editor import EditError

# Lazy import — cloud storage may not be installed
try:
    import oss2
except ImportError:
    oss2 = None

# ============================================================================
# Global Sandbox Registry
# ============================================================================
_sandbox_registry: Dict[str, Sandbox] = {}


def register_sandbox(sbx: Sandbox):
    _sandbox_registry[sbx.sandbox_id] = sbx
    logger.info(f"📋 Sandbox registered: {sbx.sandbox_id}")


def get_sandbox_by_id(sandbox_id: str) -> Optional[Sandbox]:
    return _sandbox_registry.get(sandbox_id)


def unregister_sandbox(sandbox_id: str):
    _sandbox_registry.pop(sandbox_id, None)
    logger.info(f"🧹 Sandbox unregistered: {sandbox_id}")


# ============================================================================
# Cloud Storage Utilities
# ============================================================================

class CloudError(Exception):
    pass


def _cloud_enabled() -> bool:
    """Check if cloud storage (Aliyun OSS) is configured and available. The
    bucket has no default: with keys alone it stays off, rather than writing to
    a bucket nobody named."""
    return bool(oss2 and config.aliyun_AccessKey_ID and config.aliyun_AccessKey_Secret and config.bucket_name)


def file2cloud(file_name: str, file_path: str = config.file_path, headers: dict | None = None) -> str:
    try:
        auth = oss2.Auth(config.aliyun_AccessKey_ID, config.aliyun_AccessKey_Secret)
        bucket = oss2.Bucket(auth, config.oss_path, config.bucket_name)
        if headers:
            bucket.put_object_from_file(f"files/{file_name}", f"{file_path}{file_name}", headers=headers)
        else:
            bucket.put_object_from_file(f"files/{file_name}", f"{file_path}{file_name}")
        encoded = quote(file_name, safe="-_.!~*'()")
        return f"https://{config.bucket_name}.{config.oss_path[7:]}/files/{encoded}"
    except Exception as e:
        raise CloudError(str(e))


@backoff.on_exception(backoff.expo, CloudError, max_tries=3, max_time=60)
async def file2cloud_async(file_name: str, headers: dict | None = None) -> str:
    return await asyncio.to_thread(file2cloud, file_name, headers=headers)


def delete_cloud_file(file_name: str) -> None:
    """Delete `files/<file_name>` from the public bucket and VERIFY it is gone.

    Used to revoke a share page: on a public-read bucket a delete that
    silently did not happen leaves the page readable by anyone with the link,
    so the caller must learn about it (and keep the record for a retry)."""
    try:
        auth = oss2.Auth(config.aliyun_AccessKey_ID, config.aliyun_AccessKey_Secret)
        bucket = oss2.Bucket(auth, config.oss_path, config.bucket_name)
        key = f"files/{file_name}"
        bucket.delete_object(key)
        if bucket.object_exists(key):
            raise CloudError(f"object still exists after delete: {key}")
    except CloudError:
        raise
    except Exception as e:
        raise CloudError(str(e))


def delete_superseded_file(file_name: str) -> None:
    """Delete `files/<file_name>` from the public bucket, without the
    existence check delete_cloud_file does. For deliverable versions replaced
    within their turn: nobody was ever handed their URL, so there is nothing
    to verify — and oss2 logs that check's expected 404 as an "Exception"."""
    try:
        _oss_bucket().delete_object(f"files/{file_name}")
    except Exception as e:
        raise CloudError(str(e))


# ============================================================================
# Sandbox File Scanning & Upload
# ============================================================================

def _write_bytes_to_disk(path: str, content: bytes) -> None:
    with open(path, 'wb') as f:
        f.write(content)


# Values are [mtime, size] — the same shape as the snapshot manifest, so the
# live workspace_update SSE feed and the persisted manifest are interchangeable
# for the frontend workspace panel. List comparison keeps the change-detection
# semantics: [mtime2, s2] > [mtime1, s1] is mtime-first, size as tiebreaker.
RECURSIVE_FILE_SCAN_CODE = '''
import os, json

def get_all_files_with_meta(root_dir="."):
    file_dict = {}
    exclude_dirs = {'.git', '__pycache__', '.ipynb_checkpoints', 'node_modules', '.cache'}
    exclude_files = {'.DS_Store', 'Thumbs.db', '.profile', '.bashrc', '.bash_logout', '.sudo_as_admin_successful'}
    for dirpath, dirnames, filenames in os.walk(root_dir):
        dirnames[:] = [d for d in dirnames if d not in exclude_dirs]
        for filename in filenames:
            if filename in exclude_files:
                continue
            full_path = os.path.join(dirpath, filename)
            rel_path = os.path.relpath(full_path, root_dir).replace(os.sep, "/")
            try:
                st = os.stat(full_path)
                file_dict[rel_path] = [st.st_mtime, st.st_size]
            except (OSError, IOError):
                continue
    return file_dict

get_all_files_with_meta()
'''


async def scan_files(sbx: Sandbox) -> Dict[str, list]:
    if isinstance(sbx, docker_sandbox.DockerSandbox):
        # The workspace is a host directory: walk it here, no round trip.
        try:
            return await asyncio.to_thread(sbx.scan_workspace)
        except Exception as e:
            logger.warning(f"File scan failed: {e}")
            return {}
    try:
        execution = await asyncio.to_thread(sbx.run_code, RECURSIVE_FILE_SCAN_CODE)
        result = json.loads(execution.to_json())
        for k, v in result.items():
            if isinstance(v, str):
                result[k] = json.loads(v)
        return result.get('results', [{}])[0].get('json', {}) or {}
    except Exception as e:
        logger.warning(f"File scan failed: {e}")
        return {}


# Files above this size skip credential scanning: artifacts that large are
# almost always binary (which the scan can't see into anyway), and scanning
# would double peak memory for the decode. Documented boundary of the layer.
_REDACT_FILE_MAX_BYTES = 50 * 1024 * 1024


def _redact_file_content(content: bytes) -> bytes:
    """Scrub injected credentials from a generated file. Blocking (CPU on
    multi-MB content) — call via asyncio.to_thread."""
    if not content or len(content) > _REDACT_FILE_MAX_BYTES:
        return content
    return redact_secret_bytes(content)


class DeliverableUploader:
    """This turn's deliverables (`outputs/**`) → OSS, in the background.

    They used to be uploaded inside execute_bash_async / edit_file_async,
    one file after another, before the tool result returned. Nothing reads
    the URLs before `complete` (tool_resp carries none), so every round
    waited for nothing: on 2026-11-07 an evening link turned 1.6 MB
    checkpoints into 94–147 s uploads and one turn spent ~560 s of tool time
    on them.

    Now a scan only *observes*: every `outputs/` path whose [mtime, size]
    differs from the last one seen is uploaded, at most `concurrency` at
    once, always from its current content. A path's FIRST version this turn
    goes at once — a deliverable written mid-turn is then on OSS long before
    the answer, which is the point (the final round hides the upload). Every
    LATER version waits until the file has been quiet for
    `eager_upload_quiet_seconds` (each change restarts the wait): a version
    overwritten before the turn ends is never needed — its URL reaches no
    one — and re-uploading a file on every change cost the shared
    host↔sandbox link the most for exactly the files that change most (a
    growing log or metrics table in outputs/ would go up whole after every
    command). A file still changing at turn end is uploaded once, by
    `finish()`. (2026-11-09: an HTML report rewritten 3 times in 37 s went
    up 3 times; now twice, and a metrics CSV updated by every command once.)
    The baseline is a scan taken once the turn's restore is done, so restored
    files are not this turn's results — and because the comparison is with
    the last state seen (not with a scan taken just before each command),
    files a background process writes between commands are caught too.

    `finish()` (turn end, before `complete`) scans once more, waits for the
    queue and returns {path: url} for the deliverables that still exist —
    a file deleted or moved away during the turn gets no card. Objects
    superseded within the turn were never handed to anyone, so they are
    deleted. Never raises into the turn.
    """

    def __init__(self, sbx: Sandbox, prefixes: Optional[Tuple[str, ...]] = None,
                 concurrency: Optional[int] = None):
        self._sbx = sbx
        self._prefixes = tuple(prefixes if prefixes is not None else config.eager_upload_prefixes)
        self._known: Optional[Dict[str, list]] = None
        self._urls: Dict[str, str] = {}
        self._dirty: set = set()
        self._tasks: Dict[str, "asyncio.Task"] = {}
        self._seen: set = set()  # paths whose first version was scheduled
        self._quiet: Dict[str, "asyncio.TimerHandle"] = {}  # later versions, waiting
        self._side: set = set()  # fire-and-forget object deletes
        self._sem = asyncio.Semaphore(max(1, concurrency or config.eager_upload_concurrency))
        self._closed = False

    def seed(self, files: Optional[Dict[str, list]]) -> None:
        """The turn's starting state. None/{} (the scan failed): the first
        observed scan becomes the baseline instead — missing that command's
        changes beats re-uploading every restored deliverable as new."""
        self._known = dict(files) if files else None

    def observe(self, files: Optional[Dict[str, list]]) -> None:
        # {} is what a failed scan returns — never read it as "all deleted"
        # or "all new" (a workspace always holds at least TODO.md).
        if self._closed or not files:
            return
        if self._known is None:
            logger.warning("📁 Deliverable baseline taken late (start-of-turn scan failed)")
            self._known = dict(files)
            return
        for path, meta in files.items():
            if not path.startswith(self._prefixes) or self._known.get(path) == meta:
                continue
            self._known[path] = meta
            if path in self._seen:
                self._wait_quiet(path)
            else:
                self._seen.add(path)
                self._schedule(path)

    def _wait_quiet(self, path: str) -> None:
        old = self._quiet.pop(path, None)
        if old is not None:
            old.cancel()
        self._quiet[path] = asyncio.get_running_loop().call_later(
            config.eager_upload_quiet_seconds, self._quiet_over, path)

    def _quiet_over(self, path: str) -> None:
        self._quiet.pop(path, None)
        if not self._closed:
            self._schedule(path)

    def _schedule(self, path: str) -> None:
        if path in self._tasks:
            self._dirty.add(path)
            return
        self._tasks[path] = asyncio.create_task(self._run(path))

    async def _run(self, path: str) -> None:
        try:
            while True:
                async with self._sem:
                    # Cleared on entry: the read below sees every change made
                    # so far, so only a change after this point needs a rerun.
                    self._dirty.discard(path)
                    await self._upload(path)
                if path not in self._dirty or self._closed:
                    return
        except asyncio.CancelledError:
            raise
        except Exception as e:  # never let one file take the turn down
            logger.error(f"Fail to upload {path}: {e}")
        finally:
            self._tasks.pop(path, None)

    async def _upload(self, path: str) -> None:
        cap = config.eager_upload_max_bytes
        size = (self._known or {}).get(path, [0, 0])[1]
        if size > cap:
            self._too_large(path, size)
            return
        content = None
        for attempt in (1, 2):
            try:
                # Blocking e2b download (possibly MBs) — off the event loop.
                # Bytes, never text: decoding mangles every binary format.
                content = await asyncio.to_thread(
                    self._sbx.files.read, f"./{path}", format="bytes",
                    request_timeout=config.eager_upload_read_timeout)
                break
            except Exception as e:
                if attempt == 2:
                    logger.error(f"Fail to upload {path}: {e}")
                    return
                logger.warning(f"Read of {path} failed, retrying: {e}")
        if len(content) > cap:
            self._too_large(path, len(content))
            return
        # Generated files are an exfil channel for injected credentials
        # (`env > outputs/x.txt` → OSS URL → download): scrub first.
        content = await asyncio.to_thread(_redact_file_content, content)
        local_name = f"{int(round(time.time() * 1000))}_{path.replace('/', '_').replace(chr(92), '_')}"
        await asyncio.to_thread(_write_bytes_to_disk, f"{config.file_path}{local_name}", content)
        try:
            url = await file2cloud_async(local_name)
        except Exception as e:
            logger.error(f"Fail to upload {path}: {e}")
            return
        old = self._urls.get(path)
        self._urls[path] = url
        if old and old != url:
            self._discard(old)
        logger.info(f"📁 Uploaded deliverable {path} ({len(content)} B)")

    def _too_large(self, path: str, size: int) -> None:
        logger.info(f"📁 {path} is {size / 1e6:.1f} MB, over the deliverable cap — "
                    f"left to the workspace (no result card)")
        old = self._urls.pop(path, None)
        if old:
            self._discard(old)

    def _discard(self, url: str) -> None:
        """Delete an object of ours nobody references (superseded or
        vanished within this turn). Best-effort."""
        name = public_file_name(url)
        if not name:
            return

        async def _delete():
            try:
                await asyncio.to_thread(delete_superseded_file, name)
            except Exception as e:
                logger.info(f"Superseded deliverable object not deleted ({name}): {e}")

        t = asyncio.create_task(_delete())
        self._side.add(t)
        t.add_done_callback(self._side.discard)

    async def finish(self, final_files: Optional[Dict[str, list]],
                     timeout: float) -> Dict[str, str]:
        """Last scan in, wait (≤ timeout) for in-flight uploads, then
        {path: url} of the deliverables that still exist. Versions still
        waiting for quiet go now: they are the final ones."""
        self.observe(final_files)
        for path, handle in list(self._quiet.items()):
            handle.cancel()
            self._quiet.pop(path, None)
            self._schedule(path)
        deadline = time.monotonic() + timeout
        while self._tasks:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                left = sorted(self._tasks)
                logger.warning(f"📁 {len(left)} deliverable upload(s) unfinished at turn end: {left[:5]}")
                break
            await asyncio.wait(list(self._tasks.values()), timeout=remaining)
        self._closed = True
        for t in list(self._tasks.values()):
            t.cancel()
        urls = dict(self._urls)
        if final_files:
            for path in [p for p in urls if p not in final_files]:
                self._discard(urls.pop(path))
        return urls

    def cancel(self) -> None:
        self._closed = True
        for handle in self._quiet.values():
            handle.cancel()
        self._quiet.clear()
        for t in list(self._tasks.values()):
            t.cancel()


def public_file_name(url: str) -> Optional[str]:
    """`<name>` of a public-bucket `.../files/<name>` URL (file2cloud's
    shape), else None."""
    try:
        parsed = urlparse(url)
    except ValueError:
        return None
    if parsed.netloc != f"{config.bucket_name}.{config.oss_path[7:]}":
        return None
    path = unquote(parsed.path)
    if not path.startswith("/files/") or "/" in path[len("/files/"):]:
        return None
    return path[len("/files/"):] or None


# The turn's uploader per sandbox id: execute_bash_async / edit_file_async /
# background sub-agents only get the Sandbox object. No entry (cloud storage
# off, a probe sandbox, the turn's setup phase) → observing is a no-op.
_uploaders: Dict[str, DeliverableUploader] = {}


def observe_deliverables(sbx: Sandbox, files: Optional[Dict[str, list]]) -> None:
    sid = getattr(sbx, "sandbox_id", None)
    up = _uploaders.get(sid) if isinstance(sid, str) else None
    if up is not None:
        up.observe(files)


# ============================================================================
# Workspace Snapshots (cross-turn state inheritance)
# ============================================================================
#
# At the end of each successful turn the whole /home/user tree is zipped
# INSIDE the sandbox and uploaded to OSS as one private object; the next turn
# restores it with a single curl + unzip. This replaces the per-file
# prior_files round-trip (O(n) sandbox commands) with O(1), and — unlike the
# file scan, which excludes `.git` — preserves cloned repos as real repos.
#
# Security: snapshot objects contain the FULL workspace, so they are stored
# with a private ACL and accessed only via short-lived presigned URLs that
# flow between the backend and the sandbox — never to the client.

def _oss_bucket():
    auth = oss2.Auth(config.aliyun_AccessKey_ID, config.aliyun_AccessKey_Secret)
    return oss2.Bucket(auth, config.oss_path, config.bucket_name)


def _snapshot_bucket():
    """Bucket for snapshot objects. When `config.snapshot_bucket_name` is set
    it is a dedicated bucket whose ACL is private (structural guarantee —
    snapshots can't leak even if an object ACL is forgotten); otherwise it
    falls back to the main bucket, where per-object private ACLs are the
    only protection (the main bucket is public-read for artifacts)."""
    name = config.snapshot_bucket_name or config.bucket_name
    auth = oss2.Auth(config.aliyun_AccessKey_ID, config.aliyun_AccessKey_Secret)
    return oss2.Bucket(auth, config.oss_path, name)


def sign_snapshot_url(key: str, method: str = "GET", expires: int = 3600) -> str:
    """Presigned URL for a snapshot object. PUT URLs pin Content-Type so the
    in-sandbox curl (which sends the same header) matches the signature."""
    headers = {"Content-Type": "application/zip"} if method == "PUT" else None
    return _snapshot_bucket().sign_url(method, key, expires, slash_safe=True, headers=headers)


def _set_object_private(key: str) -> None:
    """Set the object ACL to private and VERIFY it stuck. On the main
    (public-read) bucket an object whose private set silently no-opped would
    be downloadable anonymously (the full workspace / browser session inside);
    on the dedicated private bucket this is defense in depth. Verify-after-set;
    callers treat any exception as fail-closed (delete)."""
    bucket = _snapshot_bucket()
    bucket.put_object_acl(key, oss2.OBJECT_ACL_PRIVATE)
    if bucket.get_object_acl(key).acl != oss2.OBJECT_ACL_PRIVATE:
        raise PermissionError(f"object ACL still not private after set: {key}")


def _delete_object(key: str) -> None:
    _snapshot_bucket().delete_object(key)


def download_snapshot_to_file(key: str, dst_path: str) -> None:
    """Fetch a private snapshot object to a local file. Blocking (OSS network
    I/O) — call via asyncio.to_thread."""
    _snapshot_bucket().get_object_to_file(key, dst_path)


_adopt_locks: Dict[str, asyncio.Lock] = {}


async def adopt_cloud_workspace(conv: Optional[dict]) -> bool:
    """Docker backend: a conversation begun on e2b keeps its workspace in an
    OSS snapshot, not in a directory — continued here it would start empty
    (and its files 404). The first time it is needed (turn start, a file or
    archive request), unpack that snapshot into the conversation's
    directory, once; from then on the directory is the workspace. Files of
    later e2b turns whose own snapshot failed (a `stale` overlay) are not
    fetched. True when something was imported."""
    if not conv or not docker_sandbox.enabled() or not _cloud_enabled():
        return False
    conv_id = conv.get("id")
    root = docker_sandbox.workspace_dir(conv_id)
    key = docker_sandbox.cloud_snapshot_key(conv)
    if not root or not key:
        return False
    lock = _adopt_locks.setdefault(conv_id, asyncio.Lock())
    async with lock:
        if await asyncio.to_thread(docker_sandbox.has_content, root):
            return False
        fd, zip_path = tempfile.mkstemp(suffix=".zip", prefix="dra_adopt_")
        os.close(fd)
        t0 = time.time()
        try:
            await asyncio.to_thread(download_snapshot_to_file, key, zip_path)
            n = await asyncio.to_thread(docker_sandbox.import_snapshot_zip, zip_path, root)
        except Exception as e:
            logger.warning(f"e2b workspace of {conv_id} not imported from {key}: {e}")
            return False
        finally:
            try:
                os.remove(zip_path)
            except OSError:
                pass
    logger.info(f"📥 e2b workspace of {conv_id} imported from {key}: {n} files in {time.time() - t0:.1f}s")
    return True


# ============================================================================
# Private user uploads (originals + chat-chip thumbnails)
# ============================================================================
#
# Uploads are the user's own documents and images. They used to be copied to
# the public-read artifacts bucket (`files/<ts>_<name>`, `files/ui_thumb_…`),
# downloadable by anyone holding the link, forever. They now live in the
# private snapshot bucket, ACL verified fail-closed like a snapshot (key layout
# in config.upload_object_prefix). Their URL in files_url is an IDENTIFIER, not
# a download link: the prior_files restore presigns it, and only for keys of
# the conversation being restored (prior_files is client-supplied).

# file2cloud's URL quoting, plus "/" (keys here have directories)
_KEY_SAFE = "/-_.!~*'()"


def _private_bucket_host() -> str:
    return f"{config.snapshot_bucket_name or config.bucket_name}.{config.oss_path[7:]}"


def private_object_url(key: str) -> str:
    """Canonical URL of a private object — not anonymously fetchable."""
    return f"https://{_private_bucket_host()}/{quote(key, safe=_KEY_SAFE)}"


def new_upload_key(conversation_id: Optional[str], name: str) -> str:
    """Key for an upload's original. Runs without a conversation (connection-
    bound API callers carry prior_files themselves) get an unguessable scope."""
    scope = conversation_id or f"_direct/{uuid.uuid4().hex}"
    return f"{config.upload_object_prefix}/{scope}/{int(round(time.time() * 1000))}_{name}"


def upload_object_key(url) -> Optional[str]:
    """The key of a private upload URL (private_object_url of an `uploads/`
    key), else None — public artifact URLs and foreign hosts included."""
    if not isinstance(url, str):
        return None
    try:
        p = urlparse(url.strip())
    except ValueError:
        return None
    if p.scheme not in ("http", "https") or (p.hostname or "").lower() != _private_bucket_host().lower():
        return None
    key = unquote(p.path.lstrip("/"))
    if not key.startswith(config.upload_object_prefix + "/") or ".." in key.split("/"):
        return None
    return key


def upload_key_allowed(key: str, conversation_id: Optional[str]) -> bool:
    """Whether a restore for this conversation may presign `key`."""
    scope = conversation_id or "_direct"
    return key.startswith(f"{config.upload_object_prefix}/{scope}/")


def upload_thumb_key(owner: str, name: str) -> str:
    return f"{config.upload_thumb_prefix}/{owner}/{name}.jpg"


def upload_thumb_url(name: str) -> str:
    """What the client renders for an image upload's thumbnail (an auth-only
    endpoint; the owner comes from the caller's token, not the URL)."""
    return f"/api/upload-thumb/{quote(name, safe='')}"


def upload_thumb_name(url) -> Optional[str]:
    """Inverse of upload_thumb_url, else None."""
    prefix = "/api/upload-thumb/"
    if isinstance(url, str) and url.startswith(prefix):
        return unquote(url[len(prefix):]) or None
    return None


# dra-look previews: the image the model saw, kept so the user can see it too.
_LOOK_IMAGE_NAME = re.compile(r"[0-9a-f]{32}\.jpg")


def new_look_image_name() -> str:
    return f"{uuid.uuid4().hex}.jpg"


def look_image_key(conversation_id: str, name: str) -> str:
    return f"{config.look_image_prefix}/{conversation_id}/{name}"


def look_image_url(conversation_id: str, name: str) -> str:
    """What the activity feed renders (an auth-only endpoint that checks the
    caller owns the conversation)."""
    return f"/api/look-image/{quote(conversation_id, safe='')}/{name}"


def look_image_name_ok(name) -> bool:
    return isinstance(name, str) and bool(_LOOK_IMAGE_NAME.fullmatch(name))


def put_private_object(key: str, *, path: Optional[str] = None, data: Optional[bytes] = None) -> None:
    """Blocking: upload to the private bucket and verify the ACL. Fail-closed:
    an object whose private set did not stick is deleted and the error raised."""
    bucket = _snapshot_bucket()
    if path is not None:
        bucket.put_object_from_file(key, path)
    else:
        bucket.put_object(key, data or b"")
    try:
        _set_object_private(key)
    except Exception:
        try:
            bucket.delete_object(key)
        except Exception as e:
            logger.error(f"⚠️ Could not delete non-private upload object {key}: {e}")
        raise


def get_private_object(key: str) -> bytes:
    """Blocking read of a private object."""
    return _snapshot_bucket().get_object(key).read()


def delete_private_objects(prefix: str = "", keys: Tuple[str, ...] = ()) -> int:
    """Blocking, best-effort: delete every object under `prefix` (if given)
    plus `keys`. Returns how many deletes were issued."""
    bucket = _snapshot_bucket()
    targets = list(keys)
    if prefix:
        targets += [obj.key for obj in oss2.ObjectIterator(bucket, prefix=prefix)]
    for key in targets:
        try:
            bucket.delete_object(key)
        except Exception as e:
            logger.warning(f"Upload object delete failed for {key}: {e}")
    return len(targets)


async def delete_snapshot_object(key: str) -> bool:
    """Best-effort removal of a rotated-out or orphaned snapshot object.

    A failure is queued (db.snapshot_gc_pending) for the startup audit to
    retry — it is the only way the audit may delete an object of a
    conversation that no longer exists (see _audit_snapshot_storage_blocking)."""
    if docker_sandbox.is_local_key(key) or e2b_persist.is_key(key) or not _cloud_enabled():
        # A local key names no object: the workspace is a directory. An
        # e2bsbx key names a paused sandbox, usually the same one as the newer
        # keys — a rotated key deletes nothing (a deleted conversation kills
        # its sandbox explicitly, e2b_persist.kill).
        return True
    try:
        await asyncio.to_thread(_delete_object, key)
        logger.info(f"🗑️ Snapshot GC: {key}")
        return True
    except Exception as e:
        logger.warning(f"Snapshot GC failed for {key}: {e}")
        try:
            from core.db import (
                add_pending_snapshot_gc,  # deferred: keep db out of import time
            )
            await add_pending_snapshot_gc([key])
        except Exception as qe:
            logger.warning(f"Snapshot GC retry queue failed for {key}: {qe}")
        return False


def _snapshot_key_ms(key: str) -> Optional[int]:
    """The epoch-ms a snapshot key is named after (`…/<ms>.zip`), or None."""
    stem = key.rsplit("/", 1)[-1]
    if stem.endswith(".zip"):
        stem = stem[:-4]
    return int(stem) if stem.isdigit() else None


def rotate_snapshot_keys(existing: List[str], new_key: str,
                         keep: Optional[int] = None) -> Tuple[List[str], List[str]]:
    """Insert new_key; return (kept newest-first, rotated out).

    Newest by the key's own timestamp, not by arrival: a turn's snapshot runs
    after its answer, so a slow one can land after the next turn's — and must
    not then be taken for the latest."""
    if keep is None:
        keep = config.snapshot_keep
    keys = [new_key] + [k for k in existing if k != new_key]
    stamps = [_snapshot_key_ms(k) for k in keys]
    if all(t is not None for t in stamps):
        keys = [k for _, k in sorted(zip(stamps, keys), key=lambda p: -p[0])]
    return keys[:keep], keys[keep:]


def merge_unsaved_manifest(manifest: Optional[Dict[str, Any]],
                           overlay: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
    """Snapshot manifest for "this turn's workspace was not saved".

    The conversation keeps restoring its older snapshot; `overlay` maps the
    unsaved turns' files (deliverables + uploads, the turn's files_url) to
    their URLs, laid over that snapshot on restore, and `stale` tells the next
    turn's prompt that everything else is from an earlier turn. Successive
    unsaved turns accumulate; the next successful snapshot replaces it all.
    `overlay` values: {"url": str, "meta": [mtime, size] | None}."""
    m = dict(manifest or {})
    files = dict(m.get("files") or {})
    ov = dict(m.get("overlay") or {})
    for path, ent in overlay.items():
        url = (ent or {}).get("url")
        if not url:
            continue
        ov[path] = url
        files[path] = (ent or {}).get("meta") or files.get(path) or [0, 0]
    m.update(files=files, overlay=ov, stale=True, total_files=max(int(m.get("total_files") or 0), len(files)))
    return m


# An unreferenced object younger than this is never deleted by the audit: it
# may be a snapshot a turn uploaded after the audit read the DB (the audit runs
# in the background while requests are served) and is about to reference.
_AUDIT_ORPHAN_MIN_AGE = 3600


def _audit_snapshot_storage_blocking(state: Dict[str, set],
                                     started_at: Optional[float] = None
                                     ) -> Tuple[int, List[str], int]:
    """Scan the snapshot prefixes and self-heal.
    Returns (reprivatized, deleted_keys, foreign_count).

    1. ACL: any object that is not private gets re-privatized (always safe).
       Legacy objects predate the upload-time ACL set — in 2026-10 an audit
       found anonymously downloadable workspace zips on the public-read
       artifacts bucket.
    2. Orphans: an unreferenced object is deleted only when it is provably
       OURS — its conversation exists in this DB (a rotation GC that failed),
       or its key sits in the GC retry queue (delete-time GC that failed) —
       AND it is older than _AUDIT_ORPHAN_MIN_AGE. "Not referenced by my DB"
       alone is not ownership: a second deployment sharing the bucket (dev +
       prod, or the sibling checkout) would have every live snapshot deleted,
       and a snapshot uploaded mid-audit would be deleted before its key was
       persisted. Unreferenced objects of unknown conversations are only
       counted and logged.
    """
    referenced = state.get("referenced") or set()
    convs = state.get("conversations") or set()
    pending = state.get("pending") or set()
    if started_at is None:
        started_at = time.time()
    bucket = _snapshot_bucket()
    reprivate, foreign = 0, 0
    deleted: List[str] = []
    prefixes = (config.snapshot_prefix + "/", config.desktop_snapshot_prefix + "/")
    for prefix in prefixes:
        for obj in oss2.ObjectIterator(bucket, prefix=prefix):
            try:
                if obj.size == 0 and obj.key.endswith("/"):
                    continue  # directory marker
                if obj.key not in referenced:
                    conv_id = obj.key[len(prefix):].split("/", 1)[0]
                    ours = obj.key in pending or conv_id in convs
                    young = (getattr(obj, "last_modified", 0) or 0) > started_at - _AUDIT_ORPHAN_MIN_AGE
                    if ours and not young:
                        bucket.delete_object(obj.key)
                        deleted.append(obj.key)
                        logger.warning(f"🧹 Snapshot audit: deleted orphan {obj.key}")
                        continue
                    if not ours:
                        foreign += 1
                    # not deletable (yet) — still must not be public
                if bucket.get_object_acl(obj.key).acl != oss2.OBJECT_ACL_PRIVATE:
                    bucket.put_object_acl(obj.key, oss2.OBJECT_ACL_PRIVATE)
                    if bucket.get_object_acl(obj.key).acl != oss2.OBJECT_ACL_PRIVATE:
                        logger.error(f"⚠️ Snapshot audit: {obj.key} STILL not private — MANUAL ACTION REQUIRED")
                    else:
                        reprivate += 1
                        logger.warning(f"🔒 Snapshot audit: re-privatized {obj.key}")
            except Exception as e:
                logger.error(f"Snapshot audit error on {obj.key}: {e}")
    # Upload originals + thumbnails + dra-look previews: ACL only. They are
    # referenced from message rows (not snapshot_keys), so "unreferenced" means
    # nothing here — their GC is the conversation delete.
    # The owners' browser profiles (javis.md §P3.28) are one object per owner,
    # never an orphan of a conversation: ACL only too.
    for prefix in (config.upload_object_prefix + "/", config.upload_thumb_prefix + "/",
                   config.look_image_prefix + "/", config.desktop_profile_prefix + "/"):
        for obj in oss2.ObjectIterator(bucket, prefix=prefix):
            try:
                if bucket.get_object_acl(obj.key).acl != oss2.OBJECT_ACL_PRIVATE:
                    bucket.put_object_acl(obj.key, oss2.OBJECT_ACL_PRIVATE)
                    if bucket.get_object_acl(obj.key).acl != oss2.OBJECT_ACL_PRIVATE:
                        logger.error(f"⚠️ Snapshot audit: {obj.key} STILL not private — MANUAL ACTION REQUIRED")
                    else:
                        reprivate += 1
                        logger.warning(f"🔒 Snapshot audit: re-privatized {obj.key}")
            except Exception as e:
                logger.error(f"Snapshot audit error on {obj.key}: {e}")
    return reprivate, deleted, foreign


async def audit_snapshot_storage(state: Dict[str, set]) -> List[str]:
    """Startup self-heal for snapshot objects (code + desktop snapshots).
    Blocking OSS I/O runs off the event loop; a failure here only loses the
    heal, never the boot. Returns the deleted keys (the caller clears them
    from the GC retry queue)."""
    if not _cloud_enabled():
        return []
    try:
        reprivate, deleted, foreign = await asyncio.to_thread(
            _audit_snapshot_storage_blocking, state, time.time())
        if foreign:
            logger.info(
                f"Snapshot audit: {foreign} unreferenced object(s) of conversations "
                f"unknown to this DB left untouched (another deployment's, or a "
                f"pre-queue GC failure — remove manually if certain)")
        if reprivate or deleted:
            logger.warning(f"Snapshot audit: {reprivate} re-privatized, {len(deleted)} orphans deleted")
        else:
            logger.info("Snapshot audit: all snapshot objects private, no deletable orphans")
        return deleted
    except Exception as e:
        logger.error(f"Snapshot audit failed: {e}")
        return []


# Where the snapshot zips live inside the sandbox: on disk, outside the walked
# tree. Never /tmp — e2b's /tmp is a tmpfs of half the RAM (489 MB on the
# 1 GiB template, measured 2026-11-17): a zip past that died with ENOSPC, so
# every workspace that compressed to more than ~0.5 GB never snapshotted, far
# below snapshot_max_bytes, and a smaller zip still sat in the sandbox's RAM.
# /var/tmp is the root disk (world-writable, sticky) on the e2b templates.
SNAPSHOT_ZIP_PATH = "/var/tmp/dra_ws_snapshot.zip"
RESTORE_ZIP_PATH = "/var/tmp/dra_ws_restore.zip"

# Runs inside the sandbox via `python3 - <<'PYEOF'`. Zips /home/user to
# SNAPSHOT_ZIP_PATH and prints a one-line manifest. `.git` contents are
# ZIPPED but kept OUT of the manifest (thousands of object files would bloat
# the DB row and the prompt) — repos are reported via `git_repos` instead.
_SNAPSHOT_CREATE_PY = '''
import os, json, time, zipfile

ROOT = '/home/user'
ZIP_PATH = '__ZIP_PATH__'
EXCL_DIRS = set(__EXCL_DIRS__)
EXCL_ROOT_DIRS = set(__EXCL_ROOT_DIRS__)
EXCL_FILES = {'.DS_Store', 'Thumbs.db', '.profile', '.bashrc', '.bash_logout',
              '.sudo_as_admin_successful', '.wget-hsts'}
MAX_BYTES = __MAX_BYTES__
LIST_MAX = __LIST_MAX__
LIST_ONLY = __LIST_ONLY__     # a paused e2b workspace (§P3.27): the listing, no zip

files = {}
git_repos = []
total = 0
count = 0
ok = True
zf = None if LIST_ONLY else zipfile.ZipFile(ZIP_PATH, 'w', zipfile.ZIP_DEFLATED, compresslevel=1)
for dirpath, dirnames, filenames in os.walk(ROOT):
    dirnames[:] = [d for d in dirnames if d not in EXCL_DIRS]
    rel_dir = os.path.relpath(dirpath, ROOT).replace(os.sep, '/')
    if rel_dir == '.':
        dirnames[:] = [d for d in dirnames if d not in EXCL_ROOT_DIRS]
    if '.git' in dirnames:
        git_repos.append('' if rel_dir == '.' else rel_dir)
    in_git = '/.git/' in '/{}/'.format(rel_dir)
    for fn in filenames:
        if fn in EXCL_FILES or fn.endswith('.pyc'):
            continue
        full = os.path.join(dirpath, fn)
        if os.path.islink(full):
            continue
        try:
            st = os.stat(full)
        except OSError:
            continue
        total += st.st_size
        if total > MAX_BYTES and not LIST_ONLY:
            ok = False
            break
        rel = fn if rel_dir == '.' else rel_dir + '/' + fn
        if zf is not None:
            try:
                zf.write(full, rel)
            except OSError:
                continue
        count += 1
        if not in_git:
            files[rel] = [round(st.st_mtime, 3), st.st_size]
    if not ok:
        break
    if zf is not None and rel_dir != '.' and not filenames and not dirnames:
        zf.writestr(zipfile.ZipInfo(rel_dir + '/'), b'')
if zf is not None:
    zf.close()
if not ok:
    os.remove(ZIP_PATH)
    print('SNAPSHOT_ERROR:size_limit_exceeded')
else:
    truncated = False
    listable = len(files)
    listable_size = sum(v[1] for v in files.values())
    if len(files) > LIST_MAX:
        files = dict(sorted(files.items(), key=lambda kv: kv[1][0], reverse=True)[:LIST_MAX])
        truncated = True
    manifest = {
        'files': files, 'git_repos': git_repos,
        'total_files': count, 'total_size': total,
        'zip_size': 0 if LIST_ONLY else os.path.getsize(ZIP_PATH),
        'files_truncated': truncated, 'files_total': listable, 'files_size': listable_size,
        'generated_at': round(time.time(), 3),
    }
    print('SNAPSHOT_MANIFEST_JSON:' + json.dumps(manifest, ensure_ascii=False))
'''


def _snapshot_create_script(exclude_root_dirs=(), list_only: bool = False) -> str:
    """`exclude_root_dirs` drops top-level dirs only (`project/` when this turn
    mirrored a project into it) — unlike EXCL_DIRS, which match at any depth
    and would also drop a cloned repo's own `src/project/`."""
    body = _SNAPSHOT_CREATE_PY.replace(
        "__EXCL_DIRS__", json.dumps(sorted(config.snapshot_exclude_dirs))
    ).replace(
        "__EXCL_ROOT_DIRS__", json.dumps(sorted(exclude_root_dirs))
    ).replace("__ZIP_PATH__", SNAPSHOT_ZIP_PATH
    ).replace("__MAX_BYTES__", str(config.snapshot_max_bytes)
    ).replace("__LIST_MAX__", str(int(config.workspace_list_max_files))
    ).replace("__LIST_ONLY__", "True" if list_only else "False")
    return "python3 - <<'PYEOF'" + body + "PYEOF"


def snapshot_upload_budget(zip_size: int) -> Tuple[int, int]:
    """(seconds per curl attempt, seconds for the whole upload command).

    The command budget covers all three attempts, so `--retry` really runs:
    with equal budgets (both 600 s on 2026-11-07) e2b killed the command the
    moment the first attempt timed out."""
    attempt = max(config.snapshot_upload_attempt_min,
                  int(zip_size / max(1, config.snapshot_upload_min_rate)))
    attempt = min(attempt, config.snapshot_upload_attempt_max)
    total = min(3 * attempt + 30, config.snapshot_upload_total_max)
    return attempt, total


def _snapshot_upload_command(put_url: str, attempt_timeout: int) -> str:
    # --retry alone skips "connection reset" (curl 56): a successful turn lost
    # its snapshot to one dropped PUT (2026-10-23) — hence --retry-all-errors.
    # The body is a local file, so resending is safe. --speed-limit/-time: an
    # attempt crawling below 10 KB/s for a minute is a stalled connection (the
    # host↔e2b reads that evening died with "error reading a body from
    # connection"); a fresh one beats waiting out the attempt.
    return (
        f"curl -fsS --retry 2 --retry-all-errors --retry-delay 5 "
        f"--speed-limit 10240 --speed-time 60 --max-time {int(attempt_timeout)} "
        f"-H 'Content-Type: application/zip' -T {SNAPSHOT_ZIP_PATH} "
        f"'{put_url.replace(chr(39), '%27')}'; rc=$?; rm -f {SNAPSHOT_ZIP_PATH}; exit $rc"
    )


def _snapshot_restore_script(get_url: str, timeout: int) -> str:
    # python (not `unzip`, which the image may lack) + explicit chmod: zipfile
    # records permission bits but extractall ignores them, and losing exec bits
    # would break restored scripts and cloned repos.
    safe_url = get_url.replace("'", "%27")
    return f"""set -e
trap 'rm -f {RESTORE_ZIP_PATH}' EXIT
curl -fsSL --retry 2 --max-time {timeout} -o {RESTORE_ZIP_PATH} '{safe_url}'
cd /home/user
python3 - <<'PYEOF'
import zipfile, os
z = zipfile.ZipFile('{RESTORE_ZIP_PATH}')
z.extractall('.')
n = 0
for i in z.infolist():
    if i.is_dir():
        continue
    n += 1
    m = (i.external_attr >> 16) & 0o7777
    if m:
        try:
            os.chmod(i.filename, m)
        except OSError:
            pass
print('RESTORED:' + str(n))
PYEOF
"""


async def zip_and_upload(sbx: Sandbox, key: str, excluded_root_dirs=()) -> Optional[Dict[str, Any]]:
    """Zip a sandbox's whole workspace, upload it to OSS via a presigned PUT
    and mark the object private. Returns the manifest, or None on failure.
    The per-turn snapshot (`snapshot_workspace`) and the backup of a paused
    e2b workspace (javis.md §P3.27 P3) both use it."""
    if not _cloud_enabled():
        return None
    timeout = config.snapshot_create_timeout
    t0 = time.time()
    try:
        result = await asyncio.to_thread(
            sbx.commands.run, _snapshot_create_script(excluded_root_dirs), timeout=timeout
        )
    except CommandExitException as e:
        logger.warning(f"Snapshot script failed: exit={e.exit_code} stderr={(e.stderr or '')[:300]}")
        return None
    except Exception as e:
        logger.warning(f"Snapshot script failed: {e}")
        return None

    manifest = None
    for line in (result.stdout or "").splitlines():
        if line.startswith("SNAPSHOT_MANIFEST_JSON:"):
            try:
                manifest = json.loads(line[len("SNAPSHOT_MANIFEST_JSON:"):])
            except json.JSONDecodeError:
                pass
            break
        if line.startswith("SNAPSHOT_ERROR:"):
            logger.warning(f"Snapshot skipped: {line.strip()}")
            return None
    if not isinstance(manifest, dict):
        logger.warning(f"Snapshot script produced no manifest: {(result.stdout or '')[:300]}")
        return None

    attempt, total = snapshot_upload_budget(manifest.get("zip_size") or 0)
    # Presigned for the whole budget: a retry late in it must still be valid.
    put_url = sign_snapshot_url(key, "PUT", expires=total + 300)
    upload_cmd = _snapshot_upload_command(put_url, attempt)
    t_up = time.time()
    try:
        await asyncio.to_thread(sbx.commands.run, upload_cmd, timeout=total)
    except Exception as e:
        logger.warning(f"Snapshot upload failed after {time.time() - t_up:.0f}s "
                       f"({manifest.get('zip_size', 0) / 1e6:.1f} MB zip): {e}")
        return None

    try:
        await asyncio.to_thread(_set_object_private, key)
    except Exception as e:
        logger.warning(f"Snapshot ACL set failed for {key}, deleting object: {e}")
        await delete_snapshot_object(key)
        return None

    logger.info(
        f"📸 Snapshot saved: {key} ({manifest.get('total_files', '?')} files, "
        f"{manifest.get('zip_size', 0) / 1e6:.1f} MB zip) in {time.time() - t0:.1f}s"
    )
    return manifest


# ============================================================================
# Bash Execution in Sandbox
# ============================================================================

class BashExecError(Exception):
    pass


def _redact_exec_result(result: Dict[str, Any]) -> Dict[str, Any]:
    """Scrub injected credentials from a bash result's text fields."""
    for key in ("stdout", "stderr", "error"):
        value = result.get(key)
        if isinstance(value, str) and value:
            result[key] = redact_secrets(value)
    return result


def _subagent_thinking_off() -> str:
    """JSON extra_body that switches the sub-agent model's thinking off — the
    in-sandbox dra-subagent has no config module to ask."""
    body = thinking_kwargs(config.subagent_model_name, False).get("extra_body")
    return json.dumps(body) if body else ""


async def spill_tool_output(sbx: Sandbox, text: str, stream: str = "stdout") -> Optional[str]:
    """Save a tool output stream that is too long for the model's context
    into the sandbox, and return its absolute path (None when it
    fits, or when the write failed — then the model just gets the clipped
    text, as before).

    `text` is what the model would have seen in full: already redacted
    (execute_bash_async) and marker-stripped by the caller. It goes to
    `temp/`, which is never eagerly uploaded, so it is a workspace file like
    any other intermediate (live tree, snapshots), not a result card.
    """
    limit = (config.tool_stdout_max_length if stream == "stdout"
             else config.tool_stderr_max_length)
    if len(text) <= limit:
        return None
    return await _write_spill(sbx, text, stream)


async def save_compacted_record(sbx: Optional[Sandbox], text: str) -> Optional[str]:
    """Save the full record of rounds a compaction folds away (the backup
    behind a lossy summary) and return its absolute path; None on failure."""
    if sbx is None:
        return None
    return await _write_spill(sbx, text, "compacted")


async def _write_spill(sbx: Sandbox, text: str, stream: str) -> Optional[str]:
    rel = (f"{config.tool_output_spill_dir.strip('/')}/"
           f"{time.strftime('%H%M%S')}-{uuid.uuid4().hex[:6]}.{stream}.txt")
    body = text[:config.tool_output_spill_max_chars]
    if len(body) < len(text):
        body += f"\n...[output cut at {config.tool_output_spill_max_chars:,} chars]\n"
    path = f"/home/user/{rel}"  # absolute: the note must work from any cwd
    try:
        # files.write creates the parent directory.
        await asyncio.to_thread(sbx.files.write, path, body)
    except Exception as e:
        logger.warning(f"tool output spill failed ({rel}): {e}")
        return None
    return path


def _get_command_timeout(bash_cmd: str) -> int:
    if 'dra-subagent' in bash_cmd.lower():
        return config.bash_timeout_subagent
    return config.bash_timeout_default


@backoff.on_exception(
    backoff.expo, BashExecError, max_tries=3, max_time=300,
    giveup=lambda e: 'TIMEOUT' in str(e)
)
async def execute_bash_async(sbx: Sandbox, command: str, timeout: int = 600,
                             envs: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    start_time = time.time()
    try:
        try:
            execution = await asyncio.to_thread(sbx.commands.run, command, timeout=timeout, envs=envs or {})
            result = asdict(execution)
        except CommandExitException as e:
            # e2b raises for ANY non-zero exit code. That's a normal command
            # outcome, not an infra failure: letting it fall through to the
            # BashExecError path meant failing commands were retried 3× (with
            # side effects re-run), their stdout discarded, and the agent saw
            # exit_code=-1 with a one-line summary instead of the real output.
            result = {
                "exit_code": e.exit_code,
                "stdout": e.stdout,
                "stderr": e.stderr,
                "error": e.error,
            }
        if isinstance(sbx, docker_sandbox.DockerSandbox):
            # The container was started again since the model last ran a
            # command (docker_sandbox._revive): say what was lost, once.
            note = sbx.take_note()
            if note:
                result["stderr"] = note + (result.get("stderr") or "")

        # Scrub injected credentials before the output reaches anything
        # downstream — this single point covers the model context, the SSE
        # stream, DB persistence, and /share pages (agent_loop consumes this
        # dict directly). Off the event loop: stdout can be MBs.
        result = await asyncio.to_thread(_redact_exec_result, result)
        # A search reported its API key refused → switch the key the egress
        # proxy injects (sandbox_secrets). Strips the marker either way. This
        # is also the path of host-side sub-agents' commands (DRA_SUBAGENT_MODE
        # =host), so their refusals switch the key on the spot.
        result = await sandbox_secrets.handle_key_markers(
            getattr(sbx, "sandbox_id", None), command, result)

        # One scan after the command: it feeds the live workspace tree
        # (workspace_update SSE) and queues changed deliverables for the
        # background uploader — the result does not wait for any upload.
        files_after = await scan_files(sbx)
        observe_deliverables(sbx, files_after)
        result['workspace_files'] = files_after

        duration = time.time() - start_time
        cmd_preview = command[:800] + '...' if len(command) > 800 else command
        logger.info(f"Bash exec completed in {duration:.2f}s: {cmd_preview}")
        return result
    except Exception as e:
        duration = time.time() - start_time
        err_str = str(e).lower()
        logger.error(f"Bash exec failed after {duration:.2f}s: {e}")
        if 'timeout' in err_str or 'deadline' in err_str:
            raise BashExecError(f"TIMEOUT after {duration:.2f}s: {e}")
        raise BashExecError(str(e))


# ============================================================================
# edit_file — the text-editor tool's sandbox I/O
# ============================================================================
#
# The edits themselves are file_editor.py (pure). This is the round trip:
# stat → read → edit on the host → write back, wrapped like a bash command —
# the result is redacted and a write is followed by a workspace scan, so an
# edited `outputs/` file becomes a result card and the live tree updates,
# exactly as if the agent had used a heredoc.


async def _read_text_file(sbx: Sandbox, norm: str, rel: str) -> str:
    # stat first: files.read pulls the whole file into this process, and the
    # single worker must not hold a multi-GB log in memory to refuse it.
    info = await _raw_stat(sbx, norm)
    size_s, _, kind = info.partition("|")
    try:
        size = int(size_s) if kind else 0
    except ValueError:
        raise EditError(f"{rel}: cannot stat")
    file_editor.check_stat(rel, exists=bool(kind), is_dir="directory" in kind,
                           is_file="regular" in kind, size=size,
                           max_bytes=config.edit_file_max_bytes, kind=kind)
    try:
        raw = bytes(await asyncio.to_thread(sbx.files.read, norm, format="bytes"))
    except Exception as e:
        raise EditError(f"{rel}: read failed: {e}")
    return file_editor.decode_text(raw, rel, config.edit_file_max_bytes)


async def edit_file_async(sbx: Sandbox, args: Dict[str, Any],
                          read_only_dirs=()) -> Dict[str, Any]:
    """Run one edit_file call. Returns the same dict shape as
    execute_bash_async ({exit_code, stdout, stderr} + workspace manifest), so
    AgentLoop folds both through one path. A refusal is exit_code 1 with the
    reason on stderr — a normal result the model corrects, never an exception.
    """
    start_time = time.time()
    action = args.get("action")
    wrote = False
    try:
        file_editor.check_action(action)
        write = action in file_editor.WRITE_ACTIONS
        norm, rel = file_editor.resolve_path(args.get("path"), read_only_dirs, write=write)
        text = (await _read_text_file(sbx, norm, rel)
                if file_editor.needs_read(action) else None)
        # `existed` only words create's message ("Created" / "Overwrote"):
        # a read action proved it, create asks one stat (not a tree scan).
        existed = text is not None
        if write and text is None:
            existed = bool(await _raw_stat(sbx, norm))
        new_text, stdout = file_editor.apply_edit(
            args, text, rel, existed=existed,
            view_max_chars=config.edit_view_max_chars,
            max_bytes=config.edit_file_max_bytes)
        if new_text is not None:
            try:
                await asyncio.to_thread(sbx.files.write, norm, new_text)
            except Exception as e:
                raise EditError(f"{rel}: write failed: {e}")
            wrote = True
        result: Dict[str, Any] = {"exit_code": 0, "stdout": stdout, "stderr": ""}
    except EditError as e:
        result = {"exit_code": 1, "stdout": "", "stderr": str(e)}

    # Same chokepoint as a bash result: a view or a snippet can show a file the
    # agent filled with `env`, and the stderr can quote a path.
    result = await asyncio.to_thread(_redact_exec_result, result)

    if wrote:
        files_after = await scan_files(sbx)
        observe_deliverables(sbx, files_after)
        result['workspace_files'] = files_after

    logger.info(f"edit_file {action} {str(args.get('path'))[:200]} → exit {result['exit_code']} "
                f"in {time.time() - start_time:.2f}s")
    return result


# ============================================================================
# dra-look — image pickup
# ============================================================================
#
# `dra-look` itself is a normal sandbox command (cli_tools/dra_look.py): the
# shell runs it, so it composes with cd / globs / pipes / parallel like every
# other tool. What it cannot do is put an image into a model context — only the
# loop that owns the message list can. So it reports the resolved path on
# stderr as `__DRA_LOOK__ {"path": ...}` and the caller lands here with that
# path to do the reading and encoding.
#
# The marker comes out of the sandbox, so it is UNTRUSTED input: this function
# is the trust boundary and re-checks containment, size and file type even
# though the in-sandbox CLI checked them too.


async def _raw_stat(sbx: Sandbox, path: str, envs: Optional[Dict[str, str]] = None) -> str:
    """`stat` without execute_bash_async's machinery.

    execute_bash_async follows every command with a full workspace scan — fine
    for agent commands, absurd for an internal stat that changes nothing (it
    used to cost extra tree scans per image looked at).
    """
    cmd = f"stat -c '%s|%F' {shlex.quote(path)}"
    try:
        execution = await asyncio.to_thread(sbx.commands.run, cmd, timeout=60, envs=envs or {})
        return (execution.stdout or "").strip()
    except CommandExitException:
        return ""  # missing / unreadable — same as an empty stat
    except Exception as e:
        logger.warning(f"dra-look stat failed for {path!r}: {e}")
        return ""


async def attach_image(sbx: Sandbox, path: str,
                       envs: Optional[Dict[str, str]] = None) -> Tuple[Optional[dict], Optional[str]]:
    """Read one image out of the sandbox and encode it as an image content part.

    Returns (image_part, None) on success or (None, reason) when the image
    cannot be attached — the caller surfaces the reason on the tool's stderr so
    the model learns why it cannot see the picture.
    """
    import posixpath

    from agent.vision import encode_image_data_url, image_part, sniff_image_mime

    norm = posixpath.normpath(path if path.startswith("/") else f"/home/user/{path}")
    if not norm.startswith("/home/user/"):
        return None, f"{path}: path must be inside /home/user/"
    info = await _raw_stat(sbx, norm, envs)
    if "|" not in info or "regular file" not in info:
        return None, f"{norm}: not a readable file"
    try:
        size = int(info.split("|", 1)[0])
    except ValueError:
        return None, f"{norm}: cannot stat"
    if size > config.vision_decode_max_bytes:
        return None, (f"{norm} is {size} bytes — too large to attach. Downscale or crop "
                      "it first (e.g. with Python/Pillow) and look at the result")
    try:
        raw = bytes(await asyncio.to_thread(sbx.files.read, norm, format="bytes"))
    except Exception as e:
        return None, f"{norm}: read failed: {e}"
    if not sniff_image_mime(raw):
        return None, f"{norm}: not a recognized image (png/jpeg/webp/gif/bmp)"
    url = await asyncio.to_thread(encode_image_data_url, raw)
    if not url:
        return None, f"{norm}: image could not be decoded/recompressed"
    return image_part(url), None


# ============================================================================
# WorkspaceManager
# ============================================================================

class WorkspaceManager:
    @staticmethod
    def get_todo_template(task_description: str) -> str:
        """Initial TODO.md. Written with files.write, NOT a shell heredoc: the
        task text is user input, and a line reading exactly the heredoc
        terminator ended the heredoc early and ran the rest of the question as
        bash under `set -e` — failing the whole turn before it started."""
        timestamp = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')

        return f'''# Task Journal

> Created: {timestamp}

---

## Original Task

{task_description}

---

## Task Plan

> Write your plan below as markdown checkboxes (`- [ ] step`), flip to `- [x]` as steps complete.

---

## Execution Progress

| # | Step | Agent | Status | Output |
|---|------|-------|--------|--------|
| - | Waiting | - | ⏳ | - |

---

## Key Findings Summary

> To be updated...

---

## Notes

- Each agent should read this file before starting
- Only the main agent should write to this file
'''

    @staticmethod
    def get_init_bash_script() -> str:
        tz = shlex.quote(config.sandbox_timezone)
        return f'''#!/bin/bash
set -e

# System zone too, for anything that does not inherit $TZ (best effort).
if [ -f /usr/share/zoneinfo/{tz} ]; then
  sudo -n ln -sf /usr/share/zoneinfo/{tz} /etc/localtime 2>/dev/null && echo {tz} | sudo -n tee /etc/timezone >/dev/null 2>&1 || true
fi

mkdir -p {config.sandbox_upload_dir} outputs research data temp agents logs/subagents
chmod 777 {config.sandbox_upload_dir} outputs research data temp agents logs logs/subagents
chmod 666 TODO.md

echo "✅ Workspace initialized"
ls -la
'''


# ============================================================================
# SharedSandboxContext (with async context manager — Priority 4)
# ============================================================================

CLI_TOOLS_DIR = os.path.join(CHECKOUT, "cli_tools")
SHARED_DIR = os.path.join(CHECKOUT, "shared")   # the modules shipped verbatim beside the CLIs


def cli_files_for_sandbox() -> List[str]:
    """Files copied into every sandbox and installed by cli_tools/install.sh.

    `context_compaction.py` is here so the sub-agent's compaction is the host's
    compaction — the identical file, imported by both loops. `file_editor.py`
    likewise: the sub-agent's edit_file is the host's edit logic. `model_retry.py`
    too: the same rules for which failed model calls go again.
    """
    return ["dra_search.py", "dra_open_url.py", "dra_subagent.py",
            "dra_look.py", "dra_tools.py", "install.sh",
            "dra_desktop.py", "dra_ask.py", "dra_agents.py", "dra_schedule.py", "dra_mcp.py", "dra_bridge_watch.py",
            "dra_notify.py", "dra_later.py", "dra_watch.py", "dra_task.py",
            "context_compaction.py",
            "file_editor.py", "model_retry.py", "sandbox_requirements.txt"]


def mcp_config_path() -> str:
    """Where `dra-mcp` reads the turn's connectors (its CONFIG_PATH)."""
    from features.mcp_connectors import SANDBOX_CONFIG_PATH
    return SANDBOX_CONFIG_PATH


def cli_tool_path(fname: str) -> str:
    """Where a file that rides into the sandbox lives locally.

    CLI tools are in cli_tools/; `context_compaction.py`, `file_editor.py`
    and `model_retry.py` are in shared/ (the backend imports them as
    `shared.<name>`) and are ALSO copied into the sandbox so `dra-subagent`
    shares the host's exact implementation — one file, two importers, zero drift.
    """
    local = os.path.join(CLI_TOOLS_DIR, fname)
    return local if os.path.exists(local) else os.path.join(SHARED_DIR, fname)


def _upload_cli_files(sbx: Sandbox, names: List[str]) -> None:
    """Write the CLI tool files into the sandbox in ONE multipart request (one
    write per file cost ~0.3 s each, ~3 s per sandbox). Blocking (e2b network
    I/O) — call via asyncio.to_thread so it doesn't stall the event loop."""
    entries = []
    for fname in names:
        local_path = cli_tool_path(fname)
        if os.path.exists(local_path):
            with open(local_path, "rb") as f:
                entries.append({"path": f"/tmp/cli_tools/{fname}", "data": f.read()})
    if entries:
        sbx.files.write_files(entries)


def _create_code_sandbox(**kwargs) -> Sandbox:
    """Sandbox(...) from config.sandbox_template, falling back to e2b's
    default template when that one cannot be created from (deleted, renamed,
    another e2b team's key) — install.sh then installs the deps itself.
    Blocking; runs in a thread."""
    template = config.sandbox_template
    if template:
        try:
            return Sandbox.create(template=template, **kwargs)
        except Exception as e:
            logger.warning(f"Sandbox template {template!r} unavailable ({e}) — using the default template")
    return Sandbox.create(**kwargs)


def _kill_orphan_sandbox(task: "asyncio.Future") -> None:
    """Done-callback for a sandbox whose creator was cancelled mid-creation."""
    if task.cancelled() or task.exception() is not None:
        return
    sbx = task.result()

    def _kill():
        try:
            sbx.kill()
            logger.info(f"🧹 Orphaned sandbox {sbx.sandbox_id} killed (run cancelled during creation)")
        except Exception as e:
            logger.error(f"Failed to kill orphaned sandbox: {e}")

    asyncio.get_running_loop().run_in_executor(None, _kill)


def _mirror_reset(sbx, d: str, e2b_lines: str) -> str:
    """Shell lines that leave `d` an empty, writable directory for a mirror.
    With docker `d` is a tmpfs of its own (docker_sandbox.mirror_dirs):
    emptied in place — a mount point can be neither moved nor removed, and
    nothing of the workspace's is under it (the host directory is only
    hidden for the turn, so nothing needs moving aside)."""
    if isinstance(sbx, docker_sandbox.DockerSandbox):
        return f"chmod -R u+w {d} 2>/dev/null || true\nfind {d} -mindepth 1 -delete"
    return e2b_lines


def _install_mirror_sync(sbx, tmp: str, data, cmd: str, timeout: int) -> None:
    """Replay of a mirror install after a docker container was started
    again (DockerSandbox.on_revive). `data`: bytes, or a callable returning
    them (None = skip). Blocking."""
    payload = data() if callable(data) else data
    if payload is None:
        return
    sbx.files.write(tmp, payload)
    sbx.commands.run(cmd, timeout=timeout)


class SharedSandboxContext:
    """Manages the e2b sandbox lifecycle for one conversation turn.

    Usage:
        async with SharedSandboxContext() as ctx:
            await ctx.initialize_workspace(question)
            sbx = await ctx.ensure_sandbox()
            # ... agent loop ...

    The context manager guarantees cleanup on any exit path.
    """

    def __init__(self):
        self.sbx: Optional[Sandbox] = None
        self.sandbox_id: Optional[str] = None
        # e2b workspaces that stay alive (javis.md §P3.27): `persistent` — this
        # turn's sandbox is paused at the end, not killed (set by AgentLoop
        # for a conversation's turn); `persist_key` — the e2bsbx key of the
        # sandbox to resume; `workspace_lost` — it could not be resumed and a
        # new, empty one was created; `api_key` — the e2b key it lives under.
        self.persistent: bool = False
        self.persist_key: Optional[str] = None
        self.workspace_lost: bool = False
        # How long this turn held a code sandbox, for the usage ledger
        # (javis.md §P3.29): from asking for it (creation is billed too) to
        # its kill / pause. `held_backend` says whether it was billed (e2b).
        self.held_seconds: float = 0.0
        self.held_backend: Optional[str] = None
        self._held_since: Optional[float] = None
        self.api_key: Optional[str] = None
        self.workspace_initialized: bool = False
        self.cli_installed: bool = False
        self.original_task: str = ""
        self._sandbox_envs: Dict[str, str] = {}
        # Top-level dirs this turn manages itself and must keep out of the
        # snapshot (the project mirror is rebuilt every turn instead).
        self.excluded_root_dirs: set = set()
        # memories/ holds this turn's read-only memory mirror (memory.py).
        self.memory_mirror_installed = False
        # e2b egress secrets for THIS sandbox (None = real keys in env vars).
        self._secret_plan: Optional[sandbox_secrets.SecretPlan] = None
        self._tavily_secret: Optional[str] = None  # the key the proxy injects now
        # This turn's skill credentials as egress-proxy rules ({host: [rule]},
        # skills.network_rules) — set before the sandbox is created; carried
        # into every update_network too (it replaces the whole config).
        self.extra_network_rules: Dict[str, List[Dict]] = {}
        # The MCP relay token of a read-only turn (mcp_relay, javis.md §P3.25).
        self.mcp_relay_token: Optional[str] = None
        # Their values, registered with the redactor for this turn (an API
        # that echoes a header must not leak it) — dropped again in cleanup.
        self.runtime_secrets: List[str] = []
        # Turn-scoped helper tasks (the MCP token keeper), cancelled in cleanup.
        self.side_tasks: List["asyncio.Task"] = []
        # This turn's background deliverable uploads (start_deliverable_uploads).
        self.uploader: Optional[DeliverableUploader] = None
        # Docker backend: whose workspace directory to mount (set by
        # AgentLoop; None = a throwaway directory, removed in cleanup), and
        # the outputs/ listing the turn started with.
        self.conversation_id: Optional[str] = None
        self._adhoc_workspace: Optional[str] = None
        self._local_baseline: Optional[Dict[str, list]] = None
        self._proxy_token: Optional[str] = None  # egress_proxy registration

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        await self.cleanup()
        return False  # don't suppress exceptions

    def _on_revive(self, key: str, fn) -> None:
        """Docker: what to rebuild in the container if it has to be started
        again mid-turn (docker_sandbox.DockerSandbox._revive). e2b: nothing."""
        if isinstance(self.sbx, docker_sandbox.DockerSandbox):
            self.sbx.on_revive(key, fn)

    @property
    def sandbox_envs(self) -> Dict[str, str]:
        """
        Environment variables passed to every bash command in the sandbox.
        Includes Tavily keys + sub-agent model credentials so dra-subagent
        can call the LLM API directly without calling back to this backend.
        """
        if not self._sandbox_envs:
            subagent_model = config.subagent_model_name
            subagent_api_key = config.models_key.get(subagent_model, "")
            subagent_base_url = config.models_api.get(subagent_model, "")

            self._sandbox_envs = {
                "TAVILY_API_KEYS": ",".join(config.tavily_api_keys),
                "DRA_SUBAGENT_MODEL": subagent_model,
                "DRA_SUBAGENT_API_KEY": subagent_api_key,
                "DRA_SUBAGENT_BASE_URL": subagent_base_url,
                "DRA_SUBAGENT_MAX_TOKENS": str(config.subagent_max_tokens),
                "DRA_SUBAGENT_MAX_TOOLS": str(config.subagent_max_tool_calls),
                "DRA_SUBAGENT_RESULT_MAX_LEN": str(config.subagent_result_max_length),
                "DRA_SUBAGENT_MAX_TIMEOUT": str(config.subagent_max_timeout),
                "DRA_SUBAGENT_MAX_DEPTH": str(config.subagent_max_depth),
                "DRA_SUBAGENT_RETRY_MAX_WAIT": str(config.model_retry_max_wait),
                # The sub-agent compacts against the SAME window the host uses
                # for this model (context_window_tokens is keyed by model —
                # injecting the dict itself would be garbage).
                "DRA_SUBAGENT_CONTEXT_TOKENS": str(config.context_window_tokens.get(
                    config.subagent_model_name, config.context_window_default)),
                "DRA_SUBAGENT_MAX_COMPACTIONS": str(config.context_max_compactions),
                # How this model spells "thinking off" (each provider differs).
                "DRA_SUBAGENT_THINKING_OFF": _subagent_thinking_off(),
                "DRA_SUBAGENT_VISION_TOTAL_B64_MAX": str(config.vision_image_total_b64_max_bytes),
                # Sub-agents run a round's independent bash calls at once, as
                # the main loop does — and honour the same kill switch.
                "DRA_PARALLEL_TOOLS": "1" if config.parallel_tool_calls else "0",
            }
        if self._secret_plan is not None:
            # This sandbox's keys come from the egress proxy — never re-send
            # the real ones with every command.
            return {**self._sandbox_envs, **self._secret_plan.env_overrides()}
        return self._sandbox_envs

    def held_seconds_now(self) -> float:
        """Seconds held so far, the current hold included (a run closed
        before its cleanup ran still counts up to now)."""
        live = time.monotonic() - self._held_since if self._held_since is not None else 0.0
        return self.held_seconds + live

    def _stop_hold(self) -> None:
        if self._held_since is not None:
            self.held_seconds += time.monotonic() - self._held_since
            self._held_since = None

    async def ensure_sandbox(self) -> Sandbox:
        if self.sbx is not None:
            return await self._ensure_sandbox()
        t0 = time.monotonic()
        sbx = await self._ensure_sandbox()
        if self.sbx is not None and self._held_since is None:
            self._held_since = t0
            self.held_backend = "docker" if isinstance(self.sbx, docker_sandbox.DockerSandbox) else "e2b"
        return sbx

    async def _ensure_sandbox(self) -> Sandbox:
        if self.sbx is None:
            static_envs = {
                "TAVILY_API_KEYS": ",".join(config.tavily_api_keys),
                "DRA_SUBAGENT_MODEL": config.subagent_model_name,
                "DRA_SUBAGENT_API_KEY": config.models_key.get(config.subagent_model_name, ""),
                "DRA_SUBAGENT_BASE_URL": config.models_api.get(config.subagent_model_name, ""),
                "DRA_SUBAGENT_MAX_TOKENS": str(config.subagent_max_tokens),
                "DRA_SUBAGENT_MAX_TOOLS": str(config.subagent_max_tool_calls),
                "DRA_SUBAGENT_RESULT_MAX_LEN": str(config.subagent_result_max_length),
                "DRA_SUBAGENT_MAX_TIMEOUT": str(config.subagent_max_timeout),
                "DRA_SUBAGENT_MAX_DEPTH": str(config.subagent_max_depth),
                "DRA_SUBAGENT_RETRY_MAX_WAIT": str(config.model_retry_max_wait),
                # The sub-agent compacts against the SAME window the host uses
                # for this model (context_window_tokens is keyed by model —
                # injecting the dict itself would be garbage).
                "DRA_SUBAGENT_CONTEXT_TOKENS": str(config.context_window_tokens.get(
                    config.subagent_model_name, config.context_window_default)),
                "DRA_SUBAGENT_MAX_COMPACTIONS": str(config.context_max_compactions),
                # How this model spells "thinking off" (each provider differs).
                "DRA_SUBAGENT_THINKING_OFF": _subagent_thinking_off(),
                "DRA_SUBAGENT_VISION_TOTAL_B64_MAX": str(config.vision_image_total_b64_max_bytes),
                # Sub-agents run a round's independent bash calls at once, as
                # the main loop does — and honour the same kill switch.
                "DRA_PARALLEL_TOOLS": "1" if config.parallel_tool_calls else "0",
                # e2b boots in UTC; every process in the sandbox (bash, python,
                # sub-agents) reads its clock in the deployment's zone instead.
                # Not a secret. The init script also points /etc/localtime at it.
                "TZ": config.sandbox_timezone,
            }
            if docker_sandbox.enabled():
                self.sbx = await self._create_docker_sandbox(static_envs)
                self.sandbox_id = self.sbx.sandbox_id
                register_sandbox(self.sbx)
                return self.sbx
            if self.persistent and self.persist_key:
                resumed = await self._resume_persistent()
                if resumed is not None:
                    return resumed
            api_key = random.choice(config.e2b_api_keys)
            create_kwargs = {}
            if self.persistent:
                # A backend that dies mid-turn leaves it paused, not killed;
                # the CA settings ride the creation envs for every later turn
                # (a turn with credential rules needs them, §P3.27).
                create_kwargs["lifecycle"] = {"on_timeout": "pause"}
                create_kwargs["metadata"] = e2b_persist.metadata(self.conversation_id)
                static_envs.update({"SSL_CERT_FILE": sandbox_secrets.SYSTEM_CA_BUNDLE,
                                    "REQUESTS_CA_BUNDLE": sandbox_secrets.SYSTEM_CA_BUNDLE,
                                    "NODE_EXTRA_CA_CERTS": sandbox_secrets.E2B_PROXY_CA})
            plan = await asyncio.to_thread(sandbox_secrets.ensure_secrets)
            if plan is not None:
                static_envs.update(plan.env_overrides())
                self._tavily_secret = sandbox_secrets.pick_tavily(plan)
            elif self.extra_network_rules:
                # Skill credentials need the proxy's re-signed TLS trusted
                # even when our own keys are env vars.
                static_envs.update({"SSL_CERT_FILE": sandbox_secrets.SYSTEM_CA_BUNDLE,
                                    "REQUESTS_CA_BUNDLE": sandbox_secrets.SYSTEM_CA_BUNDLE,
                                    "NODE_EXTRA_CA_CERTS": sandbox_secrets.E2B_PROXY_CA})
            self._secret_plan = plan
            network = self._network(self._tavily_secret)
            if network["rules"]:
                create_kwargs["network"] = network
            # Sandbox creation is a blocking HTTP call (1-3s) — off the event loop.
            # Shielded: cancelling a to_thread await does NOT stop the thread,
            # so a run cancelled mid-creation used to get a sandbox that was
            # never assigned to self.sbx — cleanup() couldn't see it and it ran
            # (and billed) until sandbox_timeout. Now the orphan is killed as
            # soon as it exists.
            create = asyncio.ensure_future(asyncio.to_thread(
                _create_code_sandbox, api_key=api_key, timeout=config.sandbox_timeout, envs=static_envs,
                **create_kwargs,
            ))
            try:
                self.sbx = await asyncio.shield(create)
            except asyncio.CancelledError:
                create.add_done_callback(_kill_orphan_sandbox)
                raise
            self.sandbox_id = self.sbx.sandbox_id
            self.api_key = api_key
            if self.persistent:
                e2b_persist.hold(self.sandbox_id)
                e2b_persist.bind(self.conversation_id, self.sandbox_id, api_key)
            register_sandbox(self.sbx)
            if plan is not None:
                sandbox_secrets.register_rotator(self.sandbox_id, self.rotate_tavily_key)
            logger.info(f"🔧 Sandbox {self.sandbox_id} started")
        return self.sbx

    async def _resume_persistent(self) -> Optional[Sandbox]:
        """Resume the conversation's paused sandbox (§P3.27) and give it THIS
        turn's network rules — always, empty ones too: the last turn's
        credentials must not carry over (an unattended turn after a typed
        one). Returns None when it cannot be resumed (a new, empty one is
        created and `workspace_lost` set); raises when the rules cannot be
        replaced, rather than run a turn under the wrong ones."""
        parsed = e2b_persist.parse_key(self.persist_key)
        api_key = e2b_persist.api_key_for(parsed[2]) if parsed else None
        if not parsed or not api_key:
            logger.warning(f"Workspace sandbox key {self.persist_key!r} unusable — starting a new sandbox")
            self.workspace_lost = True
            return None
        sandbox_id = parsed[1]
        t0 = time.time()
        # Held from before the resume: a host read's delayed pause must not
        # fire on it now (e2b_persist.lease).
        e2b_persist.hold(sandbox_id)
        try:
            sbx = await asyncio.to_thread(e2b_persist.resume, sandbox_id, api_key, config.sandbox_timeout)
        except Exception as e:
            e2b_persist.release(sandbox_id)
            logger.warning(f"Workspace sandbox {sandbox_id} could not be resumed ({e}) — starting a new one")
            self.workspace_lost = True
            return None
        self.sbx, self.sandbox_id, self.api_key = sbx, sbx.sandbox_id, api_key
        e2b_persist.bind(self.conversation_id, self.sandbox_id, api_key)
        register_sandbox(sbx)
        self._secret_plan = await asyncio.to_thread(sandbox_secrets.ensure_secrets)
        if self._secret_plan is not None:
            self._tavily_secret = sandbox_secrets.pick_tavily(self._secret_plan)
            sandbox_secrets.register_rotator(self.sandbox_id, self.rotate_tavily_key)
        try:
            await asyncio.to_thread(sbx.update_network, self._network(self._tavily_secret))
        except Exception as e:
            logger.error(f"Workspace sandbox {sandbox_id}: this turn's network rules not applied ({e})")
            raise RuntimeError("the workspace sandbox could not take this turn's network rules") from e
        logger.info(f"🔧 Sandbox {sandbox_id} resumed in {time.time() - t0:.1f}s")
        return sbx

    async def _create_docker_sandbox(self, envs: Dict[str, str]) -> Sandbox:
        """The turn's local container on the conversation's workspace
        directory. Our own API keys ride its env (the redactor still scrubs
        them from everything that leaves). Header rules — skill / MCP
        connector credentials — stay out of it, as with e2b: the turn's HTTPS
        goes through egress_proxy, which sets them for their hosts."""
        workspace = docker_sandbox.workspace_dir(self.conversation_id)
        if workspace is None:
            workspace = docker_sandbox.adhoc_workspace_dir()
            self._adhoc_workspace = workspace
        proxy_ca = None
        if self.extra_network_rules:
            try:
                self._proxy_token, proxy_env = await asyncio.to_thread(
                    egress_proxy.register, self.extra_network_rules)
                proxy_ca = await asyncio.to_thread(egress_proxy.ca_cert_pem)
                envs = {**envs, **proxy_env,
                        "SSL_CERT_FILE": sandbox_secrets.SYSTEM_CA_BUNDLE,
                        "REQUESTS_CA_BUNDLE": sandbox_secrets.SYSTEM_CA_BUNDLE,
                        "NODE_EXTRA_CA_CERTS": "/usr/local/share/ca-certificates/dra-egress-proxy.crt"}
            except Exception as e:
                # The turn still runs; calls to these hosts go out without
                # their credentials (and say 401).
                logger.error(f"Local egress proxy unavailable — credentials for "
                             f"{', '.join(sorted(self.extra_network_rules))} are not injected: {e}")
        create = asyncio.ensure_future(asyncio.to_thread(
            docker_sandbox.DockerSandbox.create, workspace, envs, config.sandbox_timeout, proxy_ca))
        try:
            return await asyncio.shield(create)
        except asyncio.CancelledError:
            create.add_done_callback(_kill_orphan_sandbox)
            raise

    def _network(self, tavily_secret: Optional[str]) -> Dict:
        """The sandbox's whole egress config: our keys (when the secrets plan
        is on) plus this turn's skill credentials. Our hosts always win."""
        rules = dict(self._secret_plan.network(tavily_secret)["rules"]) if self._secret_plan else {}
        for host, rule in self.extra_network_rules.items():
            rules.setdefault(host, rule)
        return {"rules": rules}

    async def set_network_header(self, host: str, header: str, value: str,
                                 replaces: Optional[str] = None) -> bool:
        """Swap one injected header (an MCP access token was refreshed) —
        in the rules and, once the sandbox exists, live via update_network
        (new connections only; dra-mcp opens one per call). `replaces`: only
        when the header still holds that value (a skill's own value on the
        same host + header is left alone)."""
        rules = self.extra_network_rules.get(host)
        if not rules:
            return False
        headers = rules[0].setdefault("transform", {}).setdefault("headers", {})
        if replaces is not None and headers.get(header) != replaces:
            return False
        headers[header] = value
        register_runtime_secret(value)
        self.runtime_secrets.append(value)
        if self.sbx is not None:
            try:
                await asyncio.to_thread(self.sbx.update_network, self._network(self._tavily_secret))
            except Exception as e:
                logger.warning(f"Network rule update for {host} failed: {e}")
                return False
        return True

    async def rotate_tavily_key(self) -> Optional[str]:
        """A search in this sandbox reported its Tavily key refused: mark it,
        point the egress proxy at another key (update_network, ~0.3 s, live
        for every NEW connection) and return a note for the tool result.
        None when keys are env vars (dra-search picks per call there)."""
        plan = self._secret_plan
        if plan is None or self.sbx is None or not plan.tavily_secrets:
            return None
        sandbox_secrets.mark_bad(self._tavily_secret)
        new = sandbox_secrets.pick_tavily(plan, exclude={self._tavily_secret})
        if not new:
            return "[search API key refused (invalid or out of quota) and there is no other key configured]"
        try:
            await asyncio.to_thread(self.sbx.update_network, self._network(new))
        except Exception as e:
            logger.warning(f"Tavily key switch failed for {self.sandbox_id}: {e}")
            return "[search API key refused (invalid or out of quota); switching keys failed — searching may keep failing this turn]"
        logger.info(f"🔐 {self.sandbox_id}: Tavily key {self._tavily_secret} → {new}")
        self._tavily_secret = new
        return ("[search API key was refused (invalid or out of quota) — switched to another key. "
                "Re-run the failed search / URL fetch.]")

    async def install_cli_tools(self):
        if self.cli_installed:
            return
        sbx = await self.ensure_sandbox()
        max_retries = 3
        cli_files = cli_files_for_sandbox()
        for attempt in range(max_retries):
            try:
                # Blocking e2b writes — off the event loop so concurrent
                # requests aren't stalled during sandbox setup.
                await asyncio.to_thread(_upload_cli_files, sbx, cli_files)
                break
            except Exception as e:
                if attempt < max_retries - 1:
                    wait_time = (attempt + 1) * 3
                    logger.warning(f"  CLI upload attempt {attempt+1} failed: {e}, retrying in {wait_time}s...")
                    await asyncio.sleep(wait_time)
                else:
                    raise

        result = await asyncio.to_thread(sbx.commands.run, "bash /tmp/cli_tools/install.sh", timeout=120)
        logger.info(f"  CLI install stdout: {result.stdout[:200] if result.stdout else '(empty)'}")
        if result.stderr:
            logger.warning(f"  CLI install stderr: {result.stderr[:200]}")
        self.cli_installed = True
        self._on_revive("cli", lambda s: (_upload_cli_files(s, cli_files),
                                          s.commands.run("bash /tmp/cli_tools/install.sh", timeout=120)))
        logger.info(f"✅ CLI tools installed in sandbox {self.sandbox_id}")

    async def initialize_workspace(self, task_description: str):
        if self.workspace_initialized:
            return
        self.original_task = task_description
        sbx = await self.ensure_sandbox()
        await self.install_cli_tools()
        # A local workspace already holds the conversation's TODO.md (with
        # e2b the snapshot restore puts it back over this template).
        local = getattr(sbx, "workspace", None) if docker_sandbox.enabled() else None
        if not (local and os.path.isfile(os.path.join(local, "TODO.md"))):
            await asyncio.to_thread(
                sbx.files.write, "/home/user/TODO.md",
                WorkspaceManager.get_todo_template(task_description),
            )
        init_script = WorkspaceManager.get_init_bash_script()
        result = await asyncio.to_thread(sbx.commands.run, init_script, timeout=60)
        logger.info(f"Workspace init: {result.stdout[:200] if result.stdout else ''}")
        self.workspace_initialized = True
        self._on_revive("init", lambda s: s.commands.run(init_script, timeout=60))
        logger.info(f"✅ Workspace initialized in sandbox {self.sandbox_id}")

    async def reset_todo(self, task_description: str) -> None:
        """A fresh TODO.md for this turn's task, over whatever the workspace
        (docker) or the snapshot (e2b) brought back. The Javis main line only:
        it never ends, so a conversation-long journal would name its first
        message as "the original task" forever."""
        sbx = await self.ensure_sandbox()
        await asyncio.to_thread(
            sbx.files.write, "/home/user/TODO.md",
            WorkspaceManager.get_todo_template(task_description),
        )

    async def run_housekeeping(self, script: str, timeout: int = 60) -> str:
        """A host-written maintenance command (the main line's sweep,
        javis_workspace.py): its stdout, never raising on a non-zero exit."""
        sbx = await self.ensure_sandbox()
        try:
            result = await asyncio.to_thread(sbx.commands.run, script, timeout=timeout)
        except CommandExitException as e:
            result = e
        return getattr(result, "stdout", "") or ""

    async def restore_prior_files(self, prior_files: Dict[str, str],
                                  conversation_id: Optional[str] = None):
        if not prior_files or docker_sandbox.enabled():
            # Local workspace: the files are still in the directory.
            return
        # Private upload originals are presigned for this one restore — and
        # only this conversation's: prior_files is client-supplied, so a key
        # of another conversation must not be turned into a download link.
        resolved: Dict[str, str] = {}
        for rel_path, url in prior_files.items():
            if docker_sandbox.parse_file_url(url):
                continue  # a local workspace's file: not a URL a sandbox can fetch
            key = upload_object_key(url)
            if key is None:
                resolved[rel_path] = url
            elif upload_key_allowed(key, conversation_id):
                resolved[rel_path] = sign_snapshot_url(key, "GET", expires=900)
            else:
                logger.warning(f"  Restore skipped {rel_path}: upload object of another conversation")
        prior_files = resolved
        if not prior_files:
            return
        sbx = await self.ensure_sandbox()
        logger.info(f"🔄 Restoring {len(prior_files)} files from prior turns...")
        dirs = set()
        for rel_path in prior_files:
            parent = os.path.dirname(rel_path)
            if parent:
                dirs.add(parent)
        if dirs:
            # Same single-quote escaping as the curl/verify commands below — an
            # apostrophe in a dirname would otherwise break out of the quoting
            # and fail the whole batch.
            mkdir_cmd = " && ".join(
                "mkdir -p '/home/user/{}'".format(d.replace("'", "'\\''"))
                for d in sorted(dirs)
            )
            try:
                await asyncio.to_thread(sbx.commands.run, mkdir_cmd, timeout=30)
            except Exception as e:
                logger.warning(f"  mkdir for restore failed: {e}")
        BATCH_SIZE = 5
        items = list(prior_files.items())
        restored = 0
        failed = 0
        for batch_start in range(0, len(items), BATCH_SIZE):
            batch = items[batch_start:batch_start + BATCH_SIZE]
            curl_parts = []
            for rel_path, oss_url in batch:
                escaped_url = oss_url.replace("'", "'\\''")
                escaped_path = f"/home/user/{rel_path}".replace("'", "'\\''")
                curl_parts.append(f"curl -fsSL --max-time 60 '{escaped_url}' -o '{escaped_path}'")
            cmd = " & ".join(curl_parts) + " & wait" if len(curl_parts) > 1 else curl_parts[0]
            try:
                result = await asyncio.to_thread(sbx.commands.run, cmd, timeout=90)
                if result.exit_code == 0:
                    for rel_path, _ in batch:
                        escaped_rel = rel_path.replace("'", "'\\''")
                        verify_cmd = f"test -s '/home/user/{escaped_rel}'"
                        verify_res = await asyncio.to_thread(sbx.commands.run, verify_cmd, timeout=15)
                        if verify_res.exit_code == 0:
                            restored += 1
                        else:
                            failed += 1
                            logger.warning(f"  Restore verify failed: {rel_path}")
                else:
                    failed += len(batch)
                    logger.warning(f"  Batch restore exit_code={result.exit_code}")
            except Exception as e:
                failed += len(batch)
                logger.warning(f"  Batch restore failed: {e}")
        if "TODO.md" in prior_files:
            try:
                escaped_url = prior_files["TODO.md"].replace("'", "'\\''")
                cmd = f"curl -fsSL --max-time 30 '{escaped_url}' -o '/home/user/TODO.md'"
                await asyncio.to_thread(sbx.commands.run, cmd, timeout=45)
            except Exception as e:
                logger.warning(f"  TODO.md re-restore failed: {e}")
        logger.info(f"✅ Restored {restored}/{len(prior_files)} files ({failed} failed)")

    async def restore_snapshot(self, key: str) -> bool:
        """Restore the whole workspace from a snapshot object: one curl + one
        in-sandbox unzip, regardless of file count. Returns False on any
        failure so the caller can fall back to the per-file prior_files path."""
        if docker_sandbox.enabled():
            # Nothing to restore: the mounted directory is the workspace.
            await self.ensure_sandbox()
            return True
        if not _cloud_enabled():
            return False
        sbx = await self.ensure_sandbox()
        timeout = config.snapshot_restore_timeout
        cmd = _snapshot_restore_script(sign_snapshot_url(key, "GET"), timeout)
        t0 = time.time()
        try:
            result = await asyncio.to_thread(sbx.commands.run, cmd, timeout=timeout)
        except CommandExitException as e:
            logger.warning(f"Snapshot restore failed: exit={e.exit_code} stderr={(e.stderr or '')[:300]}")
            return False
        except Exception as e:
            logger.warning(f"Snapshot restore failed: {e}")
            return False
        if "RESTORED:" not in (result.stdout or ""):
            logger.warning(f"Snapshot restore produced no marker: {(result.stdout or '')[:300]}")
            return False
        logger.info(f"🔄 Snapshot restored from {key} in {time.time() - t0:.1f}s")
        return True

    async def install_project_bundle(self, bundle_path: str) -> bool:
        """Mirror a project's reference files into `project/`, read-only.

        One write of the host-built zip + one in-sandbox unzip, whatever the
        file count (same shape as the snapshot restore). Runs AFTER the
        snapshot restore and wipes `project/` first, so the latest project
        version always wins. On success the dir is excluded from this turn's
        snapshot: it is rebuilt every turn, and a stored copy would bring a
        deleted or replaced file back. Returns False on failure (the turn
        goes on without it; the system prompt still names the files)."""
        sbx = await self.ensure_sandbox()
        d = config.sandbox_project_dir
        tmp = "/tmp/dra_project_bundle.zip"
        t0 = time.time()
        def _upload():
            with open(bundle_path, "rb") as fh:
                sbx.files.write(tmp, fh)

        try:
            await asyncio.to_thread(_upload)
            # chmod first: a read-only tree (an earlier mirror) can't be rm'd.
            reset = _mirror_reset(sbx, d, f"""if [ -e {d} ]; then chmod -R u+w {d} || true; fi
rm -rf {d}
mkdir -p {d}""")
            cmd = f"""set -e
cd /home/user
{reset}
python3 - <<'PYEOF'
import zipfile
z = zipfile.ZipFile('{tmp}')
z.extractall('{d}')
print('PROJECT_FILES:' + str(sum(1 for i in z.infolist() if not i.is_dir())))
PYEOF
rm -f {tmp}
chmod -R a-w {d}
"""
            result = await asyncio.to_thread(
                sbx.commands.run, cmd, timeout=config.project_bundle_timeout)
        except CommandExitException as e:
            logger.warning(f"Project bundle install failed: exit={e.exit_code} stderr={(e.stderr or '')[:300]}")
            return False
        except Exception as e:
            logger.warning(f"Project bundle install failed: {e}")
            return False
        if "PROJECT_FILES:" not in (result.stdout or ""):
            logger.warning(f"Project bundle install produced no marker: {(result.stdout or '')[:300]}")
            return False
        self.excluded_root_dirs.add(d)

        def _bundle() -> Optional[bytes]:
            try:
                with open(bundle_path, "rb") as fh:
                    return fh.read()
            except OSError:
                return None
        self._on_revive("project", lambda s: _install_mirror_sync(
            s, tmp, _bundle, cmd, config.project_bundle_timeout))
        logger.info(f"📚 Project files installed into {d}/ in {time.time() - t0:.1f}s")
        return True

    async def install_memory_mirror(self, zip_bytes: bytes) -> bool:
        """Mirror the turn's memory files into `memories/`, read-only.

        Same shape as the project bundle (one write + one in-sandbox unzip)
        and the same reason to stay out of the snapshot: the DB is the source
        of truth, and a stored copy would bring back a deleted memory. The
        mirror is never snapshotted, so a `memories/` found here on the first
        install is the workspace's OWN directory (the agent made one in an
        earlier turn) — it is moved aside, not deleted. Returns False on
        failure: the turn goes on (the core files are in the prompt anyway)."""
        sbx = await self.ensure_sandbox()
        d = config.sandbox_memory_dir
        tmp = f"/tmp/dra_memory_{uuid.uuid4().hex[:8]}.zip"
        aside = f'mv {d} "{d}.workspace-$(date +%s)"' if not self.memory_mirror_installed else ":"
        reset = _mirror_reset(sbx, d, f"""if [ -e {d} ]; then chmod -R u+w {d} || true; {aside}; fi
rm -rf {d}
mkdir -p {d}""")
        cmd = f"""set -e
cd /home/user
{reset}
python3 - <<'MEMEOF'
import zipfile
zipfile.ZipFile('{tmp}').extractall('{d}')
print('MEMORY_MIRROR:ok')
MEMEOF
rm -f {tmp}
chmod -R a-w {d}
"""
        try:
            await asyncio.to_thread(sbx.files.write, tmp, zip_bytes)
            result = await asyncio.to_thread(
                sbx.commands.run, cmd, timeout=config.memory_mirror_timeout)
        except CommandExitException as e:
            logger.warning(f"Memory mirror install failed: exit={e.exit_code} stderr={(e.stderr or '')[:300]}")
            return False
        except Exception as e:
            logger.warning(f"Memory mirror install failed: {e}")
            return False
        if "MEMORY_MIRROR:ok" not in (result.stdout or ""):
            logger.warning(f"Memory mirror install produced no marker: {(result.stdout or '')[:300]}")
            return False
        self.memory_mirror_installed = True
        self.excluded_root_dirs.add(d)
        self._on_revive("memory", lambda s: _install_mirror_sync(
            s, tmp, zip_bytes, cmd, config.memory_mirror_timeout))
        return True

    async def install_skills_mirror(self, zip_bytes: bytes) -> bool:
        """Mirror the turn's skills into `skills/`, read-only.

        Same shape as the memory mirror (one write + one in-sandbox unzip) and
        the same reasons: it is rebuilt every turn and never snapshotted (a
        stored copy would bring back a deleted or switched-off skill), so a
        `skills/` found here is the workspace's OWN directory — moved aside,
        not deleted. Executable bits ride the zip's mode (extractall drops
        them). Returns False on failure: the turn goes on without skills."""
        sbx = await self.ensure_sandbox()
        d = config.sandbox_skills_dir
        tmp = f"/tmp/dra_skills_{uuid.uuid4().hex[:8]}.zip"
        reset = _mirror_reset(sbx, d, f"""if [ -e {d} ]; then chmod -R u+w {d} || true; mv {d} "{d}.workspace-$(date +%s)"; fi
mkdir -p {d}""")
        cmd = f"""set -e
cd /home/user
{reset}
python3 - <<'SKILLSEOF'
import os, zipfile
z = zipfile.ZipFile('{tmp}')
for info in z.infolist():
    p = z.extract(info, '{d}')
    if not info.is_dir():
        os.chmod(p, 0o755 if (info.external_attr >> 16) & 0o111 else 0o644)
print('SKILLS_MIRROR:' + str(len({{i.filename.split('/')[0] for i in z.infolist()}})))
SKILLSEOF
rm -f {tmp}
chmod -R a-w {d}
"""
        t0 = time.time()
        try:
            await asyncio.to_thread(sbx.files.write, tmp, zip_bytes)
            result = await asyncio.to_thread(
                sbx.commands.run, cmd, timeout=config.skill_mirror_timeout)
        except CommandExitException as e:
            logger.warning(f"Skills mirror install failed: exit={e.exit_code} stderr={(e.stderr or '')[:300]}")
            return False
        except Exception as e:
            logger.warning(f"Skills mirror install failed: {e}")
            return False
        if "SKILLS_MIRROR:" not in (result.stdout or ""):
            logger.warning(f"Skills mirror install produced no marker: {(result.stdout or '')[:300]}")
            return False
        self.excluded_root_dirs.add(d)
        self._on_revive("skills", lambda s: _install_mirror_sync(
            s, tmp, zip_bytes, cmd, config.skill_mirror_timeout))
        logger.info(f"🧩 Skills installed into {d}/ in {time.time() - t0:.1f}s")
        return True

    async def install_mcp_config(self, data: bytes) -> bool:
        """Write this turn's MCP connector list where `dra-mcp` reads it
        (/tmp/dra_mcp/servers.json — outside /home/user, so it is never
        snapshotted: the next turn writes the then-current list). No
        credential is in it. Returns False on failure."""
        sbx = await self.ensure_sandbox()
        try:
            await asyncio.to_thread(sbx.files.write, mcp_config_path(), data)
        except Exception as e:
            logger.warning(f"MCP config install failed: {e}")
            return False
        self._on_revive("mcp", lambda s: s.files.write(mcp_config_path(), data))
        return True

    async def write_memory_file(self, scope: str, name: str, content: str,
                                mirror_zip: bytes) -> bool:
        """Write one saved memory file through to the read-only mirror, so the
        rest of this turn (bash, sub-agents) reads the new version. Installs
        the mirror first when this turn had none (`mirror_zip` = the
        turn-start files). Best-effort: the DB already holds the change.

        Copied in with plain shell, not sbx.files.write onto the target: the
        bits have to be lifted and put back around the copy either way, and
        a staged tmp file keeps the content out of the command line."""
        if not self.memory_mirror_installed and not await self.install_memory_mirror(mirror_zip):
            return False
        sbx = await self.ensure_sandbox()
        root = f"/home/user/{config.sandbox_memory_dir}"
        d = f"{root}/{scope}"
        dst = shlex.quote(f"{d}/{name}")
        tmp = f"/tmp/dra_memory_{uuid.uuid4().hex[:8]}.tmp"
        cmd = (f"set -e; chmod u+w {root}; mkdir -p {d}; chmod u+w {d}; "
               f"if [ -e {dst} ]; then chmod u+w {dst}; fi; cp {tmp} {dst}; "
               f"chmod a-w {dst} {d} {root}; rm -f {tmp}")
        try:
            await asyncio.to_thread(sbx.files.write, tmp, content)
            await asyncio.to_thread(sbx.commands.run, cmd, timeout=config.memory_mirror_timeout)
            # Replayed after the mirror's own install (registered earlier).
            self._on_revive(f"memory:{scope}/{name}", lambda s: _install_mirror_sync(
                s, tmp, content, cmd, config.memory_mirror_timeout))
            return True
        except Exception as e:
            logger.warning(f"Memory mirror write-through failed for {scope}/{name}: {e}")
            return False

    async def snapshot_workspace(self, key: str) -> Optional[Dict[str, Any]]:
        """Zip the whole workspace inside the sandbox, upload it to OSS via a
        presigned PUT, and mark the object private. Returns the manifest dict
        ({files, git_repos, total_files, total_size, ...}) or None on failure.

        Fail-closed on the ACL step: a snapshot holds the full workspace, so if
        it can't be made private it must not survive at all.

        Docker backend: the workspace is a host directory that simply stays —
        the "snapshot" is its listing, taken on the host.
        """
        if isinstance(self.sbx, docker_sandbox.DockerSandbox):
            try:
                return await asyncio.to_thread(
                    docker_sandbox.build_manifest, self.sbx.workspace, docker_sandbox.mirror_dirs())
            except Exception as e:
                logger.warning(f"Workspace listing failed: {e}")
                return None
        if self.persistent and self.sbx is not None:
            return await self._list_persistent()
        if not _cloud_enabled() or self.sbx is None:
            return None
        return await zip_and_upload(self.sbx, key, self.excluded_root_dirs)

    async def _list_persistent(self) -> Optional[Dict[str, Any]]:
        """A paused e2b workspace (§P3.27): its listing, no zip — the sandbox
        itself is what the next turn resumes."""
        try:
            result = await asyncio.to_thread(
                self.sbx.commands.run, _snapshot_create_script(self.excluded_root_dirs, list_only=True),
                timeout=config.snapshot_create_timeout)
        except Exception as e:
            logger.warning(f"Workspace listing failed: {e}")
            return None
        for line in (result.stdout or "").splitlines():
            if line.startswith("SNAPSHOT_MANIFEST_JSON:"):
                try:
                    return json.loads(line[len("SNAPSHOT_MANIFEST_JSON:"):])
                except json.JSONDecodeError:
                    return None
        return None

    def persist_key_now(self) -> Optional[str]:
        """The e2bsbx key that names this turn's sandbox (stored at turn end)."""
        if not (self.persistent and self.sandbox_id and self.api_key and self.conversation_id):
            return None
        return e2b_persist.make_key(self.conversation_id, self.sandbox_id, self.api_key)

    async def read_todo(self) -> str:
        if not self.workspace_initialized:
            return "Workspace not initialized"
        sbx = await self.ensure_sandbox()
        result = await asyncio.to_thread(sbx.commands.run, "cat TODO.md", timeout=15)
        return result.stdout or "Unable to read TODO.md"

    async def start_deliverable_uploads(self) -> None:
        """Begin collecting this turn's deliverables (call once the restore,
        mirrors and uploads are in place: that scan is the baseline)."""
        if docker_sandbox.enabled() or self.persistent:
            # Nothing to upload — deliverables are served from the directory,
            # or from the paused e2b sandbox (javis.md §P3.27 P2), by
            # /workspace-file.
            if self._local_baseline is None:
                self._local_baseline = await scan_files(await self.ensure_sandbox())
            return
        if not _cloud_enabled() or self.uploader is not None:
            return
        sbx = await self.ensure_sandbox()
        files = await scan_files(sbx)
        if not files:
            files = await scan_files(sbx)
        self.uploader = DeliverableUploader(sbx)
        self.uploader.seed(files)
        _uploaders[self.sandbox_id] = self.uploader

    async def finish_deliverable_uploads(self, timeout: float) -> Tuple[Dict[str, str], Dict[str, list]]:
        """Turn end: ({path: url} of the deliverables that still exist,
        the final workspace scan — {} when it failed)."""
        if self._local_baseline is not None and self.sbx is not None:
            # This turn's deliverables = outputs/ files that are new or
            # changed since the turn began; their URL is the workspace file.
            final = await scan_files(self.sbx)
            urls = {}
            if self.conversation_id:
                urls = {p: docker_sandbox.file_url(self.conversation_id, p)
                        for p, meta in final.items()
                        if p.startswith(tuple(config.eager_upload_prefixes))
                        and self._local_baseline.get(p) != meta}
            return urls, final
        if self.uploader is None or self.sbx is None:
            return {}, {}
        final = await scan_files(self.sbx)
        try:
            urls = await self.uploader.finish(final, timeout)
        except Exception as e:
            logger.error(f"Deliverable uploads did not finish: {e}")
            urls = {}
        return urls, final

    async def extend_lifetime(self, seconds: int) -> None:
        """Keep the sandbox alive for `seconds` from now (a turn that ran
        close to sandbox_timeout must not lose its snapshot to the expiry).
        Best-effort; the sandbox is killed right after anyway."""
        if self.sbx is None:
            return
        try:
            await asyncio.to_thread(self.sbx.set_timeout, int(seconds))
        except Exception as e:
            logger.warning(f"Sandbox lifetime not extended: {e}")

    async def _pause_persistent(self) -> None:
        """Turn end of a workspace that stays alive (§P3.27): what a new
        docker container gives for free — no leftover processes, an empty
        /tmp, none of this turn's read-only mirrors — then pause. A pause
        refused now (e2b 503 while the node finishes a snapshot) leaves it to
        the short timeout and `on_timeout: pause`."""
        sbx, sid = self.sbx, self.sandbox_id
        e2b_persist.unbind(self.conversation_id, sid)
        if e2b_persist.release(sid):
            # A host read holds it (e2b_persist.lease): it pauses it when done.
            # The cleanup still runs — this turn's processes and mirrors go.
            logger.info(f"Workspace sandbox {sid}: a host read holds it — it will pause it")
            pause = False
        else:
            pause = True
        mirrors = " ".join(shlex.quote(d) for d in sorted(self.excluded_root_dirs))
        try:
            await asyncio.to_thread(
                sbx.commands.run, f"bash -c {shlex.quote(e2b_persist.TURN_END_CLEANUP)} cleanup {mirrors}",
                timeout=60)
        except Exception as e:
            logger.warning(f"Workspace sandbox {sid}: turn-end cleanup failed ({e}) — pausing anyway")
        if not pause:
            return
        for attempt in (1, 2):
            try:
                t0 = time.time()
                await asyncio.to_thread(sbx.pause)
                logger.info(f"⏸️ Sandbox {sid} paused in {time.time() - t0:.1f}s")
                return
            except Exception as e:
                logger.warning(f"Workspace sandbox {sid}: pause attempt {attempt} failed ({e})")
                await asyncio.sleep(2)
        try:
            await asyncio.to_thread(sbx.set_timeout, 60)    # on_timeout: pause
        except Exception as e:
            logger.error(f"Workspace sandbox {sid}: neither paused nor timed out ({e})")

    async def cleanup(self):
        for task in self.side_tasks:
            task.cancel()
        self.side_tasks = []
        if self.uploader is not None:
            # Before the kill: in-flight reads of a dead sandbox only fail.
            self.uploader.cancel()
            _uploaders.pop(self.sandbox_id, None)
            self.uploader = None
        for value in self.runtime_secrets:
            unregister_runtime_secret(value)
        self.runtime_secrets = []
        self._local_baseline = None
        if self._proxy_token:
            egress_proxy.unregister(self._proxy_token)
            self._proxy_token = None
        if self.mcp_relay_token:
            from features import mcp_relay
            mcp_relay.unregister(self.mcp_relay_token)
            self.mcp_relay_token = None
        # Docker: the mirrors were the container's tmpfs and go with it; only
        # the empty mount points it made in the host directory stay behind.
        local_ws = self.sbx.workspace if isinstance(self.sbx, docker_sandbox.DockerSandbox) else None
        if self.sbx:
            sid = self.sandbox_id
            try:
                unregister_sandbox(sid)
                sandbox_secrets.unregister_rotator(sid)
                if self.persistent and not isinstance(self.sbx, docker_sandbox.DockerSandbox):
                    await self._pause_persistent()
                else:
                    # kill() is a blocking e2b HTTP call — off the event loop.
                    await asyncio.to_thread(self.sbx.kill)
                    logger.info(f"🧹 Sandbox {sid} cleaned up")
            except Exception as e:
                logger.error(f"Cleanup failed: {e}")
            finally:
                self._stop_hold()
                self.sbx = None
                self.sandbox_id = None
                self.workspace_initialized = False
                self.cli_installed = False
        if local_ws:
            await asyncio.to_thread(docker_sandbox.remove_mountpoints, local_ws)
        if self._adhoc_workspace:
            await asyncio.to_thread(shutil.rmtree, self._adhoc_workspace, True)
            self._adhoc_workspace = None
