"""Accounts and the usage ledger: invite-gated registration (the first account
and its setup code, single use, races), admin derivation, password change killing old tokens, and
usage_events (recorded on every kind of turn end, surviving deletes, backfilled
once, scoped per user)."""

import asyncio
import json
import os
from datetime import datetime, timedelta, timezone

import jwt
import pytest
import pytest_asyncio
from fastapi import HTTPException

from agent import agent_loop
from core import auth, db as db_mod, run_registry, setup_code, user_events
from features import scheduler as sched_mod
from routers import accounts, common, research, tasks as tasks_router, usage

USAGE = {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120,
         "cached_tokens": 40, "image_tokens": 0}


@pytest_asyncio.fixture
async def env(tmp_path, monkeypatch):
    monkeypatch.setattr(db_mod, "DB_PATH", str(tmp_path / "conversations.db"))
    monkeypatch.setattr(accounts.config, "registration_open", False)
    monkeypatch.setattr(accounts.config, "admin_usernames", frozenset())
    monkeypatch.setattr(auth, "_token_floors", {})
    monkeypatch.setattr(auth, "_disabled_users", set())
    # bcrypt is slow and not under test here.
    monkeypatch.setattr(accounts, "hash_password", lambda p: f"hashed:{p}")
    monkeypatch.setattr(accounts, "verify_password", lambda p, h: h == f"hashed:{p}")
    await db_mod.init_db()
    setup_code.ensure()   # what the boot makes for an empty database


def _register(name, code=None, password="password123"):
    """Without a code, the setup code while there is one: the link start.sh
    prints. After the first account there is none."""
    if code is None:
        code = setup_code.read()
    return accounts.auth_register(
        accounts.RegisterRequest(username=name, password=password, invite_code=code))


async def _invite(admin_id="api", note=""):
    return (await accounts.admin_create_invite(
        accounts.CreateInviteRequest(note=note), (admin_id, "x")))["code"]


async def _usage_rows():
    async with db_mod._connect() as db:
        db.row_factory = db_mod.aiosqlite.Row
        cursor = await db.execute("SELECT * FROM usage_events ORDER BY id")
        return [dict(r) for r in await cursor.fetchall()]


# ── Registration ───────────────────────────────────────────────────────────

