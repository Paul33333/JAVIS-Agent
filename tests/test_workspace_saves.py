"""The turn's answer goes out before its workspace snapshot.

Covers: the stream order (unsaved state persisted → `complete` → [DONE] →
snapshot), the unsaved state itself (older snapshot kept, this turn's files
as an overlay, never deleted), the next turn waiting for a save still running
and re-reading what to restore, the workspace endpoints waiting / answering
409, timestamp-ordered key rotation, and the snapshot upload's time budget.

Incident behind it (2026-11-07, live): the result cards waited 10 minutes for
a snapshot upload that then timed out — and the failure handler deleted the
conversation's older snapshots, losing the whole workspace.
"""

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from agent.agent_loop import AgentLoop
from agent.prompts import get_system_prompt
from core import config as _config
from routers import research
from sandbox import sandbox_manager as sm, workspace_saves
from tests.test_agent_loop import _patch_ctx, _setup_stream_response


@pytest.fixture(autouse=True)
def _no_pending_saves():
    workspace_saves._pending.clear()
    yield
    workspace_saves._pending.clear()


# ── Stream order ─────────────────────────────────────────────────────────

class TestStreamOrder:
    @pytest.mark.asyncio
    async def test_answer_and_done_go_out_before_the_snapshot(
            self, mock_sandbox_class, mock_async_openai, sample_history):
        _setup_stream_response(mock_async_openai, text_chunks=["Answer."])
        out, log = [], []
        cb = AsyncMock(side_effect=lambda *a, **k: log.append(("cb", len(out), a, k)))
        loop = AgentLoop("q", sample_history, model_name=_config.config.model_name,
                         conversation_id="c1", snapshot_cb=cb)
        loop.aclient = mock_async_openai
        _patch_ctx(loop)
        loop.ctx.sbx = MagicMock()
        loop.files_url = {"outputs/r.md": "https://oss/r.md"}
        loop._finalize_snapshot = AsyncMock(side_effect=lambda: log.append(("snapshot", len(out))))

        with patch("agent.agent_loop._cloud_enabled", return_value=True):
            async for ev in loop.run_stream():
                out.append(ev)

        i_complete = next(i for i, e in enumerate(out) if '"type": "complete"' in e)
        i_done = out.index("data: [DONE]\n\n")
        assert i_done == i_complete + 1 == len(out) - 1
        # 1) the unsaved state, before the answer is out
        kind, n_seen, args, kwargs = log[0]
        assert kind == "cb" and n_seen <= i_complete
        assert args == (None, None) and kwargs["overlay"]["outputs/r.md"]["url"] == "https://oss/r.md"
        # 2) the snapshot, after [DONE]
        assert log[1] == ("snapshot", len(out))
        payload = json.loads(out[i_complete][6:])
        assert payload["workspace_saving"] is True and payload["files_url"] == loop.files_url

    @pytest.mark.asyncio
    async def test_failed_turn_neither_marks_nor_snapshots(
            self, mock_sandbox_class, mock_async_openai, sample_history):
        mock_async_openai.chat.completions.create = AsyncMock(side_effect=RuntimeError("model down"))
        cb = AsyncMock()
        loop = AgentLoop("q", sample_history, model_name=_config.config.model_name,
                         conversation_id="c1", snapshot_cb=cb)
        loop.aclient = mock_async_openai
        _patch_ctx(loop)
        loop.ctx.sbx = MagicMock()
        loop._finalize_snapshot = AsyncMock()
        with patch("agent.agent_loop._cloud_enabled", return_value=True):
            out = [e async for e in loop.run_stream()]
        payload = json.loads(next(e for e in out if '"type": "complete"' in e)[6:])
        assert payload["ok"] is False and payload["workspace_saving"] is False
        cb.assert_not_awaited()
        loop._finalize_snapshot.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_deliverables_join_files_url_before_complete(
            self, mock_sandbox_class, mock_async_openai, sample_history):
        _setup_stream_response(mock_async_openai, text_chunks=["Answer."])
        loop = AgentLoop("q", sample_history, model_name=_config.config.model_name)
        loop.aclient = mock_async_openai
        _patch_ctx(loop)
        loop.ctx.finish_deliverable_uploads = AsyncMock(return_value=(
            {"outputs/a.md": "https://oss/a.md"}, {"outputs/a.md": [2.0, 1], "TODO.md": [1.0, 1]}))
        out = [e async for e in loop.run_stream()]
        payload = json.loads(out[-2][6:])
        assert payload["files_url"] == {"outputs/a.md": "https://oss/a.md"}
        # the final scan also refreshed the live tree, sent before `complete`
        ws = [json.loads(e[6:]) for e in out if '"type": "workspace_update"' in e]
        assert ws[-1]["files"] == {"outputs/a.md": [2.0, 1], "TODO.md": [1.0, 1]}

    @pytest.mark.asyncio
    async def test_nonstream_waits_for_deliverables_then_snapshots(
            self, mock_sandbox_class, mock_async_openai, sample_history):
        from tests.conftest import _make_mock_msg
        resp, choice = MagicMock(), MagicMock()
        choice.message = _make_mock_msg(role="assistant", content="Done.")
        resp.choices = [choice]
        mock_async_openai.chat.completions.create = AsyncMock(return_value=resp)
        order = []
        loop = AgentLoop("q", sample_history, conversation_id="c1")
        loop.aclient = mock_async_openai
        _patch_ctx(loop)
        loop.ctx.finish_deliverable_uploads = AsyncMock(
            side_effect=lambda t: order.append("deliverables") or ({"outputs/a.md": "u"}, {}))
        loop._finalize_snapshot = AsyncMock(side_effect=lambda: order.append("snapshot"))
        result = await loop.run_nonstream()
        assert order == ["deliverables", "snapshot"]
        assert result["files_url"] == {"outputs/a.md": "u"}


