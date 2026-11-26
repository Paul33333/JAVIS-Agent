"""e2b workspaces that stay alive between turns (e2b_persist.py, javis.md
§P3.27): the key, resuming with this turn's network rules, pausing with the
turn-end cleanup, the listing, AgentLoop's wiring, the restore state, and
what deleting a conversation does."""

import json
from unittest.mock import AsyncMock, MagicMock

import pytest

from agent.agent_loop import AgentLoop
from core.config import config
from sandbox import e2b_persist, sandbox_manager as sm

KEY_A = "e2b-test-key-001"      # conftest's e2b_api_keys


@pytest.fixture(autouse=True)
def _no_holders(monkeypatch):
    monkeypatch.setattr(e2b_persist, "_holds", {})
    monkeypatch.setattr(e2b_persist, "_pausers", {})
    monkeypatch.setattr(e2b_persist, "_bound", {})


@pytest.fixture
def pause_on(monkeypatch):
    monkeypatch.setattr(e2b_persist.config, "e2b_persist", "pause")
    monkeypatch.setattr(sm.config, "e2b_persist", "pause")


class TestKey:
    def test_round_trip_and_owner_key(self):
        key = e2b_persist.make_key("conv1", "iabc123", KEY_A)
        assert e2b_persist.is_key(key) and key.startswith("e2bsbx/conv1/iabc123/")
        conv, sid, fp = e2b_persist.parse_key(key)
        assert (conv, sid) == ("conv1", "iabc123") and fp == e2b_persist.fingerprint(KEY_A)
        assert KEY_A not in key
        assert e2b_persist.api_key_for(fp) == KEY_A
        assert e2b_persist.api_key_for("0" * 12) is None
        for bad in ("local/conv1/1.zip", "snapshots/conv1/1.zip", "e2bsbx/conv1/x", None, 3):
            assert e2b_persist.parse_key(bad) is None

    def test_enabled_only_on_e2b_with_pause(self, monkeypatch, pause_on):
        from sandbox import docker_sandbox
        monkeypatch.setattr(docker_sandbox, "enabled", lambda: False)
        assert e2b_persist.enabled()
        monkeypatch.setattr(e2b_persist.config, "e2b_persist", "snapshot")
        assert not e2b_persist.enabled()
        monkeypatch.setattr(e2b_persist.config, "e2b_persist", "pause")
        monkeypatch.setattr(docker_sandbox, "enabled", lambda: True)
        assert not e2b_persist.enabled()

    def test_resume_reboots_a_sandbox_paused_while_unresponsive(self, monkeypatch):
        calls = []

        class FakeSandbox:
            @staticmethod
            def connect(sid, api_key, timeout, on_resume="restore"):
                calls.append(on_resume)
                if on_resume == "restore":
                    raise RuntimeError("409: sandbox_snapshot_guest_agent_unresponsive")
                return "sbx"
        import e2b_code_interpreter
        monkeypatch.setattr(e2b_code_interpreter, "Sandbox", FakeSandbox)
        assert e2b_persist.resume("i1", KEY_A, 60) == "sbx" and calls == ["restore", "reboot"]

    def test_cleanup_script_spares_itself_and_takes_mirror_names(self):
        s = e2b_persist.TURN_END_CLEANUP
        assert '[ "$p" = "$me" ] && continue' in s and '[ "$p" = "$PPID" ] && continue' in s
        assert "find /tmp -mindepth 1 -maxdepth 1 -user" in s and 'for d in "$@"' in s
        assert "*/*) continue" in s          # a mirror name is one path component


def _ctx(persist_key=None):
    ctx = sm.SharedSandboxContext()
    ctx.persistent = True
    ctx.persist_key = persist_key
    ctx.conversation_id = "conv1"
    return ctx


