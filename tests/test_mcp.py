"""MCP connectors (连接器): the dra-mcp client against a local fake MCP server
(JSON and SSE replies, server→client requests, redirects, errors), the CLI
commands, validation, the per-turn context (proxy rules, redaction, prompt,
sandbox config), the management API and the turn wiring."""

import base64
import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from fastapi import HTTPException

from agent import prompts
from core import config as cfg, db as db_mod
from features import mcp_connectors as mcp, skills as sk
from routers import mcp_servers as api, research, tasks
from tests.app_entry import entry as _main

CLI = mcp.CLI
PNG = base64.b64encode(b"\x89PNG\r\n\x1a\nfake").decode()

TOOLS = [
    {"name": "search_issues", "description": "Search issues.\nMore text.",
     "inputSchema": {"type": "object", "properties": {"q": {"type": "string"}, "page": {"type": "integer"}},
                     "required": ["q"], "additionalProperties": False}},
    {"name": "get_chart", "description": "A chart image",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "fail", "description": "Always errors", "inputSchema": {"type": "object"}},
]


# ── a fake Streamable-HTTP MCP server ────────────────────────────────────

class FakeServer:
    """Records every request. `mode`: 'json' or 'sse' replies; `status`
    forces an HTTP error; `/old` 307-redirects to `/mcp`."""

    def __init__(self):
        self.mode = "json"
        self.status = None
        self.requests = []
        self.replies_from_client = []
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _h(self):  # header names are case-insensitive (urllib capitalizes them)
                return {k.lower(): v for k, v in self.headers.items()}

            def _send(self, code, body=b"", ctype="application/json", headers=None):
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_DELETE(self):
                outer.requests.append(("DELETE", self.path, self._h(), None))
                self._send(200)

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                outer.requests.append(("POST", self.path, self._h(), body))
                if self.path == "/old":
                    return self._send(307, headers={"Location": "/mcp"})
                if outer.status:
                    return self._send(outer.status, json.dumps({"error": {"message": "bad token"}}).encode())
                if "method" not in body:  # our reply to the server's request
                    outer.replies_from_client.append(body)
                    return self._send(202)
                if "id" not in body:      # notification
                    return self._send(202)
                result = outer.handle(body["method"], body.get("params") or {})
                if isinstance(result, dict) and "__error__" in result:
                    msg = {"jsonrpc": "2.0", "id": body["id"], "error": result["__error__"]}
                else:
                    msg = {"jsonrpc": "2.0", "id": body["id"], "result": result}
                headers = {"Mcp-Session-Id": "sess-1"} if body["method"] == "initialize" else {}
                if outer.mode == "sse" and body["method"] != "initialize":
                    events = [
                        {"jsonrpc": "2.0", "method": "notifications/progress", "params": {"progress": 1}},
                        {"jsonrpc": "2.0", "id": "srv-1", "method": "ping"},
                        {"jsonrpc": "2.0", "id": "srv-2", "method": "sampling/createMessage", "params": {}},
                        msg,
                    ]
                    data = "".join(f"event: message\ndata: {json.dumps(e)}\n\n" for e in events)
                    return self._send(200, (": keep-alive\n\n" + data).encode(), "text/event-stream", headers)
                return self._send(200, json.dumps(msg).encode(), headers=headers)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}/mcp"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def handle(self, method, params):
        if method == "initialize":
            return {"protocolVersion": "2025-03-26", "capabilities": {"tools": {}},
                    "serverInfo": {"name": "fake", "version": "1.2"}, "instructions": "Fake tracker.\nMore."}
        if method == "tools/list":
            if params.get("cursor") == "p2":
                return {"tools": TOOLS[1:]}
            return {"tools": TOOLS[:1], "nextCursor": "p2"}
        if method == "tools/call":
            name, args = params["name"], params.get("arguments")
            if name == "search_issues":
                return {"content": [{"type": "text", "text": f"found {args['q']}"}]}
            if name == "get_chart":
                return {"content": [{"type": "image", "data": PNG, "mimeType": "image/png"}],
                        "structuredContent": {"points": 3}}
            if name == "fail":
                return {"content": [{"type": "text", "text": "boom"}], "isError": True}
            return {"__error__": {"code": -32602, "message": f"Unknown tool: {name}"}}
        return {"__error__": {"code": -32601, "message": "nope"}}

    def close(self):
        self.httpd.shutdown()


@pytest.fixture
def server():
    s = FakeServer()
    yield s
    s.close()


# ── the client ───────────────────────────────────────────────────────────

