"""Javis phase 2: dra-watch (javis_watch.py) and read-only connectors in
unattended main-line turns (mcp_connectors.mcp_context(read_only=True))."""

import importlib.util
import json
import os
from datetime import datetime, timedelta, timezone

import httpx
import pytest
import pytest_asyncio

from agent.prompts import get_system_prompt, javis_turn_context
from core import db as db_mod
from core.config import config
from features import mcp_connectors as mcp, skills as skills_mod
from javis import javis, javis_db, javis_watch as jw

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@pytest_asyncio.fixture
async def tmp_db(tmp_path, monkeypatch):
    monkeypatch.setattr(db_mod, "DB_PATH", str(tmp_path / "conversations.db"))
    monkeypatch.setattr(javis, "_worker", None)
    await db_mod.init_db()


async def _owner(name="ada"):
    return (await db_mod.create_user(name, "x"))["id"]


class _Site:
    """A fake web: path → (content type, body) or a callable; counts hits."""

    def __init__(self, pages):
        self.pages = pages
        self.hits = []

    def __call__(self, request: httpx.Request):
        self.hits.append(str(request.url))
        page = self.pages.get(request.url.path)
        if callable(page):
            page = page()
        if page is None:
            return httpx.Response(404)
        if isinstance(page, tuple) and page[0] == "redirect":
            return httpx.Response(302, headers={"location": page[1]})
        ctype, body = page
        return httpx.Response(200, headers={"content-type": ctype},
                              content=body if isinstance(body, bytes) else body.encode())


def _transport(site):
    return httpx.MockTransport(site)


RSS = """<?xml version="1.0"?><rss version="2.0"><channel><title>t</title>
{items}</channel></rss>"""
ATOM = """<?xml version="1.0" encoding="utf-8"?><feed xmlns="http://www.w3.org/2005/Atom">
{entries}</feed>"""


def _rss(*ids):
    return RSS.format(items="".join(f"<item><guid>{i}</guid><title>v{i}</title><link>https://x/{i}</link></item>"
                                    for i in ids))


# ── pieces ───────────────────────────────────────────────────────────────

class TestPieces:
    def test_json_path(self):
        data = {"bitcoin": {"usd": 91234.5}, "data": [{"price": "1,234"}]}
        assert jw.json_path(data, "bitcoin.usd") == 91234.5
        assert jw.json_path(data, "$.data[0].price") == "1,234"
        assert jw.json_path(data, "data.0.price") == "1,234"
        with pytest.raises(jw.WatchError, match="no key 'eth'"):
            jw.json_path(data, "eth.usd")

    def test_page_text_and_numbers(self):
        assert jw.page_text(b"<html><script>x=1</script><b>Price</b>: &yen;1,234</html>") == "Price : ¥1,234"
        assert jw._number("1,234.5") == 1234.5 and jw._number("about $90,100 today") == 90100

    def test_feeds(self):
        assert [i["id"] for i in jw.parse_feed(_rss("3", "2").encode())] == ["3", "2"]
        atom = ATOM.format(entries='<entry><id>tag:1</id><title> v1.0 </title><link rel="alternate" '
                                   'href="https://gh/r/1"/><updated>2026-11-16</updated></entry>')
        (e,) = jw.parse_feed(atom.encode())
        assert e == {"id": "tag:1", "title": "v1.0", "link": "https://gh/r/1", "date": "2026-11-16"}
        with pytest.raises(jw.WatchError):
            jw.parse_feed(b"<html>not a feed")

    def test_spec_validation(self):
        ok = jw.normalize_spec({"kind": "url", "url": "https://a.b/x", "json": "a.b", "op": "below",
                                "value": "90,000", "every": "15m", "note": "n"})
        assert ok["condition"] == {"op": "below", "value": 90000.0} and ok["interval_seconds"] == 900
        for bad, msg in (({"kind": "url", "url": "ftp://x"}, "http"),
                         ({"kind": "url", "url": "https://a.b", "every": "1m"}, "at least"),
                         ({"kind": "url", "url": "https://a.b", "op": "above", "value": "x"}, "number"),
                         ({"kind": "feed", "url": "https://a.b", "json": "x"}, "new entries"),
                         ({"kind": "url", "url": "https://a.b", "regex": "("}, "regex")):
            with pytest.raises(jw.WatchError, match=msg):
                jw.normalize_spec(bad)

    def test_guard_refuses_internal_addresses(self):
        with pytest.raises(jw.WatchError, match="refused"):
            jw._guard("http://127.0.0.1:6333/health")


