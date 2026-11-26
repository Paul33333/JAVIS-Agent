"""The host sub-agent bridge (subagent_bridge.py) end to end on this machine:
the REAL `dra-subagent` CLI, the REAL watcher process and a real shell run the
commands, against a temp directory standing in for the sandbox's
/tmp/dra_bridge. Only the model loop (`run_subagent_host`) is faked.

What it proves: any shell form works (pipes, `$(cat …)`, scripts, `&` +
`wait`, `||`), exit codes and output flow through, requests are honoured only
for a command running now, nesting is capped, a killed `dra-subagent` (TERM or
KILL) stops its sub-agent, the CLI gives up on a silent / vanished backend, a
restarted watcher loses nothing, and the turn's end stops everything."""

import asyncio
import importlib.util
import json
import os
import signal
import subprocess
import sys
import time

import pytest
import pytest_asyncio

from agent import subagent_bridge as sb, subagent_host, subagent_trace
from core.config import config

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CLI = os.path.join(ROOT, "cli_tools", "dra_subagent.py")
WATCHER = os.path.join(ROOT, "cli_tools", "dra_bridge_watch.py")


# ── a sandbox made of local processes ─────────────────────────────────────

class _Handle:
    def __init__(self, cmd):
        self.proc = subprocess.Popen(cmd, shell=True, stdout=subprocess.PIPE, text=True,
                                     start_new_session=True)

    def wait(self, on_stdout=None, **kw):
        for line in self.proc.stdout:
            if on_stdout:
                on_stdout(line)
        self.proc.wait()

    def kill(self):
        try:
            os.killpg(self.proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        return True


class _Sbx:
    def __init__(self):
        self.handles = []
        self.commands = self
        self.files = self

    def run(self, cmd, background=False, timeout=60, envs=None):
        h = _Handle(cmd)
        self.handles.append(h)
        return h

    def write(self, path, data):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as fh:
            fh.write(data)


@pytest.fixture
def env(tmp_path, monkeypatch):
    root = tmp_path / "bridge"
    bindir = tmp_path / "bin"
    bindir.mkdir()
    shim = bindir / "dra-subagent"
    shim.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{CLI}" "$@"\n')
    shim.chmod(0o755)
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.setattr(sb, "BRIDGE_DIR", str(root))
    monkeypatch.setattr(sb, "WATCHER_PATH", WATCHER)
    monkeypatch.setattr(sb, "HEARTBEAT_SECONDS", 1)
    clean = {k: v for k, v in os.environ.items() if not k.startswith("DRA_")}

    async def run(sbx, command, timeout=600, envs=None):
        e = {**clean, **(envs or {}), "DRA_BRIDGE_DIR": str(root),
             "PATH": f"{bindir}:{clean.get('PATH', '')}"}
        proc = await asyncio.create_subprocess_shell(
            command, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            env=e, cwd=str(work), start_new_session=True)
        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout)
        except BaseException:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            raise
        return {"exit_code": proc.returncode, "stdout": out.decode(), "stderr": err.decode()}

    return {"root": root, "work": work, "run": run}


class _Fake:
    """Stands in for run_subagent_host: records calls, can be slow, can nest."""

    def __init__(self, delay=0.0, result=None, fail=False, nest=None):
        self.calls, self.cancelled, self.running, self.max_running = [], [], 0, 0
        self.delay, self.result, self.fail, self.nest = delay, result, fail, nest

    async def __call__(self, sbx, name, task, context=None, envs=None, overall_timeout=None,
                       depth=0, read_only_dirs=(), **kw):
        self.calls.append({"name": name, "task": task, "context": context, "depth": depth,
                           "link": subagent_trace.current(), "bridge": sb.current()})
        self.running += 1
        self.max_running = max(self.max_running, self.running)
        try:
            if self.fail:
                raise RuntimeError("model gateway down")
            await asyncio.sleep(self.delay)
            text = self.result or f"RESULT of {name}: {task}"
            if self.nest:
                # this sub-agent runs a command of its own, one level deeper
                r = await sb.current().run_command(sbx, self.nest(name), timeout=60, envs=envs,
                                                   level=depth + 1, run=self.runner)
                text += "\n[inner exit=%s]\n%s%s" % (r["exit_code"], r["stdout"], r["stderr"])
            return {"result": text, "tool_calls_count": 2, "execution_time": "0.1s",
                    "work_dir": f"/home/user/agents/{name}", "exit_code": 0,
                    "token_usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15,
                                    "cached_tokens": 0}}
        except asyncio.CancelledError:
            self.cancelled.append(name)
            raise
        finally:
            self.running -= 1


