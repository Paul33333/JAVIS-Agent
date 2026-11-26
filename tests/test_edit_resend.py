"""Editing the last question and sending it again replaces that turn
(`replace_question` on /DeepResearchAgent): the old question and everything
after it go, the new question takes its place, the kept attachments are sent
again from the host disk, and a conversation that moved on is refused (412)."""

import json
import os

import pytest
import pytest_asyncio

from core import db as db_mod
from routers import research


@pytest_asyncio.fixture
async def env(tmp_path, monkeypatch):
    monkeypatch.setattr(db_mod, "DB_PATH", str(tmp_path / "conversations.db"))
    up = tmp_path / "uploads"
    up.mkdir()
    monkeypatch.setattr(research.config, "upload_file_path", str(up) + "/")
    await db_mod.init_db()
    user = await db_mod.create_user("alice", "hash")
    conv = await db_mod.create_conversation(user_id=user["id"])
    calls = []

    async def fake_non_stream_qa(question, history=None, file_name=None, **kw):
        calls.append({"question": question, "history": history, "file_name": file_name})
        return {"answer": f"answer to {question}", "files_url": {}, "pics_url": [], "ok": True}

    monkeypatch.setattr(research, "non_stream_qa", fake_non_stream_qa)
    return {"user": user, "conv": conv, "up": up, "calls": calls}


async def _ask(env, question, **kw):
    req = research.Question(user_question=question, conversation_id=env["conv"]["id"], stream=False, **kw)
    return await research.deep_research_agent(req, (env["user"]["id"], "alice"))


async def _rows(cid):
    return [(m["role"], m["content"]) for m in await db_mod.get_messages(cid)]


def _upload(env, name):
    path = os.path.join(env["up"], name)
    with open(path, "wb") as f:
        f.write(b"%PDF-1.4 not really")
    return name


class TestReplaceLastTurn:
    @pytest.mark.asyncio
    async def test_the_last_turn_is_replaced_not_appended(self, env):
        cid = env["conv"]["id"]
        await _ask(env, "q1")
        await _ask(env, "q2")
        await _ask(env, "q2 edited", replace_question="q2",
                   history=[{"role": "user", "content": "q1"}, {"role": "assistant", "content": "answer to q1"}])
        assert await _rows(cid) == [
            ("user", "q1"), ("assistant", "answer to q1"),
            ("user", "q2 edited"), ("assistant", "answer to q2 edited")]
        prompt = env["calls"][-1]["history"][0]["content"]
        assert "## Edited Question" in prompt
        assert "## Edited Question" not in env["calls"][1]["history"][0]["content"]

    @pytest.mark.asyncio
    async def test_a_conversation_that_moved_on_is_refused_untouched(self, env):
        cid = env["conv"]["id"]
        await _ask(env, "q1")
        await _ask(env, "q2")          # e.g. another tab sent q2 meanwhile
        with pytest.raises(research.HTTPException) as e:
            await _ask(env, "q1 edited", replace_question="q1")
        assert e.value.status_code == 412
        assert len(await _rows(cid)) == 4 and len(env["calls"]) == 2

    @pytest.mark.asyncio
    async def test_retry_after_a_replace_that_failed_runs_once(self, env):
        cid = env["conv"]["id"]
        await _ask(env, "q1")
        await db_mod.delete_turn(cid, (await db_mod.get_messages(cid))[0]["id"])
        # The replace landed, then its run failed:
        await db_mod.add_message(cid, "user", "q1 edited")
        await db_mod.add_message(cid, "assistant", "partial", error="boom")
        await _ask(env, "q1 edited", replace_question="q1", retry=True)
        assert await _rows(cid) == [("user", "q1 edited"), ("assistant", "answer to q1 edited")]

    @pytest.mark.asyncio
    async def test_the_same_text_again_regenerates(self, env):
        cid = env["conv"]["id"]
        await _ask(env, "q1")
        await _ask(env, "q1", replace_question="q1")
        assert await _rows(cid) == [("user", "q1"), ("assistant", "answer to q1")]

    @pytest.mark.asyncio
    async def test_kept_attachments_are_sent_again_dropped_ones_not(self, env):
        cid = env["conv"]["id"]
        a = _upload(env, "0123abcd_report.pdf")
        b = _upload(env, "4567cdef_notes.txt")
        await _ask(env, "read these", file_name=[a, b])
        await _ask(env, "only the report", replace_question="read these",
                   keep_files=["report.pdf", "missing.csv"])
        assert env["calls"][-1]["file_name"] == [a]
        user_row = (await db_mod.get_messages(cid))[0]
        assert json.loads(user_row["files_url"]) == {"report.pdf": ""}
        # The host-side names stay host-side: never in what the client reads.
        assert "uploads" not in user_row and "0123abcd" not in json.dumps(user_row)

    @pytest.mark.asyncio
    async def test_a_new_upload_of_the_same_name_wins(self, env):
        old = _upload(env, "0123abcd_report.pdf")
        new = _upload(env, "89ab0123_report.pdf")
        await _ask(env, "read it", file_name=[old])
        await _ask(env, "read the new one", replace_question="read it",
                   keep_files=["report.pdf"], file_name=[new])
        assert env["calls"][-1]["file_name"] == [new]

    @pytest.mark.asyncio
    async def test_keep_files_names_only_the_replaced_rows_uploads(self, env):
        # A client cannot pull another upload in by naming it.
        _upload(env, "deadbeef_secret.pdf")
        await _ask(env, "q1")
        await _ask(env, "q1 edited", replace_question="q1", keep_files=["secret.pdf"])
        assert env["calls"][-1]["file_name"] in (None, [])

    @pytest.mark.asyncio
    async def test_images_of_rows_before_the_uploads_column_come_back(self, env):
        cid = env["conv"]["id"]
        img = _upload(env, "0123abcd_pic.png")
        thumb = research.upload_thumb_url(img)
        await db_mod.add_message(cid, "user", "what is this", files_url=json.dumps({"pic.png": thumb}))
        await _ask(env, "what colour is this", replace_question="what is this", keep_files=["pic.png"])
        assert env["calls"][-1]["file_name"] == [img]
        assert json.loads((await db_mod.get_messages(cid))[0]["files_url"]) == {"pic.png": thumb}


class TestTitle:
    @pytest.mark.asyncio
    async def test_editing_the_first_question_retitles_an_untouched_title(self, env):
        cid = env["conv"]["id"]
        await _ask(env, "how tall is everest")
        await _ask(env, "how tall is k2", replace_question="how tall is everest")
        assert (await db_mod.get_conversation(cid))["title"] == db_mod.derive_title("how tall is k2")

    @pytest.mark.asyncio
    async def test_a_renamed_title_or_a_later_turn_keeps_it(self, env):
        cid = env["conv"]["id"]
        await _ask(env, "q1")
        await db_mod.update_conversation(cid, title="My research")
        await _ask(env, "q1 edited", replace_question="q1")
        assert (await db_mod.get_conversation(cid))["title"] == "My research"
        conv2 = await db_mod.create_conversation(user_id=env["user"]["id"])
        env2 = {**env, "conv": conv2}
        await _ask(env2, "first")
        await _ask(env2, "second")
        await _ask(env2, "second edited", replace_question="second")
        assert (await db_mod.get_conversation(conv2["id"]))["title"] == db_mod.derive_title("first")
