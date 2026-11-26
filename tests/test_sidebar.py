"""Sidebar features: content search, unread results, activity-only updated_at,
owned + revocable share links, Markdown export, archive and batch actions,
the startup sweep of abandoned empty conversations."""

import json
import os
import secrets

import pytest
import pytest_asyncio
from fastapi import HTTPException

from core import db as db_mod
from routers import conversations, shares
from tests.app_entry import entry as _main


@pytest_asyncio.fixture
async def tmp_db(tmp_path, monkeypatch):
    monkeypatch.setattr(db_mod, "DB_PATH", str(tmp_path / "conversations.db"))
    await db_mod.init_db()


async def _user(name):
    u = await db_mod.create_user(name, "x")
    return u["id"]


async def _conv(user_id, title="", turns=()):
    """A conversation with (question, answer[, error]) turns."""
    conv = await db_mod.create_conversation(title=title, user_id=user_id)
    for t in turns:
        q, a = t[0], t[1]
        err = t[2] if len(t) > 2 else None
        await db_mod.add_message(conv["id"], "user", q)
        await db_mod.add_message(conv["id"], "assistant", a, error=err,
                                 segments=json.dumps([{"type": "answer", "content": a}]),
                                 files_url=json.dumps({"outputs/r.md": "https://b.example.com/files/r.md"}))
    return conv["id"]


# ── updated_at: activity only ──────────────────────────────────────────────


class TestUpdatedAt:
    @pytest.mark.asyncio
    async def test_pin_and_rename_do_not_reorder(self, tmp_db):
        uid = await _user("a")
        old = await _conv(uid, "old")
        await _conv(uid, "new")
        before = (await db_mod.get_conversation(old))["updated_at"]
        await db_mod.update_conversation(old, pinned=True)
        await db_mod.update_conversation(old, title="renamed")
        await db_mod.update_conversation(old, pinned=False)
        assert (await db_mod.get_conversation(old))["updated_at"] == before
        # Unpinned again, it is back below the newer conversation.
        assert [c["title"] for c in await db_mod.list_conversations(uid)] == ["new", "renamed"]

    @pytest.mark.asyncio
    async def test_touch_marks_activity(self, tmp_db):
        uid = await _user("a")
        cid = await _conv(uid, "c")
        before = (await db_mod.get_conversation(cid))["updated_at"]
        await db_mod.touch_conversation(cid)
        assert (await db_mod.get_conversation(cid))["updated_at"] > before

    @pytest.mark.asyncio
    async def test_messages_index_used(self, tmp_db):
        async with db_mod._connect() as db:
            cur = await db.execute(
                "EXPLAIN QUERY PLAN SELECT * FROM messages WHERE conversation_id = 'x' ORDER BY id")
            plan = " ".join(str(r) for r in await cur.fetchall())
        assert "idx_messages_conversation" in plan


# ── Search ─────────────────────────────────────────────────────────────────