@pytest_asyncio.fixture
async def bridge(env, monkeypatch):
    b = sb.SubagentBridge(active=True)
    sbx = _Sbx()

    def install(fake):
        fake.runner = env["run"]
        monkeypatch.setattr(subagent_host, "run_subagent_host", fake)
        return fake

    async def cmd(command, level=0, link=None, timeout=120):
        return await sb.using(b, lambda: b.run_command(
            sbx, command, timeout=timeout, envs={"TZ": "UTC"}, level=level,
            link=link, run=env["run"]))

    yield {"b": b, "sbx": sbx, "install": install, "cmd": cmd, **env}
    await b.shutdown()
    for h in sbx.handles:          # killed by shutdown (reaped a moment later)
        try:
            h.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            raise AssertionError("the watcher outlived the turn")


# ── shell forms the old parser could not take ─────────────────────────────

class TestAnyShellForm:
    @pytest.mark.asyncio
    async def test_pipe_and_command_substitution(self, bridge):
        fake = bridge["install"](_Fake())
        (bridge["work"] / "task.txt").write_text("research the EU market")
        r = await bridge["cmd"]('dra-subagent alpha --task "$(cat task.txt)" 2>&1 | tail -n 20')
        assert r["exit_code"] == 0, r
        assert "=== Sub-Agent: alpha ===" in r["stdout"]
        assert "RESULT of alpha: research the EU market" in r["stdout"]
        assert fake.calls[0]["task"] == "research the EU market"
        assert r["token_usage"]["total_tokens"] == 15        # counted once, by the backend

    @pytest.mark.asyncio
    async def test_script_empty_arg_json_and_redirect(self, bridge):
        fake = bridge["install"](_Fake())
        (bridge["work"] / "go.sh").write_text('dra-subagent "beta" --task "t" --context "" --output json > out.json\n')
        r = await bridge["cmd"]("bash go.sh && python3 -c \"import json;print(json.load(open('out.json'))['result'])\"")
        assert r["exit_code"] == 0, r
        assert r["stdout"].strip() == "RESULT of beta: t"
        assert fake.calls[0]["context"] is None

    @pytest.mark.asyncio
    async def test_parallel_with_wait(self, bridge):
        fake = bridge["install"](_Fake(delay=1.5))
        t0 = time.time()
        r = await bridge["cmd"]('dra-subagent a --task x > a.txt & dra-subagent b --task y > b.txt & wait; cat a.txt b.txt')
        assert r["exit_code"] == 0, r
        assert "RESULT of a: x" in r["stdout"] and "RESULT of b: y" in r["stdout"]
        assert fake.max_running == 2 and time.time() - t0 < 6

    @pytest.mark.asyncio
    async def test_failure_is_a_failed_command(self, bridge):
        bridge["install"](_Fake(fail=True))
        r = await bridge["cmd"]('dra-subagent a --task x || echo FALLBACK')
        assert "FALLBACK" in r["stdout"]
        assert "SubAgent execution error: model gateway down" in r["stdout"]


# ── who may ask, and how deep ─────────────────────────────────────────────

