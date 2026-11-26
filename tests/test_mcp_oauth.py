"""MCP connectors — OAuth sign-in (mcp_oauth.py + the mcp_connectors flow),
token refresh (rotating refresh tokens, one refresh at a time, dead refresh
token → needs_login), the per-turn token keeper, the live header swap, the
sandbox fallback of 测试连接, and the callback page — against a local fake
server that is both the MCP server and its OAuth authorization server."""

import asyncio
import base64
import hashlib
import json
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import MagicMock

import pytest
import pytest_asyncio

from core import db as db_mod
from features import mcp_connectors as mcp, mcp_oauth
from routers import mcp_servers as api

CLI = mcp.CLI


class FakeOAuthServer:
    def __init__(self):
        self.codes = {}          # code → (challenge, client_id, redirect_uri)
        self.valid_access = set()
        self.refresh_tokens = {}  # refresh token → still valid?
        self.counter = 0
        self.registrations = []
        self.token_requests = []
        self.expires_in = 3600
        self.mcp_auth_headers = []
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _json(self, code, obj, headers=None):
                body = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                if self.path == "/.well-known/oauth-protected-resource/mcp":
                    return self._json(200, {"resource": outer.base + "/mcp",
                                            "authorization_servers": [outer.base],
                                            "scopes_supported": ["read", "write"]})
                if self.path == "/.well-known/oauth-authorization-server":
                    return self._json(200, {
                        "issuer": outer.base,
                        "authorization_endpoint": outer.base + "/authorize",
                        "token_endpoint": outer.base + "/token",
                        "registration_endpoint": outer.base + "/register",
                        "code_challenge_methods_supported": ["S256"],
                        "token_endpoint_auth_methods_supported": ["none", "client_secret_post"]})
                return self._json(404, {})

            def do_DELETE(self):
                self._json(200, {})

            def do_POST(self):
                raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                if self.path == "/register":
                    body = json.loads(raw)
                    outer.registrations.append(body)
                    return self._json(201, {"client_id": f"cid-{len(outer.registrations)}",
                                            "token_endpoint_auth_method": "none"})
                if self.path == "/token":
                    form = dict(urllib.parse.parse_qsl(raw.decode()))
                    outer.token_requests.append(form)
                    return outer.token(self, form)
                if self.path.split("?")[0] == "/mcp":
                    auth = self.headers.get("Authorization") or ""
                    outer.mcp_auth_headers.append(auth)
                    if auth.removeprefix("Bearer ") not in outer.valid_access:
                        return self._json(401, {"error": "unauthorized"}, {
                            "WWW-Authenticate": f'Bearer realm="OAuth", resource_metadata="{outer.base}'
                                                f'/.well-known/oauth-protected-resource/mcp", scope="read"'})
                    msg = json.loads(raw)
                    if "id" not in msg:
                        self.send_response(202)
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    result = ({"protocolVersion": "2025-06-18", "serverInfo": {"name": "fake-oauth"}}
                              if msg["method"] == "initialize" else
                              {"tools": [{"name": "list_pages", "inputSchema": {"type": "object"}}]})
                    return self._json(200, {"jsonrpc": "2.0", "id": msg["id"], "result": result})
                return self._json(404, {})

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def _issue(self, h):
        self.counter += 1
        access, refresh = f"AT{self.counter}", f"RT{self.counter}"
        self.valid_access.add(access)
        self.refresh_tokens[refresh] = True
        return h._json(200, {"access_token": access, "refresh_token": refresh,
                             "token_type": "Bearer", "expires_in": self.expires_in})

    def token(self, h, form):
        if form.get("resource") != self.base + "/mcp":
            return h._json(400, {"error": "invalid_target"})
        if form["grant_type"] == "authorization_code":
            entry = self.codes.pop(form.get("code"), None)
            if not entry:
                return h._json(400, {"error": "invalid_grant"})
            challenge, client_id, redirect = entry
            verified = base64.urlsafe_b64encode(
                hashlib.sha256(form["code_verifier"].encode()).digest()).rstrip(b"=").decode()
            if verified != challenge or form["client_id"] != client_id or form["redirect_uri"] != redirect:
                return h._json(400, {"error": "invalid_grant"})
            return self._issue(h)
        if form["grant_type"] == "refresh_token":
            if not self.refresh_tokens.get(form.get("refresh_token")):
                return h._json(400, {"error": "invalid_grant", "error_description": "used or revoked"})
            self.refresh_tokens[form["refresh_token"]] = False  # rotating
            return self._issue(h)
        return h._json(400, {"error": "unsupported_grant_type"})

    def authorize(self, url):
        """What the user's browser + consent screen would do: returns (state, code)."""
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
        assert q["code_challenge_method"] == "S256" and q["response_type"] == "code"
        code = f"code-{len(self.codes)}-{time.time()}"
        self.codes[code] = (q["code_challenge"], q["client_id"], q["redirect_uri"])
        return q["state"], code

    def close(self):
        self.httpd.shutdown()


