"""
Share pages (server-rendered + legacy /share), Markdown export, share
records and revocation, public /share-html.
"""

import asyncio
import json
import os
import re
import secrets
import time
from typing import List, Optional
from urllib.parse import quote, urlparse

from pydantic import BaseModel

# HTML sanitizer for share pages. python-markdown passes raw HTML through, so
# without sanitization any user could inject <script> into a share page.
try:
    import nh3
except ImportError:  # pragma: no cover — requirements.txt pins it
    nh3 = None
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response

from agent.markers import _command_invokes_tool
from core.auth import get_api_or_jwt_user, is_user_disabled
from core.config import config, is_upload_path, logger
from core.db import (
    create_share,
    delete_share,
    find_share,
    get_messages,
    get_share,
    get_share_snapshot,
    list_shares,
    refresh_share,
    shares_of_conversation,
)
from routers.common import (
    _json_field,
    _local_stamp,
    _owned_conversation,
    _owns,
    _read_text,
    _remove_local_file,
    _write_text,
)
from sandbox.sandbox_manager import (
    CloudError,
    _cloud_enabled,
    delete_cloud_file,
    file2cloud_async,
)

router = APIRouter()


# ============================================================================
# Legacy: POST /share renders client-supplied messages into an HTML file
# ============================================================================

SHARE_HTML_CSS = """
* { margin: 0; padding: 0; box-sizing: border-box; }
body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; background: #f5f5f4; color: #1c1917; line-height: 1.6; }
.container { max-width: 860px; margin: 0 auto; padding: 32px 20px; }
.header { text-align: center; padding: 24px 0 32px; border-bottom: 1px solid #e7e5e4; margin-bottom: 32px; }
.header h1 { font-size: 18px; font-weight: 600; color: #44403c; }
.header .meta { font-size: 12px; color: #a8a29e; margin-top: 6px; }
.msg { margin-bottom: 20px; }
.msg-user { display: flex; justify-content: flex-end; }
.msg-user .bubble { max-width: 80%; padding: 12px 18px; border-radius: 16px; background: #4f46e5; color: #fff; font-size: 14px; white-space: pre-wrap; word-break: break-word; }
.msg-assistant { border-left: 2px solid #a5b4fc; padding-left: 16px; }
.think-block { margin: 8px 0; }
.think-block summary { font-size: 12px; color: #a8a29e; cursor: pointer; user-select: none; }
.think-block .think-body { margin-top: 8px; padding: 12px; background: #fafaf9; border-radius: 8px; font-size: 13px; color: #78716c; white-space: pre-wrap; }
.tool-block { margin: 10px 0; border-left: 3px solid #6ee7b7; padding-left: 12px; }
.tool-block summary { font-size: 12px; color: #059669; cursor: pointer; user-select: none; font-weight: 500; }
.tool-block .tool-body { margin-top: 6px; padding: 10px; background: #f0fdf4; border-radius: 6px; font-size: 12px; white-space: pre-wrap; overflow-x: auto; font-family: "SF Mono", "Fira Code", monospace; }
.tool-resp-block { margin: 6px 0 6px 12px; }
.tool-resp-block summary { font-size: 12px; color: #a8a29e; cursor: pointer; user-select: none; }
.tool-resp-block .resp-body { margin-top: 4px; padding: 8px; background: #fafaf9; border-radius: 6px; font-size: 12px; white-space: pre-wrap; overflow-x: auto; font-family: "SF Mono", "Fira Code", monospace; max-height: 400px; overflow-y: auto; }
.answer { font-size: 14px; margin: 8px 0; }
.answer p { margin: 6px 0; }
.answer h1, .answer h2, .answer h3 { margin: 16px 0 8px; font-weight: 600; }
.answer h1 { font-size: 18px; } .answer h2 { font-size: 16px; } .answer h3 { font-size: 14px; }
.answer ul, .answer ol { padding-left: 20px; margin: 6px 0; }
.answer li { margin: 2px 0; }
.answer code { background: #f1f5f9; padding: 1px 4px; border-radius: 3px; font-size: 13px; font-family: "SF Mono", "Fira Code", monospace; }
.answer pre { background: #1e293b; color: #e2e8f0; padding: 14px; border-radius: 8px; overflow-x: auto; font-size: 13px; margin: 10px 0; }
.answer pre code { background: none; padding: 0; color: inherit; }
.answer blockquote { border-left: 3px solid #d6d3d1; padding-left: 12px; color: #78716c; margin: 8px 0; }
.answer table { border-collapse: collapse; width: 100%; margin: 10px 0; font-size: 13px; }
.answer th, .answer td { border: 1px solid #d6d3d1; padding: 6px 10px; text-align: left; }
.answer th { background: #f5f5f4; font-weight: 600; }
.answer a { color: #4f46e5; }
.files-section { margin: 12px 0; padding: 10px 14px; background: #fafaf9; border-radius: 8px; }
.files-section .files-title { font-size: 12px; font-weight: 600; color: #78716c; margin-bottom: 6px; }
.files-section a { display: block; font-size: 13px; color: #4f46e5; text-decoration: none; margin: 2px 0; }
.files-section a:hover { text-decoration: underline; }
.images-section { margin: 12px 0; }
.images-section img { max-width: 100%; border-radius: 8px; margin: 4px 0; }
.stats { font-size: 12px; color: #a8a29e; margin-top: 8px; }
.footer { text-align: center; padding: 32px 0; font-size: 12px; color: #d6d3d1; border-top: 1px solid #e7e5e4; margin-top: 32px; }
"""