class TestRegistration:
    def test_invite_only_by_default_open_is_opt_in(self, monkeypatch):
        factory = type(accounts.config).__dataclass_fields__["registration_open"].default_factory
        for value, expected in ((None, False), ("", False), ("invite", False), ("opne", False), ("open", True), (" Open ", True)):
            if value is None:
                monkeypatch.delenv("DRA_REGISTRATION", raising=False)
            else:
                monkeypatch.setenv("DRA_REGISTRATION", value)
            assert factory() is expected, value

    @pytest.mark.asyncio
    async def test_first_account_needs_no_invite_and_is_admin(self, env):
        assert (await accounts.auth_registration())["invite_required"] is False
        out = await _register("ada")
        assert out["user"]["is_admin"] is True
        assert (await accounts.auth_registration())["invite_required"] is True

    @pytest.mark.asyncio
    async def test_first_account_needs_the_setup_code_in_every_mode(self, env, monkeypatch):
        for open_mode in (False, True):
            monkeypatch.setattr(accounts.config, "registration_open", open_mode)
            assert (await accounts.auth_registration())["setup_required"] is True
            for code in ("", "nope", "\u00e9t\u00e9"):
                with pytest.raises(HTTPException) as e:
                    await _register("squatter", code)
                assert e.value.status_code == 403 and "初始化码" in e.value.detail
        assert await db_mod.get_user_by_username("squatter") is None
        assert setup_code.read()   # a wrong guess does not burn it

    @pytest.mark.asyncio
    async def test_the_setup_code_is_used_once_and_its_file_goes(self, env):
        code = setup_code.read()
        await _register("ada", code)
        assert not os.path.exists(setup_code.path())
        assert (await accounts.auth_registration())["setup_required"] is False
        with pytest.raises(HTTPException) as e:
            await _register("guest", code)
        assert e.value.status_code == 403

    @pytest.mark.asyncio
    async def test_no_code_file_means_nobody_gets_in_and_a_new_one_is_made(self, env):
        setup_code.remove()
        with pytest.raises(HTTPException) as e:
            await _register("squatter", "")
        assert e.value.status_code == 403
        assert await db_mod.get_user_by_username("squatter") is None
        assert setup_code.read()   # made and logged for the installer
        await _register("ada")

    @pytest.mark.asyncio
    async def test_prepare_makes_a_private_file_only_while_there_is_no_account(self, env):
        setup_code.remove()
        code = await setup_code.prepare()
        assert code and setup_code.read() == code and await setup_code.prepare() == code
        assert os.stat(setup_code.path()).st_mode & 0o777 == 0o600
        await _register("ada")
        open(setup_code.path(), "w").write("stale\n")
        assert await setup_code.prepare() is None
        assert not os.path.exists(setup_code.path())

    @pytest.mark.asyncio
    async def test_concurrent_ensures_agree_on_one_code(self, env):
        setup_code.remove()
        codes = await asyncio.gather(*(asyncio.to_thread(setup_code.ensure) for _ in range(8)))
        assert len(set(codes)) == 1 and codes[0] == setup_code.read()
        assert [f for f in os.listdir(os.path.dirname(setup_code.path())) if f.endswith(".tmp")] == []

    @pytest.mark.asyncio
    async def test_second_account_needs_a_valid_invite(self, env):
        await _register("ada")
        for code in (None, "", "nope"):
            with pytest.raises(HTTPException) as e:
                await _register("guest", code)
            assert e.value.status_code == 403
        assert await db_mod.get_user_by_username("guest") is None

        out = await _register("guest", await _invite())
        assert out["user"]["is_admin"] is False

    @pytest.mark.asyncio
    async def test_invite_is_single_use(self, env):
        await _register("ada")
        code = await _invite()
        await _register("a", code)
        with pytest.raises(HTTPException) as e:
            await _register("b", code)
        assert e.value.status_code == 403

    @pytest.mark.asyncio
    async def test_concurrent_redemption_makes_one_account(self, env):
        await _register("ada")
        code = await _invite()
        results = await asyncio.gather(*(_register(f"u{i}", code) for i in range(5)),
                                       return_exceptions=True)
        assert sum(isinstance(r, dict) for r in results) == 1
        assert all(isinstance(r, (dict, HTTPException)) for r in results)

    @pytest.mark.asyncio
    async def test_concurrent_first_accounts_cannot_both_skip_the_invite(self, env):
        results = await asyncio.gather(*(_register(f"u{i}") for i in range(5)),
                                       return_exceptions=True)
        assert sum(isinstance(r, dict) for r in results) == 1

    @pytest.mark.asyncio
    async def test_taken_username_does_not_burn_the_code(self, env):
        await _register("ada")
        code = await _invite()
        with pytest.raises(HTTPException) as e:
            await _register("ada", code)
        assert e.value.status_code == 409
        await _register("guest", code)

    @pytest.mark.asyncio
    async def test_expired_and_revoked_codes_are_rejected(self, env):
        await _register("ada")
        past = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
        await db_mod.create_invite("old", None, "", past)
        revoked = await _invite()
        await accounts.admin_revoke_invite(revoked, ("api", "api"))
        for code in ("old", revoked):
            with pytest.raises(HTTPException):
                await _register("guest", code)
        statuses = {i["code"]: i["status"] for i in (await accounts.admin_list_invites(("api", "api")))["invites"]}
        assert statuses == {"old": "expired", revoked: "revoked"}

    @pytest.mark.asyncio
    async def test_a_redeemed_code_cannot_be_revoked_and_shows_who_used_it(self, env):
        await _register("ada")
        code = await _invite()
        await _register("guest", code)
        with pytest.raises(HTTPException) as e:
            await accounts.admin_revoke_invite(code, ("api", "api"))
        assert e.value.status_code == 404
        [row] = (await accounts.admin_list_invites(("api", "api")))["invites"]
        assert row["status"] == "used" and row["used_by_username"] == "guest"

    @pytest.mark.asyncio
    async def test_named_admins_alone_may_take_the_first_slot(self, env, monkeypatch):
        monkeypatch.setattr(accounts.config, "admin_usernames", frozenset({"ada"}))
        with pytest.raises(HTTPException) as e:
            await _register("squatter")
        assert e.value.status_code == 403
        assert (await _register("ada"))["user"]["is_admin"] is True

    @pytest.mark.asyncio
    async def test_open_mode_needs_no_code_and_consumes_none(self, env, monkeypatch):
        monkeypatch.setattr(accounts.config, "registration_open", True)
        await _register("a")
        code = await _invite()
        await _register("b", code)
        [row] = (await accounts.admin_list_invites(("api", "api")))["invites"]
        assert row["status"] == "active"

    @pytest.mark.asyncio
    async def test_short_password_rejected(self, env):
        with pytest.raises(HTTPException) as e:
            await _register("ada", password="1234567")
        assert e.value.status_code == 400


# ── Admin ──────────────────────────────────────────────────────────────────

class TestAdmin:
    @pytest.mark.asyncio
    async def test_only_admins_pass_and_the_api_key_never_does(self, env):
        ada = (await _register("ada"))["user"]
        guest = (await _register("guest", await _invite()))["user"]
        assert await common.require_admin((ada["id"], "ada"))
        for who in ((guest["id"], "guest"), ("api", "api")):
            with pytest.raises(HTTPException) as e:
                await common.require_admin(who)
            assert e.value.status_code == 403

    @pytest.mark.asyncio
    async def test_admin_comes_from_the_db_row_not_the_token_username(self, env, monkeypatch):
        monkeypatch.setattr(accounts.config, "registration_open", True)
        await _register("ada")
        guest = (await _register("guest"))["user"]
        monkeypatch.setattr(accounts.config, "admin_usernames", frozenset({"ada"}))
        with pytest.raises(HTTPException):
            await common.require_admin((guest["id"], "ada"))

    @pytest.mark.asyncio
    async def test_configured_names_replace_the_first_account(self, env, monkeypatch):
        monkeypatch.setattr(accounts.config, "registration_open", True)
        first = (await _register("first"))["user"]
        boss = (await _register("boss"))["user"]
        monkeypatch.setattr(accounts.config, "admin_usernames", frozenset({"boss"}))
        assert await common.require_admin((boss["id"], "boss"))
        with pytest.raises(HTTPException):
            await common.require_admin((first["id"], "first"))

    @pytest.mark.asyncio
    async def test_unknown_user_is_not_admin(self, env):
        with pytest.raises(HTTPException):
            await common.require_admin(("ghost", "ghost"))


