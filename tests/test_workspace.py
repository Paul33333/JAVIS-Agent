"""Tests for P2 workspace features.

Covers: the sized file scan ([mtime, size] values), eager-upload scoping to
outputs/, the workspace_update feed dedupe, and the snapshot-backed endpoint
helpers (redacted archive re-pack, single-member extraction).
"""

import zipfile
from unittest.mock import AsyncMock, MagicMock

import pytest

from agent.agent_loop import AgentLoop
from tests.app_entry import entry as _main

# ── Sized scan ───────────────────────────────────────────────────────────

class TestScanCode:
    def test_scan_returns_mtime_and_size(self, tmp_path):
        from sandbox import sandbox_manager as sm
        ns = {}
        # Drop the trailing bare call — we invoke the function ourselves.
        code = sm.RECURSIVE_FILE_SCAN_CODE.rsplit("get_all_files_with_meta()", 1)[0]
        exec(code, ns)

        (tmp_path / "outputs").mkdir()
        (tmp_path / "outputs" / "a.md").write_text("hello")
        (tmp_path / ".git").mkdir()
        (tmp_path / ".git" / "HEAD").write_text("x")

        result = ns["get_all_files_with_meta"](str(tmp_path))
        mtime, size = result["outputs/a.md"]
        assert size == 5
        assert isinstance(mtime, float)
        # The live scan still excludes .git — snapshots are what preserve repos
        assert not any(p.startswith(".git") for p in result)


# ── Background deliverable uploads ───────────────────────────────────────

def _oss_url(name):
    from core import config as cfg
    return f"https://{cfg.config.bucket_name}.{cfg.config.oss_path[7:]}/files/{name}"


@pytest.fixture
def up_env(monkeypatch):
    """A fake sandbox store + OSS for DeliverableUploader."""
    import asyncio

    from sandbox import sandbox_manager as sm

    env = MagicMock()
    env.store = {}              # "outputs/a.md" -> bytes
    env.reads = []
    env.written = {}            # local name -> bytes (what went to OSS)
    env.deleted = []
    env.read_gate = None        # asyncio.Event: reads block until set
    env.read_errors = {}        # path -> number of failures before success
    env.active = 0
    env.max_active = 0

    def read(path, format="text", request_timeout=None):
        rel = path[2:] if path.startswith("./") else path
        env.reads.append(rel)
        if env.read_errors.get(rel):
            env.read_errors[rel] -= 1
            raise RuntimeError("error reading a body from connection")
        return env.store[rel]

    async def to_thread_read(fn, *a, **kw):
        if fn is sbx.files.read:
            env.active += 1
            env.max_active = max(env.max_active, env.active)
            try:
                if env.read_gate is not None:
                    await env.read_gate.wait()
                await asyncio.sleep(0)
                return read(*a, **kw)
            finally:
                env.active -= 1
        return fn(*a, **kw)

    sbx = MagicMock()
    sbx.files.read = MagicMock(side_effect=read)
    monkeypatch.setattr(sm.asyncio, "to_thread", to_thread_read)
    monkeypatch.setattr(sm, "_write_bytes_to_disk",
                        lambda path, content: env.written.__setitem__(path.rsplit("/", 1)[-1], content))
    monkeypatch.setattr(sm, "file2cloud_async", AsyncMock(side_effect=lambda name: _oss_url(name)))
    monkeypatch.setattr(sm, "delete_superseded_file", lambda name: env.deleted.append(name))
    env.sbx = sbx
    return env


async def _settle():
    import asyncio
    for _ in range(20):
        await asyncio.sleep(0)