# ── Unsaved state: kept older snapshot + overlay ─────────────────────────

class TestUnsavedState:
    def test_merge_accumulates_and_flags(self):
        base = {"files": {"TODO.md": [1.0, 1], "outputs/a.md": [1.0, 1]}, "total_files": 2,
                "git_repos": []}
        m1 = sm.merge_unsaved_manifest(base, {
            "outputs/a.md": {"url": "u-a2", "meta": [5.0, 9]},
            "outputs/b.md": {"url": "u-b", "meta": None},
        })
        assert m1["stale"] is True
        assert m1["overlay"] == {"outputs/a.md": "u-a2", "outputs/b.md": "u-b"}
        assert m1["files"]["outputs/a.md"] == [5.0, 9] and m1["files"]["outputs/b.md"] == [0, 0]
        assert m1["files"]["TODO.md"] == [1.0, 1] and m1["total_files"] == 3
        m2 = sm.merge_unsaved_manifest(m1, {"outputs/b.md": {"url": "u-b2", "meta": [6.0, 1]}})
        assert m2["overlay"] == {"outputs/a.md": "u-a2", "outputs/b.md": "u-b2"}
        assert base.get("stale") is None  # input untouched

    @pytest.mark.asyncio
    async def test_callback_keeps_the_older_snapshot(self, monkeypatch, tmp_path):
        from core import db as db_mod
        monkeypatch.setattr(db_mod, "DB_PATH", str(tmp_path / "t.db"))
        await db_mod.init_db()
        conv = await db_mod.create_conversation(user_id=None)
        cid = conv["id"]
        old = {"files": {"TODO.md": [1.0, 1]}, "total_files": 1}
        await db_mod.update_conversation_snapshot(
            cid, json.dumps(["snapshots/x/200.zip", "snapshots/x/100.zip"]), json.dumps(old))
        deleted = []
        monkeypatch.setattr(research, "delete_snapshot_object", AsyncMock(side_effect=deleted.append))
        cb = research._snapshot_callback(cid)

        await cb(None, None, overlay={"outputs/r.md": {"url": "https://oss/r", "meta": [3.0, 4]}})
        row = await db_mod.get_conversation(cid)
        assert json.loads(row["snapshot_keys"]) == ["snapshots/x/200.zip", "snapshots/x/100.zip"]
        manifest = json.loads(row["snapshot_manifest"])
        assert manifest["stale"] and manifest["overlay"] == {"outputs/r.md": "https://oss/r"}
        assert deleted == []
        with patch.object(research, "_cloud_enabled", return_value=True):
            key, man, overlay = research._snapshot_restore_state(row)
        assert key == "snapshots/x/200.zip" and overlay == {"outputs/r.md": "https://oss/r"}

        # The next successful snapshot replaces it all and rotates as usual.
        await cb("snapshots/x/300.zip", {"files": {"a": [1, 1]}, "total_files": 1})
        row = await db_mod.get_conversation(cid)
        assert json.loads(row["snapshot_keys"]) == ["snapshots/x/300.zip", "snapshots/x/200.zip"]
        assert "stale" not in json.loads(row["snapshot_manifest"])
        assert deleted == ["snapshots/x/100.zip"]
        with patch.object(research, "_cloud_enabled", return_value=True):
            assert research._snapshot_restore_state(row)[2] is None

    @pytest.mark.asyncio
    async def test_callback_without_an_older_snapshot(self, monkeypatch, tmp_path):
        from core import db as db_mod
        monkeypatch.setattr(db_mod, "DB_PATH", str(tmp_path / "t.db"))
        await db_mod.init_db()
        cid = (await db_mod.create_conversation(user_id=None))["id"]
        await research._snapshot_callback(cid)(None, None, overlay={"outputs/r.md": {"url": "u"}})
        row = await db_mod.get_conversation(cid)
        assert row["snapshot_keys"] == "[]" and row["snapshot_manifest"] == "{}"

    @pytest.mark.asyncio
    async def test_prepare_lays_the_overlay_over_the_older_snapshot(
            self, mock_sandbox_class, sample_history):
        loop = AgentLoop("q", sample_history, conversation_id="c1",
                         prior_files={"outputs/r.md": "https://oss/r", "outputs/o.md": "https://oss/o"},
                         restore_snapshot_key="snapshots/c1/1.zip",
                         restore_overlay={"outputs/r.md": "https://oss/r"})
        _patch_ctx(loop)
        loop.ctx.restore_snapshot = AsyncMock(return_value=True)
        await loop.prepare()
        loop.ctx.restore_prior_files.assert_awaited_once_with({"outputs/r.md": "https://oss/r"}, "c1")

    @pytest.mark.asyncio
    async def test_prepare_falls_back_to_prior_files_when_restore_fails(
            self, mock_sandbox_class, sample_history):
        prior = {"outputs/r.md": "https://oss/r", "outputs/o.md": "https://oss/o"}
        loop = AgentLoop("q", sample_history, conversation_id="c1", prior_files=prior,
                         restore_snapshot_key="snapshots/c1/1.zip",
                         restore_overlay={"outputs/r.md": "https://oss/r"})
        _patch_ctx(loop)
        loop.ctx.restore_snapshot = AsyncMock(return_value=False)
        await loop.prepare()
        loop.ctx.restore_prior_files.assert_awaited_once_with(prior, "c1")

    def test_prompt_says_the_workspace_is_partly_older(self):
        manifest = {"files": {"TODO.md": [1.0, 1], "outputs/r.md": [2.0, 1]}, "total_files": 2}
        fresh = get_system_prompt(None, has_history=True, workspace_manifest=manifest)
        stale = get_system_prompt(None, has_history=True,
                                  workspace_manifest={**manifest, "stale": True})
        assert "partly older workspace" not in fresh
        assert "partly older workspace" in stale and "`outputs/` and `upload/` are current" in stale

    def test_prompt_says_the_environment_does_not_carry_over(self):
        # Each follow-up turn is a fresh sandbox / container: only files come
        # back, and reinstalling a package needs no permission.
        manifest = {"files": {"a.md": [1.0, 1]}, "total_files": 1}
        follow_up = get_system_prompt(None, has_history=True, workspace_manifest=manifest)
        assert "the environment does not" in follow_up
        assert "don't stop to ask the user" in follow_up
        # A first turn has no earlier environment to lose.
        assert "the environment does not" not in get_system_prompt(None, has_history=False)


