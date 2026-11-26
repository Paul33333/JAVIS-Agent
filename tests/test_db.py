"""Tests for db.py persistence rules: FK enforcement on every connection,
failed-turn rows and idempotent retries."""

import json

import aiosqlite
import pytest
import pytest_asyncio

from core import db as db_mod


@pytest_asyncio.fixture
async def tmp_db(tmp_path, monkeypatch):
    monkeypatch.setattr(db_mod, "DB_PATH", str(tmp_path / "conversations.db"))
    await db_mod.init_db()


async def _count_messages(conv_id=None):
    async with aiosqlite.connect(db_mod.DB_PATH) as db:
        if conv_id is None:
            cur = await db.execute("SELECT COUNT(*) FROM messages")
        else:
            cur = await db.execute("SELECT COUNT(*) FROM messages WHERE conversation_id = ?", (conv_id,))
        return (await cur.fetchone())[0]


class TestForeignKeys:
    @pytest.mark.asyncio
    async def test_delete_cascades_to_messages(self, tmp_db):
        # Regression: the FK pragma is per-connection and was only ever set
        # on init_db's connection, so deleting a conversation left its rows.
        conv = await db_mod.create_conversation()
        await db_mod.add_message(conv["id"], "user", "q")
        await db_mod.add_message(conv["id"], "assistant", "a")
        assert await _count_messages(conv["id"]) == 2
        assert await db_mod.delete_conversation(conv["id"])
        assert await _count_messages(conv["id"]) == 0

    @pytest.mark.asyncio
    async def test_init_db_cleans_up_existing_orphans(self, tmp_db):
        async with aiosqlite.connect(db_mod.DB_PATH) as raw:  # FKs off, like before
            await raw.execute(
                "INSERT INTO messages (conversation_id, role, content, created_at) "
                "VALUES ('gone', 'user', 'orphan', 'now')")
            await raw.commit()
        assert await _count_messages() == 1
        await db_mod.init_db()
        assert await _count_messages() == 0

    @pytest.mark.asyncio
    async def test_conversation_for_unknown_user_is_rejected(self, tmp_db):
        with pytest.raises(db_mod.UnknownUserError):
            await db_mod.create_conversation(user_id="no-such-user")
        user = await db_mod.create_user("alice", "hash")
        conv = await db_mod.create_conversation(user_id=user["id"])
        assert conv["user_id"] == user["id"]


class TestFailedTurnsAndRetry:
    @pytest.mark.asyncio
    async def test_error_column_round_trips(self, tmp_db):
        conv = await db_mod.create_conversation()
        await db_mod.add_message(conv["id"], "assistant", "partial", error="boom")
        msgs = await db_mod.get_messages(conv["id"])
        assert msgs[-1]["error"] == "boom"

    @pytest.mark.asyncio
    async def test_retry_replaces_the_failed_row_and_keeps_the_question(self, tmp_db):
        cid = (await db_mod.create_conversation())["id"]
        await db_mod.add_message(cid, "user", "q1")
        await db_mod.add_message(cid, "assistant", "a1")
        await db_mod.add_message(cid, "user", "q2")
        await db_mod.add_message(cid, "assistant", "narration", error="Error: 500")

        assert await db_mod.prepare_retry(cid, "q2") is False  # q2 already there
        msgs = await db_mod.get_messages(cid)
        assert [(m["role"], m["content"]) for m in msgs] == [
            ("user", "q1"), ("assistant", "a1"), ("user", "q2")]

    @pytest.mark.asyncio
    async def test_retry_inserts_a_question_that_never_reached_the_db(self, tmp_db):
        # Upload failure / 409 / network error: the failed attempt never
        # persisted its user row — trusting `retry: true` lost it for good.
        cid = (await db_mod.create_conversation())["id"]
        await db_mod.add_message(cid, "user", "q1")
        await db_mod.add_message(cid, "assistant", "a1")
        assert await db_mod.prepare_retry(cid, "q2") is True

    @pytest.mark.asyncio
    async def test_retry_never_deletes_successful_answers(self, tmp_db):
        cid = (await db_mod.create_conversation())["id"]
        await db_mod.add_message(cid, "user", "q1")
        await db_mod.add_message(cid, "assistant", "a1")
        assert await db_mod.prepare_retry(cid, "q1") is True
        assert len(await db_mod.get_messages(cid)) == 2


