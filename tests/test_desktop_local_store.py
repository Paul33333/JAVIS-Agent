"""Desktop snapshots on this host's disk (javis.md §P3.22): one browser
profile per owner, used only by runs the owner started, so a login made in
one task serves the next without OSS."""

import hashlib
import json
import os
import stat
import time
from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest_asyncio

from core import db as db_mod
from core.config import config
from desktop import desktop_manager as dm
from tests.test_computer_use import (  # noqa: F401 (fixtures)
    _snap_cmd_side,
    dctx,
    mock_desktop,
)


@pytest.fixture(autouse=True)
def _local(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "desktop_profile_dir", str(tmp_path / "profiles"))
    monkeypatch.setattr(config, "desktop_snapshot_store", "")
    monkeypatch.setattr(dm, "_cloud_enabled", lambda: False)


class TestStore:
    def test_default_follows_oss(self, monkeypatch):
        assert dm.desktop_store() == "local"
        monkeypatch.setattr(dm, "_cloud_enabled", lambda: True)
        assert dm.desktop_store() == "oss"
        monkeypatch.setattr(config, "desktop_snapshot_store", "off")
        assert dm.desktop_store() == "off"

    @pytest.mark.parametrize("owner,ok", [("0c63547e8bf7", True), ("a_b-1", True),
                                          ("../etc", False), ("", False), (None, False), ("a/b", False)])
    def test_owner_ids_only(self, owner, ok):
        key = dm.local_key(owner)
        assert (key is not None) is ok
        if ok:
            assert dm.local_profile_path(key) == os.path.join(config.desktop_profile_dir, f"{owner}.zip")
        assert dm.local_profile_path("local:../x") is None

    def test_profile_is_owner_only_and_atomic(self):
        path = dm.local_profile_path(dm.local_key("o1"))
        dm._write_profile(path, b"zip1")
        dm._write_profile(path, b"zip2")
        assert dm._read_profile(path) == b"zip2"
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
        assert stat.S_IMODE(os.stat(os.path.dirname(path)).st_mode) == 0o700
        assert [f for f in os.listdir(os.path.dirname(path)) if f.endswith(".tmp")] == []
        assert dm._read_profile(path + ".missing") is None


def _serve_zip(mock_desktop, data: bytes, digest=None, flaky=False, lose_first_calls=0):  # noqa: F811
    """The desktop's side of a local save: the finished job, the split, the
    parts (`flaky`: every part fails the first time it is read)."""
    manifest = "SNAPSHOT_MANIFEST_JSON:" + json.dumps({"total_files": 3, "zip_size": len(data)})
    calls, failed = [], set()

    def run(cmd, timeout=None, envs=None):
        calls.append(cmd)
        mock_desktop.cmds.append(cmd)
        if len(calls) <= lose_first_calls:
            raise RuntimeError("Request timed out")
        if cmd.startswith("cat /tmp/desktop_snapshot_job.rc"):
            return MagicMock(stdout="0\n" + manifest, stderr="")
        if "sha256sum" in cmd:
            return MagicMock(stdout=f"{digest or hashlib.sha256(data).hexdigest()}  /tmp/desktop_snapshot.zip", stderr="")
        return MagicMock(stdout="", stderr="")

    def read(path, format=None, request_timeout=None):
        if flaky and path not in failed:
            failed.add(path)
            raise RuntimeError("error reading a body from connection")
        n = int(path.rsplit(".", 1)[1])
        return bytearray(data[n * dm.SNAPSHOT_PART_BYTES:(n + 1) * dm.SNAPSHOT_PART_BYTES])
    mock_desktop.commands.run.side_effect = run
    mock_desktop.files.read.side_effect = read
    return data


@pytest.fixture(autouse=True)
def _no_waiting(monkeypatch):
    real = dm.asyncio.sleep

    async def sleep(s):
        await real(0)
    monkeypatch.setattr(dm.asyncio, "sleep", sleep)