class TestDeliverableUploader:
    @pytest.mark.asyncio
    async def test_only_changed_deliverables_after_the_baseline(self, up_env):
        from sandbox import sandbox_manager as sm
        up = sm.DeliverableUploader(up_env.sbx)
        # Restored from earlier turns: the baseline, never this turn's results.
        up.seed({"outputs/old.md": [1.0, 3], "TODO.md": [1.0, 1]})
        up_env.store.update({"outputs/old.md": b"old", "outputs/new.md": b"new",
                             "research/notes.md": b"n"})
        up.observe({"outputs/old.md": [1.0, 3], "TODO.md": [2.0, 1],
                    "outputs/new.md": [2.0, 3], "research/notes.md": [2.0, 1]})
        urls = await up.finish(None, timeout=5)
        assert set(urls) == {"outputs/new.md"}
        assert up_env.reads == ["outputs/new.md"]  # nothing else even read

    @pytest.mark.asyncio
    async def test_failed_scan_is_ignored(self, up_env):
        from sandbox import sandbox_manager as sm
        up = sm.DeliverableUploader(up_env.sbx)
        up.seed({"outputs/a.md": [1.0, 1]})
        up.observe({})              # what scan_files returns when it fails
        up_env.store["outputs/a.md"] = b"a"
        up.observe({"outputs/a.md": [1.0, 1]})
        assert await up.finish({}, timeout=5) == {}
        assert up_env.reads == []

    @pytest.mark.asyncio
    async def test_failed_seed_takes_the_first_scan_as_baseline(self, up_env):
        """Better to miss one command's changes than to re-upload every
        restored deliverable as this turn's result."""
        from sandbox import sandbox_manager as sm
        up = sm.DeliverableUploader(up_env.sbx)
        up.seed({})
        up.observe({"outputs/old.md": [1.0, 3]})
        up_env.store["outputs/x.md"] = b"x"
        up.observe({"outputs/old.md": [1.0, 3], "outputs/x.md": [2.0, 1]})
        assert set(await up.finish(None, timeout=5)) == {"outputs/x.md"}

    @pytest.mark.asyncio
    async def test_rewrite_uploads_again_and_drops_the_superseded_object(self, up_env):
        import asyncio

        from sandbox import sandbox_manager as sm
        up = sm.DeliverableUploader(up_env.sbx)
        up.seed({"TODO.md": [1.0, 1]})
        up_env.store["outputs/m.csv"] = b"v1"
        up.observe({"outputs/m.csv": [2.0, 2]})
        await _settle()
        first = dict(up._urls)
        up.observe({"outputs/m.csv": [2.0, 2]})   # unchanged: nothing
        await _settle()
        assert up_env.reads == ["outputs/m.csv"]
        # Object names carry the upload's millisecond (the same name within
        # one ms simply overwrites — nothing to delete then).
        await asyncio.sleep(0.005)
        up_env.store["outputs/m.csv"] = b"v2!"
        up.observe({"outputs/m.csv": [3.0, 3]})
        urls = await up.finish(None, timeout=5)
        await _settle()
        assert urls["outputs/m.csv"] != first["outputs/m.csv"]
        assert up_env.deleted == [first["outputs/m.csv"].rsplit("/", 1)[-1]]
        assert up_env.written[urls["outputs/m.csv"].rsplit("/", 1)[-1]] == b"v2!"

    @pytest.mark.asyncio
    async def test_change_during_upload_reruns_once_with_current_content(self, up_env):
        import asyncio

        from sandbox import sandbox_manager as sm
        up = sm.DeliverableUploader(up_env.sbx)
        up.seed({"TODO.md": [1.0, 1]})
        up_env.read_gate = asyncio.Event()
        up_env.store["outputs/log.txt"] = b"1"
        up.observe({"outputs/log.txt": [2.0, 1]})
        await _settle()                            # first read is in flight
        up_env.store["outputs/log.txt"] = b"12"
        up.observe({"outputs/log.txt": [3.0, 2]})
        up_env.store["outputs/log.txt"] = b"123"
        up.observe({"outputs/log.txt": [4.0, 3]})  # coalesced with the one above
        up_env.read_gate.set()
        urls = await up.finish(None, timeout=5)
        assert up_env.reads == ["outputs/log.txt", "outputs/log.txt"]
        assert up_env.written[urls["outputs/log.txt"].rsplit("/", 1)[-1]] == b"123"

    @pytest.mark.asyncio
    async def test_later_versions_wait_for_quiet(self, up_env, monkeypatch):
        """First version at once (it hides the upload behind the rest of the
        turn); a rewrite only once the file stopped changing — each change
        restarts the wait, so an overwritten version is never uploaded."""
        import asyncio

        from sandbox import sandbox_manager as sm
        monkeypatch.setattr(sm.config, "eager_upload_quiet_seconds", 0.5)
        up = sm.DeliverableUploader(up_env.sbx)
        up.seed({"TODO.md": [1.0, 1]})
        up_env.store["outputs/r.html"] = b"v1"
        up.observe({"outputs/r.html": [2.0, 2]})
        await _settle()
        assert up_env.reads == ["outputs/r.html"]                 # v1: at once
        await asyncio.sleep(0.005)
        up_env.store["outputs/r.html"] = b"v2"
        up.observe({"outputs/r.html": [3.0, 2]})
        await asyncio.sleep(0.1)
        up_env.store["outputs/r.html"] = b"v3"
        up.observe({"outputs/r.html": [4.0, 2]})                  # restarts the wait
        await asyncio.sleep(0.1)
        assert up_env.reads == ["outputs/r.html"]                 # v2 never went up
        await asyncio.sleep(0.6)
        await _settle()
        assert up_env.reads == ["outputs/r.html", "outputs/r.html"]
        urls = await up.finish(None, timeout=5)
        assert up_env.written[urls["outputs/r.html"].rsplit("/", 1)[-1]] == b"v3"

    @pytest.mark.asyncio
    async def test_a_file_that_keeps_changing_goes_up_at_turn_end(self, up_env, monkeypatch):
        """A metrics table rewritten by every command: its first version,
        then the final one — not one upload per command."""
        from sandbox import sandbox_manager as sm
        monkeypatch.setattr(sm.config, "eager_upload_quiet_seconds", 30)
        up = sm.DeliverableUploader(up_env.sbx)
        up.seed({"TODO.md": [1.0, 1]})
        for i in range(10):
            up_env.store["outputs/metrics.csv"] = f"step,{i}".encode()
            up.observe({"outputs/metrics.csv": [2.0 + i, 6]})
            await _settle()
        assert up_env.reads == ["outputs/metrics.csv"]
        urls = await up.finish({"outputs/metrics.csv": [11.0, 6]}, timeout=5)
        assert up_env.reads == ["outputs/metrics.csv", "outputs/metrics.csv"]
        assert up_env.written[urls["outputs/metrics.csv"].rsplit("/", 1)[-1]] == b"step,9"

    @pytest.mark.asyncio
    async def test_cancel_drops_waiting_versions(self, up_env, monkeypatch):
        import asyncio

        from sandbox import sandbox_manager as sm
        monkeypatch.setattr(sm.config, "eager_upload_quiet_seconds", 0.05)
        up = sm.DeliverableUploader(up_env.sbx)
        up.seed({"TODO.md": [1.0, 1]})
        up_env.store["outputs/a.md"] = b"a"
        up.observe({"outputs/a.md": [2.0, 1]})
        await _settle()
        up.observe({"outputs/a.md": [3.0, 1]})
        up.cancel()
        await asyncio.sleep(0.1)
        assert up_env.reads == ["outputs/a.md"] and up._quiet == {}

    @pytest.mark.asyncio
    async def test_finish_drops_files_gone_by_turn_end(self, up_env):
        """A deliverable moved or deleted during the turn gets no card, and
        its object (never handed to anyone) is removed."""
        from sandbox import sandbox_manager as sm
        up = sm.DeliverableUploader(up_env.sbx)
        up.seed({"TODO.md": [1.0, 1]})
        up_env.store.update({"outputs/a.md": b"a", "outputs/tmp.md": b"t"})
        up.observe({"outputs/a.md": [2.0, 1], "outputs/tmp.md": [2.0, 1]})
        await _settle()
        tmp_name = up._urls["outputs/tmp.md"].rsplit("/", 1)[-1]
        urls = await up.finish({"outputs/a.md": [2.0, 1], "TODO.md": [1.0, 1]}, timeout=5)
        await _settle()
        assert set(urls) == {"outputs/a.md"}
        assert up_env.deleted == [tmp_name]

    @pytest.mark.asyncio
    async def test_final_scan_catches_files_written_between_commands(self, up_env):
        """A background process (nohup training) writes while the model
        thinks: comparing with the last state seen — not with a scan taken
        right before each command — still catches it."""
        from sandbox import sandbox_manager as sm
        up = sm.DeliverableUploader(up_env.sbx)
        up.seed({"TODO.md": [1.0, 1]})
        up.observe({"TODO.md": [1.0, 1]})          # last command's scan
        up_env.store["outputs/ckpt.json"] = b"{}"
        urls = await up.finish({"TODO.md": [1.0, 1], "outputs/ckpt.json": [9.0, 2]}, timeout=5)
        assert set(urls) == {"outputs/ckpt.json"}

    @pytest.mark.asyncio
    async def test_size_cap(self, up_env, monkeypatch):
        from sandbox import sandbox_manager as sm
        monkeypatch.setattr(sm.config, "eager_upload_max_bytes", 4)
        up = sm.DeliverableUploader(up_env.sbx)
        up.seed({"TODO.md": [1.0, 1]})
        up_env.store["outputs/r.bin"] = b"abc"
        up.observe({"outputs/r.bin": [2.0, 3]})
        await _settle()
        first = up._urls["outputs/r.bin"]
        # Grows past the cap: not uploaded, and the stale small version's
        # card goes too (it would show content that no longer exists).
        up_env.store["outputs/r.bin"] = b"abcdefgh"
        up.observe({"outputs/r.bin": [3.0, 8]})
        urls = await up.finish(None, timeout=5)
        await _settle()
        assert urls == {}
        assert up_env.reads == ["outputs/r.bin"]     # the big one never read
        assert up_env.deleted == [first.rsplit("/", 1)[-1]]

    @pytest.mark.asyncio
    async def test_size_cap_matches_the_credential_scrub(self):
        """Above _REDACT_FILE_MAX_BYTES files are not scrubbed — they must
        not reach the public bucket either."""
        from sandbox import sandbox_manager as sm
        assert sm.config.eager_upload_max_bytes <= sm._REDACT_FILE_MAX_BYTES

    @pytest.mark.asyncio
    async def test_one_retry_on_a_failed_read(self, up_env):
        from sandbox import sandbox_manager as sm
        up = sm.DeliverableUploader(up_env.sbx)
        up.seed({"TODO.md": [1.0, 1]})
        up_env.store.update({"outputs/a.pt": b"a", "outputs/b.pt": b"b"})
        up_env.read_errors = {"outputs/a.pt": 1, "outputs/b.pt": 2}
        up.observe({"outputs/a.pt": [2.0, 1], "outputs/b.pt": [2.0, 1]})
        urls = await up.finish(None, timeout=5)
        assert set(urls) == {"outputs/a.pt"}         # b failed twice: no card

    @pytest.mark.asyncio
    async def test_content_is_scrubbed_before_upload(self, up_env):
        from core import config as cfg
        from sandbox import sandbox_manager as sm
        secret = "sk-uploader-secret-0123456789"
        assert cfg.register_runtime_secret(secret)
        try:
            up = sm.DeliverableUploader(up_env.sbx)
            up.seed({"TODO.md": [1.0, 1]})
            up_env.store["outputs/env.txt"] = f"KEY={secret}\n".encode()
            up.observe({"outputs/env.txt": [2.0, 1]})
            urls = await up.finish(None, timeout=5)
            body = up_env.written[urls["outputs/env.txt"].rsplit("/", 1)[-1]]
            assert secret.encode() not in body
        finally:
            cfg.unregister_runtime_secret(secret)

    @pytest.mark.asyncio
    async def test_concurrency_is_bounded(self, up_env, monkeypatch):
        import asyncio

        from sandbox import sandbox_manager as sm
        up = sm.DeliverableUploader(up_env.sbx, concurrency=2)
        up.seed({"TODO.md": [1.0, 1]})
        up_env.read_gate = asyncio.Event()
        scan = {}
        for i in range(6):
            up_env.store[f"outputs/{i}.md"] = b"x"
            scan[f"outputs/{i}.md"] = [2.0, 1]
        up.observe(scan)
        await _settle()
        assert up_env.active == 2
        up_env.read_gate.set()
        assert len(await up.finish(None, timeout=5)) == 6
        assert up_env.max_active == 2

    @pytest.mark.asyncio
    async def test_finish_gives_up_at_the_timeout(self, up_env):
        import asyncio

        from sandbox import sandbox_manager as sm
        up = sm.DeliverableUploader(up_env.sbx)
        up.seed({"TODO.md": [1.0, 1]})
        up_env.read_gate = asyncio.Event()          # never set: a hung read
        up_env.store["outputs/a.md"] = b"a"
        up.observe({"outputs/a.md": [2.0, 1]})
        assert await up.finish(None, timeout=0.05) == {}
        await _settle()
        assert up._tasks == {}

    @pytest.mark.asyncio
    async def test_cancel_stops_everything(self, up_env):
        import asyncio

        from sandbox import sandbox_manager as sm
        up = sm.DeliverableUploader(up_env.sbx)
        up.seed({"TODO.md": [1.0, 1]})
        up_env.read_gate = asyncio.Event()
        up_env.store["outputs/a.md"] = b"a"
        up.observe({"outputs/a.md": [2.0, 1]})
        await _settle()
        up.cancel()
        await _settle()
        assert up._tasks == {}
        up.observe({"outputs/b.md": [2.0, 1]})      # closed: ignored
        assert up._tasks == {}

    @pytest.mark.asyncio
    async def test_registry_routes_scans_by_sandbox_id(self, up_env):
        from sandbox import sandbox_manager as sm
        up = sm.DeliverableUploader(up_env.sbx)
        up.seed({"TODO.md": [1.0, 1]})
        up.observe = MagicMock()
        sm._uploaders["sbx-1"] = up
        try:
            sm.observe_deliverables(MagicMock(sandbox_id="sbx-1"), {"outputs/a": [1, 1]})
            sm.observe_deliverables(MagicMock(sandbox_id="other"), {"outputs/b": [1, 1]})
            sm.observe_deliverables(MagicMock(), {"outputs/c": [1, 1]})  # mock id
        finally:
            sm._uploaders.pop("sbx-1", None)
        up.observe.assert_called_once_with({"outputs/a": [1, 1]})

    def test_public_file_name(self):
        from sandbox import sandbox_manager as sm
        assert sm.public_file_name(_oss_url("17_outputs_a%20b.md")) == "17_outputs_a b.md"
        assert sm.public_file_name("https://evil.example/files/x") is None
        assert sm.public_file_name(_oss_url("x").replace("/files/", "/images/")) is None
        assert sm.public_file_name(_oss_url("a/b")) is None


