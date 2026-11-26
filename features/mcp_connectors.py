"""
MCP connectors (连接器) — remote MCP servers a user connects, used by the
agent through the `dra-mcp` sandbox CLI (cli_tools/dra_mcp.py).

One row per server in `mcp_servers` (per user): a name, an HTTPS URL
(Streamable HTTP transport), a description, and optionally ONE credential —
a header the e2b egress proxy adds to every HTTPS request to the server's
host, exactly like a skill credential (skills.network_rules). The value is
Fernet-encrypted at rest, never returned by the API, and never enters the
sandbox: inside, `dra-mcp` sends plain requests and the proxy fills in the
header outside.

Per turn (`mcp_context`, same owner rule as memory / skills: no owner → none):
  - the enabled servers are listed in the system prompt (name, description,
    a few tool names) — the agent reads more with `dra-mcp tools/schema`;
  - their name / URL / description go into the sandbox as
    /tmp/dra_mcp/servers.json (outside /home/user, so never snapshotted);
  - their credentials become egress-proxy rules and are registered with the
    redactor for the turn;
  - a connector the turn cannot use is named in the prompt with the reason
    (`McpContext.unavailable`), so the agent can tell the user instead of
    acting as if it did not exist.

A scheduled run gets only the connectors its task selected (`only`): the
others have no proxy rule, so nothing in that sandbox can use their credential.

The host speaks MCP itself only for the management page's 测试连接
(`test_server`), through the same client class as the CLI, with the SSRF
guard on every request and redirect hop. When the backend's own network
cannot reach the server (GitHub from mainland China), the test is re-run
from a short-lived sandbox (`_probe_in_sandbox`).

OAuth (mcp_oauth.py): a server that answers 401 with OAuth metadata (and
has no header credential) is marked `needs_login`; the user signs in from
the page (`oauth_start` → provider → `oauth_callback`), the tokens are
stored encrypted, and the access token rides the same proxy rule as a
header credential. A turn starts with a fresh token (`ensure_fresh`) and
`keep_fresh` refreshes it shortly before expiry for as long as the turn runs.
"""

import asyncio
import importlib.util
import json
import os
import re
import secrets as _secrets
import shlex
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

from core import db, user_events
from core.config import config, logger, redact_secrets, register_runtime_secret
from core.data_layout import CHECKOUT
from features import mcp_oauth, skills as skills_mod

_CLI_PATH = os.path.join(CHECKOUT, "cli_tools", "dra_mcp.py")
_spec = importlib.util.spec_from_file_location("dra_mcp_cli", _CLI_PATH)
CLI = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(CLI)

SANDBOX_CONFIG_PATH = CLI.CONFIG_PATH
NAME_MAX_CHARS = 32
URL_MAX_CHARS = 500
DESCRIPTION_MAX_CHARS = 500
_NAME_RE = re.compile(r"[a-z0-9]+(?:[-_][a-z0-9]+)*")


class McpError(Exception):
    """A user-facing refusal (Chinese — only the management UI shows these)."""


# ── validation ──────────────────────────────────────────────────────────

def check_name(name: Any) -> str:
    if not isinstance(name, str) or not name.strip():
        raise McpError("名称不能为空")
    name = name.strip()
    if len(name) > NAME_MAX_CHARS or not _NAME_RE.fullmatch(name):
        raise McpError(f"名称只能用小写英文字母、数字、- 和 _（如 github、deep-wiki），最长 {NAME_MAX_CHARS} 个字符")
    return name


def check_url(url: Any) -> str:
    """An HTTPS URL with a real host name (the proxy matches credentials by
    host), no user:password@, not one of the hosts whose credentials WE
    inject (Tavily / the model API)."""
    if not isinstance(url, str) or not url.strip():
        raise McpError("请填写服务地址")
    url = url.strip()
    if len(url) > URL_MAX_CHARS or any(c.isspace() for c in url):
        raise McpError("服务地址无效")
    parts = urlsplit(url)
    if parts.scheme != "https":
        raise McpError("服务地址必须以 https:// 开头")
    host = (parts.hostname or "").lower()
    if not host or not skills_mod._HOST_RE.fullmatch(host):
        raise McpError("服务地址里的域名无效（不支持 IP 地址）")
    if parts.username or parts.password:
        raise McpError("服务地址里不能带用户名密码 —— 凭据请填在下面的「凭据」里")
    if parts.fragment:
        raise McpError("服务地址不能带 # 片段")
    if host in skills_mod.reserved_hosts():
        raise McpError(f"{host} 的凭据由系统管理，不能作为连接器")
    try:
        parts.port  # raises on a malformed port
    except ValueError:
        raise McpError("服务地址里的端口无效")
    return url


