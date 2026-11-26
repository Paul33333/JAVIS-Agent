"""
MCP connectors (连接器) management API — the user's side of mcp_connectors.py.

A connector belongs to a user account (JWT only — the API key has none, 403).
Another user's connector is a 404. The credential value is write-only: it is
accepted on create / update, stored encrypted, and never returned.

    GET    /mcp-servers                 list
    GET    /mcp-servers/catalog         常用连接器 (mcp_catalog) + which are already added
    POST   /mcp-servers/catalog/{id}    add one (OAuth / no-auth entries; token ones use the form)
    POST   /mcp-servers                 create (then tested once)
    PATCH  /mcp-servers/{id}            update (name, url, description, enabled, auth)
    DELETE /mcp-servers/{id}
    POST   /mcp-servers/{id}/test       测试连接: initialize + tools/list, stored on the row
    POST   /mcp-servers/{id}/oauth/start   → {authorize_url} (the page opens it in a popup)
    DELETE /mcp-servers/{id}/oauth         sign out (forget the tokens)
    GET    /mcp-oauth/callback             the provider redirects the popup here (no JWT:
                                           the one-time `state` identifies user + connector)
"""

import html
import json
import re
from typing import Any, Dict, List, Optional

import aiosqlite
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

from core import db
from core.auth import get_api_or_jwt_user
from core.config import config
from features import mcp_catalog, mcp_connectors as mcp, mcp_oauth, skills as skills_mod
from routers.common import _notify

router = APIRouter()

VALUE_MAX_CHARS = 4000


class AuthIn(BaseModel):
    header: Optional[str] = None      # default Authorization
    format: Optional[str] = None      # default "Bearer {value}" for Authorization, else "{value}"
    value: Optional[str] = None       # omitted on update = keep the stored value


class ServerCreate(BaseModel):
    name: str
    url: str
    description: Optional[str] = ""
    auth: Optional[AuthIn] = None


class OAuthStart(BaseModel):
    # The page's own origin — used for the callback URL only when
    # DRA_PUBLIC_BASE_URL is not configured (local development).
    origin: Optional[str] = None


class ServerUpdate(BaseModel):
    name: Optional[str] = None
    url: Optional[str] = None
    description: Optional[str] = None
    enabled: Optional[bool] = None
    auth: Optional[AuthIn] = None
    clear_auth: bool = False
    disabled_tools: Optional[List[str]] = None


def _jwt_user(current: tuple) -> str:
    user_id, _username = current
    if user_id == "api":
        raise HTTPException(status_code=403, detail="连接器属于用户账号，API key 不能管理")
    return user_id


async def _owned(server_id: str, user_id: str) -> Dict[str, Any]:
    row = await db.get_mcp_server(server_id)
    if not row or row["user_id"] != user_id:
        raise HTTPException(status_code=404, detail="连接器不存在")
    return row


def _bad(e: mcp.McpError):
    raise HTTPException(status_code=400, detail=str(e))