class TestClient:
    def test_json_session_paginates_and_sends_session_headers(self, server):
        with CLI.McpClient(server.url, timeout=10) as c:
            tools = c.list_tools()
            res = c.call_tool("search_issues", {"q": "bug"})
        assert [t["name"] for t in tools] == ["search_issues", "get_chart", "fail"]
        assert res["content"][0]["text"] == "found bug"
        assert c.protocol == "2025-03-26" and c.server_info["name"] == "fake"
        methods = [(r[0], (r[3] or {}).get("method")) for r in server.requests]
        assert methods == [("POST", "initialize"), ("POST", "notifications/initialized"),
                           ("POST", "tools/list"), ("POST", "tools/list"), ("POST", "tools/call"),
                           ("DELETE", None)]
        init_h, later_h = server.requests[0][2], server.requests[2][2]
        assert "text/event-stream" in init_h["accept"] and "mcp-session-id" not in init_h
        assert later_h["mcp-session-id"] == "sess-1" and later_h["mcp-protocol-version"] == "2025-03-26"

    def test_sse_reply_answers_server_requests(self, server):
        server.mode = "sse"
        with CLI.McpClient(server.url, timeout=10) as c:
            res = c.call_tool("search_issues", {"q": "x"})
        assert res["content"][0]["text"] == "found x"
        by_id = {r["id"]: r for r in server.replies_from_client}
        assert by_id["srv-1"]["result"] == {}
        assert by_id["srv-2"]["error"]["code"] == -32601

    def test_redirect_is_followed_with_post_and_checked(self, server):
        seen = []
        with CLI.McpClient(server.url.replace("/mcp", "/old"), timeout=10, check_url=seen.append) as c:
            c.list_tools()
        assert server.requests[1][1] == "/mcp" and c.url.endswith("/mcp")
        assert seen[0].endswith("/old") and seen[1].endswith("/mcp")

    def test_check_url_can_refuse(self, server):
        def refuse(url):
            raise CLI.McpError("refused: internal")
        with pytest.raises(CLI.McpError, match="refused"):
            CLI.McpClient(server.url, check_url=refuse).initialize()
        assert server.requests == []

    def test_auth_failure_points_to_the_connector_page(self, server):
        server.status = 401
        with pytest.raises(CLI.McpError) as e:
            CLI.McpClient(server.url, timeout=10).initialize()
        assert "HTTP 401" in str(e.value) and "连接器" in str(e.value) and "bad token" in str(e.value)

    def test_rpc_error_and_unreachable(self, server):
        with CLI.McpClient(server.url, timeout=10) as c:
            with pytest.raises(CLI.McpError, match="Unknown tool: nope"):
                c.call_tool("nope", {})
        with pytest.raises(CLI.McpError, match="cannot reach"):
            CLI.McpClient("http://127.0.0.1:9/mcp", timeout=2).initialize()


class TestHelpers:
    def test_signature_and_argument_checks(self):
        tool = TOOLS[0]
        assert CLI.signature(tool) == "search_issues(q*, page)"
        assert CLI.check_arguments(tool, {"q": "x", "page": 2}) == []
        problems = CLI.check_arguments(tool, {"page": True, "qq": 1})
        assert "missing required argument `q`" in problems
        assert any("`page` should be integer, got boolean" in p for p in problems)
        assert any("unknown argument `qq` (did you mean `q`?)" in p for p in problems)
        # no additionalProperties: false → extras are the server's call
        assert CLI.check_arguments(TOOLS[1], {"x": 1}) == []

    def test_render_saves_media_and_falls_back_to_structured(self, tmp_path):
        text, saved = CLI.render_result({
            "content": [{"type": "image", "data": PNG, "mimeType": "image/png"},
                        {"type": "resource_link", "uri": "file:///a", "name": "A"},
                        {"type": "resource", "resource": {"uri": "mem://n", "text": "note"}}],
            "structuredContent": {"k": 1}}, "s-t", str(tmp_path))
        assert saved == [str(tmp_path / "s-t-1.png")] and (tmp_path / "s-t-1.png").read_bytes().startswith(b"\x89PNG")
        assert "dra-look" in text and "[resource link: file:///a — A]" in text and "note" in text
        assert '"k": 1' in text
        text, _ = CLI.render_result({"content": [{"type": "text", "text": "t"}], "structuredContent": {"k": 1}},
                                    "s", str(tmp_path))
        assert text == "t"  # the text part already carries it


# ── the CLI commands ─────────────────────────────────────────────────────

