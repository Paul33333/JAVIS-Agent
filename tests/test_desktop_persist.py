"""The owner's desktop stays alive between runs (desktop_persist.py, javis.md
§P3.28): one profile key per owner in both stores, one paused desktop per
owner (claim, resume, create, park), the second run's fresh desktop, live
backups, and housekeeping."""

import json
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest_asyncio

from core import db as db_mod
from core.config import config
from desktop import desktop_manager as dm, desktop_persist as dp
from sandbox import e2b_persist
from tests.test_computer_use import mock_desktop  # noqa: F401 (fixture)

KEY_A = "e2b-test-key-001"      # conftest's e2b_api_keys
OWNER = "o1"


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "desktop_profile_dir", str(tmp_path / "profiles"))
    monkeypatch.setattr(config, "desktop_snapshot_store", "")
    monkeypatch.setattr(config, "desktop_persist", "pause")
    monkeypatch.setattr(config, "e2b_api_keys", [KEY_A])
    monkeypatch.setattr(dm, "_cloud_enabled", lambda: False)
    monkeypatch.setattr(dp, "_claims", {})
    monkeypatch.setattr(e2b_persist, "_deployment", "dep1")


@pytest_asyncio.fixture
async def tmp_db(tmp_path, monkeypatch):
    monkeypatch.setattr(db_mod, "DB_PATH", str(tmp_path / "conversations.db"))
    await db_mod.init_db()


@pytest.fixture
def fake(monkeypatch, mock_desktop):  # noqa: F811
    """Creation and resume both hand out mock desktops; records what ran."""
    calls = {"create": [], "connect": [], "kill": []}
    made = []

    def create(**kw):
        calls["create"].append(kw)
        sbx = MagicMock(wraps=mock_desktop)
        sbx.sandbox_id = f"inew{len(calls['create'])}"
        sbx.commands = mock_desktop.commands
        sbx.files = mock_desktop.files
        sbx.get_screen_size.return_value = (1024, 720)
        sbx.cmds = mock_desktop.cmds
        made.append(sbx)
        return sbx

    def connect(sid, api_key):
        calls["connect"].append(sid)
        if calls.get("connect_error"):
            raise calls["connect_error"]
        mock_desktop.sandbox_id = sid
        mock_desktop.commands.run(dp.STREAM_RESET, timeout=30)
        return mock_desktop

    monkeypatch.setattr(dm, "_create_desktop_sandbox", create)
    monkeypatch.setattr(dp, "_connect_blocking", connect)
    monkeypatch.setattr(dp, "_kill_blocking", lambda sid, key: calls["kill"].append(sid))
    calls["made"] = made
    calls["desktop"] = mock_desktop
    return calls


def _ctx(key=f"local:{OWNER}"):
    ctx = dm.DesktopContext()
    ctx.set_restore_key(key)
    ctx._install_cjk_fonts = AsyncMock()
    return ctx


