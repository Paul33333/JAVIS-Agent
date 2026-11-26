"""User uploads live in the PRIVATE bucket: originals (prior_files fallback
restore, presigned per use and only for the conversation being restored) and
the chat-chip thumbnails (served to their owner only). Neither may ever land
on the public-read artifacts bucket again."""
import json
import os
from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest_asyncio
from fastapi import HTTPException

from agent.agent_loop import AgentLoop
from core import db as db_mod
from routers import conversations, files
from sandbox import sandbox_manager as sm


class _Acl:
    def __init__(self, acl):
        self.acl = acl


class _Obj:
    def __init__(self, key):
        self.key = key
        self.size = 1
        self.last_modified = 0


class _Body:
    def __init__(self, data):
        self._data = data

    def read(self):
        return self._data


class _Bucket:
    """In-memory OSS bucket: {key: [acl, bytes]}; keys in `stuck` ignore ACL sets."""

    def __init__(self, stuck=()):
        self.objects = {}
        self.stuck = set(stuck)
        self.deleted = []

    def put_object(self, key, data):
        self.objects[key] = ["default", bytes(data)]

    def put_object_from_file(self, key, path):
        with open(path, "rb") as fh:
            self.objects[key] = ["default", fh.read()]

    def put_object_acl(self, key, acl):
        if key not in self.stuck:
            self.objects[key][0] = acl

    def get_object_acl(self, key):
        return _Acl(self.objects[key][0])

    def get_object(self, key):
        return _Body(self.objects[key][1])

    def delete_object(self, key):
        self.deleted.append(key)
        self.objects.pop(key, None)


def _iter(bucket, prefix=""):
    for key in list(bucket.objects):
        if key.startswith(prefix):
            yield _Obj(key)


@pytest.fixture
def bucket(monkeypatch):
    b = _Bucket()
    monkeypatch.setattr(sm, "_snapshot_bucket", lambda: b)
    monkeypatch.setattr(sm, "_cloud_enabled", lambda: True)
    monkeypatch.setattr(sm.oss2, "ObjectIterator", _iter)
    monkeypatch.setattr(sm.config, "snapshot_bucket_name", "priv")
    monkeypatch.setattr(sm.config, "bucket_name", "pub")
    monkeypatch.setattr(sm.config, "oss_path", "http://oss-x.aliyuncs.com")
    return b


@pytest_asyncio.fixture
async def tmp_db(tmp_path, monkeypatch):
    monkeypatch.setattr(db_mod, "DB_PATH", str(tmp_path / "conversations.db"))
    await db_mod.init_db()


class TestKeysAndUrls:
    def test_url_round_trip_and_scope(self, bucket):
        key = sm.new_upload_key("c1", "a b.csv")
        assert key.startswith("uploads/c1/") and key.endswith("_a b.csv")
        url = sm.private_object_url(key)
        assert url.startswith("https://priv.oss-x.aliyuncs.com/uploads/c1/")
        assert sm.upload_object_key(url) == key
        assert sm.upload_key_allowed(key, "c1")
        assert not sm.upload_key_allowed(key, "c2")
        assert not sm.upload_key_allowed(key, None)

    def test_runs_without_conversation_get_an_unguessable_scope(self, bucket):
        a, b = sm.new_upload_key(None, "x.txt"), sm.new_upload_key(None, "x.txt")
        assert a.startswith("uploads/_direct/") and a.split("/")[2] != b.split("/")[2]
        assert sm.upload_key_allowed(a, None) and not sm.upload_key_allowed(a, "c1")

    def test_only_private_upload_urls_are_recognized(self, bucket):
        for url in ("https://pub.oss-x.aliyuncs.com/files/1_a.csv",      # public artifact
                    "https://priv.oss-x.aliyuncs.com/snapshots/c1/1.zip",  # a snapshot
                    "https://priv.oss-x.aliyuncs.com/uploads/c1/../c2/x",  # traversal
                    "https://evil.example.com/uploads/c1/x",
                    "javascript:alert(1)", None, 3):
            assert sm.upload_object_key(url) is None, url

    def test_thumb_url_round_trip(self):
        url = sm.upload_thumb_url("ab12cd34_图 1.png")
        assert url.startswith("/api/upload-thumb/") and " " not in url
        assert sm.upload_thumb_name(url) == "ab12cd34_图 1.png"
        assert sm.upload_thumb_name("https://pub.oss-x.aliyuncs.com/files/ui_thumb_x.jpg") is None


class TestPutPrivateObject:
    def test_private_and_verified(self, bucket):
        sm.put_private_object("uploads/c1/1_a.txt", data=b"hi")
        assert bucket.objects["uploads/c1/1_a.txt"] == ["private", b"hi"]

    def test_fail_closed_when_acl_does_not_stick(self, bucket):
        bucket.stuck.add("uploads/c1/1_a.txt")
        with pytest.raises(PermissionError):
            sm.put_private_object("uploads/c1/1_a.txt", data=b"hi")
        assert "uploads/c1/1_a.txt" not in bucket.objects


