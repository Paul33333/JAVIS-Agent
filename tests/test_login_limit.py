"""Password guessing is throttled (login_limit.py), over HTTP and as a unit."""

import asyncio
import importlib

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from core import auth, db as db_mod, login_limit as ll
from routers import accounts


@pytest.fixture
def clock(monkeypatch):
    t = [1000.0]
    monkeypatch.setattr(ll, "_now", lambda: t[0])
    return t


@pytest_asyncio.fixture
async def client(tmp_path, monkeypatch):
    monkeypatch.setattr(db_mod, "DB_PATH", str(tmp_path / "t.db"))
    await db_mod.init_db()
    # bcrypt is ~250 ms a call; what is counted does not depend on it.
    monkeypatch.setattr(accounts, "verify_password", lambda plain, hashed: plain == hashed)
    await db_mod.create_user("alice", "right-password")
    app = importlib.import_module("server").app
    clients = []

    def at(host):
        c = AsyncClient(transport=ASGITransport(app=app, client=(host, 1)), base_url="http://t")
        clients.append(c)
        return c

    yield at
    for c in clients:
        await c.aclose()


def _login(c, password, username="alice"):
    return c.post("/auth/login", json={"username": username, "password": password})


@pytest.mark.asyncio
async def test_too_many_wrong_passwords_are_refused_then_forgiven(client, clock):
    c = client("198.51.100.1")
    codes = [(await _login(c, "wrong")).status_code for _ in range(ll.MAX_PER_USER_AND_ADDRESS)]
    assert set(codes) == {401}
    r = await _login(c, "right-password")  # refused before the password is looked at
    assert r.status_code == 429 and "分钟后再试" in r.json()["detail"]
    assert int(r.headers["Retry-After"]) == ll.WINDOW_SECONDS + 1
    # Elsewhere the owner still gets in, and refused tries do not extend the wait.
    assert (await _login(client("198.51.100.2"), "right-password")).status_code == 200
    clock[0] += ll.WINDOW_SECONDS + 1
    assert (await _login(c, "right-password")).status_code == 200


@pytest.mark.asyncio
async def test_a_parallel_burst_gets_no_extra_guesses(client):
    c = client("198.51.100.1")
    codes = [r.status_code for r in await asyncio.gather(*(_login(c, "wrong") for _ in range(30)))]
    assert codes.count(401) == ll.MAX_PER_USER_AND_ADDRESS and codes.count(429) == 30 - codes.count(401)


@pytest.mark.asyncio
async def test_a_right_password_starts_over(client):
    c = client("198.51.100.1")
    for _ in range(2):
        for _ in range(ll.MAX_PER_USER_AND_ADDRESS - 1):
            assert (await _login(c, "wrong")).status_code == 401
        assert (await _login(c, "right-password")).status_code == 200
        assert ("pair", "alice", "198.51.100.1") not in ll._failures


@pytest.mark.asyncio
async def test_one_address_trying_many_usernames(client):
    c = client("198.51.100.1")
    codes = [(await _login(c, "wrong", f"user{i}")).status_code for i in range(ll.MAX_PER_ADDRESS + 5)]
    assert codes == [401] * ll.MAX_PER_ADDRESS + [429] * 5


@pytest.mark.asyncio
async def test_changing_the_password_is_no_way_to_guess_it(client):
    user = await db_mod.get_user_by_username("alice")
    c = client("198.51.100.1")
    headers = {"Authorization": f"Bearer {auth.create_access_token(user['id'], 'alice')}"}
    body = {"current_password": "wrong", "new_password": "another-password"}
    codes = [(await c.post("/auth/password", json=body, headers=headers)).status_code
             for _ in range(ll.MAX_PER_USER_AND_ADDRESS + 1)]
    assert codes == [400] * ll.MAX_PER_USER_AND_ADDRESS + [429]


def test_many_addresses_guessing_one_account(clock):
    waits = [ll.begin(ll.login_keys("alice", f"198.51.100.{i}")) for i in range(ll.MAX_PER_USER + 1)]
    assert waits[:-1] == [0] * ll.MAX_PER_USER and waits[-1] > 0


def test_an_own_login_does_not_reset_an_attack_beside_it(clock):
    for i in range(20):
        ll.begin(ll.login_keys("alice", f"198.51.100.{i}"))
    mine = ll.login_keys("alice", "203.0.113.5")
    assert ll.begin(mine) == 0
    ll.succeeded(mine)
    assert len(ll._failures[("user", "alice")]) == 20
    assert ("pair", "alice", "203.0.113.5") not in ll._failures
    assert ("address", "203.0.113.5") not in ll._failures


def test_addresses():
    assert ll.client_address("2001:db8:1:2::9") == ll.client_address("2001:db8:1:2:ffff::1")
    assert ll.client_address("2001:db8:1:2::9") != ll.client_address("2001:db8:1:3::9")
    assert ll.client_address("::ffff:198.51.100.7") == "198.51.100.7"
    assert ll.client_address("fe80::1%en0") and ll.client_address(None) == "?"


def test_memory_is_bounded(clock, monkeypatch):
    monkeypatch.setattr(ll, "MAX_KEYS", 50)
    for i in range(500):
        ll.begin(ll.login_keys(f"u{i}", f"198.51.{i % 250}.{i % 7}"))
    assert len(ll._failures) <= 50 + 3


@pytest.mark.asyncio
async def test_api_docs_are_off_by_default(client, monkeypatch):
    c = client("198.51.100.1")
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert (await c.get(path)).status_code == 404
    from core import config
    assert config.AgentConfig().api_docs is False
    monkeypatch.setenv("DRA_API_DOCS", "1")
    assert config.AgentConfig().api_docs is True