SHARE_HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>{title}</title>
<style>{css}</style>
</head>
<body>
<div class="container">
<div class="header"><h1>{title}</h1><div class="meta">生成时间: {datetime} · Javis</div></div>
{messages_html}
<div class="footer">Generated by Javis</div>
</div>
</body>
</html>"""


def _safe_http_url(url) -> str:
    """Return the URL if it's a plain http(s) URL, else ''.

    Escaping alone doesn't stop `javascript:` hrefs — the scheme must be
    validated before the URL lands in an href/src attribute.
    """
    if not isinstance(url, str):
        return ""
    try:
        return url if urlparse(url).scheme in ("http", "https") else ""
    except ValueError:
        return ""


def _sanitize_rendered_html(html: str) -> str:
    """Strip scripts/event handlers from markdown-rendered HTML.

    The share request body is client-supplied, and python-markdown passes raw
    HTML through untouched — without this, /share is stored XSS.
    """
    if nh3 is not None:
        return nh3.clean(html)
    logger.warning("nh3 not installed — share HTML falls back to full escaping")
    return _escape_html(html)


def _render_share_html(messages: list, title: str) -> str:
    """Render chat messages into self-contained HTML."""
    from markdown import markdown as md_render

    parts: list[str] = []
    for msg in messages:
        role = msg.get("role", "")
        if role == "system":
            continue

        if role == "user":
            content = msg.get("content", "")
            parts.append(
                '<div class="msg msg-user"><div class="bubble">'
                f'{_escape_html(content)}'
                '</div></div>'
            )
            continue

        # Assistant message — fields are client-supplied, normalize the types
        segs = msg.get("segments", [])
        if not isinstance(segs, list):
            segs = []
        files_url = msg.get("filesUrl", {}) or {}
        if not isinstance(files_url, dict):
            files_url = {}
        pics_url = msg.get("picsUrl", []) or []
        if not isinstance(pics_url, list):
            pics_url = []
        search_count = msg.get("searchCount")
        processing_time = msg.get("processingTime")
        token_usage = msg.get("tokenUsage")

        if segs:
            for seg in segs:
                if not isinstance(seg, dict):
                    continue
                stype = seg.get("type", "")
                scontent = seg.get("content", "")
                if stype == "think":
                    parts.append(
                        '<details class="think-block"><summary>思考过程</summary>'
                        f'<div class="think-body">{_escape_html(scontent)}</div>'
                        '</details>'
                    )
                elif stype == "tool_call":
                    cmd = seg.get("command", scontent)
                    idx = seg.get("toolIndex", 0)
                    desc = seg.get("description")
                    label = f" · {_escape_html(desc)}" if isinstance(desc, str) and desc else ""
                    parts.append(
                        f'<details class="tool-block"><summary>工具调用 #{idx}{label}</summary>'
                        f'<div class="tool-body">{_escape_html(cmd)}</div>'
                        '</details>'
                    )
                elif stype == "tool_resp":
                    resp = seg.get("responseText", scontent)
                    idx = seg.get("toolIndex", 0)
                    exit_code = seg.get("exitCode")
                    label = f"工具响应 #{idx}" + (f" (exit: {exit_code})" if exit_code is not None else "")
                    parts.append(
                        f'<details class="tool-resp-block"><summary>{label}</summary>'
                        f'<div class="resp-body">{_escape_html(resp)}</div>'
                        '</details>'
                    )
                elif stype == "steer":
                    who = "Javis" if seg.get("sender") else "用户"
                    parts.append(
                        f'<div class="tool-block"><b>{who}在运行中补充：</b>'
                        f'{_escape_html(scontent)}</div>'
                    )
                elif stype == "answer":
                    rendered = _sanitize_rendered_html(
                        md_render(str(scontent), extensions=["extra", "toc", "tables"])
                    )
                    parts.append(f'<div class="answer">{rendered}</div>')
        elif msg.get("content"):
            rendered = _sanitize_rendered_html(
                md_render(str(msg["content"]), extensions=["extra", "toc", "tables"])
            )
            parts.append(f'<div class="answer">{rendered}</div>')

        # Files — names and URLs are client-supplied: escape both, and drop
        # entries whose URL isn't plain http(s) (javascript: etc.).
        safe_files = {
            name: safe_url
            for name, url in files_url.items()
            if not is_upload_path(name) and (safe_url := _safe_http_url(url))
        }
        if safe_files:
            file_links = "".join(
                f'<a href="{_escape_html(url)}" target="_blank" rel="noopener noreferrer">{_escape_html(str(name))}</a>'
                for name, url in safe_files.items()
            )
            parts.append(
                '<div class="files-section">'
                f'<div class="files-title">结果文件 ({len(safe_files)})</div>'
                f'{file_links}</div>'
            )

        # Images — same treatment as file links
        safe_pics = [u for url in pics_url if (u := _safe_http_url(url))]
        if safe_pics:
            imgs = "".join(f'<img src="{_escape_html(url)}" alt="generated image" />' for url in safe_pics)
            parts.append(f'<div class="images-section">{imgs}</div>')

        # Stats — client-supplied, so type-check before applying numeric formats
        stats_parts = []
        if isinstance(search_count, (int, float)) and not isinstance(search_count, bool):
            stats_parts.append(f"{int(search_count)} 次工具调用")
        if isinstance(processing_time, (int, float)) and not isinstance(processing_time, bool):
            stats_parts.append(f"{processing_time:.0f}s")
        if isinstance(token_usage, dict):
            total = token_usage.get("total_tokens")
            if isinstance(total, (int, float)) and not isinstance(total, bool) and total > 0:
                stats_parts.append(f"{_fmt_tokens(total)} tokens")
            image = token_usage.get("image_tokens")
            if isinstance(image, (int, float)) and not isinstance(image, bool) and image > 0:
                stats_parts.append(f"图片 token {_fmt_tokens(image)}")
            cached = token_usage.get("cached_tokens")
            if isinstance(cached, (int, float)) and not isinstance(cached, bool) and cached > 0:
                stats_parts.append(f"缓存命中 {_fmt_tokens(cached)}")
        if stats_parts:
            parts.append(f'<div class="stats">{" · ".join(stats_parts)}</div>')

    now_str = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
    return SHARE_HTML_TEMPLATE.format(
        title=_escape_html(title),
        css=SHARE_HTML_CSS,
        datetime=now_str,
        messages_html="\n".join(parts),
    )


def _fmt_tokens(n) -> str:
    """Compact token count for the share page (12345 → 12.3K)."""
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}K"
    return str(int(n))


def _escape_html(text) -> str:
    if not isinstance(text, str):
        text = str(text)
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


class ShareRequest(BaseModel):
    messages: List[dict]
    title: str = "Javis - 对话记录"


SHARE_DEFAULT_TITLE = "Javis - 对话记录"


def _share_file_name(token: str) -> str:
    return f"share_{token}.html"


async def _publish_share_html(file_name: str, html: str) -> tuple[str, str]:
    """Write a share page locally, upload it to OSS when configured.
    Returns (url, storage) — storage 'oss' or 'local'."""
    local_path = os.path.join(config.file_path, file_name)
    await asyncio.to_thread(_write_text, local_path, html)
    logger.info(f"Share HTML saved locally: {file_name} ({len(html)} bytes)")

    if _cloud_enabled():
        try:
            oss_url = await file2cloud_async(file_name, headers={
                'Content-Type': 'text/html; charset=utf-8',
                'Content-Disposition': 'inline',
                # Updating re-uploads under the same key and revoking deletes
                # it — neither may be masked by a cached copy (e.g. a CDN in
                # front of the bucket later).
                'Cache-Control': 'no-cache',
            })
            logger.info(f"Share HTML uploaded to OSS: {oss_url}")
            return oss_url, "oss"
        except Exception as e:
            logger.warning(f"OSS upload failed for share HTML, returning direct download: {e}")

    # /api prefix: the frontend resolves this URL against its own origin, and
    # both the Vite dev proxy and the Nginx example only forward /api/* to the
    # backend — a bare /share-html/... link 404s in every deployment.
    return f"/api/share-html/{file_name}", "local"


async def _remove_share_files(share: dict) -> None:
    """Take a share page offline: the local copy (what /share-html serves)
    and, for an OSS share, the public object — verified gone. Raises when the
    OSS object could not be removed; the caller keeps the record then, so the
    user can retry rather than lose the only handle on a live public page. An
    in-app share has no files: deleting its record is what takes it offline."""
    if share.get("storage") == SHARE_STORAGE_APP:
        return
    file_name = _share_file_name(share["token"])
    await asyncio.to_thread(_remove_local_file, os.path.join(config.file_path, file_name))
    if share.get("storage") == "oss":
        if not _cloud_enabled():
            raise CloudError("OSS is not configured on this server — cannot delete the public copy")
        await asyncio.to_thread(delete_cloud_file, file_name)


# ============================================================================
# Share snapshots: what the public page at /share/{token} is allowed to see
# ============================================================================

SHARE_STORAGE_APP = "app"
# One tool output, in a share that includes the process. The chat keeps the full
# text; a reader of a public page doesn't need a megabyte of it.
SHARE_TOOL_OUTPUT_MAX_CHARS = 20_000
SHARE_SOURCE_SNIPPET_CHARS = 300

_PROCESS_SEGMENT_TYPES = {"think", "answer", "tool_call", "tool_resp", "plan", "steer", "notice"}
# A whitelist on purpose: a field added to segments later stays private until
# someone decides it belongs on a public page. Left out today: `images` (dra-look
# previews need the owner's login), `memory`, and compaction dividers (their note
# is fetched with the owner's login).
_SEGMENT_FIELDS = ("type", "content", "startTime", "toolIndex", "command", "description",
                   "responseText", "exitCode", "execTime", "parallelGroup", "parallelSize")

_SEARCH_JSON_PAIR_RE = re.compile(r'"url":\s*"([^"]+)"[^{}]*?"title":\s*"([^"]*)"')
_SEARCH_TEXT_RE = re.compile(
    r"Title:[ \t]*(.+)\s*\n\s*URL:[ \t]*(\S+)(?:\s*\nScore:[^\n]*)?(?:\s*\nContent:[ \t]*([^\n]*))?"
)
_URL_IN_COMMAND_RE = re.compile(r"""https?://[^\s"',]+""")
_STDOUT_FIELD_RE = re.compile(r'"stdout":\s*"((?:[^"\\]|\\.)*)', re.S)


