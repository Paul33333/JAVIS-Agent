"""Live sub-agent trajectories (subagent_trace.py): the event schema and its
validation, the in-sandbox CLI's trace file, the host-mode loop's events, the
sandbox file tailer, the main loop's streaming + persistence, and the
owner-scoped endpoint."""

import asyncio
import importlib.util
import json
import os
import sys
from unittest.mock import AsyncMock, MagicMock

import pytest

from agent import agent_loop, subagent_host, subagent_trace as st
from core.config import config

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@pytest.fixture(scope="module")
def cli():
    spec = importlib.util.spec_from_file_location(
        "dra_subagent_cli_trace", os.path.join(ROOT, "cli_tools", "dra_subagent.py"))
    mod = importlib.util.module_from_spec(spec)
    sys.modules["dra_subagent_cli_trace"] = mod
    spec.loader.exec_module(mod)
    return mod


def _hub():
    hub = st.TraceHub()
    hub.enabled = True
    return hub


def _ev(agent="a1", seq=0, kind="start", **kw):
    return {"agent": agent, "seq": seq, "kind": kind, "ts": 100.0 + seq, **kw}


# ── schema ───────────────────────────────────────────────────────────────

class TestNormalize:
    @pytest.mark.parametrize("raw", [
        None, "x", [], {"agent": "a1", "seq": 0},                     # no kind
        _ev(kind="nope"), _ev(agent="../x"), _ev(seq=-1), _ev(seq=True),
        {"agent": "a1", "seq": "0", "kind": "start"},
    ])
    def test_rejects_malformed(self, raw):
        assert st.normalize(raw) is None

    def test_keeps_only_known_fields_and_clips(self):
        ev = st.normalize(_ev(kind="result", call="c1", exit_code=2,
                              stdout="x" * 50_000, stderr="", duration=1.234,
                              evil="<script>"))
        assert set(ev) == {"agent", "seq", "kind", "ts", "call", "exit_code",
                           "stdout", "stderr", "duration"}
        assert len(ev["stdout"]) <= st.STDOUT_MAX and "chars omitted" in ev["stdout"]
        assert ev["exit_code"] == 2 and ev["duration"] == 1.23

    def test_clip_keeps_head_and_tail(self):
        s = "HEAD" + "m" * 10_000 + "TAIL"
        out = st.clip(s, 500)
        assert out.startswith("HEAD") and out.endswith("TAIL") and len(out) <= 500

    def test_redacts_secrets(self):
        from core import config as cfg
        cfg.register_runtime_secret("sk-trace-secret-0123456789")
        try:
            ev = st.normalize(_ev(kind="tool", call="c", command="curl -H 'k: sk-trace-secret-0123456789'"))
            assert "sk-trace-secret-0123456789" not in ev["command"]
        finally:
            cfg.unregister_runtime_secret("sk-trace-secret-0123456789")

    def test_unknown_end_status_becomes_done(self):
        assert st.normalize(_ev(kind="end", status="pwned"))["status"] == "done"

    def test_lean_mode_cuts_big_fields(self):
        ev = st.normalize(_ev(kind="text", text="t" * 3000), lean=True)
        assert len(ev["text"]) <= st.LEAN_MAX


class TestTrace:
    def test_dedupes_folds_and_summarizes(self):
        hub = _hub()
        t = hub.trace_for(3)
        assert t.add(_ev(seq=0, name="market", task="t"))
        assert not t.add(_ev(seq=0, name="market", task="t"))   # replayed by the final read
        t.add(_ev(seq=1, kind="tool", call="c1", command="dra-search x"))
        t.add(_ev(agent="kid", seq=0, name="child", parent="a1", parent_call="c1"))
        t.add(_ev(seq=2, kind="end", status="done", tool_calls=1, elapsed=3, result="ok"))
        assert [a["name"] for a in t.summary()] == ["market"]    # children are not top-level
        assert t.summary()[0]["status"] == "done" and t.summary()[0]["tool_calls"] == 1
        assert t.agents["kid"]["status"] == "running" and t.running()

    def test_close_open_only_touches_given_agents(self):
        t = _hub().trace_for(1)
        t.add(_ev(agent="x", seq=0, name="x"))
        t.add(_ev(agent="y", seq=0, name="y"))
        t.close_open({"x"})
        assert t.agents["x"]["status"] == "stopped" and t.agents["y"]["status"] == "running"
        t.close_open()
        assert not t.running()

    def test_event_cap_keeps_start_and_end(self, monkeypatch):
        monkeypatch.setattr(st, "MAX_EVENTS", 3)
        t = _hub().trace_for(1)
        t.add(_ev(seq=0))
        for i in range(1, 6):
            t.add(_ev(seq=i, kind="text", text="x"))
        t.add(_ev(seq=9, kind="end", status="done"))
        assert [e["kind"] for e in t.events] == ["start", "text", "text", "end"]