class TestExecObservesDeliverables:
    @pytest.mark.asyncio
    async def test_one_scan_after_the_command_and_no_upload_wait(self, monkeypatch):
        """execute_bash_async scans once, after the command, and hands the
        scan to the turn's uploader — the result carries no file URLs."""
        from sandbox import sandbox_manager as sm
        order = []
        sbx = MagicMock(sandbox_id="sbx-exec")
        sbx.commands.run.side_effect = lambda *a, **k: order.append("run") or MagicMock(
            exit_code=0, stdout="ok", stderr="", error=None)
        monkeypatch.setattr(sm, "asdict", lambda e: {"exit_code": 0, "stdout": "ok", "stderr": ""})

        async def scan(_sbx):
            order.append("scan")
            return {"outputs/a.md": [2.0, 1]}
        monkeypatch.setattr(sm, "scan_files", scan)
        seen = []
        monkeypatch.setattr(sm, "observe_deliverables", lambda s, f: seen.append(f))
        r = await sm.execute_bash_async(sbx, "echo hi > outputs/a.md")
        assert order == ["run", "scan"]
        assert seen == [{"outputs/a.md": [2.0, 1]}]
        assert r["workspace_files"] == {"outputs/a.md": [2.0, 1]}
        assert "generated_or_edited_files_urls" not in r