def _tool_stdout(raw: str) -> str:
    """The stdout of a stored tool response: `{"exit_code", "stdout", "stderr"}`,
    usually cut off inside stdout, which breaks a plain json.loads."""
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict) and isinstance(parsed.get("stdout"), str):
            return parsed["stdout"]
    except ValueError:
        pass
    m = _STDOUT_FIELD_RE.search(raw)
    if not m:
        return raw
    body = m.group(1)
    try:
        return json.loads(f'"{body}"')
    except ValueError:
        return body.replace("\\n", "\n").replace('\\"', '"')


def _add_source(out: dict, url, title=None, snippet=None) -> None:
    url = _safe_http_url(url)
    if not url:
        return
    key = url.rstrip("/")
    existing = out.get(key)
    if existing and existing.get("title"):
        return  # search results (with a title) beat bare dra-open-url URLs
    out[key] = {
        "url": url,
        "title": (title or "").strip() or (existing or {}).get("title"),
        "snippet": (snippet or "")[:SHARE_SOURCE_SNIPPET_CHARS].strip() or (existing or {}).get("snippet"),
    }


def _parse_search_output(stdout: str, out: dict) -> None:
    text = stdout.strip()
    if text.startswith("["):
        try:
            results = json.loads(text)
        except ValueError:
            for url, title in _SEARCH_JSON_PAIR_RE.findall(text):
                _add_source(out, url, title)
            return
        if isinstance(results, list):
            for r in results:
                if isinstance(r, dict):
                    _add_source(out, r.get("url"), r.get("title"), r.get("content"))
            return
    for title, url, snippet in _SEARCH_TEXT_RE.findall(stdout):
        _add_source(out, url, title, snippet)