# ── Password change ────────────────────────────────────────────────────────

def _token(user_id, username, iat):
    return jwt.encode(
        {"sub": user_id, "username": username, "iat": iat,
         "exp": datetime.now(timezone.utc) + timedelta(days=1)},
        auth.JWT_SECRET, algorithm=auth.JWT_ALGORITHM)


class TestChangePassword:
    def _change(self, user, current="password123", new="new-password"):
        return accounts.auth_change_password(
            accounts.ChangePasswordRequest(current_password=current, new_password=new),
            (user["id"], user["username"]))

    @pytest.mark.asyncio
    async def test_wrong_current_password_is_400_not_401(self, env):
        user = (await _register("ada"))["user"]
        with pytest.raises(HTTPException) as e:
            await self._change(user, current="wrong")
        assert e.value.status_code == 400  # a 401 would log the frontend out

    @pytest.mark.asyncio
    async def test_short_new_password_rejected(self, env):
        user = (await _register("ada"))["user"]
        with pytest.raises(HTTPException) as e:
            await self._change(user, new="short")
        assert e.value.status_code == 400

    @pytest.mark.asyncio
    async def test_old_tokens_die_and_the_new_one_works(self, env):
        user = (await _register("ada"))["user"]
        old = _token(user["id"], "ada", datetime.now(timezone.utc) - timedelta(minutes=5))
        assert auth.decode_access_token(old) is not None

        out = await self._change(user)

        assert auth.decode_access_token(old) is None
        assert auth.decode_access_token(out["token"])["sub"] == user["id"]
        login = await accounts.auth_login(accounts.LoginRequest(username="ada", password="new-password"), "203.0.113.9")
        assert auth.decode_access_token(login["token"]) is not None
        with pytest.raises(HTTPException):
            await accounts.auth_login(accounts.LoginRequest(username="ada", password="password123"), "203.0.113.9")

    @pytest.mark.asyncio
    async def test_invalidation_survives_a_restart(self, env):
        user = (await _register("ada"))["user"]
        old = _token(user["id"], "ada", datetime.now(timezone.utc) - timedelta(minutes=5))
        await self._change(user)
        auth._token_floors.clear()  # a fresh process…
        assert auth.decode_access_token(old) is not None
        auth.load_token_floors(await db_mod.password_change_times())  # …after its boot step
        assert auth.decode_access_token(old) is None

    @pytest.mark.asyncio
    async def test_other_users_tokens_are_untouched(self, env, monkeypatch):
        monkeypatch.setattr(accounts.config, "registration_open", True)
        ada = (await _register("ada"))["user"]
        guest = (await _register("guest"))["user"]
        theirs = _token(guest["id"], "guest", datetime.now(timezone.utc) - timedelta(minutes=5))
        await self._change(ada)
        assert auth.decode_access_token(theirs) is not None


# ── Disabling accounts ─────────────────────────────────────────────────────

class HangingRunSource:
    """A run that lasts until it is cancelled."""

    def __init__(self):
        self.closed = False

    async def events(self):
        try:
            yield 'data: {"type": "think"}\n\n'
            await asyncio.Event().wait()
        finally:
            self.closed = True


@pytest_asyncio.fixture
async def members(env, monkeypatch):
    monkeypatch.setattr(accounts.config, "admin_usernames", frozenset({"ada"}))
    monkeypatch.setattr(accounts.config, "registration_open", True)
    ada = (await _register("ada"))["user"]
    guest_out = await _register("guest")
    return ada, guest_out["user"], guest_out["token"]


