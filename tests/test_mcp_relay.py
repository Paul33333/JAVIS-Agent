"""The MCP relay of unattended turns (mcp_relay.py, javis.md §P3.25): the
read-only check, the endpoint (token, connector, forwarding, streaming, no
redirects, the credential as it is now), where the sandbox reaches it, the
turn wiring and the CLI side."""

import importlib.util
import json
import os

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI

from core import db as db_mod
from features import mcp_connectors as mcp, mcp_relay, skills as skills_mod

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
URL = "https://mcp.broker.test/mcp"


def _call(name, rid=7):
    return json.dumps({"jsonrpc": "2.0", "id": rid, "method": "tools/call",
                       "params": {"name": name, "arguments": {}}}).encode()


@pytest.fixture
def relay(monkeypatch):
    """The relay app, with the connector side mocked: `seen` gets every
    request that reached the 'server', `reply` decides the answer."""
    monkeypatch.setattr(mcp_relay, "_turns", {})
    guarded = []
    monkeypatch.setattr(mcp_relay, "_guard", lambda url: guarded.append(url))
    seen = []
    state = {"reply": lambda req: httpx.Response(200, json={"jsonrpc": "2.0", "id": 7, "result": {}},
                                                 headers={"Mcp-Session-Id": "s-1"})}
    real = httpx.AsyncClient

    def client(**kw):
        def handler(req):
            seen.append(req)
            return state["reply"](req)
        return real(transport=httpx.MockTransport(handler), **kw)
    monkeypatch.setattr(mcp_relay.httpx, "AsyncClient", client)
    app = FastAPI()
    app.include_router(mcp_relay.router)
    secret = {"header": "Authorization", "value": "Bearer REAL"}
    token = mcp_relay.register([{"name": "broker", "url": URL, "secret": secret, "allowed": ["quote"]}])

    async def send(body=b"", method="POST", name="broker", tok=None, headers=None):
        h = {mcp_relay.TOKEN_HEADER: token if tok is None else tok, "Content-Type": "application/json",
             "Accept": "application/json, text/event-stream", **(headers or {})}
        async with real(transport=httpx.ASGITransport(app=app), base_url="http://relay") as c:
            return await c.request(method, f"/mcp-relay/{name}", content=body, headers=h)
    return {"send": send, "seen": seen, "state": state, "secret": secret, "token": token,
            "guarded": guarded, "real": real, "app": app}


class TestCheck:
    def test_check_tool_calls(self):
        allowed = frozenset({"quote"})
        mcp_relay.check_tool_calls(b"", allowed)
        mcp_relay.check_tool_calls(_call("quote"), allowed)
        mcp_relay.check_tool_calls(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).encode(), allowed)
        for body in (_call("submit_order"), b"[" + _call("quote") + b"," + _call("x") + b"]",
                     b"not json", json.dumps({"method": "tools/call", "params": "x"}).encode(), b"[1]"):
            with pytest.raises(mcp_relay.Refused):
                mcp_relay.check_tool_calls(body, allowed)


