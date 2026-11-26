#!/usr/bin/env python3
"""
dra-mcp - Use the user's MCP connectors (remote MCP servers) from the sandbox.

Usage:
    dra-mcp servers                                   # connectors of this conversation
    dra-mcp tools SERVER [--refresh]                  # its tools, one line each
    dra-mcp schema SERVER TOOL                        # one tool's description + input schema
    dra-mcp call SERVER TOOL '{"arg": "value"}'       # call it; arguments are a JSON object
    dra-mcp call SERVER TOOL --args-file args.json    # ... or from a file ("-" = stdin)

The connectors are configured by the user on the 连接器 page; this turn's list
is in /tmp/dra_mcp/servers.json. A connector's credential is added to the
HTTPS request by the sandbox's network proxy — it is never in the sandbox, so
never send a key or Authorization header of your own.

Transport: MCP "Streamable HTTP" (JSON-RPC over POST, JSON or SSE replies).
Each invocation is one short session: initialize → request → close.
Standard library only — the host imports this file too (its 测试连接).
"""

import argparse
import base64
import difflib
import json
import mimetypes
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

VERSION = "1.0"
CONFIG_PATH = "/tmp/dra_mcp/servers.json"
RELAY_HEADER = "X-Javis-Relay"   # mcp_relay.TOKEN_HEADER (drift-guarded)
CACHE_DIR = "/tmp/dra_mcp/cache"
SAVE_DIR = "/home/user/temp/mcp"
PROTOCOL_VERSION = "2025-06-18"
MAX_REDIRECTS = 3
MAX_TOOL_PAGES = 20
DEFAULT_TIMEOUT = 120
TOOL_LINE_DESC_MAX = 160
SIG_PARAMS_MAX = 8

# Exit codes: 0 ok · 1 the server / tool failed · 2 bad usage (fix the command).
EXIT_FAIL = 1
EXIT_USAGE = 2


class McpError(Exception):
    """A failure worth showing the agent as-is (one line, actionable).
    `kind`: network (could not reach / timed out) | http | rpc | protocol.
    `status` / `www_authenticate`: the HTTP status and, on a 401, the
    challenge (the host reads its OAuth metadata from it)."""

    def __init__(self, message, kind="protocol", status=None, www_authenticate=None):
        super().__init__(message)
        self.kind = kind
        self.status = status
        self.www_authenticate = www_authenticate


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    # Redirects are followed by hand (McpClient._post): urllib would turn a
    # POST into a GET on 301-303 and refuses 307/308 for POST, and the host's
    # 测试连接 must check every hop against its SSRF guard.
    def redirect_request(self, *args, **kwargs):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


