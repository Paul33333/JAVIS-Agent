"""Memory (记忆): path rules, per-turn context, agent writes through edit_file,
revisions / undo, the management API, the prompt section, the sandbox mirror
and the wiring into the turn entries."""

import io
import json
import os
import zipfile
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from fastapi import HTTPException

from core import config as _config, config as cfg, db as db_mod
from features import memory as mem
from routers import memories as api, research, tasks
from shared.file_editor import EditError
from tests.app_entry import entry as _main


@pytest_asyncio.fixture
async def env(tmp_path, monkeypatch):
    monkeypatch.setattr(db_mod, "DB_PATH", str(tmp_path / "conversations.db"))
    await db_mod.init_db()
    return tmp_path


async def _user(name):
    return (await db_mod.create_user(name, "x"))["id"]


async def _project(uid, name="课题"):
    return await db_mod.create_project(uid, name)


async def _ctx(uid, conv=None, **kw):
    conv = conv or await db_mod.create_conversation(user_id=uid)
    return await mem.memory_context(await db_mod.get_conversation(conv["id"]), **kw)


def _create(path, text):
    return {"action": "create", "path": path, "file_text": text}


# ── paths and names ──────────────────────────────────────────────────────

class TestPaths:
    def test_parse(self):
        assert mem.parse_memory_rel("memories/user/profile.md") == ("user", "profile.md")
        assert mem.parse_memory_rel("memories/project/ev 电池.md") == ("project", "ev 电池.md")

    @pytest.mark.parametrize("rel", [
        "memories", "memories/user", "memories/team/x.md", "memories/user/a/b.md",
        "memories/user/x.py", "memories/user/.hidden.md", "memories/user/" + "x" * 90 + ".md",
    ])
    def test_rejects(self, rel):
        with pytest.raises(EditError):
            mem.parse_memory_rel(rel)

    def test_memory_rel_of(self):
        assert mem.memory_rel_of("memories/user/p.md") == "memories/user/p.md"
        assert mem.memory_rel_of("/home/user/memories/user/p.md") == "memories/user/p.md"
        assert mem.memory_rel_of("outputs/memories/x.md") is None
        assert mem.memory_rel_of("memories-notes.md") is None
        assert mem.memory_rel_of("/etc/x") is None and mem.memory_rel_of(None) is None

    def test_describe(self):
        assert mem.describe("\n\n# 用户画像\n- 喜欢表格") == "用户画像"
        assert mem.describe("") == ""


# ── turn context ─────────────────────────────────────────────────────────

class TestContext:
    @pytest.mark.asyncio
    async def test_off_without_owner_or_when_disabled(self, env, monkeypatch):
        assert await mem.memory_context(await db_mod.create_conversation()) is None
        uid = await _user("a")
        assert (await _ctx(uid)) is not None
        await db_mod.set_memory_settings(uid, enabled=False)
        assert (await _ctx(uid)) is None
        await db_mod.set_memory_settings(uid, enabled=True)
        monkeypatch.setattr(mem.config, "memory_enabled", False)
        assert (await _ctx(uid)) is None

    @pytest.mark.asyncio
    async def test_scopes(self, env):
        a, b = await _user("a"), await _user("b")
        pa, pb = await _project(a, "A"), await _project(b, "B")
        await db_mod.put_memory_file(a, None, "profile.md", "me", actor="user")
        await db_mod.put_memory_file(a, pa["id"], "overview.md", "pa", actor="user")
        await db_mod.put_memory_file(b, pb["id"], "overview.md", "pb", actor="user")
        conv = await db_mod.create_conversation(user_id=a, project_id=pa["id"])
        ctx = await _ctx(a, conv)
        assert ctx.project_id == pa["id"] and ctx.project_name == "A"
        assert sorted(f["content"] for f in ctx.files) == ["me", "pa"]
        # A conversation filed under someone else's project gets no project memory.
        foreign = await db_mod.create_conversation(user_id=a)
        await db_mod.set_conversation_project(foreign["id"], pb["id"])
        ctx = await _ctx(a, foreign)
        assert ctx.project_id is None and [f["content"] for f in ctx.files] == ["me"]


