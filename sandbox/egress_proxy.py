"""Credential-injecting HTTPS proxy for the local Docker sandbox.

e2b's egress proxy adds a turn's skill / MCP connector credentials to requests
for their hosts outside the sandbox, so the values never exist inside it. The
docker backend has no such proxy; this is its local stand-in, run by the
backend process:

- A turn with header rules registers them (`register`) and gets a token. Its
  container is started with `HTTPS_PROXY=http://dra:<token>@host:port`, and
  trusts this proxy's CA (`ca_cert_pem`, installed by docker_sandbox).
- `CONNECT host:443` for a host WITHOUT a rule is tunnelled untouched. For a
  host WITH a rule the proxy terminates TLS with a certificate it signs for
  that host, sets the rule's headers on the request (replacing whatever the
  client sent), and forwards it over a verified TLS connection.
- The rules dict is the caller's own object, read on every request — a header
  swapped mid-turn (a refreshed OAuth token) applies to the next connection.

Read-only turns (Javis, unattended) give it nothing for their credentialed
MCP connectors: those go through the host's MCP relay (mcp_relay.py, javis.md
§P3.25), so this proxy only ever adds headers.

Deliberately small: one request per intercepted connection (`Connection:
close` is forced, so the bytes after the request head can simply be piped —
streaming responses included), HTTP/1.1 only (no h2 ALPN is offered), HTTPS
only. Clients must honour `HTTPS_PROXY` (curl, urllib, requests, httpx do;
Node's built-in fetch does not).

The token is the access control: without a registered token every request is
refused (407), so the listening port is useless to anything else on the
network. Destinations on this machine's loopback / link-local ranges are
refused too, so the proxy is not a way into the host's own services. That
does not make them unreachable: on Docker Desktop the container gets to the
host's 127.0.0.1 directly through host.docker.internal (see the isolation
note in docs/architecture/sandbox.md).
"""

import base64
import datetime
import ipaddress
import logging
import os
import secrets
import select
import socket
import socketserver
import ssl
import sys
import tempfile
import threading
from typing import Any, Dict, List, Optional, Tuple

from core.config import config

logger = logging.getLogger(__name__)

PROXY_USER = "dra"
_HEAD_MAX = 256 * 1024
_IDLE_TIMEOUT = 900          # a silent tunnel is closed after this long
_CONNECT_TIMEOUT = 30

_lock = threading.Lock()
_server: Optional["_Server"] = None
_turns: Dict[str, Dict[str, List[Dict[str, Any]]]] = {}   # token → the turn's rules
_ca: Optional[Tuple[Any, Any, bytes]] = None              # (key, cert, cert PEM)
_leaf_contexts: Dict[str, ssl.SSLContext] = {}


# ============================================================================
# Certificates
# ============================================================================

def _ca_dir() -> str:
    return os.path.join(config.workspace_root, ".egress-proxy")


def _load_ca():
    """This deployment's CA (created once, kept beside the workspaces, key
    readable by the owner only)."""
    global _ca
    if _ca is not None:
        return _ca
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    d = _ca_dir()
    key_path, cert_path = os.path.join(d, "ca.key"), os.path.join(d, "ca.crt")
    if os.path.isfile(key_path) and os.path.isfile(cert_path):
        with open(key_path, "rb") as fh:
            key = serialization.load_pem_private_key(fh.read(), password=None)
        with open(cert_path, "rb") as fh:
            pem = fh.read()
        cert = x509.load_pem_x509_certificate(pem)
        if cert.not_valid_after_utc > datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=30):
            _ca = (key, cert, pem)
            return _ca
    os.makedirs(d, mode=0o700, exist_ok=True)
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "DeepResearchAgent local egress proxy CA")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder()
            .subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=3650))
            .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
            # Python 3.13's default verification (VERIFY_X509_STRICT) rejects
            # chains without key identifiers.
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
            .add_extension(x509.KeyUsage(
                digital_signature=True, key_cert_sign=True, crl_sign=True, content_commitment=False,
                key_encipherment=False, data_encipherment=False, key_agreement=False,
                encipher_only=False, decipher_only=False), critical=True)
            .sign(key, hashes.SHA256()))
    pem = cert.public_bytes(serialization.Encoding.PEM)
    fd = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                   serialization.NoEncryption()))
    with open(cert_path, "wb") as fh:
        fh.write(pem)
    _ca = (key, cert, pem)
    return _ca


def ca_cert_pem() -> bytes:
    with _lock:
        return _load_ca()[2]