class McpClient:
    """One MCP session over Streamable HTTP.

    `headers` are added to every request (the host's 测试连接 passes the
    connector's credential here; in the sandbox it stays empty — the egress
    proxy adds it). `check_url(url)` is called before every request, redirect
    hops included (the host passes its SSRF guard)."""

    def __init__(self, url, headers=None, timeout=DEFAULT_TIMEOUT, check_url=None):
        self.url = url
        self.headers = dict(headers or {})
        self.timeout = timeout
        self.check_url = check_url
        self.session_id = None
        self.protocol = None
        self.server_info = {}
        self.instructions = ""
        self._next_id = 0
        self._deadline = None

    # ── transport ──────────────────────────────────────────────────────

    def _request_headers(self, accept=True):
        h = {"Content-Type": "application/json", "User-Agent": f"dra-mcp/{VERSION}"}
        if accept:
            h["Accept"] = "application/json, text/event-stream"
        if self.session_id:
            h["Mcp-Session-Id"] = self.session_id
        if self.protocol:
            h["MCP-Protocol-Version"] = self.protocol
        h.update(self.headers)
        return h

    def _open(self, method, body=None):
        """Send one HTTP request, following redirects by hand. Returns the
        open response (caller reads + closes)."""
        url = self.url
        for _hop in range(MAX_REDIRECTS + 1):
            if self.check_url:
                self.check_url(url)
            req = urllib.request.Request(url, data=body, method=method,
                                         headers=self._request_headers())
            try:
                resp = _OPENER.open(req, timeout=self._read_timeout())
            except urllib.error.HTTPError as e:
                if e.code in (301, 302, 303, 307, 308) and e.headers.get("Location"):
                    url = urllib.parse.urljoin(url, e.headers["Location"])
                    e.close()
                    continue
                raise self._http_error(e)
            except urllib.error.URLError as e:
                raise McpError(f"cannot reach the MCP server ({_host(url)}): {e.reason}", "network")
            except TimeoutError:
                raise McpError(f"the MCP server ({_host(url)}) did not answer in time", "network")
            except OSError as e:
                raise McpError(f"cannot reach the MCP server ({_host(url)}): {e}", "network")
            # Later requests of this session go straight to the final URL.
            self.url = url
            return resp
        raise McpError(f"too many redirects from {_host(self.url)}")

    def _read_timeout(self):
        if self._deadline is None:
            return self.timeout
        left = self._deadline - time.monotonic()
        if left <= 0:
            raise McpError(f"timed out after {self.timeout}s waiting for the MCP server", "network")
        return max(1.0, left)

    def _http_error(self, e):
        try:
            body = e.read(2000).decode("utf-8", errors="replace").strip()
        except Exception:
            body = ""
        detail = _rpc_error_text(body) or " ".join(body.split())[:300]
        host = _host(self.url)
        def err(msg):
            return McpError(msg, "http", e.code, e.headers.get("WWW-Authenticate"))
        if e.code in (401, 403):
            return err(
                f"authentication failed (HTTP {e.code}) at {host} — this connector's credential or "
                "sign-in is missing, wrong or expired. The user has to fix it on the 连接器 page "
                "(re-enter the credential or sign in again); do not retry and never add a key of "
                "your own." + (f" Server said: {detail}" if detail else ""))
        if e.code == 404 and self.session_id:
            return err(f"the MCP session expired (HTTP 404) at {host} — run the command again")
        if e.code == 404:
            return err(f"no MCP endpoint at this URL (HTTP 404, {host}) — the connector's URL is wrong")
        if e.code == 405:
            return err(
                f"{host} does not accept MCP POST requests (HTTP 405) — it may only speak the old "
                "HTTP+SSE transport, which dra-mcp does not support")
        if e.code == 429:
            return err(f"rate limited by {host} (HTTP 429) — wait a little, then retry once"
                       + (f": {detail}" if detail else ""))
        return err(f"HTTP {e.code} from {host}" + (f": {detail}" if detail else ""))

    def _post(self, message):
        """POST one JSON-RPC message. For a request, returns its response
        message (dict); for a notification, None."""
        resp = self._open("POST", json.dumps(message).encode("utf-8"))
        try:
            sid = resp.headers.get("Mcp-Session-Id")
            if sid and not self.session_id:
                self.session_id = sid
            # Only a request (method + id) waits for an answer; our replies to
            # the server's own requests carry an id but no method.
            want = message.get("id") if "method" in message else None
            if resp.status in (202, 204) or want is None:
                return None
            ctype = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if ctype == "text/event-stream":
                return self._read_sse(resp, want)
            raw = resp.read()
            try:
                payload = json.loads(raw.decode("utf-8")) if raw.strip() else None
            except (ValueError, UnicodeDecodeError):
                raise McpError(f"the MCP server sent a non-JSON reply ({ctype or 'no content type'})")
            for msg in payload if isinstance(payload, list) else [payload]:
                if isinstance(msg, dict) and msg.get("id") == want and ("result" in msg or "error" in msg):
                    return msg
            raise McpError("the MCP server's reply did not answer the request")
        finally:
            resp.close()

    def _read_sse(self, resp, want):
        """Read an SSE stream until the response to request `want` arrives.
        Requests the server makes meanwhile (ping, sampling, …) are answered
        — ping with {}, everything else 'not supported'."""
        data = []
        while True:
            self._read_timeout()  # raises once the overall deadline passed
            try:
                line = resp.readline()
            except OSError as e:  # socket timeout / reset mid-stream
                raise McpError(f"the MCP stream from {_host(self.url)} broke off: {e}")
            if not line:
                raise McpError("the MCP server closed the stream before answering")
            line = line.decode("utf-8", errors="replace").rstrip("\r\n")
            if line.startswith("data:"):
                value = line[5:]
                data.append(value[1:] if value.startswith(" ") else value)
                continue
            if line or not data:
                continue  # event: / id: / retry: / comments, or a blank keep-alive
            text, data = "\n".join(data), []
            try:
                msg = json.loads(text)
            except ValueError:
                continue
            for m in msg if isinstance(msg, list) else [msg]:
                if not isinstance(m, dict):
                    continue
                if m.get("id") == want and ("result" in m or "error" in m):
                    return m
                if "method" in m and "id" in m:
                    self._answer_server_request(m)

    def _answer_server_request(self, m):
        if m["method"] == "ping":
            reply = {"jsonrpc": "2.0", "id": m["id"], "result": {}}
        else:
            reply = {"jsonrpc": "2.0", "id": m["id"],
                     "error": {"code": -32601, "message": f"dra-mcp does not support {m['method']}"}}
        try:
            self._post(reply)
        except McpError:
            pass

    # ── JSON-RPC ───────────────────────────────────────────────────────

    def request(self, method, params=None):
        self._next_id += 1
        msg = {"jsonrpc": "2.0", "id": self._next_id, "method": method}
        if params is not None:
            msg["params"] = params
        reply = self._post(msg)
        if reply is None:
            raise McpError(f"the MCP server did not answer {method}")
        if "error" in reply:
            err = reply["error"] if isinstance(reply["error"], dict) else {"message": str(reply["error"])}
            text = str(err.get("message") or "error")
            if err.get("data") is not None:
                text += f" — {json.dumps(err['data'], ensure_ascii=False)[:500]}"
            raise McpError(f"{method} failed: {text} (code {err.get('code')})", "rpc")
        result = reply.get("result")
        return result if isinstance(result, dict) else {}

    def notify(self, method, params=None):
        msg = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        self._post(msg)

    def initialize(self):
        self._deadline = time.monotonic() + self.timeout
        res = self.request("initialize", {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": "dra-mcp", "version": VERSION},
        })
        self.protocol = str(res.get("protocolVersion") or PROTOCOL_VERSION)
        self.server_info = res.get("serverInfo") if isinstance(res.get("serverInfo"), dict) else {}
        self.instructions = str(res.get("instructions") or "")
        self.notify("notifications/initialized")
        return res

    def list_tools(self):
        tools, cursor = [], None
        for _ in range(MAX_TOOL_PAGES):
            res = self.request("tools/list", {"cursor": cursor} if cursor else {})
            tools.extend(t for t in res.get("tools") or [] if isinstance(t, dict) and t.get("name"))
            cursor = res.get("nextCursor")
            if not cursor:
                break
        return tools

    def call_tool(self, name, arguments):
        return self.request("tools/call", {"name": name, "arguments": arguments})

    def close(self):
        """End the session (best effort — a server may not support DELETE)."""
        if not self.session_id:
            return
        try:
            self._deadline = time.monotonic() + 5
            self._open("DELETE").close()
        except Exception:
            pass

    def __enter__(self):
        self.initialize()
        return self

    def __exit__(self, *exc):
        self.close()
        return False