# ── workspace_update feed ────────────────────────────────────────────────

class TestWorkspaceUpdateFeed:
    def test_take_workspace_update_dedupes(self, sample_history):
        loop = AgentLoop("q", sample_history)
        assert loop._take_workspace_update() is None

        loop._workspace_files = {"a.md": [1.0, 2]}
        assert loop._take_workspace_update() == {"files": {"a.md": [1.0, 2]}}
        # Unchanged → no re-emit
        assert loop._take_workspace_update() is None

        loop._workspace_files = {"a.md": [2.0, 2]}
        assert loop._take_workspace_update() is not None

    def test_take_workspace_update_caps_the_listing(self, sample_history, monkeypatch):
        """The live feed is capped like the stored manifest: the newest files,
        plus the full count so the panel can say the list is cut."""
        from agent import agent_loop
        monkeypatch.setattr(agent_loop.config, "workspace_list_max_files", 2)
        loop = AgentLoop("q", sample_history)
        full = {"old.md": [1.0, 1], "mid.md": [2.0, 1], "new.md": [3.0, 1]}
        loop._workspace_files = full
        ev = loop._take_workspace_update()
        assert ev == {"files": {"new.md": [3.0, 1], "mid.md": [2.0, 1]},
                      "files_truncated": True, "files_total": 3, "files_size": 3}
        # The turn keeps the full scan (overlay / unsaved manifest use it).
        assert loop._workspace_files == full