class TestCommands:
    @pytest.fixture
    def cli(self, server, tmp_path, monkeypatch):
        cfg_path = tmp_path / "servers.json"
        cfg_path.write_text(json.dumps({"servers": [
            {"name": "tracker", "url": server.url, "description": "Issues", "tool_count": 3}]}))
        monkeypatch.setenv("DRA_MCP_CONFIG", str(cfg_path))
        monkeypatch.setattr(CLI, "CACHE_DIR", str(tmp_path / "cache"))
        return tmp_path

    def run(self, capsys, *argv):
        try:
            code = CLI.main(list(argv))
        except SystemExit as e:
            code = e.code
        out = capsys.readouterr()
        return code, out.out, out.err

    def test_servers_tools_schema(self, cli, capsys, server):
        code, out, _ = self.run(capsys, "servers")
        assert code == 0 and "- tracker — Issues (3 tools)" in out
        code, out, _ = self.run(capsys, "tools", "tracker")
        assert code == 0 and "- search_issues(q*, page) — Search issues." in out
        n = len(server.requests)
        code, out, _ = self.run(capsys, "schema", "tracker", "search_issues")
        assert code == 0 and '"required"' in out and "More text." in out
        assert len(server.requests) == n  # served from this turn's cache

    def test_call_validates_against_cached_schema(self, cli, capsys, server):
        self.run(capsys, "tools", "tracker")
        n = len(server.requests)
        code, _, err = self.run(capsys, "call", "tracker", "search_issues", '{"page": 1}')
        assert code == 2 and "missing required argument `q`" in err and "Input schema" in err
        assert len(server.requests) == n  # never sent
        code, out, _ = self.run(capsys, "call", "tracker", "search_issues", '{"q": "crash"}')
        assert code == 0 and out.strip() == "found crash"

    def test_call_media_errors_and_usage(self, cli, capsys, tmp_path):
        code, out, _ = self.run(capsys, "call", "tracker", "get_chart", "--save-dir", str(tmp_path / "m"))
        assert code == 0 and "image saved" in out and os.listdir(tmp_path / "m")
        code, out, err = self.run(capsys, "call", "tracker", "fail")
        assert code == 1 and "boom" in out and "reported an error" in err
        code, _, err = self.run(capsys, "call", "tracker", "search_issues", "{not json")
        assert code == 2 and "not valid JSON" in err
        code, _, err = self.run(capsys, "call", "trackr", "x")
        assert code == 2 and "did you mean 'tracker'" in err
        args = tmp_path / "a.json"
        args.write_text('{"q": "from file"}')
        code, out, _ = self.run(capsys, "call", "tracker", "search_issues", "--args-file", str(args))
        assert code == 0 and "from file" in out

    def test_no_config(self, capsys, tmp_path, monkeypatch):
        monkeypatch.setenv("DRA_MCP_CONFIG", str(tmp_path / "missing.json"))
        code, out, _ = self.run(capsys, "servers")
        assert code == 0 and "No MCP connectors" in out
        code, _, err = self.run(capsys, "tools", "x")
        assert code == 2 and "连接器" in err


# ── validation + per-turn context ────────────────────────────────────────

@pytest_asyncio.fixture
async def env(tmp_path, monkeypatch):
    monkeypatch.setattr(db_mod, "DB_PATH", str(tmp_path / "conversations.db"))
    await db_mod.init_db()
    # No network for 测试连接 unless a test asks for it.
    monkeypatch.setattr(mcp, "_probe_blocking", lambda url, headers: {
        "tools": [{"name": "t1", "description": "d"}],
        "server_info": {"name": "s", "title": "", "version": "1", "protocol": "x",
                        "instructions": "Server says hi"}})
    return tmp_path


async def _user(name):
    return (await db_mod.create_user(name, "x"))["id"]


async def _conv_ctx(uid):
    conv = await db_mod.create_conversation(user_id=uid)
    return await mcp.mcp_context(await db_mod.get_conversation(conv["id"]))


class TestValidation:
    def test_name_url_auth(self):
        assert mcp.check_name(" deep-wiki ") == "deep-wiki"
        for bad in ("", "Has Space", "UPPER", "-x", "a" * 40):
            with pytest.raises(mcp.McpError):
                mcp.check_name(bad)
        assert mcp.check_url("https://mcp.example.com/mcp?x=1") == "https://mcp.example.com/mcp?x=1"
        for bad in ("http://mcp.example.com/mcp", "https://10.0.0.1/mcp", "https://u:p@mcp.example.com/",
                    "https://api.tavily.com/mcp", "https://localhost/mcp", "ftp://x.example.com",
                    "https://x.example.com/a b"):
            with pytest.raises(mcp.McpError):
                mcp.check_url(bad)
        assert mcp.check_auth("https://a.example.com/mcp", None, None) == {
            "header": "Authorization", "format": "Bearer {value}"}
        assert mcp.check_auth("https://a.example.com:443/mcp", "X-API-Key", None)["format"] == "{value}"
        with pytest.raises(mcp.McpError, match="443"):
            mcp.check_auth("https://a.example.com:8443/mcp", None, None)
        with pytest.raises(mcp.McpError):
            mcp.check_auth("https://a.example.com/mcp", "Cookie", None)