def _host(url):
    return urllib.parse.urlsplit(url).hostname or url


def _rpc_error_text(body):
    try:
        msg = json.loads(body)
    except ValueError:
        return ""
    err = msg.get("error") if isinstance(msg, dict) else None
    if isinstance(err, dict):
        return str(err.get("message") or "")[:300]
    if isinstance(err, str):
        return err[:300]
    return ""


# ── tool listing / schema helpers (shared with the host) ───────────────

def first_line(text, limit=TOOL_LINE_DESC_MAX):
    for line in (text or "").splitlines():
        line = line.strip()
        if line:
            return line if len(line) <= limit else line[:limit] + "…"
    return ""


def signature(tool):
    """`name(q*, page, per_page)` — `*` marks a required argument."""
    schema = tool.get("inputSchema") if isinstance(tool.get("inputSchema"), dict) else {}
    props = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
    required = set(schema.get("required") or [])
    names = sorted(props, key=lambda n: (n not in required,))  # required first, stable
    shown = [f"{n}*" if n in required else n for n in names[:SIG_PARAMS_MAX]]
    if len(names) > SIG_PARAMS_MAX:
        shown.append("…")
    return f"{tool['name']}({', '.join(shown)})"


_JSON_TYPES = {
    "string": (str,), "integer": (int,), "number": (int, float), "boolean": (bool,),
    "array": (list,), "object": (dict,), "null": (type(None),),
}


