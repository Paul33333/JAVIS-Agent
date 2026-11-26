"""
The MCP relay for unattended turns (javis.md §P3.25 — closes E3).

In an unattended Javis turn (an event turn, or a task one started) a
connector that carries the owner's credential may offer only its read-only
tools. Its credential never enters the sandbox, not even as an egress-proxy
rule: `mcp_context(read_only=True)` gives it a **relay entry** instead, and the
sandbox's `dra-mcp` sends that connector's Streamable-HTTP requests here,
with the turn's token in `X-Javis-Relay`:

1. the token and the connector name pick the entry — the client never names
   a URL;
2. the body is read (JSON, ≤ RELAY_BODY_MAX) and a `tools/call` outside the
   read-only list is answered here with a JSON-RPC error: the request never
   reaches the server, so the credential is never used for it. Fails closed;
3. the request goes to the stored URL behind `_assert_fetchable`, redirects
   not followed, with only the MCP headers plus the credential;
4. the reply is streamed back (JSON or SSE).

One mechanism for both sandbox backends: the sandbox reaches it at
`base_url()` — the backend through host.docker.internal on docker, the public
URL on e2b. On e2b without a public URL there is no relay, and such
connectors are unavailable in an unattended turn (`relay_unreachable`).

The token is a capability for this turn's read-only calls on this owner's
connectors — what the sandbox may do anyway. It is random, registered with
the redactor, and dropped when the turn ends.
"""

import asyncio
import ipaddress
import json
import os
import secrets
import sys
import threading
from typing import Any, Dict, List, Optional

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from core.config import config, logger

TOKEN_HEADER = "X-Javis-Relay"
RELAY_BODY_MAX = 1024 * 1024
# What passes from the sandbox to the server, and back. Nothing else: the
# client's own Authorization (or anything else) never reaches the server.
PASS_REQUEST = ("accept", "content-type", "mcp-session-id", "mcp-protocol-version", "last-event-id")
PASS_RESPONSE = ("content-type", "mcp-session-id", "cache-control")

_lock = threading.Lock()
_turns: Dict[str, Dict[str, Dict[str, Any]]] = {}     # token → {connector name: entry}

router = APIRouter()


# ── registration (AgentLoop) ─────────────────────────────────────────────

def base_url() -> Optional[str]:
    """Where a sandbox reaches the relay, or None (e2b without a public URL)."""
    if config.mcp_relay_base:
        return config.mcp_relay_base
    from sandbox import docker_sandbox
    if docker_sandbox.enabled():
        # Docker Desktop reaches the host's loopback through
        # host.docker.internal; on Linux the container arrives over the
        # bridge, which a loopback-bound backend never sees — no relay then
        # (relay_unreachable says so) unless JAVIS_MCP_RELAY_BASE names one.
        if sys.platform.startswith("linux") and _loopback(os.environ.get("BIND_HOST", "127.0.0.1")):
            return None
        return f"http://host.docker.internal:{config.bind_port}"
    if config.public_base_url:
        return f"{config.public_base_url}/api"   # nginx strips /api
    return None


def _loopback(host: str) -> bool:
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return host.strip().lower() == "localhost"


def register(entries: List[Dict[str, Any]]) -> Optional[str]:
    """Serve these connectors for one turn. Each entry: {name, url, secret,
    allowed} — `secret` is the McpContext dict the token keeper refreshes in
    place ({header, value, …}), read on every request. Returns the token."""
    if not entries:
        return None
    token = secrets.token_urlsafe(32)
    with _lock:
        _turns[token] = {e["name"]: {**e, "allowed": frozenset(e.get("allowed") or [])} for e in entries}
    return token


def unregister(token: Optional[str]) -> None:
    with _lock:
        _turns.pop(token or "", None)


def _entry(token: str, name: str) -> Optional[Dict[str, Any]]:
    if not token:
        return None
    with _lock:
        return (_turns.get(token) or {}).get(name)


def relay_url(base: str, name: str) -> str:
    from urllib.parse import quote
    return f"{base}/mcp-relay/{quote(name, safe='')}"


# ── the read-only check ──────────────────────────────────────────────────

class Refused(Exception):
    """A request the read-only policy will not let through."""

    def __init__(self, reason: str, rpc_id: Any = None):
        super().__init__(reason)
        self.rpc_id = rpc_id