class TestHub:
    def test_disabled_hub_gives_no_link(self):
        hub = st.TraceHub()
        assert hub.link(1) is None
        hub.enabled = True
        assert hub.link(None) is None and hub.link(1).tool_index == 1

    def test_take_events_groups_per_trace_and_annotate(self):
        hub = _hub()
        hub.trace_for(1).add(_ev(seq=0, name="a"))
        hub.trace_for(2).add(_ev(agent="b", seq=0, name="b"))
        hub.trace_for(1).add(_ev(seq=1, kind="text", text="hi"))
        assert hub.changed.is_set()
        out = {p["tool_index"]: p for p in hub.take_events()}
        assert [e["kind"] for e in out[1]["events"]] == ["start", "text"]
        assert out[2]["trace_id"] == hub.trace_for(2).id
        assert hub.take_events() == []
        segs = [{"type": "tool_call", "toolIndex": 1}, {"type": "tool_resp", "toolIndex": 1},
                {"type": "tool_call", "toolIndex": 7}]
        hub.annotate(segs)
        assert segs[0]["traceId"] == hub.trace_for(1).id and segs[0]["subagents"][0]["name"] == "a"
        assert "traceId" not in segs[1] and "traceId" not in segs[2]

    @pytest.mark.asyncio
    async def test_link_rides_the_context(self):
        hub = _hub()
        link = hub.link(4)
        seen = []

        async def probe():
            seen.append(st.current())
            await asyncio.sleep(0)
            return "r"

        assert await st.under(link, probe) == "r"
        assert seen == [link] and st.current() is None


# ── the in-sandbox CLI writes the file ───────────────────────────────────

def _lines(path):
    with open(path) as fh:
        return [json.loads(line) for line in fh if line.strip()]