def check_arguments(tool, args):
    """Problems with `args` against the tool's input schema (top level only):
    missing required, unknown names when the schema forbids extras, and plain
    type mismatches. [] = looks fine (the server has the final word)."""
    schema = tool.get("inputSchema") if isinstance(tool.get("inputSchema"), dict) else {}
    props = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
    problems = [f"missing required argument `{n}`" for n in schema.get("required") or []
                if n not in args]
    if schema.get("additionalProperties") is False:
        for n in args:
            if n not in props:
                close = difflib.get_close_matches(n, list(props), n=1)
                problems.append(f"unknown argument `{n}`" + (f" (did you mean `{close[0]}`?)" if close else ""))
    for n, value in args.items():
        spec = props.get(n)
        if not isinstance(spec, dict):
            continue
        types = spec.get("type")
        types = [types] if isinstance(types, str) else (types if isinstance(types, list) else [])
        allowed = tuple(t for name in types for t in _JSON_TYPES.get(name, ()))
        if not allowed:
            continue
        ok = isinstance(value, allowed)
        if isinstance(value, bool) and "boolean" not in types:
            ok = False  # bool is an int in Python, never in JSON Schema
        if not ok:
            problems.append(f"argument `{n}` should be {' or '.join(types)}, got {_json_type(value)}")
    return problems


def _json_type(value):
    if isinstance(value, bool):
        return "boolean"
    for name in ("string", "integer", "number", "array", "object", "null"):
        if isinstance(value, _JSON_TYPES[name]):
            return name
    return type(value).__name__


# ── result rendering ───────────────────────────────────────────────────

def _save_bytes(data, mime, stem, save_dir):
    os.makedirs(save_dir, exist_ok=True)
    ext = mimetypes.guess_extension(mime or "") or ".bin"
    if ext == ".jpe":
        ext = ".jpg"
    path = os.path.join(save_dir, f"{stem}{ext}")
    with open(path, "wb") as fh:
        fh.write(data)
    return path


def render_result(result, stem, save_dir=SAVE_DIR):
    """(text, saved paths) for a tools/call result: text parts as-is,
    images / audio / binary resources saved to files and named, structured
    content as JSON when no text part carries it."""
    out, saved = [], []
    content = result.get("content") if isinstance(result.get("content"), list) else []
    for i, item in enumerate(content):
        if not isinstance(item, dict):
            continue
        kind = item.get("type")
        if kind == "text":
            out.append(str(item.get("text") or ""))
        elif kind in ("image", "audio"):
            try:
                data = base64.b64decode(item.get("data") or "", validate=False)
            except (ValueError, TypeError):
                out.append(f"[{kind}: could not decode]")
                continue
            path = _save_bytes(data, item.get("mimeType"), f"{stem}-{i + 1}", save_dir)
            saved.append(path)
            hint = f" — view it with `dra-look {path}`" if kind == "image" else ""
            out.append(f"[{kind} saved: {path} ({item.get('mimeType') or '?'}, {len(data)} bytes){hint}]")
        elif kind == "resource_link":
            out.append(f"[resource link: {item.get('uri')}"
                       + (f" — {item.get('name')}" if item.get("name") else "") + "]")
        elif kind == "resource":
            res = item.get("resource") if isinstance(item.get("resource"), dict) else {}
            if "text" in res:
                out.append(f"[resource {res.get('uri') or ''}]\n{res.get('text') or ''}")
            elif "blob" in res:
                try:
                    data = base64.b64decode(res.get("blob") or "", validate=False)
                except (ValueError, TypeError):
                    out.append(f"[resource {res.get('uri') or ''}: could not decode]")
                    continue
                path = _save_bytes(data, res.get("mimeType"), f"{stem}-{i + 1}", save_dir)
                saved.append(path)
                out.append(f"[resource {res.get('uri') or ''} saved: {path} ({len(data)} bytes)]")
        else:
            out.append(json.dumps(item, ensure_ascii=False))
    structured = result.get("structuredContent")
    if structured is not None and not any(isinstance(c, dict) and c.get("type") == "text" for c in content):
        out.append(json.dumps(structured, ensure_ascii=False, indent=2))
    return "\n".join(out), saved