class TestSnapshotAndRestore:
    @pytest.mark.asyncio
    async def test_save_pulls_the_zip_into_the_owners_profile(self, dctx, mock_desktop):  # noqa: F811
        zip_bytes = _serve_zip(mock_desktop, b"PK-profile")
        key = dm.local_key("o1")
        m = await dctx.snapshot_desktop(key)
        assert m and m["total_files"] == 3
        assert dm._read_profile(dm.local_profile_path(key)) == zip_bytes
        assert not any("curl" in c for c in mock_desktop.cmds)          # never leaves for OSS

    @pytest.mark.asyncio
    async def test_the_zip_comes_in_small_parts_each_tried_again(self, dctx, mock_desktop, monkeypatch):  # noqa: F811
        """Measured 2026-11-24 from the owner's network: bodies over ~1 MB
        break off half the time, 8 MB always; 400 KB always arrived."""
        monkeypatch.setattr(dm, "SNAPSHOT_PART_BYTES", 4)
        zip_bytes = _serve_zip(mock_desktop, b"PK-profile-in-parts", flaky=True)
        key = dm.local_key("o1")
        assert await dctx.snapshot_desktop(key)
        assert dm._read_profile(dm.local_profile_path(key)) == zip_bytes

    @pytest.mark.asyncio
    async def test_a_zip_that_does_not_match_is_not_kept(self, dctx, mock_desktop):  # noqa: F811
        key = dm.local_key("o1")
        dm._write_profile(dm.local_profile_path(key), b"old")
        _serve_zip(mock_desktop, b"PK-profile", digest="0" * 64)
        assert await dctx.snapshot_desktop(key) is None
        assert dm._read_profile(dm.local_profile_path(key)) == b"old"

    @pytest.mark.asyncio
    async def test_a_job_that_is_not_done_in_time_is_killed_and_leaves_nothing(self, dctx, mock_desktop, monkeypatch):  # noqa: F811
        monkeypatch.setattr(config, "desktop_live_snapshot_budget", 0)
        mock_desktop.commands.run.side_effect = lambda cmd, timeout=None, envs=None: (
            mock_desktop.cmds.append(cmd) or MagicMock(stdout="", stderr=""))
        assert await dctx.snapshot_desktop(dm.local_key("o1"), close_browser=False) is None
        assert mock_desktop.cmds[-1] == dm.SNAPSHOT_DISCARD

    @pytest.mark.asyncio
    async def test_a_lost_answer_does_not_lose_the_job(self, dctx, mock_desktop):  # noqa: F811
        zip_bytes = _serve_zip(mock_desktop, b"PK-profile", lose_first_calls=3)
        key = dm.local_key("o1")
        assert await dctx.snapshot_desktop(key)
        assert dm._read_profile(dm.local_profile_path(key)) == zip_bytes

    @pytest.mark.asyncio
    @pytest.mark.parametrize("close,seconds", [(False, 180), (True, 600)])
    async def test_only_a_live_copy_gets_the_short_budget(self, dctx, mock_desktop, monkeypatch, close, seconds):  # noqa: F811
        """With the browser closed it is the last copy before the desktop is killed."""
        seen = []

        async def job(sbx, close_browser, deadline):
            seen.append(deadline - time.time())
        monkeypatch.setattr(dctx, "_run_snapshot_job", job)
        assert await dctx.snapshot_desktop(dm.local_key("o1"), close_browser=close) is None
        assert seconds - 5 < seen[0] <= seconds

    def test_the_job_runs_detached_and_no_command_kills_itself(self):
        start = dm._desktop_snapshot_create_script(False)
        assert start.rstrip().endswith("&") and "setsid nohup" in start
        from desktop import desktop_persist
        for cmd in (dm.SNAPSHOT_DISCARD, desktop_persist.PARK_CLEANUP):
            assert "pkill -9 -f '[d]esktop_snapshot_job'" in cmd
            assert "desktop_snapshot_job" not in cmd.replace("[d]esktop_snapshot_job", "")
            assert "/tmp/desktop_snapshot*" in cmd

    @pytest.mark.asyncio
    async def test_a_failed_save_keeps_the_previous_profile(self, dctx, mock_desktop):  # noqa: F811
        key = dm.local_key("o1")
        dm._write_profile(dm.local_profile_path(key), b"old")
        mock_desktop.commands.run.side_effect = _snap_cmd_side(mock_desktop)
        mock_desktop.files.read.side_effect = RuntimeError("e2b down")
        assert await dctx.snapshot_desktop(key) is None
        assert dm._read_profile(dm.local_profile_path(key)) == b"old"

    @pytest.mark.asyncio
    async def test_an_oss_key_saves_nothing_under_local(self, dctx, mock_desktop, monkeypatch):  # noqa: F811
        """An unattended run carries no local key; its end-of-turn OSS key
        must not upload, even with Aliyun keys present."""
        monkeypatch.setattr(dm, "_cloud_enabled", lambda: True)
        monkeypatch.setattr(config, "desktop_snapshot_store", "local")
        mock_desktop.commands.run.side_effect = _snap_cmd_side(mock_desktop)
        assert await dctx.snapshot_desktop("desktop-snapshots/c1/1.zip") is None
        assert mock_desktop.cmds == []

    @pytest.mark.asyncio
    async def test_restore_writes_the_profile_then_unzips(self, dctx, mock_desktop):  # noqa: F811
        key = dm.local_key("o1")
        dm._write_profile(dm.local_profile_path(key), b"PK-profile")
        mock_desktop.commands.run.side_effect = lambda cmd, timeout=None, envs=None: (
            mock_desktop.cmds.append(cmd) or MagicMock(stdout="RESTORED:12", stderr=""))
        dctx.set_restore_key(key)
        await dctx._restore_snapshot()
        mock_desktop.files.write.assert_called_with("/tmp/desktop_restore.zip", b"PK-profile")
        assert len(mock_desktop.cmds) == 1 and "curl" not in mock_desktop.cmds[0]
        assert "extractall" in mock_desktop.cmds[0]

    @pytest.mark.asyncio
    async def test_no_profile_yet_means_a_fresh_browser(self, dctx, mock_desktop):  # noqa: F811
        dctx.set_restore_key(dm.local_key("nobody"))
        await dctx._restore_snapshot()
        mock_desktop.files.write.assert_not_called()
        assert mock_desktop.cmds == []


