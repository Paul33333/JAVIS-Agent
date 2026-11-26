"""What work nobody watches costs (javis.md §P3.29, M3 step 1): each turn's
origin and billed sandbox / desktop seconds in the usage ledger, grouped per
origin and per dra-task task on GET /usage."""

import time
from types import SimpleNamespace

import pytest

from agent import agent_loop
from core import db as db_mod
from desktop import desktop_manager as dm
from routers import usage
from sandbox import sandbox_manager as sm
from tests.test_accounts_usage import (  # noqa: F401 (fixtures)
    USAGE,
    FakeLoop,
    _drain,
    _usage_rows,
    env,
    turn,
)


class TestOrigin:
    @pytest.mark.parametrize("message_source,expected", [
        (None, "typed"), ("event", "event"), ("javis_task", "javis_task"),
        ("scheduled", "scheduled"), ("something-new", "other")])
    @pytest.mark.asyncio
    async def test_read_from_the_newest_user_row(self, env, message_source, expected):  # noqa: F811
        user = await db_mod.create_user("ada", "x")
        conv = await db_mod.create_conversation("t", user["id"])
        await db_mod.add_message(conv["id"], "user", "q", source=message_source)
        assert (await db_mod.usage_context(conv["id"]))["source"] == expected

    @pytest.mark.asyncio
    async def test_a_turn_records_its_origin_and_held_seconds(self, turn, monkeypatch):  # noqa: F811
        uid, cid = turn
        await db_mod.add_message(cid, "user", "remind", source="event")

        def init(self, **kw):
            self.model_name, self.token_usage = "m", dict(USAGE)
            self.ctx = SimpleNamespace(held_seconds_now=lambda: 42.04, held_backend="e2b")
            self.dctx = SimpleNamespace(held_seconds_now=lambda: 7.0)
        monkeypatch.setattr(FakeLoop, "__init__", init)
        await _drain(agent_loop.stream_qa("q", [], conversation_id=cid))
        [row] = await _usage_rows()
        assert (row["source"], row["sandbox_seconds"], row["sandbox_backend"], row["desktop_seconds"]) == \
            ("event", 42.0, "e2b", 7.0)

    @pytest.mark.asyncio
    async def test_billed_time_without_tokens_is_still_a_row(self, turn, monkeypatch):  # noqa: F811
        def init(self, **kw):
            self.model_name, self.token_usage = "m", {"total_tokens": 0}
            self.ctx = SimpleNamespace(held_seconds_now=lambda: 12.0, held_backend="e2b")
        monkeypatch.setattr(FakeLoop, "__init__", init)
        await _drain(agent_loop.stream_qa("q", [], conversation_id=turn[1]))
        [row] = await _usage_rows()
        assert row["total_tokens"] == 0 and row["sandbox_seconds"] == 12.0

    def test_test_doubles_count_no_time(self):
        from unittest.mock import MagicMock
        assert agent_loop._held(MagicMock()) == 0.0
        assert agent_loop._held(None) == 0.0
        assert agent_loop._held(SimpleNamespace(held_seconds_now=lambda: True)) == 0.0


class TestHolds:
    @pytest.mark.asyncio
    async def test_the_code_sandbox_counts_from_asking_to_cleanup(self, monkeypatch):
        ctx = sm.SharedSandboxContext()
        sbx = SimpleNamespace(sandbox_id="i1", kill=lambda: None)

        async def acquire():
            ctx.sbx, ctx.sandbox_id = sbx, "i1"
            return sbx
        monkeypatch.setattr(ctx, "_ensure_sandbox", acquire)
        assert ctx.held_seconds_now() == 0.0
        await ctx.ensure_sandbox()
        assert ctx.held_backend == "e2b" and ctx._held_since is not None
        ctx._held_since -= 30                         # 30 s into the turn
        await ctx.ensure_sandbox()                    # a later call starts nothing new
        assert 29.9 < ctx.held_seconds_now() < 31
        await ctx.cleanup()
        assert ctx._held_since is None and 29.9 < ctx.held_seconds < 31

    @pytest.mark.asyncio
    async def test_the_desktop_counts_until_its_cleanup(self, monkeypatch):
        ctx = dm.DesktopContext()
        ctx.sbx = SimpleNamespace(sandbox_id="d1", kill=lambda: None, stream=SimpleNamespace(stop=lambda: None))
        ctx.sandbox_id = "d1"
        ctx._held_since = time.monotonic() - 20
        await ctx.cleanup()
        assert ctx._held_since is None and 19.9 < ctx.held_seconds_now() < 21


