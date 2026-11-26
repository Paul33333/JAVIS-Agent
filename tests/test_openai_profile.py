"""Any OpenAI-compatible endpoint (DRA_MODEL_PROFILE=openai, config.py)."""

import json
import os
import pathlib
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
BASE = {"DRA_MODEL_PROFILE": "openai", "DRA_MODEL_BASE_URL": "http://127.0.0.1:9/v1",
        "DRA_MODEL_API_KEY": "k-generic-123456", "DRA_MODEL_NAME": "m-one, m-two"}


def _run(code, **env):
    """In a fresh process: the registry is built when config is imported."""
    clean = {k: v for k, v in os.environ.items() if not k.startswith("DRA_MODEL") and k != "DRA_SUBAGENT_MODE"}
    return subprocess.run([sys.executable, "-c", "import sys; sys.path.insert(0, %r)\n" % str(ROOT) + code],
                          env={**clean, **BASE, **env}, capture_output=True, text=True, timeout=60)


def _json(code, **env):
    r = _run("import json\nfrom core import config\nc = config.config\n" + code, **env)
    assert r.returncode == 0, r.stderr[-800:]
    return json.loads(r.stdout.strip().splitlines()[-1])


def test_the_environment_describes_the_models():
    out = _json("""print(json.dumps({
        "models": c.models_list, "main": c.model_name, "sub": c.subagent_model_name,
        "url": c.models_api["m-two"], "key": c.models_key["m-two"], "window": c.context_window_tokens["m-one"],
        "max": [c.max_tokens, c.subagent_max_tokens], "mode": c.subagent_mode, "needs_key": c.sandbox_needs_model_key,
        "on": config.thinking_kwargs("m-one", True), "off": config.thinking_kwargs("m-one", False),
        "secrets": "k-generic-123456" in config._sandbox_secret_values()}))""", DRA_MODEL_CONTEXT_WINDOW="200000")
    assert out == {"models": ["m-one", "m-two"], "main": "m-one", "sub": "m-one",
                   "url": "http://127.0.0.1:9/v1", "key": "k-generic-123456", "window": 200000,
                   "max": [16384, 16384], "mode": "host", "needs_key": False,
                   "on": {}, "off": {}, "secrets": True}


@pytest.mark.parametrize("style, off", [
    ("deepseek", {"extra_body": {"thinking": {"type": "disabled"}}}),
    ("qwen", {"extra_body": {"chat_template_kwargs": {"enable_thinking": False}}}),
])
def test_thinking_styles(style, off):
    assert _json('print(json.dumps(config.thinking_kwargs("m-one", False)))', DRA_MODEL_THINKING=style) == off


def test_reasoning_effort_is_sent_alone():
    out = _json("""print(json.dumps([config.thinking_kwargs("m-one", True, e) for e in ("high", "absurd", None)]
                   + [config.thinking_kwargs("m-one", False, "high"), config.default_reasoning_effort("m-one")]))""",
                DRA_MODEL_REASONING_EFFORTS="low,high", DRA_MODEL_REASONING_EFFORT="low")
    assert out == [{"reasoning_effort": "high"}, {}, {}, {}, "low"]


@pytest.mark.parametrize("env, says", [
    ({"DRA_MODEL_BASE_URL": ""}, "DRA_MODEL_BASE_URL"),
    ({"DRA_MODEL_API_KEY": " "}, "DRA_MODEL_API_KEY"),
    ({"DRA_MODEL_NAME": ","}, "DRA_MODEL_NAME"),
    ({"DRA_MODEL_CONTEXT_WINDOW": "128k"}, "DRA_MODEL_CONTEXT_WINDOW"),
    ({"DRA_MODEL_CONTEXT_WINDOW": "8000"}, "DRA_MODEL_CONTEXT_WINDOW"),
    ({"DRA_MODEL_MAX_TOKENS": "100000"}, "DRA_MODEL_MAX_TOKENS"),
    ({"DRA_MODEL_THINKING": "claude"}, "DRA_MODEL_THINKING"),
    ({"DRA_MODEL_REASONING_EFFORT": "high"}, "DRA_MODEL_REASONING_EFFORTS"),
    ({"DRA_MODEL_MAX_TOKENS_PARAM": "max_completion_tokens", "DRA_SUBAGENT_MODE": "sandbox"}, "DRA_SUBAGENT_MODE"),
])
def test_a_bad_setting_fails_at_boot_and_is_named(env, says):
    r = _run("from core import config", **env)
    assert r.returncode != 0 and says in r.stderr.strip().splitlines()[-1], r.stderr[-400:]


def test_another_profile_ignores_these_variables():
    out = _json('print(json.dumps([c.models_list, "m-one" in config.MODEL_SPECS]))', DRA_MODEL_PROFILE="deepseek",
                deepseek_api_keys="sk-x")
    assert out == [["deepseek-flash"], False]


@pytest.mark.parametrize("param", ["max_tokens", "max_completion_tokens"])
def test_the_output_cap_goes_out_under_the_name_the_endpoint_takes(param):
    seen = []

    class H(BaseHTTPRequestHandler):
        def do_POST(self):
            seen.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            body = json.dumps({"id": "x", "object": "chat.completion", "created": 1, "model": "m-one", "choices": [
                {"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "ok"}}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        r = _run("""
import asyncio
from agent import agent_loop
async def go():
    c = agent_loop.get_async_client("m-one")
    kw = agent_loop._build_api_kwargs("m-one", [{"role": "user", "content": "hi"}], max_tokens=500)
    await c.chat.completions.create(**kw)
    await c.with_options(max_retries=0).chat.completions.create(**kw)   # the loops' own call shape
asyncio.run(go())""", DRA_MODEL_BASE_URL=f"http://127.0.0.1:{srv.server_port}/v1",
                 DRA_MODEL_MAX_TOKENS_PARAM=param, NO_PROXY="127.0.0.1", no_proxy="127.0.0.1")
    finally:
        srv.shutdown()
    assert r.returncode == 0, r.stderr[-800:]
    other = {"max_tokens": "max_completion_tokens", "max_completion_tokens": "max_tokens"}[param]
    assert len(seen) == 2
    for body in seen:
        assert body[param] == 500 and other not in body
        assert "thinking" not in body and "chat_template_kwargs" not in body and "reasoning_effort" not in body


def test_an_unconfigured_model_names_what_to_fill_in(monkeypatch):
    """A new install's first message with an unfilled .env: the chat shows this
    text, so it names the .env entry instead of a bare 'missing key'."""
    from agent import agent_loop
    cfg = agent_loop.config   # the loop's own: other tests reload core.config
    m = cfg.model_name
    monkeypatch.setattr(agent_loop, "_async_clients", {})
    monkeypatch.setitem(cfg.models_key, m, "")
    with pytest.raises(ValueError) as e:
        agent_loop.get_async_client(m)
    assert agent_loop.MODEL_SPECS[m].api_key_env in str(e.value) and "bash start.sh" in str(e.value)