class TestCliTracer:
    def test_caps_and_clip_match_the_host(self, cli):
        assert (cli.TRACE_TASK_MAX, cli.TRACE_TEXT_MAX, cli.TRACE_COMMAND_MAX,
                cli.TRACE_STDOUT_MAX, cli.TRACE_STDERR_MAX, cli.TRACE_RESULT_MAX) == (
            st.TASK_MAX, st.TEXT_MAX, st.COMMAND_MAX, st.STDOUT_MAX, st.STDERR_MAX, st.RESULT_MAX)
        for s, n in [("x" * 9000, 4000), ("abc", 10), ("é" * 5000, 3000), ("y" * 50, 40)]:
            assert cli.trace_clip(s, n) == st.clip(s, n)

    def test_no_file_no_writes(self, cli, monkeypatch):
        monkeypatch.delenv("DRA_TRACE_FILE", raising=False)
        t = cli._Tracer("w", "task")
        t.text(1, "hello")
        assert t.child_env("c1") is None and t.exec_kwargs("c1") == {}

    def test_writes_events_with_parent(self, cli, monkeypatch, tmp_path):
        path = tmp_path / "t" / "trace.jsonl"
        monkeypatch.setenv("DRA_TRACE_FILE", str(path))
        monkeypatch.setenv("DRA_TRACE_PARENT", "parent1")
        monkeypatch.setenv("DRA_TRACE_CALL", "call9")
        t = cli._Tracer("w", "task")
        t.text(1, "  ")                     # blank text is not a step
        t.tool("c1", "execute_bash", "ls")
        t.result("c1", {"exit_code": 0, "stdout": "a\n"}, 0.5)
        t.end("done", 1, "result")
        t.end("error", 1, "again")          # once only
        evs = _lines(path)
        assert [e["kind"] for e in evs] == ["start", "tool", "result", "end"]
        assert [e["seq"] for e in evs] == [0, 1, 2, 3]
        assert evs[0]["parent"] == "parent1" and evs[0]["parent_call"] == "call9"
        assert all(st.normalize(e) for e in evs)
        assert t.exec_kwargs("c2") == {"extra_env": {"DRA_TRACE_PARENT": t.id, "DRA_TRACE_CALL": "c2"}}

    def test_loop_reports_every_step(self, cli, monkeypatch, tmp_path):
        import openai
        path = tmp_path / "trace.jsonl"
        monkeypatch.setenv("DRA_TRACE_FILE", str(path))
        monkeypatch.delenv("DRA_TRACE_PARENT", raising=False)
        monkeypatch.delenv("DRA_TRACE_CALL", raising=False)
        calls = [("c0", {"command": "dra-search x"}), ("c1", {"command": "ls"})]
        tcs = [type("TC", (), {"id": cid, "function": type("F", (), {
            "name": "execute_bash", "arguments": json.dumps(a)})})() for cid, a in calls]
        rounds = iter([("Searching first.", tcs), ("All done.", None)])

        class _Client:
            def __init__(self, **kw):
                def create(**kw):
                    content, tc = next(rounds)
                    msg = type("M", (), {"role": "assistant", "content": content, "tool_calls": tc})()
                    return type("R", (), {"choices": [type("C", (), {"message": msg})()], "usage": None})()
                self.chat = type("Ch", (), {"completions": type("Co", (), {"create": staticmethod(create)})()})()

        envs = []

        def bash(cmd, timeout=600, extra_env=None):
            envs.append(extra_env)
            return {"exit_code": 0, "stdout": f"out:{cmd}", "stderr": ""}

        monkeypatch.setattr(openai, "OpenAI", _Client)
        monkeypatch.setenv("DRA_SUBAGENT_API_KEY", "k")
        monkeypatch.setenv("DRA_DEADLINE", "")
        monkeypatch.setattr(cli, "_allocate_work_dir", lambda name: str(tmp_path))
        monkeypatch.setattr(cli, "_read_todo", lambda: "")
        monkeypatch.setattr(cli, "_save_subagent_log", lambda **kw: None)
        monkeypatch.setattr(cli, "execute_bash_local", bash)

        res = cli.run_subagent("scout", "find things", overall_timeout=60)
        assert res["result"] == "All done."
        evs = _lines(path)
        kinds = [e["kind"] for e in evs]
        assert kinds[0] == "start" and kinds[-1] == "end"
        assert kinds.count("tool") == 2 and kinds.count("result") == 2
        assert next(e for e in evs if e["kind"] == "text")["text"] == "Searching first."
        assert {e["call"] for e in evs if e["kind"] == "result"} == {"c0", "c1"}
        assert evs[-1]["status"] == "done" and evs[-1]["result"] == "All done."
        # each command learns who started it (a nested sub-agent hangs there)
        aid = evs[0]["agent"]
        assert {e["DRA_TRACE_CALL"] for e in envs} == {"c0", "c1"}
        assert all(e["DRA_TRACE_PARENT"] == aid for e in envs)


# ── host sub-agent mode emits the same events ─────────────────────────────

def _host_client(rounds):
    def _resp(content=None, tool_calls=None):
        msg = MagicMock()
        msg.role, msg.content, msg.tool_calls = "assistant", content, tool_calls
        r = MagicMock()
        r.choices = [MagicMock(message=msg)]
        r.usage = None
        return r

    def _tc(cid, cmd):
        tc = MagicMock()
        tc.id, tc.type = cid, "function"
        tc.function.name, tc.function.arguments = "execute_bash", json.dumps({"command": cmd})
        return tc

    client = MagicMock()
    client.chat.completions.create = AsyncMock(side_effect=[
        _resp(content=text, tool_calls=[_tc(c, cmd) for c, cmd in tcs] if tcs else None)
        for text, tcs in rounds])
    client.with_options.return_value = client
    return client