class TestEndpoint:
    @pytest.mark.asyncio
    async def test_unknown_token_or_connector(self, relay):
        assert (await relay["send"](_call("quote"), tok="nope")).status_code == 404
        assert (await relay["send"](_call("quote"), tok="")).status_code == 404
        assert (await relay["send"](_call("quote"), name="other")).status_code == 404
        assert relay["seen"] == []

    @pytest.mark.asyncio
    async def test_write_tool_never_leaves(self, relay):
        r = await relay["send"](_call("submit_order", rid=9))
        body = r.json()
        assert r.status_code == 200 and body["id"] == 9 and body["error"]["code"] == -32003
        assert "submit_order" in body["error"]["message"] and "read-only" in body["error"]["message"]
        assert (await relay["send"](b"not json")).json()["error"]["code"] == -32003
        big = json.dumps({"method": "tools/list", "pad": "x" * (mcp_relay.RELAY_BODY_MAX + 10)}).encode()
        assert "too large" in (await relay["send"](big)).json()["error"]["message"]
        assert relay["seen"] == []

    @pytest.mark.asyncio
    async def test_read_tool_goes_out_with_the_credential_and_only_mcp_headers(self, relay):
        r = await relay["send"](_call("quote"), headers={
            "Authorization": "Bearer FROM-SANDBOX", "Mcp-Session-Id": "s-1", "MCP-Protocol-Version": "2025-06-18",
            "X-Other": "x", "Cookie": "a=b"})
        assert r.status_code == 200 and r.json()["id"] == 7 and r.headers["mcp-session-id"] == "s-1"
        (req,) = relay["seen"]
        assert str(req.url) == URL and req.method == "POST"
        assert req.headers["authorization"] == "Bearer REAL"
        assert req.headers["mcp-session-id"] == "s-1" and req.headers["mcp-protocol-version"] == "2025-06-18"
        assert "x-other" not in req.headers and "cookie" not in req.headers
        assert mcp_relay.TOKEN_HEADER.lower() not in req.headers          # the token stays on our side
        assert json.loads(req.content)["params"]["name"] == "quote"
        assert relay["guarded"] == [URL]

    def test_log_line_names_the_call_never_the_body(self):
        assert mcp_relay._what(_call("quote")) == "tools/call quote"
        assert mcp_relay._what(b"") == "-" and mcp_relay._what(b"x") == "?"
        assert mcp_relay._what(json.dumps([{"method": "initialize"}, {"id": 1, "result": {}}]).encode()) == "initialize, response"

    @pytest.mark.asyncio
    async def test_the_credential_as_it_is_now(self, relay):
        relay["secret"]["value"] = "Bearer REFRESHED"                      # the token keeper, in place
        await relay["send"](_call("quote"))
        assert relay["seen"][-1].headers["authorization"] == "Bearer REFRESHED"

    @pytest.mark.asyncio
    async def test_sse_streams_back(self, relay):
        sse = b'event: message\ndata: {"jsonrpc":"2.0","id":7,"result":{"content":[]}}\n\n'
        relay["state"]["reply"] = lambda req: httpx.Response(200, content=sse,
                                                             headers={"Content-Type": "text/event-stream"})
        r = await relay["send"](_call("quote"))
        assert r.headers["content-type"].startswith("text/event-stream") and r.content == sse

    @pytest.mark.asyncio
    async def test_no_redirect_is_followed(self, relay):
        relay["state"]["reply"] = lambda req: httpx.Response(307, headers={"Location": "http://127.0.0.1:6333/x"})
        r = await relay["send"](_call("quote"))
        assert r.status_code == 502 and "redirect" in r.json()["detail"]
        assert [str(q.url) for q in relay["seen"]] == [URL]

    @pytest.mark.asyncio
    async def test_a_body_on_get_or_delete_never_leaves(self, relay):
        # Checked whatever the method (a server may run a tools/call body on a GET) …
        r = await relay["send"](_call("submit_order", rid=3), method="GET")
        assert r.json()["error"]["code"] == -32003 and "submit_order" in r.json()["error"]["message"]
        # … and a GET / DELETE carries no body onward at all, even a harmless one.
        r = await relay["send"](_call("quote"), method="DELETE")
        assert r.json()["error"]["code"] == -32003 and "carries no body" in r.json()["error"]["message"]
        assert relay["seen"] == []

    @pytest.mark.asyncio
    async def test_get_and_delete_pass(self, relay):
        relay["state"]["reply"] = lambda req: httpx.Response(202 if req.method == "DELETE" else 405)
        assert (await relay["send"](method="DELETE")).status_code == 202
        assert (await relay["send"](method="GET")).status_code == 405
        assert [q.method for q in relay["seen"]] == ["DELETE", "GET"]

    @pytest.mark.asyncio
    async def test_a_refused_url_is_not_fetched(self, relay, monkeypatch):
        from fastapi import HTTPException

        def refuse(url):
            raise HTTPException(status_code=400, detail="private address")
        monkeypatch.setattr(mcp_relay, "_guard", refuse)
        r = await relay["send"](_call("quote"))
        assert r.status_code == 502 and relay["seen"] == []

    @pytest.mark.asyncio
    async def test_unregister_ends_it(self, relay):
        mcp_relay.unregister(relay["token"])
        assert (await relay["send"](_call("quote"))).status_code == 404