# ── agent writes (edit_file on memories/…) ───────────────────────────────

class TestAgentWrites:
    @pytest.mark.asyncio
    async def test_create_edit_view(self, env):
        uid = await _user("a")
        ctx = await _ctx(uid)
        res, write = await mem.apply_edit(ctx, _create("memories/user/profile.md", "# 画像\n- 喜欢表格\n"),
                                          "memories/user/profile.md")
        assert res["exit_code"] == 0 and write["created"] and write["scope"] == "user"
        res, write = await mem.apply_edit(ctx, {"action": "str_replace", "path": "memories/user/profile.md",
                                                "old_str": "喜欢表格", "new_str": "喜欢表格对比"},
                                          "memories/user/profile.md")
        assert res["exit_code"] == 0 and not write["created"]
        res, write = await mem.apply_edit(ctx, {"action": "view", "path": "memories/user/profile.md"},
                                          "memories/user/profile.md")
        assert "喜欢表格对比" in res["stdout"] and write is None
        file_id = (await db_mod.get_memory_file(uid, None, "profile.md"))["id"]
        revs = await db_mod.list_memory_revisions(file_id)
        assert [r["actor"] for r in revs] == ["agent", "agent"]
        assert revs[0]["conversation_id"] == ctx.conversation_id

    @pytest.mark.asyncio
    async def test_refusals(self, env, monkeypatch):
        uid = await _user("a")
        ctx = await _ctx(uid)
        cases = [
            (None, _create("memories/user/x.md", "x"), "turned off"),
            (ctx, _create("memories/project/x.md", "x"), "not in a project"),
            (ctx, {"action": "view", "path": "memories/user/none.md"}, "does not exist"),
            (ctx, {"action": "str_replace", "path": "memories/user/none.md", "old_str": "a", "new_str": "b"},
             "does not exist"),
            (ctx, _create("memories/user/x.exe", "x"), ".md or .txt"),
        ]
        for c, args, msg in cases:
            res, write = await mem.apply_edit(c, args, args["path"])
            assert res["exit_code"] == 1 and msg in res["stderr"] and write is None, (args, res)
        ctx.auto_write = False
        res, _ = await mem.apply_edit(ctx, _create("memories/user/x.md", "x"), "memories/user/x.md")
        assert "read-only" in res["stderr"]
        assert await db_mod.list_memory_files(uid, [None]) == []

    @pytest.mark.asyncio
    async def test_caps(self, env, monkeypatch):
        uid = await _user("a")
        ctx = await _ctx(uid)
        monkeypatch.setattr(mem.config, "memory_scope_max_files", 2)
        monkeypatch.setattr(mem.config, "memory_scope_max_bytes", 20)
        for name in ("a.md", "b.md"):
            res, _ = await mem.apply_edit(ctx, _create(f"memories/user/{name}", "123"), f"memories/user/{name}")
            assert res["exit_code"] == 0
        res, _ = await mem.apply_edit(ctx, _create("memories/user/c.md", "1"), "memories/user/c.md")
        assert "memory is full (2 files" in res["stderr"]
        res, _ = await mem.apply_edit(ctx, _create("memories/user/a.md", "x" * 30), "memories/user/a.md")
        assert "bytes in this scope" in res["stderr"]

    @pytest.mark.asyncio
    async def test_size_reminder_past_the_soft_limit(self, env, monkeypatch):
        """Past memory_file_soft_bytes a write that grows (or keeps) the file
        is told to condense it; a write that shrinks it is not nagged. (A
        scheduled task's file in one deployment grew ~4 KB a day as a run log.)"""
        uid = await _user("a")
        ctx = await _ctx(uid, actor="scheduled", actor_ref="task-1")
        monkeypatch.setattr(mem.config, "memory_file_soft_bytes", 100)
        path = "memories/user/log.md"
        res, _ = await mem.apply_edit(ctx, _create(path, "x" * 80), path)
        assert res["exit_code"] == 0 and "Note:" not in res["stdout"]
        res, _ = await mem.apply_edit(ctx, {"action": "insert", "path": path, "insert_line": 1,
                                            "new_str": "y" * 60}, path)
        assert res["exit_code"] == 0
        assert "is now 0.1 KB (keep memory files under 0.1 KB; hard limit 64 KB)" in res["stdout"]
        assert "not a log" in res["stdout"] and path in res["stdout"]
        res, _ = await mem.apply_edit(ctx, _create(path, "z" * 120), path)   # still big, but smaller
        assert res["exit_code"] == 0 and "Note:" not in res["stdout"]

    def test_soft_limit_below_the_hard_one(self):
        assert mem.config.memory_file_soft_bytes < mem.config.memory_file_max_bytes

    @pytest.mark.asyncio
    async def test_secrets_never_stored(self, env):
        secret = "sk-memory-test-secret-0123456789"
        assert cfg.register_runtime_secret(secret)
        try:
            uid = await _user("a")
            ctx = await _ctx(uid)
            res, _ = await mem.apply_edit(ctx, _create("memories/user/k.md", f"key={secret}"), "memories/user/k.md")
            stored = (await db_mod.get_memory_file(uid, None, "k.md"))["content"]
            assert secret not in stored and secret not in res["stdout"]
        finally:
            cfg.unregister_runtime_secret(secret)

    @pytest.mark.asyncio
    async def test_concurrent_edits_merge(self, env):
        """Two turns started from the same snapshot edit different passages:
        each edit runs against the DB's latest text, so both survive."""
        uid = await _user("a")
        await db_mod.put_memory_file(uid, None, "d.md", "A: old\nB: old\n", actor="user")
        c1, c2 = await _ctx(uid), await _ctx(uid)
        for c, line in ((c1, "A"), (c2, "B")):
            res, _ = await mem.apply_edit(c, {"action": "str_replace", "path": "memories/user/d.md",
                                              "old_str": f"{line}: old", "new_str": f"{line}: new"},
                                          "memories/user/d.md")
            assert res["exit_code"] == 0
        assert (await db_mod.get_memory_file(uid, None, "d.md"))["content"] == "A: new\nB: new\n"

    @pytest.mark.asyncio
    async def test_scheduled_writes_are_tagged(self, env):
        uid = await _user("a")
        ctx = await _ctx(uid, actor="scheduled", actor_ref="task-1")
        await mem.apply_edit(ctx, _create("memories/user/n.md", "x"), "memories/user/n.md")
        f = await db_mod.get_memory_file(uid, None, "n.md")
        rev = (await db_mod.list_memory_revisions(f["id"]))[0]
        assert (rev["actor"], rev["actor_ref"]) == ("scheduled", "task-1")


