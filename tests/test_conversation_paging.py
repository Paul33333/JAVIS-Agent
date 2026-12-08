"""A page holds part of a conversation (frontend.md "Loading a conversation"):
its last turns, earlier ones on request, a settled turn's process only once
opened; the history of a turn is rebuilt on the server; stored segments drop
their duplicate fields."""

import json

import pytest
import pytest_asyncio
from fastapi import HTTPException

from core import db as db_mod, segments as segments_mod
from routers import conversations, research


@pytest_asyncio.fixture
async def tmp_db(tmp_path, monkeypatch):
    monkeypatch.setattr(db_mod, "DB_PATH", str(tmp_path / "conversations.db"))
    await db_mod.init_db()


def _process(answer: str, search: bool = False) -> list:
    """A settled turn: thinking, a command and its output, then the answer."""
    cmd = 'dra-search "x"' if search else "ls -la"
    out = json.dumps({"exit_code": 0, "stdout": '[{"url": "https://a.example.com", "title": "A"}]' if search
                      else "file listing " * 50})
    return [
        {"type": "think", "content": "long thinking " * 50, "startTime": 1},
        {"type": "tool_call", "content": cmd, "command": cmd, "toolIndex": 1, "startTime": 2},
        {"type": "tool_resp", "content": out, "responseText": out, "toolIndex": 1, "exitCode": 0, "startTime": 3},
        {"type": "answer", "content": answer, "startTime": 4},
    ]


async def _conv(n_turns: int, user="u1", search=False):
    if not await db_mod.get_user_by_id(user):
        async with db_mod._connect() as db:
            await db.execute("INSERT INTO users (id, username, password_hash, created_at) VALUES (?, ?, 'x', 'now')",
                             (user, user))
            await db.commit()
    conv = await db_mod.create_conversation(title="t", user_id=user)
    ids = []
    for i in range(n_turns):
        q = await db_mod.add_message(conv["id"], "user", f"q{i}")
        a = await db_mod.add_message(conv["id"], "assistant", f"a{i}",
                                     segments=json.dumps(_process(f"a{i}", search)),
                                     files_url=json.dumps({f"outputs/r{i}.md": f"https://b.example.com/r{i}"}))
        ids.append((q["id"], a["id"]))
    return conv["id"], ids


async def _get(conv_id, **kw):
    return await conversations.get_conversation_endpoint(conv_id, current=("u1", "n"), **kw)