class TestHostMode:
    @pytest.mark.asyncio
    async def test_steps_and_nested_parent(self, monkeypatch):
        client = _host_client([("Looking.", [("c0", "ls"), ("c1", "pwd")]), ("Done.", None)])
        monkeypatch.setattr(agent_loop, "get_async_client", lambda model: client)
        monkeypatch.setattr(subagent_host, "execute_bash_async",
                            AsyncMock(return_value={"exit_code": 0, "stdout": "", "stderr": ""}))
        links = []

        async def bash(sbx, cmd, timeout=600, envs=None, **kw):
            links.append(st.current())
            return {"exit_code": 0, "stdout": f"out:{cmd}", "stderr": ""}
        monkeypatch.setattr(subagent_host, "dispatch_bash", bash)

        hub = _hub()
        res = await st.under(hub.link(5), lambda: subagent_host.run_subagent_host(
            MagicMock(), "scout", "task"))
        assert res["result"] == "Done." and "_trace_status" not in res
        t = hub.trace_for(5)
        kinds = [e["kind"] for e in t.events]
        assert kinds == ["start", "text", "tool", "tool", "result", "result", "end"]
        assert t.events[-1]["status"] == "done" and t.events[-1]["tool_calls"] == 2
        # a nested sub-agent started by c0 / c1 would hang under this agent + call
        aid = t.events[0]["agent"]
        assert {(l.tool_index, l.parent, l.parent_call) for l in links} == {
            (5, aid, "c0"), (5, aid, "c1")}

    @pytest.mark.asyncio
    async def test_crash_still_ends_the_agent(self, monkeypatch):
        async def boom(*a, **kw):
            raise RuntimeError("sandbox gone")
        monkeypatch.setattr(subagent_host, "_run_subagent_host", boom)
        hub = _hub()
        with pytest.raises(RuntimeError):
            await st.under(hub.link(1), lambda: subagent_host.run_subagent_host(MagicMock(), "w", "t"))
        assert hub.trace_for(1).events[-1]["status"] == "error"

    @pytest.mark.asyncio
    async def test_no_link_no_events(self, monkeypatch):
        client = _host_client([("Done.", None)])
        monkeypatch.setattr(agent_loop, "get_async_client", lambda model: client)
        monkeypatch.setattr(subagent_host, "execute_bash_async",
                            AsyncMock(return_value={"exit_code": 0, "stdout": "", "stderr": ""}))
        res = await subagent_host.run_subagent_host(MagicMock(), "w", "t")
        assert res["result"] == "Done."


# ── sandbox mode: the host follows the file ───────────────────────────────

class _FakeHandle:
    def __init__(self, lines):
        self.lines, self.killed = lines, False

    def wait(self, on_stdout=None, **kw):
        # a chunk boundary in the middle of a line must not break it
        blob = "".join(json.dumps(e) + "\n" for e in self.lines)
        on_stdout(blob[:37])
        on_stdout(blob[37:])
        return MagicMock(exit_code=0)

    def kill(self):
        self.killed = True
        return True