def _leaf_context(host: str) -> ssl.SSLContext:
    """Server-side TLS context presenting a certificate for `host`."""
    with _lock:
        ctx = _leaf_contexts.get(host)
        if ctx is not None:
            return ctx
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

        ca_key, ca_cert, ca_pem = _load_ca()
        key = ec.generate_private_key(ec.SECP256R1())
        now = datetime.datetime.now(datetime.timezone.utc)
        try:
            san: Any = x509.IPAddress(ipaddress.ip_address(host))
        except ValueError:
            san = x509.DNSName(host)
        cert = (x509.CertificateBuilder()
                .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, host[:64])]))
                .issuer_name(ca_cert.subject).public_key(key.public_key())
                .serial_number(x509.random_serial_number())
                .not_valid_before(now - datetime.timedelta(days=1))
                .not_valid_after(now + datetime.timedelta(days=365))
                .add_extension(x509.SubjectAlternativeName([san]), critical=False)
                .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
                .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
                .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()),
                               critical=False)
                .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
                .sign(ca_key, hashes.SHA256()))
        # load_cert_chain only takes files.
        with tempfile.NamedTemporaryFile("wb", suffix=".pem", delete=False) as fh:
            fh.write(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                       serialization.NoEncryption()))
            fh.write(cert.public_bytes(serialization.Encoding.PEM))
            fh.write(ca_pem)
            path = fh.name
        try:
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.load_cert_chain(path)
            ctx.set_alpn_protocols(["http/1.1"])
        finally:
            os.remove(path)
        _leaf_contexts[host] = ctx
        return ctx


def _upstream_context() -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    ctx.set_alpn_protocols(["http/1.1"])
    return ctx


# ============================================================================
# Registration
# ============================================================================

def _bind_host() -> str:
    """Docker Desktop reaches the host's loopback through
    host.docker.internal; on Linux the container comes in over the bridge, so
    the proxy has to listen beyond loopback (the token guards it)."""
    explicit = os.environ.get("DRA_EGRESS_PROXY_BIND", "").strip()
    if explicit:
        return explicit
    return "0.0.0.0" if sys.platform.startswith("linux") else "127.0.0.1"


def _ensure_server() -> "_Server":
    global _server
    with _lock:
        if _server is None:
            _load_ca()
            _server = _Server((_bind_host(), 0), _Handler)
            threading.Thread(target=_server.serve_forever, name="egress-proxy", daemon=True).start()
            logger.info(f"🔐 Local egress proxy listening on {_server.server_address[0]}:{_server.server_address[1]}")
        return _server


def register(rules: Dict[str, List[Dict[str, Any]]]) -> Tuple[str, Dict[str, str]]:
    """Start serving `rules` ({host: [{"transform": {"headers": {...}}}]}, the
    e2b network-rule shape) for one turn. Returns (token, env for the
    container). The dict is kept by reference."""
    server = _ensure_server()
    token = secrets.token_urlsafe(24)
    with _lock:
        _turns[token] = rules
    url = f"http://{PROXY_USER}:{token}@host.docker.internal:{server.server_address[1]}"
    return token, {"HTTPS_PROXY": url, "https_proxy": url,
                   "NO_PROXY": "localhost,127.0.0.1,::1", "no_proxy": "localhost,127.0.0.1,::1"}


def unregister(token: Optional[str]) -> None:
    with _lock:
        _turns.pop(token or "", None)


def _rules_for(token: str) -> Optional[Dict[str, List[Dict[str, Any]]]]:
    with _lock:
        return _turns.get(token)


def _headers_for(rules: Dict[str, List[Dict[str, Any]]], host: str) -> Dict[str, str]:
    for h, rule in rules.items():
        if h.lower() == host.lower() and rule:
            return dict((rule[0].get("transform") or {}).get("headers") or {})
    return {}


# ============================================================================
# The proxy
# ============================================================================

def _injects_on(port: int) -> bool:
    """Port 443 only, as e2b's proxy: a rule names a host, and a credential
    must not follow it onto whatever else listens there."""
    return port == 443


def _destination_allowed(ip: str) -> bool:
    addr = ipaddress.ip_address(ip)
    return not (addr.is_loopback or addr.is_link_local or addr.is_unspecified or addr.is_multicast)


def _connect_upstream(host: str, port: int) -> socket.socket:
    last: Optional[Exception] = None
    for family, kind, proto, _name, addr in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM):
        if not _destination_allowed(addr[0]):
            raise PermissionError(f"{host} resolves to {addr[0]}")
        try:
            sock = socket.socket(family, kind, proto)
            sock.settimeout(_CONNECT_TIMEOUT)
            sock.connect(addr)
            return sock
        except OSError as e:
            last = e
    raise last or OSError(f"cannot resolve {host}")


def _read_head(sock) -> Tuple[bytes, bytes]:
    """(request head incl. the blank line, bytes read past it)."""
    buf = b""
    while b"\r\n\r\n" not in buf:
        if len(buf) > _HEAD_MAX:
            raise ValueError("request head too large")
        chunk = sock.recv(65536)
        if not chunk:
            raise ConnectionError("closed before the request head")
        buf += chunk
    head, _, rest = buf.partition(b"\r\n\r\n")
    return head + b"\r\n\r\n", rest


