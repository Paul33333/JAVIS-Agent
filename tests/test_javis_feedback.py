"""Notice feedback (javis.md §P3.24): rating a notice, where it came from,
the history + stats endpoint, and how ratings and the rules file reach the
main line's turn context."""

import asyncio

import pytest
import pytest_asyncio
from fastapi import HTTPException

from agent.prompts import _javis_section, javis_turn_context
from core import db as db_mod, user_events
from core.config import config
from javis import javis, javis_db

# Imported here, not in a test: conftest reloads `config` for every test.
from routers import javis as api


@pytest_asyncio.fixture
async def tmp_db(tmp_path, monkeypatch):
    monkeypatch.setattr(db_mod, "DB_PATH", str(tmp_path / "conversations.db"))
    monkeypatch.setattr(user_events, "publish", lambda *a, **k: None)
    monkeypatch.setattr(config, "javis_native_notify", False)
    await db_mod.init_db()


async def _setup():
    o = (await db_mod.create_user("ada", "x"))["id"]
    conv = await javis.mainline(o)
    return o, conv["id"]


async def _turn(conv_id, error=None, source=None):
    """One main-line turn: its user row, then its answer."""
    await db_mod.add_message(conv_id, "user", "q", source=source)
    await asyncio.sleep(0.002)
    await db_mod.add_message(conv_id, "assistant", "a", error=error)


async def _feedback(conv_id):
    info = await javis.prompt_info(await db_mod.get_conversation(conv_id))
    return info["feedback"]


class TestRating:
    @pytest.mark.asyncio
    async def test_rate_clear_and_owner_only(self, tmp_db):
        o, cid = await _setup()
        guest = (await db_mod.create_user("guest", "x"))["id"]
        nid = await javis_db.add_notification(o, "比特币跌了 0.2%", cid, source="event")
        out = await api.javis_notification_feedback(
            nid, api.NoticeFeedback(feedback="unwanted", note="  <1% 的波动\n别报 "), current=(o, "ada"))
        n = out["notification"]
        assert n["feedback"] == "unwanted" and n["feedback_note"] == "<1% 的波动 别报" and n["feedback_at"]
        out = await api.javis_notification_feedback(nid, api.NoticeFeedback(feedback=None, note="x"), current=(o, "ada"))
        assert out["notification"]["feedback"] is None and out["notification"]["feedback_note"] is None
        with pytest.raises(HTTPException) as e:
            await api.javis_notification_feedback(nid, api.NoticeFeedback(feedback="meh"), current=(o, "ada"))
        assert e.value.status_code == 400
        with pytest.raises(HTTPException) as e:
            await api.javis_notification_feedback(nid, api.NoticeFeedback(feedback="useful"), current=(guest, "guest"))
        assert e.value.status_code == 404
        with pytest.raises(HTTPException) as e:
            await api.javis_notification_feedback(nid + 99, api.NoticeFeedback(feedback="useful"), current=(o, "ada"))
        assert e.value.status_code == 404

    @pytest.mark.asyncio
    async def test_note_is_capped(self, tmp_db, monkeypatch):
        o, cid = await _setup()
        nid = await javis_db.add_notification(o, "x", cid)
        monkeypatch.setattr(config, "javis_feedback_note_max_chars", 5)
        out = await api.javis_notification_feedback(
            nid, api.NoticeFeedback(feedback="useful", note="一二三四五六七"), current=(o, "ada"))
        assert out["notification"]["feedback_note"] == "一二三四五"

    @pytest.mark.asyncio
    async def test_source_is_judged_on_the_host(self, tmp_db, monkeypatch):
        o, cid = await _setup()
        await db_mod.add_message(cid, "user", "提醒我喝水")                       # typed
        await javis.tool_call(cid, {"tool": "notify", "text": "一"}, {})
        await db_mod.add_message(cid, "user", "[定时提醒 …]", source="event")
        await javis.tool_call(cid, {"tool": "notify", "text": "二"}, {})
        await javis.notify_owner(o, "任务等你扫码", "task-conv", source="task")
        rows = {r["text"]: r["source"] for r in await javis_db.list_notifications(o)}
        assert rows == {"一": "typed", "二": "event", "任务等你扫码": "task"}

    @pytest.mark.asyncio
    async def test_history_pages_and_stats(self, tmp_db):
        o, cid = await _setup()
        ids = [await javis_db.add_notification(o, f"n{i}", cid) for i in range(5)]
        await javis_db.set_notification_feedback(o, ids[0], "useful", None)
        await javis_db.set_notification_feedback(o, ids[1], "unwanted", "吵")
        await javis_db.mark_notifications_read(o)
        page = await api.javis_notifications(unread=False, limit=3, current=(o, "ada"))
        assert [n["text"] for n in page["notifications"]] == ["n4", "n3", "n2"] and page["has_more"]
        assert page["stats"] == {"sent": 5, "useful": 1, "unwanted": 1, "unrated": 3}
        more = await api.javis_notifications(unread=False, limit=3, before_id=ids[2], current=(o, "ada"))
        assert [n["text"] for n in more["notifications"]] == ["n1", "n0"] and not more["has_more"]
        assert "stats" not in more
        assert (await api.javis_notifications(unread=True, current=(o, "ada")))["notifications"] == []


