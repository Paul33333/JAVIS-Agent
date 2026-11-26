"""The local credential-injecting proxy of the docker sandbox backend.

End to end on loopback: a real HTTPS upstream (its certificates signed by the
proxy's own CA, which the proxy's upstream side is told to trust), the real
proxy server, and urllib as the client a sandbox tool would be.
"""

import http.server
import json
import ssl
import threading
import urllib.error
import urllib.request

import pytest

from sandbox import egress_proxy as ep


class _Echo(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _answer(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n).decode() if n else ""
        data = json.dumps({"headers": {k.lower(): v for k, v in self.headers.items()},
                           "path": self.path, "body": body}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_GET = do_POST = _answer

    def log_message(self, *a):
        pass


@pytest.fixture
def proxy(monkeypatch, tmp_path):
    monkeypatch.setattr(ep.config, "workspace_root", str(tmp_path / "workspaces"))
    monkeypatch.setattr(ep, "_ca", None)
    monkeypatch.setattr(ep, "_server", None)
    monkeypatch.setattr(ep, "_leaf_contexts", {})
    monkeypatch.setattr(ep, "_turns", {})
    monkeypatch.setattr(ep, "_bind_host", lambda: "127.0.0.1")
    allowed = {"on": True}
    monkeypatch.setattr(ep, "_destination_allowed", lambda ip: allowed["on"])
    monkeypatch.setattr(ep, "_injects_on", lambda port: True)  # the test upstreams are not on 443

    ca_file = tmp_path / "ca.pem"
    ca_file.write_bytes(ep.ca_cert_pem())

    def trusting():
        ctx = ssl.create_default_context(cafile=str(ca_file))
        ctx.set_alpn_protocols(["http/1.1"])
        return ctx
    monkeypatch.setattr(ep, "_upstream_context", trusting)

    servers = []

    def upstream(host):
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Echo)
        srv.socket = ep._leaf_context(host).wrap_socket(srv.socket, server_side=True)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        servers.append(srv)
        return srv.server_address[1]

    def fetch(env, url, headers=None, data=None):
        proxy_url = env["HTTPS_PROXY"].replace("host.docker.internal", "127.0.0.1")
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({"https": proxy_url}),
            urllib.request.HTTPSHandler(context=ssl.create_default_context(cafile=str(ca_file))))
        req = urllib.request.Request(url, headers=headers or {}, data=data)
        with opener.open(req, timeout=20) as resp:
            return json.loads(resp.read())

    yield type("P", (), {"upstream": staticmethod(upstream), "fetch": staticmethod(fetch),
                         "allowed": allowed, "ca_file": ca_file})
    for srv in servers:
        srv.shutdown()
    if ep._server is not None:
        ep._server.shutdown()
        ep._server.server_close()


def _rules(host, **headers):
    return {host: [{"transform": {"headers": dict(headers)}}]}


