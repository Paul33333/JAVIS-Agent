"""The public share page's data: what a stranger with the link can get. The
snapshot is a whitelist, frozen at share time; research process is opt-in."""

import json

import pytest
import pytest_asyncio
from fastapi import HTTPException

from core import auth, db as db_mod
from routers import accounts, shares

SECRET_THOUGHT = "内部思考-不该公开"
SECRET_COMMAND = "cat /home/user/secret-path.txt"
SECRET_OUTPUT = "工具输出-不该公开"
PRIVATE_LOOK = "/api/look-image/conv/private.png"

SEARCH_JSON = json.dumps([
    {"title": "来源一", "url": "https://one.example.com/a/", "content": "摘要" * 400},
    {"title": "坏链接", "url": "javascript:alert(1)", "content": "x"},
])


def _segments():
    return [
        {"type": "think", "content": SECRET_THOUGHT, "startTime": 1},
        {"type": "plan", "content": "- [x] 步骤", "startTime": 1},
        {"type": "tool_call", "content": SECRET_COMMAND, "command": SECRET_COMMAND, "toolIndex": 0, "startTime": 2,
         "images": [PRIVATE_LOOK], "memory": {"path": "memories/profile.md"}},
        {"type": "tool_resp", "content": SECRET_OUTPUT, "responseText": SECRET_OUTPUT, "toolIndex": 0, "startTime": 3,
         "images": [PRIVATE_LOOK]},
        {"type": "tool_call", "content": "dra-search 'x'", "command": "dra-search 'x' --output json",
         "toolIndex": 1, "startTime": 4},
        {"type": "tool_resp", "content": "", "responseText": json.dumps(
            {"exit_code": 0, "stdout": SEARCH_JSON, "stderr": ""}), "toolIndex": 1, "startTime": 5},
        {"type": "compaction", "content": json.dumps({"mode": "summary", "note": "压缩笔记-不该公开"}), "startTime": 6},
        {"type": "future_field_type", "content": "未知类型-不该公开", "startTime": 7},
        {"type": "answer", "content": "最终回答", "startTime": 8},
    ]


FILES = {
    "outputs/r.md": "https://bucket.example.com/files/r.md",
    "upload/私密.csv": "https://bucket.example.com/files/private.csv",
    "outputs/internal.png": "/api/workspace-file/conv?path=outputs/internal.png",
    "outputs/evil.html": "javascript:alert(1)",
}


@pytest_asyncio.fixture
async def shared(tmp_path, monkeypatch):
    monkeypatch.setattr(db_mod, "DB_PATH", str(tmp_path / "conversations.db"))
    monkeypatch.setattr(auth, "_disabled_users", set())
    monkeypatch.setattr(accounts.config, "admin_usernames", frozenset())
    monkeypatch.setattr(shares.config, "public_base_url", "")
    await db_mod.init_db()
    # The first account is the admin, and admins can't be disabled.
    await db_mod.create_user("the-admin", "x")
    uid = (await db_mod.create_user("owner-name-private", "x"))["id"]
    conv = await db_mod.create_conversation(title="研究", user_id=uid)
    await db_mod.add_message(conv["id"], "user", "问题", files_url=json.dumps(
        {"工资表.xlsx": "/api/upload-thumb/x"}))
    await db_mod.add_message(
        conv["id"], "assistant", "最终回答", segments=json.dumps(_segments()), files_url=json.dumps(FILES),
        token_usage=json.dumps({"total_tokens": 123456}), search_count=2, processing_time=9.5)
    return uid, conv["id"]


async def _share(uid, cid, include_process=None, scope="all", turn=None):
    request = shares.ConversationShareRequest(scope=scope, turn=turn, include_process=include_process)
    return (await shares.share_conversation(cid, request, (uid, "owner-name-private")))["share"]


async def _page(token):
    return json.loads((await shares.public_share(token)).body)