class TestResume:
    @pytest.mark.asyncio
    async def test_resume_applies_this_turns_rules_even_empty(self, monkeypatch, pause_on):
        sbx = MagicMock(sandbox_id="isbx1")
        monkeypatch.setattr(e2b_persist, "resume", lambda sid, key, timeout: sbx)
        monkeypatch.setattr(sm.sandbox_secrets, "ensure_secrets", lambda: None)
        ctx = _ctx(e2b_persist.make_key("conv1", "isbx1", KEY_A))
        assert await ctx.ensure_sandbox() is sbx
        assert ctx.api_key == KEY_A and not ctx.workspace_lost
        sbx.update_network.assert_called_once_with({"rules": {}})     # the last turn's rules are gone
        sm.unregister_sandbox("isbx1")

    @pytest.mark.asyncio
    async def test_rules_that_cannot_be_replaced_stop_the_turn(self, monkeypatch, pause_on):
        sbx = MagicMock(sandbox_id="isbx1")
        sbx.update_network.side_effect = RuntimeError("503")
        monkeypatch.setattr(e2b_persist, "resume", lambda sid, key, timeout: sbx)
        monkeypatch.setattr(sm.sandbox_secrets, "ensure_secrets", lambda: None)
        ctx = _ctx(e2b_persist.make_key("conv1", "isbx1", KEY_A))
        with pytest.raises(RuntimeError, match="network rules"):
            await ctx.ensure_sandbox()
        sm.unregister_sandbox("isbx1")

    @pytest.mark.asyncio
    async def test_a_lost_sandbox_means_a_new_paused_on_timeout_one(self, monkeypatch, pause_on):
        def gone(sid, key, timeout):
            raise RuntimeError("404: sandbox not found")
        monkeypatch.setattr(e2b_persist, "resume", gone)
        monkeypatch.setattr(sm.sandbox_secrets, "ensure_secrets", lambda: None)
        created = {}

        def create(**kw):
            created.update(kw)
            return MagicMock(sandbox_id="inew")
        monkeypatch.setattr(sm, "_create_code_sandbox", create)
        ctx = _ctx(e2b_persist.make_key("conv1", "igone", KEY_A))
        sbx = await ctx.ensure_sandbox()
        assert sbx.sandbox_id == "inew" and ctx.workspace_lost
        assert created["lifecycle"] == {"on_timeout": "pause"}
        assert created["metadata"] == {"app": "javis", "deployment": "unknown", "conversation": "conv1",
                                       "template": config.e2b_template_version}
        assert created["envs"]["SSL_CERT_FILE"] == sm.sandbox_secrets.SYSTEM_CA_BUNDLE
        assert ctx.persist_key_now().startswith("e2bsbx/conv1/inew/")
        sm.unregister_sandbox("inew")


class TestTurnEnd:
    @pytest.mark.asyncio
    async def test_cleanup_then_pause_never_kill(self, pause_on):
        ctx = _ctx()
        sbx = MagicMock(sandbox_id="isbx1")
        ctx.sbx, ctx.sandbox_id = sbx, "isbx1"
        ctx.excluded_root_dirs = {"memories", "skills"}
        await ctx.cleanup()
        cmd = sbx.commands.run.call_args.args[0]
        assert cmd.startswith("bash -c ") and cmd.endswith("cleanup memories skills")
        sbx.pause.assert_called_once()
        sbx.kill.assert_not_called()
        assert ctx.sbx is None

    @pytest.mark.asyncio
    async def test_a_refused_pause_falls_back_to_the_timeout(self, monkeypatch, pause_on):
        monkeypatch.setattr(sm.asyncio, "sleep", AsyncMock())
        ctx = _ctx()
        sbx = MagicMock(sandbox_id="isbx1")
        sbx.pause.side_effect = RuntimeError("503 busy")
        ctx.sbx, ctx.sandbox_id = sbx, "isbx1"
        await ctx.cleanup()
        assert sbx.pause.call_count == 2
        sbx.set_timeout.assert_called_once_with(60)
        sbx.kill.assert_not_called()

    @pytest.mark.asyncio
    async def test_not_persistent_still_kills(self):
        ctx = sm.SharedSandboxContext()
        sbx = MagicMock(sandbox_id="isbx2")
        ctx.sbx, ctx.sandbox_id = sbx, "isbx2"
        await ctx.cleanup()
        sbx.kill.assert_called_once()
        sbx.pause.assert_not_called()

    @pytest.mark.asyncio
    async def test_listing_without_a_zip(self, pause_on):
        ctx = _ctx()
        sbx = MagicMock(sandbox_id="isbx1")
        manifest = {"files": {"a.md": [1.0, 3]}, "total_files": 1, "zip_size": 0}
        sbx.commands.run.return_value = MagicMock(stdout="x\nSNAPSHOT_MANIFEST_JSON:" + json.dumps(manifest))
        ctx.sbx, ctx.sandbox_id = sbx, "isbx1"
        ctx.excluded_root_dirs = {"skills"}
        assert await ctx.snapshot_workspace("ignored") == manifest
        script = sbx.commands.run.call_args.args[0]
        assert "LIST_ONLY = True" in script and '"skills"' in script

    def test_list_only_script_never_zips(self):
        script = sm._snapshot_create_script(list_only=True)
        assert "LIST_ONLY = True" in script
        assert "LIST_ONLY = False" in sm._snapshot_create_script()