class TestPrepareStoresPrivately:
    @pytest.mark.asyncio
    async def test_original_goes_to_private_bucket(self, bucket, tmp_path, monkeypatch):
        (tmp_path / "aa11bb22_data.csv").write_text("a,b\n1,2\n")
        monkeypatch.setattr("agent.agent_loop.config.upload_file_path", str(tmp_path) + os.sep)
        monkeypatch.setattr("agent.agent_loop._cloud_enabled", lambda: True)
        loop = AgentLoop("q", [{"role": "system", "content": "s"}],
                         file_name=["aa11bb22_data.csv"], conversation_id="c1")
        loop.ctx.ensure_sandbox = AsyncMock(return_value=MagicMock())
        loop.ctx.initialize_workspace = AsyncMock()
        monkeypatch.setattr("agent.agent_loop._write_local_file_to_sandbox", lambda *a: None)
        await loop.prepare()
        url = loop.files_url["upload/data.csv"]
        key = sm.upload_object_key(url)
        assert key and key.startswith("uploads/c1/") and key.endswith("_data.csv")
        assert bucket.objects[key][0] == "private"


class TestRestorePresigns:
    @pytest.mark.asyncio
    async def test_own_keys_presigned_foreign_skipped_public_passed(self, bucket, monkeypatch):
        ctx = sm.SharedSandboxContext()
        ran = []
        sbx = MagicMock()
        sbx.commands.run = lambda cmd, timeout=None: (ran.append(cmd), MagicMock(exit_code=0))[1]
        ctx.ensure_sandbox = AsyncMock(return_value=sbx)
        monkeypatch.setattr(sm, "sign_snapshot_url", lambda key, method="GET", expires=0: f"https://signed/{key}")
        own = sm.private_object_url("uploads/c1/1_mine.csv")
        other = sm.private_object_url("uploads/c2/1_theirs.csv")
        await ctx.restore_prior_files({
            "upload/mine.csv": own,
            "upload/theirs.csv": other,
            "outputs/r.md": "https://pub.oss-x.aliyuncs.com/files/r.md",
        }, "c1")
        joined = "\n".join(ran)
        assert "https://signed/uploads/c1/1_mine.csv" in joined
        assert "theirs" not in joined                      # never fetched, not even unsigned
        assert "https://pub.oss-x.aliyuncs.com/files/r.md" in joined


class TestThumbnails:
    def test_stored_privately_and_served_to_owner_only(self, bucket, tmp_path, monkeypatch):
        import io

        from PIL import Image
        buf = io.BytesIO()
        Image.new("RGB", (40, 30), "red").save(buf, "PNG")
        monkeypatch.setattr(files.config, "upload_file_path", str(tmp_path) + os.sep)
        (tmp_path / "ab12cd34_pic.png").write_bytes(buf.getvalue())
        url = files._make_upload_thumb("ab12cd34_pic.png", "alice")
        assert url == "/api/upload-thumb/ab12cd34_pic.png"
        key = "upload-thumbs/alice/ab12cd34_pic.png.jpg"
        assert bucket.objects[key][0] == "private"
        assert not any(k.startswith("files/") for k in bucket.objects)

    @pytest.mark.asyncio
    async def test_endpoint_derives_owner_from_token(self, bucket, monkeypatch):
        bucket.objects["upload-thumbs/alice/ab12cd34_pic.png.jpg"] = ["private", b"JPEG"]
        resp = await files.upload_thumb("ab12cd34_pic.png", ("alice", "alice"))
        assert resp.body == b"JPEG" and "private" in resp.headers["cache-control"]
        for name, who in (("ab12cd34_pic.png", "bob"),        # someone else's
                          ("../alice/ab12cd34_pic.png", "bob"),  # traversal-shaped
                          ("missing.png", "alice")):
            with pytest.raises(HTTPException) as ei:
                await files.upload_thumb(name, (who, who))
            assert ei.value.status_code == 404


class TestConversationDeleteGc:
    @pytest.mark.asyncio
    async def test_purge_deletes_originals_and_thumbnails(self, bucket, tmp_db, monkeypatch):
        monkeypatch.setattr(conversations, "_cloud_enabled", lambda: True)
        u = await db_mod.create_user("a", "x")
        conv = await db_mod.create_conversation(user_id=u["id"])
        cid = conv["id"]
        await db_mod.add_message(cid, "user", "q", files_url=json.dumps({
            "pic.png": sm.upload_thumb_url("ab12cd34_pic.png"), "data.csv": ""}))
        bucket.objects.update({
            f"uploads/{cid}/1_data.csv": ["private", b"x"],
            f"uploads/{cid}/2_pic.png": ["private", b"x"],
            f"upload-thumbs/{u['id']}/ab12cd34_pic.png.jpg": ["private", b"x"],
            "uploads/other/1_keep.csv": ["private", b"x"],
            f"upload-thumbs/{u['id']}/ffff0000_keep.png.jpg": ["private", b"x"],
        })
        await conversations._purge_conversation(await db_mod.get_conversation(cid))
        assert set(bucket.objects) == {
            "uploads/other/1_keep.csv", f"upload-thumbs/{u['id']}/ffff0000_keep.png.jpg"}


class TestAudit:
    @pytest.mark.asyncio
    async def test_reprivatizes_upload_objects_and_never_deletes_them(self, bucket, monkeypatch):
        monkeypatch.setattr(sm, "_cloud_enabled", lambda: True)
        bucket.objects.update({
            "uploads/gone/1_a.csv": ["default", b"x"],
            "upload-thumbs/u/ab_x.png.jpg": ["default", b"x"],
        })
        deleted = await sm.audit_snapshot_storage(
            {"referenced": set(), "conversations": {"gone"}, "pending": set()})
        assert deleted == []
        assert bucket.objects["uploads/gone/1_a.csv"][0] == "private"
        assert bucket.objects["upload-thumbs/u/ab_x.png.jpg"][0] == "private"
