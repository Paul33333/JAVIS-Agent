"""Projects: shared instructions + reference files for a group of
conversations — CRUD, ownership, file caps, the per-turn project context
(system prompt + sandbox bundle), and the snapshot/scan exclusion of the
`project/` mirror."""

import io
import json
import os
import re
import subprocess
import types
import zipfile

import pytest
import pytest_asyncio
from fastapi import HTTPException
from starlette.datastructures import UploadFile

from core import db as db_mod
from routers import projects, research, tasks
from tests.app_entry import entry as _main


class _Cfg:
    """The entry module's config object. conftest reloads `config`, so the
    module-level `config` a test imports may be a different instance from
    the one the (cached) entry module reads."""

    def __getattr__(self, name):
        return getattr(_main().config, name)


config = _Cfg()


@pytest_asyncio.fixture
async def env(tmp_path, monkeypatch):
    monkeypatch.setattr(db_mod, "DB_PATH", str(tmp_path / "conversations.db"))
    monkeypatch.setattr(projects.config, "project_files_path", str(tmp_path / "pf"))
    monkeypatch.setattr(projects.config, "project_bundle_path", str(tmp_path / "pf" / "_bundles"))
    await db_mod.init_db()
    return tmp_path


async def _user(name):
    return (await db_mod.create_user(name, "x"))["id"]


def _upload(name, data: bytes):
    return UploadFile(file=io.BytesIO(data), filename=name)


async def _project(mod, uid, name="课题", instructions=""):
    out = await mod.create_project_endpoint(mod.ProjectCreate(name=name, instructions=instructions), (uid, "u"))
    return out["project"]


# ── CRUD + validation ──────────────────────────────────────────────────────


class TestCrud:
    @pytest.mark.asyncio
    async def test_create_list_update(self, env):
        mod = _main()
        uid = await _user("a")
        p = await _project(mod, uid, "  量子   计算 ", "结论先行")
        assert p["name"] == "量子 计算"  # whitespace collapsed
        assert p["files"] == [] and p["file_count"] == 0
        out = await mod.list_projects_endpoint((uid, "a"))
        assert [x["id"] for x in out["projects"]] == [p["id"]]
        assert out["limits"]["instructions_max_chars"] == config.project_instructions_max_chars
        upd = (await mod.update_project_endpoint(
            p["id"], mod.ProjectUpdate(instructions="用英文回答"), (uid, "a")))["project"]
        assert upd["instructions"] == "用英文回答" and upd["name"] == "量子 计算"

    @pytest.mark.asyncio
    async def test_validation(self, env):
        mod = _main()
        uid = await _user("a")
        with pytest.raises(HTTPException) as e:
            await _project(mod, uid, "   ")
        assert e.value.status_code == 400
        with pytest.raises(HTTPException):
            await _project(mod, uid, "x" * (config.project_name_max_chars + 1))
        with pytest.raises(HTTPException) as e:
            await _project(mod, uid, "ok", "y" * (config.project_instructions_max_chars + 1))
        assert e.value.status_code == 400
        assert (await mod.list_projects_endpoint((uid, "a")))["projects"] == []

    @pytest.mark.asyncio
    async def test_ownership(self, env):
        mod = _main()
        a, b = await _user("a"), await _user("b")
        p = await _project(mod, a)
        for call in (mod.get_project_endpoint(p["id"], (b, "b")),
                     mod.update_project_endpoint(p["id"], mod.ProjectUpdate(name="x"), (b, "b")),
                     mod.delete_project_endpoint(p["id"], (b, "b")),
                     mod.upload_project_files(p["id"], [_upload("a.txt", b"1")], (b, "b"))):
            with pytest.raises(HTTPException) as e:
                await call
            assert e.value.status_code == 404
        assert (await mod.list_projects_endpoint((b, "b")))["projects"] == []
        # Nor does the API key see an account's projects.
        assert (await mod.list_projects_endpoint(("api", "api")))["projects"] == []
        with pytest.raises(HTTPException) as e:
            await mod.get_project_endpoint(p["id"], ("api", "api"))
        assert e.value.status_code == 404


# ── Conversations in projects ──────────────────────────────────────────────