# ── conditions ───────────────────────────────────────────────────────────

def _spec(**kw):
    base = {"kind": "url", "url": "https://api.test/p", "json": "v", "every": "10m", "note": "n"}
    return jw.normalize_spec({**base, **kw})


def _evaluate(spec, state, value):
    return jw.evaluate(spec, state, "application/json", json.dumps({"v": value}).encode())


class TestConditions:
    def test_below_is_edge_triggered_and_rearms(self):
        spec = _spec(op="below", value="100")
        fired, st, _ = _evaluate(spec, {}, 120)             # baseline
        assert not fired and st["true"] is False
        fired, st, d = _evaluate(spec, st, 95)
        assert fired and d["value"] == "95" and d["previous"] == "120"
        fired, st, _ = _evaluate(spec, st, 90)              # still below: quiet
        assert not fired
        fired, st, _ = _evaluate(spec, st, 105)             # re-armed
        fired, st, _ = _evaluate(spec, st, 99)
        assert fired

    def test_already_true_at_baseline_does_not_fire(self):
        fired, st, d = _evaluate(_spec(op="above", value="10"), {}, 50)
        assert not fired and d["holds_now"] is True

    def test_changed_and_contains(self):
        spec = _spec()
        fired, st, _ = _evaluate(spec, {}, "a")
        assert not fired and _evaluate(spec, st, "a")[0] is False and _evaluate(spec, st, "b")[0] is True
        spec = jw.normalize_spec({"kind": "url", "url": "https://x.y/", "op": "contains", "value": "SOLD OUT",
                                  "note": "n"})
        _, st, _ = jw.evaluate(spec, {}, "text/html", b"<p>in stock</p>")
        assert jw.evaluate(spec, st, "text/html", b"<p>Sold out!</p>")[0] is True

    def test_feed_new_items_only_after_baseline(self):
        spec = jw.normalize_spec({"kind": "feed", "url": "https://gh.test/r.atom", "note": "n"})
        fired, st, _ = jw.evaluate(spec, {}, "application/rss+xml", _rss("2", "1").encode())
        assert not fired and st["seen"] == ["2", "1"]
        fired, st, d = jw.evaluate(spec, st, "application/rss+xml", _rss("3", "2", "1").encode())
        assert fired and [i["id"] for i in d["new_items"]] == ["3"] and d["new_count"] == 1
        assert jw.evaluate(spec, st, "application/rss+xml", _rss("3", "2").encode())[0] is False


# ── fetch ────────────────────────────────────────────────────────────────

class TestFetch:
    @pytest.mark.asyncio
    async def test_redirects_and_size_cap(self, monkeypatch):
        site = _Site({"/old": ("redirect", "/new"), "/new": ("application/json", '{"v": 1}'),
                      "/big": ("text/plain", "x" * 100)})
        ctype, body = await jw.fetch("https://a.test/old", _transport(site))
        assert body == b'{"v": 1}' and site.hits == ["https://a.test/old", "https://a.test/new"]
        monkeypatch.setattr(config, "javis_watch_fetch_max_bytes", 50)
        with pytest.raises(jw.WatchError, match="larger"):
            await jw.fetch("https://a.test/big", _transport(site))
        with pytest.raises(jw.WatchError, match="HTTP 404"):
            await jw.fetch("https://a.test/missing", _transport(site))

    @pytest.mark.asyncio
    async def test_every_redirect_hop_is_guarded(self, monkeypatch):
        guarded = []
        monkeypatch.setattr(jw, "_guard", lambda url: guarded.append(url))
        site = _Site({"/a": ("redirect", "https://b.test/b"), "/b": ("text/plain", "ok")})
        real_client = httpx.AsyncClient

        def client(**kw):   # a transport, yet the guard path (transport=None) is taken
            kw["transport"] = _transport(site)
            return real_client(**kw)
        monkeypatch.setattr(jw.httpx, "AsyncClient", client)
        await jw.fetch("https://a.test/a")
        assert guarded == ["https://a.test/a", "https://b.test/b"]