class TestLoop:
    def test_persistent_only_for_a_stored_conversation_turn(self, monkeypatch, pause_on, sample_history):
        from sandbox import docker_sandbox
        monkeypatch.setattr(docker_sandbox, "enabled", lambda: False)
        key = e2b_persist.make_key("conv1", "isbx1", KEY_A)
        loop = AgentLoop("q", sample_history, conversation_id="conv1", snapshot_cb=AsyncMock(),
                         restore_snapshot_key=key)
        assert loop.ctx.persistent and loop.ctx.persist_key == key and not loop._saves_workspace()
        assert not AgentLoop("q", sample_history, conversation_id="conv1").ctx.persistent    # no snapshot_cb
        assert not AgentLoop("q", sample_history, snapshot_cb=AsyncMock()).ctx.persistent    # no conversation

    @pytest.mark.asyncio
    async def test_turn_end_stores_the_sandbox_key_and_listing(self, monkeypatch, pause_on, sample_history):
        from sandbox import docker_sandbox
        monkeypatch.setattr(docker_sandbox, "enabled", lambda: False)
        cb = AsyncMock()
        loop = AgentLoop("q", sample_history, conversation_id="conv1", snapshot_cb=cb)
        loop.ctx.sbx, loop.ctx.sandbox_id, loop.ctx.api_key = MagicMock(), "isbx1", KEY_A
        loop.ctx.snapshot_workspace = AsyncMock(return_value={"files": {}, "total_files": 0})
        await loop._record_local_workspace()
        key, manifest = cb.await_args.args
        assert e2b_persist.parse_key(key)[:2] == ("conv1", "isbx1") and manifest["total_files"] == 0


class TestServer:
    def test_restore_state_reads_an_e2b_key_only_with_pause_on(self, monkeypatch, pause_on):
        from routers import research
        from sandbox import docker_sandbox
        monkeypatch.setattr(docker_sandbox, "enabled", lambda: False)
        key = e2b_persist.make_key("conv1", "isbx1", KEY_A)
        conv = {"id": "conv1", "snapshot_keys": json.dumps([key]),
                "snapshot_manifest": json.dumps({"files": {"a": [1, 1]}})}
        got_key, manifest, overlay = research._snapshot_restore_state(conv)
        assert got_key == key and manifest["files"] == {"a": [1, 1]} and overlay is None
        monkeypatch.setattr(e2b_persist.config, "e2b_persist", "snapshot")
        assert research._snapshot_restore_state(conv) == (None, None, None)

    @pytest.mark.asyncio
    async def test_rotation_deletes_nothing(self, monkeypatch):
        deleted = []
        monkeypatch.setattr(sm, "_cloud_enabled", lambda: True)
        monkeypatch.setattr(sm, "_delete_object", lambda key: deleted.append(key))
        assert await sm.delete_snapshot_object(e2b_persist.make_key("conv1", "isbx1", KEY_A))
        assert deleted == []

    def test_docker_does_not_import_an_e2b_key(self):
        from sandbox import docker_sandbox
        key = e2b_persist.make_key("conv1", "isbx1", KEY_A)
        assert docker_sandbox.cloud_snapshot_key({"snapshot_keys": json.dumps([key])}) is None

    @pytest.mark.asyncio
    async def test_deleting_a_conversation_kills_each_sandbox_once(self, tmp_db, monkeypatch):
        from routers import conversations
        killed = []
        monkeypatch.setattr(e2b_persist, "kill", lambda key: killed.append(e2b_persist.parse_key(key)[1]))
        keys = [e2b_persist.make_key("conv1", "isbx1", KEY_A), e2b_persist.make_key("conv1", "isbx1", KEY_A),
                e2b_persist.make_key("conv1", "iold", KEY_A), "snapshots/conv1/1.zip"]
        conv = {"id": "conv1", "snapshot_keys": json.dumps(keys), "desktop_snapshot_keys": "[]"}
        monkeypatch.setattr(conversations, "delete_snapshot_object", AsyncMock())
        await conversations._purge_conversation(conv)
        assert sorted(killed) == ["iold", "isbx1"]