class TestConversationLink:
    @pytest.mark.asyncio
    async def test_create_in_project_and_move(self, env):
        mod = _main()
        uid = await _user("a")
        p = await _project(mod, uid)
        conv = (await mod.create_conversation_endpoint(
            mod.CreateConversationRequest(project_id=p["id"]), (uid, "a")))["conversation"]
        assert conv["project_id"] == p["id"]
        listed = (await mod.list_conversations_endpoint((uid, "a")))["conversations"]
        assert listed[0]["project_id"] == p["id"]
        before = (await db_mod.get_conversation(conv["id"]))["updated_at"]
        # Move out (explicit null), then back in; neither is activity.
        await mod.update_conversation_endpoint(conv["id"], mod.UpdateConversationRequest(project_id=None), (uid, "a"))
        assert (await db_mod.get_conversation(conv["id"]))["project_id"] is None
        await mod.update_conversation_endpoint(conv["id"], mod.UpdateConversationRequest(project_id=p["id"]), (uid, "a"))
        got = await db_mod.get_conversation(conv["id"])
        assert got["project_id"] == p["id"] and got["updated_at"] == before
        # A PATCH that does not mention project_id leaves it alone.
        await mod.update_conversation_endpoint(conv["id"], mod.UpdateConversationRequest(pinned=True), (uid, "a"))
        assert (await db_mod.get_conversation(conv["id"]))["project_id"] == p["id"]

    @pytest.mark.asyncio
    async def test_cannot_use_someone_elses_project(self, env):
        mod = _main()
        a, b = await _user("a"), await _user("b")
        pa = await _project(mod, a)
        with pytest.raises(HTTPException) as e:
            await mod.create_conversation_endpoint(mod.CreateConversationRequest(project_id=pa["id"]), (b, "b"))
        assert e.value.status_code == 404
        cb = await db_mod.create_conversation(user_id=b)
        with pytest.raises(HTTPException):
            await mod.update_conversation_endpoint(cb["id"], mod.UpdateConversationRequest(project_id=pa["id"]), (b, "b"))
        # The API key reaches neither — A's instructions must not be injected
        # into B's turns.
        with pytest.raises(HTTPException) as e:
            await mod.update_conversation_endpoint(cb["id"], mod.UpdateConversationRequest(project_id=pa["id"]), ("api", "api"))
        assert e.value.status_code == 404
        # The same-owner guard holds on its own, whatever _owns says.
        with pytest.raises(HTTPException) as e:
            projects._assert_same_owner(pa, b)
        assert e.value.status_code == 400
        assert (await db_mod.get_conversation(cb["id"]))["project_id"] is None

    @pytest.mark.asyncio
    async def test_delete_project_keeps_conversations(self, env):
        mod = _main()
        uid = await _user("a")
        p = await _project(mod, uid)
        await mod.upload_project_files(p["id"], [_upload("a.txt", b"hello")], (uid, "a"))
        c1 = await db_mod.create_conversation(user_id=uid, project_id=p["id"])
        await db_mod.add_message(c1["id"], "user", "q")
        assert await mod._project_context(await db_mod.get_conversation(c1["id"])) != (None, None)
        out = await mod.delete_project_endpoint(p["id"], (uid, "a"))
        assert out == {"ok": True, "conversations_unlinked": 1}
        conv = await db_mod.get_conversation(c1["id"])
        assert conv is not None and conv["project_id"] is None
        assert len(await db_mod.get_messages(c1["id"])) == 1
        assert not os.path.exists(mod._project_dir(p["id"]))
        assert not any(n.startswith(p["id"]) for n in os.listdir(config.project_bundle_path))

    @pytest.mark.asyncio
    async def test_search_results_carry_project(self, env):
        uid = await _user("a")
        p = await db_mod.create_project(uid, "P")
        c = await db_mod.create_conversation(user_id=uid, title="光伏", project_id=p["id"])
        res = await db_mod.search_conversations(uid, "光伏")
        assert res[0]["conversation_id"] == c["id"] and res[0]["project_id"] == p["id"]


# ── Files ──────────────────────────────────────────────────────────────────


class TestFiles:
    @pytest.mark.asyncio
    async def test_upload_replace_delete(self, env):
        mod = _main()
        uid = await _user("a")
        p = await _project(mod, uid)
        out = await mod.upload_project_files(p["id"], [_upload("data.csv", b"a,b\n1,2\n"), _upload("../../evil.txt", b"x")], (uid, "a"))
        names = sorted(f["name"] for f in out["project"]["files"])
        assert names == ["data.csv", "evil.txt"]  # traversal stripped to the basename
        assert all(os.path.dirname(os.path.join(mod._project_dir(p["id"]), f)) == mod._project_dir(p["id"])
                   for f in os.listdir(mod._project_dir(p["id"])))
        v1 = (await db_mod.get_project(p["id"]))["files_version"]
        out = await mod.upload_project_files(p["id"], [_upload("data.csv", b"new")], (uid, "a"))
        assert out["replaced"] == ["data.csv"]
        files = {f["name"]: f for f in out["project"]["files"]}
        assert files["data.csv"]["size"] == 3 and len(files) == 2
        assert (await db_mod.get_project(p["id"]))["files_version"] > v1
        # The replaced file is gone from disk: one stored file per name.
        assert len(os.listdir(mod._project_dir(p["id"]))) == 2
        resp = await mod.get_project_file_endpoint(p["id"], files["data.csv"]["id"], current=(uid, "a"))
        assert open(resp.path, "rb").read() == b"new"
        assert resp.headers["x-content-type-options"] == "nosniff"
        out = await mod.delete_project_file_endpoint(p["id"], files["evil.txt"]["id"], (uid, "a"))
        assert [f["name"] for f in out["project"]["files"]] == ["data.csv"]
        assert len(os.listdir(mod._project_dir(p["id"]))) == 1

    @pytest.mark.asyncio
    async def test_file_of_other_project_is_404(self, env):
        mod = _main()
        uid = await _user("a")
        p1, p2 = await _project(mod, uid, "1"), await _project(mod, uid, "2")
        fid = (await mod.upload_project_files(p1["id"], [_upload("a.txt", b"1")], (uid, "a")))["added"][0]["id"]
        for call in (mod.get_project_file_endpoint(p2["id"], fid, current=(uid, "a")),
                     mod.delete_project_file_endpoint(p2["id"], fid, (uid, "a"))):
            with pytest.raises(HTTPException) as e:
                await call
            assert e.value.status_code == 404

    @pytest.mark.asyncio
    async def test_caps(self, env, monkeypatch):
        mod = _main()
        uid = await _user("a")
        p = await _project(mod, uid)
        monkeypatch.setattr(projects.config, "project_file_max_bytes", 10)
        with pytest.raises(HTTPException) as e:
            await mod.upload_project_files(p["id"], [_upload("big.bin", b"x" * 11)], (uid, "a"))
        assert e.value.status_code == 413
        monkeypatch.setattr(projects.config, "project_total_max_bytes", 15)
        await mod.upload_project_files(p["id"], [_upload("a.bin", b"x" * 10)], (uid, "a"))
        with pytest.raises(HTTPException) as e:
            await mod.upload_project_files(p["id"], [_upload("b.bin", b"x" * 6)], (uid, "a"))
        assert e.value.status_code == 413
        # Replacing counts the new size, not old + new.
        await mod.upload_project_files(p["id"], [_upload("a.bin", b"x" * 9), _upload("b.bin", b"x" * 6)], (uid, "a"))
        # A batch over the total is refused while reading, before it is staged.
        with pytest.raises(HTTPException) as e:
            await mod.upload_project_files(p["id"], [_upload("c.bin", b"x" * 9), _upload("d.bin", b"x" * 9)], (uid, "a"))
        assert e.value.status_code == 413
        monkeypatch.setattr(projects.config, "project_max_files", 2)
        with pytest.raises(HTTPException) as e:
            await mod.upload_project_files(p["id"], [_upload("c.bin", b"")], (uid, "a"))
        assert e.value.status_code == 400
        # A rejected batch writes nothing.
        assert sorted(f["name"] for f in await db_mod.list_project_files(p["id"])) == ["a.bin", "b.bin"]
        assert len(os.listdir(mod._project_dir(p["id"]))) == 2