class TestOwnership:
    @pytest.mark.asyncio
    async def test_a_forged_token_is_refused(self, bridge):
        fake = bridge["install"](_Fake())
        r = await bridge["cmd"]('DRA_BRIDGE_TOKEN=forged dra-subagent a --task x; echo "rc=$?"')
        assert "rc=2" in r["stdout"] and "does not belong to a command" in r["stderr"]
        assert fake.calls == []

    @pytest.mark.asyncio
    async def test_owner_context_reaches_the_subagent(self, bridge):
        fake = bridge["install"](_Fake())
        hub = subagent_trace.TraceHub()
        hub.enabled = True
        link = hub.link(4)
        await bridge["cmd"]("dra-subagent a --task x", level=1, link=link)
        call = fake.calls[0]
        assert call["depth"] == 1 and call["link"] is link and call["bridge"] is bridge["b"]

    @pytest.mark.asyncio
    async def test_nesting_is_capped_at_the_backend(self, bridge):
        """Each level runs a command one level deeper; the backend refuses
        level cap+1 — whatever level the request claims."""
        bridge["install"](_Fake(nest=lambda name: f'dra-subagent {name}x --task deeper'))
        r = await bridge["cmd"]("dra-subagent L --task top")
        out = r["stdout"]
        assert "RESULT of Lxx: deeper" in out                      # level 3 ran
        assert f"would be level {config.subagent_max_depth + 1}" in out   # level 4 refused
        assert "[inner exit=3]" in out


# ── cancellation and a missing / vanished backend ─────────────────────────

class TestCancel:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("sig", ["TERM", "KILL"])
    async def test_killed_cli_stops_its_subagent(self, bridge, sig):
        """TERM: the CLI drops a cancel flag the watcher reports at once.
        KILL: it cannot — the sub-agent stops when its command ends."""
        fake = bridge["install"](_Fake(delay=60))
        t0 = time.time()
        r = await bridge["cmd"](f'dra-subagent slow --task x & p=$!; sleep 2; kill -{sig} $p; wait $p; echo "rc=$?"')
        assert fake.cancelled == ["slow"], r
        assert time.time() - t0 < 15
        assert f"rc={128 + getattr(signal, 'SIG' + sig)}" in r["stdout"]

    @pytest.mark.asyncio
    async def test_an_orphaned_cli_is_answered_cancelled(self, bridge):
        """The command ends but its dra-subagent lives on (an e2b timeout only
        drops the connection): it is answered `cancelled` and exits."""
        fake = bridge["install"](_Fake(delay=60))
        out = bridge["work"] / "orphan.txt"
        await bridge["cmd"]('nohup dra-subagent slow --task x > orphan.txt 2>&1 & echo "$?" > rc.txt; sleep 2')
        for _ in range(40):
            if out.exists() and "cancelled" in out.read_text():
                break
            await asyncio.sleep(0.25)
        assert "cancelled" in out.read_text() and fake.cancelled == ["slow"]

    @pytest.mark.asyncio
    async def test_shutdown_stops_everything(self, bridge):
        fake = bridge["install"](_Fake(delay=60))
        task = asyncio.ensure_future(bridge["cmd"]("dra-subagent slow --task x"))
        for _ in range(40):
            if fake.calls:
                break
            await asyncio.sleep(0.25)
        await bridge["b"].shutdown()
        assert fake.cancelled == ["slow"]
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.fixture(scope="module")
def cli():
    spec = importlib.util.spec_from_file_location("dra_subagent_cli_bridge", CLI)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["dra_subagent_cli_bridge"] = mod
    spec.loader.exec_module(mod)
    return mod


class TestCliWaits:
    def test_nobody_listening(self, cli, tmp_path):
        t0 = time.time()
        r = cli.bridge_request({"token": "t", "name": "a", "task": "x"}, root=str(tmp_path),
                               poll=0.05, ack_timeout=0.3)
        assert r["exit_code"] == 1 and "did not pick up" in r["stderr"] and time.time() - t0 < 3
        assert os.listdir(tmp_path / "req") == []           # cleaned up

    def test_backend_vanished(self, cli, tmp_path):
        """Acknowledged, then the heartbeat stops: give up, don't wait out the budget."""
        import threading

        def backend():
            for _ in range(100):
                reqs = os.listdir(tmp_path / "req") if (tmp_path / "req").exists() else []
                if reqs:
                    rid = reqs[0][:-5]
                    (tmp_path / "hb").write_text("1")
                    os.utime(tmp_path / "hb", (time.time() - 100, time.time() - 100))
                    (tmp_path / "ack" / rid).write_text("1")
                    return
                time.sleep(0.02)
        threading.Thread(target=backend).start()
        r = cli.bridge_request({"token": "t"}, root=str(tmp_path), poll=0.05, stale=1)
        assert r["exit_code"] == 1 and "lost contact" in r["stderr"]