class TestSearch:
    @pytest.mark.asyncio
    async def test_matches_title_question_and_answer_not_segments(self, tmp_db):
        uid = await _user("a")
        t = await _conv(uid, "芯片出口管制", [("问题一", "回答一")])
        q = await _conv(uid, "x", [("帮我研究一下芯片供应链", "好的")])
        a = await _conv(uid, "y", [("问题", "结论：芯片产能在 2026 年增长")])
        conv = await db_mod.create_conversation(title="z", user_id=uid)
        await db_mod.add_message(conv["id"], "assistant", "无关",
                                 segments=json.dumps([{"type": "tool_resp", "content": "芯片"}]))
        res = await db_mod.search_conversations(uid, "芯片")
        ids = [r["conversation_id"] for r in res]
        assert set(ids) == {t, q, a}
        assert ids[0] == t and res[0]["title_hit"] and res[0]["hits"] == []
        by_id = {r["conversation_id"]: r for r in res}
        assert by_id[q]["hits"][0]["role"] == "user"
        assert by_id[a]["hits"][0]["role"] == "assistant"
        assert "芯片" in by_id[a]["hits"][0]["snippet"]

    @pytest.mark.asyncio
    async def test_scoped_to_owner_and_api_sees_owner_less_only(self, tmp_db):
        a, b = await _user("a"), await _user("b")
        await _conv(a, "alpha", [("secret 关键词", "ok")])
        assert await db_mod.search_conversations(b, "关键词") == []
        assert await db_mod.search_conversations(None, "关键词") == []
        assert await db_mod.list_conversations(None) == []
        orphan = (await db_mod.create_conversation(title="关键词"))["id"]
        assert [r["conversation_id"] for r in await db_mod.search_conversations(None, "关键词")] == [orphan]
        assert [c["id"] for c in await db_mod.list_conversations(None)] == [orphan]

    @pytest.mark.asyncio
    async def test_like_wildcards_are_literal(self, tmp_db):
        uid = await _user("a")
        await _conv(uid, "c1", [("增长 50% 以上", "ok")])
        await _conv(uid, "c2", [("增长 500 以上", "ok")])
        await _conv(uid, "c3", [("snake_case", "ok")])
        await _conv(uid, "c4", [("snakeXcase", "ok")])
        assert len(await db_mod.search_conversations(uid, "50%")) == 1
        assert len(await db_mod.search_conversations(uid, "e_c")) == 1
        assert await db_mod.search_conversations(uid, "  ") == []

    @pytest.mark.asyncio
    async def test_ascii_case_insensitive(self, tmp_db):
        uid = await _user("a")
        await _conv(uid, "c", [("q", "We use DeepSeek here")])
        assert len(await db_mod.search_conversations(uid, "deepseek")) == 1

    @pytest.mark.asyncio
    async def test_snippet_window_and_ellipses(self, tmp_db):
        uid = await _user("a")
        long = "前" * 300 + "\n\n目标词\n" + "后" * 300
        await _conv(uid, "c", [("q", long)])
        snip = (await db_mod.search_conversations(uid, "目标词"))[0]["hits"][0]["snippet"]
        assert snip.startswith("…") and snip.endswith("…") and "目标词" in snip
        assert "\n" not in snip and len(snip) <= db_mod._SNIPPET_LEN + 2
        await _conv(uid, "d", [("q", "短文本命中")])
        snip = (await db_mod.search_conversations(uid, "命中"))[0]["hits"][0]["snippet"]
        assert snip == "短文本命中"

    @pytest.mark.asyncio
    async def test_turn_index_and_per_conversation_cap(self, tmp_db):
        uid = await _user("a")
        await _conv(uid, "c", [("一", "无"), ("二 关键", "无"), ("三", "关键 答"), ("四 关键", "关键")])
        r = (await db_mod.search_conversations(uid, "关键"))[0]
        assert len(r["hits"]) == db_mod.SEARCH_HITS_PER_CONVERSATION
        # Newest two hits (turn 3: question + answer), shown in reading order.
        assert [h["turn"] for h in r["hits"]] == [3, 3]

    @pytest.mark.asyncio
    async def test_limit_and_recency(self, tmp_db):
        uid = await _user("a")
        ids = [await _conv(uid, f"c{i}", [("同一个词", "a")]) for i in range(5)]
        res = await db_mod.search_conversations(uid, "同一个词", limit=3)
        assert [r["conversation_id"] for r in res] == ids[::-1][:3]

    @pytest.mark.asyncio
    async def test_endpoint(self, tmp_db):
        mod = _main()
        uid = await _user("a")
        cid = await _conv(uid, "t", [("问 量子", "答")])
        out = await mod.search_conversations_endpoint(q="量子", limit=30, current=(uid, "a"))
        assert out["results"][0]["conversation_id"] == cid
        # Route order: /conversations/search must not be swallowed by /{id}.
        paths = [r.path for r in conversations.router.routes]
        assert paths.index("/conversations/search") < paths.index("/conversations/{conversation_id}")


# ── Unread ─────────────────────────────────────────────────────────────────


class TestSearchKinds:
    """javis.md §P3.31: a hit says what kind of conversation it is, and an
    event turn's hit carries its head instead of passing for a question."""

    @pytest.mark.asyncio
    async def test_mainline_task_and_chat(self, tmp_db):
        from javis import javis_db
        uid = await _user("a")
        main = await _conv(uid, "Javis", [("核心肌怎么练", "好")])
        await javis_db.set_state(f"mainline:{uid}", main)
        await javis_db.create_task("t1", uid, "核心肌动图", "brief", None, True)
        await javis_db.update_task("t1", status="failed")
        task = (await db_mod.create_conversation(title="核心肌动图", user_id=uid, javis_task_id="t1"))["id"]
        chat = await _conv(uid, "x", [("核心肌在哪", "后侧")])
        by = {r["conversation_id"]: r for r in await db_mod.search_conversations(uid, "核心肌")}
        assert (by[main]["kind"], by[main]["task_status"]) == ("mainline", None)
        assert (by[task]["kind"], by[task]["task_status"]) == ("task", "failed")
        assert (by[chat]["kind"], by[chat]["task_status"]) == ("chat", None)

    @pytest.mark.asyncio
    async def test_event_hits_carry_their_head(self, tmp_db):
        uid = await _user("a")
        conv = (await db_mod.create_conversation(title="Javis", user_id=uid))["id"]
        head = "[任务完成 · 「核心肌动图」· 11-20 15:44] task `7a505874` · /chat/9445b8f556e9"
        await db_mod.add_message(conv, "user", head + "\n结果文件：outputs/a.gif\n\n<task_report>\n" + "x" * 400
                                 + " 北欧卷腹要点\n</task_report>", source="event")
        await db_mod.add_message(conv, "user", "核心肌和北欧卷腹的关系")
        [r] = await db_mod.search_conversations(uid, "核心肌")
        ev, typed = r["hits"]
        assert ev["source"] == "event" and ev["match_in_head"] is True
        assert ev["head"] == head + "\n结果文件：outputs/a.gif"
        assert "source" not in typed
        [r] = await db_mod.search_conversations(uid, "北欧卷腹要点")
        assert r["hits"][0]["match_in_head"] is False      # in the report: the snippet is shown


