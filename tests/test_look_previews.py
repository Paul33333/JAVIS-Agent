"""dra-look previews: the image the model saw is also shown to the user.

The model gets it as base64 in its tool message (host-only); the user used to
see just `[image attached: …]`. The exact JPEG goes to the PRIVATE bucket and
its /look-image URL rides the tool_resp event — never the model's message —
and only the conversation's owner can fetch it."""
import base64
import json
import os
import stat
from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest_asyncio
from fastapi import HTTPException

from agent.agent_loop import AgentLoop
from core import db as db_mod
from routers import conversations, files
from sandbox import preview_store, sandbox_manager as sm
from tests.test_private_uploads import _Bucket, _iter

JPEG = b"\xff\xd8\xff\xe0fake-jpeg-bytes"
HISTORY = [{"role": "system", "content": "s"}]


def _part(raw=JPEG):
    return {"type": "image_url",
            "image_url": {"url": "data:image/jpeg;base64," + base64.b64encode(raw).decode()}}


@pytest.fixture
def bucket(monkeypatch):
    b = _Bucket()
    monkeypatch.setattr(sm, "_snapshot_bucket", lambda: b)
    monkeypatch.setattr(sm, "_cloud_enabled", lambda: True)
    monkeypatch.setattr(sm.oss2, "ObjectIterator", _iter)
    return b


@pytest_asyncio.fixture
async def tmp_db(tmp_path, monkeypatch):
    monkeypatch.setattr(db_mod, "DB_PATH", str(tmp_path / "conversations.db"))
    await db_mod.init_db()


def _loop(monkeypatch, conversation_id="c1", streaming=True):
    from agent import agent_loop as al

    async def fake_bash(sbx, cmd, timeout=600, envs=None, **kw):
        return {"exit_code": 0, "stdout": "[image attached: /home/user/a.png]",
                "stderr": '__DRA_LOOK__ {"path": "/home/user/a.png"}'}

    monkeypatch.setattr(al, "dispatch_bash", fake_bash)
    monkeypatch.setattr(al, "attach_image", AsyncMock(return_value=(_part(), None)))
    loop = AgentLoop("q", HISTORY, conversation_id=conversation_id)
    loop.ctx = MagicMock()
    loop.ctx.ensure_sandbox = AsyncMock()
    loop.ctx.sandbox_envs = {}
    loop._look_previews_enabled = streaming
    return loop


class TestStore:
    @pytest.mark.asyncio
    async def test_exact_image_stored_privately_and_kept_out_of_the_model_message(self, bucket, monkeypatch):
        loop = _loop(monkeypatch)
        resp = await loop.execute_tool("dra-look a.png")
        urls = loop._take_look_previews()
        assert len(urls) == 1 and urls[0].startswith("/api/look-image/c1/")
        name = urls[0].rsplit("/", 1)[1]
        assert sm.look_image_name_ok(name)
        assert bucket.objects[f"look-images/c1/{name}"] == ["private", JPEG]
        assert loop._take_look_previews() == []          # taken once
        content = loop._tool_message_content(resp)
        assert "look-image" not in json.dumps(content)   # the model never sees it

    @pytest.mark.asyncio
    async def test_non_streaming_or_conversationless_runs_store_nothing(self, bucket, monkeypatch):
        for loop in (_loop(monkeypatch, streaming=False), _loop(monkeypatch, conversation_id=None)):
            await loop.execute_tool("dra-look a.png")
            assert loop._take_look_previews() == []
        assert bucket.objects == {}

    @pytest.mark.asyncio
    async def test_store_failure_loses_only_the_preview(self, bucket, monkeypatch):
        monkeypatch.setattr(sm, "_snapshot_bucket", lambda: (_ for _ in ()).throw(OSError("oss down")))
        loop = _loop(monkeypatch)
        resp = json.loads(await loop.execute_tool("dra-look a.png"))
        assert resp["exit_code"] == 0
        assert len(loop._pending_attach_images) == 1      # the model still sees it
        assert loop._take_look_previews() == []


class TestEndpoint:
    @pytest.mark.asyncio
    async def test_owner_only(self, bucket, tmp_db, monkeypatch):
        alice = await db_mod.create_user("alice", "x")
        bob = await db_mod.create_user("bob", "x")
        cid = (await db_mod.create_conversation(user_id=alice["id"]))["id"]
        name = sm.new_look_image_name()
        bucket.objects[sm.look_image_key(cid, name)] = ["private", JPEG]
        resp = await files.look_image(cid, name, (alice["id"], "alice"))
        assert resp.body == JPEG and "private" in resp.headers["cache-control"]
        for conv_id, nm, who in ((cid, name, bob["id"]),                # someone else's
                                 (cid, "../x.jpg", alice["id"]),        # not a preview name
                                 (cid, sm.new_look_image_name(), alice["id"]),  # missing
                                 ("nope", name, alice["id"])):          # no such conversation
            with pytest.raises(HTTPException) as ei:
                await files.look_image(conv_id, nm, (who, who))
            assert ei.value.status_code == 404