# ── the sandbox CLI ────────────────────────────────────────────────────

def load_servers(path=None):
    path = path or os.environ.get("DRA_MCP_CONFIG") or CONFIG_PATH
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return []
    servers = data.get("servers") if isinstance(data, dict) else None
    return [s for s in servers or [] if isinstance(s, dict) and s.get("name") and s.get("url")]


def _die(msg, code=EXIT_FAIL):
    print(f"ERROR: {msg}", file=sys.stderr)
    sys.exit(code)


def _find_server(servers, name):
    for s in servers:
        if s["name"] == name:
            return s
    if not servers:
        _die("no MCP connectors are available in this conversation (the user manages them on the "
             "连接器 page)", EXIT_USAGE)
    names = [s["name"] for s in servers]
    close = difflib.get_close_matches(name, names, n=1)
    _die(f"unknown MCP server {name!r}" + (f" — did you mean {close[0]!r}?" if close else "")
         + f" Available: {', '.join(names)}", EXIT_USAGE)


def _client(server, timeout):
    """A session with this connector. In an unattended Javis turn a signed-in
    connector is reached only through the host's MCP relay (javis.md §P3.25):
    `servers.json` then names the relay URL and the turn's token, and the
    relay adds the credential for read-only calls only."""
    if server.get("relay"):
        return McpClient(server["relay"], headers={RELAY_HEADER: server.get("relay_token") or ""}, timeout=timeout)
    return McpClient(server["url"], timeout=timeout)


def _cache_path(name):
    return os.path.join(CACHE_DIR, re.sub(r"[^A-Za-z0-9_.-]", "_", name) + ".json")