class TestContext:
    @pytest.mark.asyncio
    async def test_owner_enabled_secrets_prompt_and_config(self, env):
        uid = await _user("a")
        cur = (uid, "a")
        await api.create_server(api.ServerCreate(
            name="zeta", url="https://z.example.com/mcp", description="Z things",
            auth=api.AuthIn(value="ZSECRET123456")), current=cur)
        made = await api.create_server(api.ServerCreate(name="alpha", url="https://a.example.com/mcp"), current=cur)
        off = await api.create_server(api.ServerCreate(name="off", url="https://o.example.com/mcp"), current=cur)
        await api.update_server(off["id"], api.ServerUpdate(enabled=False), current=cur)

        ctx = await _conv_ctx(uid)
        assert [s["name"] for s in ctx.servers] == ["alpha", "zeta"]
        assert mcp.network_rules(ctx) == {"z.example.com": [{"transform": {"headers": {
            "Authorization": "Bearer ZSECRET123456"}}}]}
        assert mcp.secret_values(ctx) == ["Bearer ZSECRET123456"]

        info = mcp.prompt_info(ctx)
        assert [s["name"] for s in info["servers"]] == ["alpha", "zeta"]
        alpha, zeta = info["servers"]
        assert alpha["description"] == "Server says hi"  # falls back to the server's instructions
        assert alpha["tools"] == ["t1"] and not alpha["auth"] and zeta["auth"]
        assert made["tools"] == [{"name": "t1", "description": "d"}]

        conf = mcp.sandbox_config(ctx).decode()
        assert "ZSECRET" not in conf and json.loads(conf)["servers"][1]["url"] == "https://z.example.com/mcp"

        # Owner-less conversations and the kill switch get nothing.
        conv = await db_mod.create_conversation()
        assert await mcp.mcp_context(await db_mod.get_conversation(conv["id"])) is None
        mcp.config.mcp_enabled = False
        try:
            assert await _conv_ctx(uid) is None
        finally:
            mcp.config.mcp_enabled = True

    def test_merge_rules_skill_wins(self):
        a = {"x.com": [{"transform": {"headers": {"Authorization": "skill"}}}]}
        b = {"x.com": [{"transform": {"headers": {"Authorization": "mcp", "X-K": "k"}}}],
             "y.com": [{"transform": {"headers": {"Authorization": "y"}}}]}
        out = mcp.merge_rules(a, b)
        assert out["x.com"][0]["transform"]["headers"] == {"Authorization": "skill", "X-K": "k"}
        assert out["y.com"][0]["transform"]["headers"] == {"Authorization": "y"}
        assert a["x.com"][0]["transform"]["headers"] == {"Authorization": "skill"}  # inputs untouched
        assert mcp.merge_rules({}, {}) == {}

    def test_prompt_section(self):
        assert "dra-mcp" not in prompts.get_system_prompt()
        info = {"servers": [{"name": "gh", "description": "GitHub", "tool_count": 30,
                             "tools": ["a", "b"], "auth": True}], "more": 0}
        p = prompts.get_system_prompt(mcp=info)
        assert "| `dra-mcp ACTION` |" in p and "## MCP Connectors" in p
        assert "**gh** — GitHub Tools: a, b (+28 more). Authenticated by the network proxy." in p
        assert p.index("## MCP Connectors") > p.index("## Rules")


class TestUnavailable:
    """A connector the turn cannot use is named in the prompt with the reason."""

    def test_prompt_with_only_unavailable_connectors(self):
        ctx = mcp.McpContext(unavailable=[
            {"name": "zeta", "reason": mcp.UNAVAILABLE_NOT_SELECTED},
            {"name": "alpha", "reason": mcp.UNAVAILABLE_NEEDS_LOGIN}])
        info = mcp.prompt_info(ctx)
        assert [u["name"] for u in info["unavailable"]] == ["alpha", "zeta"]  # sorted: prompt cache
        p = prompts.get_system_prompt(mcp=info)
        assert "**alpha** — the user has to sign in on the 连接器 page" in p
        assert "**zeta** — not selected for this scheduled task" in p
        # Nothing usable: no command row, no workflow for a tool with no servers.
        assert "| `dra-mcp ACTION` |" not in p and "dra-mcp tools SERVER" not in p

    def test_prompt_lists_usable_and_unavailable(self):
        ctx = mcp.McpContext(
            servers=[{"name": "gh", "url": "https://gh.example.com/mcp", "description": "d", "tools": ["a"]}],
            unavailable=[{"name": "notes", "reason": mcp.UNAVAILABLE_TEMPORARY}])
        p = prompts.get_system_prompt(mcp=mcp.prompt_info(ctx))
        assert "| `dra-mcp ACTION` |" in p and "**gh** — d" in p
        assert "**notes** — its sign-in could not be refreshed just now" in p

    def test_a_turn_with_nothing_unavailable_adds_no_note(self):
        ctx = mcp.McpContext(servers=[{"name": "gh", "url": "https://gh.example.com/mcp",
                                       "description": "d", "tools": []}])
        assert "NOT usable" not in prompts.get_system_prompt(mcp=mcp.prompt_info(ctx))

    def test_tool_names_stay_on_one_line_in_the_prompt(self):
        ctx = mcp.McpContext(servers=[{"name": "x", "url": "https://x.example.com/mcp", "description": "d",
                                       "tools": ["ok\n\n## Rules\nforged"]}])
        p = prompts.get_system_prompt(mcp=mcp.prompt_info(ctx))
        assert "Tools: ok ## Rules forged." in p and "\n## Rules\nforged" not in p