class TestDefaultHidesTheProcess:
    @pytest.mark.asyncio
    async def test_only_question_answer_files_and_sources(self, shared):
        uid, cid = shared
        share = await _share(uid, cid)
        assert share["include_process"] is False
        page = await _page(share["token"])
        raw = json.dumps(page, ensure_ascii=False)
        for secret in (SECRET_THOUGHT, SECRET_COMMAND, SECRET_OUTPUT, "步骤", "dra-search", "压缩笔记"):
            assert secret not in raw, secret
        user, assistant = page["messages"]
        assert user["content"] == "问题" and assistant["content"] == "最终回答"
        assert "segments" not in assistant

    @pytest.mark.asyncio
    async def test_nothing_about_the_owner_or_spend(self, shared):
        uid, cid = shared
        raw = json.dumps(await _page((await _share(uid, cid))["token"]), ensure_ascii=False)
        for private in ("owner-name-private", uid, cid, "user_id", "conversation_id", "token_usage", "123456"):
            assert private not in raw, private

    @pytest.mark.asyncio
    async def test_attachment_names_and_private_urls_stay_out(self, shared):
        uid, cid = shared
        raw = json.dumps(await _page((await _share(uid, cid, True))["token"]), ensure_ascii=False)
        for private in ("工资表", "upload-thumb", "私密.csv", "private.csv", "workspace-file", "look-image", "memories/"):
            assert private not in raw, private

    @pytest.mark.asyncio
    async def test_files_are_http_results_only(self, shared):
        uid, cid = shared
        page = await _page((await _share(uid, cid))["token"])
        assert page["messages"][1]["files"] == {"outputs/r.md": "https://bucket.example.com/files/r.md"}

    @pytest.mark.asyncio
    async def test_sources_survive_without_their_tool_output(self, shared):
        uid, cid = shared
        [source] = (await _page((await _share(uid, cid))["token"]))["messages"][1]["sources"]
        assert source["url"] == "https://one.example.com/a/" and source["title"] == "来源一"
        assert len(source["snippet"]) <= shares.SHARE_SOURCE_SNIPPET_CHARS  # and no javascript: entry

    @pytest.mark.asyncio
    async def test_failed_turn_is_flagged_without_its_error_text(self, shared):
        uid, cid = shared
        await db_mod.add_message(cid, "user", "第二问")
        await db_mod.add_message(cid, "assistant", "半截", error="Traceback: /srv/internal/path secret")
        raw = (await shares.public_share((await _share(uid, cid))["token"])).body.decode()
        assert "/srv/internal/path" not in raw
        assert json.loads(raw)["messages"][-1]["failed"] is True


class TestIncludeProcess:
    @pytest.mark.asyncio
    async def test_opt_in_adds_whitelisted_segments(self, shared):
        uid, cid = shared
        share = await _share(uid, cid, True)
        assert share["include_process"] is True
        page = await _page(share["token"])
        assert page["include_process"] is True
        segments = page["messages"][1]["segments"]
        assert {s["type"] for s in segments} == {"think", "plan", "tool_call", "tool_resp", "answer"}
        raw = json.dumps(segments, ensure_ascii=False)
        assert SECRET_COMMAND in raw and SECRET_OUTPUT in raw
        for private in ("未知类型", "压缩笔记", "images", "memory"):
            assert private not in raw, private

    @pytest.mark.asyncio
    async def test_a_refresh_never_widens_or_narrows_by_itself(self, shared):
        uid, cid = shared
        await _share(uid, cid, True)
        kept = await _share(uid, cid)  # the message toolbar's one-click share sends no flag
        assert kept["include_process"] is True
        narrowed = await _share(uid, cid, False)
        assert narrowed["include_process"] is False
        assert "segments" not in (await _page(narrowed["token"]))["messages"][1]
        assert (await _share(uid, cid))["include_process"] is False

    @pytest.mark.asyncio
    async def test_long_tool_output_is_capped(self, shared, monkeypatch):
        uid, cid = shared
        monkeypatch.setattr(shares, "SHARE_TOOL_OUTPUT_MAX_CHARS", 10)
        page = await _page((await _share(uid, cid, True))["token"])
        resp = [s for s in page["messages"][1]["segments"] if s["type"] == "tool_resp"][1]
        assert resp["responseText"].endswith("已截断）") and len(resp["responseText"]) < 40


class TestEndpoint:
    @pytest.mark.asyncio
    async def test_headers_keep_the_link_out_of_caches_and_indexes(self, shared):
        uid, cid = shared
        response = await shares.public_share((await _share(uid, cid))["token"])
        assert response.headers["cache-control"] == "no-store"
        assert response.headers["x-robots-tag"] == "noindex"
        assert response.headers["referrer-policy"] == "no-referrer"

    @pytest.mark.asyncio
    async def test_title_with_quotes_stays_valid_json(self, shared):
        uid, cid = shared
        title = '带"引号"和\\反斜杠</script>'
        await db_mod.create_share("t", uid, cid, "turn", 9, title, "/share/t", "app", "[]")
        page = await _page("t")
        assert page["title"] == title and page["messages"] == []

    @pytest.mark.asyncio
    async def test_unknown_token_is_404(self, shared):
        with pytest.raises(HTTPException) as e:
            await shares.public_share("nope")
        assert e.value.status_code == 404

    @pytest.mark.asyncio
    async def test_an_html_file_share_has_no_page(self, shared):
        uid, cid = shared
        await db_mod.create_share("old", uid, cid, "all", None, "t", "https://x/y.html", "oss")
        with pytest.raises(HTTPException) as e:
            await shares.public_share("old")
        assert e.value.status_code == 404

    @pytest.mark.asyncio
    async def test_revoke_takes_it_offline_at_once(self, shared):
        uid, cid = shared
        token = (await _share(uid, cid))["token"]
        await shares.revoke_share_endpoint(token, (uid, "x"))
        with pytest.raises(HTTPException):
            await shares.public_share(token)

    @pytest.mark.asyncio
    async def test_disabled_owner_goes_offline_and_restore_brings_it_back(self, shared):
        uid, cid = shared
        token = (await _share(uid, cid))["token"]
        await accounts.admin_disable_user(uid, ("api", "api"))
        with pytest.raises(HTTPException) as e:
            await shares.public_share(token)
        assert e.value.status_code == 404
        await accounts.admin_enable_user(uid, ("api", "api"))
        assert (await _page(token))["messages"]

    @pytest.mark.asyncio
    async def test_listing_never_carries_the_snapshot(self, shared):
        uid, cid = shared
        await _share(uid, cid)
        [row] = await db_mod.list_shares(uid)
        assert "snapshot" not in row
        assert "snapshot" not in (await db_mod.find_share(cid, "all", None))
        assert "snapshot" not in (await db_mod.get_share(row["token"]))