class TestRunTraced:
    @pytest.mark.asyncio
    async def test_tail_then_final_read(self):
        live = [_ev(seq=0, name="w"), _ev(seq=1, kind="tool", call="c", command="ls")]
        full = live + [_ev(seq=2, kind="result", call="c", exit_code=0),
                       _ev(agent="k", seq=0, name="killed-child")]   # never ends
        sbx = MagicMock()
        handle = _FakeHandle(live)
        sbx.commands.run.return_value = handle
        sbx.files.read.return_value = "\n".join(json.dumps(e) for e in full) + "\n{broken"
        hub = _hub()
        seen_env = {}

        async def run(envs):
            seen_env.update(envs)
            await asyncio.sleep(0.05)
            return {"exit_code": 0}

        link = hub.link(2).child("p0", "call7")
        assert await st.run_traced(sbx, link, {"A": "1"}, run) == {"exit_code": 0}
        assert seen_env["A"] == "1" and seen_env["DRA_TRACE_FILE"].startswith(st.TRACE_DIR)
        assert seen_env["DRA_TRACE_PARENT"] == "p0" and seen_env["DRA_TRACE_CALL"] == "call7"
        assert sbx.commands.run.call_args.kwargs["background"] is True
        assert handle.killed
        t = hub.trace_for(2)
        assert [(e["agent"], e["kind"]) for e in t.events][:4] == [
            ("a1", "start"), ("a1", "tool"), ("a1", "result"), ("k", "start")]
        # both agents of this command were closed: w never sent `end` either
        assert not t.running() and t.agents["k"]["status"] == "stopped"
        sbx.files.remove.assert_called_once_with(seen_env["DRA_TRACE_FILE"])

    @pytest.mark.asyncio
    async def test_tail_failure_still_reads_the_file(self):
        sbx = MagicMock()
        sbx.commands.run.side_effect = RuntimeError("no background commands")
        sbx.files.read.return_value = json.dumps(_ev(seq=0, name="w")) + "\n"
        hub = _hub()
        await st.run_traced(sbx, hub.link(1), None, AsyncMock(return_value="ok"))
        assert hub.trace_for(1).agents["a1"]["status"] == "stopped"

    @pytest.mark.asyncio
    async def test_no_link_is_a_pass_through(self):
        sbx = MagicMock()
        run = AsyncMock(return_value="r")
        assert await st.run_traced(sbx, None, None, run) == "r"
        run.assert_awaited_once_with(None)
        sbx.commands.run.assert_not_called()

    @pytest.mark.asyncio
    async def test_dispatch_traces_only_subagent_commands(self, monkeypatch):
        monkeypatch.setattr(subagent_host.config, "subagent_mode", "sandbox")
        traced = []

        async def fake_traced(sbx, link, envs, run):
            traced.append(link)
            return await run(envs)
        monkeypatch.setattr(st, "run_traced", fake_traced)
        monkeypatch.setattr(subagent_host, "execute_bash_async",
                            AsyncMock(return_value={"exit_code": 0, "stdout": "", "stderr": ""}))
        hub = _hub()
        await st.under(hub.link(1), lambda: subagent_host.dispatch_bash(MagicMock(), "ls"))
        assert traced == []
        await subagent_host.dispatch_bash(MagicMock(), "dra-subagent a --task t")
        assert traced == []                                   # no link: nobody watching
        await st.under(hub.link(1), lambda: subagent_host.dispatch_bash(
            MagicMock(), "dra-subagent a --task t > /tmp/a.txt &\nwait"))
        assert [l.tool_index for l in traced] == [1]


# ── background jobs keep their starting call's link ───────────────────────

class TestBackground:
    @pytest.mark.asyncio
    async def test_job_view_and_host_run_use_the_link(self, monkeypatch):
        from agent.background_agents import BackgroundAgents
        monkeypatch.setattr(config, "subagent_mode", "host")
        seen = []

        async def fake_host(sbx, name, task, **kw):
            seen.append(st.current())
            return {"result": "ok", "tool_calls_count": 1, "work_dir": "/w"}
        monkeypatch.setattr(subagent_host, "run_subagent_host", fake_host)
        bg = BackgroundAgents(ensure_sandbox=AsyncMock(return_value=MagicMock()),
                              envs=lambda: {}, read_only_dirs=lambda: (),
                              on_usage=lambda u: None, on_exec_result=lambda r: None)
        bg._write_result_file = AsyncMock()
        hub = _hub()
        await bg.start("scout", "t", trace_link=hub.link(8))
        await bg.jobs["scout"].runner
        assert seen[0].tool_index == 8
        assert all(v["tool_index"] == 8 for v in bg.take_events())


# ── the main loop streams, stores and annotates ───────────────────────────