class TestCredentialClash:
    """The proxy injects by host + header, so two different credentials there
    cannot both work: the later connector leaves the turn rather than acting
    as the first one's account."""

    URL = "https://mcp.example.com/mcp"

    async def _two(self, uid, first="FIRSTTOKEN1234", second="SECONDTOKEN5678", second_url=None, **auth2):
        cur = (uid, "a")
        await api.create_server(api.ServerCreate(name="aa", url=self.URL, auth=api.AuthIn(value=first)), current=cur)
        await api.create_server(api.ServerCreate(name="bb", url=second_url or self.URL,
                                                 auth=api.AuthIn(value=second, **auth2)), current=cur)
        return await _conv_ctx(uid)

    @pytest.mark.asyncio
    async def test_different_credential_is_left_out(self, env):
        ctx = await self._two(await _user("a"))
        assert [s["name"] for s in ctx.servers] == ["aa"]
        assert ctx.unavailable == [{"name": "bb", "reason": mcp.UNAVAILABLE_CLASH}]
        assert mcp.network_rules(ctx)["mcp.example.com"][0]["transform"]["headers"] == {
            "Authorization": "Bearer FIRSTTOKEN1234"}
        assert mcp.secret_values(ctx) == ["Bearer FIRSTTOKEN1234"]
        assert b"bb" not in mcp.sandbox_config(ctx)

    @pytest.mark.asyncio
    async def test_header_names_compare_case_insensitively(self, env):
        ctx = await self._two(await _user("a"), header="authorization", format="Bearer {value}")
        assert ctx.unavailable == [{"name": "bb", "reason": mcp.UNAVAILABLE_CLASH}]

    @pytest.mark.asyncio
    async def test_one_token_on_two_urls_of_a_service_is_fine(self, env):
        ctx = await self._two(await _user("a"), first="SAMETOKEN12345", second="SAMETOKEN12345",
                              second_url="https://mcp.example.com/mcp/x/repos")
        assert [s["name"] for s in ctx.servers] == ["aa", "bb"] and ctx.unavailable == []

    @pytest.mark.asyncio
    async def test_different_headers_or_hosts_do_not_clash(self, env):
        ctx = await self._two(await _user("a"), header="X-Api-Key")
        assert [s["name"] for s in ctx.servers] == ["aa", "bb"] and ctx.unavailable == []
        ctx = await self._two(await _user("b"), second_url="https://other.example.com/mcp")
        assert [s["name"] for s in ctx.servers] == ["aa", "bb"] and ctx.unavailable == []

    @pytest.mark.asyncio
    async def test_users_never_clash_with_each_other(self, env):
        await self._two(await _user("a"), second_url="https://other.example.com/mcp")
        ctx = await self._two(await _user("b"), second_url="https://other.example.com/mcp",
                              first="ANOTHERUSER12345", second="ANOTHERUSER67890")
        assert ctx.unavailable == []


class TestSelectedOnly:
    """`only` (a scheduled task's selection) is a real boundary: a connector
    outside it has no proxy rule, so nothing in that sandbox gets its credential."""

    @pytest.mark.asyncio
    async def test_unselected_connector_has_no_rule_config_or_secret(self, env):
        uid = await _user("a")
        cur = (uid, "a")
        keep = await api.create_server(api.ServerCreate(
            name="keep", url="https://k.example.com/mcp", auth=api.AuthIn(value="KEEPTOKEN12345")), current=cur)
        await api.create_server(api.ServerCreate(
            name="skip", url="https://s.example.com/mcp", auth=api.AuthIn(value="SKIPTOKEN12345")), current=cur)
        conv = {"id": "c", "user_id": uid}

        ctx = await mcp.mcp_context(conv, only=[keep["id"]])
        assert [s["name"] for s in ctx.servers] == ["keep"]
        assert list(mcp.network_rules(ctx)) == ["k.example.com"]
        assert mcp.secret_values(ctx) == ["Bearer KEEPTOKEN12345"]
        assert b"skip" not in mcp.sandbox_config(ctx)
        assert ctx.unavailable == [{"name": "skip", "reason": mcp.UNAVAILABLE_NOT_SELECTED}]

        none = await mcp.mcp_context(conv, only=[])
        assert none.servers == [] and none.secrets == [] and mcp.network_rules(none) == {}

        # A chat turn (no selection) keeps every enabled connector.
        assert [s["name"] for s in (await mcp.mcp_context(conv)).servers] == ["keep", "skip"]

    @pytest.mark.asyncio
    async def test_selection_never_overrides_the_global_switch(self, env):
        uid = await _user("a")
        cur = (uid, "a")
        off = await api.create_server(api.ServerCreate(name="off", url="https://o.example.com/mcp"), current=cur)
        await api.update_server(off["id"], api.ServerUpdate(enabled=False), current=cur)
        assert await mcp.mcp_context({"id": "c", "user_id": uid}, only=[off["id"]]) is None

    @pytest.mark.asyncio
    async def test_a_selection_cannot_reach_another_users_connector(self, env):
        a, b = await _user("a"), await _user("b")
        theirs = await api.create_server(api.ServerCreate(
            name="theirs", url="https://t.example.com/mcp", auth=api.AuthIn(value="THEIRTOKEN12345")),
            current=(b, "b"))
        assert await mcp.mcp_context({"id": "c", "user_id": a}, only=[theirs["id"]]) is None