def check_tool_calls(body: bytes, allowed: frozenset) -> None:
    """Raise Refused if `body` (a JSON-RPC message or batch) calls a tool
    outside `allowed`. An empty body (a GET, a DELETE) passes."""
    if not body.strip():
        return
    try:
        msg = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise Refused("the request body is not JSON")
    for m in (msg if isinstance(msg, list) else [msg]):
        if not isinstance(m, dict):
            raise Refused("not a JSON-RPC message")
        if m.get("method") != "tools/call":
            continue
        params = m.get("params")
        name = params.get("name") if isinstance(params, dict) else None
        if name not in allowed:
            raise Refused(f"tool {name!r} is blocked in this unattended turn — connectors are read-only. "
                          "Tell the owner with dra-notify and let them confirm in the main line.", m.get("id"))


def _what(body: bytes) -> str:
    """The JSON-RPC method(s) of a request, a tool call by its tool — for the log."""
    try:
        msg = json.loads(body.decode("utf-8")) if body.strip() else None
    except (UnicodeDecodeError, json.JSONDecodeError):
        return "?"
    if msg is None:
        return "-"
    parts = []
    for m in (msg if isinstance(msg, list) else [msg])[:5]:
        if not isinstance(m, dict):
            continue
        method = str(m.get("method") or "response")[:40]
        params = m.get("params")
        if method == "tools/call" and isinstance(params, dict):
            method += f" {str(params.get('name'))[:60]}"
        parts.append(method)
    return ", ".join(parts) or "-"


def _refusal(e: Refused) -> JSONResponse:
    return JSONResponse({"jsonrpc": "2.0", "id": e.rpc_id, "error": {"code": -32003, "message": f"Javis: {e}"}})


def _guard(url: str) -> None:
    from routers.files import _assert_fetchable
    _assert_fetchable(url)


# ── the endpoint ─────────────────────────────────────────────────────────

async def _read_body(request: Request) -> bytes:
    if "chunked" in request.headers.get("transfer-encoding", "").lower():
        raise Refused("a chunked request body cannot be checked")
    body = b""
    async for chunk in request.stream():
        body += chunk
        if len(body) > RELAY_BODY_MAX:
            raise Refused("request body too large to check")
    return body


@router.api_route("/mcp-relay/{name}", methods=["GET", "POST", "DELETE"], include_in_schema=False)
async def mcp_relay(name: str, request: Request):
    entry = _entry(request.headers.get(TOKEN_HEADER, ""), name)
    if entry is None:
        # One answer for a bad token and an unknown connector.
        raise HTTPException(status_code=404, detail="unknown relay (the turn has ended?)")
    try:
        body = await _read_body(request)
        # Every method: a GET / DELETE with a tools/call body is still a call
        # some servers would run. Only a POST carries a body onward anyway.
        check_tool_calls(body, entry["allowed"])
        if request.method != "POST" and body.strip():
            raise Refused(f"a {request.method} request carries no body through the relay")
    except Refused as e:
        logger.warning(f"MCP relay refused a call to {entry['name']}: {e}")
        return _refusal(e)
    url = entry["url"]
    try:
        await asyncio.to_thread(_guard, url)
    except HTTPException as e:
        return JSONResponse({"detail": f"connector URL refused: {e.detail}"}, status_code=502)
    headers = {k: v for k, v in request.headers.items() if k.lower() in PASS_REQUEST}
    secret = entry["secret"]
    headers[secret["header"]] = secret["value"]      # as it is NOW (the token keeper refreshes it)
    client = httpx.AsyncClient(timeout=httpx.Timeout(config.mcp_relay_timeout_seconds, connect=15),
                               follow_redirects=False)
    try:
        upstream = await client.send(client.build_request(
            request.method, url, content=(body or None) if request.method == "POST" else None,
            headers=headers), stream=True)
    except httpx.HTTPError as e:
        await client.aclose()
        return JSONResponse({"detail": f"cannot reach the connector: {type(e).__name__}"}, status_code=502)
    if upstream.is_redirect:
        await upstream.aclose()
        await client.aclose()
        return JSONResponse({"detail": "the connector redirected; redirects are not followed through the relay"},
                            status_code=502)
    out = {k: v for k, v in upstream.headers.items() if k.lower() in PASS_RESPONSE}
    # One line per relayed request: the only record of what an unattended
    # turn did with the owner's connectors (never the body or the credential).
    logger.info(f"MCP relay: {entry['name']} {request.method} {_what(body)} → {upstream.status_code}")

    async def stream():
        try:
            async for chunk in upstream.aiter_bytes():   # decoded: Content-Encoding is not passed on
                yield chunk
        finally:
            await upstream.aclose()
            await client.aclose()

    if request.method == "DELETE" or upstream.status_code == 202:
        data = await upstream.aread()
        await upstream.aclose()
        await client.aclose()
        return Response(content=data, status_code=upstream.status_code, headers=out)
    return StreamingResponse(stream(), status_code=upstream.status_code, headers=out)