class TestUnread:
    @pytest.mark.asyncio
    async def test_answer_after_seen_is_unread_until_seen(self, tmp_db):
        uid = await _user("a")
        cid = await _conv(uid, "c", [("q", "a")])
        assert (await db_mod.list_conversations(uid))[0]["unread"] == "done"
        await db_mod.mark_conversation_seen(cid)
        assert (await db_mod.list_conversations(uid))[0]["unread"] is None
        # A user row alone (turn in flight) is not a result.
        await db_mod.add_message(cid, "user", "q2")
        assert (await db_mod.list_conversations(uid))[0]["unread"] is None
        await db_mod.add_message(cid, "assistant", "partial", error="boom")
        assert (await db_mod.list_conversations(uid))[0]["unread"] == "failed"

    @pytest.mark.asyncio
    async def test_empty_conversation_not_unread(self, tmp_db):
        uid = await _user("a")
        await db_mod.create_conversation(title="", user_id=uid)
        assert (await db_mod.list_conversations(uid))[0]["unread"] is None

    @pytest.mark.asyncio
    async def test_migration_backfills_seen(self, tmp_db):
        uid = await _user("a")
        await _conv(uid, "c", [("q", "a")])
        async with db_mod._connect() as db:
            # Simulate a pre-feature DB: drop the column, re-run the migration.
            await db.execute("ALTER TABLE conversations DROP COLUMN seen_message_id")
            await db.commit()
        await db_mod.init_db()
        assert (await db_mod.list_conversations(uid))[0]["unread"] is None
        await db_mod.init_db()  # idempotent
        assert (await db_mod.list_conversations(uid))[0]["unread"] is None

    @pytest.mark.asyncio
    async def test_seen_also_reads_scheduled_runs(self, tmp_db):
        uid = await _user("a")
        cid = await _conv(uid, "c", [("q", "a")])
        task = await db_mod.create_scheduled_task(
            uid, "t", "p", {"type": "daily", "time": "08:00"}, "Asia/Shanghai", "new", True, None)
        run_id = await db_mod.create_task_run(task["id"], uid, "schedule", conversation_id=cid)
        await db_mod.finish_task_run(run_id, "succeeded", unread=True)
        assert (await db_mod.inbox_runs(uid))["unread"]
        await db_mod.mark_conversation_seen(cid)
        assert not (await db_mod.inbox_runs(uid))["unread"]

    @pytest.mark.asyncio
    async def test_seen_endpoint_ownership(self, tmp_db):
        mod = _main()
        a, b = await _user("a"), await _user("b")
        cid = await _conv(a, "c", [("q", "a")])
        with pytest.raises(HTTPException) as ei:
            await mod.mark_conversation_seen_endpoint(cid, (b, "b"))
        assert ei.value.status_code == 404
        assert await mod.mark_conversation_seen_endpoint(cid, (a, "a")) == {"ok": True}
        assert (await db_mod.list_conversations(a))[0]["unread"] is None


# ── Shares ─────────────────────────────────────────────────────────────────


@pytest.fixture
def share_env(tmp_path, monkeypatch):
    """Entry module with the share dir in tmp and OSS faked (an in-memory
    bucket) — `oss` toggles whether the server has OSS configured."""
    mod = _main()
    out = tmp_path / "Downloads"
    out.mkdir()
    monkeypatch.setattr(shares.config, "file_path", str(out) + "/")
    bucket: dict = {}
    state = {"oss": False, "delete_fails": False}

    async def fake_upload(file_name, headers=None):
        bucket[file_name] = (open(os.path.join(out, file_name), encoding="utf-8").read(), headers)
        return f"https://bucket.example.com/files/{file_name}"

    def fake_delete(file_name):
        if state["delete_fails"]:
            raise mod.CloudError("network down")
        bucket.pop(file_name, None)

    monkeypatch.setattr(shares, "_cloud_enabled", lambda: state["oss"])
    monkeypatch.setattr(shares, "file2cloud_async", fake_upload)
    monkeypatch.setattr(shares, "delete_cloud_file", fake_delete)
    return mod, out, bucket, state


def _req(mod, scope="all", turn=None):
    return mod.ConversationShareRequest(scope=scope, turn=turn)


def _page(response) -> dict:
    """The public endpoint's body."""
    return json.loads(response.body)


async def _old_oss_share(mod, uid, cid, out) -> dict:
    """A link from before in-app pages: an HTML file on OSS, with a record."""
    token = secrets.token_urlsafe(16)
    url, storage = await shares._publish_share_html(shares._share_file_name(token), "<html></html>")
    await db_mod.create_share(token, uid, cid, "all", None, "旧链接", url, storage)
    return shares._share_view(await db_mod.get_share(token))