class TestDisableUser:
    ADMIN = ("api", "api")

    @pytest.mark.asyncio
    async def test_tokens_stop_verifying_and_come_back_on_enable(self, members):
        _ada, guest, token = members
        assert auth.decode_access_token(token) is not None
        await accounts.admin_disable_user(guest["id"], self.ADMIN)
        assert auth.decode_access_token(token) is None
        await accounts.admin_enable_user(guest["id"], self.ADMIN)
        assert auth.decode_access_token(token) is not None

    @pytest.mark.asyncio
    async def test_both_auth_dependencies_reject(self, members):
        _ada, guest, token = members
        await accounts.admin_disable_user(guest["id"], self.ADMIN)
        creds = auth.HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)
        for dep in (auth.get_current_user(creds), auth.get_api_or_jwt_user(None, creds)):
            with pytest.raises(HTTPException) as e:
                await dep
            assert e.value.status_code == 401

    @pytest.mark.asyncio
    async def test_login_refused_only_with_the_right_password(self, members):
        _ada, guest, _token = members
        await accounts.admin_disable_user(guest["id"], self.ADMIN)
        with pytest.raises(HTTPException) as wrong:
            await accounts.auth_login(accounts.LoginRequest(username="guest", password="wrong-password"), "203.0.113.9")
        assert wrong.value.status_code == 401  # a stranger learns nothing
        with pytest.raises(HTTPException) as right:
            await accounts.auth_login(accounts.LoginRequest(username="guest", password="password123"), "203.0.113.9")
        assert right.value.status_code == 403
        await accounts.admin_enable_user(guest["id"], self.ADMIN)
        assert await accounts.auth_login(accounts.LoginRequest(username="guest", password="password123"), "203.0.113.9")

    @pytest.mark.asyncio
    async def test_survives_a_restart(self, members):
        _ada, guest, token = members
        await accounts.admin_disable_user(guest["id"], self.ADMIN)
        auth._disabled_users.clear()  # a fresh process…
        assert auth.decode_access_token(token) is not None
        auth.load_disabled_users(await db_mod.disabled_user_ids())  # …after its boot step
        assert auth.decode_access_token(token) is None

    @pytest.mark.asyncio
    async def test_admins_cannot_be_disabled(self, members):
        ada, _guest, _token = members
        for caller in ((ada["id"], "ada"), self.ADMIN):  # yourself, and via the API key
            with pytest.raises(HTTPException) as e:
                await accounts.admin_disable_user(ada["id"], caller)
            assert e.value.status_code == 400
        assert await db_mod.disabled_user_ids() == []

    @pytest.mark.asyncio
    async def test_the_first_account_is_protected_when_no_admin_is_named(self, env):
        first = (await _register("first"))["user"]
        with pytest.raises(HTTPException) as e:
            await accounts.admin_disable_user(first["id"], self.ADMIN)
        assert e.value.status_code == 400

    @pytest.mark.asyncio
    async def test_unknown_user_is_404(self, members):
        for call in (accounts.admin_disable_user, accounts.admin_enable_user):
            with pytest.raises(HTTPException) as e:
                await call("ghost", self.ADMIN)
            assert e.value.status_code == 404

    @pytest.mark.asyncio
    async def test_members_cannot_disable_each_other(self, members):
        _ada, guest, _token = members
        with pytest.raises(HTTPException) as e:
            await common.require_admin((guest["id"], "guest"))
        assert e.value.status_code == 403

    @pytest.mark.asyncio
    async def test_cancels_only_that_accounts_runs(self, members):
        ada, guest, _token = members
        theirs, mine = HangingRunSource(), HangingRunSource()
        run = run_registry.start_run("conv-guest", theirs.events(), owner=guest["id"])
        other = run_registry.start_run("conv-ada", mine.events(), owner=ada["id"])
        await asyncio.sleep(0.02)
        try:
            out = await accounts.admin_disable_user(guest["id"], self.ADMIN)
            assert out["cancelled_runs"] == 1
            await asyncio.wait([run.task])
            assert run.task.cancelled() and theirs.closed
            assert not other.task.done()
        finally:
            run_registry.cancel_run("conv-ada")
            await asyncio.wait([other.task])

    @pytest.mark.asyncio
    async def test_a_cancelled_run_is_still_in_the_ledger(self, members, monkeypatch):
        _ada, guest, _token = members
        monkeypatch.setattr(agent_loop, "AgentLoop", FakeLoop)
        monkeypatch.setattr(FakeLoop, "behaviour", "hang")
        monkeypatch.setattr(research, "stream_qa", agent_loop.stream_qa)
        conv = await db_mod.create_conversation(title="t", user_id=guest["id"])
        await db_mod.add_message(conv["id"], "user", "q")
        events = research._stream_with_persistence(user_question="q", history=[], conversation_id=conv["id"])
        run = run_registry.start_run(conv["id"], events, owner=guest["id"])
        await asyncio.sleep(0.05)
        await accounts.admin_disable_user(guest["id"], self.ADMIN)
        await asyncio.wait([run.task])
        [row] = await _usage_rows()
        assert row["user_id"] == guest["id"]

    @pytest.mark.asyncio
    async def test_open_event_streams_end(self, members):
        ada, guest, _token = members
        theirs = user_events.subscribe(guest["id"])
        mine = user_events.subscribe(ada["id"])
        for stream in (theirs, mine):
            await stream.__anext__()  # ": now"
            await stream.__anext__()  # "hello"
        user_events.publish(guest["id"], "conversations")  # a backlog doesn't delay the close
        await accounts.admin_disable_user(guest["id"], self.ADMIN)
        with pytest.raises(StopAsyncIteration):
            await asyncio.wait_for(theirs.__anext__(), 1)
        assert user_events.subscriber_count(guest["id"]) == 0
        assert user_events.subscriber_count(ada["id"]) == 1
        await mine.aclose()

    @pytest.mark.asyncio
    async def test_scheduled_tasks_pause_and_nothing_bursts_on_restore(self, members):
        ada, guest, _token = members
        past = "2026-01-01T00:00:00+00:00"
        now = datetime.now(timezone.utc).isoformat()
        async with db_mod._connect() as db:
            for tid, uid in (("t-guest", guest["id"]), ("t-ada", ada["id"]), ("t-api", None)):
                await db.execute(
                    "INSERT INTO scheduled_tasks (id, user_id, name, prompt, schedule, timezone, "
                    "next_run_at, created_at, updated_at) VALUES (?, ?, 'n', 'p', '{}', 'UTC', ?, ?, ?)",
                    (tid, uid, past, now, now))
            await db.commit()

        def due(rows):
            return sorted(t["id"] for t in rows)

        assert due(await db_mod.due_scheduled_tasks(now)) == ["t-ada", "t-api", "t-guest"]
        await accounts.admin_disable_user(guest["id"], self.ADMIN)
        assert due(await db_mod.due_scheduled_tasks(now)) == ["t-ada", "t-api"]
        await accounts.admin_enable_user(guest["id"], self.ADMIN)
        assert "t-guest" in due(await db_mod.due_scheduled_tasks(now))

    @pytest.mark.asyncio
    async def test_admin_view_flags_disabled_and_admins(self, members):
        ada, guest, _token = members
        await accounts.admin_disable_user(guest["id"], self.ADMIN)
        await db_mod.record_usage_event(None, None, None, "m", USAGE)
        rows = {r["username"]: r for r in (await usage.admin_usage(tz="UTC", _admin=self.ADMIN))["users"]}
        assert rows["guest"]["disabled_at"] and rows["guest"]["is_admin"] is False
        assert rows["ada"]["disabled_at"] is None and rows["ada"]["is_admin"] is True
        assert rows[None]["is_admin"] is False  # the API key's row

    @pytest.mark.asyncio
    async def test_disabling_twice_keeps_the_original_time(self, members):
        _ada, guest, _token = members
        await accounts.admin_disable_user(guest["id"], self.ADMIN)
        first = (await db_mod.get_user_by_id(guest["id"]))["disabled_at"]
        await asyncio.sleep(0.01)
        await accounts.admin_disable_user(guest["id"], self.ADMIN)
        assert (await db_mod.get_user_by_id(guest["id"]))["disabled_at"] == first

    @pytest.mark.asyncio
    async def test_data_is_kept(self, members):
        _ada, guest, _token = members
        conv = await db_mod.create_conversation(title="留着", user_id=guest["id"])
        await accounts.admin_disable_user(guest["id"], self.ADMIN)
        assert (await db_mod.get_conversation(conv["id"]))["title"] == "留着"