# ── P2: host reads of a paused workspace ─────────────────────────────────

class _FakeSbx:
    """A sandbox whose workspace is a dict {rel: bytes}."""

    def __init__(self, sid, files=None):
        self.sandbox_id = sid
        self.files_map = dict(files or {})
        self.paused = 0
        self.written = {}
        outer = self

        class _Files:
            def read(self, path, format="text"):
                return outer.files_map[path.removeprefix("/home/user/")]

            def write(self, path, data):
                outer.written[path] = data

        class _Cmds:
            def run(self, cmd, timeout=None):
                if "STAT:" in cmd:
                    for r, data in outer.files_map.items():
                        if f" {r} " in cmd:          # the path argument, shell-quoted only when needed
                            return MagicMock(stdout="STAT:" + json.dumps([f"/home/user/{r}", len(data)]))
                    return MagicMock(stdout="")
                if "SNAPSHOT_MANIFEST_JSON" in cmd or "LIST_ONLY" in cmd:
                    files = {r: [1.0, len(d)] for r, d in outer.files_map.items()}
                    return MagicMock(stdout="SNAPSHOT_MANIFEST_JSON:" + json.dumps(
                        {"files": files, "total_files": len(files), "zip_size": 0}))
                return MagicMock(stdout="")

        self.files = _Files()
        self.commands = _Cmds()

    def pause(self):
        self.paused += 1


@pytest.fixture
def paused_ws(monkeypatch, pause_on):
    """conv1's workspace is the paused sandbox isbx1; resume() hands out sbx."""
    from sandbox import docker_sandbox
    monkeypatch.setattr(docker_sandbox, "enabled", lambda: False)
    monkeypatch.setattr(e2b_persist.config, "e2b_host_pause_after", 0)
    sbx = _FakeSbx("isbx1", {"outputs/r.md": b"report", "notes/a.md": b"hello"})
    resumed = []

    def resume(sid, key, timeout):
        resumed.append((sid, timeout))
        return sbx

    async def newest(cid):
        return e2b_persist.make_key(cid, "isbx1", KEY_A) if cid == "conv1" else None
    monkeypatch.setattr(e2b_persist, "resume", resume)
    monkeypatch.setattr(e2b_persist, "newest_key", newest)
    return sbx, resumed


class TestLease:
    @pytest.mark.asyncio
    async def test_resume_read_then_pause_later(self, paused_ws):
        import asyncio
        sbx, resumed = paused_ws
        assert await e2b_persist.read_file("conv1", "outputs/r.md", 100) == b"report"
        assert resumed == [("isbx1", config.e2b_host_read_timeout)]
        await asyncio.sleep(0.05)
        assert sbx.paused == 1 and e2b_persist.holders("isbx1") == 0

    @pytest.mark.asyncio
    async def test_a_running_turns_sandbox_is_used_as_is(self, paused_ws):
        import asyncio
        sbx, resumed = paused_ws
        e2b_persist.hold("isbx1")              # the turn
        e2b_persist.bind("conv1", "isbx1", KEY_A)
        sm.register_sandbox(sbx)
        try:
            assert await e2b_persist.read_file("conv1", "notes/a.md", 100) == b"hello"
            await asyncio.sleep(0.05)
            assert resumed == [] and sbx.paused == 0      # never resumed, never paused under the turn
        finally:
            sm.unregister_sandbox("isbx1")

    @pytest.mark.asyncio
    async def test_a_turn_taking_it_cancels_the_delayed_pause(self, paused_ws, monkeypatch):
        import asyncio
        sbx, _ = paused_ws
        monkeypatch.setattr(e2b_persist.config, "e2b_host_pause_after", 0.2)
        await e2b_persist.read_file("conv1", "notes/a.md", 100)
        e2b_persist.hold("isbx1")              # a turn resumes it before the pause fires
        await asyncio.sleep(0.3)
        assert sbx.paused == 0

    @pytest.mark.asyncio
    async def test_turn_end_leaves_the_pause_to_a_host_read(self, paused_ws):
        ctx = _ctx()
        turn_sbx = MagicMock(sandbox_id="isbx1")
        ctx.sbx, ctx.sandbox_id = turn_sbx, "isbx1"
        e2b_persist.hold("isbx1")              # the turn
        e2b_persist.hold("isbx1")              # a host read still running
        await ctx.cleanup()
        turn_sbx.commands.run.assert_called_once()        # its processes and mirrors still go
        turn_sbx.pause.assert_not_called()                # the read pauses it when done
        assert e2b_persist.holders("isbx1") == 1

    @pytest.mark.asyncio
    async def test_too_large_and_missing(self, paused_ws):
        with pytest.raises(ValueError):
            await e2b_persist.read_file("conv1", "outputs/r.md", 3)
        assert await e2b_persist.read_file("conv1", "nope.md", 100) is None
        with pytest.raises(e2b_persist.NoWorkspace):
            await e2b_persist.read_file("other", "x", 1)