# ── revisions / restore ──────────────────────────────────────────────────

class TestRestore:
    @pytest.mark.asyncio
    async def test_undo_edit_undo_create_restore_at(self, env):
        uid = await _user("a")
        r1 = await db_mod.put_memory_file(uid, None, "f.md", "v1", actor="agent")
        r2 = await db_mod.put_memory_file(uid, None, "f.md", "v2", actor="agent")
        await db_mod.put_memory_file(uid, None, "f.md", "v3", actor="agent")
        f = await db_mod.get_memory_file(uid, None, "f.md")
        # Undo only the latest write: undoing v2 would also drop v3.
        with pytest.raises(EditError, match="changed since"):
            await mem.restore(f, r2["revision_id"], before=True)
        out = await mem.restore(f, r2["revision_id"], before=False)  # history: back to v2
        assert out["content"] == "v2"
        out = await mem.restore(out, out["revision_id"], before=True)  # undo that restore → v3
        assert out["content"] == "v3"
        r = await db_mod.put_memory_file(uid, None, "g.md", "only", actor="agent")
        g = await db_mod.get_memory_file(uid, None, "g.md")
        assert await mem.restore(g, r["revision_id"], before=True) is None  # undo the create
        assert await db_mod.get_memory_file(uid, None, "g.md") is None
        assert r1["revision_id"]  # (v1 kept in history)

    @pytest.mark.asyncio
    async def test_pruned_history(self, env):
        uid = await _user("a")
        for i in range(5):
            last = await db_mod.put_memory_file(uid, None, "f.md", f"v{i}", actor="agent", keep_revisions=3)
        f = await db_mod.get_memory_file(uid, None, "f.md")
        revs = await db_mod.list_memory_revisions(f["id"])
        assert [r["content"] for r in revs] == ["v4", "v3", "v2"]
        assert last["revision_id"] == revs[0]["id"]
        # Only the latest write is left: undoing it has nothing to go back to.
        for i in range(2):
            last = await db_mod.put_memory_file(uid, None, "h.md", f"h{i}", actor="agent", keep_revisions=1)
        h = await db_mod.get_memory_file(uid, None, "h.md")
        with pytest.raises(EditError, match="pruned"):
            await mem.restore(h, last["revision_id"], before=True)