# ── Snapshot-backed endpoint helpers ─────────────────────────────────────

class TestRedactedArchive:
    def test_scrubs_members_and_keeps_permissions(self, tmp_path):
        m = _main()
        src = tmp_path / "src.zip"
        with zipfile.ZipFile(src, "w") as zf:
            # mock_env registers 'tvly-test-key' as a sandbox secret
            zf.writestr("research/leak.txt", "key=tvly-test-key\n")
            info = zipfile.ZipInfo("outputs/run.sh")
            info.external_attr = 0o755 << 16
            zf.writestr(info, "#!/bin/sh\n")

        dst = tmp_path / "dst.zip"
        m._build_redacted_archive(str(src), str(dst))

        with zipfile.ZipFile(dst) as zf:
            leaked = zf.read("research/leak.txt")
            assert b"tvly-test-key" not in leaked
            assert b"***REDACTED***" in leaked
            assert (zf.getinfo("outputs/run.sh").external_attr >> 16) & 0o777 == 0o755

    def test_read_zip_member(self, tmp_path):
        m = _main()
        src = tmp_path / "s.zip"
        with zipfile.ZipFile(src, "w") as zf:
            zf.writestr("outputs/a.md", "hi")
        assert m._read_zip_member(str(src), "outputs/a.md") == b"hi"
        with pytest.raises(KeyError):
            m._read_zip_member(str(src), "nope.md")


def test_superseded_delete_skips_the_existence_check(monkeypatch):
    """Share revocation verifies its delete (delete_cloud_file); a superseded
    deliverable doesn't need to, and the check only logs a scary 404."""
    from sandbox import sandbox_manager as sm
    bucket = MagicMock()
    monkeypatch.setattr(sm, "_oss_bucket", lambda: bucket)
    sm.delete_superseded_file("17_outputs_a.html")
    bucket.delete_object.assert_called_once_with("files/17_outputs_a.html")
    bucket.object_exists.assert_not_called()