class TestWorkspaceIo:
    @pytest.mark.asyncio
    async def test_e2b_read_list_write(self, paused_ws):
        from sandbox import workspace_io
        sbx, _ = paused_ws
        assert await workspace_io.backend("conv1") == "e2b" and await workspace_io.backend("other") is None
        assert await workspace_io.read("conv1", "outputs/r.md", 100) == b"report"
        assert await workspace_io.stat("conv1", "notes/a.md") == 5
        assert set((await workspace_io.list_files("conv1"))["files"]) == {"outputs/r.md", "notes/a.md"}
        assert await workspace_io.write("conv1", "tasks/t1/outputs/r.md", b"copy")
        assert sbx.written == {"/home/user/tasks/t1/outputs/r.md": b"copy"}
        with pytest.raises(workspace_io.TooLarge):
            await workspace_io.read("conv1", "outputs/r.md", 2)

    @pytest.mark.asyncio
    async def test_a_first_turn_is_found_before_its_key_is_stored(self, paused_ws):
        from sandbox import workspace_io
        sbx, _ = paused_ws
        e2b_persist.bind("mainline", "isbx1", KEY_A)        # no stored key yet
        assert await workspace_io.backend("mainline") == "e2b"
        assert await workspace_io.write("mainline", "tasks/t1/x.md", b"x")

    @pytest.mark.asyncio
    async def test_snapshot_mode_has_no_host_workspace(self, monkeypatch):
        from sandbox import docker_sandbox, workspace_io
        monkeypatch.setattr(docker_sandbox, "enabled", lambda: False)
        monkeypatch.setattr(e2b_persist.config, "e2b_persist", "snapshot")
        assert not workspace_io.available() and await workspace_io.backend("conv1") is None


class TestEndpoints:
    @pytest.mark.asyncio
    async def test_workspace_file_reads_the_sandbox_redacted(self, paused_ws, monkeypatch):
        from routers import files

        async def owned(cid, current):
            return {"id": cid, "snapshot_keys": json.dumps([e2b_persist.make_key(cid, "isbx1", KEY_A)])}
        monkeypatch.setattr(files, "_owned_conversation", owned)
        monkeypatch.setattr(files, "redact_secret_bytes", lambda b: b.replace(b"report", b"[REDACTED]"))
        r = await files.workspace_file("conv1", path="outputs/r.md", download=False, current=("u", "ada"))
        assert r.body == b"[REDACTED]"
        from fastapi import HTTPException
        with pytest.raises(HTTPException) as e:
            await files.workspace_file("conv1", path="missing.md", download=False, current=("u", "ada"))
        assert e.value.status_code == 404

    @pytest.mark.asyncio
    async def test_archive_is_built_redacted(self, paused_ws, monkeypatch, tmp_path):
        import zipfile

        from routers import files

        async def owned(cid, current):
            return {"id": cid, "snapshot_keys": json.dumps([e2b_persist.make_key(cid, "isbx1", KEY_A)])}

        async def archive(cid, dst, max_bytes):
            with zipfile.ZipFile(dst, "w") as z:
                z.writestr("outputs/r.md", "report")
        monkeypatch.setattr(files, "_owned_conversation", owned)
        monkeypatch.setattr(e2b_persist, "archive_zip", archive)
        built = []
        monkeypatch.setattr(files, "_build_redacted_archive", lambda src, dst: built.append(src) or
                            zipfile.ZipFile(dst, "w").close())
        r = await files.workspace_archive("conv1", current=("u", "ada"))
        assert r.media_type == "application/zip" and len(built) == 1