def _extract_sources(segments: list) -> list:
    """Sources for the page's source bar and citation hover cards: search results
    plus the URLs the agent opened. Server-side, because the tool output they come
    from is not public unless the owner includes the process. Follows
    frontend/src/utils/sources.ts."""
    calls = {}
    for seg in segments:
        if isinstance(seg, dict) and seg.get("type") == "tool_call" and "toolIndex" in seg:
            calls[seg["toolIndex"]] = str(seg.get("command") or seg.get("content") or "")
    out: dict = {}
    for seg in segments:
        if not (isinstance(seg, dict) and seg.get("type") == "tool_resp"):
            continue
        command = calls.get(seg.get("toolIndex"))
        if command is None:
            continue
        if _command_invokes_tool(command, "dra-search"):
            _parse_search_output(_tool_stdout(str(seg.get("responseText") or seg.get("content") or "")), out)
        elif _command_invokes_tool(command, "dra-open-url"):
            for url in _URL_IN_COMMAND_RE.findall(command):
                _add_source(out, url)
    return list(out.values())


def _public_segment(seg: dict) -> dict:
    public = {k: seg[k] for k in _SEGMENT_FIELDS if k in seg}
    if public.get("type") == "tool_resp":
        for field in ("content", "responseText"):
            if isinstance(public.get(field), str) and len(public[field]) > SHARE_TOOL_OUTPUT_MAX_CHARS:
                public[field] = public[field][:SHARE_TOOL_OUTPUT_MAX_CHARS] + "\n…（输出过长，已截断）"
    return public


