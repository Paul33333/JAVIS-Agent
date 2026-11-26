"""Javis Web Push (javis_push.py, javis.md §P3.23): endpoint allowlist,
payload encryption, VAPID header, subscriptions, sending, and how
notify_owner chooses between push, the host notification and the web UI."""

import asyncio
import json
import os
import stat
from types import SimpleNamespace

import http_ece
import httpx
import pytest
import pytest_asyncio
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from fastapi import HTTPException

from core import db as db_mod, user_events
from core.config import config
from javis import javis, javis_db, javis_push

# Imported here, not in a test: conftest reloads `config` for every test, so a
# module first imported inside one would hold another object than `config`.
from routers import accounts, javis as api

FCM = "https://fcm.googleapis.com/fcm/send/abc123"


@pytest_asyncio.fixture
async def tmp_db(tmp_path, monkeypatch):
    monkeypatch.setattr(db_mod, "DB_PATH", str(tmp_path / "conversations.db"))
    monkeypatch.setattr(config, "javis_vapid_key_file", str(tmp_path / "keys" / "vapid.pem"))
    monkeypatch.setattr(config, "javis_push_enabled", True)
    javis_push._reset_for_tests()
    await db_mod.init_db()
    yield
    javis_push._reset_for_tests()


def _receiver():
    """A browser's side of a subscription: its key pair and auth secret."""
    key = ec.generate_private_key(ec.SECP256R1())
    auth = os.urandom(16)
    pub = javis_push._b64url(key.public_key().public_bytes(Encoding.X962, PublicFormat.UncompressedPoint))
    return key, auth, {"p256dh": pub, "auth": javis_push._b64url(auth)}


async def _owner(name="ada"):
    return (await db_mod.create_user(name, "x"))["id"]


async def _subscribe(owner, endpoint=FCM, keys=None):
    keys = keys or _receiver()[2]
    await javis_db.upsert_push_subscription(owner, endpoint, keys["p256dh"], keys["auth"], "UA", 10)


class TestEndpointAllowlist:
    @pytest.mark.parametrize("url,ok", [
        (FCM, True),
        ("https://web.push.apple.com/QGuQ", True),
        ("https://updates.push.services.mozilla.com/wpush/v2/x", True),
        ("https://wns2-by3p.notify.windows.com/w/?token=x", True),
        ("http://fcm.googleapis.com/fcm/send/x", False),              # not https
        ("https://fcm.googleapis.com.evil.example/x", False),          # suffix trick
        ("https://evilpush.apple.com/x", False),                       # not a subdomain
        ("https://user@fcm.googleapis.com/x", False),                  # credentials
        ("https://fcm.googleapis.com:8443/x", False),                  # other port
        ("https://127.0.0.1/x", False),
        ("https://fcm.googleapis.com/" + "a" * 3000, False),           # too long
        ("not a url", False),
    ])
    def test_only_known_push_services(self, url, ok):
        assert javis_push.endpoint_allowed(url) is ok

    def test_keys_are_checked(self):
        keys = _receiver()[2]
        assert javis_push.check_subscription(FCM, keys["p256dh"], keys["auth"]) is None
        assert "known push service" in javis_push.check_subscription("https://example.com/x", keys["p256dh"], keys["auth"])
        assert "P-256" in javis_push.check_subscription(FCM, javis_push._b64url(b"\x04" * 10), keys["auth"])
        assert "16 bytes" in javis_push.check_subscription(FCM, keys["p256dh"], javis_push._b64url(b"x" * 8))
        assert "base64url" in javis_push.check_subscription(FCM, keys["p256dh"], "!!!")


class TestCrypto:
    def test_the_browser_can_decrypt_it(self):
        key, auth, keys = _receiver()
        data = javis_push.payload(7, "先生，到点了", "conv1")
        body = javis_push.encrypt(data, keys["p256dh"], keys["auth"])
        assert data not in body
        clear = http_ece.decrypt(body, private_key=key, auth_secret=auth, version="aes128gcm")
        assert json.loads(clear) == {"id": 7, "title": "Javis", "body": "先生，到点了", "url": "/chat/conv1"}

    def test_payload_is_one_line_and_capped(self, monkeypatch):
        monkeypatch.setattr(config, "javis_push_body_max_chars", 10)
        p = json.loads(javis_push.payload(1, "一二三\n四五六七八九十十一十二", None))
        assert p["body"] == "一二三 四五六七八…" and p["url"] == "/"

    @pytest.mark.asyncio
    async def test_vapid_key_is_made_once_private_and_reused(self, tmp_db):
        k1 = javis_push.public_key()
        path = config.javis_vapid_key_file
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
        javis_push._reset_for_tests()
        assert javis_push.public_key() == k1           # read back, not remade
        assert len(javis_push._b64url_decode(k1)) == 65

    @pytest.mark.asyncio
    async def test_headers(self, tmp_db, monkeypatch):
        monkeypatch.setattr(config, "javis_push_contact", "mailto:ops@example.com")
        h = javis_push.headers(FCM)
        assert h["Authorization"].startswith("vapid t=") and ",k=" in h["Authorization"]
        token = h["Authorization"].split("t=", 1)[1].split(",", 1)[0]
        claims = json.loads(javis_push._b64url_decode(token.split(".")[1]))
        assert claims["aud"] == "https://fcm.googleapis.com" and claims["sub"] == "mailto:ops@example.com"
        assert h["Content-Encoding"] == "aes128gcm" and h["Urgency"] == "high"
        assert h["TTL"] == str(config.javis_push_ttl_seconds)