class TestDeliverables:
    @pytest.mark.asyncio
    async def test_outputs_link_to_the_workspace_not_oss(self, monkeypatch, pause_on):
        scans = iter([{"outputs/old.md": [1.0, 3]},
                      {"outputs/old.md": [1.0, 3], "outputs/new.md": [2.0, 5], "notes.md": [2.0, 1]}])

        async def scan(sbx):
            return next(scans)
        monkeypatch.setattr(sm, "scan_files", scan)
        monkeypatch.setattr(sm, "_cloud_enabled", lambda: True)    # even with OSS: no upload
        ctx = _ctx()
        ctx.sbx, ctx.sandbox_id = MagicMock(sandbox_id="isbx1"), "isbx1"
        await ctx.start_deliverable_uploads()
        assert ctx.uploader is None
        urls, final = await ctx.finish_deliverable_uploads(5)
        assert urls == {"outputs/new.md": "/api/workspace-file/conv1?path=outputs%2Fnew.md"}
        assert "notes.md" in final


# ── P3: backups, housekeeping, migration ─────────────────────────────────

import pytest_asyncio  # noqa: E402


@pytest_asyncio.fixture
async def tmp_db(tmp_path, monkeypatch):
    from core import db as db_mod
    monkeypatch.setattr(db_mod, "DB_PATH", str(tmp_path / "conversations.db"))
    await db_mod.init_db()


async def _conv_with_sandbox(sid="isbx1", updated_days_ago=0.0):
    from datetime import datetime, timedelta, timezone

    from core import db as db_mod
    u = (await db_mod.create_user("ada", "x"))["id"]
    conv = await db_mod.create_conversation("c", u)
    key = e2b_persist.make_key(conv["id"], sid, KEY_A)
    await db_mod.update_conversation_snapshot(conv["id"], json.dumps([key]),
                                              json.dumps({"files": {"a.md": [1.0, 1]}, "total_files": 1}))
    if updated_days_ago:
        at = (datetime.now(timezone.utc) - timedelta(days=updated_days_ago)).isoformat()
        async with db_mod._connect() as d:
            await d.execute("UPDATE conversations SET updated_at = ? WHERE id = ?", (at, conv["id"]))
            await d.commit()
    return conv["id"]