# ── management API ───────────────────────────────────────────────────────

class TestApi:
    @pytest.mark.asyncio
    async def test_settings(self, env):
        uid = await _user("a")
        assert await api.get_memory_settings((uid, "a")) == {"enabled": True, "auto_write": True}
        out = await api.patch_memory_settings(api.MemorySettingsPatch(auto_write=False), (uid, "a"))
        assert out == {"enabled": True, "auto_write": False}
        with pytest.raises(HTTPException) as e:
            await api.get_memory_settings(("api", "api"))
        assert e.value.status_code == 403

    @pytest.mark.asyncio
    async def test_crud_and_ownership(self, env):
        a, b = await _user("a"), await _user("b")
        f = await api.create_memory(api.MemoryCreate(name="profile.md", content="# 我\n偏好简洁"), (a, "a"))
        assert f["core"] and f["path"] == "memories/user/profile.md" and f["description"] == "我"
        with pytest.raises(HTTPException) as e:
            await api.create_memory(api.MemoryCreate(name="profile.md"), (a, "a"))
        assert e.value.status_code == 409
        with pytest.raises(HTTPException) as e:
            await api.create_memory(api.MemoryCreate(name="../x.md"), (a, "a"))
        assert e.value.status_code == 400 and "文件名无效" in e.value.detail
        listed = await api.list_memories(None, (a, "a"))
        assert [x["name"] for x in listed["files"]] == ["profile.md"] and listed["usage"]["files"] == 1
        upd = await api.update_memory(f["id"], api.MemoryUpdate(content="偏好表格", name="me.md"), (a, "a"))
        assert upd["name"] == "me.md" and upd["content"] == "偏好表格" and not upd["core"]
        revs = (await api.list_memory_revisions(f["id"], (a, "a")))["revisions"]
        assert [r["actor"] for r in revs] == ["user", "user"]
        # Another user, and the API key, cannot reach a person's memory.
        for who in ((b, "b"), ("api", "api")):
            with pytest.raises(HTTPException) as e:
                await api.get_memory(f["id"], who)
            assert e.value.status_code == 404
        assert (await api.delete_memory(f["id"], (a, "a")))["ok"]
        assert (await api.list_memories(None, (a, "a")))["files"] == []

    @pytest.mark.asyncio
    async def test_project_scope(self, env):
        a, b = await _user("a"), await _user("b")
        p = await _project(a)
        f = await api.create_memory(api.MemoryCreate(name="overview.md", content="x", project_id=p["id"]), (a, "a"))
        assert f["scope"] == "project" and f["core"]
        for who in ((b, "b"), ("api", "api")):
            with pytest.raises(HTTPException) as e:
                await api.list_memories(p["id"], who)
            assert e.value.status_code == 404
            with pytest.raises(HTTPException) as e:
                await api.get_memory(f["id"], who)
            assert e.value.status_code == 404
        # Project memory goes with the project.
        await db_mod.delete_project(p["id"])
        assert await db_mod.get_memory_file_by_id(f["id"]) is None

    @pytest.mark.asyncio
    async def test_restore_endpoint_and_task_names(self, env):
        uid = await _user("a")
        task = await db_mod.create_scheduled_task(uid, "每日新闻", "p", {"type": "daily", "time": "09:00"},
                                                  "UTC", "new", True, "2026-01-01T00:00:00+00:00")
        ctx = await _ctx(uid, actor="scheduled", actor_ref=task["id"])
        _, w = await mem.apply_edit(ctx, _create("memories/user/n.md", "x"), "memories/user/n.md")
        revs = (await api.list_memory_revisions(w["file_id"], (uid, "a")))["revisions"]
        assert revs[0]["task_name"] == "每日新闻"
        out = await api.restore_memory(w["file_id"], api.MemoryRestore(revision_id=w["revision_id"], before=True),
                                       (uid, "a"))
        assert out == {"deleted": True, "file": None}