# ── Per-turn project context ───────────────────────────────────────────────


class TestProjectContext:
    @pytest.mark.asyncio
    async def test_context_and_bundle_cache(self, env):
        mod = _main()
        uid = await _user("a")
        p = await _project(mod, uid, "光伏", "结论先行，引用标注来源")
        await mod.upload_project_files(p["id"], [_upload("a.csv", b"1,2"), _upload("图.png", b"\x89PNG")], (uid, "a"))
        conv = await db_mod.create_conversation(user_id=uid, project_id=p["id"])
        info, bundle = await mod._project_context(await db_mod.get_conversation(conv["id"]))
        assert info["name"] == "光伏" and info["instructions"].startswith("结论先行")
        assert sorted(f["name"] for f in info["files"]) == ["a.csv", "图.png"]
        with zipfile.ZipFile(bundle) as z:
            assert sorted(z.namelist()) == ["a.csv", "图.png"]
            assert z.read("a.csv") == b"1,2"
        # Same version → same cached bundle; a change → a new one, old removed.
        assert (await mod._project_context(await db_mod.get_conversation(conv["id"])))[1] == bundle
        await mod.upload_project_files(p["id"], [_upload("a.csv", b"9,9")], (uid, "a"))
        _, bundle2 = await mod._project_context(await db_mod.get_conversation(conv["id"]))
        assert bundle2 != bundle
        with zipfile.ZipFile(bundle2) as z:
            assert z.read("a.csv") == b"9,9"
        # The previous version survives the grace period (a turn may be
        # copying it right now), and is swept once stale.
        assert os.path.exists(bundle)
        old = __import__("time").time() - mod.PROJECT_BUNDLE_GRACE_SECONDS - 1
        os.utime(bundle, (old, old))
        await mod.upload_project_files(p["id"], [_upload("b.csv", b"x")], (uid, "a"))
        _, bundle3 = await mod._project_context(await db_mod.get_conversation(conv["id"]))
        assert not os.path.exists(bundle) and os.path.exists(bundle2) and os.path.exists(bundle3)

    @pytest.mark.asyncio
    async def test_no_project_or_no_files(self, env):
        mod = _main()
        uid = await _user("a")
        assert await mod._project_context(None) == (None, None)
        assert await mod._project_context(await db_mod.create_conversation(user_id=uid)) == (None, None)
        p = await _project(mod, uid, "空", "只有指令")
        conv = await db_mod.create_conversation(user_id=uid, project_id=p["id"])
        info, bundle = await mod._project_context(await db_mod.get_conversation(conv["id"]))
        assert info["instructions"] == "只有指令" and info["files"] == [] and bundle is None

    @pytest.mark.asyncio
    async def test_foreign_project_never_injected(self, env):
        """Defense in depth: even if a link to another user's project got into
        the DB, that user's instructions must not reach this prompt."""
        mod = _main()
        a, b = await _user("a"), await _user("b")
        pa = await _project(mod, a, "A", "A 的秘密指令")
        cb = await db_mod.create_conversation(user_id=b)
        await db_mod.set_conversation_project(cb["id"], pa["id"])
        assert await mod._project_context(await db_mod.get_conversation(cb["id"])) == (None, None)

    @pytest.mark.asyncio
    async def test_research_endpoint_wires_project(self, env, monkeypatch):
        mod = _main()
        uid = await _user("a")
        p = await _project(mod, uid, "光伏", "回答用英文")
        await mod.upload_project_files(p["id"], [_upload("a.csv", b"1")], (uid, "a"))
        conv = await db_mod.create_conversation(user_id=uid, project_id=p["id"])
        seen = {}

        async def fake_qa(question, **kw):
            seen.update(kw)
            return {"answer": "ok", "ok": True}

        monkeypatch.setattr(research, "non_stream_qa", fake_qa)
        await mod.deep_research_agent(
            mod.Question(user_question="hi", conversation_id=conv["id"]), current=(uid, "a"))
        system = seen["history"][0]["content"]
        assert "## Project 「光伏」" in system and "回答用英文" in system
        assert "`project/a.csv`" in system
        assert seen["project_bundle"] and os.path.exists(seen["project_bundle"])

        # Outside a project: no section, no bundle.
        seen.clear()
        plain = await db_mod.create_conversation(user_id=uid)
        await mod.deep_research_agent(
            mod.Question(user_question="hi", conversation_id=plain["id"]), current=(uid, "a"))
        assert "## Project" not in seen["history"][0]["content"] and seen["project_bundle"] is None

    @pytest.mark.asyncio
    async def test_scheduled_turn_wires_project(self, env, monkeypatch):
        mod = _main()
        uid = await _user("a")
        p = await _project(mod, uid, "周报", "只看本周新闻")
        conv = await db_mod.create_conversation(user_id=uid, project_id=p["id"])
        seen = {}

        def fake_stream(**kw):
            seen.update(kw)

            async def gen():
                yield "data: [DONE]\n\n"
            return gen()

        monkeypatch.setattr(tasks, "_stream_with_persistence", fake_stream)
        monkeypatch.setattr(mod.run_registry, "start_run", lambda cid, events, **kw: "run")
        task = {"id": "t1", "name": "周报", "prompt": "总结", "user_id": uid}
        assert await mod._start_scheduled_run(task, await db_mod.get_conversation(conv["id"]), "new", "UTC") == "run"
        assert "只看本周新闻" in seen["history"][0]["content"]
        assert "Scheduled Task Run" in seen["history"][0]["content"]