# ── Snapshot keys, upload budget ─────────────────────────────────────────

class TestKeysAndBudget:
    def test_rotation_orders_by_the_key_timestamp(self):
        """A slow snapshot landing after the next turn's must not be taken
        for the latest."""
        keys, dropped = sm.rotate_snapshot_keys(
            ["snapshots/c/300.zip", "snapshots/c/100.zip"], "snapshots/c/200.zip", keep=2)
        assert keys == ["snapshots/c/300.zip", "snapshots/c/200.zip"]
        assert dropped == ["snapshots/c/100.zip"]

    def test_budget_lets_curl_retry(self, monkeypatch):
        monkeypatch.setattr(sm.config, "snapshot_upload_min_rate", 100 * 1024)
        monkeypatch.setattr(sm.config, "snapshot_upload_attempt_min", 120)
        monkeypatch.setattr(sm.config, "snapshot_upload_attempt_max", 900)
        monkeypatch.setattr(sm.config, "snapshot_upload_total_max", 1800)
        assert sm.snapshot_upload_budget(1_000_000) == (120, 390)
        attempt, total = sm.snapshot_upload_budget(60 * 1024 * 1024)
        assert attempt == 614 and total == 1800
        # Every case: an attempt ends well before the command does.
        for size in (0, 10 ** 6, 60 * 2 ** 20, 10 ** 10):
            a, t = sm.snapshot_upload_budget(size)
            assert 2 * a <= t <= 1800

    def test_upload_command(self):
        cmd = sm._snapshot_upload_command("https://b/k?sig='x'", 300)
        assert "--max-time 300" in cmd and "--retry 2 --retry-all-errors" in cmd
        assert "--speed-limit 10240 --speed-time 60" in cmd
        assert "sig=%27x%27" in cmd

    def test_wait_covers_the_whole_save(self):
        c = _config.config
        assert c.snapshot_wait_max >= c.snapshot_create_timeout + c.snapshot_upload_total_max