def _tools(server, refresh=False, timeout=DEFAULT_TIMEOUT):
    """The server's tools (with schemas), cached for the rest of the turn."""
    path = _cache_path(server["name"])
    if not refresh:
        try:
            with open(path, encoding="utf-8") as fh:
                return json.load(fh)
        except (OSError, ValueError):
            pass
    with _client(server, timeout) as c:
        tools = c.list_tools()
    try:
        os.makedirs(CACHE_DIR, exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(tools, fh, ensure_ascii=False)
    except OSError:
        pass
    return tools


def _disabled(server):
    return set(server.get("disabled_tools") or [])


def _refuse_if_disabled(server, name):
    if name in set(server.get("read_only_blocked") or []):
        _die(f"{server['name']}.{name} is not available in this unattended turn: connectors are read-only "
             "here (only tools the server marks read-only). If it is needed, tell the owner with dra-notify "
             "and let them confirm in the main line.", EXIT_USAGE)
    if name in _disabled(server):
        _die(f"the user turned off {server['name']}.{name} on the 连接器 page — it is not available. "
             "Do not try to reach it another way; use other tools or tell the user.", EXIT_USAGE)


def _find_tool(tools, server, name):
    _refuse_if_disabled(server, name)
    for t in tools:
        if t.get("name") == name:
            return t
    names = [t.get("name") for t in tools if t.get("name") not in _disabled(server)]
    close = difflib.get_close_matches(name, names, n=3)
    _die(f"{server['name']} has no tool {name!r}"
         + (f" — did you mean {', '.join(close)}?" if close else "")
         + f" (`dra-mcp tools {server['name']}` lists them)", EXIT_USAGE)


def cmd_servers(args):
    servers = load_servers()
    if not servers:
        print("No MCP connectors are available in this conversation. "
              "The user manages them on the 连接器 page.")
        return 0
    print(f"{len(servers)} MCP connector(s):")
    for s in servers:
        line = f"- {s['name']}"
        if s.get("description"):
            line += f" — {s['description']}"
        if s.get("tool_count"):
            line += f" ({s['tool_count']} tools)"
        print(line)
    print("\nNext: `dra-mcp tools SERVER` → `dra-mcp schema SERVER TOOL` → "
          "`dra-mcp call SERVER TOOL '{...}'`")
    return 0


def cmd_tools(args):
    server = _find_server(load_servers(), args.server)
    try:
        tools = _tools(server, refresh=args.refresh, timeout=args.timeout)
    except McpError as e:
        _die(str(e))
    off = [t["name"] for t in tools if t.get("name") in _disabled(server)]
    tools = [t for t in tools if t.get("name") not in _disabled(server)]
    if args.json:
        print(json.dumps(tools, ensure_ascii=False, indent=2))
        return 0
    if not tools:
        print(f"{server['name']} offers no tools" + (" the user has left on." if off else "."))
        return 0
    print(f"{server['name']}: {len(tools)} tool(s)  (* = required argument)")
    for t in tools:
        desc = first_line(t.get("description") or (t.get("annotations") or {}).get("title") or "")
        print(f"- {signature(t)}" + (f" — {desc}" if desc else ""))
    if off:
        print(f"({len(off)} more turned off by the user: {', '.join(off)})")
    print(f"\nFull description + arguments: `dra-mcp schema {server['name']} TOOL`")
    return 0


def cmd_schema(args):
    server = _find_server(load_servers(), args.server)
    try:
        tool = _find_tool(_tools(server, timeout=args.timeout), server, args.tool)
    except McpError as e:
        _die(str(e))
    print(f"{server['name']}.{tool['name']}")
    if tool.get("title"):
        print(f"Title: {tool['title']}")
    if tool.get("description"):
        print(f"\n{tool['description'].strip()}")
    print("\nInput schema:")
    print(json.dumps(tool.get("inputSchema") or {"type": "object"}, ensure_ascii=False, indent=2))
    if tool.get("outputSchema"):
        print("\nOutput schema:")
        print(json.dumps(tool["outputSchema"], ensure_ascii=False, indent=2))
    ann = tool.get("annotations") if isinstance(tool.get("annotations"), dict) else {}
    hints = [k for k in ("readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint") if k in ann]
    if hints:
        print("\nHints: " + ", ".join(f"{k}={ann[k]}" for k in hints))
    return 0


def _read_args(args):
    if args.args_file and args.arguments is not None:
        _die("give the arguments either inline or with --args-file, not both", EXIT_USAGE)
    if args.args_file:
        try:
            raw = sys.stdin.read() if args.args_file == "-" else open(args.args_file, encoding="utf-8").read()
        except OSError as e:
            _die(f"cannot read --args-file: {e}", EXIT_USAGE)
    else:
        raw = args.arguments if args.arguments is not None else "{}"
    try:
        value = json.loads(raw) if raw.strip() else {}
    except ValueError as e:
        _die(f"arguments are not valid JSON ({e}). Pass ONE JSON object in single quotes, e.g. "
             "'{\"query\": \"x\"}', or put it in a file and use --args-file", EXIT_USAGE)
    if not isinstance(value, dict):
        _die("arguments must be a JSON object ({...})", EXIT_USAGE)
    return value


def cmd_call(args):
    server = _find_server(load_servers(), args.server)
    _refuse_if_disabled(server, args.tool)
    arguments = _read_args(args)
    # Validate against a cached schema when we already have one (no extra
    # round trip just for this; the server validates anyway).
    try:
        with open(_cache_path(server["name"]), encoding="utf-8") as fh:
            cached = json.load(fh)
    except (OSError, ValueError):
        cached = None
    if cached is not None:
        tool = _find_tool(cached, server, args.tool)
        problems = check_arguments(tool, arguments)
        if problems:
            print("ERROR: " + "; ".join(problems), file=sys.stderr)
            print("Input schema:\n" + json.dumps(tool.get("inputSchema") or {}, ensure_ascii=False, indent=2),
                  file=sys.stderr)
            return EXIT_USAGE
    try:
        with _client(server, args.timeout) as c:
            result = c.call_tool(args.tool, arguments)
    except McpError as e:
        msg = str(e)
        if "Unknown tool" in msg or "not found" in msg.lower():
            msg += f" (`dra-mcp tools {server['name']}` lists the tools)"
        _die(msg)
    stem = re.sub(r"[^A-Za-z0-9_.-]", "_", f"{server['name']}-{args.tool}-{int(time.time())}")
    text, saved = render_result(result, stem, args.save_dir)  # media → files either way
    if args.json:
        # base64 payloads would flood the output — they are in the saved files
        slim = dict(result)
        slim["content"] = [({**c, "data": "<saved to a file>"} if isinstance(c, dict) and "data" in c else c)
                           for c in result.get("content") or []]
        print(json.dumps(slim, ensure_ascii=False, indent=2))
        for path in saved:
            print(f"saved: {path}")
    else:
        print(text if text.strip() else "(the tool returned no content)")
    if result.get("isError"):
        print(f"ERROR: {server['name']}.{args.tool} reported an error (see output above)", file=sys.stderr)
        return EXIT_FAIL
    return 0


def cmd_probe(args):
    """Connection check as JSON on stdout — the host runs this in a sandbox
    when its own network cannot reach the server (测试连接 fallback)."""
    server = _find_server(load_servers(), args.server)
    try:
        with _client(server, args.timeout) as c:
            tools = c.list_tools()
        out = {"ok": True, "server_info": c.server_info, "protocol": c.protocol,
               "instructions": c.instructions, "tools": tools}
    except McpError as e:
        out = {"ok": False, "error": str(e), "kind": e.kind, "status": e.status,
               "www_authenticate": e.www_authenticate}
    print(json.dumps(out, ensure_ascii=False))
    return 0


def build_parser():
    p = argparse.ArgumentParser(
        prog="dra-mcp",
        description="Use the user's MCP connectors (remote MCP servers).",
        epilog=("Workflow: dra-mcp servers → dra-mcp tools SERVER → dra-mcp schema SERVER TOOL → "
                "dra-mcp call SERVER TOOL '{\"arg\": \"value\"}'. Credentials are added by the network "
                "proxy — never pass keys yourself. Exit codes: 0 ok, 1 server/tool error, 2 bad usage."),
    )
    sub = p.add_subparsers(dest="command")
    sub.add_parser("servers", aliases=["list"], help="list this conversation's MCP connectors")
    t = sub.add_parser("tools", help="list a server's tools")
    t.add_argument("server")
    t.add_argument("--refresh", action="store_true", help="re-fetch instead of using this turn's cache")
    t.add_argument("--json", action="store_true", help="full tool definitions as JSON")
    s = sub.add_parser("schema", help="one tool's description and input schema")
    s.add_argument("server")
    s.add_argument("tool")
    c = sub.add_parser("call", help="call a tool")
    c.add_argument("server")
    c.add_argument("tool")
    c.add_argument("arguments", nargs="?", help="a JSON object (default {})")
    c.add_argument("--args-file", help="read the JSON object from this file ('-' = stdin)")
    c.add_argument("--json", action="store_true", help="print the raw result JSON")
    c.add_argument("--save-dir", default=SAVE_DIR, help=f"where images/binary results go (default {SAVE_DIR})")
    pr = sub.add_parser("probe", help="connection check, JSON output (used by the backend)")
    pr.add_argument("server")
    for sp in (t, s, c, pr):
        sp.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT, help="seconds (default 120)")
    return p


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command in ("servers", "list"):
        return cmd_servers(args)
    if args.command == "tools":
        return cmd_tools(args)
    if args.command == "schema":
        return cmd_schema(args)
    if args.command == "call":
        return cmd_call(args)
    if args.command == "probe":
        return cmd_probe(args)
    parser.print_help()
    print()
    return cmd_servers(args)


if __name__ == "__main__":
    sys.exit(main())