@pytest.fixture
def oauth_server(monkeypatch):
    s = FakeOAuthServer()
    # The fake speaks plain http on loopback: lift the https rule and the
    # SSRF guard (both have their own tests).
    monkeypatch.setattr(mcp_oauth, "_https", lambda url, what: url)
    monkeypatch.setattr(mcp, "_guard", lambda url: None)
    yield s
    s.close()


@pytest_asyncio.fixture
async def env(tmp_path, monkeypatch):
    monkeypatch.setattr(db_mod, "DB_PATH", str(tmp_path / "conversations.db"))
    await db_mod.init_db()
    mcp._refresh_locks.clear()
    return tmp_path


async def _user(name="a"):
    return (await db_mod.create_user(name, "x"))["id"]


async def _signed_in(oauth_server, uid):
    row = await db_mod.create_mcp_server(uid, "notes", oauth_server.base + "/mcp", "", None, None, None)
    row = await mcp.test_server(row)
    url = await mcp.oauth_start(row, "http://localhost:7860")
    state, code = oauth_server.authorize(url)
    return await mcp.oauth_callback(state, code)


# ── pure helpers ─────────────────────────────────────────────────────────

class TestHelpers:
    def test_parse_challenge(self):
        p = mcp_oauth.parse_www_authenticate(
            'Bearer realm="OAuth", resource_metadata="https://x.com/.well-known/oauth-protected-resource/mcp", '
            'scope="read write", error="invalid_token"')
        assert p["resource_metadata"].endswith("/mcp") and p["scope"] == "read write"
        assert mcp_oauth.parse_www_authenticate('Basic realm="x"') == {}
        assert mcp_oauth.parse_www_authenticate(None) == {}

    def test_discovery_urls(self):
        assert mcp_oauth.prm_candidates("https://a.com/v1/mcp", None) == [
            "https://a.com/.well-known/oauth-protected-resource/v1/mcp",
            "https://a.com/.well-known/oauth-protected-resource"]
        assert mcp_oauth.prm_candidates("https://a.com/", "https://a.com/x")[0] == "https://a.com/x"
        assert mcp_oauth.as_metadata_candidates("https://a.com") == [
            "https://a.com/.well-known/oauth-authorization-server",
            "https://a.com/.well-known/openid-configuration"]
        assert mcp_oauth.as_metadata_candidates("https://a.com/tenant/")[0] == \
            "https://a.com/.well-known/oauth-authorization-server/tenant"

    def test_pkce_and_authorize_url(self):
        verifier, challenge = mcp_oauth.pkce_pair()
        assert challenge == base64.urlsafe_b64encode(
            hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        url = mcp_oauth.authorize_url(
            {"authorization_endpoint": "https://a.com/authorize", "resource": "https://a.com/mcp", "scopes": "read"},
            {"client_id": "c1", "redirect_uri": "https://me/api/mcp-oauth/callback"}, "st", challenge)
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
        assert q == {"response_type": "code", "client_id": "c1", "redirect_uri": "https://me/api/mcp-oauth/callback",
                     "state": "st", "code_challenge": challenge, "code_challenge_method": "S256",
                     "resource": "https://a.com/mcp", "scope": "read"}

    def test_endpoints_must_be_https(self):
        with pytest.raises(mcp_oauth.OAuthError):
            mcp_oauth._https("http://a.com/token", "token_endpoint")


# ── the sign-in flow ─────────────────────────────────────────────────────

class TestFlow:
    @pytest.mark.asyncio
    async def test_discover_register_sign_in_and_use(self, env, oauth_server):
        uid = await _user()
        row = await db_mod.create_mcp_server(uid, "notes", oauth_server.base + "/mcp", "", None, None, None)
        row = await mcp.test_server(row)
        assert row["oauth"]["status"] == "needs_login" and row["check_error"] is None
        assert row["oauth"]["token_endpoint"] == oauth_server.base + "/token"
        assert row["oauth"]["scopes"] == "read"  # the challenge's scope wins
        assert mcp.public_row(row)["oauth"]["status"] == "needs_login"
        # Not usable before sign-in, but the agent is told it is there and why.
        ctx = await mcp.mcp_context({"id": "c", "user_id": uid})
        assert ctx.servers == [] and ctx.secrets == []
        assert ctx.unavailable == [{"name": "notes", "reason": mcp.UNAVAILABLE_NEEDS_LOGIN}]

        url = await mcp.oauth_start(row, "http://localhost:7860")
        assert len(oauth_server.registrations) == 1
        reg = oauth_server.registrations[0]
        assert reg["redirect_uris"] == ["http://localhost:7860/api/mcp-oauth/callback"]
        assert reg["token_endpoint_auth_method"] == "none"
        await mcp.oauth_start(await db_mod.get_mcp_server(row["id"]), "http://localhost:7860")
        assert len(oauth_server.registrations) == 1  # the client is reused

        state, code = oauth_server.authorize(url)
        row = await mcp.oauth_callback(state, code)
        assert row["oauth"]["status"] == "authorized" and row["tools"] == [{"name": "list_pages", "description": "",
                                                                                "read_only": None, "destructive": None}]
        assert oauth_server.mcp_auth_headers[-1] == "Bearer AT1"
        assert "AT1" not in json.dumps(mcp.public_row(row)) and "RT1" not in json.dumps(mcp.public_row(row))
        with pytest.raises(mcp_oauth.OAuthError, match="过期或无效"):
            await mcp.oauth_callback(state, code)  # state is single-use

        ctx = await mcp.mcp_context({"id": "c", "user_id": uid})
        assert ctx.servers[0]["name"] == "notes"
        sec = ctx.secrets[0]
        assert sec["value"] == "Bearer AT1" and sec["oauth"] and sec["expires_at"] > time.time() + 3000
        assert mcp.network_rules(ctx) == {"127.0.0.1": [{"transform": {"headers": {"Authorization": "Bearer AT1"}}}]}
        assert mcp.prompt_info(ctx)["servers"][0]["auth"] is True

    @pytest.mark.asyncio
    async def test_refresh_rotates_once_under_concurrency(self, env, oauth_server):
        uid = await _user()
        row = await _signed_in(oauth_server, uid)
        await db_mod.update_mcp_server(row["id"], oauth=dict(row["oauth"], expires_at=time.time() + 5))
        results = await asyncio.gather(*(mcp.ensure_fresh(row["id"], 600) for _ in range(3)))
        assert {r[0] for r in results} == {"AT2"}
        assert [f["grant_type"] for f in oauth_server.token_requests].count("refresh_token") == 1
        bundle = mcp._bundle(await db_mod.get_mcp_server(row["id"]))
        assert bundle["refresh_token"] == "RT2"  # the rotated one is kept

    @pytest.mark.asyncio
    async def test_dead_refresh_token_needs_login(self, env, oauth_server):
        uid = await _user()
        row = await _signed_in(oauth_server, uid)
        oauth_server.refresh_tokens["RT1"] = False  # revoked
        await db_mod.update_mcp_server(row["id"], oauth=dict(row["oauth"], expires_at=time.time() + 5))
        assert await mcp.ensure_fresh(row["id"], 600) is None
        row = await db_mod.get_mcp_server(row["id"])
        assert row["oauth"]["status"] == "needs_login" and "重新登录" in row["check_error"]
        assert "access_token" not in mcp._bundle(row)
        ctx = await mcp.mcp_context({"id": "c", "user_id": uid})
        assert ctx.servers == [] and ctx.unavailable[0]["reason"] == mcp.UNAVAILABLE_NEEDS_LOGIN

    @pytest.mark.asyncio
    async def test_expired_token_with_a_failing_refresh_is_temporary(self, env, oauth_server, monkeypatch):
        """The stored status stays `authorized`, so the page shows nothing:
        the turn's prompt is the only place this failure can surface."""
        uid = await _user()
        row = await _signed_in(oauth_server, uid)
        await db_mod.update_mcp_server(row["id"], oauth=dict(row["oauth"], expires_at=time.time() - 5))

        def down(*a, **k):
            raise mcp_oauth.OAuthError("network down")

        monkeypatch.setattr(mcp_oauth, "refresh", down)
        ctx = await mcp.mcp_context({"id": "c", "user_id": uid})
        assert ctx.servers == [] and ctx.secrets == []
        assert ctx.unavailable == [{"name": "notes", "reason": mcp.UNAVAILABLE_TEMPORARY}]
        assert (await db_mod.get_mcp_server(row["id"]))["oauth"]["status"] == "authorized"

    @pytest.mark.asyncio
    async def test_revoked_access_token_on_test_and_logout(self, env, oauth_server):
        uid = await _user()
        row = await _signed_in(oauth_server, uid)
        oauth_server.valid_access.clear()
        row = await mcp.test_server(row)
        assert row["oauth"]["status"] == "needs_login" and "登录已失效" in row["check_error"]

        row = await _signed_in(oauth_server, await _user("b"))
        row = await mcp.oauth_logout(row)
        assert row["oauth"]["status"] == "needs_login" and row["oauth"]["client"]  # registration kept
        assert row["check_error"] is None

    @pytest.mark.asyncio
    async def test_header_credential_wins_and_url_change_resets(self, env, oauth_server, monkeypatch):
        uid = await _user()
        row = await _signed_in(oauth_server, uid)
        cur = (uid, "a")
        monkeypatch.setattr(mcp, "check_url", lambda url: url)  # the fake is http on 127.0.0.1
        out = await api.update_server(row["id"], api.ServerUpdate(url=oauth_server.base + "/mcp?v=2"), current=cur)
        assert out["oauth"], out["check_error"]
        assert out["oauth"]["status"] == "needs_login"  # rediscovered for the new URL, tokens gone
        assert "access_token" not in mcp._bundle(await db_mod.get_mcp_server(row["id"]))


# ── the per-turn keeper + live header swap ───────────────────────────────

class TestKeeper:
    @pytest.mark.asyncio
    async def test_keeper_refreshes_before_expiry(self, env, oauth_server, monkeypatch):
        uid = await _user()
        row = await _signed_in(oauth_server, uid)
        ctx = await mcp.mcp_context({"id": "c", "user_id": uid})
        monkeypatch.setattr(mcp.config, "mcp_oauth_refresh_ahead_seconds", 300)
        ctx.secrets[0]["expires_at"] = time.time() + 200  # already inside the window
        await db_mod.update_mcp_server(row["id"], oauth=dict(row["oauth"], expires_at=time.time() + 200))
        real_sleep = asyncio.sleep
        monkeypatch.setattr(mcp.asyncio, "sleep", lambda s: real_sleep(0))
        applied = []

        async def apply(host, header, value, old):
            applied.append((host, header, value, old))
            oauth_server.expires_in = None  # the next token never expires → keeper stops

        oauth_server.expires_in = 3600
        task = asyncio.create_task(mcp.keep_fresh(ctx, apply))
        for _ in range(50):
            if applied:
                break
            await real_sleep(0.05)
        task.cancel()
        assert applied == [("127.0.0.1", "Authorization", "Bearer AT2", "Bearer AT1")]

    @pytest.mark.asyncio
    async def test_set_network_header_swaps_live_and_respects_skill(self):
        from sandbox.sandbox_manager import SharedSandboxContext
        ctx = SharedSandboxContext()
        ctx.extra_network_rules = {"h.com": [{"transform": {"headers": {"Authorization": "Bearer OLDTOKEN12345"}}}]}
        ctx.sbx = MagicMock()
        assert await ctx.set_network_header("h.com", "Authorization", "Bearer NEWTOKEN12345", replaces="Bearer OLDTOKEN12345")
        rules = ctx.sbx.update_network.call_args.args[0]["rules"]
        assert rules["h.com"][0]["transform"]["headers"]["Authorization"] == "Bearer NEWTOKEN12345"
        assert "NEWTOKEN12345" not in mcp.redact_secrets("x Bearer NEWTOKEN12345")
        # A skill's value on the same host + header is not ours to replace.
        assert not await ctx.set_network_header("h.com", "Authorization", "Bearer X", replaces="Bearer OLDTOKEN12345")
        ctx.sbx = None
        await ctx.cleanup()


# ── 测试连接 fallback + CLI probe + callback page ─────────────────────────

class TestFallbackAndPages:
    @pytest.mark.asyncio
    async def test_unreachable_backend_retests_in_sandbox(self, env, monkeypatch):
        uid = await _user()
        row = await db_mod.create_mcp_server(uid, "gh", "https://api.gh.example/mcp/", "", "Authorization",
                                             "Bearer {value}", mcp.skills_mod.encrypt_secret("PAT123456789"))

        def unreachable(url, headers):
            raise CLI.McpError("cannot reach the MCP server (api.gh.example): reset", "network")

        seen = {}

        async def fake_sandbox(r, headers):
            seen["headers"] = headers
            return {"ok": True, "server_info": {"name": "gh"}, "protocol": "2025-06-18",
                    "instructions": "", "tools": [{"name": "get_me", "description": "Me"}]}

        monkeypatch.setattr(mcp, "_probe_blocking", unreachable)
        monkeypatch.setattr(mcp, "_probe_in_sandbox", fake_sandbox)
        row = await mcp.test_server(row)
        assert row["check_error"] is None and row["server_info"]["checked_via"] == "sandbox"
        assert row["tools"] == [{"name": "get_me", "description": "Me", "read_only": None, "destructive": None}]
        assert seen["headers"] == {"Authorization": "Bearer PAT123456789"}  # rides the proxy rule there

        async def sandbox_401(r, headers):
            return {"ok": False, "status": 401, "error": "auth"}
        monkeypatch.setattr(mcp, "_probe_in_sandbox", sandbox_401)
        row2 = await db_mod.create_mcp_server(uid, "gh2", "https://api.gh.example/mcp/", "", None, None, None)
        row2 = await mcp.test_server(row2)
        assert "后端网络连不上" in row2["check_error"] and "个人 token" in row2["check_error"]

        monkeypatch.setattr(mcp.config, "mcp_test_sandbox_fallback", False)
        row3 = await mcp.test_server(row2)
        assert "cannot reach" in row3["check_error"]

    def test_cli_probe_reports_json(self, oauth_server, tmp_path, monkeypatch, capsys):
        cfg = tmp_path / "servers.json"
        cfg.write_text(json.dumps({"servers": [{"name": "notes", "url": oauth_server.base + "/mcp"}]}))
        monkeypatch.setenv("DRA_MCP_CONFIG", str(cfg))
        assert CLI.main(["probe", "notes", "--timeout", "10"]) == 0
        out = json.loads(capsys.readouterr().out)
        assert out["ok"] is False and out["status"] == 401 and "resource_metadata" in out["www_authenticate"]
        oauth_server.valid_access.add("T")
        client = CLI.McpClient(oauth_server.base + "/mcp", headers={"Authorization": "Bearer T"}, timeout=10)
        with client:
            assert client.list_tools()[0]["name"] == "list_pages"

    @pytest.mark.asyncio
    async def test_callback_page_escapes_and_burns_state(self, env, oauth_server):
        resp = await api.oauth_callback(state="", code="", error="access_denied",
                                        error_description="<script>alert(1)</script>")
        body = resp.body.decode()
        assert resp.status_code == 400 and "<script>alert(1)" not in body and "&lt;script&gt;" in body
        assert 'window.opener.postMessage({"type": "dra-mcp-oauth", "ok": false}, window.location.origin)' in body

        uid = await _user()
        row = await db_mod.create_mcp_server(uid, "notes", oauth_server.base + "/mcp", "", None, None, None)
        row = await mcp.test_server(row)
        url = await mcp.oauth_start(row, "http://localhost:7860")
        state, code = oauth_server.authorize(url)
        resp = await api.oauth_callback(state=state, code=code)
        assert resp.status_code == 200 and "发现 1 个工具" in resp.body.decode()
        assert resp.headers["cache-control"] == "no-store"

    @pytest.mark.asyncio
    async def test_start_endpoint_callback_base(self, env, oauth_server, monkeypatch):
        uid = await _user()
        row = await db_mod.create_mcp_server(uid, "notes", oauth_server.base + "/mcp", "", None, None, None)
        await mcp.test_server(row)
        cur = (uid, "a")
        out = await api.oauth_start(row["id"], api.OAuthStart(origin="http://localhost:7860"), current=cur)
        assert "redirect_uri=http%3A%2F%2Flocalhost%3A7860%2Fapi%2Fmcp-oauth%2Fcallback" in out["authorize_url"]
        from fastapi import HTTPException
        with pytest.raises(HTTPException):
            await api.oauth_start(row["id"], api.OAuthStart(origin="javascript:alert(1)"), current=cur)
        monkeypatch.setattr(api.config, "public_base_url", "https://www.example.cn")
        out = await api.oauth_start(row["id"], api.OAuthStart(origin="http://evil.test"), current=cur)
        assert "redirect_uri=https%3A%2F%2Fwww.example.cn%2Fapi%2Fmcp-oauth%2Fcallback" in out["authorize_url"]
        with pytest.raises(HTTPException) as e:
            await api.oauth_start(row["id"], api.OAuthStart(), current=(await _user("b"), "b"))
        assert e.value.status_code == 404