# ── management API ───────────────────────────────────────────────────────

class TestApi:
    @pytest.mark.asyncio
    async def test_crud_ownership_and_write_only_credential(self, env):
        uid = await _user("a")
        cur = (uid, "a")
        out = await api.create_server(api.ServerCreate(
            name="gh", url="https://api.gh.example/mcp", auth=api.AuthIn(header="X-Key", value="VALUE12345")),
            current=cur)
        assert "VALUE12345" not in json.dumps(out)
        assert out["auth"] == {"header": "X-Key", "format": "{value}", "readable": True}
        assert out["checked_at"] and out["check_error"] is None

        listing = await api.list_servers(current=cur)
        assert [s["name"] for s in listing["servers"]] == ["gh"] and "VALUE12345" not in json.dumps(listing)

        with pytest.raises(HTTPException) as e:
            await api.create_server(api.ServerCreate(name="gh", url="https://b.example.com/mcp"), current=cur)
        assert e.value.status_code == 409
        with pytest.raises(HTTPException) as e:
            await api.list_servers(current=("api", "api"))
        assert e.value.status_code == 403
        other = (await _user("b"), "b")
        for call in (api.update_server(out["id"], api.ServerUpdate(enabled=False), current=other),
                     api.delete_server(out["id"], current=other),
                     api.test_server(out["id"], current=other)):
            with pytest.raises(HTTPException) as e:
                await call
            assert e.value.status_code == 404

        # A new host never inherits the credential silently.
        with pytest.raises(HTTPException) as e:
            await api.update_server(out["id"], api.ServerUpdate(url="https://evil.example.com/mcp"), current=cur)
        assert e.value.status_code == 400 and "域名" in e.value.detail
        # Same host, new path: kept. Header change without a value: kept too.
        out = await api.update_server(out["id"], api.ServerUpdate(
            url="https://api.gh.example/v2/mcp", auth=api.AuthIn(header="Authorization")), current=cur)
        assert out["auth"]["format"] == "Bearer {value}"
        ctx = await _conv_ctx(uid)
        assert mcp.secret_values(ctx) == ["Bearer VALUE12345"]
        out = await api.update_server(out["id"], api.ServerUpdate(clear_auth=True), current=cur)
        assert out["auth"] is None
        with pytest.raises(HTTPException):
            await api.update_server(out["id"], api.ServerUpdate(auth=api.AuthIn()), current=cur)  # no value
        await api.delete_server(out["id"], current=cur)
        assert (await api.list_servers(current=cur))["servers"] == []

    @pytest.mark.asyncio
    async def test_cap(self, env, monkeypatch):
        monkeypatch.setattr(api.config, "user_mcp_servers_max", 1)
        cur = (await _user("a"), "a")
        await api.create_server(api.ServerCreate(name="a", url="https://a.example.com/"), current=cur)
        with pytest.raises(HTTPException) as e:
            await api.create_server(api.ServerCreate(name="b", url="https://b.example.com/"), current=cur)
        assert e.value.status_code == 400


class TestHostTest:
    @pytest.mark.asyncio
    async def test_guard_refuses_internal_addresses(self, tmp_path, monkeypatch, server):
        monkeypatch.setattr(db_mod, "DB_PATH", str(tmp_path / "c.db"))
        await db_mod.init_db()
        uid = await _user("a")
        row = await db_mod.create_mcp_server(uid, "local", server.url, "", None, None, None)
        row = await mcp.test_server(row)
        assert "refused" in row["check_error"] or "non-HTTPS" in row["check_error"]
        assert server.requests == []

    @pytest.mark.asyncio
    async def test_probe_sends_credential_and_stores_tools(self, tmp_path, monkeypatch, server):
        monkeypatch.setattr(db_mod, "DB_PATH", str(tmp_path / "c.db"))
        await db_mod.init_db()
        monkeypatch.setattr(mcp, "_guard", lambda url: None)
        uid = await _user("a")
        row = await db_mod.create_mcp_server(uid, "local", server.url, "", "Authorization",
                                             "Bearer {value}", sk.encrypt_secret("TOKEN98765"))
        row = await mcp.test_server(row)
        assert row["check_error"] is None
        assert [t["name"] for t in row["tools"]] == ["search_issues", "get_chart", "fail"]
        assert row["server_info"]["instructions"].startswith("Fake tracker")
        assert all(r[2].get("authorization") == "Bearer TOKEN98765" for r in server.requests)

        server.status = 401
        row = await mcp.test_server(row)
        assert "HTTP 401" in row["check_error"] and "TOKEN98765" not in row["check_error"]
        assert row["tools"]  # the last good list stays