def _rewrite_head(head: bytes, inject: Dict[str, str]) -> bytes:
    """Set `inject` on the request (dropping the client's own values) and
    make it the connection's only request."""
    lines = head[:-4].split(b"\r\n")
    drop = {name.lower() for name in inject} | {"connection", "proxy-connection", "keep-alive"}
    out = [lines[0]]
    for line in lines[1:]:
        name = line.split(b":", 1)[0].decode("latin-1").strip().lower()
        if name not in drop:
            out.append(line)
    for name, value in inject.items():
        if "\r" in name or "\n" in name or "\r" in value or "\n" in value:
            continue
        out.append(f"{name}: {value}".encode("latin-1", "replace"))
    out.append(b"Connection: close")
    return b"\r\n".join(out) + b"\r\n\r\n"


def _pipe(a, b) -> None:
    """Relay both ways until either side closes or goes idle.

    Reads never block: select() also fires for TLS records that carry no
    application data (a TLS 1.3 session ticket after the handshake), and a
    blocking recv there would stall the other direction for its whole
    timeout. Writes do block (bounded), so nothing is dropped."""
    socks = [a, b]
    while True:
        # A TLS socket may hold decrypted bytes select() cannot see.
        ready = [s for s in socks if isinstance(s, ssl.SSLSocket) and s.pending()]
        if not ready:
            ready, _, _ = select.select(socks, [], [], _IDLE_TIMEOUT)
            if not ready:
                return
        for src in ready:
            dst = b if src is a else a
            try:
                src.settimeout(0)
                data = src.recv(65536)
            except (ssl.SSLWantReadError, ssl.SSLWantWriteError, BlockingIOError):
                continue
            except (OSError, ssl.SSLError):
                return
            if not data:
                return
            try:
                dst.settimeout(_CONNECT_TIMEOUT)
                dst.sendall(data)
            except (OSError, ssl.SSLError):
                return


class _Handler(socketserver.BaseRequestHandler):
    def _reply(self, status: str, extra: str = "") -> None:
        try:
            self.request.sendall(f"HTTP/1.1 {status}\r\n{extra}Content-Length: 0\r\nConnection: close\r\n\r\n".encode())
        except OSError:
            pass

    def handle(self) -> None:
        client = self.request
        upstream = None
        try:
            client.settimeout(_CONNECT_TIMEOUT)
            head, _rest = _read_head(client)
            lines = head.decode("latin-1").split("\r\n")
            parts = lines[0].split()
            headers = {}
            for line in lines[1:]:
                if ":" in line:
                    k, v = line.split(":", 1)
                    headers[k.strip().lower()] = v.strip()
            rules = None
            token = ""
            auth = headers.get("proxy-authorization", "")
            if auth.lower().startswith("basic "):
                try:
                    user, _, token = base64.b64decode(auth[6:]).decode("utf-8", "replace").partition(":")
                    if user == PROXY_USER:
                        rules = _rules_for(token)
                except ValueError:
                    pass
            if rules is None:
                return self._reply("407 Proxy Authentication Required", 'Proxy-Authenticate: Basic realm="dra"\r\n')
            if len(parts) < 2 or parts[0].upper() != "CONNECT":
                return self._reply("405 Method Not Allowed")
            host, _, port_s = parts[1].rpartition(":")
            host = host.strip("[]")
            port = int(port_s) if port_s.isdigit() else 0
            if not host or not port:
                return self._reply("400 Bad Request")
            try:
                upstream = _connect_upstream(host, port)
            except PermissionError as e:
                logger.warning(f"Egress proxy refused {host}:{port}: {e}")
                return self._reply("403 Forbidden")
            except OSError as e:
                logger.info(f"Egress proxy could not reach {host}:{port}: {e}")
                return self._reply("502 Bad Gateway")
            inject = _headers_for(rules, host) if _injects_on(port) else {}
            client.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
            if not inject:
                return _pipe(client, upstream)
            # A rule host: sit in the middle of this one connection.
            upstream = _upstream_context().wrap_socket(upstream, server_hostname=host)
            client = _leaf_context(host).wrap_socket(client, server_side=True)
            self.request = client
            req_head, rest = _read_head(client)
            # The headers as they are NOW (a token may have been refreshed).
            upstream.sendall(_rewrite_head(req_head, _headers_for(rules, host) or inject) + rest)
            _pipe(client, upstream)
        except (OSError, ssl.SSLError, ValueError, ConnectionError) as e:
            logger.debug(f"Egress proxy connection ended: {e}")
        finally:
            for s in (upstream, self.request):
                if s is not None:
                    try:
                        s.close()
                    except OSError:
                        pass


class _Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True
    request_queue_size = 64