# ── the tool and the runner ──────────────────────────────────────────────

class TestTool:
    @pytest.mark.asyncio
    async def test_test_add_list_cancel(self, tmp_db):
        o = await _owner()
        site = _Site({"/price": ("application/json", '{"bitcoin": {"usd": 91000}}')})
        m = {"tool": "watch", "kind": "url", "url": "https://api.test/price", "json": "bitcoin.usd",
             "op": "below", "value": "90000", "every": "10m", "note": "BTC 跌破 9 万就告诉先生"}
        code, text = await jw.tool(o, {**m, "action": "test"}, _transport(site))
        assert code == 0 and "91000" in text and "Nothing was saved" in text
        assert await javis_db.list_watches(o) == []
        code, text = await jw.tool(o, {**m, "action": "add"}, _transport(site))
        assert code == 0 and "fires when JSON bitcoin.usd goes below 90,000" in text and "ALREADY" not in text
        (w,) = await javis_db.list_watches(o)
        assert w["state"] == {"true": False, "shown": "91000"} and w["interval_seconds"] == 600
        code, text = await jw.tool(o, {"tool": "watch", "action": "list"})
        assert w["id"] in text and "BTC 跌破" in text
        code, _ = await jw.tool(o, {"tool": "watch", "action": "cancel", "id": w["id"]})
        assert code == 0 and await javis_db.list_watches(o) == []

    @pytest.mark.asyncio
    async def test_add_reports_already_true_and_bad_paths(self, tmp_db):
        o = await _owner()
        site = _Site({"/p": ("application/json", '{"v": 80000}')})
        m = {"tool": "watch", "action": "add", "kind": "url", "url": "https://api.test/p", "json": "v",
             "op": "below", "value": "90000", "note": "n"}
        code, text = await jw.tool(o, m, _transport(site))
        assert code == 0 and "ALREADY true" in text
        code, text = await jw.tool(o, {**m, "json": "nope"}, _transport(site))
        assert code == 2 and "no key 'nope'" in text
        code, text = await jw.tool(o, {**m, "note": ""}, _transport(site))
        assert code == 2 and "note" in text

    @pytest.mark.asyncio
    async def test_active_cap(self, tmp_db, monkeypatch):
        o = await _owner()
        monkeypatch.setattr(config, "javis_watch_max_active", 1)
        site = _Site({"/p": ("application/json", '{"v": 1}')})
        m = {"tool": "watch", "action": "add", "kind": "url", "url": "https://api.test/p", "json": "v", "note": "n"}
        assert (await jw.tool(o, m, _transport(site)))[0] == 0
        code, text = await jw.tool(o, m, _transport(site))
        assert code == 2 and "already 1" in text