class TestProfileKeys:
    def test_one_key_per_owner_in_each_store(self, monkeypatch):
        assert dm.profile_key(OWNER) == f"local:{OWNER}"
        monkeypatch.setattr(dm, "_cloud_enabled", lambda: True)
        assert dm.profile_key(OWNER) == f"desktop-profiles/{OWNER}.zip"
        monkeypatch.setattr(config, "desktop_snapshot_store", "off")
        assert dm.profile_key(OWNER) is None
        for bad in (None, "", "../x", "a/b"):
            assert dm.profile_key(bad) is None

    def test_the_owner_of_a_key(self):
        assert dm.profile_owner(f"local:{OWNER}") == OWNER
        assert dm.profile_owner(f"desktop-profiles/{OWNER}.zip") == OWNER
        for other in ("desktop-snapshots/c1/1.zip", "desktop-profiles/../x.zip", "local:a/b", None, 3):
            assert dm.profile_owner(other) is None

    @pytest.mark.asyncio
    async def test_attended_runs_get_the_owners_profile_in_the_bucket_too(self, tmp_db, monkeypatch):
        """E4: with a bucket the key used to be the conversation's newest
        snapshot, restored by unattended runs too."""
        from routers.research import _desktop_restore_key
        o = (await db_mod.create_user("ada", "x"))["id"]
        conv = await db_mod.create_conversation("x", o)
        monkeypatch.setattr(dm, "_cloud_enabled", lambda: True)
        await db_mod.update_conversation_desktop_snapshot(conv["id"], '["desktop-snapshots/c/1.zip"]')
        assert await _desktop_restore_key(conv["id"]) == f"desktop-profiles/{o}.zip"
        assert await _desktop_restore_key(conv["id"], attended=False) is None

    @pytest.mark.asyncio
    async def test_an_unattended_run_saves_nothing(self):
        from agent import agent_loop as al
        loop = al.AgentLoop(user_question="q", history=[], conversation_id="c1",
                            desktop_restore_key=None, desktop_snapshot_cb=AsyncMock())
        loop.dctx.sbx = MagicMock()
        loop.dctx.snapshot_desktop = AsyncMock(return_value={"total_files": 1})
        await loop._finalize_desktop_snapshot()
        loop.dctx.snapshot_desktop.assert_not_awaited()
        loop.desktop_snapshot_cb.assert_not_awaited()

    def test_a_live_copy_keeps_the_browser(self):
        assert "if True:" in dm._desktop_snapshot_create_script()
        live = dm._desktop_snapshot_create_script(close_browser=False)
        assert "if False:" in live and "__CLOSE_BROWSER__" not in live