class TestAgentLoopStream:
    @pytest.mark.asyncio
    async def test_stream_round_trip(self, mock_sandbox_class, mock_async_openai, monkeypatch):
        from tests.test_agent_loop import (
            _make_stream_chunk,
            _make_tool_call_stream_chunk,
            _MockStreamResponse,
            _patch_ctx,
            _sse_events,
        )

        rounds = iter([
            [_make_tool_call_stream_chunk("dra-subagent scout --task t", finish="tool_calls")],
            [_make_stream_chunk("Done.", finish_reason="stop")],
        ])
        mock_async_openai.chat.completions.create = AsyncMock(
            side_effect=lambda *a, **k: _MockStreamResponse(next(rounds)))

        async def fake_dispatch(sbx, cmd, timeout=600, envs=None, **kw):
            tr = st.AgentTracer(st.current(), "scout", "t")
            tr.tool("c1", "execute_bash", "dra-search x")
            await asyncio.sleep(0.01)      # the loop streams this step mid-command
            tr.result("c1", {"exit_code": 0, "stdout": "found"}, 0.01)
            tr.end("done", 1, "report")
            return {"exit_code": 0, "stdout": "=== Sub-Agent: scout ===", "stderr": ""}
        monkeypatch.setattr(agent_loop, "dispatch_bash", fake_dispatch)
        saved = []

        async def fake_save(tid, conv, idx, events):
            saved.append((tid, conv, idx, [e["kind"] for e in events]))
        monkeypatch.setattr("core.db.save_subagent_trace", fake_save)

        loop = agent_loop.AgentLoop(user_question="q", history=[], model_name=config.model_name,
                                    max_tool_calls=5, conversation_id="conv1")
        loop.aclient = mock_async_openai
        _patch_ctx(loop)
        events = _sse_events([ev async for ev in loop.run_stream()])

        traced = [e for e in events if e["type"] == "subagent_trace"]
        assert traced and all(e["tool_index"] == 1 for e in traced)
        kinds = [k["kind"] for e in traced for k in e["events"]]
        assert kinds == ["start", "tool", "result", "end"]
        # live steps come out BEFORE the command's own result
        order = [e["type"] for e in events]
        assert order.index("subagent_trace") < order.index("tool_resp")
        complete = next(e for e in events if e["type"] == "complete")
        call = next(s for s in complete["segments"] if s["type"] == "tool_call")
        assert call["traceId"] == traced[0]["trace_id"]
        assert call["subagents"][0]["name"] == "scout" and call["subagents"][0]["status"] == "done"
        assert saved == [(traced[0]["trace_id"], "conv1", 1, ["start", "tool", "result", "end"])]

    @pytest.mark.asyncio
    async def test_nonstream_never_traces(self, mock_sandbox_class, mock_async_openai, monkeypatch):
        loop = agent_loop.AgentLoop(user_question="q", history=[], model_name=config.model_name)
        assert loop.traces.link(1) is None


# ── storage + endpoint ────────────────────────────────────────────────────

class TestEndpoint:
    @pytest.mark.asyncio
    async def test_owner_scoped(self, tmp_path, monkeypatch):
        from fastapi import HTTPException

        from core import db as db_mod
        from routers import research
        monkeypatch.setattr(db_mod, "DB_PATH", str(tmp_path / "trace.db"))
        await db_mod.init_db()
        user = await db_mod.create_user("alice", "hash")
        conv = await db_mod.create_conversation(user_id=user["id"])
        events = [_ev(seq=0, name="w"), _ev(seq=1, kind="end", status="done")]
        await db_mod.save_subagent_trace("t1", conv["id"], 3, events)

        row = await research.get_subagent_trace_endpoint(conv["id"], "t1", (user["id"], "alice"))
        assert row == {"id": "t1", "tool_index": 3, "events": events}
        for args in [(conv["id"], "t1", ("intruder", "bob")),
                     (conv["id"], "nope", (user["id"], "alice"))]:
            with pytest.raises(HTTPException) as e:
                await research.get_subagent_trace_endpoint(*args)
            assert e.value.status_code == 404

        await db_mod.delete_conversation(conv["id"])
        assert await db_mod.get_subagent_trace(conv["id"], "t1") is None