def _auth_fields(url: str, auth: AuthIn, existing: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """auth_header / auth_format / auth_value_enc for a create or update.
    A missing value keeps the stored one (the UI never has it)."""
    spec = mcp.check_auth(url, auth.header, auth.format)
    value = auth.value
    if value is not None:
        value = value.strip()
        if not value:
            raise mcp.McpError("凭据不能为空")
        if len(value) > VALUE_MAX_CHARS or any(c in value for c in "\r\n"):
            raise mcp.McpError("凭据格式无效")
        enc = skills_mod.encrypt_secret(value)
    elif existing and existing.get("auth_value_enc") is not None:
        enc = existing["auth_value_enc"]
    else:
        raise mcp.McpError("请填写凭据")
    return {"auth_header": spec["header"], "auth_format": spec["format"], "auth_value_enc": enc}


@router.get("/mcp-servers")
async def list_servers(current: tuple = Depends(get_api_or_jwt_user)):
    user_id = _jwt_user(current)
    rows = await db.list_mcp_servers(user_id)
    return {"servers": [mcp.public_row(r) for r in rows],
            "max": config.user_mcp_servers_max, "enabled": config.mcp_enabled}


@router.get("/mcp-servers/catalog")
async def get_catalog(current: tuple = Depends(get_api_or_jwt_user)):
    user_id = _jwt_user(current)
    added = {r["url"]: r["id"] for r in await db.list_mcp_servers(user_id)}
    return {"entries": [dict(e, added=added.get(e["url"])) for e in mcp_catalog.CATALOG]}


@router.post("/mcp-servers/catalog/{entry_id}")
async def add_from_catalog(entry_id: str, current: tuple = Depends(get_api_or_jwt_user)):
    """One click: create the connector (name = the entry id, suffixed when
    taken) and test it — an OAuth one comes back `needs_login`, ready for
    登录授权. Token entries go through the form (they need the token)."""
    user_id = _jwt_user(current)
    entry = mcp_catalog.get(entry_id)
    if not entry:
        raise HTTPException(status_code=404, detail="没有这个常用连接器")
    if entry["auth"] == "token":
        raise HTTPException(status_code=400, detail=f"{entry['title']} 需要填写 token，请用添加表单")
    rows = await db.list_mcp_servers(user_id)
    if any(r["url"] == entry["url"] for r in rows):
        raise HTTPException(status_code=409, detail=f"已经添加过 {entry['title']}")
    if len(rows) >= config.user_mcp_servers_max:
        raise HTTPException(status_code=400, detail=f"最多添加 {config.user_mcp_servers_max} 个连接器")
    taken = {r["name"] for r in rows}
    name = entry["id"]
    n = 2
    while name in taken:
        name, n = f"{entry['id']}-{n}", n + 1
    row = await db.create_mcp_server(user_id, name, entry["url"], entry["description"], None, None, None)
    row = await mcp.test_server(row)
    _notify(user_id, "mcp")
    return mcp.public_row(row)


@router.post("/mcp-servers")
async def create_server(body: ServerCreate, current: tuple = Depends(get_api_or_jwt_user)):
    user_id = _jwt_user(current)
    try:
        name = mcp.check_name(body.name)
        url = mcp.check_url(body.url)
        description = mcp.check_description(body.description)
        auth = _auth_fields(url, body.auth, None) if body.auth else {}
    except mcp.McpError as e:
        _bad(e)
    if await db.count_mcp_servers(user_id) >= config.user_mcp_servers_max:
        raise HTTPException(status_code=400, detail=f"最多添加 {config.user_mcp_servers_max} 个连接器")
    try:
        row = await db.create_mcp_server(user_id, name, url, description,
                                         auth.get("auth_header"), auth.get("auth_format"),
                                         auth.get("auth_value_enc"))
    except aiosqlite.IntegrityError:
        raise HTTPException(status_code=409, detail=f"已经有名为 {name} 的连接器")
    row = await mcp.test_server(row)
    _notify(user_id, "mcp")
    return mcp.public_row(row)


@router.patch("/mcp-servers/{server_id}")
async def update_server(server_id: str, body: ServerUpdate,
                        current: tuple = Depends(get_api_or_jwt_user)):
    user_id = _jwt_user(current)
    row = await _owned(server_id, user_id)
    fields: Dict[str, Any] = {}
    try:
        if body.name is not None:
            fields["name"] = mcp.check_name(body.name)
        if body.url is not None:
            fields["url"] = mcp.check_url(body.url)
        if body.description is not None:
            fields["description"] = mcp.check_description(body.description)
        if body.disabled_tools is not None:
            fields["disabled_tools"] = mcp.check_disabled_tools(body.disabled_tools)
        url = fields.get("url", row["url"])
        if body.clear_auth:
            fields.update(auth_header=None, auth_format=None, auth_value_enc=None)
        elif body.auth is not None:
            fields.update(_auth_fields(url, body.auth, row))
        elif "url" in fields and row.get("auth_value_enc") is not None:
            # The stored credential follows the URL — re-check it still fits
            # (same port rule) and does not silently go to a new host.
            if mcp.host_of(url) != mcp.host_of(row["url"]):
                raise mcp.McpError("换了域名：请重新填写凭据（凭据只发给原来的域名）")
            mcp.check_auth(url, row["auth_header"], row["auth_format"])
    except mcp.McpError as e:
        _bad(e)
    if body.enabled is not None:
        fields["enabled"] = body.enabled
    # A sign-in belongs to one server URL, and a header credential replaces
    # it: either change starts OAuth over (the re-test rediscovers it).
    if ("url" in fields and fields["url"] != row["url"]) or fields.get("auth_value_enc") is not None:
        fields.update(oauth=None, oauth_secret_enc=None)
    retest = any(k in fields for k in ("url", "auth_header", "auth_format", "auth_value_enc"))
    try:
        row = await db.update_mcp_server(server_id, **fields)
    except aiosqlite.IntegrityError:
        raise HTTPException(status_code=409, detail=f"已经有名为 {fields.get('name')} 的连接器")
    if retest:
        row = await mcp.test_server(row)
    _notify(user_id, "mcp")
    return mcp.public_row(row)


@router.delete("/mcp-servers/{server_id}")
async def delete_server(server_id: str, current: tuple = Depends(get_api_or_jwt_user)):
    user_id = _jwt_user(current)
    await _owned(server_id, user_id)
    await db.delete_mcp_server(server_id)
    _notify(user_id, "mcp")
    return {"ok": True}


@router.post("/mcp-servers/{server_id}/test")
async def test_server(server_id: str, current: tuple = Depends(get_api_or_jwt_user)):
    user_id = _jwt_user(current)
    row = await _owned(server_id, user_id)
    row = await mcp.test_server(row)
    _notify(user_id, "mcp")
    return mcp.public_row(row)


_ORIGIN_RE = re.compile(r"https?://[A-Za-z0-9.\-\[\]:]+")


def _callback_base(body: OAuthStart) -> str:
    if config.public_base_url:
        return config.public_base_url
    origin = (body.origin or "").rstrip("/")
    if not _ORIGIN_RE.fullmatch(origin):
        raise HTTPException(status_code=400, detail="无法确定回调地址：请设置 DRA_PUBLIC_BASE_URL")
    return origin


@router.post("/mcp-servers/{server_id}/oauth/start")
async def oauth_start(server_id: str, body: OAuthStart, current: tuple = Depends(get_api_or_jwt_user)):
    user_id = _jwt_user(current)
    row = await _owned(server_id, user_id)
    try:
        url = await mcp.oauth_start(row, _callback_base(body))
    except mcp_oauth.OAuthError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"authorize_url": url}