class TestClaimResumeCreate:
    @pytest.mark.asyncio
    async def test_first_run_creates_a_tagged_desktop_and_records_it(self, tmp_db, fake):
        ctx = _ctx()
        ctx._restore_snapshot = AsyncMock()
        await ctx.ensure_desktop()
        kw = fake["create"][0]
        assert kw["metadata"] == {"app": "javis", "deployment": "dep1", "kind": "desktop", "owner": OWNER}
        assert kw["lifecycle"] == {"on_timeout": "pause"}
        assert "TZ" in kw["envs"] and len(kw["envs"]) == 1          # still no secrets
        assert ctx.persistent and not ctx.no_save
        ctx._restore_snapshot.assert_awaited_once()                  # the profile, into the new desktop
        rec = await dp.get_record(OWNER)
        assert rec["sid"] == "inew1" and rec["fp"] == e2b_persist.fingerprint(KEY_A) and KEY_A not in json.dumps(rec)

    @pytest.mark.asyncio
    async def test_turn_end_pauses_instead_of_killing(self, tmp_db, fake):
        ctx = _ctx()
        ctx._restore_snapshot = AsyncMock()
        sbx = await ctx.ensure_desktop()
        await ctx.cleanup()
        sbx.pause.assert_called_once()
        sbx.kill.assert_not_called()
        assert dp.PARK_CLEANUP in fake["desktop"].cmds
        assert "rm -rf /home/user/outputs" in dp.PARK_CLEANUP and "x11vnc" in dp.PARK_CLEANUP
        assert dp._claims == {} and ctx.sbx is None

    @pytest.mark.asyncio
    async def test_the_next_run_resumes_it_and_restores_nothing(self, tmp_db, fake):
        await dp.set_record(OWNER, "ikept", KEY_A)
        ctx = _ctx()
        ctx._restore_snapshot = AsyncMock(wraps=ctx._restore_snapshot)
        sbx = await ctx.ensure_desktop()
        assert fake["connect"] == ["ikept"] and fake["create"] == []
        assert sbx is fake["desktop"] and ctx.persistent and ctx.sandbox_id == "ikept"
        assert dp.STREAM_RESET in fake["desktop"].cmds          # a crash's stream (old password) is gone
        assert not any("desktop_restore.zip" in c for c in fake["desktop"].cmds)
        await ctx.cleanup()
        fake["desktop"].pause.assert_called_once()

    @pytest.mark.asyncio
    async def test_a_second_run_meanwhile_gets_a_fresh_desktop_that_saves_nothing(self, tmp_db, fake):
        await dp.set_record(OWNER, "ikept", KEY_A)
        first = _ctx()
        await first.ensure_desktop()
        second = _ctx()
        second._restore_snapshot = AsyncMock()
        sbx = await second.ensure_desktop()
        assert fake["create"] and "metadata" not in fake["create"][0]
        assert second.no_save and not second.persistent
        second._restore_snapshot.assert_awaited_once()             # logins, from the profile
        second.snapshot_desktop = AsyncMock()
        await second.save_profile(f"local:{OWNER}")
        second.snapshot_desktop.assert_not_awaited()
        await second.cleanup()
        sbx.kill.assert_called_once()
        assert dp._claims[OWNER] is first                          # still the first run's
        await first.cleanup()
        assert dp._claims == {}

    @pytest.mark.asyncio
    async def test_a_lost_desktop_is_replaced(self, tmp_db, fake):
        from e2b.exceptions import NotFoundException
        await dp.set_record(OWNER, "igone", KEY_A)
        fake["connect_error"] = NotFoundException("Paused sandbox igone not found")
        ctx = _ctx()
        ctx._restore_snapshot = AsyncMock()
        await ctx.ensure_desktop()
        assert fake["kill"] == ["igone"] and ctx.persistent
        assert (await dp.get_record(OWNER))["sid"] == "inew1"
        ctx._restore_snapshot.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_one_that_refuses_a_plain_resume_is_replaced_too(self, tmp_db, fake):
        await dp.set_record(OWNER, "istuck", KEY_A)
        fake["connect_error"] = RuntimeError("409: sandbox_snapshot_guest_agent_unresponsive")
        ctx = _ctx()
        ctx._restore_snapshot = AsyncMock()
        await ctx.ensure_desktop()
        assert fake["kill"] == ["istuck"] and (await dp.get_record(OWNER))["sid"] == "inew1"

    @pytest.mark.asyncio
    async def test_an_unreachable_one_is_kept_for_later(self, tmp_db, fake):
        await dp.set_record(OWNER, "ikept", KEY_A)
        fake["connect_error"] = RuntimeError("connection reset")
        ctx = _ctx()
        ctx._restore_snapshot = AsyncMock()
        await ctx.ensure_desktop()
        assert fake["kill"] == [] and (await dp.get_record(OWNER))["sid"] == "ikept"
        assert ctx.no_save and not ctx.persistent and dp._claims == {}

    @pytest.mark.asyncio
    async def test_unattended_runs_and_persistence_off_get_a_plain_desktop(self, tmp_db, fake, monkeypatch):
        ctx = dm.DesktopContext()                     # no profile key: unattended
        ctx._install_cjk_fonts = AsyncMock()
        sbx = await ctx.ensure_desktop()
        assert "metadata" not in fake["create"][0] and not ctx.persistent and not ctx.no_save
        await ctx.cleanup()
        sbx.kill.assert_called_once()
        monkeypatch.setattr(config, "desktop_persist", "off")
        ctx = _ctx()
        ctx._restore_snapshot = AsyncMock()
        await ctx.ensure_desktop()
        assert not ctx.persistent and not ctx.no_save and await dp.get_record(OWNER) is None

    @pytest.mark.asyncio
    async def test_a_failed_creation_releases_the_claim(self, tmp_db, monkeypatch):
        def boom(**kw):
            raise RuntimeError("no capacity")
        monkeypatch.setattr(dm, "_create_desktop_sandbox", boom)
        with pytest.raises(RuntimeError):
            await _ctx().ensure_desktop()
        assert dp._claims == {}