class TestRunStartRaceGuard:
    """An account disabled after auth, while the request was still preparing:
    its runs were already cancelled, so it must not start a new one."""

    @staticmethod
    def _spy_on_runs(monkeypatch):
        started = []
        monkeypatch.setattr(run_registry, "start_run", lambda cid, agen, **kw: started.append(cid))
        return started

    @pytest.mark.asyncio
    async def test_research_endpoint_refuses(self, members, monkeypatch):
        _ada, guest, _token = members
        conv = await db_mod.create_conversation(title="t", user_id=guest["id"])
        started = self._spy_on_runs(monkeypatch)
        real_context = research._project_context

        async def disabled_during_prep(c):
            await accounts.admin_disable_user(guest["id"], ("api", "api"))
            return await real_context(c)

        monkeypatch.setattr(research, "_project_context", disabled_during_prep)
        with pytest.raises(HTTPException) as e:
            await research.deep_research_agent(
                research.Question(user_question="hi", conversation_id=conv["id"], stream=True),
                (guest["id"], "guest"))
        assert e.value.status_code == 401
        assert started == []

    @pytest.mark.asyncio
    async def test_research_endpoint_runs_for_an_active_account(self, members, monkeypatch):
        """The guard's control: without the disable, the same request starts."""
        _ada, guest, _token = members
        conv = await db_mod.create_conversation(title="t", user_id=guest["id"])
        started = []

        class FakeRun:
            async def subscribe(self, after):
                yield "data: [DONE]\n\n"

        monkeypatch.setattr(run_registry, "start_run",
                            lambda cid, agen, **kw: (started.append(cid), FakeRun())[1])
        await research.deep_research_agent(
            research.Question(user_question="hi", conversation_id=conv["id"], stream=True),
            (guest["id"], "guest"))
        assert started == [conv["id"]]

    @pytest.mark.asyncio
    async def test_scheduled_launch_is_skipped(self, members, monkeypatch):
        _ada, guest, _token = members
        conv = await db_mod.create_conversation(title="t", user_id=guest["id"])
        task = {"id": "t1", "name": "周报", "user_id": guest["id"], "prompt": "p"}
        started = self._spy_on_runs(monkeypatch)
        await accounts.admin_disable_user(guest["id"], ("api", "api"))
        with pytest.raises(sched_mod.RunSkipped):
            await tasks_router._start_scheduled_run(task, await db_mod.get_conversation(conv["id"]), "new", "UTC")
        assert started == []