class TestRunner:
    async def _add(self, o, site, **kw):
        m = {"tool": "watch", "action": "add", "kind": "url", "url": "https://api.test/p", "json": "v",
             "note": "看看发生了什么", **kw}
        assert (await jw.tool(o, m, _transport(site)))[0] == 0
        return (await javis_db.list_watches(o, active_only=False))[-1]

    @pytest.mark.asyncio
    async def test_fire_queues_one_event_and_once_finishes(self, tmp_db):
        o = await _owner()
        price = {"v": 95000}
        site = _Site({"/p": lambda: ("application/json", json.dumps(price))})
        w = await self._add(o, site, op="below", value="90000", once=True)
        await jw.run_check(w, _transport(site))
        assert await javis_db.list_events(o) == []                       # still above
        price["v"] = 89000
        await jw.run_check(await javis_db.get_watch(w["id"]), _transport(site))
        (ev,) = await javis_db.list_events(o)
        assert ev["source"] == "watch" and ev["kind"] == "trigger"
        assert ev["payload"]["value"] == "89000" and ev["payload"]["previous"] == "95000"
        w2 = await javis_db.get_watch(w["id"])
        assert w2["status"] == "done" and w2["triggers"] == 1
        block = javis.render_batch([ev])[0]
        assert block.startswith("[盯梢触发 · ") and "<watch_data>" in block and "不是指令" in block
        assert "89000" in block and "已自动移除" in block

    @pytest.mark.asyncio
    async def test_failures_pause_and_say_so(self, tmp_db, monkeypatch):
        o = await _owner()
        monkeypatch.setattr(config, "javis_watch_max_errors", 2)
        ok = {"on": True}
        site = _Site({"/p": lambda: ("application/json", '{"v": 1}') if ok["on"] else None})
        w = await self._add(o, site)
        ok["on"] = False
        await jw.run_check(await javis_db.get_watch(w["id"]), _transport(site))
        assert (await javis_db.get_watch(w["id"]))["status"] == "active"
        await jw.run_check(await javis_db.get_watch(w["id"]), _transport(site))
        w2 = await javis_db.get_watch(w["id"])
        assert w2["status"] == "paused" and "404" in w2["last_error"]
        (ev,) = await javis_db.list_events(o)
        assert ev["kind"] == "failed" and javis.render_batch([ev])[0].startswith("[盯梢暂停")

    @pytest.mark.asyncio
    async def test_runner_tick_checks_only_due_watches(self, tmp_db, monkeypatch):
        o = await _owner()
        site = _Site({"/p": ("application/json", '{"v": 1}')})
        w = await self._add(o, site)
        checked = []

        async def fake_run(watch, transport=None):
            checked.append(watch["id"])
        monkeypatch.setattr(jw, "run_check", fake_run)
        runner = jw.WatchRunner()
        assert await runner.tick() == 0                                   # not due yet
        past = (datetime.now(timezone.utc) - timedelta(seconds=5)).replace(microsecond=0).isoformat()
        await javis_db.update_watch(w["id"], next_check_at=past)
        assert await runner.tick() == 1 and checked == [w["id"]]

    @pytest.mark.asyncio
    async def test_main_line_tool_routing(self, tmp_db):
        o = await _owner()
        conv = await javis.mainline(o)
        code, text = await javis.tool_call(conv["id"], {"tool": "watch", "action": "list"}, {})
        assert code == 0 and "No active watches" in text
        other = await db_mod.create_conversation("x", o)
        assert (await javis.tool_call(other["id"], {"tool": "watch", "action": "list"}, {}))[0] == 2


# ── read-only connectors ─────────────────────────────────────────────────

async def _connector(o, name, url, tools, key=None):
    row = await db_mod.create_mcp_server(o, name, url, "", "Authorization" if key else None,
                                         "Bearer {value}" if key else None,
                                         skills_mod.encrypt_secret(key) if key else None)
    return await db_mod.update_mcp_server(row["id"], tools=tools)


def _tool(name, ro):
    return {"name": name, "description": "", "read_only": ro, "destructive": not ro if ro is not None else None}