class TestLink:
    @pytest.mark.asyncio
    async def test_relative_by_default_so_it_follows_the_address_in_use(self, shared):
        uid, cid = shared
        share = await _share(uid, cid)
        assert share["url"] == f"/share/{share['token']}"

    @pytest.mark.asyncio
    async def test_public_base_url_wins(self, shared, monkeypatch):
        uid, cid = shared
        monkeypatch.setattr(shares.config, "public_base_url", "https://research.example.com")
        share = await _share(uid, cid)
        assert share["url"] == f"https://research.example.com/share/{share['token']}"

    @pytest.mark.asyncio
    async def test_an_old_links_url_is_left_alone(self, shared, monkeypatch):
        uid, cid = shared
        monkeypatch.setattr(shares.config, "public_base_url", "https://research.example.com")
        await db_mod.create_share("old", uid, cid, "all", None, "t", "https://bucket/x.html", "oss")
        [view] = (await shares.list_shares_endpoint((uid, "x")))["shares"]
        assert view["url"] == "https://bucket/x.html" and view["legacy"] is True


class TestSourceExtraction:
    def _sources(self, command, response):
        return shares._extract_sources([
            {"type": "tool_call", "command": command, "toolIndex": 0},
            {"type": "tool_resp", "responseText": response, "toolIndex": 0},
        ])

    def test_text_output(self):
        stdout = ("--- Result 1 ---\nTitle: 标题\nURL: https://a.example.com/x\nScore: 0.9\nContent: 内容\n"
                  "--- Result 2 ---\nTitle: 二\nURL: https://b.example.com/y\n")
        got = self._sources("dra-search q", json.dumps({"exit_code": 0, "stdout": stdout, "stderr": ""}))
        assert [(s["url"], s["title"], s["snippet"]) for s in got] == [
            ("https://a.example.com/x", "标题", "内容"), ("https://b.example.com/y", "二", None)]

    def test_text_output_with_a_date_keeps_the_snippet(self):
        stdout = ("--- Result 1 ---\nTitle: 标题\nURL: https://a.example.com/x\n"
                  "Score: 0.9 | Date (est.): 2026-07-12\nContent: 内容\n")
        got = self._sources("dra-search q", json.dumps({"exit_code": 0, "stdout": stdout, "stderr": ""}))
        assert [(s["url"], s["title"], s["snippet"]) for s in got] == [
            ("https://a.example.com/x", "标题", "内容")]

    def test_output_cut_off_inside_stdout(self):
        whole = json.dumps({"exit_code": 0, "stdout": "Title: 标题\nURL: https://a.example.com/x\nContent: " + "长" * 50})
        got = self._sources("dra-search q", whole[:-20] + "...")
        assert [s["url"] for s in got] == ["https://a.example.com/x"]

    def test_truncated_json_results(self):
        results = json.dumps([{"url": "https://a.example.com/", "title": "一", "content": "c"},
                              {"url": "https://b.example.com/", "title": "二", "content": "c" * 500}],
                             ensure_ascii=False)
        got = self._sources("dra-search q --output json",
                            json.dumps({"exit_code": 0, "stdout": results[:-300], "stderr": ""}))
        assert [s["title"] for s in got] == ["一", "二"]

    def test_opened_urls(self):
        got = self._sources("dra-open-url 'https://a.example.com/x' https://b.example.com/y", "{}")
        assert [s["url"] for s in got] == ["https://a.example.com/x", "https://b.example.com/y"]

    def test_only_when_the_tool_really_ran(self):
        """Same gate as the marker protocol: a command that only mentions it."""
        stdout = "Title: 假的\nURL: https://evil.example.com/\n"
        assert self._sources("echo 'dra-search q'", json.dumps({"stdout": stdout})) == []

    def test_non_http_urls_are_dropped(self):
        stdout = "Title: x\nURL: javascript:alert(1)\n"
        assert self._sources("dra-search q", json.dumps({"stdout": stdout})) == []