class TestPages:
    @pytest.mark.asyncio
    async def test_last_turns_with_the_earlier_questions_and_every_file(self, tmp_db):
        conv, ids = await _conv(5)
        out = await _get(conv, turns=2)
        assert [m["content"] for m in out["messages"]] == ["q3", "a3", "q4", "a4"]
        assert [o["content"] for o in out["older"]] == ["q0", "q1", "q2"]
        assert [o["id"] for o in out["older"]] == [q for q, _ in ids[:3]]
        # The files of the turns not loaded too: answers link file names with them.
        assert set(out["files"]) == {f"outputs/r{i}.md" for i in range(5)}

    @pytest.mark.asyncio
    async def test_a_step_back_and_the_start(self, tmp_db):
        conv, ids = await _conv(5)
        out = await _get(conv, turns=2, before=ids[3][0])
        assert [m["content"] for m in out["messages"]] == ["q1", "a1", "q2", "a2"]
        assert [o["content"] for o in out["older"]] == ["q0"]
        assert "files" not in out
        out = await _get(conv, turns=10, before=ids[1][0])
        assert [m["content"] for m in out["messages"]] == ["q0", "a0"] and out["older"] == []

    @pytest.mark.asyncio
    async def test_after_and_a_vanished_anchor(self, tmp_db):
        conv, ids = await _conv(3)
        out = await _get(conv, after=ids[1][1])
        assert [m["content"] for m in out["messages"]] == ["q2", "a2"]
        assert "anchor_missing" not in out
        await db_mod.delete_turn(conv, ids[2][0])
        out = await _get(conv, after=ids[2][1])
        assert out["messages"] == [] and out["anchor_missing"] is True

    @pytest.mark.asyncio
    async def test_without_parameters_the_whole_conversation_as_before(self, tmp_db):
        conv, _ = await _conv(3)
        out = await _get(conv)
        assert len(out["messages"]) == 6 and "older" not in out
        assert "process" not in out["messages"][1]

    @pytest.mark.asyncio
    async def test_older_questions_leave_out_an_event_messages_folded_parts(self, tmp_db):
        conv, _ = await _conv(0)
        event = "[任务完成 · 「X」· 11-20 15:45]\n结果：好\n<task_report>\n" + "长报告\n" * 500 + "</task_report>"
        await db_mod.add_message(conv, "user", event, source="event")
        await db_mod.add_message(conv, "assistant", "ok")
        await db_mod.add_message(conv, "user", "next")
        out = await _get(conv, turns=1)
        older = out["older"][0]["content"]
        assert older == "[任务完成 · 「X」· 11-20 15:45]\n结果：好\n<task_report>\n</task_report>"


    def test_an_event_message_keeps_every_block_head(self):
        body = "\n".join(f"步骤 {i}" for i in range(40))
        event = f"[定时任务「A」· 11-24 13:15]\n{body}\n\n[定时提醒 · 11-24 13:16]\n喝水"
        cut = conversations._outline_text(event, "event")
        assert cut.startswith("[定时任务「A」· 11-24 13:15]\n步骤 0\n")
        assert "步骤 39" not in cut and cut.endswith("\n\n[定时提醒 · 11-24 13:16]\n喝水")
        # A typed question: the outline shows one line of it.
        assert len(conversations._outline_text("问" * 5000, None)) == conversations.OUTLINE_TEXT_CHARS


class TestLightProcess:
    @pytest.mark.asyncio
    async def test_folded_steps_keep_their_shape_not_their_text(self, tmp_db):
        conv, ids = await _conv(1)
        out = await _get(conv, turns=1, light=True)
        reply = out["messages"][1]
        assert reply["process"] == "partial"
        think, call, resp, answer = json.loads(reply["segments"])
        assert think == {"type": "think", "content": "", "startTime": 1}
        assert call["command"] == "ls -la" and "content" not in call
        assert resp["content"] == "" and "responseText" not in resp and resp["exitCode"] == 0
        assert answer["content"] == "a0"
        # The whole process, when the reader opens it.
        full = await conversations.get_message_segments_endpoint(conv, ids[0][1], current=("u1", "n"))
        assert json.loads(full["segments"])[0]["content"].startswith("long thinking")

    def test_a_created_file_is_shown_by_its_header(self):
        cmd = "edit_file create outputs/a.md\n# A\n" + "正文\n" * 1000
        segs = [{"type": "tool_call", "command": cmd, "toolIndex": 1}, {"type": "answer", "content": "done"}]
        assert conversations._light_segments(segs)[0]["command"] == "edit_file create outputs/a.md"
        bash = "cat > a.md <<'EOF'\nx\nEOF"   # a shell command stays whole
        segs[0]["command"] = bash
        assert conversations._light_segments(segs)[0]["command"] == bash

    @pytest.mark.asyncio
    async def test_search_output_stays_for_the_sources_bar(self, tmp_db):
        conv, _ = await _conv(1, search=True)
        reply = (await _get(conv, turns=1, light=True))["messages"][1]
        resp = json.loads(reply["segments"])[2]
        assert "https://a.example.com" in resp["content"]

    def test_a_turn_without_an_answer_shows_flat_and_keeps_everything(self):
        segs = _process("")[:3]
        assert conversations._light_segments(segs) is None
        assert conversations._light_segments([{"type": "answer", "content": "only"}]) is None

    def test_what_follows_the_answer_stays_whole(self):
        segs = _process("a") + [{"type": "think", "content": "after"}]
        light = conversations._light_segments(segs)
        assert light[-1] == {"type": "think", "content": "after"} and light[0]["content"] == ""

    @pytest.mark.asyncio
    async def test_another_owners_process_is_not_found(self, tmp_db):
        conv, ids = await _conv(1, user="u2")
        with pytest.raises(HTTPException) as e:
            await conversations.get_message_segments_endpoint(conv, ids[0][1], current=("u1", "n"))
        assert e.value.status_code == 404
        mine, _ = await _conv(1)
        with pytest.raises(HTTPException) as e:   # a message of another conversation
            await conversations.get_message_segments_endpoint(mine, ids[0][1], current=("u1", "n"))
        assert e.value.status_code == 404