# ── Recording ──────────────────────────────────────────────────────────────

class FakeLoop:
    """Stands in for AgentLoop: spends tokens, then ends the way `behaviour` says."""
    behaviour = "complete"

    def __init__(self, **kwargs):
        self.model_name = kwargs.get("model_name")
        self.token_usage = dict(USAGE)

    async def run_stream(self):
        yield 'data: {"type": "think"}\n\n'
        if self.behaviour == "raise":
            raise RuntimeError("boom")
        if self.behaviour == "hang":
            await asyncio.Event().wait()
        yield 'data: {"type": "complete"}\n\n'

    async def run_nonstream(self):
        if self.behaviour == "raise":
            raise RuntimeError("boom")
        return {"ok": True}


async def _drain(gen):
    return [e async for e in gen]


@pytest_asyncio.fixture
async def turn(env, monkeypatch):
    monkeypatch.setattr(agent_loop, "AgentLoop", FakeLoop)
    monkeypatch.setattr(FakeLoop, "behaviour", "complete")
    user = await db_mod.create_user("ada", "x")
    conv = await db_mod.create_conversation(title="研究", user_id=user["id"])
    await db_mod.add_message(conv["id"], "user", "q")
    return user["id"], conv["id"]


class TestRecording:
    @pytest.mark.asyncio
    async def test_completed_turn_is_recorded(self, turn):
        uid, cid = turn
        await _drain(agent_loop.stream_qa("q", [], conversation_id=cid))
        [row] = await _usage_rows()
        assert (row["user_id"], row["conversation_id"], row["task_id"]) == (uid, cid, None)
        assert row["total_tokens"] == 120 and row["cached_tokens"] == 40
        assert row["model"]

    @pytest.mark.asyncio
    async def test_failed_turn_is_recorded(self, turn, monkeypatch):
        monkeypatch.setattr(FakeLoop, "behaviour", "raise")
        with pytest.raises(RuntimeError):
            await _drain(agent_loop.stream_qa("q", [], conversation_id=turn[1]))
        assert len(await _usage_rows()) == 1

    @pytest.mark.asyncio
    async def test_cancelled_turn_is_recorded(self, turn, monkeypatch):
        monkeypatch.setattr(FakeLoop, "behaviour", "hang")
        task = asyncio.create_task(_drain(agent_loop.stream_qa("q", [], conversation_id=turn[1])))
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert len(await _usage_rows()) == 1

    @pytest.mark.asyncio
    async def test_stop_button_path_records_through_the_run_registry(self, turn, monkeypatch):
        """The real cancel path: POST /runs/{id}/cancel → cancel_run → the
        driver task, unwinding through the persistence wrapper."""
        monkeypatch.setattr(FakeLoop, "behaviour", "hang")
        monkeypatch.setattr(research, "stream_qa", agent_loop.stream_qa)
        cid = turn[1]
        events = research._stream_with_persistence(user_question="q", history=[], conversation_id=cid)
        run = run_registry.start_run(cid, events, owner=turn[0])
        await asyncio.sleep(0.05)
        assert run_registry.cancel_run(cid) is True
        with pytest.raises(asyncio.CancelledError):
            await run.task
        assert len(await _usage_rows()) == 1

    @pytest.mark.asyncio
    async def test_non_stream_turn_is_recorded(self, turn):
        await agent_loop.non_stream_qa("q", [], conversation_id=turn[1])
        assert len(await _usage_rows()) == 1

    @pytest.mark.asyncio
    async def test_zero_usage_records_nothing(self, turn, monkeypatch):
        monkeypatch.setattr(FakeLoop, "__init__", lambda self, **kw: (
            setattr(self, "model_name", "m"), setattr(self, "token_usage", {"total_tokens": 0}))[0])
        await _drain(agent_loop.stream_qa("q", [], conversation_id=turn[1]))
        assert await _usage_rows() == []

    @pytest.mark.asyncio
    async def test_a_ledger_failure_never_breaks_the_turn(self, turn, monkeypatch):
        async def broken(*a, **k):
            raise RuntimeError("disk full")
        monkeypatch.setattr(db_mod, "record_usage_event", broken)
        events = await _drain(agent_loop.stream_qa("q", [], conversation_id=turn[1]))
        assert any("complete" in e for e in events)

    @pytest.mark.asyncio
    async def test_conversation_deleted_mid_turn_keeps_its_owner(self, turn):
        uid, cid = turn
        gen = agent_loop.stream_qa("q", [], conversation_id=cid)
        await gen.__anext__()
        await db_mod.delete_conversation(cid)
        await _drain(gen)
        [row] = await _usage_rows()
        assert row["user_id"] == uid

    @pytest.mark.asyncio
    async def test_conversation_less_turn_uses_the_caller(self, turn):
        uid, _ = turn
        await _drain(agent_loop.stream_qa("q", [], usage_owner=uid))
        await _drain(agent_loop.stream_qa("q", [], usage_owner="api"))
        await _drain(agent_loop.stream_qa("q", []))  # no known caller: nothing
        assert [r["user_id"] for r in await _usage_rows()] == [uid, None]

    @pytest.mark.asyncio
    async def test_scheduled_fire_vs_user_follow_up(self, env, monkeypatch):
        monkeypatch.setattr(agent_loop, "AgentLoop", FakeLoop)
        monkeypatch.setattr(FakeLoop, "behaviour", "complete")
        uid = (await db_mod.create_user("ada", "x"))["id"]
        conv = await db_mod.create_conversation(title="t", user_id=uid, scheduled_task_id="task-1")
        await db_mod.add_message(conv["id"], "user", "fired", source="scheduled")
        await _drain(agent_loop.stream_qa("fired", [], conversation_id=conv["id"]))
        await db_mod.add_message(conv["id"], "user", "follow-up")
        await _drain(agent_loop.stream_qa("follow-up", [], conversation_id=conv["id"]))
        assert [r["task_id"] for r in await _usage_rows()] == ["task-1", None]

    @pytest.mark.asyncio
    async def test_deleting_and_retrying_never_reduce_the_ledger(self, turn):
        uid, cid = turn
        await _drain(agent_loop.stream_qa("q", [], conversation_id=cid))
        await db_mod.add_message(cid, "assistant", "failed", error="x", token_usage=json.dumps(USAGE))
        await db_mod.prepare_retry(cid, "q")
        await db_mod.delete_conversation(cid)
        assert len(await _usage_rows()) == 1