async def _row(uid, conv, source, tokens, sandbox=0.0, backend=None, desktop=0.0):
    await db_mod.record_usage_event(uid, conv, None, "m", {**USAGE, "total_tokens": tokens}, source=source,
                                    sandbox_seconds=sandbox, sandbox_backend=backend, desktop_seconds=desktop)


class TestReport:
    @pytest.mark.asyncio
    async def test_per_origin_counts_only_billed_seconds(self, env):  # noqa: F811
        uid = (await db_mod.create_user("ada", "x"))["id"]
        await _row(uid, "c1", "typed", 100, sandbox=600, backend="docker", desktop=60)
        await _row(uid, "c1", "typed", 50, sandbox=120, backend="e2b")
        await _row(uid, "m", "event", 30, sandbox=90, backend="e2b")
        await _row(uid, "c0", None, 5)                                     # before this change
        await _row("someone-else", "x", "event", 999)
        out = await usage.my_usage(days=7, tz="UTC", current=(uid, "ada"))
        by = {r["source"]: r for r in out["by_source"]}
        assert set(by) == {"typed", "event", None}
        assert (by["typed"]["turns"], by["typed"]["total_tokens"]) == (2, 150)
        assert by["typed"]["sandbox_seconds"] == 120          # docker's 600 s are free
        assert by["typed"]["desktop_seconds"] == 60
        assert by["event"]["today_tokens"] == 30 and by["event"]["today_turns"] == 1

    @pytest.mark.asyncio
    async def test_the_costliest_background_tasks(self, env):  # noqa: F811
        uid = (await db_mod.create_user("ada", "x"))["id"]
        t1 = await db_mod.create_conversation("核心肌", uid)
        await _row(uid, t1["id"], "javis_task", 500, sandbox=300, backend="e2b", desktop=100)
        await _row(uid, t1["id"], "javis_task", 200)
        await _row(uid, t1["id"], "typed", 9999)               # the owner typing in it: not the task's own
        await _row(uid, "gone-task", "javis_task", 50)
        out = await usage.my_usage(days=7, tz="UTC", current=(uid, "ada"))
        top = out["top_javis_tasks"]
        assert [t["id"] for t in top] == [t1["id"], "gone-task"]
        assert (top[0]["title"], top[0]["turns"], top[0]["total_tokens"]) == ("核心肌", 2, 700)
        assert (top[0]["sandbox_seconds"], top[0]["desktop_seconds"], top[0]["exists_now"]) == (300, 100, 1)
        assert top[1]["title"] is None and not top[1]["exists_now"]

    @pytest.mark.asyncio
    async def test_an_older_ledger_gets_the_columns(self, tmp_path, monkeypatch):
        import aiosqlite
        path = str(tmp_path / "old.db")
        async with aiosqlite.connect(path) as db:
            await db.execute(
                "CREATE TABLE usage_events (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id TEXT, "
                "conversation_id TEXT, task_id TEXT, model TEXT, prompt_tokens INTEGER NOT NULL DEFAULT 0, "
                "completion_tokens INTEGER NOT NULL DEFAULT 0, total_tokens INTEGER NOT NULL DEFAULT 0, "
                "cached_tokens INTEGER NOT NULL DEFAULT 0, image_tokens INTEGER NOT NULL DEFAULT 0, "
                "created_at TEXT NOT NULL)")
            await db.execute("INSERT INTO usage_events (user_id, total_tokens, created_at) VALUES ('u', 7, '2026-11-01')")
            await db.commit()
        monkeypatch.setattr(db_mod, "DB_PATH", path)
        await db_mod.init_db()
        await db_mod.init_db()                                   # idempotent
        [row] = await _usage_rows()
        assert row["source"] is None and row["sandbox_seconds"] == 0 and row["desktop_seconds"] == 0