class TestOneNotice:
    @pytest.mark.asyncio
    async def test_by_id_owner_only(self, tmp_db):
        o, cid = await _setup()
        guest = (await db_mod.create_user("guest", "x"))["id"]
        ids = [await javis_db.add_notification(o, f"n{i}", cid) for i in range(3)]
        assert (await api.javis_notification(ids[0], current=(o, "ada")))["notification"]["text"] == "n0"
        for nid, who in ((ids[0], (guest, "guest")), (ids[2] + 5, (o, "ada"))):
            with pytest.raises(HTTPException) as e:
                await api.javis_notification(nid, current=who)
            assert e.value.status_code == 404


class TestTurnContext:
    @pytest.mark.asyncio
    async def test_ratings_since_the_last_answered_turn(self, tmp_db):
        o, cid = await _setup()
        a = await javis_db.add_notification(o, "早上的比特币", cid, source="event")
        await javis_db.set_notification_feedback(o, a, "unwanted", "小波动别报")
        # No turn yet: every rating is new.
        assert [f["note"] for f in await _feedback(cid)] == ["小波动别报"]
        # A turn answered after it: Javis saw it then.
        await asyncio.sleep(0.002)
        await _turn(cid)
        assert await _feedback(cid) == []
        # A rating given while the next turn runs is carried to the one after.
        await db_mod.add_message(cid, "user", "q2")
        await asyncio.sleep(0.002)
        b = await javis_db.add_notification(o, "任务报告", cid)
        await javis_db.set_notification_feedback(o, b, "useful", None)
        await db_mod.add_message(cid, "assistant", "a2")
        fb = await _feedback(cid)
        assert [(f["text"], f["rating"]) for f in fb] == [("任务报告", "有用")]

    @pytest.mark.asyncio
    async def test_a_failed_turn_does_not_swallow_ratings(self, tmp_db):
        o, cid = await _setup()
        await _turn(cid)
        await asyncio.sleep(0.002)
        a = await javis_db.add_notification(o, "x", cid)
        await javis_db.set_notification_feedback(o, a, "useful", None)
        await asyncio.sleep(0.002)
        await _turn(cid, error="model 500")
        assert len(await _feedback(cid)) == 1

    @pytest.mark.asyncio
    async def test_capped_newest_first(self, tmp_db, monkeypatch):
        o, cid = await _setup()
        monkeypatch.setattr(config, "javis_feedback_max_lines", 2)
        for i in range(3):
            nid = await javis_db.add_notification(o, f"n{i}", cid)
            await javis_db.set_notification_feedback(o, nid, "useful", None)
        assert len(await _feedback(cid)) == 2

    @pytest.mark.asyncio
    async def test_rules_file_and_block(self, tmp_db, monkeypatch):
        from features import memory as memory_mod
        o, cid = await _setup()
        await memory_mod.write_by_user(o, None, javis.RULES_FILE, "- 天气只在要下雨时报")
        nid = await javis_db.add_notification(o, "明天多云", cid, source="event")
        await javis_db.set_notification_feedback(o, nid, "unwanted", "太琐碎")
        info = await javis.prompt_info(await db_mod.get_conversation(cid))
        ctx = javis_turn_context(info)
        assert "### Your rules for notices (javis-notice-rules.md)\n\n- 天气只在要下雨时报" in ctx
        assert "「明天多云」 → 不必打扰 · “太琐碎”" in ctx and "event turn" in ctx
        # The system prompt carries only the static guidance, not the data.
        sys_p = _javis_section(info)
        assert "rates your notices" in sys_p and "javis-notice-rules.md" in sys_p
        assert "asked for explicitly outranks your rules" in sys_p
        assert "太琐碎" not in sys_p and "要下雨" not in sys_p
        monkeypatch.setattr(config, "javis_notice_rules_max_chars", 5)
        info = await javis.prompt_info(await db_mod.get_conversation(cid))
        assert info["notice_rules"].startswith("- 天气只") and "truncated" in info["notice_rules"]

    @pytest.mark.asyncio
    async def test_nothing_to_say_means_no_block(self, tmp_db):
        o, cid = await _setup()
        ctx = javis_turn_context(await javis.prompt_info(await db_mod.get_conversation(cid)))
        assert "Feedback on your notices" not in ctx and "Your rules for notices" not in ctx