# ── Backfill ───────────────────────────────────────────────────────────────

class TestBackfill:
    async def _drop_ledger(self):
        async with db_mod._connect() as db:
            await db.execute("DROP TABLE usage_events")
            await db.commit()

    @pytest.mark.asyncio
    async def test_seeds_once_from_messages_and_orphaned_runs(self, env):
        uid = (await db_mod.create_user("ada", "x"))["id"]
        conv = await db_mod.create_conversation(title="t", user_id=uid)
        await db_mod.add_message(conv["id"], "user", "q")
        await db_mod.add_message(conv["id"], "assistant", "a", token_usage=json.dumps(USAGE))
        await db_mod.add_message(conv["id"], "assistant", "none")
        await db_mod.add_message(conv["id"], "assistant", "bad", token_usage="not json")
        task_conv = await db_mod.create_conversation(title="s", user_id=uid, scheduled_task_id="t1")
        await db_mod.add_message(task_conv["id"], "user", "fired", source="scheduled")
        await db_mod.add_message(task_conv["id"], "assistant", "a", token_usage=json.dumps(USAGE))
        async with db_mod._connect() as db:
            await db.execute("PRAGMA foreign_keys=OFF")
            await db.execute(
                "INSERT INTO scheduled_task_runs (task_id, user_id, conversation_id, trigger, status, "
                "started_at, token_usage) VALUES ('t2', ?, NULL, 'manual', 'succeeded', '2026-01-01T00:00:00+00:00', ?)",
                (uid, json.dumps(USAGE)))
            await db.commit()
        await self._drop_ledger()

        await db_mod.init_db()
        rows = await _usage_rows()
        assert [(r["conversation_id"], r["task_id"]) for r in rows] == [
            (conv["id"], None), (task_conv["id"], "t1"), (None, "t2")]
        assert all(r["user_id"] == uid and r["total_tokens"] == 120 for r in rows)

        await db_mod.init_db()  # the next boot adds nothing
        assert len(await _usage_rows()) == 3


    @pytest.mark.asyncio
    async def test_impossible_cached_counts_are_clamped(self, env):
        """Rows from before the cached-count fix hold cached > prompt."""
        uid = (await db_mod.create_user("ada", "x"))["id"]
        conv = await db_mod.create_conversation(title="t", user_id=uid)
        bad = {**USAGE, "cached_tokens": 999}
        await db_mod.add_message(conv["id"], "assistant", "a", token_usage=json.dumps(bad))
        await self._drop_ledger()
        await db_mod.init_db()
        await db_mod.record_usage_event(uid, conv["id"], None, "m", bad)
        assert [r["cached_tokens"] for r in await _usage_rows()] == [100, 100]


# ── Endpoints ──────────────────────────────────────────────────────────────