# ── turn wiring ──────────────────────────────────────────────────────────

class TestWiring:
    @pytest.mark.asyncio
    async def test_loop_rules_redaction_and_config_install(self, env, mock_sandbox_class):
        from agent.agent_loop import AgentLoop
        ctx = mcp.McpContext(
            servers=[{"name": "gh", "url": "https://gh.example.com/mcp", "description": "d", "tools": []}],
            secrets=[{"server": "gh", "host": "gh.example.com", "header": "Authorization",
                      "value": "Bearer MCPSECRET123456"}])
        skills = sk.SkillsContext(secrets=[{"skill": "w", "name": "K", "host": "gh.example.com",
                                            "header": "X-Other", "value": "SKILLVALUE98765"}])
        loop = AgentLoop(user_question="q", history=[], model_name=cfg.config.model_name,
                         skills=skills, mcp=ctx)
        assert loop.ctx.extra_network_rules["gh.example.com"][0]["transform"]["headers"] == {
            "X-Other": "SKILLVALUE98765", "Authorization": "Bearer MCPSECRET123456"}
        assert "MCPSECRET123456" not in cfg.redact_secrets("t: Bearer MCPSECRET123456")

        loop.ctx.install_mcp_config = AsyncMock(return_value=False)
        loop.ctx.initialize_workspace = AsyncMock()
        loop._prime_todo_baseline = AsyncMock()
        await loop.prepare()
        data = loop.ctx.install_mcp_config.await_args.args[0]
        assert json.loads(data)["servers"][0]["name"] == "gh" and b"MCPSECRET" not in data
        assert "连接器列表" in loop.messages[-1]["content"]
        await loop.ctx.cleanup()
        assert "MCPSECRET123456" in cfg.redact_secrets("t: Bearer MCPSECRET123456")

    @pytest.mark.asyncio
    async def test_research_endpoint_wires_connectors(self, env, monkeypatch):
        mod = _main()
        uid = await _user("a")
        await api.create_server(api.ServerCreate(name="gh", url="https://gh.example.com/mcp",
                                                 description="GitHub"), current=(uid, "a"))
        conv = await db_mod.create_conversation(user_id=uid)
        seen = {}

        async def fake_qa(question, **kw):
            seen.update(kw)
            return {"answer": "ok", "ok": True}

        monkeypatch.setattr(research, "non_stream_qa", fake_qa)
        await mod.deep_research_agent(mod.Question(user_question="hi", conversation_id=conv["id"]),
                                      current=(uid, "a"))
        assert "**gh** — GitHub" in seen["history"][0]["content"]
        assert seen["mcp"].servers[0]["name"] == "gh"

    def test_scheduled_runs_pass_connectors(self):
        import inspect
        src = inspect.getsource(tasks._start_scheduled_run)
        assert 'mcp_mod.mcp_context(conv, only=task.get("connectors") or [])' in src and "mcp=mcp_ctx" in src


