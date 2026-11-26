"""
OAuth for MCP connectors — the MCP authorization flow, host side.

What the big hosted MCP servers do (probed 2026-11-03: Notion, Linear,
Sentry, Atlassian, GitHub): an unauthenticated request gets 401 with
`WWW-Authenticate: Bearer resource_metadata="…"` →
  1. protected-resource metadata (RFC 9728) names the authorization server;
  2. its metadata (RFC 8414, or OpenID discovery) gives the endpoints;
  3. dynamic client registration (RFC 7591) gets us a client id — a public
     client (`token_endpoint_auth_method: none`) where the server allows it;
  4. authorization code + PKCE S256, with the RFC 8707 `resource` parameter;
  5. refresh tokens (often rotating — store the new one every time).

Everything here is blocking (urllib) — call it via asyncio.to_thread. Every
request (and every redirect hop of a metadata GET) goes through the SSRF
guard `mcp_connectors._guard`: all of these URLs come from a user-supplied
server. Token requests never follow redirects.

User-facing errors are OAuthError (Chinese, shown on the 连接器 page).
"""

import base64
import hashlib
import json
import re
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Dict, List, Optional, Tuple

MAX_BODY = 1024 * 1024
CLIENT_NAME = "Javis"


class OAuthError(Exception):
    """A user-facing failure. `invalid_grant`: the refresh token is dead —
    the user has to sign in again."""

    def __init__(self, message: str, invalid_grant: bool = False):
        super().__init__(message)
        self.invalid_grant = invalid_grant


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


# ── pure helpers ────────────────────────────────────────────────────────

_PARAM_RE = re.compile(r'([A-Za-z_][\w-]*)\s*=\s*(?:"((?:[^"\\]|\\.)*)"|([^\s,]+))')


def parse_www_authenticate(value: Optional[str]) -> Dict[str, str]:
    """The Bearer challenge's parameters ({} when it is not a Bearer one)."""
    if not value or not re.match(r"\s*bearer\b", value, re.I):
        return {}
    return {m.group(1).lower(): (m.group(2) if m.group(2) is not None else m.group(3))
            for m in _PARAM_RE.finditer(value)}


def _origin(url: str) -> str:
    p = urllib.parse.urlsplit(url)
    return f"{p.scheme}://{p.netloc}"


def prm_candidates(mcp_url: str, header_url: Optional[str]) -> List[str]:
    """Where the protected-resource metadata may be: the challenge's URL,
    then the path-specific and the root well-known URL (RFC 9728 §3)."""
    path = urllib.parse.urlsplit(mcp_url).path
    out = [header_url] if header_url else []
    if path and path != "/":
        out.append(f"{_origin(mcp_url)}/.well-known/oauth-protected-resource{path}")
    out.append(f"{_origin(mcp_url)}/.well-known/oauth-protected-resource")
    return list(dict.fromkeys(u for u in out if u))


def as_metadata_candidates(issuer: str) -> List[str]:
    """RFC 8414 inserts the well-known segment before the issuer's path;
    OpenID discovery appends it. Both, path-aware first."""
    path = urllib.parse.urlsplit(issuer).path.rstrip("/")
    o = _origin(issuer)
    if path:
        return [f"{o}/.well-known/oauth-authorization-server{path}",
                f"{o}/.well-known/openid-configuration{path}",
                f"{o}{path}/.well-known/openid-configuration"]
    return [f"{o}/.well-known/oauth-authorization-server", f"{o}/.well-known/openid-configuration"]


def pkce_pair() -> Tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


def authorize_url(meta: Dict[str, Any], client: Dict[str, Any], state: str, challenge: str) -> str:
    params = {
        "response_type": "code",
        "client_id": client["client_id"],
        "redirect_uri": client["redirect_uri"],
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "resource": meta["resource"],
    }
    if meta.get("scopes"):
        params["scope"] = meta["scopes"]
    sep = "&" if "?" in meta["authorization_endpoint"] else "?"
    return meta["authorization_endpoint"] + sep + urllib.parse.urlencode(params)