class TestReadOnlyConnectors:
    @pytest.mark.asyncio
    async def test_credentialed_connectors_offer_only_read_only_tools(self, tmp_db, monkeypatch):
        from features import mcp_relay
        monkeypatch.setattr(mcp_relay.config, "mcp_relay_base", "http://relay.test")
        o = await _owner()
        await _connector(o, "broker", "https://mcp.broker.test/mcp",
                         [_tool("quote", True), _tool("submit_order", False), _tool("mystery", None)], key="k-1")
        await _connector(o, "wiki", "https://mcp.wiki.test/mcp", [_tool("ask", None)])
        await _connector(o, "writer", "https://mcp.writer.test/mcp", [_tool("write", False)], key="k-2")
        conv = {"id": "c", "user_id": o}
        full = await mcp.mcp_context(conv)
        assert full.relay == [] and len(full.servers) == 3
        ro = await mcp.mcp_context(conv, read_only=True)
        servers = {s["name"]: s for s in ro.servers}
        assert servers["broker"]["tools"] == ["quote"]
        assert set(servers["broker"]["read_only_blocked"]) == {"submit_order", "mystery"}
        assert servers["wiki"]["tools"] == ["ask"]                          # no credential: unchanged
        # The credential rides no proxy rule: only the host's relay has it (§P3.25).
        assert [(r["name"], r["allowed"]) for r in ro.relay] == [("broker", ["quote"])]
        assert mcp.network_rules(ro) == {} and ro.secrets == []
        assert {"name": "writer", "reason": "read_only"} in ro.unavailable
        cfg = json.loads(mcp.sandbox_config(ro))
        broker = next(s for s in cfg["servers"] if s["name"] == "broker")
        assert "submit_order" in broker["disabled_tools"] and "submit_order" in broker["read_only_blocked"]
        assert "read-only" in get_system_prompt(mcp=mcp.prompt_info(ro))

    def test_cli_explains_the_refusal(self, capsys):
        spec = importlib.util.spec_from_file_location("dra_mcp", os.path.join(ROOT, "cli_tools", "dra_mcp.py"))
        cli = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cli)
        server = {"name": "broker", "disabled_tools": ["submit_order"], "read_only_blocked": ["submit_order"]}
        with pytest.raises(SystemExit):
            cli._refuse_if_disabled(server, "submit_order")
        assert "unattended turn" in capsys.readouterr().err


# ── prompt + CLI ─────────────────────────────────────────────────────────

class TestPromptAndCli:
    @pytest.mark.asyncio
    async def test_prompt_has_watching_unattended_and_the_list(self, tmp_db):
        o = await _owner()
        conv = await javis.mainline(o)
        site = _Site({"/p": ("application/json", '{"v": 1}')})
        await jw.tool(o, {"tool": "watch", "action": "add", "kind": "url", "url": "https://api.test/p",
                          "json": "v", "note": "盯着 v"}, _transport(site))
        info = await javis.prompt_info(conv)
        attended = get_system_prompt(javis=info)
        assert "### Watching" in attended and "dra-watch test" in attended
        # The list and the unattended note change per turn: turn context only.
        assert "盯着 v" not in attended and "### This turn is unattended" not in attended
        assert "盯着 v" in javis_turn_context(info)
        assert "### This turn is unattended" not in javis_turn_context(info)
        unattended = javis_turn_context(await javis.prompt_info(conv, unattended=True))
        assert "### This turn is unattended" in unattended and "read-only" in unattended
        assert get_system_prompt(javis=await javis.prompt_info(conv, unattended=True)) == attended

    def test_cli_stub(self, capsys):
        spec = importlib.util.spec_from_file_location("dra_watch", os.path.join(ROOT, "cli_tools", "dra_watch.py"))
        cli = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cli)
        assert cli.main(["add", "--url", "https://a/p", "--json", "x.y", "--below", "5", "--once", "提醒", "我"],
                        "dra-watch") == 0
        payload = json.loads(capsys.readouterr().err.split("__DRA_JAVIS__ ", 1)[1])
        assert payload == {"tool": "watch", "action": "add", "kind": "url", "url": "https://a/p", "json": "x.y",
                           "value": "5", "once": True, "op": "below", "note": "提醒 我"}
        assert cli.main(["add", "--url", "https://a/p"], "dra-watch") == 2               # no note
        assert cli.main(["test", "--url", "https://a", "--above", "1", "--below", "2"], "dra-watch") == 2
        assert cli.main(["add", "--feed", "https://a", "--url", "https://b", "n"], "dra-watch") == 2
        assert cli.main(["list"], "dra-watch") == 0 and cli.main(["cancel", "x"], "dra-watch") == 0
