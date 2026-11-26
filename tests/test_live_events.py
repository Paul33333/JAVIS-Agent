"""Live events (user_events + GET /events): per-user routing, the stream's
shape, overflow → resync, run start/end announcements, and the endpoints
that must announce their writes."""

import asyncio
import json

import pytest
import pytest_asyncio

from core import db as db_mod, run_registry, user_events
from routers import conversations, projects
from tests.app_entry import entry as _main


@pytest.fixture(autouse=True)
def _clean():
    user_events._subs.clear()
    run_registry._runs.clear()
    yield
    for r in list(run_registry._runs.values()):
        if r.task and not r.task.done():
            r.task.cancel()
    run_registry._runs.clear()
    user_events._subs.clear()


@pytest_asyncio.fixture
async def tmp_db(tmp_path, monkeypatch):
    monkeypatch.setattr(db_mod, "DB_PATH", str(tmp_path / "conversations.db"))
    await db_mod.init_db()


def _listen(user_id):
    """A registered subscriber whose queue the test reads directly."""
    sub = user_events._Subscriber()
    user_events._subs.setdefault(user_id, set()).add(sub)
    return sub


def _drain(sub):
    out = []
    while not sub.queue.empty():
        line = sub.queue.get_nowait()
        out.append(json.loads(line[len("data: "):]))
    return out


def _types(sub):
    return [e["type"] for e in _drain(sub)]


# ── The hub ────────────────────────────────────────────────────────────────


class TestHub:
    def test_routes_to_the_owner_only(self):
        a, b, api = _listen("a"), _listen("b"), _listen("api")
        user_events.publish("a", "conversations", ids=["c1"])
        assert [e["ids"] for e in _drain(a)] == [["c1"]]
        assert _drain(b) == []
        assert _drain(api) == []

    def test_owner_less_reaches_only_api_key(self):
        a, api = _listen("a"), _listen("api")
        user_events.publish(None, "conversations", ids=["c1"])
        assert _drain(a) == []
        assert _types(api) == ["conversations"]

    def test_every_tab_of_a_user_hears_it(self):
        t1, t2 = _listen("a"), _listen("a")
        user_events.publish("a", "inbox")
        assert _types(t1) == _types(t2) == ["inbox"]

    def test_overflow_collapses_to_one_resync(self):
        sub = _listen("a")
        for i in range(user_events.QUEUE_MAX + 50):
            user_events.publish("a", "conversations", ids=[str(i)])
        assert _types(sub) == ["resync"]
        # Once the resync is consumed the subscriber is live again.
        sub.overflowed = False
        user_events.publish("a", "inbox")
        assert _types(sub) == ["inbox"]

    @pytest.mark.asyncio
    async def test_stream_opens_with_clock_and_hello_and_unregisters(self):
        agen = user_events.subscribe("a")
        assert (await agen.__anext__()).startswith(": now ")
        assert json.loads((await agen.__anext__())[6:])["type"] == "hello"
        assert user_events.subscriber_count("a") == 1
        user_events.publish("a", "projects", ids=["p"])
        ev = json.loads((await agen.__anext__())[6:])
        assert ev["type"] == "projects" and ev["ids"] == ["p"] and "ts" in ev
        await agen.aclose()
        assert user_events.subscriber_count("a") == 0
        assert "a" not in user_events._subs

    @pytest.mark.asyncio
    async def test_keepalive_when_idle(self, monkeypatch):
        monkeypatch.setattr(user_events, "KEEPALIVE_SECONDS", 0.05)
        agen = user_events.subscribe("a")
        await agen.__anext__()
        await agen.__anext__()
        assert await asyncio.wait_for(agen.__anext__(), 1) == user_events.KEEPALIVE
        await agen.aclose()


# ── Runs ───────────────────────────────────────────────────────────────────


def _events(n, delay=0.01):
    async def gen():
        for i in range(n):
            await asyncio.sleep(delay)
            yield f"data: {i}\n\n"
        yield run_registry.DONE_EVENT
    return gen()


class TestRunAnnouncements:
    @pytest.mark.asyncio
    async def test_start_and_end_once(self):
        sub = _listen("a")
        run = run_registry.start_run("c1", _events(3), owner="a")
        ev = _drain(sub)
        assert [(e["type"], e["conversation_id"], e["active"]) for e in ev] == [("run", "c1", True)]
        await run.task
        ev = _drain(sub)
        # [DONE] and the task's end both close the run — announced once.
        assert [(e["type"], e["active"]) for e in ev] == [("run", False)]

    @pytest.mark.asyncio
    async def test_active_is_already_visible_when_announced(self):
        seen = []
        orig = user_events.publish

        def spy(owner, type_, **data):
            seen.append(run_registry.is_active(data["conversation_id"]))
            orig(owner, type_, **data)

        user_events.publish = spy
        try:
            run = run_registry.start_run("c1", _events(1), owner="a")
            await run.task
        finally:
            user_events.publish = orig
        assert seen == [True, False]

    @pytest.mark.asyncio
    async def test_cancel_announces_end_once(self):
        sub = _listen("a")
        run = run_registry.start_run("c1", _events(100, delay=0.05), owner="a")
        await asyncio.sleep(0.02)
        assert run_registry.cancel_run("c1")
        try:
            await run.task
        except asyncio.CancelledError:
            pass
        assert [e["active"] for e in _drain(sub)] == [True, False]

    @pytest.mark.asyncio
    async def test_other_users_do_not_hear_it(self):
        other = _listen("b")
        run = run_registry.start_run("c1", _events(1), owner="a")
        await run.task
        assert _drain(other) == []