class TestTracingNeverBreaksTheSubagent:
    """Showing the steps must never cost the sub-agent a step."""

    def test_cli_tracer_swallows_every_failure(self, cli, monkeypatch, tmp_path):
        monkeypatch.setenv("DRA_TRACE_FILE", str(tmp_path / "t.jsonl"))
        t = cli._Tracer("w", "task")
        t.result("c", None, 1.0)                      # not a dict
        t.tool("c", "execute_bash", object())         # not a string
        t.emit("text", text=object(), weird={1, 2})   # not JSON-serializable
        t.text(1, 12345)                              # .strip() on an int
        monkeypatch.setattr(cli.os, "open", lambda *a, **k: (_ for _ in ()).throw(PermissionError()))
        t.end("done", 0, "r")                         # unwritable file

    def test_cli_tracer_without_file_touches_nothing(self, cli, monkeypatch, tmp_path):
        monkeypatch.delenv("DRA_TRACE_FILE", raising=False)
        monkeypatch.chdir(tmp_path)
        t = cli._Tracer("w", "task")
        t.tool("c", "execute_bash", "ls")
        assert list(tmp_path.iterdir()) == []

    def test_model_never_sees_the_trace(self, cli, monkeypatch, tmp_path):
        """Same run with and without tracing: identical messages to the model."""
        import openai

        def run(trace_on):
            calls = [("c0", {"command": "ls"})]
            tcs = [type("TC", (), {"id": cid, "function": type("F", (), {
                "name": "execute_bash", "arguments": json.dumps(a)})})() for cid, a in calls]
            rounds = iter([("Looking.", tcs), ("Done.", None)])
            sent = []

            class _Client:
                def __init__(self, **kw):
                    def create(**kw):
                        sent.append(json.dumps(kw["messages"], sort_keys=True, default=str))
                        content, tc = next(rounds)
                        msg = type("M", (), {"role": "assistant", "content": content, "tool_calls": tc})()
                        return type("R", (), {"choices": [type("C", (), {"message": msg})()], "usage": None})()
                    self.chat = type("Ch", (), {"completions": type("Co", (), {"create": staticmethod(create)})()})()

            if trace_on:
                monkeypatch.setenv("DRA_TRACE_FILE", str(tmp_path / "t.jsonl"))
            else:
                monkeypatch.delenv("DRA_TRACE_FILE", raising=False)
            monkeypatch.setattr(openai, "OpenAI", _Client)
            monkeypatch.setenv("DRA_SUBAGENT_API_KEY", "k")
            monkeypatch.setenv("DRA_DEADLINE", "")
            monkeypatch.setattr(cli, "_allocate_work_dir", lambda name: "/w")
            monkeypatch.setattr(cli, "_read_todo", lambda: "")
            monkeypatch.setattr(cli, "_save_subagent_log", lambda **kw: None)
            monkeypatch.setattr(cli, "save_session", lambda *a, **k: None)
            monkeypatch.setattr(cli, "execute_bash_local",
                                lambda cmd, timeout=600, extra_env=None: {"exit_code": 0, "stdout": "x", "stderr": ""})
            res = cli.run_subagent("w", "task", overall_timeout=60)
            return sent, res

        off, res_off = run(False)
        on, res_on = run(True)
        # the date line of the system prompt is the same within one test run
        assert off == on
        assert (res_off["result"], res_off["tool_calls_count"]) == (res_on["result"], res_on["tool_calls_count"])
        assert (tmp_path / "t.jsonl").exists()

    def test_host_tracer_swallows_every_failure(self):
        hub = _hub()
        t = st.AgentTracer(hub.link(1), "w", "task")
        t.text(1, 12345)
        t.result("c", None, 1.0)
        t.tool("c", "execute_bash", object())
        t.end("done", 0, object())
        hub._queue = lambda *a: (_ for _ in ()).throw(RuntimeError("hub broken"))
        t.emit("text", text="x")