class TestServerHistory:
    @pytest.mark.asyncio
    async def test_the_whole_history_from_the_database(self, tmp_db):
        conv, _ = await _conv(2)
        await db_mod.add_message(conv, "user", "q2")
        await db_mod.add_message(conv, "assistant", "half", error="boom")
        q = research.Question(user_question="q3", server_history=True)
        history, files = await research._history_from_db(conv, q, None)
        assert [h["content"] for h in history] == ["q0", "a0", "q1", "a1", "q2"]
        assert set(files) == {"outputs/r0.md", "outputs/r1.md"}

    @pytest.mark.asyncio
    async def test_a_retry_leaves_out_its_own_stored_question(self, tmp_db):
        conv, _ = await _conv(1)
        await db_mod.add_message(conv, "user", "again")
        await db_mod.add_message(conv, "assistant", "", error="boom")
        q = research.Question(user_question="again", retry=True, server_history=True)
        history, _ = await research._history_from_db(conv, q, None)
        assert [h["content"] for h in history] == ["q0", "a0"]
        # A retry whose question never reached the database: everything stays.
        q = research.Question(user_question="never stored", retry=True, server_history=True)
        history, _ = await research._history_from_db(conv, q, None)
        assert [h["content"] for h in history] == ["q0", "a0", "again"]

    @pytest.mark.asyncio
    async def test_an_edited_last_turn_is_left_out(self, tmp_db):
        conv, ids = await _conv(2)
        q = research.Question(user_question="q1 edited", replace_question="q1", server_history=True)
        target = await db_mod.find_replace_target(conv, "q1", "q1 edited")
        history, _ = await research._history_from_db(conv, q, target)
        assert [h["content"] for h in history] == ["q0", "a0"]


class TestStoredSegments:
    def test_compact_drops_only_identical_copies(self):
        segs = [
            {"type": "tool_call", "content": "ls", "command": "ls"},
            {"type": "tool_call", "content": "x", "command": "y"},
            {"type": "tool_resp", "content": "out", "responseText": "out"},
            {"type": "tool_resp", "content": "", "responseText": "real"},
            {"type": "answer", "content": "中文"},
        ]
        out = segments_mod.compact(segs)
        assert out[0] == {"type": "tool_call", "command": "ls"}
        assert out[1] == segs[1] and out[3] == segs[3]
        assert out[2] == {"type": "tool_resp", "content": "out"}
        assert "中文" in segments_mod.dumps(segs)

    @pytest.mark.asyncio
    async def test_old_rows_are_rewritten_once(self, tmp_path, monkeypatch):
        monkeypatch.setattr(db_mod, "DB_PATH", str(tmp_path / "conversations.db"))
        await db_mod.init_db()
        conv, ids = await _conv(1)
        raw = json.dumps(_process("答"))   # an old row: duplicates, \\u escapes
        async with db_mod._connect() as db:
            await db.execute("UPDATE messages SET segments = ? WHERE id = ?", (raw, ids[0][1]))
            await db.execute("PRAGMA user_version = 0")
            await db.commit()
        await db_mod.init_db()
        stored = await db_mod.get_message_segments(conv, ids[0][1])
        assert stored == segments_mod.dumps(json.loads(raw)) and "答" in stored
        assert json.loads(stored)[1].get("content") is None
        # Done once: a later row written the old way stays as it is.
        async with db_mod._connect() as db:
            await db.execute("UPDATE messages SET segments = ? WHERE id = ?", (raw, ids[0][1]))
            await db.commit()
        await db_mod.init_db()
        assert await db_mod.get_message_segments(conv, ids[0][1]) == raw