class TestGc:
    @pytest.mark.asyncio
    async def test_purge_deletes_the_conversations_previews(self, bucket, tmp_db, monkeypatch):
        u = await db_mod.create_user("a", "x")
        cid = (await db_mod.create_conversation(user_id=u["id"]))["id"]
        bucket.objects.update({
            f"look-images/{cid}/{sm.new_look_image_name()}": ["private", JPEG],
            f"look-images/other/{sm.new_look_image_name()}": ["private", JPEG],
        })
        await conversations._purge_conversation(await db_mod.get_conversation(cid))
        assert [k.split("/")[1] for k in bucket.objects] == ["other"]

    @pytest.mark.asyncio
    async def test_audit_reprivatizes_previews(self, bucket, monkeypatch):
        bucket.objects["look-images/c1/x.jpg"] = ["default", JPEG]
        deleted = await sm.audit_snapshot_storage(
            {"referenced": set(), "conversations": set(), "pending": set()})
        assert deleted == [] and bucket.objects["look-images/c1/x.jpg"][0] == "private"


@pytest.fixture
def local(tmp_path, monkeypatch):
    """No OSS (Javis): previews are files on this host."""
    d = tmp_path / "previews"
    monkeypatch.setattr(preview_store.config, "preview_dir", str(d))
    monkeypatch.setattr(sm, "_cloud_enabled", lambda: False)
    monkeypatch.setattr(sm, "_snapshot_bucket", lambda: pytest.fail("no bucket without OSS"))
    return d


class TestLocalStore:
    """javis.md §P3.34: without OSS the previews used to be dropped silently."""

    @pytest.mark.asyncio
    async def test_look_is_stored_served_to_the_owner_and_gone_with_the_conversation(
            self, local, tmp_db, monkeypatch):
        alice = await db_mod.create_user("alice", "x")
        bob = await db_mod.create_user("bob", "x")
        cid = (await db_mod.create_conversation(user_id=alice["id"]))["id"]
        loop = _loop(monkeypatch, conversation_id=cid)
        resp = await loop.execute_tool("dra-look a.png")
        (url,) = loop._take_look_previews()
        assert "look-image" not in json.dumps(loop._tool_message_content(resp))
        name = url.rsplit("/", 1)[1]
        path = local / "look-images" / cid / name
        assert path.read_bytes() == JPEG
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert stat.S_IMODE(local.stat().st_mode) == 0o700
        assert os.listdir(path.parent) == [name]          # no temp file left
        assert (await files.look_image(cid, name, (alice["id"], "alice"))).body == JPEG
        for who, nm in ((bob["id"], name), (alice["id"], sm.new_look_image_name())):
            with pytest.raises(HTTPException) as ei:
                await files.look_image(cid, nm, (who, who))
            assert ei.value.status_code == 404

        # A delete takes its previews and thumbnails, and nobody else's.
        own, kept = "ab12cd34_pic.png", "ffff0000_keep.png"
        other = sm.look_image_key("other", sm.new_look_image_name())
        for key in (sm.upload_thumb_key(alice["id"], own), sm.upload_thumb_key(alice["id"], kept), other):
            preview_store.put(key, b"x")
        await db_mod.add_message(cid, "user", "q", files_url=json.dumps(
            {"pic.png": sm.upload_thumb_url(own)}))
        await conversations._purge_conversation(await db_mod.get_conversation(cid))
        left = sorted(str(p.relative_to(local)) for p in local.rglob("*") if p.is_file())
        assert left == sorted([other, sm.upload_thumb_key(alice["id"], kept)])

    @pytest.mark.asyncio
    async def test_upload_returns_a_thumbnail_only_its_owner_can_fetch(self, local, tmp_path, monkeypatch):
        import io

        from fastapi import UploadFile
        from PIL import Image
        buf = io.BytesIO()
        Image.new("RGB", (40, 30), "red").save(buf, "PNG")
        monkeypatch.setattr(files.config, "upload_file_path", str(tmp_path) + os.sep)
        # Long enough that "<name>.jpg" is over the file system's 255 bytes.
        long_name = "图" * 80 + ".png"
        for fname in ("pic.png", long_name):
            up = UploadFile(file=io.BytesIO(buf.getvalue()), filename=fname)
            out = await files.upload_files([up], ("alice", "alice"))
            (stored,) = out["files"]
            assert out["urls"] == {stored: sm.upload_thumb_url(stored)}
            resp = await files.upload_thumb(stored, ("alice", "alice"))
            assert resp.body.startswith(b"\xff\xd8\xff")
            with pytest.raises(HTTPException) as ei:
                await files.upload_thumb(stored, ("bob", "bob"))
            assert ei.value.status_code == 404

    @pytest.mark.parametrize("key", [
        "look-images/../x.jpg", "look-images/c1/..", "look-images/c1/a/b.jpg", "look-images//x.jpg",
        "/etc/passwd", "uploads/c1/x", "look-images/c1/a\\b", "look-images/c1/a\0b"])
    def test_only_preview_keys_name_a_file(self, local, key):
        for call in (lambda: preview_store.put(key, b"x"), lambda: preview_store.get(key)):
            with pytest.raises(ValueError):
                call()
        assert not local.exists()

    @pytest.mark.asyncio
    async def test_disk_failure_loses_only_the_preview(self, local, monkeypatch):
        local.write_text("a file where the directory should be")
        loop = _loop(monkeypatch)
        assert json.loads(await loop.execute_tool("dra-look a.png"))["exit_code"] == 0
        assert len(loop._pending_attach_images) == 1
        assert loop._take_look_previews() == []

    def test_local_previews_stay_readable_once_a_bucket_is_configured(self, local, bucket, monkeypatch):
        key = sm.look_image_key("c1", sm.new_look_image_name())
        monkeypatch.setattr(sm, "_cloud_enabled", lambda: False)
        preview_store.put(key, JPEG)
        monkeypatch.setattr(sm, "_cloud_enabled", lambda: True)
        assert preview_store.get(key) == JPEG and bucket.objects == {}