class TestWatcherAndProtocol:
    def test_restart_reports_pending_again_and_backend_dedupes(self, tmp_path, monkeypatch):
        spec = importlib.util.spec_from_file_location("dra_bridge_watch_t", WATCHER)
        w = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(w)
        (tmp_path / "req").mkdir()
        (tmp_path / "req" / "aa11bb22.json").write_text(json.dumps({"id": "aa11bb22", "token": "x"}))
        (tmp_path / "req" / "cc33dd44.json.tmp").write_text("{half")   # still being written
        lines = []
        monkeypatch.setattr(w, "_emit", lines.append)
        w.scan(str(tmp_path), set())
        w.scan(str(tmp_path), set())                                     # a restarted watcher
        assert lines == [{"req": {"id": "aa11bb22", "token": "x"}}] * 2

    @pytest.mark.asyncio
    async def test_backend_serves_a_request_once(self, monkeypatch):
        b = sb.SubagentBridge(active=True)
        served = []

        async def fake_answer(rid, *a):
            served.append(rid)
        monkeypatch.setattr(b, "_answer", fake_answer)
        line = json.dumps({"req": {"id": "aa11bb22", "token": "nobody"}})
        b._on_lines([line, line])
        b._on_lines([line])
        await asyncio.sleep(0.05)
        assert served == ["aa11bb22"]

    def test_drift_guards(self, cli):
        assert (cli.BRIDGE_ACK_TIMEOUT, cli.BRIDGE_HEARTBEAT_STALE) == (sb.ACK_TIMEOUT, sb.HEARTBEAT_STALE)
        assert sb.HEARTBEAT_SECONDS * 3 < sb.HEARTBEAT_STALE
        assert sb.BRIDGE_DIR == "/tmp/dra_bridge" and sb.WATCHER_PATH.endswith("/dra_bridge_watch.py")
        from sandbox import sandbox_manager
        assert "dra_bridge_watch.py" in sandbox_manager.cli_files_for_sandbox()


# ── wiring ────────────────────────────────────────────────────────────────

class TestWiring:
    @pytest.mark.asyncio
    async def test_dispatch_uses_the_bridge_only_in_host_mode_with_one(self, monkeypatch):
        calls = []

        class _B:
            active = True

            async def run_command(self, sbx, command, **kw):
                calls.append((command, kw["level"]))
                return {"exit_code": 0, "stdout": "", "stderr": ""}

        async def plain(sbx, command, timeout=600, envs=None):
            calls.append(("plain", command))
            return {"exit_code": 0, "stdout": "", "stderr": ""}
        monkeypatch.setattr(subagent_host, "execute_bash_async", plain)
        monkeypatch.setattr(config, "subagent_mode", "host")
        cmd = 'dra-subagent a --task "$(cat f)" | tail'
        await sb.using(_B(), lambda: subagent_host.dispatch_bash(object(), cmd, depth=2))
        assert calls == [(cmd, 2)]
        monkeypatch.setattr(config, "subagent_mode", "sandbox")
        await sb.using(_B(), lambda: subagent_host.dispatch_bash(object(), "ls"))
        assert calls[-1] == ("plain", "ls")

    def test_bridge_is_on_in_host_mode_only(self, monkeypatch):
        monkeypatch.setattr(config, "subagent_bridge", True)
        monkeypatch.setattr(config, "subagent_mode", "host")
        assert sb.SubagentBridge().active
        monkeypatch.setattr(config, "subagent_mode", "sandbox")
        assert not sb.SubagentBridge().active
        monkeypatch.setattr(config, "subagent_mode", "host")
        monkeypatch.setattr(config, "subagent_bridge", False)
        assert not sb.SubagentBridge().active

    @pytest.mark.asyncio
    async def test_an_inactive_bridge_is_never_current(self):
        seen = []

        async def probe():
            seen.append(sb.current())
        await sb.using(sb.SubagentBridge(active=False), probe)
        assert seen == [None]