class TestShares:
    @pytest.mark.asyncio
    async def test_share_is_random_named_recorded_and_server_rendered(self, tmp_db, share_env):
        mod, *_ = share_env
        uid = await _user("a")
        cid = await _conv(uid, "标题", [("问题", "**回答**")])
        res = await mod.share_conversation(cid, _req(mod), (uid, "a"))
        share = res["share"]
        assert res["updated"] is False
        token = share["token"]
        assert len(token) > 16
        assert share["url"] == f"/share/{token}"
        assert share["legacy"] is False and share["include_process"] is False
        page = _page(await mod.public_share(token))
        assert [m["content"] for m in page["messages"]] == ["问题", "**回答**"]
        listed = (await mod.list_shares_endpoint((uid, "a")))["shares"]
        assert [s["token"] for s in listed] == [token]

    @pytest.mark.asyncio
    async def test_reshare_updates_same_link(self, tmp_db, share_env):
        mod, *_ = share_env
        uid = await _user("a")
        cid = await _conv(uid, "t", [("q1", "a1")])
        first = (await mod.share_conversation(cid, _req(mod), (uid, "a")))["share"]
        await db_mod.add_message(cid, "user", "q2")
        await db_mod.add_message(cid, "assistant", "a2")
        # A snapshot: the conversation moving on doesn't change the page.
        assert "a2" not in str(_page(await mod.public_share(first["token"])))
        again = await mod.share_conversation(cid, _req(mod), (uid, "a"))
        assert again["updated"] and again["share"]["token"] == first["token"]
        assert "a2" in str(_page(await mod.public_share(first["token"])))
        assert len((await mod.list_shares_endpoint((uid, "a")))["shares"]) == 1

    @pytest.mark.asyncio
    async def test_turn_share(self, tmp_db, share_env):
        mod, *_ = share_env
        uid = await _user("a")
        cid = await _conv(uid, "t", [("q1", "a1"), ("q2", "a2")])
        share = (await mod.share_conversation(cid, _req(mod, "turn", 1), (uid, "a")))["share"]
        page = str(_page(await mod.public_share(share["token"])))
        assert "q2" in page and "q1" not in page
        assert share["title"].endswith("第 2 轮")
        other = (await mod.share_conversation(cid, _req(mod, "turn", 0), (uid, "a")))["share"]
        whole = (await mod.share_conversation(cid, _req(mod), (uid, "a")))["share"]
        assert len({share["token"], other["token"], whole["token"]}) == 3
        for bad in (_req(mod, "turn", 2), _req(mod, "turn", None), _req(mod, "turn", -1)):
            with pytest.raises(HTTPException):
                await mod.share_conversation(cid, bad, (uid, "a"))
        with pytest.raises(HTTPException) as ei:
            await mod.share_conversation(cid, _req(mod, "everything"), (uid, "a"))
        assert ei.value.status_code == 400

    @pytest.mark.asyncio
    async def test_empty_conversation_rejected(self, tmp_db, share_env):
        mod, *_ = share_env
        uid = await _user("a")
        conv = await db_mod.create_conversation(user_id=uid)
        with pytest.raises(HTTPException) as ei:
            await mod.share_conversation(conv["id"], _req(mod), (uid, "a"))
        assert ei.value.status_code == 400

    @pytest.mark.asyncio
    async def test_revoke_takes_page_offline(self, tmp_db, share_env):
        mod, out, _bucket, _ = share_env
        uid = await _user("a")
        cid = await _conv(uid, "t", [("q", "a")])
        token = (await mod.share_conversation(cid, _req(mod), (uid, "a")))["share"]["token"]
        assert await mod.revoke_share_endpoint(token, (uid, "a")) == {"ok": True}
        with pytest.raises(HTTPException) as ei:
            await mod.public_share(token)
        assert ei.value.status_code == 404
        assert (await mod.list_shares_endpoint((uid, "a")))["shares"] == []
        with pytest.raises(HTTPException):
            await mod.revoke_share_endpoint(token, (uid, "a"))

    @pytest.mark.asyncio
    async def test_ownership(self, tmp_db, share_env):
        mod, *_ = share_env
        a, b = await _user("a"), await _user("b")
        cid = await _conv(a, "t", [("q", "a")])
        token = (await mod.share_conversation(cid, _req(mod), (a, "a")))["share"]["token"]
        for call in (mod.share_conversation(cid, _req(mod), (b, "b")),
                     mod.list_conversation_shares(cid, (b, "b")),
                     mod.revoke_share_endpoint(token, (b, "b")),
                     mod.export_conversation(cid, "md", (b, "b"))):
            with pytest.raises(HTTPException) as ei:
                await call
            assert ei.value.status_code == 404
        assert (await mod.list_shares_endpoint((b, "b")))["shares"] == []
        assert (await mod.revoke_all_shares_endpoint((b, "b"))) == {"revoked": 0, "failed": 0}
        # Nor can the API key see or revoke it.
        assert (await mod.list_shares_endpoint(("api", "api")))["shares"] == []
        with pytest.raises(HTTPException) as ei:
            await mod.revoke_share_endpoint(token, ("api", "api"))
        assert ei.value.status_code == 404
        assert await mod.revoke_share_endpoint(token, (a, "a")) == {"ok": True}

    @pytest.mark.asyncio
    async def test_old_oss_page_revoke_deletes_object(self, tmp_db, share_env):
        mod, out, bucket, state = share_env
        state["oss"] = True
        uid = await _user("a")
        cid = await _conv(uid, "t", [("q", "a")])
        share = await _old_oss_share(mod, uid, cid, out)
        name = f"share_{share['token']}.html"
        assert share["legacy"] is True and share["url"] == f"https://bucket.example.com/files/{name}"
        assert bucket[name][1]["Cache-Control"] == "no-cache"
        # A failed OSS delete keeps the record (the page is still public).
        state["delete_fails"] = True
        with pytest.raises(HTTPException) as ei:
            await mod.revoke_share_endpoint(share["token"], (uid, "a"))
        assert ei.value.status_code == 502
        assert len((await mod.list_shares_endpoint((uid, "a")))["shares"]) == 1
        state["delete_fails"] = False
        assert await mod.revoke_share_endpoint(share["token"], (uid, "a")) == {"ok": True}
        assert name not in bucket

    @pytest.mark.asyncio
    async def test_old_oss_page_cannot_be_revoked_without_oss(self, tmp_db, share_env):
        mod, out, bucket, state = share_env
        state["oss"] = True
        uid = await _user("a")
        cid = await _conv(uid, "t", [("q", "a")])
        share = await _old_oss_share(mod, uid, cid, out)
        state["oss"] = False
        with pytest.raises(HTTPException) as ei:
            await mod.revoke_share_endpoint(share["token"], (uid, "a"))
        assert ei.value.status_code == 502

    @pytest.mark.asyncio
    async def test_updating_an_old_page_moves_it_into_the_app(self, tmp_db, share_env):
        mod, out, bucket, state = share_env
        state["oss"] = True
        uid = await _user("a")
        cid = await _conv(uid, "t", [("q", "a")])
        old = await _old_oss_share(mod, uid, cid, out)
        name = f"share_{old['token']}.html"
        # The old public file must go first: if it can't, nothing changes.
        state["delete_fails"] = True
        with pytest.raises(HTTPException) as ei:
            await mod.share_conversation(cid, _req(mod), (uid, "a"))
        assert ei.value.status_code == 502
        assert (await mod.list_shares_endpoint((uid, "a")))["shares"][0]["legacy"] is True
        state["delete_fails"] = False
        new = (await mod.share_conversation(cid, _req(mod), (uid, "a")))["share"]
        assert new["token"] == old["token"] and new["url"] == f"/share/{old['token']}"
        assert new["legacy"] is False and name not in bucket and not (out / name).exists()
        assert _page(await mod.public_share(new["token"]))["messages"]

    @pytest.mark.asyncio
    async def test_revoke_all(self, tmp_db, share_env):
        mod, *_ = share_env
        uid = await _user("a")
        for i in range(3):
            cid = await _conv(uid, f"t{i}", [("q", "a")])
            await mod.share_conversation(cid, _req(mod), (uid, "a"))
        assert await mod.revoke_all_shares_endpoint((uid, "a")) == {"revoked": 3, "failed": 0}
        assert (await mod.list_shares_endpoint((uid, "a")))["shares"] == []
        with pytest.raises(HTTPException):
            await mod.revoke_all_shares_endpoint(("api", "api"))

    @pytest.mark.asyncio
    async def test_conversation_delete_revokes_its_shares(self, tmp_db, share_env, monkeypatch):
        mod, out, bucket, state = share_env
        state["oss"] = True
        monkeypatch.setattr(conversations, "delete_snapshot_object", lambda key: None)
        uid = await _user("a")
        cid = await _conv(uid, "t", [("q", "a")])
        keep = await _conv(uid, "k", [("q", "a")])
        token = (await _old_oss_share(mod, uid, cid, out))["token"]
        in_app = await _conv(uid, "i", [("q", "a")])
        app_token = (await mod.share_conversation(in_app, _req(mod), (uid, "a")))["share"]["token"]
        other = (await mod.share_conversation(keep, _req(mod), (uid, "a")))["share"]["token"]
        await mod.delete_conversation_endpoint(cid, (uid, "a"))
        await mod.delete_conversation_endpoint(in_app, (uid, "a"))
        assert f"share_{token}.html" not in bucket and not (out / f"share_{token}.html").exists()
        with pytest.raises(HTTPException):
            await mod.public_share(app_token)
        assert [s["token"] for s in (await mod.list_shares_endpoint((uid, "a")))["shares"]] == [other]

    @pytest.mark.asyncio
    async def test_legacy_share_is_random_and_recorded(self, tmp_db, share_env):
        mod, out, *_ = share_env
        uid = await _user("a")
        res = await mod.share_chat(mod.ShareRequest(messages=[{"role": "user", "content": "hi"}]), (uid, "a"))
        token = res["fileName"][len("share_"):-len(".html")]
        assert not token.isdigit() and (out / res["fileName"]).exists()
        listed = (await mod.list_shares_endpoint((uid, "a")))["shares"]
        assert listed[0]["scope"] == "legacy" and listed[0]["conversation_id"] is None

    @pytest.mark.asyncio
    async def test_serve_still_restricted_to_share_files(self, tmp_db, share_env):
        mod, out, *_ = share_env
        (out / "secret.html").write_text("x")
        for name in ("secret.html", "../secret.html", "share_x.txt"):
            with pytest.raises(HTTPException):
                await mod.serve_share_html(name)