def _public_files(files_url) -> dict:
    """Result files reachable without a login. Uploads are the user's inputs, and
    their URLs need the owner's login anyway."""
    if not isinstance(files_url, dict):
        return {}
    return {path: url for path, url in files_url.items()
            if not is_upload_path(path) and _safe_http_url(url)}


def _share_snapshot(rows: list, include_process: bool) -> list:
    """DB rows → the JSON a stranger gets. Built from named fields only, and
    frozen: later messages in the conversation never reach this link. A failed
    turn is flagged without its error text, which can name internals."""
    messages = []
    for m in rows:
        if m.get("role") == "user":
            messages.append({"role": "user", "content": m.get("content") or "",
                             "source": m.get("source") if m.get("source") == "scheduled" else None})
        elif m.get("role") == "assistant":
            segments = _json_field(m.get("segments"), [])
            segments = [s for s in segments if isinstance(s, dict)] if isinstance(segments, list) else []
            public = {
                "role": "assistant",
                "content": m.get("content") or "",
                "failed": bool(m.get("error")),
                "files": _public_files(_json_field(m.get("files_url"), {})),
                "sources": _extract_sources(segments),
                "searchCount": m.get("search_count"),
                "processingTime": m.get("processing_time"),
            }
            if include_process:
                public["segments"] = [_public_segment(s) for s in segments
                                      if s.get("type") in _PROCESS_SEGMENT_TYPES]
            messages.append(public)
    return messages