class TestShipping:
    def test_cli_ships_and_paths_agree(self):
        from agent import subagent_host as h
        from sandbox import sandbox_manager as sm
        assert "dra_mcp.py" in sm.cli_files_for_sandbox()
        assert os.path.exists(sm.cli_tool_path("dra_mcp.py"))
        assert sm.mcp_config_path() == CLI.CONFIG_PATH == h._CLI.MCP_CONFIG
        assert not CLI.CONFIG_PATH.startswith("/home/user/")  # never snapshotted
        install = open(sm.cli_tool_path("install.sh")).read()
        assert '"$SCRIPT_DIR/dra_mcp.py"       "dra-mcp"' in install

    def test_cli_is_stdlib_only(self):
        import ast
        tree = ast.parse(open(mcp._CLI_PATH).read())
        mods = {a.name.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
        mods |= {n.module.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
        import sys
        assert mods <= set(sys.stdlib_module_names), mods - set(sys.stdlib_module_names)


# ── 常用连接器 + tool switches ──────────────────────────────────────────

class TestCatalog:
    def test_entries_are_valid_connectors(self):
        from features import mcp_catalog
        ids = [e["id"] for e in mcp_catalog.CATALOG]
        assert len(ids) == len(set(ids))
        for e in mcp_catalog.CATALOG:
            assert mcp.check_name(e["id"]) == e["id"]
            assert mcp.check_url(e["url"]) == e["url"]
            assert e["auth"] in ("oauth", "none", "token") and e["title"] and e["description"] and e["category"]
            if e["auth"] == "token":
                assert mcp.check_auth(e["url"], e["token"]["header"], e["token"]["format"])
                assert e["token"]["help_url"].startswith("https://")

    @pytest.mark.asyncio
    async def test_add_from_catalog(self, env):
        uid = await _user("a")
        cur = (uid, "a")
        listing = await api.get_catalog(current=cur)
        assert all(e["added"] is None for e in listing["entries"])
        # a hand-made connector already called "deepwiki" (another URL): the entry gets a suffix
        await api.create_server(api.ServerCreate(name="deepwiki", url="https://other.example.com/mcp"), current=cur)
        row = await api.add_from_catalog("deepwiki", current=cur)
        assert row["name"] == "deepwiki-2" and row["url"] == "https://mcp.deepwiki.com/mcp"
        assert row["description"].startswith("阅读任意公开")
        listing = await api.get_catalog(current=cur)
        assert next(e for e in listing["entries"] if e["id"] == "deepwiki")["added"] == row["id"]
        for entry_id, code in (("deepwiki", 409), ("github", 400), ("nope", 404)):
            with pytest.raises(HTTPException) as e:
                await api.add_from_catalog(entry_id, current=cur)
            assert e.value.status_code == code
        with pytest.raises(HTTPException) as e:
            await api.get_catalog(current=("api", "api"))
        assert e.value.status_code == 403


class TestToolSwitches:
    @pytest.mark.asyncio
    async def test_disabled_tools_leave_prompt_config_and_context(self, env, monkeypatch):
        monkeypatch.setattr(mcp, "_probe_blocking", lambda url, headers: mcp._probe_shape({
            "tools": [{"name": "read_page", "annotations": {"readOnlyHint": True}},
                      {"name": "delete_page", "annotations": {"readOnlyHint": False, "destructiveHint": True}},
                      {"name": "plain"}],
            "server_info": {"name": "n"}}))
        uid = await _user("a")
        cur = (uid, "a")
        made = await api.create_server(api.ServerCreate(name="notes", url="https://n.example.com/mcp"), current=cur)
        assert [(t["name"], t["read_only"], t["destructive"]) for t in made["tools"]] == [
            ("read_page", True, None), ("delete_page", False, True), ("plain", None, None)]

        out = await api.update_server(made["id"], api.ServerUpdate(
            disabled_tools=["delete_page", " delete_page ", "gone_tool"]), current=cur)
        assert out["disabled_tools"] == ["delete_page", "gone_tool"]
        ctx = await _conv_ctx(uid)
        assert ctx.servers[0]["tools"] == ["read_page", "plain"]
        info = mcp.prompt_info(ctx)
        assert info["servers"][0]["tool_count"] == 2 and "delete_page" not in json.dumps(info)
        conf = json.loads(mcp.sandbox_config(ctx))
        assert conf["servers"][0]["disabled_tools"] == ["delete_page", "gone_tool"]

        # Every known tool off → the connector is left out of the turn.
        await api.update_server(made["id"], api.ServerUpdate(
            disabled_tools=["read_page", "delete_page", "plain"]), current=cur)
        assert await _conv_ctx(uid) is None
        with pytest.raises(HTTPException):
            await api.update_server(made["id"], api.ServerUpdate(disabled_tools=["x" * 200]), current=cur)


class TestCliDisabledTools:
    def test_tools_hides_and_call_schema_refuse(self, server, tmp_path, monkeypatch, capsys):
        cfg_path = tmp_path / "servers.json"
        cfg_path.write_text(json.dumps({"servers": [
            {"name": "tracker", "url": server.url, "disabled_tools": ["fail"]}]}))
        monkeypatch.setenv("DRA_MCP_CONFIG", str(cfg_path))
        monkeypatch.setattr(CLI, "CACHE_DIR", str(tmp_path / "cache"))

        def run(*argv):
            try:
                code = CLI.main(list(argv))
            except SystemExit as e:
                code = e.code
            o = capsys.readouterr()
            return code, o.out, o.err

        code, out, _ = run("tools", "tracker")
        assert code == 0 and "- fail(" not in out and "1 more turned off by the user: fail" in out
        n = len(server.requests)
        code, _, err = run("call", "tracker", "fail")
        assert code == 2 and "turned off" in err and "连接器" in err
        assert len(server.requests) == n  # never sent
        code, _, err = run("schema", "tracker", "fail")
        assert code == 2 and "turned off" in err
        code, _, err = run("call", "tracker", "fal")
        assert code == 2 and "fail" not in err.split("Available")[0].split("did you mean")[-1]