class TestPromptSection:
    def test_section_shape(self):
        from agent.prompts import _project_section, get_system_prompt
        assert _project_section(None) == ""
        files = [{"name": f"f{i}.txt", "size": 2048} for i in range(config.project_prompt_max_files + 3)]
        out = _project_section({"name": "P", "instructions": "Ж" * (config.project_instructions_max_chars + 50),
                                "files": files})
        assert out.count("Ж") == config.project_instructions_max_chars
        assert "`project/f0.txt` (2.0 KB)" in out and "… and 3 more" in out
        assert "read-only" in out and "dra-look project/" in out
        # After the Rules, before the scheduled-run contract.
        prompt = get_system_prompt(project={"name": "P", "instructions": "hi", "files": []},
                                   scheduled_task={"name": "T"})
        assert prompt.index("## Rules") < prompt.index("## Project 「P」") < prompt.index("## Scheduled Task Run")
        assert "### Project files" not in prompt  # no files → no file block


# ── Sandbox side: bundle install, snapshot + scan exclusion ────────────────


class _FakeSbx:
    """Runs the install script for real, with /home/user and /tmp mapped
    into a temp dir."""

    def __init__(self, root):
        self.root = root
        self.home = os.path.join(root, "home")
        self.tmp = os.path.join(root, "tmp")
        os.makedirs(self.home)
        os.makedirs(self.tmp)
        sbx = self

        class Files:
            def write(self, path, fh):
                with open(sbx._map(path), "wb") as out:
                    out.write(fh.read())

        class Commands:
            def run(self, cmd, timeout=None):
                r = subprocess.run(["bash", "-c", sbx._map(cmd)], capture_output=True, text=True)
                if r.returncode:
                    raise RuntimeError(r.stderr)
                return types.SimpleNamespace(stdout=r.stdout, stderr=r.stderr)

        self.files = Files()
        self.commands = Commands()

    def _map(self, text):
        # One pass, not chained .replace() calls: a Linux pytest tmp_path
        # starts with /tmp/, so replacing /home/user first would insert a
        # path that the second replace rewrites again (…/sbx/tmp/…/sbx/home).
        return re.sub(
            r"/home/user|/tmp/",
            lambda m: self.home if m.group() == "/home/user" else self.tmp + "/",
            text,
        )