class TestFinalize:
    @pytest.mark.asyncio
    async def test_local_key_saves_in_place_without_the_rotation_callback(self):
        from agent import agent_loop as al
        loop = al.AgentLoop(user_question="q", history=[], conversation_id="c1",
                            desktop_restore_key="local:o1", desktop_snapshot_cb=AsyncMock())
        loop.dctx.sbx = MagicMock()
        loop.dctx.snapshot_desktop = AsyncMock(return_value={"total_files": 1})
        await loop._finalize_desktop_snapshot()
        loop.dctx.snapshot_desktop.assert_awaited_with("local:o1")
        loop.desktop_snapshot_cb.assert_not_awaited()


@pytest_asyncio.fixture
async def tmp_db(tmp_path, monkeypatch):
    monkeypatch.setattr(db_mod, "DB_PATH", str(tmp_path / "conversations.db"))
    await db_mod.init_db()


class TestWhoGetsTheProfile:
    @pytest.mark.asyncio
    async def test_only_attended_runs(self, tmp_db):
        from routers.research import _desktop_restore_key
        o = (await db_mod.create_user("ada", "x"))["id"]
        conv = await db_mod.create_conversation("x", o)
        assert await _desktop_restore_key(conv["id"]) == f"local:{o}"
        assert await _desktop_restore_key(conv["id"], attended=False) is None
        ownerless = await db_mod.create_conversation("y", None)
        assert await _desktop_restore_key(ownerless["id"]) is None

    def test_callers_pass_their_attendance(self):
        """Scheduled runs and main-line event turns are unattended; a Javis
        task follows its connector access (read-only = started by an event)."""
        import inspect

        from javis import javis, javis_tasks
        from routers import tasks
        assert "_desktop_restore_key(conv_id, attended=False)" in inspect.getsource(tasks)
        assert "desktop_attended=False" in inspect.getsource(tasks)
        assert "_desktop_restore_key(conv_id, attended=False)" in inspect.getsource(javis.launch_turn)
        src = inspect.getsource(javis_tasks._launch)
        assert "_desktop_restore_key(conv_id, attended=access)" in src and "desktop_attended=access" in src


class TestCleanShutdownBeforeTheZip:
    def test_the_browser_is_closed_cleanly_first(self):
        """Live 2026-11-19: a login set seconds before the snapshot was not in
        the zip — the browser writes cookies only every ~30 s or on a clean
        exit. And SIGTERM to every browser process at once killed the network
        service (the cookie store) before it could flush: children put their
        whole command line in argv[0], so `--type=` must be searched in the
        joined line. Only the main process gets SIGTERM."""
        import re
        body = dm._desktop_snapshot_create_script()
        shut, zip_at = body.index("os.kill(pid, signal.SIGTERM)"), body.index("zipfile.ZipFile(ZIP_PATH")
        assert shut < zip_at
        assert "b'--type=' in whole" in body and "if not child:" in body
        # pkill -f / pgrep -f patterns must never match this script's own shell.
        assert not re.search(r"chrome", body)
        src = body.split("<<'PYEOF'", 1)[1].rsplit("PYEOF", 1)[0]
        compile(src, "snapshot", "exec")