def _share_page_path(token: str) -> str:
    return f"/share/{token}"


def _split_turns(rows: list) -> list:
    """Group messages into turns: each user row opens one (the frontend's
    deriveTurns rule, so turn indexes agree across client and server)."""
    turns: list = []
    for m in rows:
        if m.get("role") == "user":
            turns.append([m])
        elif m.get("role") == "assistant" and turns:
            turns[-1].append(m)
    return turns


class ConversationShareRequest(BaseModel):
    scope: str = "all"          # 'all' | 'turn'
    turn: Optional[int] = None  # 0-based, required for scope='turn'
    # Thinking, tool calls and their output. None keeps what the link already has
    # (new links: off), so a one-click refresh never widens what is public.
    include_process: Optional[bool] = None


def _share_view(share: dict) -> dict:
    view = {k: share.get(k) for k in
            ("token", "conversation_id", "scope", "turn", "title", "url", "created_at", "updated_at")}
    in_app = share.get("storage") == SHARE_STORAGE_APP
    if in_app and config.public_base_url:
        view["url"] = config.public_base_url + view["url"]
    view["include_process"] = bool(share.get("include_process"))
    view["legacy"] = not in_app
    return view


@router.post("/conversations/{conversation_id}/share")
async def share_conversation(conversation_id: str, request: ConversationShareRequest,
                             current: tuple = Depends(get_api_or_jwt_user)):
    """Publish (or refresh) a public page of a conversation or one turn of it.

    The snapshot is built server-side from the DB — the public page never carries
    client-supplied content, and it works from the sidebar without the
    conversation being loaded. Re-sharing the same conversation/turn updates
    the existing link in place instead of minting another public URL. A link from
    before in-app pages moves here too: its HTML file is taken down first, and if
    that fails nothing changes, so the page can't outlive its only record."""
    conv = await _owned_conversation(conversation_id, current)
    if request.scope not in ("all", "turn"):
        raise HTTPException(status_code=400, detail="scope must be 'all' or 'turn'")
    rows = await get_messages(conversation_id)
    turns = _split_turns(rows)
    if not turns:
        raise HTTPException(status_code=400, detail="对话还没有内容，无法分享")
    title = conv.get("title") or SHARE_DEFAULT_TITLE
    turn = None
    if request.scope == "turn":
        if request.turn is None or not (0 <= request.turn < len(turns)):
            raise HTTPException(status_code=404, detail="Turn not found")
        turn = request.turn
        selected = turns[turn]
        title = f"{title} · 第 {turn + 1} 轮"
    else:
        selected = [m for t in turns for m in t]

    existing = await find_share(conversation_id, request.scope, turn)
    token = existing["token"] if existing else secrets.token_urlsafe(16)
    include_process = (request.include_process if request.include_process is not None
                       else bool(existing and existing.get("include_process")))

    def build_snapshot() -> str:
        return json.dumps(_share_snapshot(selected, include_process), ensure_ascii=False)

    snapshot = await asyncio.to_thread(build_snapshot)
    url = _share_page_path(token)
    if existing:
        if existing.get("storage") != SHARE_STORAGE_APP:
            try:
                await _remove_share_files(existing)
            except Exception as e:
                logger.warning(f"Could not take down the old share page {token}: {e}")
                raise HTTPException(status_code=502, detail=f"更新失败，旧的公开页面未能删除，请重试：{e}")
        share = await refresh_share(token, title, url, SHARE_STORAGE_APP, snapshot, include_process)
    else:
        owner = conv.get("user_id")
        share = await create_share(token, owner, conversation_id, request.scope, turn, title, url,
                                   SHARE_STORAGE_APP, snapshot, include_process)
    return {"share": _share_view(share), "updated": bool(existing)}