class TestSandboxSide:
    @pytest.mark.asyncio
    async def test_install_bundle_replaces_and_locks(self, tmp_path):
        from sandbox.sandbox_manager import SharedSandboxContext
        sbx = _FakeSbx(str(tmp_path / "sbx"))
        # A previous (read-only) mirror with a file since removed from the project.
        old = os.path.join(sbx.home, "project")
        os.makedirs(old)
        open(os.path.join(old, "removed.txt"), "w").write("old")
        os.chmod(os.path.join(old, "removed.txt"), 0o444)
        os.chmod(old, 0o555)
        bundle = str(tmp_path / "b.zip")
        with zipfile.ZipFile(bundle, "w") as z:
            z.writestr("a.csv", "1,2")
        ctx = SharedSandboxContext()
        ctx.sbx = sbx

        async def ensure():
            return sbx
        ctx.ensure_sandbox = ensure
        assert await ctx.install_project_bundle(bundle) is True
        assert sorted(os.listdir(old)) == ["a.csv"]
        assert not os.access(old, os.W_OK)
        assert ctx.excluded_root_dirs == {"project"}
        os.chmod(old, 0o755)  # let tmp_path clean up

    @pytest.mark.asyncio
    async def test_install_failure_is_soft(self, tmp_path):
        from sandbox.sandbox_manager import SharedSandboxContext
        ctx = SharedSandboxContext()

        async def ensure():
            raise RuntimeError("sandbox down")
        ctx.ensure_sandbox = ensure
        with pytest.raises(RuntimeError):
            await ctx.install_project_bundle(str(tmp_path / "missing.zip"))
        sbx = _FakeSbx(str(tmp_path / "sbx"))

        async def ensure_ok():
            return sbx
        ctx.ensure_sandbox = ensure_ok
        assert await ctx.install_project_bundle(str(tmp_path / "missing.zip")) is False
        assert ctx.excluded_root_dirs == set()

    def _run_snapshot(self, tmp_path, exclude):
        from sandbox import sandbox_manager
        from sandbox.sandbox_manager import _snapshot_create_script
        root = tmp_path / "home"
        for rel in ("project/a.csv", "src/project/keep.py", "outputs/r.md"):
            (root / rel).parent.mkdir(parents=True, exist_ok=True)
            (root / rel).write_text("x")
        script = _snapshot_create_script(exclude)
        body = script.split("<<'PYEOF'", 1)[1].rsplit("PYEOF", 1)[0]
        body = body.replace("'/home/user'", repr(str(root))).replace(
            repr(sandbox_manager.SNAPSHOT_ZIP_PATH), repr(str(tmp_path / "s.zip")))
        r = subprocess.run(["python3", "-c", body], capture_output=True, text=True, check=True)
        manifest = json.loads(r.stdout.split("SNAPSHOT_MANIFEST_JSON:", 1)[1])
        return set(manifest["files"]), set(zipfile.ZipFile(tmp_path / "s.zip").namelist())

    def test_snapshot_excludes_root_project_only(self, tmp_path):
        files, members = self._run_snapshot(tmp_path, {"project"})
        assert "project/a.csv" not in files and "project/a.csv" not in members
        assert "src/project/keep.py" in files and "src/project/keep.py" in members

    def test_snapshot_keeps_project_dir_without_a_mirror(self, tmp_path):
        # A conversation not in a project may have its own project/ — keep it.
        files, _ = self._run_snapshot(tmp_path, ())
        assert "project/a.csv" in files

    def test_live_tree_hides_the_mirror(self):
        from agent.agent_loop import AgentLoop
        loop = AgentLoop.__new__(AgentLoop)
        loop.ctx = types.SimpleNamespace(excluded_root_dirs=set())
        tree = {"project/a.csv": [1, 1], "src/project/x": [1, 1], "outputs/r.md": [1, 1]}
        assert loop._without_managed_dirs(tree) == tree
        loop.ctx.excluded_root_dirs = {"project"}
        assert set(loop._without_managed_dirs(tree)) == {"src/project/x", "outputs/r.md"}

    @pytest.mark.asyncio
    async def test_prepare_notes_a_failed_install(self):
        from agent.agent_loop import AgentLoop
        from agent.prompts import PROJECT_FILES_MISSING_NOTE
        loop = AgentLoop.__new__(AgentLoop)
        calls = []

        class Ctx:
            async def initialize_workspace(self, q):
                calls.append("init")

            async def install_project_bundle(self, path):
                calls.append(("install", path))
                return False

            async def start_deliverable_uploads(self):
                calls.append("uploads")

        loop.ctx = Ctx()
        loop.dctx = types.SimpleNamespace(set_restore_key=lambda k: None)
        loop.desktop_restore_key = None
        loop.restore_snapshot_key = None
        loop.prior_files = None
        loop.file_name = None
        loop.user_question = "q"
        loop.project_bundle = "/x/b.zip"
        loop.memory = None
        loop.skills = None
        loop.conversation_id = None
        loop.messages = [{"role": "system", "content": "s"}, {"role": "user", "content": "q"}]
        loop._turn_head_len = 2

        async def prime():
            calls.append("prime")
        loop._prime_todo_baseline = prime
        await loop.prepare()
        assert calls == ["init", ("install", "/x/b.zip"), "prime", "uploads"]
        assert loop.messages[1]["content"].endswith(
            PROJECT_FILES_MISSING_NOTE.format(dir=config.sandbox_project_dir))


# ── Phase 2: outputs → project files, tasks, project search ───────────────


def _oss_url(name: str) -> str:
    from urllib.parse import quote
    return f"https://{_main()._own_oss_host()}/files/{quote(name)}"


@pytest_asyncio.fixture
async def out_env(env, monkeypatch):
    dl = env / "dl"
    dl.mkdir()
    monkeypatch.setattr(projects.config, "file_path", f"{dl}/")
    return dl


def _output(dl, local_name: str, data: bytes) -> str:
    (dl / local_name).write_bytes(data)
    return _oss_url(local_name)


async def _turn(conv_id, files: dict, question="q"):
    await db_mod.add_message(conv_id, "user", question)
    await db_mod.add_message(conv_id, "assistant", "a", files_url=json.dumps(files))


async def _add(mod, pid, conv_id, path, url, uid, on_conflict="ask"):
    return await mod.output_to_project_endpoint(pid, mod.OutputToProjectRequest(
        conversation_id=conv_id, path=path, url=url, on_conflict=on_conflict), (uid, "u"))