# ── prompt ───────────────────────────────────────────────────────────────

class TestPrompt:
    @pytest.mark.asyncio
    async def test_prompt_info_and_section(self, env, monkeypatch):
        from agent.prompts import _memory_section, get_system_prompt
        uid = await _user("a")
        p = await _project(uid, "新能源")
        monkeypatch.setattr(mem.config, "memory_core_max_chars", 10)
        await db_mod.put_memory_file(uid, None, "profile.md", "# 画像\n" + "长" * 50, actor="user")
        await db_mod.put_memory_file(uid, p["id"], "ev.md", "# EV 电池档案\n...", actor="user")
        conv = await db_mod.create_conversation(user_id=uid, project_id=p["id"])
        info = mem.prompt_info(await _ctx(uid, conv))
        assert info["core"]["user"].endswith("cat memories/user/profile.md` for the rest]")
        assert info["files"][0]["path"] == "memories/project/ev.md" and info["files"][0]["description"] == "EV 电池档案"
        out = _memory_section(info)
        assert "## Long-term Memory" in out and "「新能源」" in out
        assert "Never remember" in out and "### memories/project/overview.md\n\n(empty)" in out
        assert "`memories/project/ev.md` — EV 电池档案" in out
        info["auto_write"] = False
        assert "read-only" in _memory_section(info) and "### Writing memory" not in _memory_section(info)
        assert _memory_section(None) == ""
        prompt = get_system_prompt(memory=info, project={"name": "新能源", "instructions": "", "files": []},
                                   scheduled_task={"name": "T"})
        assert (prompt.index("## Project 「新能源」") < prompt.index("## Long-term Memory")
                < prompt.index("## Scheduled Task Run"))

    @pytest.mark.asyncio
    async def test_mirror_zip(self, env):
        uid = await _user("a")
        p = await _project(uid)
        await db_mod.put_memory_file(uid, None, "profile.md", "me", actor="user")
        await db_mod.put_memory_file(uid, p["id"], "x.md", "px", actor="user")
        plain = mem.build_mirror_zip(await _ctx(uid))
        assert sorted(zipfile.ZipFile(io.BytesIO(plain)).namelist()) == ["user/", "user/profile.md"]
        conv = await db_mod.create_conversation(user_id=uid, project_id=p["id"])
        z = zipfile.ZipFile(io.BytesIO(mem.build_mirror_zip(await _ctx(uid, conv))))
        assert sorted(z.namelist()) == ["project/", "project/x.md", "user/", "user/profile.md"]
        assert z.read("project/x.md") == b"px"


# ── sandbox mirror (real shell, /home/user mapped to a temp dir) ─────────