class TestBackup:
    def test_due(self, monkeypatch):
        from datetime import datetime, timedelta, timezone
        monkeypatch.setattr(sm, "_cloud_enabled", lambda: True)
        m = {"files": {"a.md": [1.0, 1]}, "total_files": 1}
        old = (datetime.now(timezone.utc) - timedelta(hours=25)).isoformat()
        fresh = datetime.now(timezone.utc).isoformat()
        assert e2b_persist.backup_due({}, m)
        assert e2b_persist.backup_due({"workspace_backup_at": old, "workspace_backup_sig": "x"}, m)
        assert not e2b_persist.backup_due({"workspace_backup_at": fresh, "workspace_backup_sig": "x"}, m)
        assert not e2b_persist.backup_due({"workspace_backup_at": old, "workspace_backup_sig": e2b_persist.workspace_sig(m)}, m)
        assert not e2b_persist.backup_due({}, {"files": {}, "total_files": 0})
        monkeypatch.setattr(sm, "_cloud_enabled", lambda: False)
        assert not e2b_persist.backup_due({}, m)

    @pytest.mark.asyncio
    async def test_backup_replaces_the_old_one_and_is_referenced(self, tmp_db, monkeypatch):
        from core import db as db_mod
        cid = await _conv_with_sandbox()
        deleted = []

        async def zip_up(sbx, key, excl=()):
            return {"files": {"a.md": [1.0, 1]}, "total_files": 1}

        async def delete(key):
            deleted.append(key)
        monkeypatch.setattr(sm, "zip_and_upload", zip_up)
        monkeypatch.setattr(sm, "delete_snapshot_object", delete)
        assert await e2b_persist.backup_now(cid, MagicMock())
        first = (await db_mod.get_conversation(cid))["workspace_backup_key"]
        assert first.startswith(f"{config.snapshot_prefix}/{cid}/backup-")
        assert first in await db_mod.all_referenced_snapshot_keys()      # the audit keeps it
        import asyncio
        await asyncio.sleep(0.002)
        assert await e2b_persist.backup_now(cid, MagicMock())
        assert deleted == [first]

    @pytest.mark.asyncio
    async def test_a_lost_sandbox_comes_back_from_its_backup(self, tmp_db, monkeypatch, sample_history):
        from core import db as db_mod
        cid = await _conv_with_sandbox()
        await db_mod.set_workspace_backup(cid, f"{config.snapshot_prefix}/{cid}/backup-1.zip", "sig")
        monkeypatch.setattr("agent.agent_loop._cloud_enabled", lambda: True)
        loop = AgentLoop("q", sample_history, conversation_id=cid, snapshot_cb=AsyncMock())
        loop.ctx.restore_snapshot = AsyncMock(return_value=True)
        note = await loop._restore_workspace_backup()
        loop.ctx.restore_snapshot.assert_awaited_once_with(f"{config.snapshot_prefix}/{cid}/backup-1.zip")
        assert "备份恢复" in note
        loop.ctx.restore_snapshot = AsyncMock(return_value=False)
        assert "没能恢复" in await loop._restore_workspace_backup()


def _info(sid, conv, minutes_old=600):
    from datetime import datetime, timedelta, timezone
    return MagicMock(sandbox_id=sid, metadata={"app": "javis", "deployment": "dep1", "conversation": conv},
                     started_at=datetime.now(timezone.utc) - timedelta(minutes=minutes_old))


class TestHousekeeping:
    @pytest.mark.asyncio
    async def test_audit_kills_only_what_nothing_uses(self, tmp_db, monkeypatch):
        import e2b_code_interpreter
        cid = await _conv_with_sandbox("icurrent")
        monkeypatch.setattr(e2b_persist, "_deployment", "dep1")
        monkeypatch.setattr(e2b_persist.config, "e2b_api_keys", [KEY_A])
        infos = [_info("icurrent", cid), _info("ireplaced", cid), _info("iyoung", cid, minutes_old=5),
                 _info("igone", "deleted-conv"), _info("iheld", "deleted-conv")]
        monkeypatch.setattr(e2b_persist, "_list_own_blocking", lambda key: infos)
        killed = []
        monkeypatch.setattr(e2b_code_interpreter.Sandbox, "kill", staticmethod(lambda sid, api_key: killed.append(sid)))
        e2b_persist.hold("iheld")
        assert await e2b_persist.audit_orphans() == 2
        assert sorted(killed) == ["igone", "ireplaced"]

    @pytest.mark.asyncio
    async def test_idle_workspaces_are_backed_up_then_killed(self, tmp_db, monkeypatch, paused_ws):
        import e2b_code_interpreter

        from javis import javis
        cid = await _conv_with_sandbox("isbx1", updated_days_ago=40)
        monkeypatch.setattr(sm, "_cloud_enabled", lambda: True)

        async def newest(c):
            return e2b_persist.make_key(c, "isbx1", KEY_A) if c == cid else None
        monkeypatch.setattr(e2b_persist, "newest_key", newest)
        backed = []

        async def backup(c, sbx, excl=()):
            backed.append(c)
            return True
        monkeypatch.setattr(e2b_persist, "backup_now", backup)
        killed = []
        monkeypatch.setattr(e2b_code_interpreter.Sandbox, "kill", staticmethod(lambda sid, api_key: killed.append(sid)))

        async def not_main(c):
            return False
        monkeypatch.setattr(javis, "is_mainline_id", not_main)
        assert await e2b_persist.retire_idle() == 1
        assert backed == [cid] and killed == ["isbx1"]

    @pytest.mark.asyncio
    async def test_no_bucket_or_main_line_or_recent_is_kept(self, tmp_db, monkeypatch):
        from javis import javis
        cid = await _conv_with_sandbox("isbx1", updated_days_ago=40)
        monkeypatch.setattr(sm, "_cloud_enabled", lambda: False)
        assert await e2b_persist.retire_idle() == 0                 # no bucket: never lose a workspace
        monkeypatch.setattr(sm, "_cloud_enabled", lambda: True)

        async def main(c):
            return c == cid
        monkeypatch.setattr(javis, "is_mainline_id", main)
        assert await e2b_persist.retire_idle() == 0                 # the main line never retires

    @pytest.mark.asyncio
    async def test_deployment_id_is_made_once(self, tmp_db, monkeypatch):
        monkeypatch.setattr(e2b_persist, "_deployment", None)
        a = await e2b_persist.load_deployment()
        monkeypatch.setattr(e2b_persist, "_deployment", None)
        assert await e2b_persist.load_deployment() == a and len(a) == 12
        assert e2b_persist.metadata("c1")["deployment"] == a