class TestOutputs:
    @pytest.mark.asyncio
    async def test_list_newest_version_per_path(self, out_env):
        mod = _main()
        uid = await _user("a")
        p = await _project(mod, uid)
        conv = await db_mod.create_conversation(title="调研", user_id=uid, project_id=p["id"])
        other = await db_mod.create_conversation(title="无关", user_id=uid)
        u1 = _output(out_env, "1_outputs_report.md", b"v1")
        await _turn(conv["id"], {"outputs/report.md": u1, "temp/x.txt": _oss_url("1_temp_x.txt")})
        u3 = _output(out_env, "3_outputs_report.md", b"v2!!")
        u4 = _oss_url("4_outputs_data.csv")  # no host copy
        await _turn(conv["id"], {"outputs/report.md": u3, "outputs/data.csv": u4})
        await _turn(other["id"], {"outputs/elsewhere.md": _output(out_env, "9_e.md", b"e")})

        out = await mod.project_outputs_endpoint(p["id"], (uid, "a"))
        by_path = {o["path"]: o for o in out["outputs"]}
        assert set(by_path) == {"outputs/report.md", "outputs/data.csv"}  # temp/ and other conv out
        rep = by_path["outputs/report.md"]
        assert rep["url"] == u3 and rep["versions"] == 2 and rep["turn"] == 1
        assert rep["size"] == 4 and rep["title"] == "调研" and rep["project_file"] is None
        assert by_path["outputs/data.csv"]["size"] is None
        with pytest.raises(HTTPException) as e:
            await mod.project_outputs_endpoint(p["id"], (await _user("b"), "b"))
        assert e.value.status_code == 404

    @pytest.mark.asyncio
    async def test_add_update_and_prompt_origin(self, out_env):
        mod = _main()
        uid = await _user("a")
        p = await _project(mod, uid)
        conv = await db_mod.create_conversation(title="第一轮 调研", user_id=uid, project_id=p["id"])
        u1 = _output(out_env, "1_outputs_report.md", b"first")
        await _turn(conv["id"], {"outputs/report.md": u1})

        res = await _add(mod, p["id"], conv["id"], "outputs/report.md", u1, uid)
        assert res["updated"] is False and res["replaced"] is False
        [f] = res["project"]["files"]
        assert f["name"] == "report.md" and f["size"] == 5
        assert f["source"] == {"conversation_id": conv["id"], "path": "outputs/report.md",
                               "title": "第一轮 调研", "has_newer": False, "latest_url": None}
        out = await mod.project_outputs_endpoint(p["id"], (uid, "a"))
        assert out["outputs"][0]["project_file"] == {"id": f["id"], "name": "report.md", "current": True}
        info, bundle = await mod._project_context(await db_mod.get_conversation(conv["id"]))
        with zipfile.ZipFile(bundle) as zf:
            assert zf.read("report.md") == b"first"
        from agent.prompts import _project_section
        assert "report.md` (5 B) — output of an earlier conversation 「第一轮 调研」" in _project_section(info)

        # The conversation writes a new version → the copy is stale.
        u2 = _output(out_env, "2_outputs_report.md", b"second!")
        await _turn(conv["id"], {"outputs/report.md": u2})
        [f] = (await mod.get_project_endpoint(p["id"], (uid, "a")))["project"]["files"]
        assert f["source"]["has_newer"] is True and f["source"]["latest_url"] == u2
        out = await mod.project_outputs_endpoint(p["id"], (uid, "a"))
        assert out["outputs"][0]["project_file"]["current"] is False
        res = await _add(mod, p["id"], conv["id"], "outputs/report.md", u2, uid)
        assert res["updated"] is True
        [f] = res["project"]["files"]
        assert f["size"] == 7 and f["source"]["has_newer"] is False
        stored = os.listdir(os.path.join(config.project_files_path, p["id"]))
        assert len(stored) == 1  # the old copy was removed from disk

    @pytest.mark.asyncio
    async def test_url_must_be_this_conversations_output(self, out_env):
        mod = _main()
        a, b = await _user("a"), await _user("b")
        p = await _project(mod, a)
        conv = await db_mod.create_conversation(user_id=a, project_id=p["id"])
        mine = await db_mod.create_conversation(user_id=a)
        theirs = await db_mod.create_conversation(user_id=b)
        u_conv = _output(out_env, "1_outputs_r.md", b"r")
        u_mine = _output(out_env, "2_outputs_s.md", b"s")
        u_theirs = _output(out_env, "3_outputs_t.md", b"secret of b")
        _output(out_env, "4_unlisted.md", b"never produced")
        await _turn(conv["id"], {"outputs/r.md": u_conv})
        await _turn(mine["id"], {"outputs/s.md": u_mine})
        await _turn(theirs["id"], {"outputs/t.md": u_theirs})

        for conv_id, path, url in (
            (conv["id"], "outputs/r.md", _oss_url("4_unlisted.md")),      # a real host file, not produced here
            (conv["id"], "outputs/r.md", "https://evil.example/files/1_outputs_r.md"),
            (conv["id"], "outputs/s.md", u_mine),                          # another conversation's output
            (conv["id"], "outputs/r.md", u_mine),
        ):
            with pytest.raises(HTTPException) as e:
                await _add(mod, p["id"], conv_id, path, url, a)
            assert e.value.status_code == 404, (path, url)
        # Someone else's conversation, or someone else's project.
        with pytest.raises(HTTPException) as e:
            await _add(mod, p["id"], theirs["id"], "outputs/t.md", u_theirs, a)
        assert e.value.status_code == 404
        with pytest.raises(HTTPException) as e:
            await _add(mod, p["id"], conv["id"], "outputs/r.md", u_conv, b)
        assert e.value.status_code == 404
        # The API key reaches neither: a's project must not receive b's output.
        with pytest.raises(HTTPException) as e:
            await mod.output_to_project_endpoint(p["id"], mod.OutputToProjectRequest(
                conversation_id=theirs["id"], path="outputs/t.md", url=u_theirs), ("api", "api"))
        assert e.value.status_code == 404
        # A conversation outside the project can still contribute (it is not moved).
        res = await _add(mod, p["id"], mine["id"], "outputs/s.md", u_mine, a)
        assert [f["name"] for f in res["project"]["files"]] == ["s.md"]
        assert (await db_mod.get_conversation(mine["id"]))["project_id"] is None
        assert (await mod.get_project_endpoint(p["id"], (a, "a")))["project"]["files"][0]["size"] == 1

    @pytest.mark.asyncio
    async def test_name_conflicts(self, out_env):
        mod = _main()
        uid = await _user("a")
        p = await _project(mod, uid)
        conv = await db_mod.create_conversation(user_id=uid, project_id=p["id"])
        u = _output(out_env, "1_outputs_report.md", b"generated")
        await _turn(conv["id"], {"outputs/report.md": u})
        await mod.upload_project_files(p["id"], [_upload("report.md", b"uploaded")], (uid, "a"))

        with pytest.raises(HTTPException) as e:
            await _add(mod, p["id"], conv["id"], "outputs/report.md", u, uid)
        assert e.value.status_code == 409 and "report.md" in e.value.detail
        res = await _add(mod, p["id"], conv["id"], "outputs/report.md", u, uid, "rename")
        names = {f["name"]: f for f in res["project"]["files"]}
        assert set(names) == {"report.md", "report (2).md"}
        assert names["report.md"]["source"] is None and names["report (2).md"]["source"]
        # Re-adding the same output updates the renamed copy, no new conflict.
        res = await _add(mod, p["id"], conv["id"], "outputs/report.md", u, uid)
        assert res["updated"] and len(res["project"]["files"]) == 2

        # replace: a second project, the upload is overwritten with provenance.
        p2 = await _project(mod, uid, "二")
        await mod.upload_project_files(p2["id"], [_upload("report.md", b"uploaded")], (uid, "a"))
        res = await _add(mod, p2["id"], conv["id"], "outputs/report.md", u, uid, "replace")
        [f] = res["project"]["files"]
        assert res["replaced"] is True and f["size"] == len(b"generated") and f["source"]
        # Uploading over a copied output clears its provenance.
        out = await mod.upload_project_files(p2["id"], [_upload("report.md", b"mine")], (uid, "a"))
        assert out["project"]["files"][0]["source"] is None
        with pytest.raises(HTTPException) as e:
            await _add(mod, p["id"], conv["id"], "outputs/report.md", u, uid, "bogus")
        assert e.value.status_code == 400

    @pytest.mark.asyncio
    async def test_caps(self, out_env, monkeypatch):
        mod = _main()
        uid = await _user("a")
        p = await _project(mod, uid)
        conv = await db_mod.create_conversation(user_id=uid, project_id=p["id"])
        big = _output(out_env, "1_outputs_big.bin", b"x" * 100)
        small = _output(out_env, "2_outputs_small.txt", b"y" * 10)
        await _turn(conv["id"], {"outputs/big.bin": big, "outputs/small.txt": small})
        monkeypatch.setattr(projects.config, "project_file_max_bytes", 50)
        with pytest.raises(HTTPException) as e:
            await _add(mod, p["id"], conv["id"], "outputs/big.bin", big, uid)
        assert e.value.status_code == 413
        monkeypatch.setattr(projects.config, "project_file_max_bytes", 1000)
        monkeypatch.setattr(projects.config, "project_total_max_bytes", 105)
        await _add(mod, p["id"], conv["id"], "outputs/big.bin", big, uid)
        with pytest.raises(HTTPException) as e:
            await _add(mod, p["id"], conv["id"], "outputs/small.txt", small, uid)
        assert e.value.status_code == 413
        monkeypatch.setattr(projects.config, "project_total_max_bytes", 10_000)
        monkeypatch.setattr(projects.config, "project_max_files", 1)
        with pytest.raises(HTTPException) as e:
            await _add(mod, p["id"], conv["id"], "outputs/small.txt", small, uid)
        assert e.value.status_code == 400
        # Updating the one file already there is not a new file.
        assert (await _add(mod, p["id"], conv["id"], "outputs/big.bin", big, uid))["updated"]

    @pytest.mark.asyncio
    async def test_oss_fallback_and_redaction(self, out_env, monkeypatch):
        from core import config as cfg_mod
        mod = _main()
        uid = await _user("a")
        p = await _project(mod, uid)
        conv = await db_mod.create_conversation(user_id=uid, project_id=p["id"])
        secret = "sk-live-proj2-ABCDEFGH123456"
        url = _oss_url("7_outputs_notes.txt")  # no host copy → OSS by key
        await _turn(conv["id"], {"outputs/notes.txt": url})
        asked = []

        class _Obj:
            def __init__(self, data):
                self.data, self.content_length = data, len(data)

            def read(self):
                return self.data

        class _Bucket:
            def head_object(self, key):
                asked.append(key)
                return _Obj(f"key={secret}".encode())

            def get_object(self, key):
                asked.append(key)
                return _Obj(f"key={secret}".encode())

        monkeypatch.setattr(projects, "_cloud_enabled", lambda: True)
        monkeypatch.setattr(projects, "_oss_bucket", lambda: _Bucket())
        cfg_mod.register_runtime_secret(secret)
        try:
            res = await _add(mod, p["id"], conv["id"], "outputs/notes.txt", url, uid)
        finally:
            cfg_mod.unregister_runtime_secret(secret)
        assert asked == ["files/7_outputs_notes.txt", "files/7_outputs_notes.txt"]
        f = res["project"]["files"][0]
        path = os.path.join(config.project_files_path, p["id"],
                            next(n for n in os.listdir(os.path.join(config.project_files_path, p["id"]))))
        data = open(path, "rb").read()
        assert secret.encode() not in data and data.startswith(b"key=")
        assert f["size"] == len(data)
        # Neither a host copy nor cloud storage → the output is gone.
        monkeypatch.setattr(projects, "_cloud_enabled", lambda: False)
        with pytest.raises(HTTPException) as e:
            await _add(mod, p["id"], conv["id"], "outputs/notes.txt", url, uid)
        assert e.value.status_code == 404

    def test_object_name_only_for_our_files(self):
        mod = _main()
        assert mod._output_object_name(_oss_url("1_outputs_a b.md")) == "1_outputs_a b.md"
        for bad in ("https://evil.example/files/x.md", _oss_url("x.md").replace("/files/", "/snap/"),
                    f"https://{mod._own_oss_host()}/files/..%2F..%2Fetc%2Fpasswd",
                    f"https://{mod._own_oss_host()}/files/a/b.md", _oss_url(""), None):
            assert mod._output_object_name(bad) is None, bad

    @pytest.mark.asyncio
    async def test_deleting_the_source_conversation_keeps_the_file(self, out_env):
        mod = _main()
        uid = await _user("a")
        p = await _project(mod, uid)
        conv = await db_mod.create_conversation(user_id=uid, project_id=p["id"])
        u = _output(out_env, "1_outputs_r.md", b"r")
        await _turn(conv["id"], {"outputs/r.md": u})
        await _add(mod, p["id"], conv["id"], "outputs/r.md", u, uid)
        await db_mod.delete_conversation(conv["id"])
        [f] = (await mod.get_project_endpoint(p["id"], (uid, "a")))["project"]["files"]
        assert f["name"] == "r.md" and f["source"] is None
        info, _ = await mod._project_context(
            await db_mod.create_conversation(user_id=uid, project_id=p["id"]))
        assert info["files"] == [{"name": "r.md", "size": 1, "source_title": None}]