class TestBackups:
    @pytest.mark.asyncio
    async def test_the_paused_desktop_takes_a_live_copy_at_most_daily(self, tmp_db, fake):
        ctx = _ctx()
        ctx._restore_snapshot = AsyncMock()
        await ctx.ensure_desktop()
        ctx.snapshot_desktop = AsyncMock(return_value={"total_files": 3})
        await ctx.save_profile(f"local:{OWNER}")
        ctx.snapshot_desktop.assert_awaited_once_with(f"local:{OWNER}", close_browser=False)
        assert (await dp.get_record(OWNER))["backup_at"]
        await ctx.save_profile(f"local:{OWNER}")
        assert ctx.snapshot_desktop.await_count == 1

    @pytest.mark.asyncio
    async def test_the_copy_waits_for_the_cookie_flush(self, tmp_db, fake, monkeypatch):
        """Live 2026-11-20: a copy 20 s after a login lacked its cookie (the
        browser commits its cookie store every 30 s)."""
        import time
        ctx = _ctx()
        ctx._restore_snapshot = AsyncMock()
        await ctx.ensure_desktop()
        await ctx.execute_action({"action": "screenshot"})
        slept = []

        async def sleep(s):
            slept.append(s)
        monkeypatch.setattr(dm.asyncio, "sleep", sleep)
        ctx.snapshot_desktop = AsyncMock(return_value={"total_files": 3})
        await ctx.save_profile(f"local:{OWNER}")
        assert slept and dm.COOKIE_FLUSH_SECONDS - 2 < slept[0] <= dm.COOKIE_FLUSH_SECONDS
        assert ctx._last_used_at <= time.time()

    def test_a_restored_live_copy_does_not_offer_to_restore_pages(self):
        script = dm._desktop_snapshot_restore_script(None, 60)
        assert "p.setdefault('profile', {})['exit_type'] = 'Normal'" in script
        assert script.index("exit_type") < script.index("print('RESTORED:'")
        # its `pkill -f` would match its own shell if the script named the browser
        assert "chrome" not in script.replace("[c]hrome", "").lower()

    @pytest.mark.asyncio
    async def test_a_failed_copy_is_tried_again_after_a_while_not_by_every_turn(self, tmp_db, fake):
        ctx = _ctx()
        ctx._restore_snapshot = AsyncMock()
        await ctx.ensure_desktop()
        ctx.snapshot_desktop = AsyncMock(return_value=None)
        await ctx.save_profile(f"local:{OWNER}")
        assert (await dp.get_record(OWNER))["backup_at"] is None
        assert not await dp.backup_due(OWNER)
        await dp._update(OWNER, backup_tried_at=(datetime.now(timezone.utc) - timedelta(
            hours=config.desktop_backup_retry_hours, minutes=1)).isoformat())
        assert await dp.backup_due(OWNER)
        ctx.snapshot_desktop = AsyncMock(return_value={"total_files": 1})
        await ctx.save_profile(f"local:{OWNER}")
        rec = await dp.get_record(OWNER)
        assert rec["backup_at"] and rec["backup_tried_at"] is None

    @pytest.mark.asyncio
    async def test_persistence_off_saves_each_turn_with_the_browser_closed(self, tmp_db, fake, monkeypatch):
        monkeypatch.setattr(config, "desktop_persist", "off")
        ctx = _ctx()
        ctx._restore_snapshot = AsyncMock()
        await ctx.ensure_desktop()
        ctx.snapshot_desktop = AsyncMock(return_value={"total_files": 1})
        await ctx.save_profile(f"local:{OWNER}")
        ctx.snapshot_desktop.assert_awaited_once_with(f"local:{OWNER}")


def _dinfo(sid, owner, minutes_old=600):
    return MagicMock(sandbox_id=sid, metadata={"app": "javis", "deployment": "dep1", "kind": "desktop", "owner": owner},
                     started_at=datetime.now(timezone.utc) - timedelta(minutes=minutes_old))