# ── Export ─────────────────────────────────────────────────────────────────


class TestExport:
    @pytest.mark.asyncio
    async def test_markdown(self, tmp_db):
        mod = _main()
        uid = await _user("a")
        cid = await _conv(uid, "季度报告", [("第一个问题", "第一个回答"), ("第二个问题", "半截", "超时了")])
        conv = await db_mod.create_conversation(user_id=uid)
        await db_mod.add_message(conv["id"], "user", "定时问题", source="scheduled",
                                 files_url=json.dumps({"data.csv": ""}))
        resp = await mod.export_conversation(cid, "md", (uid, "a"))
        md = resp.body.decode()
        assert md.startswith("# 季度报告\n") and "共 2 轮" in md
        assert "## 第 1 轮" in md and "第一个问题" in md and "第一个回答" in md
        assert "> ⚠️ 本轮失败：超时了" in md
        assert "- [outputs/r.md](https://b.example.com/files/r.md)" in md
        assert "attachment" in resp.headers["content-disposition"]
        md2 = (await mod.export_conversation(conv["id"], "md", (uid, "a"))).body.decode()
        assert "（定时任务自动发送）" in md2 and "`data.csv`" in md2 and "（本轮没有回答）" in md2
        with pytest.raises(HTTPException) as ei:
            await mod.export_conversation(cid, "pdf", (uid, "a"))
        assert ei.value.status_code == 400

    @pytest.mark.asyncio
    async def test_unsafe_file_urls_dropped(self, tmp_db):
        mod = _main()
        uid = await _user("a")
        conv = await db_mod.create_conversation(user_id=uid)
        await db_mod.add_message(conv["id"], "user", "q")
        await db_mod.add_message(conv["id"], "assistant", "a",
                                 files_url=json.dumps({"x": "javascript:alert(1)"}))
        md = (await mod.export_conversation(conv["id"], "md", (uid, "a"))).body.decode()
        assert "javascript:" not in md

    @pytest.mark.asyncio
    async def test_uploads_are_not_listed_as_results(self, tmp_db, share_env):
        # prepare() keeps the turn's uploads in files_url (the prior_files
        # restore manifest) — they are inputs, so result listings skip them.
        mod, out, _bucket, _ = share_env
        uid = await _user("a")
        conv = await db_mod.create_conversation(user_id=uid)
        await db_mod.add_message(conv["id"], "user", "q", files_url=json.dumps({"data.csv": ""}))
        await db_mod.add_message(conv["id"], "assistant", "a", files_url=json.dumps({
            "upload/data.csv": "https://b.example.com/files/1_data.csv",
            "outputs/r.md": "https://b.example.com/files/r.md",
        }))
        md = (await mod.export_conversation(conv["id"], "md", (uid, "a"))).body.decode()
        assert "- [outputs/r.md](https://b.example.com/files/r.md)" in md
        assert "1_data.csv" not in md
        share = (await mod.share_conversation(conv["id"], _req(mod), (uid, "a")))["share"]
        page = str(_page(await mod.public_share(share["token"])))
        assert "files/r.md" in page and "1_data.csv" not in page