class TestProjectScopedTasksAndSearch:
    @pytest.fixture(autouse=True)
    def _scheduler(self):
        from features import scheduler as sched
        sched.set_scheduler(sched.TaskScheduler(_main()._launch_scheduled_turn))
        yield
        sched.set_scheduler(None)

    def _body(self, mod, **kw):
        return mod.ScheduledTaskCreate(name="周报", prompt="总结", schedule={"type": "daily", "time": "08:00"},
                                       timezone="UTC", **kw)

    @pytest.mark.asyncio
    async def test_task_project_validation_and_filter(self, env):
        mod = _main()
        a, b = await _user("a"), await _user("b")
        p = await _project(mod, a)
        pb = await _project(mod, b, "b 的")
        t = (await mod.create_scheduled_task_endpoint(self._body(mod, project_id=p["id"]), (a, "a")))["task"]
        plain = (await mod.create_scheduled_task_endpoint(self._body(mod), (a, "a")))["task"]
        assert t["project_id"] == p["id"] and plain["project_id"] is None
        with pytest.raises(HTTPException) as e:
            await mod.create_scheduled_task_endpoint(self._body(mod, project_id=pb["id"]), (a, "a"))
        assert e.value.status_code == 404
        listed = await mod.list_scheduled_tasks_endpoint((a, "a"), project_id=p["id"])
        assert [x["id"] for x in listed["tasks"]] == [t["id"]]
        with pytest.raises(HTTPException):
            await mod.list_scheduled_tasks_endpoint((a, "a"), project_id=pb["id"])
        # PATCH: absent leaves it, explicit null moves the task out.
        upd = (await mod.update_scheduled_task_endpoint(t["id"], mod.ScheduledTaskUpdate(name="改名"), (a, "a")))["task"]
        assert upd["project_id"] == p["id"]
        upd = (await mod.update_scheduled_task_endpoint(
            t["id"], mod.ScheduledTaskUpdate(project_id=None), (a, "a")))["task"]
        assert upd["project_id"] is None
        with pytest.raises(HTTPException):
            await mod.update_scheduled_task_endpoint(t["id"], mod.ScheduledTaskUpdate(project_id=pb["id"]), (a, "a"))
        # Deleting the project unlinks its tasks.
        await mod.update_scheduled_task_endpoint(t["id"], mod.ScheduledTaskUpdate(project_id=p["id"]), (a, "a"))
        await mod.delete_project_endpoint(p["id"], (a, "a"))
        assert (await db_mod.get_scheduled_task(t["id"]))["project_id"] is None

    @pytest.mark.asyncio
    async def test_fire_files_the_conversation_and_continue_follows(self, env, monkeypatch):
        mod = _main()
        uid = await _user("a")
        p = await _project(mod, uid)
        started = []

        async def fake_start(task, conv, mode, tz):
            started.append(conv)
            return "run"

        monkeypatch.setattr(tasks, "_start_scheduled_run", fake_start)
        t = (await mod.create_scheduled_task_endpoint(
            self._body(mod, project_id=p["id"], conversation_mode="continue"), (uid, "a")))["task"]
        conv_id, run = await mod._launch_scheduled_turn(await db_mod.get_scheduled_task(t["id"]), "manual")
        assert run == "run" and started[0]["project_id"] == p["id"]
        assert (await db_mod.get_conversation(conv_id))["project_id"] == p["id"]
        # Moving a continue task moves its one conversation with it.
        await mod.update_scheduled_task_endpoint(t["id"], mod.ScheduledTaskUpdate(project_id=None), (uid, "a"))
        assert (await db_mod.get_conversation(conv_id))["project_id"] is None
        p2 = await _project(mod, uid, "二")
        await mod.update_scheduled_task_endpoint(t["id"], mod.ScheduledTaskUpdate(project_id=p2["id"]), (uid, "a"))
        assert (await db_mod.get_conversation(conv_id))["project_id"] == p2["id"]
        # A project that vanished (or changed hands) is not used at fire time.
        task = {**await db_mod.get_scheduled_task(t["id"]), "conversation_mode": "new",
                "project_id": (await _project(mod, await _user("b"), "b"))["id"]}
        conv_id, _ = await mod._launch_scheduled_turn(task, "manual")
        assert (await db_mod.get_conversation(conv_id))["project_id"] is None

    @pytest.mark.asyncio
    async def test_search_within_project(self, env):
        mod = _main()
        a, b = await _user("a"), await _user("b")
        p = await _project(mod, a)
        inside = await db_mod.create_conversation(title="内部", user_id=a, project_id=p["id"])
        outside = await db_mod.create_conversation(title="外部", user_id=a)
        for c in (inside, outside):
            await _turn(c["id"], {}, question="量子纠错的最新进展")
        all_hits = (await mod.search_conversations_endpoint("量子纠错", 30, (a, "a")))["results"]
        assert {r["conversation_id"] for r in all_hits} == {inside["id"], outside["id"]}
        scoped = (await mod.search_conversations_endpoint("量子纠错", 30, (a, "a"), project_id=p["id"]))["results"]
        assert [r["conversation_id"] for r in scoped] == [inside["id"]]
        with pytest.raises(HTTPException) as e:
            await mod.search_conversations_endpoint("量子纠错", 30, (b, "b"), project_id=p["id"])
        assert e.value.status_code == 404