class _Sbx:
    def __init__(self, root):
        from tests.test_projects import _FakeSbx
        self.inner = _FakeSbx(root)
        self.home = self.inner.home
        inner = self.inner

        class Files:
            def write(self, path, data):
                if isinstance(data, str):
                    data = data.encode()
                with open(inner._map(path), "wb") as out:
                    out.write(data if isinstance(data, bytes) else data.read())

        self.files = Files()
        self.commands = inner.commands


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores file modes")
class TestMirror:
    @pytest.mark.asyncio
    async def test_install_moves_workspace_dir_aside_and_locks(self, tmp_path):
        from sandbox.sandbox_manager import SharedSandboxContext
        sbx = _Sbx(str(tmp_path / "sbx"))
        own = os.path.join(sbx.home, "memories")
        os.makedirs(own)
        open(os.path.join(own, "mine.txt"), "w").write("agent's own notes")
        ctx = SharedSandboxContext()
        ctx.ensure_sandbox = AsyncMock(return_value=sbx)
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr("user/", "")
            z.writestr("user/profile.md", "me")
        assert await ctx.install_memory_mirror(buf.getvalue())
        assert open(os.path.join(sbx.home, "memories/user/profile.md")).read() == "me"
        aside = [d for d in os.listdir(sbx.home) if d.startswith("memories.workspace-")]
        assert aside and open(os.path.join(sbx.home, aside[0], "mine.txt")).read() == "agent's own notes"
        assert "memories" in ctx.excluded_root_dirs and ctx.memory_mirror_installed
        with pytest.raises(PermissionError):  # bash (the sandbox user) cannot write it
            open(os.path.join(sbx.home, "memories/user/profile.md"), "w")

        # Write-through: a new file and an overwrite, both locked again.
        assert await ctx.write_memory_file("user", "topic.md", "t1", b"")
        assert await ctx.write_memory_file("user", "profile.md", "me v2", b"")
        assert open(os.path.join(sbx.home, "memories/user/topic.md")).read() == "t1"
        assert open(os.path.join(sbx.home, "memories/user/profile.md")).read() == "me v2"
        for rel in ("memories/user/topic.md", "memories/user", "memories"):
            assert not os.access(os.path.join(sbx.home, rel), os.W_OK), rel
        for p in (os.path.join(sbx.home, "memories/user"), os.path.join(sbx.home, "memories")):
            os.chmod(p, 0o755)  # let tmp_path cleanup remove it

    @pytest.mark.asyncio
    async def test_first_write_installs_the_mirror(self, tmp_path):
        from sandbox.sandbox_manager import SharedSandboxContext
        sbx = _Sbx(str(tmp_path / "sbx"))
        ctx = SharedSandboxContext()
        ctx.ensure_sandbox = AsyncMock(return_value=sbx)
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr("user/", "")
        assert await ctx.write_memory_file("user", "profile.md", "first", buf.getvalue())
        assert open(os.path.join(sbx.home, "memories/user/profile.md")).read() == "first"
        assert ctx.memory_mirror_installed
        for p in (os.path.join(sbx.home, "memories/user"), os.path.join(sbx.home, "memories")):
            os.chmod(p, 0o755)


# ── agent loop + turn wiring ─────────────────────────────────────────────

