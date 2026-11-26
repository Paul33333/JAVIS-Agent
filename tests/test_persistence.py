"""Endpoint-level persistence rules: the assistant row is written before
`complete` is forwarded, failed turns are stored flagged, and the ownership
rule never grants a JWT user an owner-less conversation."""

import json

import pytest

from routers import research
from tests.app_entry import entry


@pytest.fixture
def app_mod():
    return entry()


def _complete(**kw):
    payload = {"type": "complete", "answer": "", "segments": [], "files_url": {},
               "pics_url": [], "search_count": 1, "processing_time": 1.0,
               "token_usage": {"total_tokens": 10}, "ok": True, "error": None}
    payload.update(kw)
    return "data: " + json.dumps(payload, ensure_ascii=False) + "\n\n"


async def _drain(agen):
    return [e async for e in agen]


class TestStreamPersistence:
    @pytest.mark.asyncio
    async def test_row_is_written_before_complete_is_forwarded(self, app_mod, monkeypatch):
        order = []

        async def fake_stream(**kw):
            yield _complete(answer="Final.")
            order.append("after-complete-yield")
            yield "data: [DONE]\n\n"

        async def fake_add(conv_id, role, content, **kw):
            order.append(("persist", content, kw.get("error")))

        monkeypatch.setattr(research, "stream_qa", fake_stream)
        monkeypatch.setattr(research, "add_message", fake_add)

        agen = app_mod._stream_with_persistence(user_question="q", history=[], conversation_id="c1")
        first = await agen.__anext__()
        assert '"type": "complete"' in first
        assert order == [("persist", "Final.", None)]  # already persisted when the client sees it
        await _drain(agen)

    @pytest.mark.asyncio
    async def test_failed_turn_is_persisted_flagged(self, app_mod, monkeypatch):
        rows = []

        async def fake_stream(**kw):
            yield _complete(answer="Intermediate narration.", ok=False, error="⚠️ Error: 500")
            yield "data: [DONE]\n\n"

        async def fake_add(conv_id, role, content, **kw):
            rows.append((content, kw.get("error")))

        monkeypatch.setattr(research, "stream_qa", fake_stream)
        monkeypatch.setattr(research, "add_message", fake_add)
        await _drain(app_mod._stream_with_persistence(user_question="q", history=[], conversation_id="c1"))
        assert rows == [("Intermediate narration.", "⚠️ Error: 500")]

    @pytest.mark.asyncio
    async def test_failure_before_complete_surfaces_and_persists(self, app_mod, monkeypatch):
        rows = []

        async def fake_stream(**kw):
            raise RuntimeError("sandbox creation failed")
            yield  # pragma: no cover

        async def fake_add(conv_id, role, content, **kw):
            rows.append(kw.get("error"))

        monkeypatch.setattr(research, "stream_qa", fake_stream)
        monkeypatch.setattr(research, "add_message", fake_add)
        events = await _drain(app_mod._stream_with_persistence(
            user_question="q", history=[], conversation_id="c1"))
        assert '"type": "error"' in events[0] and "sandbox creation failed" in events[0]
        assert events[-1] == "data: [DONE]\n\n"
        assert len(rows) == 1 and "sandbox creation failed" in rows[0]


class TestOwnership:
    def test_rules(self, app_mod):
        owns = app_mod._owns
        assert owns({"user_id": "u1"}, "u1")
        assert not owns({"user_id": "u1"}, "u2")
        # Owner-less rows (API-created / pre-auth) are NOT everyone's
        assert not owns({"user_id": None}, "u1")
        assert owns({"user_id": None}, "api")
        # …and the API key reaches those alone, never an account's.
        assert not owns({"user_id": "u1"}, "api")


class TestCompactionEndpoints:
    """The compaction note is served ONLY to the conversation's owner — it is
    the agent's working memory, i.e. everything it read and did."""

    @pytest.fixture
    def tmp_db(self, tmp_path, monkeypatch):
        from core import db as db_mod
        monkeypatch.setattr(db_mod, "DB_PATH", str(tmp_path / "endpoints.db"))
        return db_mod

    @pytest.mark.asyncio
    async def test_note_is_owner_scoped_and_missing_rows_404(self, app_mod, tmp_db):
        await tmp_db.init_db()
        user = await tmp_db.create_user("alice", "hash")
        conv = await tmp_db.create_conversation(user_id=user["id"])
        note = "[上下文压缩] 折叠 4 轮\n### 环境实时状态\n/home/user/outputs/report.md"
        cid = await tmp_db.add_compaction(conv["id"], "summary", 4, 90_000, 30_000,
                                          note=note, meta={"model": "some-model"})

        row = await app_mod.get_compaction_endpoint(conv["id"], cid, (user["id"], "alice"))
        assert row["note"] == note

        with pytest.raises(app_mod.HTTPException) as e:
            await app_mod.get_compaction_endpoint(conv["id"], cid, ("intruder", "bob"))
        assert e.value.status_code == 404          # not 403: don't leak existence

        with pytest.raises(app_mod.HTTPException) as e:
            await app_mod.get_compaction_endpoint(conv["id"], cid + 999, (user["id"], "alice"))
        assert e.value.status_code == 404

        listed = await app_mod.list_compactions_endpoint(conv["id"], (user["id"], "alice"))
        assert [c["id"] for c in listed["compactions"]] == [cid]
        assert listed["compactions"][0]["note_chars"] == len(note)