async def _event(user_id, when, total=100, conv=None, task=None):
    async with db_mod._connect() as db:
        await db.execute(
            "INSERT INTO usage_events (user_id, conversation_id, task_id, prompt_tokens, total_tokens, "
            "cached_tokens, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (user_id, conv, task, total, total, total // 2, when.astimezone(timezone.utc).isoformat()))
        await db.commit()


NOW = datetime.now(timezone.utc)


class TestUsageEndpoints:
    @pytest.mark.asyncio
    async def test_shape_totals_and_dense_days(self, env):
        uid = (await db_mod.create_user("ada", "x"))["id"]
        await _event(uid, NOW)
        await _event(uid, NOW - timedelta(days=200))
        out = await usage.my_usage(days=7, tz="UTC", current=(uid, "ada"))
        assert len(out["daily"]) == 7
        assert out["daily"][-1]["date"] == NOW.date().isoformat()
        assert out["daily"][-1]["total_tokens"] == 100
        assert out["range_total"] == 100
        assert out["cache_hit_rate"] == 0.5
        assert out["summary"]["today"] == 100 and out["summary"]["total"] == 200
        assert out["summary"]["turns"] == 2

    @pytest.mark.asyncio
    async def test_empty_ledger(self, env):
        uid = (await db_mod.create_user("ada", "x"))["id"]
        out = await usage.my_usage(days=7, tz="UTC", current=(uid, "ada"))
        assert out["cache_hit_rate"] is None and out["range_total"] == 0
        assert out["summary"] == {"today": 0, "month": 0, "total": 0, "turns": 0}

    @pytest.mark.asyncio
    async def test_days_bucket_in_the_callers_zone(self, env):
        uid = (await db_mod.create_user("ada", "x"))["id"]
        await _event(uid, NOW)
        utc = await usage.my_usage(days=3, tz="UTC", current=(uid, "ada"))
        fixed = await usage.my_usage(days=3, tz="Pacific/Kiritimati", current=(uid, "ada"))  # UTC+14

        def day(out):
            return next(d["date"] for d in out["daily"] if d["total_tokens"])

        assert day(fixed) == (NOW + timedelta(hours=14)).date().isoformat()
        assert day(utc) == NOW.date().isoformat()

    @pytest.mark.asyncio
    async def test_bad_zone_falls_back(self, env):
        uid = (await db_mod.create_user("ada", "x"))["id"]
        out = await usage.my_usage(days=1, tz="../../etc/passwd", current=(uid, "ada"))
        assert len(out["daily"]) == 1

    @pytest.mark.asyncio
    async def test_users_see_only_their_own(self, env):
        a = (await db_mod.create_user("a", "x"))["id"]
        b = (await db_mod.create_user("b", "x"))["id"]
        conv = await db_mod.create_conversation(title="a 的秘密课题", user_id=a)
        await _event(a, NOW, conv=conv["id"], task="t")
        out = await usage.my_usage(days=7, tz="UTC", current=(b, "b"))
        assert out["summary"]["total"] == 0
        assert out["top_conversations"] == [] and out["top_tasks"] == []

    @pytest.mark.asyncio
    async def test_api_key_sees_the_unowned_rows(self, env):
        a = (await db_mod.create_user("a", "x"))["id"]
        await _event(a, NOW)
        await _event(None, NOW, total=7)
        out = await usage.my_usage(days=7, tz="UTC", current=("api", "api"))
        assert out["summary"]["total"] == 7

    @pytest.mark.asyncio
    async def test_top_lists_keep_deleted_spend_without_a_title(self, env):
        uid = (await db_mod.create_user("ada", "x"))["id"]
        live = await db_mod.create_conversation(title="还在", user_id=uid)
        gone = await db_mod.create_conversation(title="已删", user_id=uid)
        await _event(uid, NOW, total=10, conv=live["id"])
        await _event(uid, NOW, total=50, conv=gone["id"])
        await _event(uid, NOW, total=30, conv=gone["id"], task="vanished-task")
        await db_mod.delete_conversation(gone["id"])
        out = await usage.my_usage(days=7, tz="UTC", current=(uid, "ada"))
        top = out["top_conversations"]
        assert (top[0]["id"], top[0]["title"], top[0]["exists_now"], top[0]["total_tokens"]) == (gone["id"], None, 0, 80)
        assert (top[1]["title"], top[1]["exists_now"]) == ("还在", 1)
        assert out["top_tasks"][0]["name"] is None and out["top_tasks"][0]["total_tokens"] == 30

    @pytest.mark.asyncio
    async def test_admin_view_lists_everyone_with_numbers_only(self, env):
        a = (await db_mod.create_user("a", "x"))["id"]
        await db_mod.create_user("idle", "x")
        conv = await db_mod.create_conversation(title="私密标题", user_id=a)
        await _event(a, NOW, conv=conv["id"])
        await _event(None, NOW, total=7)
        out = await usage.admin_usage(tz="UTC", _admin=("api", "api"))
        rows = {r["username"]: r for r in out["users"]}
        assert rows["a"]["total"] == 100 and rows["a"]["turns"] == 1
        assert rows["idle"]["total"] == 0 and rows["idle"]["last_active"] is None
        assert rows[None]["total"] == 7  # the API key's own row
        assert "私密标题" not in json.dumps(out)

    @pytest.mark.asyncio
    async def test_admin_view_omits_an_idle_api_key(self, env):
        await db_mod.create_user("a", "x")
        out = await usage.admin_usage(tz="UTC", _admin=("api", "api"))
        assert [r["username"] for r in out["users"]] == ["a"]