# ── Archive ────────────────────────────────────────────────────────────────


class TestArchive:
    @pytest.mark.asyncio
    async def test_archive_flag_and_restore_keep_updated_at(self, tmp_db):
        uid = await _user("a")
        cid = await _conv(uid, "c", [("q", "a")])
        before = (await db_mod.get_conversation(cid))["updated_at"]
        assert (await db_mod.list_conversations(uid))[0]["archived"] is False
        await db_mod.set_conversations_archived([cid], True)
        conv = await db_mod.get_conversation(cid)
        assert conv["archived"] is True and conv["archived_at"]
        assert (await db_mod.list_conversations(uid))[0]["archived"] is True
        await db_mod.set_conversations_archived([cid], False)
        conv = await db_mod.get_conversation(cid)
        assert conv["archived"] is False and conv["updated_at"] == before

    @pytest.mark.asyncio
    async def test_archive_marks_seen_and_reads_scheduled_runs(self, tmp_db):
        uid = await _user("a")
        cid = await _conv(uid, "c", [("q", "a")])
        task = await db_mod.create_scheduled_task(
            uid, "t", "p", {"type": "daily", "time": "08:00"}, "Asia/Shanghai", "new", True, None)
        run_id = await db_mod.create_task_run(task["id"], uid, "schedule", conversation_id=cid)
        await db_mod.finish_task_run(run_id, "succeeded", unread=True)
        assert (await db_mod.list_conversations(uid))[0]["unread"] == "done"
        await db_mod.set_conversations_archived([cid], True)
        assert (await db_mod.list_conversations(uid))[0]["unread"] is None
        assert not (await db_mod.inbox_runs(uid))["unread"]

    @pytest.mark.asyncio
    async def test_new_activity_unarchives(self, tmp_db):
        """touch_conversation runs for every persisted message: a new
        question, a scheduled continue fire, a background run finishing."""
        uid = await _user("a")
        cid = await _conv(uid, "c", [("q", "a")])
        await db_mod.set_conversations_archived([cid], True)
        await db_mod.add_message(cid, "assistant", "late answer")
        await db_mod.touch_conversation(cid)
        conv = (await db_mod.list_conversations(uid))[0]
        assert conv["archived"] is False and conv["unread"] == "done"

    @pytest.mark.asyncio
    async def test_search_reports_archived(self, tmp_db):
        uid = await _user("a")
        cid = await _conv(uid, "量子 archived", [("q", "a")])
        await _conv(uid, "量子 live", [("q", "a")])
        await db_mod.set_conversations_archived([cid], True)
        res = {r["title"]: r["archived"] for r in await db_mod.search_conversations(uid, "量子")}
        assert res == {"量子 archived": True, "量子 live": False}

    @pytest.mark.asyncio
    async def test_migration_idempotent(self, tmp_db):
        uid = await _user("a")
        cid = await _conv(uid, "c")
        await db_mod.set_conversations_archived([cid], True)
        await db_mod.init_db()
        assert (await db_mod.get_conversation(cid))["archived"] is True

    @pytest.mark.asyncio
    async def test_patch_archived_and_ownership(self, tmp_db):
        mod = _main()
        a, b = await _user("a"), await _user("b")
        cid = await _conv(a, "c", [("q", "a")])
        with pytest.raises(HTTPException) as ei:
            await mod.update_conversation_endpoint(cid, mod.UpdateConversationRequest(archived=True), (b, "b"))
        assert ei.value.status_code == 404
        out = await mod.update_conversation_endpoint(cid, mod.UpdateConversationRequest(archived=True), (a, "a"))
        assert out["conversation"]["archived"] is True
        # A rename leaves the archive state alone.
        out = await mod.update_conversation_endpoint(cid, mod.UpdateConversationRequest(title="x"), (a, "a"))
        assert out["conversation"]["archived"] is True
        out = await mod.update_conversation_endpoint(cid, mod.UpdateConversationRequest(archived=False), (a, "a"))
        assert out["conversation"]["archived"] is False