@router.get("/public/shares/{token}")
async def public_share(token: str):
    """The read-only page's data. Intentionally public: the 128-bit token is the
    credential. Serves the frozen snapshot only, and nothing about the owner. A
    disabled account's pages are offline until it is restored."""
    share = await get_share_snapshot(token)
    if not share or not share.get("snapshot") or is_user_disabled(share.get("user_id")):
        raise HTTPException(status_code=404, detail="Share not found")
    meta = json.dumps({
        "title": share["title"],
        "scope": share["scope"],
        "turn": share["turn"],
        "include_process": bool(share["include_process"]),
        "updated_at": share["updated_at"],
    }, ensure_ascii=False)
    # Spliced rather than re-parsed: the snapshot is our own json.dumps output
    # and can run to megabytes.
    body = f'{meta[:-1]}, "messages": {share["snapshot"]}}}'
    return Response(content=body, media_type="application/json", headers={
        # Revoking and updating must take effect at once, and the token in the URL
        # must not end up in a search index or a third party's logs.
        "Cache-Control": "no-store",
        "X-Robots-Tag": "noindex",
        "Referrer-Policy": "no-referrer",
    })


def _export_markdown(conv: dict, rows: list) -> str:
    """A conversation as a Markdown document: per turn the question, the final
    answer and its result-file links. Thinking and tool output are left out —
    this is the readable record, the share page / app holds the process."""
    title = conv.get("title") or "新对话"
    turns = _split_turns(rows)
    stamp = _local_stamp(config.scheduled_default_timezone, "%Y-%m-%d %H:%M")
    out = [f"# {title}", "", f"> 导出自 DeepResearch · {stamp} · 共 {len(turns)} 轮", ""]
    for i, turn in enumerate(turns):
        user, answers = turn[0], turn[1:]
        out += ["---", "", f"## 第 {i + 1} 轮", "", "### 问题"
                + ("（定时任务自动发送）" if user.get("source") == "scheduled" else ""), ""]
        out += [(user.get("content") or "").strip() or "（空）", ""]
        attachments = list(_json_field(user.get("files_url"), {}) or {})
        if attachments:
            out += ["附件：" + "、".join(f"`{n}`" for n in attachments), ""]
        out += ["### 回答", ""]
        if not answers:
            out += ["（本轮没有回答）", ""]
        for a in answers:
            if a.get("error"):
                out += [f"> ⚠️ 本轮失败：{' '.join(str(a['error']).split())}", ""]
            out += [(a.get("content") or "").strip() or "（空）", ""]
            files = {n: u for n, u in (_json_field(a.get("files_url"), {}) or {}).items()
                     if not is_upload_path(n) and _safe_http_url(u)}
            if files:
                out += ["**结果文件**", ""]
                out += [f"- [{n}]({u})" for n, u in files.items()]
                out += [""]
    return "\n".join(out).rstrip() + "\n"


