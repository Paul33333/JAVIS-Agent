"""
Fetching a skill from the web (skills phase 3) — for the import review.

Three kinds of link:
  - GitHub: a repo / `tree/<ref>/<dir>` / `blob/<ref>/<dir>/SKILL.md` — read
    through the contents API (one request per directory) and downloaded
    file by file; `GITHUB_TOKEN` in the env raises the anonymous rate limit.
  - A direct `.zip` / `.skill` archive.
  - A raw SKILL.md (a single-file skill).

Every request goes through the SSRF guard (`routers.files._assert_fetchable`)
and redirects are followed by hand, each hop re-checked — never
`follow_redirects=True`. Sizes are capped while streaming, file count and
request count are capped too. The result is a file list for
skills.build_skill; nothing here stores anything.
"""

import asyncio
import json
import os
import posixpath
import re
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote, urljoin, urlparse

import httpx

from core.config import config
from features.skills import SKILL_FILE, SkillError, normalize_path, read_archive

_GITHUB_RE = re.compile(
    r"https?://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?"
    r"(?:/(tree|blob)/([^/]+)((?:/[^?#]*)?))?/?(?:[?#].*)?$")
_MAX_REDIRECTS = 3
_UA = "DeepResearchAgent-skill-import/1.0"


def _client() -> httpx.AsyncClient:
    """The HTTP client (tests swap in a MockTransport)."""
    return httpx.AsyncClient(timeout=config.skill_fetch_timeout, follow_redirects=False,
                             headers={"User-Agent": _UA})


async def _guard(url: str) -> None:
    from fastapi import HTTPException

    from routers.files import _assert_fetchable
    try:
        await asyncio.to_thread(_assert_fetchable, url)
    except HTTPException as e:
        raise SkillError("不能访问这个地址（只支持公网的 http / https 链接）") from e


async def _get(client: httpx.AsyncClient, url: str, limit: int,
               headers: Optional[Dict[str, str]] = None) -> Tuple[bytes, str]:
    """(body, content-type) of a GET, redirects followed by hand (each hop
    guarded), the body capped at `limit` bytes while streaming."""
    for _ in range(_MAX_REDIRECTS + 1):
        await _guard(url)
        async with client.stream("GET", url, headers=headers) as resp:
            if resp.status_code in (301, 302, 303, 307, 308) and resp.headers.get("location"):
                url = urljoin(url, resp.headers["location"])
                continue
            if resp.status_code == 404:
                raise SkillError("链接不存在（404）")
            if resp.status_code == 403 and "api.github.com" in url:
                raise SkillError("GitHub 拒绝了请求（可能是匿名访问次数用完了，过一会儿再试）")
            if resp.status_code >= 400:
                raise SkillError(f"下载失败（HTTP {resp.status_code}）")
            declared = resp.headers.get("content-length")
            if declared and declared.isdigit() and int(declared) > limit:
                raise SkillError(f"文件太大（最大 {limit // (1024 * 1024)} MB）")
            body = bytearray()
            async for chunk in resp.aiter_bytes():
                body += chunk
                if len(body) > limit:
                    raise SkillError(f"文件太大（最大 {limit // (1024 * 1024)} MB）")
            return bytes(body), resp.headers.get("content-type", "")
    raise SkillError("重定向次数过多")


def _from_single(body: bytes, ctype: str) -> List[Dict[str, Any]]:
    """An archive or a raw SKILL.md; anything else is refused with a hint."""
    if body[:4] == b"PK\x03\x04":
        return read_archive(body)
    text = body.decode("utf-8", errors="replace").lstrip("\ufeff")
    if text.startswith("---"):
        return [{"path": SKILL_FILE, "content": body, "executable": False}]
    if "html" in ctype.lower() or text.lstrip().lower().startswith(("<!doctype", "<html")):
        raise SkillError("这个链接是网页，不是技能文件。GitHub 请用仓库或目录的链接；"
                         "其他来源请用 .zip / .skill 压缩包或 SKILL.md 文件的直链")
    raise SkillError("无法识别的内容：需要 .zip / .skill 压缩包或 SKILL.md 文件")


async def _github(client: httpx.AsyncClient, owner: str, repo: str, ref: Optional[str],
                  path: str) -> List[Dict[str, Any]]:
    headers = {"Accept": "application/vnd.github+json"}
    token = os.environ.get("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    api = f"https://api.github.com/repos/{owner}/{repo}/contents"
    q = f"?ref={quote(ref)}" if ref else ""
    requests_left = config.skill_github_max_requests
    files: List[Dict[str, Any]] = []
    budget = config.skill_max_bytes
    queue = [path.strip("/")]
    root = path.strip("/")
    while queue:
        d = queue.pop(0)
        requests_left -= 1
        if requests_left < 0:
            raise SkillError("目录太大（请求次数超过上限），请指向技能所在的那一个文件夹")
        body, _ = await _get(client, f"{api}/{quote(d)}{q}" if d else f"{api}{q}", 2 * 1024 * 1024, headers)
        listing = json.loads(body)
        if isinstance(listing, dict):  # a file: its folder is the skill
            if listing.get("name") != SKILL_FILE:
                raise SkillError("请用技能文件夹（或其中 SKILL.md）的链接")
            root = posixpath.dirname(listing.get("path", ""))
            queue = [root]
            continue
        for item in listing:
            rel = posixpath.relpath(item.get("path", ""), root) if root else item.get("path", "")
            if item.get("type") == "dir":
                if normalize_path(rel) is not None:
                    queue.append(item["path"])
                continue
            if item.get("type") != "file" or normalize_path(rel) is None:
                continue
            if len(files) >= config.skill_max_files:
                raise SkillError(f"一个技能最多 {config.skill_max_files} 个文件")
            size = int(item.get("size") or 0)
            budget -= size
            if budget < 0:
                raise SkillError(f"技能解压后最大 {config.skill_max_bytes // (1024 * 1024)} MB")
            files.append({"path": rel, "url": item.get("download_url"), "size": size})
    if not any(f["path"] == SKILL_FILE for f in files):
        raise SkillError("这个位置没有 SKILL.md —— 请用技能所在文件夹的链接（例如 …/tree/main/skills/xxx）")
    out = []
    for f in files:
        if not f["url"]:
            continue
        content, _ = await _get(client, f["url"], max(1, f["size"]) + 1024)
        out.append({"path": f["path"], "content": content,
                    "executable": f["path"].startswith("scripts/") and f["path"].endswith((".py", ".sh"))})
    return out


async def fetch_skill(url: str) -> Tuple[List[Dict[str, Any]], Dict[str, str]]:
    """(files, source_info) of the skill at `url`. Raises SkillError (Chinese)."""
    url = (url or "").strip()
    if not re.match(r"https?://", url):
        raise SkillError("请输入以 http:// 或 https:// 开头的链接")
    m = _GITHUB_RE.match(url)
    async with _client() as client:
        if m:
            owner, repo, kind, ref, path = m.groups()
            path = (path or "").strip("/")
            if kind == "blob" and path.endswith(SKILL_FILE):
                path = posixpath.dirname(path)
            files = await _github(client, owner, repo, ref, path)
            return files, {"type": "url", "url": url}
        body, ctype = await _get(client, url, config.skill_upload_max_bytes)
        return _from_single(body, ctype), {"type": "url", "url": url}


def host_of(url: str) -> str:
    return urlparse(url).hostname or ""