# ── Batch actions ──────────────────────────────────────────────────────────


def _batch(mod, action, ids, project_id=None):
    return mod.BatchConversationsRequest(action=action, ids=ids, project_id=project_id)


class TestBatch:
    @pytest.mark.asyncio
    async def test_archive_unarchive_scoped_per_item(self, tmp_db):
        mod = _main()
        a, b = await _user("a"), await _user("b")
        mine = [await _conv(a, f"m{i}") for i in range(3)]
        theirs = await _conv(b, "t")
        out = await mod.batch_conversations_endpoint(
            _batch(mod, "archive", [*mine, theirs, "nope", mine[0]]), (a, "a"))
        assert out["done"] == mine  # deduped, in order
        assert out["failed"] == [{"id": theirs, "error": "not_found"}, {"id": "nope", "error": "not_found"}]
        assert all(c["archived"] for c in await db_mod.list_conversations(a))
        assert not (await db_mod.get_conversation(theirs))["archived"]
        out = await mod.batch_conversations_endpoint(_batch(mod, "unarchive", mine[:2]), (a, "a"))
        assert out == {"done": mine[:2], "failed": []}
        assert [c["archived"] for c in await db_mod.list_conversations(a)].count(True) == 1

    @pytest.mark.asyncio
    async def test_owner_less_rows_not_visible_to_jwt_users(self, tmp_db):
        mod = _main()
        a = await _user("a")
        orphan = (await db_mod.create_conversation(title="api"))["id"]
        out = await mod.batch_conversations_endpoint(_batch(mod, "delete", [orphan]), (a, "a"))
        assert out["failed"] == [{"id": orphan, "error": "not_found"}]
        assert await db_mod.get_conversation(orphan)
        # They are the API key's.
        out = await mod.batch_conversations_endpoint(_batch(mod, "archive", [orphan]), ("api", "api"))
        assert out["done"] == [orphan]

    @pytest.mark.asyncio
    async def test_move_in_and_out(self, tmp_db):
        mod = _main()
        a = await _user("a")
        ids = [await _conv(a, f"c{i}") for i in range(2)]
        proj = await db_mod.create_project(a, "P")
        out = await mod.batch_conversations_endpoint(_batch(mod, "move", ids, proj["id"]), (a, "a"))
        assert out == {"done": ids, "failed": []}
        assert {c["project_id"] for c in await db_mod.list_conversations(a)} == {proj["id"]}
        out = await mod.batch_conversations_endpoint(_batch(mod, "move", ids, None), (a, "a"))
        assert out["done"] == ids
        assert {c["project_id"] for c in await db_mod.list_conversations(a)} == {None}

    @pytest.mark.asyncio
    async def test_move_requires_owned_project_and_same_owner(self, tmp_db):
        mod = _main()
        a, b = await _user("a"), await _user("b")
        ca, cb = await _conv(a, "a"), await _conv(b, "b")
        proj_b = await db_mod.create_project(b, "B")
        with pytest.raises(HTTPException) as ei:
            await mod.batch_conversations_endpoint(_batch(mod, "move", [ca], proj_b["id"]), (a, "a"))
        assert ei.value.status_code == 404
        # The API key reaches neither the project nor the conversations; B may
        # not pull A's conversation in.
        with pytest.raises(HTTPException) as ei:
            await mod.batch_conversations_endpoint(
                _batch(mod, "move", [ca, cb], proj_b["id"]), ("api", "api"))
        assert ei.value.status_code == 404
        out = await mod.batch_conversations_endpoint(_batch(mod, "move", [ca, cb], proj_b["id"]), (b, "b"))
        assert out == {"done": [cb], "failed": [{"id": ca, "error": "not_found"}]}
        assert (await db_mod.get_conversation(ca))["project_id"] is None

    @pytest.mark.asyncio
    async def test_delete_purges_like_single_delete(self, tmp_db, share_env, monkeypatch):
        mod, out_dir, bucket, state = share_env
        state["oss"] = True
        gc = []
        monkeypatch.setattr(conversations, "delete_snapshot_object", lambda key: gc.append(key))
        cancelled = []
        monkeypatch.setattr(mod.run_registry, "cancel_run", lambda cid: cancelled.append(cid) or False)
        uid = await _user("a")
        c1 = await _conv(uid, "t1", [("q", "a")])
        c2 = await _conv(uid, "t2", [("q", "a")])
        keep = await _conv(uid, "k", [("q", "a")])
        await db_mod.update_conversation_snapshot(c1, json.dumps(["snap/a.zip"]), "{}")
        token = (await mod.share_conversation(c1, _req(mod), (uid, "a")))["share"]["token"]
        res = await mod.batch_conversations_endpoint(_batch(mod, "delete", [c1, c2]), (uid, "a"))
        assert res == {"done": [c1, c2], "failed": []}
        assert cancelled == [c1, c2] and gc == ["snap/a.zip"]
        assert f"share_{token}.html" not in bucket
        assert [c["id"] for c in await db_mod.list_conversations(uid)] == [keep]

    @pytest.mark.asyncio
    async def test_request_validation(self, tmp_db):
        mod = _main()
        from pydantic import ValidationError
        with pytest.raises(ValidationError):
            mod.BatchConversationsRequest(action="archive", ids=[])
        with pytest.raises(ValidationError):
            mod.BatchConversationsRequest(action="explode", ids=["x"])
        with pytest.raises(ValidationError):
            mod.BatchConversationsRequest(action="archive", ids=["x"] * (mod.BATCH_MAX_IDS + 1))