@router.delete("/mcp-servers/{server_id}/oauth")
async def oauth_logout(server_id: str, current: tuple = Depends(get_api_or_jwt_user)):
    user_id = _jwt_user(current)
    row = await _owned(server_id, user_id)
    if not row.get("oauth"):
        raise HTTPException(status_code=400, detail="这个连接器没有 OAuth 登录")
    row = await mcp.oauth_logout(row)
    _notify(user_id, "mcp")
    return mcp.public_row(row)


def _callback_page(ok: bool, message: str) -> HTMLResponse:
    """What the popup shows: tells the opener (same origin only) and closes;
    without an opener (popup blocked → same tab) it links back."""
    payload = json.dumps({"type": "dra-mcp-oauth", "ok": ok})
    title = "授权成功" if ok else "授权失败"
    body = f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{title}</title>
<style>body{{font:14px/1.6 system-ui,sans-serif;max-width:420px;margin:15vh auto;padding:0 20px;color:#44403c}}
h1{{font-size:18px}}a{{color:#4f46e5}}</style></head><body>
<h1>{"✅" if ok else "⚠️"} {title}</h1><p>{html.escape(message)}</p>
<p><a href="/connectors">回到连接器页</a></p>
<script>
try {{ if (window.opener) {{ window.opener.postMessage({payload}, window.location.origin); setTimeout(function(){{ window.close(); }}, {900 if ok else 4000}); }} }} catch (e) {{}}
</script></body></html>"""
    return HTMLResponse(body, status_code=200 if ok else 400,
                        headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})


@router.get("/mcp-oauth/callback")
async def oauth_callback(state: str = "", code: str = "", error: str = "", error_description: str = ""):
    if error:
        if state:
            await db.take_mcp_oauth_state(state, config.mcp_oauth_state_ttl_seconds)  # burn it
        return _callback_page(False, f"授权被拒绝或取消：{error_description or error}"[:300])
    if not state or not code:
        return _callback_page(False, "回调缺少参数")
    try:
        row = await mcp.oauth_callback(state, code)
    except mcp_oauth.OAuthError as e:
        return _callback_page(False, str(e)[:300])
    if row.get("check_error"):
        return _callback_page(True, f"已登录 {row['name']}，但测试连接失败：{row['check_error']}")
    return _callback_page(True, f"已登录 {row['name']}，发现 {len(row.get('tools') or [])} 个工具。这个窗口会自动关闭。")