def _https(url: Any, what: str) -> str:
    if not isinstance(url, str) or urllib.parse.urlsplit(url).scheme != "https":
        raise OAuthError(f"授权服务器的 {what} 不是 https 地址")
    return url


# ── HTTP ────────────────────────────────────────────────────────────────

def _request(method: str, url: str, guard: Callable[[str], None], timeout: float, *,
             form: Optional[Dict[str, str]] = None, body: Optional[Dict[str, Any]] = None,
             headers: Optional[Dict[str, str]] = None, follow: bool = False) -> Tuple[int, Any]:
    """(status, parsed JSON or None). Network failures → OAuthError."""
    data = None
    h = {"Accept": "application/json", "User-Agent": "dra-mcp/1.0"}
    if form is not None:
        data = urllib.parse.urlencode(form).encode()
        h["Content-Type"] = "application/x-www-form-urlencoded"
    elif body is not None:
        data = json.dumps(body).encode()
        h["Content-Type"] = "application/json"
    h.update(headers or {})
    for _hop in range(4):
        guard(url)
        req = urllib.request.Request(url, data=data, method=method, headers=h)
        try:
            resp = _OPENER.open(req, timeout=timeout)
            status, raw = resp.status, resp.read(MAX_BODY + 1)
            resp.close()
        except urllib.error.HTTPError as e:
            if follow and method == "GET" and e.code in (301, 302, 303, 307, 308) and e.headers.get("Location"):
                url = urllib.parse.urljoin(url, e.headers["Location"])
                continue
            status, raw = e.code, e.read(MAX_BODY + 1)
        except (urllib.error.URLError, OSError) as e:
            reason = getattr(e, "reason", e)
            raise OAuthError(f"连不上授权服务器（{urllib.parse.urlsplit(url).hostname}）：{reason}")
        if len(raw) > MAX_BODY:
            raise OAuthError("授权服务器返回的内容过大")
        try:
            return status, json.loads(raw.decode("utf-8")) if raw.strip() else None
        except (ValueError, UnicodeDecodeError):
            return status, None
    raise OAuthError("授权服务器重定向次数过多")


def _get_json(url: str, guard, timeout) -> Optional[Dict[str, Any]]:
    try:
        status, data = _request("GET", url, guard, timeout, follow=True)
    except OAuthError:
        return None
    return data if status == 200 and isinstance(data, dict) else None


# ── discovery / registration / tokens ───────────────────────────────────

def discover(mcp_url: str, www_authenticate: Optional[str], guard, timeout) -> Dict[str, Any]:
    """The server's OAuth setup. Raises OAuthError when it has none we can use."""
    challenge = parse_www_authenticate(www_authenticate)
    prm = None
    for url in prm_candidates(mcp_url, challenge.get("resource_metadata")):
        prm = _get_json(url, guard, timeout)
        if prm and prm.get("authorization_servers"):
            break
        prm = None
    if prm:
        issuer = str(prm["authorization_servers"][0])
        resource = prm.get("resource") if isinstance(prm.get("resource"), str) else mcp_url
        if _origin(resource) != _origin(mcp_url):
            resource = mcp_url  # a resource on another origin is not this server's
        scopes = challenge.get("scope") or " ".join(
            s for s in prm.get("scopes_supported") or [] if isinstance(s, str))
    else:
        # Older servers (spec 2025-03-26): the MCP server's origin is the issuer.
        issuer, resource, scopes = _origin(mcp_url), mcp_url, challenge.get("scope") or ""
    asm = None
    for url in as_metadata_candidates(issuer):
        asm = _get_json(url, guard, timeout)
        if asm and asm.get("authorization_endpoint") and asm.get("token_endpoint"):
            break
        asm = None
    if not asm:
        raise OAuthError("这个服务要求登录，但找不到它的 OAuth 授权服务器信息 —— 请改用请求头凭据（个人 token）")
    methods = asm.get("code_challenge_methods_supported")
    if isinstance(methods, list) and methods and "S256" not in methods:
        raise OAuthError("授权服务器不支持 PKCE（S256），无法安全登录")
    return {
        "issuer": issuer,
        "resource": resource,
        "scopes": scopes or "",
        "authorization_endpoint": _https(asm["authorization_endpoint"], "authorization_endpoint"),
        "token_endpoint": _https(asm["token_endpoint"], "token_endpoint"),
        "registration_endpoint": (_https(asm["registration_endpoint"], "registration_endpoint")
                                  if asm.get("registration_endpoint") else None),
        "auth_methods": [m for m in asm.get("token_endpoint_auth_methods_supported") or []
                         if isinstance(m, str)],
    }