class TestSubscriptions:
    @pytest.mark.asyncio
    async def test_owner_only_validated_and_capped(self, tmp_db, monkeypatch):
        o = await _owner()
        guest = await _owner("guest")
        req = SimpleNamespace(headers={"user-agent": "Chrome"})
        keys = _receiver()[2]
        with pytest.raises(HTTPException) as e:
            await api.javis_push_key(current=(guest, "guest"))
        assert e.value.status_code == 404
        with pytest.raises(HTTPException) as e:
            await api.javis_push_subscribe(api.PushSubscriptionBody(endpoint=FCM, keys=keys), req, current=(guest, "guest"))
        assert e.value.status_code == 404
        with pytest.raises(HTTPException) as e:
            await api.javis_push_subscribe(
                api.PushSubscriptionBody(endpoint="https://169.254.169.254/latest", keys=keys), req, current=(o, "ada"))
        assert e.value.status_code == 400

        k = await api.javis_push_key(current=(o, "ada"))
        assert k["enabled"] and k["public_key"] and k["devices"] == 0
        out = await api.javis_push_subscribe(api.PushSubscriptionBody(endpoint=FCM, keys=keys), req, current=(o, "ada"))
        assert out["devices"] == 1
        # The same browser again: one row, not two.
        await api.javis_push_subscribe(api.PushSubscriptionBody(endpoint=FCM, keys=keys), req, current=(o, "ada"))
        rows = await javis_db.list_push_subscriptions(o)
        assert len(rows) == 1 and rows[0]["user_agent"] == "Chrome"

        assert (await api.javis_push_unsubscribe(api.PushUnsubscribeBody(endpoint=FCM), current=(o, "ada")))["removed"] == 1
        assert await javis_db.count_push_subscriptions(o) == 0

        monkeypatch.setattr(config, "javis_push_enabled", False)
        assert (await api.javis_push_key(current=(o, "ada")))["enabled"] is False
        with pytest.raises(HTTPException) as e:
            await api.javis_push_subscribe(api.PushSubscriptionBody(endpoint=FCM, keys=keys), req, current=(o, "ada"))
        assert e.value.status_code == 409

    @pytest.mark.asyncio
    async def test_a_browser_moves_with_its_account_and_the_cap_drops_the_stalest(self, tmp_db):
        a, b = await _owner("a"), await _owner("b")
        await _subscribe(a)
        await _subscribe(b)                         # the same endpoint, logged in as b
        assert await javis_db.count_push_subscriptions(a) == 0
        assert await javis_db.count_push_subscriptions(b) == 1
        for i in range(4):
            keys = _receiver()[2]
            await javis_db.upsert_push_subscription(b, f"{FCM}/{i}", keys["p256dh"], keys["auth"], "", 3)
        endpoints = [r["endpoint"] for r in await javis_db.list_push_subscriptions(b)]
        assert endpoints == [f"{FCM}/1", f"{FCM}/2", f"{FCM}/3"]

    @pytest.mark.asyncio
    async def test_changing_the_password_drops_every_browser(self, tmp_db, monkeypatch):
        from types import SimpleNamespace
        o = await _owner()
        await _subscribe(o)
        monkeypatch.setattr(accounts, "verify_password", lambda pw, h: True)
        req = SimpleNamespace(current_password="old", new_password="new-password-123")
        out = await accounts.auth_change_password(req, current=(o, "ada"))
        assert out["token"] and await javis_db.count_push_subscriptions(o) == 0

    @pytest.mark.asyncio
    async def test_disabling_an_account_drops_its_browsers(self, tmp_db):
        admin = await _owner("admin")
        other = await _owner("other")
        await _subscribe(other)
        await accounts.admin_disable_user(other, _admin=(admin, "admin"))
        assert await javis_db.count_push_subscriptions(other) == 0
        await accounts.admin_enable_user(other, _admin=(admin, "admin"))