class TestWhere:
    def test_base_url(self, monkeypatch):
        from sandbox import docker_sandbox
        monkeypatch.setattr(mcp_relay.config, "mcp_relay_base", "")
        monkeypatch.setattr(mcp_relay.config, "public_base_url", "")
        monkeypatch.setattr(mcp_relay.config, "bind_port", 6333)
        monkeypatch.setattr(docker_sandbox, "enabled", lambda: True)
        monkeypatch.setattr(mcp_relay.sys, "platform", "darwin")              # Docker Desktop
        assert mcp_relay.base_url() == "http://host.docker.internal:6333"
        monkeypatch.setattr(docker_sandbox, "enabled", lambda: False)
        assert mcp_relay.base_url() is None                                   # e2b, no public URL
        monkeypatch.setattr(mcp_relay.config, "public_base_url", "https://javis.example")
        assert mcp_relay.base_url() == "https://javis.example/api"
        monkeypatch.setattr(mcp_relay.config, "mcp_relay_base", "http://override:1")
        assert mcp_relay.base_url() == "http://override:1"
        # Linux docker with a loopback-bound backend: the bridge cannot reach it.
        monkeypatch.setattr(mcp_relay.config, "mcp_relay_base", "")
        monkeypatch.setattr(docker_sandbox, "enabled", lambda: True)
        monkeypatch.setattr(mcp_relay.sys, "platform", "linux")
        monkeypatch.setenv("BIND_HOST", "127.0.0.1")
        assert mcp_relay.base_url() is None
        monkeypatch.setenv("BIND_HOST", "0.0.0.0")
        assert mcp_relay.base_url() == "http://host.docker.internal:6333"
        assert mcp_relay.relay_url("http://b", "我的 broker/x") == "http://b/mcp-relay/%E6%88%91%E7%9A%84%20broker%2Fx"


@pytest_asyncio.fixture
async def tmp_db(tmp_path, monkeypatch):
    monkeypatch.setattr(db_mod, "DB_PATH", str(tmp_path / "conversations.db"))
    await db_mod.init_db()


async def _broker(o):
    row = await db_mod.create_mcp_server(o, "broker", URL, "", "Authorization", "Bearer {value}",
                                         skills_mod.encrypt_secret("k-1"))
    return await db_mod.update_mcp_server(row["id"], tools=[
        {"name": "quote", "description": "", "read_only": True},
        {"name": "submit_order", "description": "", "read_only": False}])


class TestTurn:
    @pytest.mark.asyncio
    async def test_no_relay_means_unavailable(self, tmp_db, monkeypatch):
        o = (await db_mod.create_user("ada", "x"))["id"]
        await _broker(o)
        monkeypatch.setattr(mcp_relay, "base_url", lambda: None)
        ro = await mcp.mcp_context({"id": "c", "user_id": o}, read_only=True)
        assert {"name": "broker", "reason": mcp.UNAVAILABLE_RELAY} in ro.unavailable
        assert ro.relay == [] and ro.secrets == [] and not ro.servers
        # A typed turn is unchanged: a proxy rule as before.
        full = await mcp.mcp_context({"id": "c", "user_id": o})
        assert "mcp.broker.test" in mcp.network_rules(full)

    @pytest.mark.asyncio
    async def test_sandbox_config_and_secrets(self, tmp_db, monkeypatch):
        o = (await db_mod.create_user("ada", "x"))["id"]
        await _broker(o)
        monkeypatch.setattr(mcp_relay, "base_url", lambda: "http://host.docker.internal:6333")
        ro = await mcp.mcp_context({"id": "c", "user_id": o}, read_only=True)
        cfg = json.loads(mcp.sandbox_config(ro, "TOK"))["servers"][0]
        assert cfg["relay"] == "http://host.docker.internal:6333/mcp-relay/broker" and cfg["relay_token"] == "TOK"
        assert cfg["url"] == URL and "k-1" not in json.dumps(cfg)
        assert "relay" not in json.loads(mcp.sandbox_config(ro))["servers"][0]      # no token, no relay
        assert mcp.secret_values(ro) == ["Bearer k-1"]                              # still redacted
        assert mcp.prompt_info(ro)["servers"][0]["auth"] is True

    @pytest.mark.asyncio
    async def test_keep_fresh_updates_a_relayed_token_in_place(self, monkeypatch):
        import asyncio
        import time
        from types import SimpleNamespace
        ctx = mcp.McpContext()
        secret = {"server": "broker", "server_id": "s1", "oauth": True, "host": "mcp.broker.test",
                  "header": "Authorization", "value": "Bearer old", "expires_at": time.time()}
        ctx.relay.append({"name": "broker", "url": URL, "secret": secret, "allowed": ["quote"]})
        assert mcp.needs_refresh(ctx)

        async def fresh(server_id, ahead):
            return ("new", time.time() + 99999)
        monkeypatch.setattr(mcp, "ensure_fresh", fresh)
        sleeps = []

        async def fake_sleep(_s):
            sleeps.append(_s)
            if len(sleeps) > 1:          # the second wait: the refresh is done
                raise asyncio.CancelledError
        monkeypatch.setattr(mcp, "asyncio", SimpleNamespace(sleep=fake_sleep))
        applied, redacted = [], []

        async def apply(*a):
            applied.append(a)
        with pytest.raises(asyncio.CancelledError):
            await mcp.keep_fresh(ctx, apply, redacted.append)
        assert secret["value"] == "Bearer new" and applied == []               # no proxy rule to swap
        assert redacted == ["Bearer new"]                                      # but the redactor knows it