class TestAllReferencedSnapshotKeys:
    @pytest.mark.asyncio
    async def test_union_of_both_columns(self, tmp_db):
        c1 = (await db_mod.create_conversation())["id"]
        c2 = (await db_mod.create_conversation())["id"]
        await db_mod.update_conversation_snapshot(c1, '["snapshots/c1/2.zip", "snapshots/c1/1.zip"]', "{}")
        await db_mod.update_conversation_desktop_snapshot(c2, '["desktop-snapshots/c2/9.zip"]')
        keys = await db_mod.all_referenced_snapshot_keys()
        assert keys == {
            "snapshots/c1/2.zip", "snapshots/c1/1.zip", "desktop-snapshots/c2/9.zip",
        }

    @pytest.mark.asyncio
    async def test_empty_and_malformed_columns(self, tmp_db):
        cid = (await db_mod.create_conversation())["id"]
        assert await db_mod.all_referenced_snapshot_keys() == set()
        async with db_mod._connect() as db:
            await db.execute(
                "UPDATE conversations SET snapshot_keys = 'not-json' WHERE id = ?", (cid,))
        assert await db_mod.all_referenced_snapshot_keys() == set()


class TestCompactionLog:
    """The durable record of what the agent's context was compressed into.
    It lives beside the messages, not inside them, and outlives the turn."""

    @pytest.mark.asyncio
    async def test_note_round_trips_and_is_scoped_to_its_conversation(self, tmp_db):
        cid = (await db_mod.create_conversation())["id"]
        cid2 = (await db_mod.create_conversation())["id"]
        note = "[上下文压缩] 本轮对话太长…\n### 环境实时状态\nTODO.md: - [ ] x"
        row_id = await db_mod.add_compaction(
            cid, "summary", rounds=6, before_tokens=120_000, after_tokens=40_000,
            note=note, meta={"tail_rounds": 2, "model": "some-model"})
        assert isinstance(row_id, int)

        row = await db_mod.get_compaction(cid, row_id)
        assert row["note"] == note and row["mode"] == "summary"
        assert row["before_tokens"] == 120_000 and row["after_tokens"] == 40_000
        assert row["error"] is None and json.loads(row["meta"])["tail_rounds"] == 2
        # Scoped: another conversation cannot read it even with the right id.
        assert await db_mod.get_compaction(cid2, row_id) is None
        assert await db_mod.get_compaction(cid, row_id + 999) is None

    @pytest.mark.asyncio
    async def test_history_is_metadata_only_and_newest_first(self, tmp_db):
        cid = (await db_mod.create_conversation())["id"]
        first = await db_mod.add_compaction(cid, "trim", 3, 50_000, 20_000,
                                            error="TimeoutError: gateway slow")
        second = await db_mod.add_compaction(cid, "summary", 5, 90_000, 30_000,
                                             note="笔记")
        listed = await db_mod.list_compactions(cid)
        assert [row["id"] for row in listed] == [second, first]
        assert "note" not in listed[0]                    # bodies stay out
        assert listed[0]["note_chars"] == len("笔记")
        assert listed[1]["note_chars"] == 0
        assert listed[1]["error"] == "TimeoutError: gateway slow"

    @pytest.mark.asyncio
    async def test_deleting_the_conversation_takes_its_compactions(self, tmp_db):
        cid = (await db_mod.create_conversation())["id"]
        await db_mod.add_compaction(cid, "summary", 2, 10, 5, note="x")
        assert await db_mod.delete_conversation(cid)
        assert await db_mod.list_compactions(cid) == []

    @pytest.mark.asyncio
    async def test_orphan_purge_keeps_ownerless_rows(self, tmp_db):
        # A run without a conversation_id still logs its compactions; those
        # belong to nobody BY DESIGN and must survive the startup cleanup,
        # while rows left behind by a deleted conversation must not.
        async with aiosqlite.connect(db_mod.DB_PATH) as raw:  # FKs off
            await raw.execute(
                "INSERT INTO context_compactions (conversation_id, created_at, mode, note) "
                "VALUES ('gone', 'now', 'summary', 'orphan')")
            await raw.execute(
                "INSERT INTO context_compactions (conversation_id, created_at, mode, note) "
                "VALUES (NULL, 'now', 'summary', 'ownerless')")
            await raw.commit()
        await db_mod.init_db()
        async with aiosqlite.connect(db_mod.DB_PATH) as raw:
            cur = await raw.execute("SELECT conversation_id, note FROM context_compactions")
            rows = await cur.fetchall()
        assert rows == [(None, "ownerless")]