class TestMigrate:
    @pytest.mark.asyncio
    async def test_moves_the_workspace_and_kills_the_old_sandbox(self, tmp_db, monkeypatch, paused_ws):
        import e2b_code_interpreter

        from core import db as db_mod
        old, _ = paused_ws
        cid = await _conv_with_sandbox("isbx1")

        async def newest(c):
            return (await db_mod.get_snapshot_keys(c))[0]
        monkeypatch.setattr(e2b_persist, "newest_key", newest)
        manifest = {"files": {"a.md": [1.0, 1]}, "total_files": 1, "zip_size": 9}
        old.commands = MagicMock()
        old.commands.run.return_value = MagicMock(stdout="SNAPSHOT_MANIFEST_JSON:" + json.dumps(manifest))
        old.files_map[sm.SNAPSHOT_ZIP_PATH.removeprefix("/home/user/")] = b"zipbytes"
        new = MagicMock(sandbox_id="inew")
        new.commands.run.return_value = MagicMock(stdout="RESTORED:1")
        created = {}
        monkeypatch.setattr(sm, "_create_code_sandbox", lambda **kw: created.update(kw) or new)
        killed = []
        monkeypatch.setattr(e2b_code_interpreter.Sandbox, "kill", staticmethod(lambda sid, api_key: killed.append(sid)))
        key = await e2b_persist.migrate(cid)
        assert e2b_persist.parse_key(key)[1] == "inew" and (await db_mod.get_snapshot_keys(cid))[0] == key
        assert created["lifecycle"] == {"on_timeout": "pause"} and created["metadata"]["template"] == config.e2b_template_version
        new.files.write.assert_called_once_with("/tmp/migrate.zip", b"zipbytes")
        new.pause.assert_called_once()
        assert killed == ["isbx1"]

    @pytest.mark.asyncio
    async def test_a_short_restore_keeps_the_old_one(self, tmp_db, monkeypatch, paused_ws):
        import e2b_code_interpreter

        from core import db as db_mod
        old, _ = paused_ws
        cid = await _conv_with_sandbox("isbx1")

        async def newest(c):
            return (await db_mod.get_snapshot_keys(c))[0]
        monkeypatch.setattr(e2b_persist, "newest_key", newest)
        old.commands = MagicMock()
        old.commands.run.return_value = MagicMock(stdout="SNAPSHOT_MANIFEST_JSON:" + json.dumps({"total_files": 3}))
        old.files_map[sm.SNAPSHOT_ZIP_PATH.removeprefix("/home/user/")] = b"zip"
        new = MagicMock(sandbox_id="inew")
        new.commands.run.return_value = MagicMock(stdout="RESTORED:2")
        monkeypatch.setattr(sm, "_create_code_sandbox", lambda **kw: new)
        killed = []
        monkeypatch.setattr(e2b_code_interpreter.Sandbox, "kill", staticmethod(lambda sid, api_key: killed.append(sid)))
        before = await db_mod.get_snapshot_keys(cid)
        with pytest.raises(RuntimeError, match="restored 2 of 3"):
            await e2b_persist.migrate(cid)
        new.kill.assert_called_once()
        assert killed == [] and await db_mod.get_snapshot_keys(cid) == before