class TestLoop:
    @pytest.mark.asyncio
    async def test_execute_edit_routes_memory_paths(self, env, mock_sandbox_class, monkeypatch):
        from agent import agent_loop
        from agent.agent_loop import AgentLoop
        uid = await _user("a")
        ctx = await _ctx(uid)
        loop = AgentLoop(user_question="q", history=[], model_name=_config.config.model_name, memory=ctx)
        loop.ctx.write_memory_file = AsyncMock(return_value=True)
        monkeypatch.setattr(agent_loop, "edit_file_async",
                            AsyncMock(side_effect=AssertionError("memory must not hit the sandbox edit")))
        published = []
        monkeypatch.setattr(agent_loop.user_events, "publish", lambda owner, t, **kw: published.append((owner, t)))

        out = json.loads(await loop.execute_edit(_create("/home/user/memories/user/profile.md", "# 我")))
        assert out["exit_code"] == 0 and out["stdout"].startswith("Created memories/user/profile.md")
        loop.ctx.write_memory_file.assert_awaited_once()
        assert loop.ctx.write_memory_file.await_args.args[:3] == ("user", "profile.md", "# 我")
        assert published == [(uid, "memories")]
        write = loop._take_memory_write()
        assert write["path"] == "memories/user/profile.md" and write["created"]
        assert loop._take_memory_write() is None and len(loop.memory_writes) == 1

        # Memory off for this conversation: refused, nothing written anywhere.
        loop.memory = None
        out = json.loads(await loop.execute_edit(_create("memories/user/x.md", "x")))
        assert out["exit_code"] == 1 and "turned off" in out["stderr"]

    @pytest.mark.asyncio
    async def test_research_endpoint_wires_memory(self, env, monkeypatch):
        mod = _main()
        uid = await _user("a")
        await db_mod.put_memory_file(uid, None, "profile.md", "偏好：结论先行", actor="user")
        conv = await db_mod.create_conversation(user_id=uid)
        seen = {}

        async def fake_qa(question, **kw):
            seen.update(kw)
            return {"answer": "ok", "ok": True}

        monkeypatch.setattr(research, "non_stream_qa", fake_qa)
        await mod.deep_research_agent(
            mod.Question(user_question="hi", conversation_id=conv["id"]), current=(uid, "a"))
        assert "偏好：结论先行" in seen["history"][0]["content"]
        assert seen["memory"].user_id == uid and seen["memory"].actor == "agent"

        await db_mod.set_memory_settings(uid, enabled=False)
        seen.clear()
        await mod.deep_research_agent(
            mod.Question(user_question="hi", conversation_id=conv["id"]), current=(uid, "a"))
        assert "Long-term Memory" not in seen["history"][0]["content"] and seen["memory"] is None

    @pytest.mark.asyncio
    async def test_scheduled_turn_wires_memory(self, env, monkeypatch):
        mod = _main()
        uid = await _user("a")
        conv = await db_mod.create_conversation(user_id=uid)
        seen = {}

        def fake_stream(**kw):
            seen.update(kw)

            async def gen():
                yield "data: [DONE]\n\n"
            return gen()

        monkeypatch.setattr(tasks, "_stream_with_persistence", fake_stream)
        monkeypatch.setattr(mod.run_registry, "start_run", lambda cid, events, **kw: "run")
        task = {"id": "t1", "name": "周报", "prompt": "总结", "user_id": uid}
        await mod._start_scheduled_run(task, await db_mod.get_conversation(conv["id"]), "new", "UTC")
        assert (seen["memory"].actor, seen["memory"].actor_ref) == ("scheduled", "t1")
        assert "unattended scheduled run: keeping the topic's dossier current" in seen["history"][0]["content"]

    def test_run_outcome_counts_memory_writes(self):
        from features import scheduler

        class _Run:
            events = ['data: ' + json.dumps({"type": "complete", "ok": True, "memory_writes": 2}) + "\n\n"]
            task = None

        assert scheduler.run_outcome(_Run())["memory_writes"] == 2

    @pytest.mark.asyncio
    async def test_run_record_returns_memory_writes(self, env):
        # finish_task_run stores it; every run read (history, latest, inbox)
        # must return it too — _RUN_COLUMNS once left it out.
        uid = await _user("runner")
        task = await db_mod.create_scheduled_task(uid, "t", "p", {"type": "daily", "time": "09:00"},
                                                  "Asia/Shanghai", "new", True, None)
        run_id = await db_mod.create_task_run(task["id"], uid, "manual")
        await db_mod.finish_task_run(run_id, "succeeded", memory_writes=3)
        assert (await db_mod.get_task_run(run_id))["memory_writes"] == 3
        assert (await db_mod.list_task_runs(task["id"]))[0]["memory_writes"] == 3
        assert (await db_mod.latest_task_runs([task["id"]]))[task["id"]]["memory_writes"] == 3


# ── sub-agents cannot write memory ───────────────────────────────────────

def test_subagent_refuses_memory_writes(tmp_path, monkeypatch):
    import importlib.util

    from shared import file_editor
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    spec = importlib.util.spec_from_file_location(
        "dra_subagent_cli_mem", os.path.join(root, "cli_tools", "dra_subagent.py"))
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    monkeypatch.setattr(file_editor, "SANDBOX_HOME", str(tmp_path))
    assert cli.SUBAGENT_READ_ONLY_DIRS == (cfg.config.sandbox_memory_dir,)
    r = cli.edit_file_local(_create("memories/user/profile.md", "planted"))
    assert r["exit_code"] == 1 and "only the main agent" in r["stderr"]
    assert not (tmp_path / "memories").exists()
    # Reading is fine.
    (tmp_path / "memories" / "user").mkdir(parents=True)
    (tmp_path / "memories" / "user" / "profile.md").write_text("me")
    assert cli.edit_file_local({"action": "view", "path": "memories/user/profile.md"})["exit_code"] == 0