def check_description(text: Any) -> str:
    if text is None:
        return ""
    if not isinstance(text, str):
        raise McpError("描述必须是文本")
    text = " ".join(text.split())
    if len(text) > DESCRIPTION_MAX_CHARS:
        raise McpError(f"描述最长 {DESCRIPTION_MAX_CHARS} 个字符")
    return text


def check_disabled_tools(names: Any) -> List[str]:
    """Tool names the user switched off — any names (a tool may disappear
    and come back), deduplicated, sorted, capped."""
    if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
        raise McpError("工具列表格式无效")
    out = sorted({n.strip() for n in names if n.strip()})
    if len(out) > 500 or any(len(n) > 128 for n in out):
        raise McpError("工具列表过长")
    return out


def check_auth(url: str, header: Any, fmt: Any) -> Dict[str, str]:
    """The credential's header name + value format, validated like a skill
    credential (no Host / Cookie-type headers, exactly one {value}). The
    egress proxy injects by host on HTTPS, so the URL must use port 443."""
    port = urlsplit(url).port
    if port not in (None, 443):
        raise McpError("带凭据的连接器只能用默认 HTTPS 端口（443）—— 网络代理只在这个端口上添加凭据")
    try:
        spec = skills_mod.check_secret_spec("MCP", urlsplit(url).hostname, header, fmt)
    except skills_mod.SkillError as e:
        raise McpError(str(e))
    return {"header": spec["header"], "format": spec["format"]}


def host_of(url: str) -> str:
    return (urlsplit(url).hostname or "").lower()


# ── API shape ───────────────────────────────────────────────────────────

