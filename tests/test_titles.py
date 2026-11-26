"""Tests for sidebar title derivation.

Titling moved server-side: the frontend used to PATCH the title when the SSE
`complete` event arrived, so any turn whose completion never reached the browser
(refresh / closed tab / sleep) left the conversation showing "新对话" forever.
Covers: derive_title normalization, set_title_if_empty's never-overwrite rule,
and the init_db backfill of already-untitled rows.
"""

import pytest

from core import db as db_mod


@pytest.fixture
def tmp_db(tmp_path, monkeypatch):
    path = str(tmp_path / "conversations.db")
    monkeypatch.setattr(db_mod, "DB_PATH", path)
    return path


class TestDeriveTitle:
    def test_plain_text_unchanged(self):
        assert db_mod.derive_title("帮我查一下最新的btc价格信息") == "帮我查一下最新的btc价格信息"

    def test_collapses_newlines(self):
        assert db_mod.derive_title("面试官：KV Cache 是干什么的\n\n我：把算过的存下来") == \
            "面试官：KV Cache 是干什么的 我：把算过的存下来"

    def test_truncates_to_max_chars(self):
        title = db_mod.derive_title("x" * 200)
        assert len(title) == db_mod.TITLE_MAX_CHARS

    def test_truncation_happens_after_collapsing(self):
        title = db_mod.derive_title("a\n\n\n\nb")
        assert title == "a b"

    def test_blank_input(self):
        assert db_mod.derive_title("") == ""
        assert db_mod.derive_title("  \n\t ") == ""


class TestSetTitleIfEmpty:
    @pytest.mark.asyncio
    async def test_titles_untitled_conversation(self, tmp_db):
        await db_mod.init_db()
        conv = await db_mod.create_conversation(title="")
        assert await db_mod.set_title_if_empty(conv["id"], "帮我写一首诗\n\n五言的") is True
        assert (await db_mod.get_conversation(conv["id"]))["title"] == "帮我写一首诗 五言的"

    @pytest.mark.asyncio
    async def test_never_overwrites_existing_title(self, tmp_db):
        await db_mod.init_db()
        conv = await db_mod.create_conversation(title="我的名字")
        assert await db_mod.set_title_if_empty(conv["id"], "第一个问题") is False
        assert (await db_mod.get_conversation(conv["id"]))["title"] == "我的名字"

    @pytest.mark.asyncio
    async def test_blank_question_leaves_title_empty(self, tmp_db):
        await db_mod.init_db()
        conv = await db_mod.create_conversation(title="")
        assert await db_mod.set_title_if_empty(conv["id"], "   \n ") is False
        assert (await db_mod.get_conversation(conv["id"]))["title"] == ""

    @pytest.mark.asyncio
    async def test_unknown_conversation_is_noop(self, tmp_db):
        await db_mod.init_db()
        assert await db_mod.set_title_if_empty("nope00000000", "问题") is False

    @pytest.mark.asyncio
    async def test_idempotent_across_turns(self, tmp_db):
        await db_mod.init_db()
        conv = await db_mod.create_conversation(title="")
        await db_mod.set_title_if_empty(conv["id"], "第一轮的问题")
        await db_mod.set_title_if_empty(conv["id"], "第二轮完全不同的问题")
        assert (await db_mod.get_conversation(conv["id"]))["title"] == "第一轮的问题"

    @pytest.mark.asyncio
    async def test_does_not_touch_updated_at(self, tmp_db):
        await db_mod.init_db()
        conv = await db_mod.create_conversation(title="")
        await db_mod.set_title_if_empty(conv["id"], "问题")
        after = await db_mod.get_conversation(conv["id"])
        assert after["updated_at"] == conv["updated_at"]


class TestTitleBackfill:
    @pytest.mark.asyncio
    async def test_backfills_untitled_conversations_with_messages(self, tmp_db):
        await db_mod.init_db()
        conv = await db_mod.create_conversation(title="")
        await db_mod.add_message(conv["id"], "user", "请调研\n\n推理芯片四十二年")
        await db_mod.add_message(conv["id"], "assistant", "好的")

        await db_mod.init_db()  # simulates the next server start
        assert (await db_mod.get_conversation(conv["id"]))["title"] == "请调研 推理芯片四十二年"

    @pytest.mark.asyncio
    async def test_backfill_uses_first_user_message_not_assistant(self, tmp_db):
        await db_mod.init_db()
        conv = await db_mod.create_conversation(title="")
        await db_mod.add_message(conv["id"], "assistant", "先行出现的助手回复")
        await db_mod.add_message(conv["id"], "user", "真正的提问")

        await db_mod.init_db()
        assert (await db_mod.get_conversation(conv["id"]))["title"] == "真正的提问"

    @pytest.mark.asyncio
    async def test_empty_conversations_stay_untitled(self, tmp_db):
        await db_mod.init_db()
        conv = await db_mod.create_conversation(title="")
        await db_mod.init_db()
        assert (await db_mod.get_conversation(conv["id"]))["title"] == ""

    @pytest.mark.asyncio
    async def test_backfill_keeps_existing_title(self, tmp_db):
        await db_mod.init_db()
        conv = await db_mod.create_conversation(title="已命名")
        await db_mod.add_message(conv["id"], "user", "问题内容")
        await db_mod.init_db()
        assert (await db_mod.get_conversation(conv["id"]))["title"] == "已命名"

    @pytest.mark.asyncio
    async def test_user_message_without_text_stays_untitled(self, tmp_db):
        await db_mod.init_db()
        conv = await db_mod.create_conversation(title="")
        await db_mod.add_message(conv["id"], "user", "")
        await db_mod.init_db()
        assert (await db_mod.get_conversation(conv["id"]))["title"] == ""