@router.get("/conversations/{conversation_id}/export")
async def export_conversation(conversation_id: str, format: str = Query("md"),
                              current: tuple = Depends(get_api_or_jwt_user)):
    conv = await _owned_conversation(conversation_id, current)
    if format != "md":
        raise HTTPException(status_code=400, detail="Only format=md is supported")
    md = _export_markdown(conv, await get_messages(conversation_id))
    name = quote(f"{conv.get('title') or 'conversation'}.md", safe="")
    return Response(content=md, media_type="text/markdown; charset=utf-8", headers={
        "Content-Disposition": f"attachment; filename=\"conversation.md\"; filename*=UTF-8''{name}",
    })


@router.get("/conversations/{conversation_id}/shares")
async def list_conversation_shares(conversation_id: str, current: tuple = Depends(get_api_or_jwt_user)):
    await _owned_conversation(conversation_id, current)
    return {"shares": [_share_view(s) for s in await shares_of_conversation(conversation_id)]}


@router.get("/shares")
async def list_shares_endpoint(current: tuple = Depends(get_api_or_jwt_user)):
    user_id, _username = current
    shares = await list_shares(user_id if user_id != "api" else None)
    return {"shares": [_share_view(s) for s in shares]}


async def _revoke(share: dict) -> None:
    try:
        await _remove_share_files(share)
    except Exception as e:
        logger.warning(f"Share revoke failed for {share['token']}: {e}")
        raise HTTPException(status_code=502, detail=f"撤销失败，公开页面可能仍可访问，请重试：{e}")
    await delete_share(share["token"])


@router.delete("/shares/{token}")
async def revoke_share_endpoint(token: str, current: tuple = Depends(get_api_or_jwt_user)):
    user_id, _username = current
    share = await get_share(token)
    if not share or not _owns(share, user_id):
        raise HTTPException(status_code=404, detail="Share not found")
    await _revoke(share)
    return {"ok": True}


@router.delete("/shares")
async def revoke_all_shares_endpoint(current: tuple = Depends(get_api_or_jwt_user)):
    user_id, _username = current
    if user_id == "api":
        # Not a sensible bulk action for the API key.
        raise HTTPException(status_code=400, detail="Revoke shares individually with the API key")
    revoked, failed = 0, 0
    for share in await list_shares(user_id):
        try:
            await _revoke(share)
            revoked += 1
        except HTTPException:
            failed += 1
    return {"revoked": revoked, "failed": failed}


@router.post("/share")
async def share_chat(request: ShareRequest, current: tuple = Depends(get_api_or_jwt_user)):
    """Legacy: render client-supplied messages. Kept for API callers — the web
    app uses /conversations/{id}/share. Now recorded (listable, revocable) and
    random-named like the rest."""
    user_id, _username = current
    html = _render_share_html(request.messages, request.title)
    token = secrets.token_urlsafe(16)
    file_name = _share_file_name(token)
    url, storage = await _publish_share_html(file_name, html)
    await create_share(token, user_id if user_id != "api" else None, None, "legacy", None,
                       request.title, url, storage)
    return {"url": url, "fileName": file_name}


@router.get("/share-html/{file_name}")
async def serve_share_html(file_name: str):
    """Serve a share HTML file directly when OSS is not configured.

    This endpoint is intentionally public (share links have no auth), so it must
    only ever expose the share files it generates — never arbitrary files in the
    Downloads dir, which also holds every user's result-file copies. Restrict to
    the `share_*.html` name pattern in addition to basename-stripping.
    """
    safe_name = os.path.basename(file_name)
    if not (safe_name.startswith("share_") and safe_name.endswith(".html")):
        raise HTTPException(status_code=404, detail="Share file not found")
    local_path = os.path.join(config.file_path, safe_name)
    if not os.path.isfile(local_path):
        raise HTTPException(status_code=404, detail="Share file not found")
    html = await asyncio.to_thread(_read_text, local_path)
    return Response(content=html, media_type="text/html; charset=utf-8")