# ── Endpoints announce their writes ────────────────────────────────────────


async def _user(name):
    return (await db_mod.create_user(name, "x"))["id"]


async def _conv(user_id, title="t", **kw):
    return (await db_mod.create_conversation(title=title, user_id=user_id, **kw))["id"]


class TestEndpoints:
    @pytest.mark.asyncio
    async def test_crud_notifies_the_owner_only(self, tmp_db, monkeypatch):
        mod = _main()
        monkeypatch.setattr(conversations, "delete_snapshot_object", lambda key: None)
        a, b = await _user("a"), await _user("b")
        sa, sb = _listen(a), _listen(b)

        created = (await mod.create_conversation_endpoint(
            mod.CreateConversationRequest(title="x"), (a, "a")))["conversation"]["id"]
        await mod.update_conversation_endpoint(created, mod.UpdateConversationRequest(title="y"), (a, "a"))
        await mod.mark_conversation_seen_endpoint(created, (a, "a"))
        await mod.delete_conversation_endpoint(created, (a, "a"))
        ev = _drain(sa)
        assert [e["type"] for e in ev] == ["conversations"] * 4
        assert all(e["ids"] == [created] for e in ev)
        assert _drain(sb) == []

    @pytest.mark.asyncio
    async def test_batch_is_one_event_per_owner(self, tmp_db, monkeypatch):
        mod = _main()
        monkeypatch.setattr(conversations, "delete_snapshot_object", lambda key: None)
        a, b = await _user("a"), await _user("b")
        sa, sb = _listen(a), _listen(b)
        mine = [await _conv(a, f"m{i}") for i in range(5)]
        theirs = await _conv(b)

        await mod.batch_conversations_endpoint(
            mod.BatchConversationsRequest(action="archive", ids=[*mine, theirs]), (a, "a"))
        assert [(e["type"], e["ids"]) for e in _drain(sa)] == [("conversations", mine)]
        assert _drain(sb) == []  # refused for a, nothing of b's changed

        # The API key reaches neither user's rows: nothing happens, nobody hears.
        out = await mod.batch_conversations_endpoint(
            mod.BatchConversationsRequest(action="delete", ids=[mine[0], theirs]), ("api", "api"))
        assert out["done"] == [] and await db_mod.get_conversation(mine[0])
        assert _drain(sa) == _drain(sb) == []

    @pytest.mark.asyncio
    async def test_failed_batch_items_are_not_announced(self, tmp_db):
        mod = _main()
        a = await _user("a")
        sa = _listen(a)
        await mod.batch_conversations_endpoint(
            mod.BatchConversationsRequest(action="archive", ids=["nope"]), (a, "a"))
        assert _drain(sa) == []

    @pytest.mark.asyncio
    async def test_scheduled_conversation_changes_reach_the_inbox(self, tmp_db, monkeypatch):
        mod = _main()
        monkeypatch.setattr(conversations, "delete_snapshot_object", lambda key: None)
        a = await _user("a")
        task = await db_mod.create_scheduled_task(
            user_id=a, name="n", prompt="p", schedule={"type": "daily", "time": "09:00"},
            timezone_name="UTC", conversation_mode="new", enabled=False, next_run_at=None)
        cid = await _conv(a, scheduled_task_id=task["id"])
        sa = _listen(a)
        await mod.mark_conversation_seen_endpoint(cid, (a, "a"))
        assert _types(sa) == ["conversations", "inbox"]
        await mod.batch_conversations_endpoint(
            mod.BatchConversationsRequest(action="archive", ids=[cid]), (a, "a"))
        assert _types(sa) == ["conversations", "inbox"]

    @pytest.mark.asyncio
    async def test_project_changes(self, tmp_db, monkeypatch):
        mod = _main()
        monkeypatch.setattr(projects, "_remove_project_storage", lambda pid: None)
        a = await _user("a")
        sa = _listen(a)
        pid = (await mod.create_project_endpoint(mod.ProjectCreate(name="P"), (a, "a")))["project"]["id"]
        await mod.update_project_endpoint(pid, mod.ProjectUpdate(name="Q"), (a, "a"))
        await mod.delete_project_endpoint(pid, (a, "a"))
        assert _types(sa) == ["projects", "projects", "projects", "conversations"]

    @pytest.mark.asyncio
    async def test_events_endpoint_streams_for_the_caller(self, tmp_db):
        mod = _main()
        resp = await mod.live_events(("a", "a"))
        it = resp.body_iterator
        assert (await it.__anext__()).startswith(": now ")
        assert '"hello"' in await it.__anext__()
        assert user_events.subscriber_count("a") == 1
        await it.aclose()
        assert user_events.subscriber_count("a") == 0