def register_client(meta: Dict[str, Any], redirect_uri: str, guard, timeout) -> Dict[str, Any]:
    """Dynamic client registration. Public client when allowed."""
    if not meta.get("registration_endpoint"):
        raise OAuthError("这个服务不支持自动注册客户端（没有 registration_endpoint）—— 请改用请求头凭据（个人 token）")
    methods = meta.get("auth_methods") or []
    method = "none" if (not methods or "none" in methods) else (
        "client_secret_post" if "client_secret_post" in methods else "client_secret_basic")
    status, data = _request("POST", meta["registration_endpoint"], guard, timeout, body={
        "client_name": CLIENT_NAME,
        "redirect_uris": [redirect_uri],
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": method,
        **({"scope": meta["scopes"]} if meta.get("scopes") else {}),
    })
    if status not in (200, 201) or not isinstance(data, dict) or not data.get("client_id"):
        detail = (data or {}).get("error_description") or (data or {}).get("error") if isinstance(data, dict) else ""
        raise OAuthError(f"注册客户端失败（HTTP {status}）" + (f"：{detail}" if detail else ""))
    return {
        "client_id": str(data["client_id"]),
        "client_secret": data.get("client_secret") if isinstance(data.get("client_secret"), str) else None,
        "token_endpoint_auth_method": str(data.get("token_endpoint_auth_method") or method),
        "redirect_uri": redirect_uri,
    }


def _token_request(meta, client, form: Dict[str, str], guard, timeout) -> Dict[str, Any]:
    form = {**form, "client_id": client["client_id"], "resource": meta["resource"]}
    headers = {}
    secret = client.get("client_secret")
    if secret and client.get("token_endpoint_auth_method") == "client_secret_basic":
        cred = f"{urllib.parse.quote(client['client_id'], safe='')}:{urllib.parse.quote(secret, safe='')}"
        headers["Authorization"] = "Basic " + base64.b64encode(cred.encode()).decode()
    elif secret:
        form["client_secret"] = secret
    status, data = _request("POST", meta["token_endpoint"], guard, timeout, form=form, headers=headers)
    if status != 200 or not isinstance(data, dict) or not data.get("access_token"):
        err = data.get("error") if isinstance(data, dict) else None
        desc = data.get("error_description") if isinstance(data, dict) else None
        raise OAuthError(f"获取令牌失败（HTTP {status}{'，' + err if err else ''}）" + (f"：{desc}" if desc else ""),
                         invalid_grant=err in ("invalid_grant", "invalid_client", "unauthorized_client"))
    expires_in = data.get("expires_in")
    try:
        expires_at = time.time() + float(expires_in) if expires_in is not None else None
    except (TypeError, ValueError):
        expires_at = None
    return {
        "access_token": str(data["access_token"]),
        "refresh_token": data.get("refresh_token") if isinstance(data.get("refresh_token"), str) else None,
        "expires_at": expires_at,
        "scope": data.get("scope") if isinstance(data.get("scope"), str) else None,
    }


def exchange_code(meta, client, code: str, verifier: str, guard, timeout) -> Dict[str, Any]:
    return _token_request(meta, client, {
        "grant_type": "authorization_code", "code": code,
        "redirect_uri": client["redirect_uri"], "code_verifier": verifier}, guard, timeout)


def refresh(meta, client, refresh_token: str, guard, timeout) -> Dict[str, Any]:
    tokens = _token_request(meta, client, {"grant_type": "refresh_token", "refresh_token": refresh_token},
                            guard, timeout)
    if not tokens["refresh_token"]:
        tokens["refresh_token"] = refresh_token  # not rotated — keep the old one
    return tokens