def public_row(row: Dict[str, Any]) -> Dict[str, Any]:
    """What the management API returns — never the credential value."""
    return {
        "id": row["id"],
        "name": row["name"],
        "url": row["url"],
        "host": host_of(row["url"]),
        "description": row["description"],
        "enabled": row["enabled"],
        "auth": ({"header": row["auth_header"], "format": row["auth_format"],
                  "readable": skills_mod.decrypt_secret(row["auth_value_enc"]) is not None}
                 if row.get("auth_value_enc") is not None else None),
        "oauth": _oauth_public(row),
        "tools": row.get("tools") or [],
        "disabled_tools": row.get("disabled_tools") or [],
        "server_info": row.get("server_info"),
        "checked_at": row.get("checked_at"),
        "check_error": row.get("check_error"),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _oauth_public(row: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    o = row.get("oauth")
    if not o:
        return None
    return {"status": o.get("status"), "issuer": host_of(o.get("issuer") or ""),
            "scopes": o.get("scopes") or "", "expires_at": o.get("expires_at")}


# ── OAuth state on a row ────────────────────────────────────────────────

def _bundle(row: Dict[str, Any]) -> Dict[str, Any]:
    """The decrypted secret half of a row's OAuth ({client_secret,
    access_token, refresh_token}); {} when none or unreadable."""
    blob = row.get("oauth_secret_enc")
    if blob is None:
        return {}
    text = skills_mod.decrypt_secret(blob)
    try:
        return json.loads(text) if text else {}
    except ValueError:
        return {}


def _seal(bundle: Dict[str, Any]) -> bytes:
    return skills_mod.encrypt_secret(json.dumps(bundle))


def _oauth_on(row: Dict[str, Any]) -> bool:
    """OAuth applies only while no header credential is set (that wins)."""
    return bool(row.get("oauth")) and row.get("auth_value_enc") is None


def _notify(user_id: Optional[str]) -> None:
    user_events.publish(user_id, "mcp")


_refresh_locks: Dict[str, asyncio.Lock] = {}


async def _mark_needs_login(row: Dict[str, Any], message: str) -> Dict[str, Any]:
    oauth = dict(row.get("oauth") or {}, status="needs_login", expires_at=None)
    bundle = _bundle(row)
    bundle.pop("access_token", None)
    bundle.pop("refresh_token", None)
    out = await db.update_mcp_server(row["id"], oauth=oauth, oauth_secret_enc=_seal(bundle),
                                     check_error=message, checked_at=db._now())
    _notify(row["user_id"])
    return out


async def ensure_fresh(server_id: str, min_valid: float) -> Optional[Tuple[str, Optional[float]]]:
    """(access token, expires_at) valid for at least `min_valid` seconds,
    refreshing when needed — or None when the connector is not signed in
    (a dead refresh token marks it `needs_login`). One refresh at a time per
    connector: refresh tokens often rotate, and a second concurrent refresh
    with the old one would be refused."""
    lock = _refresh_locks.setdefault(server_id, asyncio.Lock())
    async with lock:
        row = await db.get_mcp_server(server_id)
        if not row or not _oauth_on(row) or row["oauth"].get("status") != "authorized":
            return None
        oauth, bundle = row["oauth"], _bundle(row)
        access, expires_at = bundle.get("access_token"), oauth.get("expires_at")
        if not access:
            return None
        if expires_at is None or expires_at - time.time() > min_valid:
            return access, expires_at
        if not bundle.get("refresh_token"):
            if expires_at > time.time():
                return access, expires_at
            await _mark_needs_login(row, "登录已过期，请重新登录授权")
            return None
        client = dict(oauth.get("client") or {}, client_secret=bundle.get("client_secret"))
        try:
            tokens = await asyncio.to_thread(mcp_oauth.refresh, oauth, client, bundle["refresh_token"],
                                             _oauth_guard, config.mcp_test_timeout)
        except mcp_oauth.OAuthError as e:
            if e.invalid_grant:
                await _mark_needs_login(row, "登录已过期或被撤销，请重新登录授权")
                return None
            logger.warning(f"MCP token refresh for {row['name']} failed: {e}")
            return (access, expires_at) if expires_at > time.time() else None
        bundle.update(access_token=tokens["access_token"], refresh_token=tokens["refresh_token"])
        await db.update_mcp_server(server_id, oauth=dict(oauth, expires_at=tokens["expires_at"]),
                                   oauth_secret_enc=_seal(bundle))
        logger.info(f"🔑 MCP token refreshed for {row['name']}")
        return tokens["access_token"], tokens["expires_at"]


def callback_url(base: str) -> str:
    return f"{base.rstrip('/')}/api/mcp-oauth/callback"


async def oauth_start(row: Dict[str, Any], base_url: str) -> str:
    """The provider's authorization URL for this connector (registers a
    client first when needed). Raises mcp_oauth.OAuthError."""
    oauth = row.get("oauth")
    if not oauth or row.get("auth_value_enc") is not None:
        raise mcp_oauth.OAuthError("这个连接器不需要 OAuth 登录")
    redirect = callback_url(base_url)
    client = oauth.get("client")
    bundle = _bundle(row)
    if not client or client.get("redirect_uri") != redirect:
        reg = await asyncio.to_thread(mcp_oauth.register_client, oauth, redirect,
                                      _oauth_guard, config.mcp_test_timeout)
        bundle["client_secret"] = reg.pop("client_secret")
        client = reg
        oauth = dict(oauth, client=client)
        row = await db.update_mcp_server(row["id"], oauth=oauth, oauth_secret_enc=_seal(bundle))
    verifier, challenge = mcp_oauth.pkce_pair()
    state = _secrets.token_urlsafe(32)
    await db.put_mcp_oauth_state(state, row["id"], row["user_id"], skills_mod.encrypt_secret(verifier))
    return mcp_oauth.authorize_url(oauth, client, state, challenge)


async def oauth_callback(state: str, code: str) -> Dict[str, Any]:
    """Finish a sign-in: exchange the code, store the tokens, list the
    tools. Returns the updated row. Raises mcp_oauth.OAuthError."""
    pending = await db.take_mcp_oauth_state(state, config.mcp_oauth_state_ttl_seconds)
    if not pending:
        raise mcp_oauth.OAuthError("登录请求已过期或无效，请回到连接器页重新点「登录授权」")
    row = await db.get_mcp_server(pending["server_id"])
    if not row or row["user_id"] != pending["user_id"] or not row.get("oauth"):
        raise mcp_oauth.OAuthError("连接器不存在或已更改")
    oauth, bundle = row["oauth"], _bundle(row)
    client = dict(oauth.get("client") or {}, client_secret=bundle.get("client_secret"))
    verifier = skills_mod.decrypt_secret(pending["verifier_enc"]) or ""
    tokens = await asyncio.to_thread(mcp_oauth.exchange_code, oauth, client, code, verifier,
                                     _oauth_guard, config.mcp_test_timeout)
    bundle.update(access_token=tokens["access_token"], refresh_token=tokens["refresh_token"])
    row = await db.update_mcp_server(
        row["id"], oauth=dict(oauth, status="authorized", expires_at=tokens["expires_at"]),
        oauth_secret_enc=_seal(bundle), check_error=None)
    row = await test_server(row)
    _notify(row["user_id"])
    return row


async def oauth_logout(row: Dict[str, Any]) -> Dict[str, Any]:
    """Forget the tokens (the client registration stays for the next sign-in)."""
    return await _mark_needs_login(row, None)


def _oauth_guard(url: str) -> None:
    try:
        _guard(url)
    except CLI.McpError as e:
        raise mcp_oauth.OAuthError(f"拒绝访问该地址：{e}")


# ── turn start ──────────────────────────────────────────────────────────

@dataclass
class McpContext:
    """One turn's connectors. `secrets`: [{server, host, header, value}],
    decrypted — they leave the host only as egress-proxy rules.
    `unavailable`: [{name, reason}] (UNAVAILABLE_* below), for the prompt."""
    servers: List[Dict[str, Any]] = field(default_factory=list)
    secrets: List[Dict[str, str]] = field(default_factory=list)
    unavailable: List[Dict[str, str]] = field(default_factory=list)
    # Read-only turns (`mcp_context(read_only=True)`, javis.md §P3.25): the
    # credentialed connectors, reached only through the host's MCP relay —
    # [{name, url, secret, allowed}]. Their credential is in no proxy rule,
    # so nothing in the sandbox can use it; the relay forwards only `allowed`
    # tools/call (mcp_relay.register).
    relay: List[Dict[str, Any]] = field(default_factory=list)


UNAVAILABLE_NEEDS_LOGIN = "needs_login"      # the user has to sign in
UNAVAILABLE_TEMPORARY = "temporary"          # the token could not be refreshed just now
UNAVAILABLE_CLASH = "credential_clash"       # same host + header, a different credential
UNAVAILABLE_NOT_SELECTED = "not_selected"    # a scheduled task that did not select it
UNAVAILABLE_READ_ONLY = "read_only"          # a read-only turn, and the server marks no tool read-only
UNAVAILABLE_RELAY = "relay_unreachable"      # a read-only turn on e2b without a public URL: no relay


async def _no_token_reason(server_id: str) -> str:
    """Why `ensure_fresh` gave nothing: signed out, or a refresh that failed
    for now (the stored status still says authorized)."""
    row = await db.get_mcp_server(server_id)
    authorized = bool(row) and _oauth_on(row) and row["oauth"].get("status") == "authorized"
    return UNAVAILABLE_TEMPORARY if authorized else UNAVAILABLE_NEEDS_LOGIN


def _description(row: Dict[str, Any]) -> str:
    if row.get("description"):
        return row["description"]
    info = row.get("server_info") or {}
    return CLI.first_line(info.get("instructions") or info.get("title") or "", 200)


async def mcp_context(conv: Optional[dict], only: Optional[List[str]] = None,
                      read_only: bool = False) -> Optional[McpContext]:
    """The turn's connectors, or None (kill switch, no owner, nothing to say).
    `only`: connector ids a scheduled task selected; None = every enabled one.
    `read_only`: an unattended Javis turn — a connector that carries the
    owner's credential offers only the tools its server marks read-only
    (`readOnlyHint`; unmarked counts as not read-only), and it is reached
    only through the host's MCP relay, which forwards no other `tools/call`:
    its credential goes into no proxy rule (javis.md §P3.25). A
    credential-less connector cannot act as the owner, so it keeps all its
    tools and is called directly.
    Never raises — a connector problem must not stop a turn."""
    if not config.mcp_enabled or not conv or not conv.get("user_id"):
        return None
    try:
        rows = await db.list_mcp_servers(conv["user_id"], enabled_only=True)
    except Exception as e:
        logger.warning(f"MCP context failed for {conv.get('id')}: {e}")
        return None
    mctx = McpContext()
    # The proxy injects per host + header, so a second credential there would
    # silently act as the first one's account. Rows come sorted by name: the
    # first keeps the pair, a different value is left out of the turn. The
    # same value on two URLs of one service is fine.
    injected: Dict[Tuple[str, str], str] = {}
    for row in rows:
        disabled = row.get("disabled_tools") or []
        all_tools = [t.get("name") for t in row.get("tools") or [] if isinstance(t, dict) and t.get("name")]
        tools = [n for n in all_tools if n not in disabled]
        if all_tools and not tools:
            continue  # every known tool switched off — nothing to offer
        if only is not None and row["id"] not in only:
            mctx.unavailable.append({"name": row["name"], "reason": UNAVAILABLE_NOT_SELECTED})
            continue
        secret: Optional[Dict[str, Any]] = None
        if _oauth_on(row):
            # A connector that needs sign-in is useless until the user signs in.
            try:
                fresh = await ensure_fresh(row["id"], config.mcp_oauth_min_valid_seconds)
            except Exception as e:
                logger.warning(f"MCP token check for {row['name']} failed: {e}")
                fresh = None
            if not fresh:
                mctx.unavailable.append({"name": row["name"], "reason": await _no_token_reason(row["id"])})
                continue
            secret = {"server": row["name"], "server_id": row["id"], "oauth": True,
                      "host": host_of(row["url"]), "header": "Authorization",
                      "value": f"Bearer {fresh[0]}", "expires_at": fresh[1]}
        elif row.get("auth_value_enc") is not None:
            value = skills_mod.decrypt_secret(row["auth_value_enc"])
            if value is None:
                logger.warning(f"MCP credential of {row['name']} cannot be decrypted — skipped")
            else:
                secret = {"server": row["name"], "host": host_of(row["url"]),
                          "header": row["auth_header"],
                          "value": row["auth_format"].replace("{value}", value)}
        blocked: List[str] = []
        if secret and read_only:
            flags = {t.get("name"): t.get("read_only") for t in row.get("tools") or [] if isinstance(t, dict)}
            allowed = [n for n in tools if flags.get(n) is True]
            blocked = [n for n in tools if flags.get(n) is not True]
            if not allowed:
                mctx.unavailable.append({"name": row["name"], "reason": UNAVAILABLE_READ_ONLY})
                continue
            tools = allowed
            from features import mcp_relay
            if not mcp_relay.base_url():
                mctx.unavailable.append({"name": row["name"], "reason": UNAVAILABLE_RELAY})
                continue
            mctx.relay.append({"name": row["name"], "url": row["url"], "secret": secret, "allowed": allowed})
            mctx.servers.append({"name": row["name"], "url": row["url"], "disabled_tools": disabled + blocked,
                                 "read_only_blocked": blocked, "relay": True,
                                 "description": _description(row), "tools": tools})
            continue
        if secret:
            pair = (secret["host"], secret["header"].lower())
            if injected.setdefault(pair, secret["value"]) != secret["value"]:
                logger.warning(f"MCP credential clash on {secret['host']} — {row['name']} left out of the turn")
                mctx.unavailable.append({"name": row["name"], "reason": UNAVAILABLE_CLASH})
                continue
            mctx.secrets.append(secret)
        mctx.servers.append({"name": row["name"], "url": row["url"], "disabled_tools": disabled + blocked,
                             "read_only_blocked": blocked,
                             "description": _description(row), "tools": tools})
    return mctx if mctx.servers or mctx.unavailable else None


def _all_secrets(mctx: Optional[McpContext]) -> List[Dict[str, Any]]:
    """The turn's credentials: proxy-injected ones and relayed ones."""
    if not mctx:
        return []
    return list(mctx.secrets) + [r["secret"] for r in mctx.relay]


def needs_refresh(mctx: Optional[McpContext]) -> bool:
    return any(x.get("oauth") and x.get("expires_at") for x in _all_secrets(mctx))


async def keep_fresh(mctx: Optional[McpContext], apply, on_relayed=None) -> None:
    """For the whole turn: refresh each OAuth token shortly before it
    expires and hand the new header to `apply(host, header, value, old)` (the
    sandbox context swaps its proxy rule). Returns when nothing can expire;
    the caller cancels it when the turn ends."""
    ahead = config.mcp_oauth_refresh_ahead_seconds
    while True:
        due = [x for x in _all_secrets(mctx) if x.get("oauth") and x.get("expires_at")]
        if not due:
            return
        wake = min(x["expires_at"] for x in due) - ahead
        await asyncio.sleep(max(30.0, wake - time.time()))
        for x in due:
            if x["expires_at"] - time.time() > ahead + 5:
                continue
            try:
                fresh = await ensure_fresh(x["server_id"], ahead + 60)
            except Exception as e:
                logger.warning(f"MCP token keeper for {x['server']} failed: {e}")
                fresh = None
            if not fresh or fresh[0] == x["value"][len("Bearer "):]:
                x["expires_at"] = None  # signed out, or nothing newer — stop watching it
                continue
            old = x["value"]
            x["value"], x["expires_at"] = f"Bearer {fresh[0]}", fresh[1]
            # A relayed connector's dict is the relay's own: updated in place
            # is enough. Only proxy rules need swapping — but the new value
            # must reach the redactor either way (`on_relayed`).
            if any(x is y for y in mctx.secrets):
                await apply(x["host"], x["header"], x["value"], old)
            elif on_relayed is not None:
                on_relayed(x["value"])


def network_rules(mctx: Optional[McpContext]) -> Dict[str, List[Dict[str, Any]]]:
    """Egress-proxy rules for the turn's connector credentials: one header
    transform per (host, header) — `mcp_context` already left out a connector
    whose credential differs; our own hosts are never touched."""
    if not mctx or not mctx.secrets:
        return {}
    reserved = skills_mod.reserved_hosts()
    headers: Dict[str, Dict[str, str]] = {}
    for x in mctx.secrets:
        if x["host"] in reserved:
            continue
        h = headers.setdefault(x["host"], {})
        h.setdefault(x["header"], x["value"])
    return {host: [{"transform": {"headers": h}}] for host, h in headers.items()}


def merge_rules(first: Dict[str, List[Dict[str, Any]]],
                second: Dict[str, List[Dict[str, Any]]]) -> Dict[str, List[Dict[str, Any]]]:
    """Union of two rule sets; on the same host + header, `first` wins."""
    out = {host: [{"transform": {"headers": dict(r[0]["transform"]["headers"])}}]
           for host, r in first.items()}
    for host, rules in second.items():
        if host not in out:
            out[host] = [{"transform": {"headers": dict(rules[0]["transform"]["headers"])}}]
            continue
        h = out[host][0]["transform"]["headers"]
        for name, value in rules[0]["transform"]["headers"].items():
            if name in h:
                logger.warning(f"Credential clash on {host} {name} (skill vs MCP) — keeping the skill's")
                continue
            h[name] = value
    return out


def secret_values(mctx: Optional[McpContext]) -> List[str]:
    """The raw credential values of the turn — registered with the redactor
    (relayed ones too: a server that echoes headers would hand them back)."""
    return [x["value"] for x in _all_secrets(mctx)]


def prompt_info(mctx: Optional[McpContext]) -> Optional[Dict[str, Any]]:
    """What prompts._mcp_section renders, sorted by name (prompt cache)."""
    if not mctx or not (mctx.servers or mctx.unavailable):
        return None
    auth_hosts = {x["host"] for x in _all_secrets(mctx)}
    servers = sorted(mctx.servers, key=lambda s: s["name"])
    shown = servers[:config.mcp_prompt_max_listed]
    cap = config.mcp_prompt_description_max_chars
    return {
        "servers": [{
            "name": s["name"],
            "description": s["description"] if len(s["description"]) <= cap else s["description"][:cap] + "…",
            "tool_count": len(s["tools"]),
            # Server-chosen text: on one line, like a skill's description.
            "tools": [" ".join(n.split()) for n in s["tools"][:config.mcp_prompt_tool_names_max]],
            "auth": host_of(s["url"]) in auth_hosts,
        } for s in shown],
        "more": len(servers) - len(shown),
        "unavailable": sorted(mctx.unavailable, key=lambda u: u["name"])[:config.mcp_prompt_max_listed],
    }


def sandbox_config(mctx: McpContext, relay_token: Optional[str] = None) -> bytes:
    """/tmp/dra_mcp/servers.json for the CLI (main agent and sub-agents).
    No credential — the proxy adds it outside the sandbox. A relayed
    connector (read-only turn, §P3.25) names the relay URL and the turn's
    relay token instead: the CLI talks to the relay, never to the server."""
    from features import mcp_relay
    base = mcp_relay.base_url() if relay_token else None

    def entry(s):
        out = {"name": s["name"], "url": s["url"], "description": s["description"],
               "tool_count": len(s["tools"]), "disabled_tools": s.get("disabled_tools") or [],
               "read_only_blocked": s.get("read_only_blocked") or []}
        if s.get("relay") and base:
            out["relay"] = mcp_relay.relay_url(base, s["name"])
            out["relay_token"] = relay_token
        return out
    return json.dumps({"servers": [entry(s) for s in sorted(mctx.servers, key=lambda s: s["name"])]},
                      ensure_ascii=False, indent=1).encode("utf-8")


# ── 测试连接 (host-side) ─────────────────────────────────────────────────

def _guard(url: str) -> None:
    """The SSRF guard, for every request and redirect hop of a host-side
    MCP session (a connector URL is user-supplied)."""
    from fastapi import HTTPException

    from routers.files import _assert_fetchable
    if urlsplit(url).scheme != "https":
        raise CLI.McpError("redirected to a non-HTTPS URL")
    try:
        _assert_fetchable(url)
    except HTTPException as e:
        raise CLI.McpError(f"refused: {e.detail}")


def _probe_blocking(url: str, headers: Dict[str, str]) -> Dict[str, Any]:
    client = CLI.McpClient(url, headers=headers, timeout=config.mcp_test_timeout, check_url=_guard)
    with client:
        tools = client.list_tools()
    return _probe_shape({"tools": tools, "server_info": client.server_info,
                         "protocol": client.protocol, "instructions": client.instructions})


async def test_server(row: Dict[str, Any]) -> Dict[str, Any]:
    """Connect as the sandbox would (with the credential the proxy would
    add), list the tools, and record the outcome on the row. Returns the
    updated row. Never raises for a server-side failure — it is stored as
    `check_error`.

    - 401 with OAuth metadata and no header credential → `needs_login`.
    - The backend cannot reach the server at all → re-test from a sandbox
      (header credentials only: OAuth needs the backend to reach it)."""
    headers: Dict[str, str] = {}
    secret = None
    if row.get("auth_value_enc") is not None:
        value = skills_mod.decrypt_secret(row["auth_value_enc"])
        if value is None:
            return await db.update_mcp_server(
                row["id"], checked_at=db._now(),
                check_error="凭据无法解密（服务器密钥变过）—— 请重新填写凭据")
        secret = row["auth_format"].replace("{value}", value)
        headers[row["auth_header"]] = secret
    elif _oauth_on(row) and row["oauth"].get("status") == "authorized":
        fresh = await ensure_fresh(row["id"], 60)
        if not fresh:
            return await db.get_mcp_server(row["id"])
        secret = f"Bearer {fresh[0]}"
        headers["Authorization"] = secret

    def scrub(msg: str) -> str:
        return redact_secrets(msg.replace(secret, "***") if secret else msg)[:500]

    via = "backend"
    try:
        probe = await asyncio.to_thread(_probe_blocking, row["url"], headers)
    except CLI.McpError as e:
        if e.status == 401 and row.get("auth_value_enc") is None:
            if _oauth_on(row) and row["oauth"].get("status") == "authorized":
                return await _mark_needs_login(row, "登录已失效（服务拒绝了令牌），请重新登录授权")
            return await _needs_oauth(row, e.www_authenticate)
        if e.kind == "network" and config.mcp_test_sandbox_fallback and not _oauth_on(row):
            sbx = await _probe_in_sandbox(row, headers)
            if sbx.get("ok"):
                probe, via = _probe_shape(sbx), "sandbox"
            elif sbx.get("status") == 401 and row.get("auth_value_enc") is None:
                return await db.update_mcp_server(
                    row["id"], checked_at=db._now(),
                    check_error="这个服务需要登录，但后端网络连不上它，无法完成 OAuth 授权 —— 请改用请求头凭据（个人 token）")
            else:
                return await db.update_mcp_server(
                    row["id"], checked_at=db._now(),
                    check_error=scrub(f"后端连不上（{e}）；沙箱中测试也失败：{sbx.get('error') or '未知错误'}"))
        else:
            return await db.update_mcp_server(row["id"], checked_at=db._now(), check_error=scrub(str(e)))
    except Exception as e:  # a bug or an unexpected reply — keep the page usable
        logger.warning(f"MCP test of {row['name']} failed unexpectedly: {e!r}")
        return await db.update_mcp_server(row["id"], checked_at=db._now(),
                                          check_error=f"连接失败：{type(e).__name__}")
    return await db.update_mcp_server(row["id"], tools=probe["tools"],
                                      server_info=dict(probe["server_info"], checked_via=via),
                                      checked_at=db._now(), check_error=None)


def _hint(tool: Dict[str, Any], key: str) -> Optional[bool]:
    ann = tool.get("annotations") if isinstance(tool.get("annotations"), dict) else {}
    return ann.get(key) if isinstance(ann.get(key), bool) else None


def _probe_shape(raw: Dict[str, Any]) -> Dict[str, Any]:
    """The stored shape of a probe ({tools, server_info}) from a client run."""
    info = raw.get("server_info") if isinstance(raw.get("server_info"), dict) else {}
    tools = [t for t in raw.get("tools") or [] if isinstance(t, dict) and t.get("name")]
    return {
        "tools": [{"name": str(t["name"])[:128],
                   "description": CLI.first_line(t.get("description") or "", 300),
                   # the server's own hints (MCP annotations); None = not stated
                   "read_only": _hint(t, "readOnlyHint"),
                   "destructive": _hint(t, "destructiveHint")}
                  for t in tools][:500],
        "server_info": {"name": str(info.get("name") or "")[:120],
                        "title": str(info.get("title") or "")[:120],
                        "version": str(info.get("version") or "")[:40],
                        "protocol": raw.get("protocol"),
                        "instructions": str(raw.get("instructions") or "")[:1000]},
    }


async def _needs_oauth(row: Dict[str, Any], www_authenticate: Optional[str]) -> Dict[str, Any]:
    """A 401 without a header credential: find the server's OAuth setup.
    A client registered earlier for the same authorization server is kept."""
    try:
        meta = await asyncio.to_thread(mcp_oauth.discover, row["url"], www_authenticate,
                                       _oauth_guard, config.mcp_test_timeout)
    except mcp_oauth.OAuthError as e:
        return await db.update_mcp_server(row["id"], oauth=None, checked_at=db._now(), check_error=str(e))
    old = row.get("oauth") or {}
    if old.get("client") and old.get("token_endpoint") == meta["token_endpoint"]:
        meta["client"] = old["client"]
    meta.update(status="needs_login", expires_at=None)
    return await db.update_mcp_server(row["id"], oauth=meta, checked_at=db._now(), check_error=None)


async def _probe_in_sandbox(row: Dict[str, Any], headers: Dict[str, str]) -> Dict[str, Any]:
    """`dra-mcp probe` from a short-lived code sandbox — what the agent's
    sandbox would see. The credential rides the proxy rule, as in a turn."""
    from sandbox.sandbox_manager import SharedSandboxContext, execute_bash_async
    try:
        async with SharedSandboxContext() as ctx:
            if headers:
                ctx.extra_network_rules = {host_of(row["url"]): [{"transform": {"headers": dict(headers)}}]}
                ctx.runtime_secrets = list(headers.values())
                for v in ctx.runtime_secrets:
                    register_runtime_secret(v)
            await ctx.install_cli_tools()
            conf = json.dumps({"servers": [{"name": row["name"], "url": row["url"], "description": ""}]})
            if not await ctx.install_mcp_config(conf.encode()):
                return {"ok": False, "error": "沙箱准备失败"}
            t = config.mcp_test_timeout
            r = await execute_bash_async(ctx.sbx, f"dra-mcp probe {shlex.quote(row['name'])} --timeout {t}",
                                         timeout=config.mcp_test_sandbox_timeout, envs=ctx.sandbox_envs)
    except Exception as e:
        logger.warning(f"MCP sandbox probe of {row['name']} failed: {e!r}")
        return {"ok": False, "error": f"沙箱测试未能运行（{type(e).__name__}）"}
    lines = [ln for ln in (r.get("stdout") or "").splitlines() if ln.strip().startswith("{")]
    try:
        return json.loads(lines[-1])
    except (IndexError, ValueError):
        return {"ok": False, "error": (r.get("stderr") or "沙箱中没有输出")[:300]}