class TestHousekeeping:
    @pytest.mark.asyncio
    async def test_desktop_audit_kills_only_unrecorded_ones(self, tmp_db, fake, monkeypatch):
        await dp.set_record(OWNER, "ikept", KEY_A)
        held = MagicMock(sandbox_id="iheld")
        dp._claims["o2"] = held
        infos = [_dinfo("ikept", OWNER), _dinfo("iold", OWNER), _dinfo("iyoung", OWNER, minutes_old=5),
                 _dinfo("iheld", "o2"), _dinfo("inoowner", "")]
        seen = []

        def listing(key, extra=None):
            seen.append(extra)
            return infos
        monkeypatch.setattr(e2b_persist, "_list_own_blocking", listing)
        assert await dp.audit_orphans() == 2
        assert sorted(fake["kill"]) == ["inoowner", "iold"] and seen == [{"kind": "desktop"}]

    @pytest.mark.asyncio
    async def test_the_workspace_audit_leaves_desktops_alone(self, tmp_db, monkeypatch):
        import e2b_code_interpreter
        monkeypatch.setattr(e2b_persist, "_list_own_blocking", lambda key, extra=None: [_dinfo("idesk", OWNER)])
        killed = []
        monkeypatch.setattr(e2b_code_interpreter.Sandbox, "kill", staticmethod(lambda sid, api_key: killed.append(sid)))
        assert await e2b_persist.audit_orphans() == 0 and killed == []

    @pytest.mark.asyncio
    async def test_an_idle_desktop_is_backed_up_with_the_browser_closed_then_killed(self, tmp_db, fake, monkeypatch):
        from javis import javis_db
        await dp.set_record(OWNER, "iidle", KEY_A)
        rec = await dp.get_record(OWNER)
        rec["used_at"] = (datetime.now(timezone.utc) - timedelta(days=40)).isoformat()
        await javis_db.set_state(dp.STATE_PREFIX + OWNER, json.dumps(rec))
        await dp.set_record("o2", "ibusy", KEY_A)                   # used just now: kept
        saved = []

        async def snap(self, key, close_browser=True):
            saved.append((key, close_browser))
            return {"total_files": 1}
        monkeypatch.setattr(dm.DesktopContext, "snapshot_desktop", snap)
        assert await dp.retire_idle() == 1
        assert saved == [(f"local:{OWNER}", True)]
        fake["desktop"].kill.assert_called_once()
        assert await dp.get_record(OWNER) is None and await dp.get_record("o2") is not None
        assert dp._claims == {}

    @pytest.mark.asyncio
    async def test_a_failed_backup_keeps_it_and_store_off_retires_nothing(self, tmp_db, fake, monkeypatch):
        from javis import javis_db
        await dp.set_record(OWNER, "iidle", KEY_A)
        rec = await dp.get_record(OWNER)
        rec["used_at"] = (datetime.now(timezone.utc) - timedelta(days=40)).isoformat()
        await javis_db.set_state(dp.STATE_PREFIX + OWNER, json.dumps(rec))

        async def snap(self, key, close_browser=True):
            return None
        monkeypatch.setattr(dm.DesktopContext, "snapshot_desktop", snap)
        assert await dp.retire_idle() == 0
        fake["desktop"].kill.assert_not_called()
        fake["desktop"].pause.assert_called_once()
        assert await dp.get_record(OWNER) is not None
        monkeypatch.setattr(config, "desktop_snapshot_store", "off")
        assert await dp.retire_idle() == 0

    @pytest.mark.asyncio
    async def test_housekeeping_runs_the_desktop_part_without_workspace_persistence(self, monkeypatch):
        monkeypatch.setattr(e2b_persist, "enabled", lambda: False)
        monkeypatch.setattr(dp, "housekeeping_once", AsyncMock(return_value=(1, 0)))
        monkeypatch.setattr(e2b_persist, "audit_orphans", AsyncMock())
        await e2b_persist.housekeeping_once()
        dp.housekeeping_once.assert_awaited_once()
        e2b_persist.audit_orphans.assert_not_awaited()