class TestSend:
    @pytest.mark.asyncio
    async def test_delivers_encrypted_with_vapid(self, tmp_db):
        o = await _owner()
        key, auth, keys = _receiver()
        await _subscribe(o, keys=keys)
        seen = []

        def handler(request):
            seen.append(request)
            return httpx.Response(201)
        n = await javis_push.send(o, 5, "喝水", "c1", transport=httpx.MockTransport(handler))
        assert n == 1
        (r,) = seen
        assert str(r.url) == FCM and r.headers["authorization"].startswith("vapid ")
        assert json.loads(http_ece.decrypt(r.content, private_key=key, auth_secret=auth,
                                           version="aes128gcm"))["body"] == "喝水"
        (row,) = await javis_db.list_push_subscriptions(o)
        assert row["last_ok_at"] and row["failures"] == 0

    @pytest.mark.asyncio
    async def test_gone_drops_and_failures_count(self, tmp_db, monkeypatch):
        o = await _owner()
        await _subscribe(o)
        status = {"code": 500}
        transport = httpx.MockTransport(lambda r: httpx.Response(status["code"]))
        monkeypatch.setattr(config, "javis_push_max_failures", 2)
        await javis_push.send(o, 1, "x", None, transport=transport)
        assert (await javis_db.list_push_subscriptions(o))[0]["failures"] == 1
        await javis_push.send(o, 2, "x", None, transport=transport)
        assert await javis_db.count_push_subscriptions(o) == 0
        await _subscribe(o)
        status["code"] = 410
        await javis_push.send(o, 3, "x", None, transport=transport)
        assert await javis_db.count_push_subscriptions(o) == 0

    @pytest.mark.asyncio
    async def test_redirects_are_not_followed_and_errors_never_raise(self, tmp_db):
        o = await _owner()
        await _subscribe(o)
        hits = []

        def redirect(request):
            hits.append(str(request.url))
            return httpx.Response(307, headers={"location": "http://127.0.0.1:6333/admin"})
        await javis_push.send(o, 1, "x", None, transport=httpx.MockTransport(redirect))
        assert hits == [FCM]
        assert (await javis_db.list_push_subscriptions(o))[0]["failures"] == 1

        def boom(request):
            raise httpx.ConnectError("blocked")
        assert await javis_push.send(o, 2, "x", None, transport=httpx.MockTransport(boom)) == 1

    @pytest.mark.asyncio
    async def test_a_row_off_the_allowlist_is_dropped_unsent(self, tmp_db):
        o = await _owner()
        await _subscribe(o, endpoint="https://internal.example/x")   # bypassing the endpoint's check
        hits = []
        await javis_push.send(o, 1, "x", None, transport=httpx.MockTransport(lambda r: hits.append(r) or httpx.Response(201)))
        assert hits == [] and await javis_db.count_push_subscriptions(o) == 0

    @pytest.mark.asyncio
    async def test_the_real_path_runs_the_ssrf_guard(self, tmp_db, monkeypatch):
        o = await _owner()
        await _subscribe(o)
        guarded = []
        monkeypatch.setattr(javis_push, "_guard", lambda url: guarded.append(url) or (_ for _ in ()).throw(ValueError("private")))
        await javis_push.send(o, 1, "x", None)
        assert guarded == [FCM]
        assert (await javis_db.list_push_subscriptions(o))[0]["failures"] == 1


class TestNotifyOwner:
    @pytest.mark.asyncio
    async def test_push_when_subscribed_else_host_or_web(self, tmp_db, monkeypatch):
        o = await _owner()
        conv = await javis.mainline(o)
        sent, native = [], []

        async def fake_send(owner, nid, text, conv_id, transport=None):
            sent.append((owner, text, conv_id))
            return 1
        monkeypatch.setattr(javis_push, "send", fake_send)
        monkeypatch.setattr(javis, "native_notify", lambda text: native.append(text) or True)
        monkeypatch.setattr(config, "javis_native_notify", True)
        monkeypatch.setattr(user_events, "subscriber_count", lambda uid=None: 0)

        # No subscription, no web UI: the host's notification.
        assert await javis.notify_owner(o, "一", conv["id"]) == "native"
        # Subscribed: push, and no osascript even with no web UI connected.
        await _subscribe(o)
        code, text = await javis.tool_call(conv["id"], {"tool": "notify", "text": "二"}, {})
        await asyncio.sleep(0.05)
        assert code == 0 and "push notification" in text
        assert sent == [(o, "二", conv["id"])] and native == ["一"]
        # Push off on this server: back to the old rule.
        monkeypatch.setattr(config, "javis_push_enabled", False)
        monkeypatch.setattr(user_events, "subscriber_count", lambda uid=None: 1)
        assert await javis.notify_owner(o, "三", conv["id"]) == "web"
        await asyncio.sleep(0.05)
        assert len(sent) == 1 and native == ["一"]