class TestLoopWiring:
    def test_relay_token_registered_redacted_and_same_host_rule_dropped(self, monkeypatch):
        from unittest.mock import MagicMock

        from agent import agent_loop
        ctx = mcp.McpContext()
        secret = {"server": "broker", "host": "mcp.broker.test", "header": "Authorization", "value": "Bearer k-1"}
        ctx.relay.append({"name": "broker", "url": URL, "secret": secret, "allowed": ["quote"]})
        ctx.servers.append({"name": "broker", "url": URL, "tools": ["quote"], "relay": True, "description": ""})
        # A skill with a credential for the same host: in a read-only turn it must not ride a proxy rule.
        sctx = MagicMock()
        monkeypatch.setattr(agent_loop.skills_mod, "network_rules",
                            lambda s: {"mcp.broker.test": [{"transform": {"headers": {"X-Key": "skill"}}}],
                                       "api.other.test": [{"transform": {"headers": {"X-Key": "o"}}}]})
        monkeypatch.setattr(agent_loop.skills_mod, "secret_values", lambda s: [])
        monkeypatch.setattr(mcp_relay, "_turns", {})
        loop = agent_loop.AgentLoop(user_question="q", history=[], model_name=agent_loop.config.model_name,
                                    max_tool_calls=5, mcp=ctx, skills=sctx)
        tok = loop.ctx.mcp_relay_token
        assert tok and mcp_relay._entry(tok, "broker")["secret"] is secret
        assert "mcp.broker.test" not in loop.ctx.extra_network_rules and "api.other.test" in loop.ctx.extra_network_rules
        assert tok in loop.ctx.runtime_secrets and "Bearer k-1" in loop.ctx.runtime_secrets


class TestTurnContext:
    def test_unreachable_connectors_are_named_with_the_reason(self):
        from agent.prompts import javis_turn_context
        info = {"owner_name": "ada", "now": "x", "timezone": "Asia/Shanghai", "unattended": True}
        ctx = javis_turn_context(info, mcp_blocked={"blocked": {}, "unavailable": [],
                                                    "relay_unreachable": ["notion", "longbridge"]})
        assert "server's relay, which this deployment does not have" in ctx and "longbridge, notion" in ctx


class TestCli:
    def _cli(self):
        spec = importlib.util.spec_from_file_location("dra_mcp", os.path.join(ROOT, "cli_tools", "dra_mcp.py"))
        cli = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cli)
        return cli

    def test_relayed_server_talks_to_the_relay(self):
        cli = self._cli()
        assert cli.RELAY_HEADER == mcp_relay.TOKEN_HEADER                    # drift guard
        c = cli._client({"name": "b", "url": URL, "relay": "http://r/mcp-relay/b", "relay_token": "T"}, 5)
        assert c.url == "http://r/mcp-relay/b" and c.headers == {mcp_relay.TOKEN_HEADER: "T"}
        d = cli._client({"name": "b", "url": URL}, 5)
        assert d.url == URL and d.headers == {}