class TestInjection:
    def test_rule_host_gets_the_header_and_the_clients_own_is_replaced(self, proxy):
        port = proxy.upstream("localhost")
        token, env = ep.register(_rules("localhost", Authorization="Bearer REAL"))
        got = proxy.fetch(env, f"https://localhost:{port}/v1/x?q=1",
                          headers={"Authorization": "Bearer placeholder", "X-Mine": "kept"})
        assert got["headers"]["authorization"] == "Bearer REAL"
        assert got["headers"]["x-mine"] == "kept" and got["path"] == "/v1/x?q=1"
        assert "proxy-authorization" not in got["headers"]  # the token stays at the proxy
        ep.unregister(token)

    def test_request_body_passes_through(self, proxy):
        port = proxy.upstream("localhost")
        _token, env = ep.register(_rules("localhost", **{"X-Api-Key": "k1"}))
        body = b'{"jsonrpc": "2.0"}' * 5000
        got = proxy.fetch(env, f"https://localhost:{port}/mcp", data=body,
                          headers={"Content-Type": "application/json"})
        assert got["body"] == body.decode() and got["headers"]["x-api-key"] == "k1"

    def test_a_refreshed_header_applies_to_the_next_request(self, proxy):
        port = proxy.upstream("localhost")
        rules = _rules("localhost", Authorization="Bearer OLD")
        _token, env = ep.register(rules)
        assert proxy.fetch(env, f"https://localhost:{port}/")["headers"]["authorization"] == "Bearer OLD"
        rules["localhost"][0]["transform"]["headers"]["Authorization"] = "Bearer NEW"
        assert proxy.fetch(env, f"https://localhost:{port}/")["headers"]["authorization"] == "Bearer NEW"

    def test_other_hosts_are_tunnelled_untouched(self, proxy):
        port = proxy.upstream("127.0.0.1")
        _token, env = ep.register(_rules("localhost", Authorization="Bearer REAL"))
        got = proxy.fetch(env, f"https://127.0.0.1:{port}/", headers={"Authorization": "Bearer mine"})
        assert got["headers"]["authorization"] == "Bearer mine"

    def test_each_turn_sees_only_its_own_rules(self, proxy):
        port = proxy.upstream("localhost")
        _t1, env1 = ep.register(_rules("localhost", Authorization="Bearer ONE"))
        _t2, env2 = ep.register({})
        assert proxy.fetch(env1, f"https://localhost:{port}/")["headers"]["authorization"] == "Bearer ONE"
        assert "authorization" not in proxy.fetch(env2, f"https://localhost:{port}/")["headers"]


class TestAccess:
    def test_unknown_or_retired_token_is_refused(self, proxy):
        port = proxy.upstream("localhost")
        token, env = ep.register(_rules("localhost", Authorization="Bearer REAL"))
        bad = {"HTTPS_PROXY": env["HTTPS_PROXY"].replace(token, "wrong")}
        with pytest.raises(urllib.error.URLError, match="407"):
            proxy.fetch(bad, f"https://localhost:{port}/")
        ep.unregister(token)
        with pytest.raises(urllib.error.URLError, match="407"):
            proxy.fetch(env, f"https://localhost:{port}/")

    def test_the_hosts_own_loopback_is_refused(self, proxy):
        port = proxy.upstream("localhost")
        _token, env = ep.register(_rules("localhost", Authorization="Bearer REAL"))
        proxy.allowed["on"] = False
        with pytest.raises(urllib.error.URLError, match="403"):
            proxy.fetch(env, f"https://localhost:{port}/")

    def test_real_destination_check(self):
        import importlib
        fresh = importlib.reload(ep)
        assert fresh._destination_allowed("93.184.216.34") and fresh._destination_allowed("10.1.2.3")
        for ip in ("127.0.0.1", "::1", "169.254.169.254", "0.0.0.0"):
            assert not fresh._destination_allowed(ip), ip
        assert fresh._injects_on(443) and not fresh._injects_on(8443)


class TestPieces:
    def test_ca_is_created_once_and_private(self, proxy, tmp_path):
        import os
        d = tmp_path / "workspaces" / ".egress-proxy"
        assert (os.stat(d / "ca.key").st_mode & 0o777) == 0o600
        first = ep.ca_cert_pem()
        ep._ca = None
        assert ep.ca_cert_pem() == first  # reloaded from disk, not regenerated

    def test_rewrite_head(self):
        head = (b"POST /x HTTP/1.1\r\nHost: a.com\r\nauthorization: old\r\nConnection: keep-alive\r\n"
                b"Content-Length: 2\r\n\r\n")
        out = ep._rewrite_head(head, {"Authorization": "Bearer v", "X-Bad": "a\r\nInjected: 1"}).decode()
        assert out.startswith("POST /x HTTP/1.1\r\nHost: a.com\r\nContent-Length: 2\r\n")
        assert "Authorization: Bearer v\r\n" in out and "old" not in out and "Injected" not in out
        assert out.endswith("Connection: close\r\n\r\n") and "keep-alive" not in out

    def test_env_points_the_container_at_the_host(self, proxy):
        _token, env = ep.register({})
        assert env["HTTPS_PROXY"].startswith("http://dra:") and "@host.docker.internal:" in env["HTTPS_PROXY"]
        assert env["https_proxy"] == env["HTTPS_PROXY"] and "HTTP_PROXY" not in env