# ── The next turn waits; the endpoints wait ──────────────────────────────

def _ev(payload):
    return "data: " + json.dumps(payload, ensure_ascii=False) + "\n\n"


class TestFollowUpWaits:
    @pytest.mark.asyncio
    async def test_save_is_held_until_the_stream_ends_and_the_next_turn_waits(self, monkeypatch):
        tail = asyncio.Event()
        calls = []

        async def fake_stream(**kw):
            calls.append(kw)
            yield _ev({"type": "complete", "answer": "A", "segments": [], "ok": True})
            yield "data: [DONE]\n\n"
            if len(calls) == 1:
                await tail.wait()        # the snapshot, after the answer

        monkeypatch.setattr(research, "stream_qa", fake_stream)
        monkeypatch.setattr(research, "add_message", AsyncMock())
        monkeypatch.setattr(research, "touch_conversation", AsyncMock())
        published = []
        monkeypatch.setattr(research.user_events, "publish",
                            lambda owner, t, **d: published.append((owner, t, d)))

        first_events = []

        async def drive_first():
            async for e in research._stream_with_persistence(
                    user_question="q1", history=[], conversation_id="c9", owner="u1"):
                first_events.append(e)

        t1 = asyncio.create_task(drive_first())
        for _ in range(50):
            await asyncio.sleep(0)
        assert first_events[-1] == "data: [DONE]\n\n"
        assert workspace_saves.is_pending("c9")
        assert published == []

        refresh = AsyncMock(return_value={
            "restore_snapshot_key": "snapshots/c9/2.zip", "restore_overlay": None,
            "desktop_restore_key": "desktop-snapshots/c9/2.zip", "system_prompt": "NEW PROMPT"})
        history = [{"role": "system", "content": "OLD PROMPT"}]
        second = research._stream_with_persistence(
            user_question="q2", history=history, conversation_id="c9",
            restore_snapshot_key="snapshots/c9/1.zip", workspace_refresh=refresh, owner="u1")
        first_of_second = await second.__anext__()
        assert json.loads(first_of_second[6:])["type"] == "workspace_wait"
        nxt = asyncio.ensure_future(second.__anext__())
        for _ in range(20):
            await asyncio.sleep(0)
        assert not nxt.done() and len(calls) == 1      # still waiting

        tail.set()
        await t1
        assert published == [("u1", "workspace", {"conversation_id": "c9"})]
        done_ev = json.loads((await nxt)[6:])
        assert done_ev["type"] == "workspace_wait" and done_ev["done"] is True
        rest = [e async for e in second]
        assert rest[-1] == "data: [DONE]\n\n"
        assert calls[1]["restore_snapshot_key"] == "snapshots/c9/2.zip"
        assert calls[1]["desktop_restore_key"] == "desktop-snapshots/c9/2.zip"
        assert calls[1]["history"][0]["content"] == "NEW PROMPT"
        refresh.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_no_wait_when_nothing_is_saving(self, monkeypatch):
        async def fake_stream(**kw):
            yield _ev({"type": "complete", "answer": "A", "segments": [], "ok": True})
            yield "data: [DONE]\n\n"

        monkeypatch.setattr(research, "stream_qa", fake_stream)
        monkeypatch.setattr(research, "add_message", AsyncMock())
        monkeypatch.setattr(research, "touch_conversation", AsyncMock())
        refresh = AsyncMock()
        events = [e async for e in research._stream_with_persistence(
            user_question="q", history=[], conversation_id="c8", workspace_refresh=refresh)]
        assert '"type": "complete"' in events[0]
        refresh.assert_not_awaited()
        assert not workspace_saves.is_pending("c8")

    @pytest.mark.asyncio
    async def test_workspace_file_waits_then_409(self, monkeypatch):
        from routers import files
        conv = {"id": "c7", "user_id": "u1", "snapshot_keys": json.dumps(["snapshots/c7/1.zip"])}
        newer = {**conv, "snapshot_keys": json.dumps(["snapshots/c7/2.zip"])}
        reads = iter([conv, newer])
        monkeypatch.setattr(files, "get_conversation", AsyncMock(side_effect=lambda cid: next(reads)))
        monkeypatch.setattr(files, "_cloud_enabled", lambda: True)
        monkeypatch.setattr(files.config, "workspace_file_wait", 0.05)
        token = workspace_saves.begin("c7")
        with pytest.raises(HTTPException) as e:
            await files._conv_snapshot_key("c7", ("u1", "ada"))
        assert e.value.status_code == 409

        reads = iter([conv, newer])
        monkeypatch.setattr(files, "get_conversation", AsyncMock(side_effect=lambda cid: next(reads)))
        asyncio.get_running_loop().call_later(0.01, workspace_saves.end, "c7", token)
        monkeypatch.setattr(files.config, "workspace_file_wait", 5)
        assert await files._conv_snapshot_key("c7", ("u1", "ada")) == "snapshots/c7/2.zip"

    @pytest.mark.asyncio
    async def test_end_only_clears_its_own_save(self):
        a = workspace_saves.begin("c6")
        b = workspace_saves.begin("c6")     # a newer save replaced it
        workspace_saves.end("c6", a)
        assert workspace_saves.is_pending("c6") and a.is_set()
        workspace_saves.end("c6", b)
        assert not workspace_saves.is_pending("c6")
        assert await workspace_saves.wait("c6", 0.01) is True