# ── Abandoned empty conversations ──────────────────────────────────────────


async def _age(conv_id, hours):
    """Backdate a conversation's creation."""
    from datetime import datetime, timedelta, timezone
    when = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
    async with db_mod._connect() as db:
        await db.execute("UPDATE conversations SET created_at = ?, updated_at = ? WHERE id = ?",
                         (when, when, conv_id))
        await db.commit()


class TestEmptySweep:
    @pytest.mark.asyncio
    async def test_sweeps_only_abandoned_new_chats(self, tmp_db, monkeypatch):
        mod = _main()
        purged = []
        real_purge = mod._purge_conversation

        async def spy(conv):
            purged.append(conv["id"])
            await real_purge(conv)

        monkeypatch.setattr(conversations, "_purge_conversation", spy)
        uid = await _user("a")
        old = await _conv(uid)
        young = await _conv(uid)
        titled = await _conv(uid, "my placeholder")
        pinned = await _conv(uid)
        await db_mod.update_conversation(pinned, pinned=True)
        used = await _conv(uid, "", [("q", "a")])
        ownerless = (await db_mod.create_conversation(title="", user_id=None))["id"]
        for cid in (old, titled, pinned, used, ownerless):
            await _age(cid, 30)
        await _age(young, 2)

        assert await mod._sweep_empty_conversations() == 1
        assert purged == [old]
        assert await db_mod.get_conversation(old) is None
        for cid in (young, titled, pinned, used, ownerless):
            assert await db_mod.get_conversation(cid) is not None
        # Idempotent: nothing left to sweep.
        assert await mod._sweep_empty_conversations() == 0

    @pytest.mark.asyncio
    async def test_unlinks_scheduled_task_and_skips_running(self, tmp_db, monkeypatch):
        mod = _main()
        uid = await _user("a")
        task = await db_mod.create_scheduled_task(
            uid, "t", "p", {"type": "daily", "time": "08:00"}, "Asia/Shanghai", "continue", True, None)
        linked = await _conv(uid)
        await db_mod.update_scheduled_task(task["id"], conversation_id=linked)
        running = await _conv(uid)
        for cid in (linked, running):
            await _age(cid, 30)
        monkeypatch.setattr(mod.run_registry, "is_active", lambda cid: cid == running)

        assert await mod._sweep_empty_conversations() == 1
        assert await db_mod.get_conversation(linked) is None
        assert (await db_mod.get_scheduled_task(task["id"]))["conversation_id"] is None
        assert await db_mod.get_conversation(running) is not None
