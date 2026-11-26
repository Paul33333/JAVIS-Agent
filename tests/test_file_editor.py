"""edit_file — the pure edits (file_editor.py), the sandbox round trip
(sandbox_manager.edit_file_async) and the agent-loop dispatch."""

import json
from unittest.mock import AsyncMock

import pytest

from core import config as _config, config as cfg
from sandbox import sandbox_manager as sm
from shared import file_editor as fe
from shared.file_editor import EditError

# ── path resolution ──────────────────────────────────────────────────────

class TestResolvePath:
    def test_relative_and_absolute(self):
        assert fe.resolve_path("outputs/r.md") == ("/home/user/outputs/r.md", "outputs/r.md")
        assert fe.resolve_path("/home/user/a/../b.txt") == ("/home/user/b.txt", "b.txt")

    @pytest.mark.parametrize("bad", ["", "  ", None, "/etc/passwd", "../x", "/home/user"])
    def test_outside_home_or_empty_is_refused(self, bad):
        with pytest.raises(EditError):
            fe.resolve_path(bad)

    def test_managed_dirs_are_read_only_for_writes_only(self):
        # e2b's files.write ignores `chmod a-w`, so this is the only guard.
        assert fe.resolve_path("project/spec.md", ["project"])[1] == "project/spec.md"
        with pytest.raises(EditError, match="read-only"):
            fe.resolve_path("project/spec.md", ["project"], write=True)
        # only the ROOT-level dir is managed
        assert fe.resolve_path("src/project/x.py", ["project"], write=True)[1] == "src/project/x.py"


class TestDecode:
    def test_binary_and_non_utf8_and_size(self):
        with pytest.raises(EditError, match="binary"):
            fe.decode_text(b"PK\x03\x04\x00\x00", "a.zip", 100)
        with pytest.raises(EditError, match="UTF-8"):
            fe.decode_text("中文".encode("gbk"), "a.txt", 100)
        with pytest.raises(EditError, match="too large"):
            fe.decode_text(b"x" * 101, "a.txt", 100)
        assert fe.decode_text("ok 中文".encode(), "a.txt", 100) == "ok 中文"


# ── view ─────────────────────────────────────────────────────────────────

class TestView:
    TEXT = "".join(f"line {i}\n" for i in range(1, 11))

    def test_numbers_every_line(self):
        out = fe.render_view(self.TEXT, None, 10_000)
        assert out.splitlines()[0] == "     1\tline 1"
        assert out.splitlines()[-1] == "    10\tline 10"

    def test_range_and_open_end(self):
        out = fe.render_view(self.TEXT, [3, 4], 10_000)
        assert out == "     3\tline 3\n     4\tline 4"
        assert fe.render_view(self.TEXT, [9, -1], 10_000).splitlines()[-1].endswith("line 10")
        assert len(fe.render_view(self.TEXT, [9, 500], 10_000).splitlines()) == 2

    @pytest.mark.parametrize("rng", [[0, 2], [11, 12], [5, 3], [1], "1-3", [True, 2]])
    def test_bad_range(self, rng):
        with pytest.raises(EditError):
            fe.render_view(self.TEXT, rng, 10_000)

    def test_cut_at_a_line_boundary_with_a_continue_hint(self):
        out = fe.render_view(self.TEXT, None, 45)
        assert "[showing lines 1–3 of 10; view with view_range [4, -1] to continue]" in out
        assert all("\t" in l for l in out.splitlines()[:3])

    def test_empty_file_and_crlf(self):
        assert fe.render_view("", None, 100) == "(empty file)"
        assert fe.render_view("a\r\nb\r\n", None, 100) == "     1\ta\n     2\tb"


# ── str_replace / insert ─────────────────────────────────────────────────

class TestStrReplace:
    def test_unique_replace(self):
        new, count, line, n = fe.apply_str_replace("a\nb\nc\n", "b", "B1\nB2")
        assert new == "a\nB1\nB2\nc\n" and (count, line, n) == (1, 2, 2)

    def test_ambiguous_lists_lines(self):
        with pytest.raises(EditError, match=r"appears 3 times \(lines 1, 2, 4\)"):
            fe.apply_str_replace("x\nx\ny\nx\n", "x", "z")

    def test_replace_all(self):
        new, count, line, _ = fe.apply_str_replace("x\nx\ny\nx\n", "x", "z", True)
        assert new == "z\nz\ny\nz\n" and count == 3 and line == 1

    def test_not_found_hints(self):
        with pytest.raises(EditError, match="whitespace"):
            fe.apply_str_replace("  hello  \n", "\nhello\n", "x")
        with pytest.raises(EditError, match="view the file"):
            fe.apply_str_replace("abc", "zzz", "x")

    @pytest.mark.parametrize("old,new", [("", "x"), (None, "x"), ("a", "a"), ("a", 3)])
    def test_bad_arguments(self, old, new):
        with pytest.raises(EditError):
            fe.apply_str_replace("abc", old, new)

    def test_missing_new_str_deletes(self):
        assert fe.apply_str_replace("keep drop", " drop", None)[0] == "keep"

    def test_lf_old_str_matches_a_crlf_file_and_keeps_its_endings(self):
        new, *_ = fe.apply_str_replace("a\r\nb\r\nc\r\n", "a\nb", "A\nB")
        assert new == "A\r\nB\r\nc\r\n"


class TestInsert:
    def test_top_middle_end(self):
        assert fe.apply_insert("a\nb\n", 0, "x")[0] == "x\na\nb\n"
        assert fe.apply_insert("a\nb\n", 1, "x\ny\n")[0] == "a\nx\ny\nb\n"
        assert fe.apply_insert("a\nb\n", 2, "x")[0] == "a\nb\nx\n"

    def test_after_an_unterminated_last_line(self):
        assert fe.apply_insert("a\nb", 2, "x")[0] == "a\nb\nx\n"

    def test_crlf_file(self):
        assert fe.apply_insert("a\r\nb\r\n", 1, "x")[0] == "a\r\nx\r\nb\r\n"

    @pytest.mark.parametrize("line", [-1, 3, None, True, "1"])
    def test_bad_line(self, line):
        with pytest.raises(EditError):
            fe.apply_insert("a\nb\n", line, "x")

    def test_empty_new_str(self):
        with pytest.raises(EditError):
            fe.apply_insert("a\n", 0, "")


def test_snippet_shows_context_and_caps_long_edits():
    text = "".join(f"l{i}\n" for i in range(1, 201))
    out = fe.snippet(text, 50, 1).splitlines()
    assert out[0].endswith("l46") and out[-1].endswith("l54")
    long = fe.snippet(text, 10, 150).splitlines()
    assert len(long) == fe.SNIPPET_MAX_LINES + 1 and "more lines" in long[-1]


# ── display string (what the activity feed shows) ────────────────────────

class TestDisplay:
    def test_header_is_what_the_frontend_classifies_on(self):
        assert fe.display_command({"action": "view", "path": "a.md"}) == "edit_file view a.md"
        assert fe.display_command({"action": "view", "path": "a.md", "view_range": [1, 9]}) \
            == "edit_file view a.md [1, 9]"
        assert fe.display_command({"action": "create", "path": "o.md", "file_text": "# T"}) \
            == "edit_file create o.md\n# T"
        assert fe.display_command({"action": "str_replace", "path": "o.md",
                                   "old_str": "a", "new_str": "b"}) \
            == "edit_file str_replace o.md\n─── 原文 ───\na\n─── 替换为 ───\nb"

    def test_partial_arguments_only_grow(self):
        """Streaming in schema order must yield an append-only display."""
        from agent.agent_loop import _partial_edit_args
        full = json.dumps({"action": "str_replace", "path": "outputs/r.md",
                           "old_str": "旧的 \"段落\"\n第二行", "new_str": "新的段落"},
                          ensure_ascii=False)
        prev = ""
        for i in range(1, len(full) + 1):
            cur = fe.display_command(_partial_edit_args(full[:i]))
            assert cur.startswith(prev), (full[:i], prev, cur)
            prev = cur
        assert prev == fe.display_command(json.loads(full))


# ── the sandbox round trip ───────────────────────────────────────────────

class _DictSbx:
    """files.read / files.write over a dict of /home/user paths."""

    def __init__(self, files=None):
        self.store = dict(files or {})
        self.writes = []
        sbx = self

        class Files:
            def read(self, path, format="text"):
                return sbx.store[path]

            def write(self, path, data):
                sbx.writes.append(path)
                sbx.store[path] = data.encode() if isinstance(data, str) else data

        self.files = Files()


@pytest.fixture
def fake_io(monkeypatch):
    sbx = _DictSbx()
    tick = [0]

    async def _stat(_sbx, path, envs=None):
        if path in sbx.store:
            return f"{len(sbx.store[path])}|regular file"
        if any(k.startswith(path + "/") for k in sbx.store):
            return "4096|directory"
        return ""

    async def _scan(_sbx):
        tick[0] += 1
        return {p[len("/home/user/"):]: [tick[0], len(v)] for p, v in sbx.store.items()}

    # What the turn's deliverable uploader was shown (it uploads in the
    # background; the edit itself returns without waiting for any upload).
    observed = []

    monkeypatch.setattr(sm, "_raw_stat", _stat)
    monkeypatch.setattr(sm, "scan_files", _scan)
    monkeypatch.setattr(sm, "observe_deliverables", lambda _sbx, files: observed.append(files))
    sbx.observed = observed
    return sbx


class TestEditFileAsync:
    @pytest.mark.asyncio
    async def test_create_then_replace_queues_the_deliverable(self, fake_io):
        r = await sm.edit_file_async(fake_io, {"action": "create", "path": "outputs/r.md",
                                               "file_text": "# Title\n\nold para\n"})
        assert r["exit_code"] == 0 and r["stdout"] == "Created outputs/r.md (3 lines)."
        assert "generated_or_edited_files_urls" not in r  # URLs come at turn end
        assert "outputs/r.md" in r["workspace_files"]
        assert fake_io.observed == [r["workspace_files"]]

        r = await sm.edit_file_async(fake_io, {"action": "str_replace", "path": "outputs/r.md",
                                               "old_str": "old para", "new_str": "new para"})
        assert r["exit_code"] == 0
        assert fake_io.store["/home/user/outputs/r.md"] == b"# Title\n\nnew para\n"
        assert "     3\tnew para" in r["stdout"]
        assert len(fake_io.observed) == 2 and "outputs/r.md" in fake_io.observed[-1]

        r = await sm.edit_file_async(fake_io, {"action": "create", "path": "outputs/r.md",
                                               "file_text": "x"})
        assert r["stdout"] == "Overwrote outputs/r.md (1 lines)."

    @pytest.mark.asyncio
    async def test_view_does_not_scan_or_write(self, fake_io):
        fake_io.store["/home/user/notes.md"] = b"a\nb\n"
        r = await sm.edit_file_async(fake_io, {"action": "view", "path": "notes.md"})
        assert r == {"exit_code": 0, "stdout": "     1\ta\n     2\tb", "stderr": ""}
        assert fake_io.writes == [] and fake_io.observed == []

    @pytest.mark.asyncio
    async def test_failures_are_exit_1_and_change_nothing(self, fake_io):
        fake_io.store["/home/user/a.md"] = b"x\nx\n"
        fake_io.store["/home/user/dir/f"] = b""
        cases = [
            ({"action": "str_replace", "path": "a.md", "old_str": "x", "new_str": "y"}, "appears 2 times"),
            ({"action": "view", "path": "missing.md"}, "does not exist"),
            ({"action": "view", "path": "dir"}, "is a directory"),
            ({"action": "delete", "path": "a.md"}, "unknown action"),
            ({"action": "create", "path": "a.md"}, "file_text"),
            ({"action": "create", "path": "project/x.md", "file_text": "x"}, "read-only"),
        ]
        for args, msg in cases:
            r = await sm.edit_file_async(fake_io, args, read_only_dirs=["project"])
            assert r["exit_code"] == 1 and msg in r["stderr"], (args, r)
            assert "workspace_files" not in r
        assert fake_io.writes == []
        assert fake_io.store["/home/user/a.md"] == b"x\nx\n"

    @pytest.mark.asyncio
    async def test_too_large_is_refused_before_reading(self, fake_io, monkeypatch):
        monkeypatch.setattr(cfg.config, "edit_file_max_bytes", 10)
        fake_io.store["/home/user/big.log"] = b"y" * 11
        fake_io.files.read = lambda *a, **k: pytest.fail("read a file stat already refused")
        r = await sm.edit_file_async(fake_io, {"action": "view", "path": "big.log"})
        assert r["exit_code"] == 1 and "too large" in r["stderr"]

    @pytest.mark.asyncio
    async def test_view_and_snippet_are_redacted(self, fake_io):
        secret = "sk-edit-file-secret-0123456789"
        assert cfg.register_runtime_secret(secret)
        try:
            fake_io.store["/home/user/env.txt"] = f"KEY={secret}\nother\n".encode()
            r = await sm.edit_file_async(fake_io, {"action": "view", "path": "env.txt"})
            assert secret not in r["stdout"] and "other" in r["stdout"]
            r = await sm.edit_file_async(fake_io, {"action": "str_replace", "path": "env.txt",
                                                   "old_str": "other", "new_str": "changed"})
            assert r["exit_code"] == 0 and secret not in r["stdout"]
        finally:
            cfg.unregister_runtime_secret(secret)


# ── agent-loop dispatch ──────────────────────────────────────────────────

class TestAgentLoopDispatch:
    @pytest.mark.asyncio
    async def test_execute_edit_folds_files_and_renders_the_standard_shape(self, mock_sandbox_class):
        from agent.agent_loop import AgentLoop
        loop = AgentLoop(user_question="q", history=[], model_name=_config.config.model_name)
        loop.ctx.ensure_sandbox = AsyncMock()
        loop.ctx.excluded_root_dirs = ["project"]
        seen = {}

        async def _fake(sbx, args, read_only_dirs=()):
            seen["dirs"] = list(read_only_dirs)
            return {"exit_code": 0, "stdout": "Created outputs/a.md (1 lines).", "stderr": "",
                    "workspace_files": {"outputs/a.md": [1, 2], "project/p.md": [1, 2]}}

        from agent import agent_loop
        orig = agent_loop.edit_file_async
        agent_loop.edit_file_async = _fake
        try:
            out = json.loads(await loop.execute_edit({"action": "create", "path": "outputs/a.md",
                                                      "file_text": "x"}))
        finally:
            agent_loop.edit_file_async = orig
        assert out == {"exit_code": 0, "stdout": "Created outputs/a.md (1 lines).", "stderr": ""}
        assert seen["dirs"] == ["project"]
        # Deliverable URLs join files_url at turn end (_finish_deliverables).
        assert loop.files_url == {}
        assert loop._workspace_files == {"outputs/a.md": [1, 2]}  # managed dir dropped

    @pytest.mark.asyncio
    async def test_stream_round_trip(self, mock_sandbox_class, mock_async_openai):
        """An edit_file tool call streams a display string, runs execute_edit
        (never bash) and persists a tool_call segment headed `edit_file`."""
        from unittest.mock import MagicMock

        from agent.agent_loop import AgentLoop
        from tests.test_agent_loop import (
            _make_stream_chunk,
            _MockStreamResponse,
            _patch_ctx,
            _sse_events,
        )

        args = json.dumps({"action": "str_replace", "path": "outputs/r.md",
                           "old_str": "a", "new_str": "b"})

        def _tc_chunk(piece, first):
            chunk, choice, delta, tc = MagicMock(), MagicMock(), MagicMock(), MagicMock()
            delta.content, delta.reasoning_content = "", ""
            tc.index = 0
            tc.id = "call_1" if first else None
            tc.function.name = "edit_file" if first else None
            tc.function.arguments = piece
            delta.tool_calls = [tc]
            choice.delta, choice.finish_reason = delta, "tool_calls"
            chunk.choices = [choice]
            return chunk

        rounds = iter([
            [_tc_chunk(args[:20], True), _tc_chunk(args[20:], False)],
            [_make_stream_chunk("Done.", finish_reason="stop")],
        ])
        mock_async_openai.chat.completions.create = AsyncMock(
            side_effect=lambda *a, **k: _MockStreamResponse(next(rounds)))
        loop = AgentLoop(user_question="q", history=[], model_name=_config.config.model_name, max_tool_calls=5)
        loop.aclient = mock_async_openai
        _patch_ctx(loop)
        loop.execute_tool = AsyncMock(side_effect=AssertionError("edit_file must not run bash"))
        loop.execute_edit = AsyncMock(return_value=json.dumps(
            {"exit_code": 0, "stdout": "Replaced in outputs/r.md", "stderr": ""}))

        events = _sse_events([ev async for ev in loop.run_stream()])

        loop.execute_edit.assert_awaited_once_with(json.loads(args))
        deltas = "".join(e["content"] for e in events if e["type"] == "tool_call_delta")
        call = next(e for e in events if e["type"] == "tool_call")
        assert call["command"] == "edit_file str_replace outputs/r.md\n─── 原文 ───\na\n─── 替换为 ───\nb"
        assert call["command"].startswith(deltas) and deltas
        resp = next(e for e in events if e["type"] == "tool_resp")
        assert resp["exit_code"] == 0
        complete = next(e for e in events if e["type"] == "complete")
        assert complete["ok"] is True

    @pytest.mark.asyncio
    async def test_unknown_tool_is_a_json_failure(self, mock_sandbox_class):
        from agent.agent_loop import _unknown_tool_response
        out = json.loads(_unknown_tool_response("rm_rf"))
        assert out["exit_code"] == -1 and "edit_file" in out["stderr"]


def test_compaction_transcript_renders_edit_calls():
    from shared.context_compaction import _render_message
    m = {"role": "assistant", "content": "", "tool_calls": [{"function": {
        "name": "edit_file",
        "arguments": json.dumps({"action": "str_replace", "path": "o.md",
                                 "old_str": "foo", "new_str": "bar"})}}]}
    text = _render_message(m, 10_000)
    assert "$ edit_file str_replace o.md" in text and "[new_str]\nbar" in text


# ── the sub-agent's edit_file (in-sandbox, local files) ──────────────────

@pytest.fixture(scope="module")
def sub_cli():
    """The sub-agent CLI, imported by path the way the sandbox runs it."""
    import importlib.util
    import os
    import sys
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    spec = importlib.util.spec_from_file_location(
        "dra_subagent_cli_edit", os.path.join(root, "cli_tools", "dra_subagent.py"))
    mod = importlib.util.module_from_spec(spec)
    sys.modules["dra_subagent_cli_edit"] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def home(tmp_path, monkeypatch):
    """Point the shared module's /home/user at a temp dir (it is the same
    process-global module the CLI imported)."""
    monkeypatch.setattr(fe, "SANDBOX_HOME", str(tmp_path))
    return tmp_path


def _cli():
    """The sub-agent CLI module, imported by path like subagent_host does."""
    from agent import subagent_host
    return subagent_host._CLI


class TestSubagentEditFile:
    @pytest.fixture(autouse=True)
    def _host_mode(self, monkeypatch):
        """The host-loop tests here run in host sub-agent mode, whatever the
        profile; the in-sandbox CLI tests do not read the mode."""
        from agent import subagent_host
        monkeypatch.setattr(subagent_host.config, "subagent_mode", "host")

    def test_has_the_same_tool_as_the_main_agent(self, sub_cli):
        names = [t["function"]["name"] for t in sub_cli.TOOLS_DEFINITION]
        assert names == ["execute_bash", "edit_file"]
        assert sub_cli.TOOLS_DEFINITION[1] == cfg.TOOLS_DEFINITION[1]

    def test_limits_match_the_host(self, sub_cli):
        assert sub_cli.EDIT_FILE_MAX_BYTES == cfg.config.edit_file_max_bytes
        # a view must fit under this CLI's own 50K stdout trim
        assert sub_cli.EDIT_VIEW_MAX_CHARS < 50000

    def test_create_replace_insert_view(self, sub_cli, home):
        r = sub_cli.edit_file_local({"action": "create", "path": "agents/a_1/report.md",
                                     "file_text": "# R\n\n## A\nold\n"})
        assert r == {"exit_code": 0, "stdout": "Created agents/a_1/report.md (4 lines).", "stderr": ""}
        r = sub_cli.edit_file_local({"action": "str_replace", "path": f"{home}/agents/a_1/report.md",
                                     "old_str": "old", "new_str": "new"})
        assert r["exit_code"] == 0
        r = sub_cli.edit_file_local({"action": "insert", "path": "agents/a_1/report.md",
                                     "insert_line": 4, "new_str": "## B\nmore"})
        assert r["exit_code"] == 0
        assert (home / "agents/a_1/report.md").read_text() == "# R\n\n## A\nnew\n## B\nmore\n"
        r = sub_cli.edit_file_local({"action": "view", "path": "agents/a_1/report.md",
                                     "view_range": [3, 4]})
        assert r["stdout"] == "     3\t## A\n     4\tnew"

    def test_crlf_and_mode_survive(self, sub_cli, home):
        f = home / "run.sh"
        f.write_bytes(b"echo a\r\necho b\r\n")
        f.chmod(0o755)
        r = sub_cli.edit_file_local({"action": "str_replace", "path": "run.sh",
                                     "old_str": "echo a\necho b", "new_str": "echo c\necho d"})
        assert r["exit_code"] == 0
        assert f.read_bytes() == b"echo c\r\necho d\r\n"
        assert f.stat().st_mode & 0o777 == 0o755

    def test_refusals(self, sub_cli, home, monkeypatch):
        (home / "dup.md").write_text("x\nx\n")
        (home / "d").mkdir()
        (home / "bin.dat").write_bytes(b"\x00\x01")
        cases = [
            ({"action": "str_replace", "path": "dup.md", "old_str": "x", "new_str": "y"}, "appears 2 times"),
            ({"action": "view", "path": "nope.md"}, "does not exist"),
            ({"action": "view", "path": "d"}, "is a directory"),
            ({"action": "view", "path": "bin.dat"}, "binary"),
            ({"action": "view", "path": "/etc/hosts"}, "inside"),
            ({"action": "rename", "path": "dup.md"}, "unknown action"),
        ]
        for args, msg in cases:
            r = sub_cli.edit_file_local(args)
            assert r["exit_code"] == 1 and msg in r["stderr"], (args, r)
        assert sub_cli.edit_file_local(["not", "a", "dict"])["exit_code"] == 1
        assert (home / "dup.md").read_text() == "x\nx\n"

    def test_too_large_is_refused_from_stat(self, sub_cli, home, monkeypatch):
        monkeypatch.setattr(sub_cli, "EDIT_FILE_MAX_BYTES", 10)
        (home / "big.log").write_bytes(b"y" * 11)
        r = sub_cli.edit_file_local({"action": "view", "path": "big.log"})
        assert r["exit_code"] == 1 and "too large" in r["stderr"]

    @pytest.mark.skipif(__import__("os").geteuid() == 0, reason="root ignores file modes")
    def test_read_only_dirs_are_refused_by_the_os(self, sub_cli, home):
        """The project mirror is `chmod a-w`; locally that holds (unlike e2b's
        files.write), so the sub-agent needs no managed-dir list."""
        ro = home / "project"
        ro.mkdir()
        (ro / "spec.md").write_text("v1\n")
        (ro / "spec.md").chmod(0o444)
        ro.chmod(0o555)
        try:
            r = sub_cli.edit_file_local({"action": "str_replace", "path": "project/spec.md",
                                         "old_str": "v1", "new_str": "v2"})
            assert r["exit_code"] == 1 and "write failed" in r["stderr"]
            r = sub_cli.edit_file_local({"action": "create", "path": "project/new.md", "file_text": "x"})
            assert r["exit_code"] == 1
        finally:
            ro.chmod(0o755)
        assert (ro / "spec.md").read_text() == "v1\n"

    def test_without_the_module_it_degrades_to_bash(self, sub_cli, monkeypatch):
        monkeypatch.setattr(sub_cli, "_fe", None)
        r = sub_cli.edit_file_local({"action": "view", "path": "a"})
        assert r["exit_code"] == -1 and "execute_bash" in r["stderr"]

    def test_loop_dispatches_edit_file_and_teaches_it(self, sub_cli, home, monkeypatch):
        """A real run_subagent loop: the system prompt teaches edit_file, the
        model's edit_file call is executed locally (not through bash), and the
        result goes back as the tool message."""
        import openai
        calls = []

        class _Msg:
            def __init__(self, content, tool_calls=None):
                self.role, self.content, self.tool_calls = "assistant", content, tool_calls

        tc = type("TC", (), {"id": "t1", "function": type("F", (), {
            "name": "edit_file",
            "arguments": json.dumps({"action": "create", "path": "agents/w/out.md",
                                     "file_text": "# Findings\n"})})})()

        class _Resp:
            def __init__(self, msg):
                self.choices = [type("C", (), {"message": msg})()]
                self.usage = None

        class _Completions:
            def create(self, **kw):
                calls.append(kw)
                return _Resp(_Msg(None, [tc]) if len(calls) == 1 else _Msg("done"))

        class _Client:
            def __init__(self, **kw):
                self.chat = type("Ch", (), {"completions": _Completions()})()

        monkeypatch.setattr(openai, "OpenAI", _Client)
        monkeypatch.setenv("DRA_SUBAGENT_API_KEY", "k")
        monkeypatch.setenv("DRA_DEADLINE", "")
        monkeypatch.setattr(sub_cli, "_allocate_work_dir", lambda name: f"{home}/agents/w")
        monkeypatch.setattr(sub_cli, "_read_todo", lambda: "")
        monkeypatch.setattr(sub_cli, "_save_subagent_log", lambda **kw: None)
        monkeypatch.setattr(sub_cli, "execute_bash_local",
                            lambda *a, **k: pytest.fail("edit_file must not run through bash"))

        result = sub_cli.run_subagent("writer", "write it", overall_timeout=60)

        assert result["result"] == "done"
        assert (home / "agents/w/out.md").read_text() == "# Findings\n"
        system = calls[0]["messages"][0]["content"]
        assert "## Writing Files (edit_file)" in system and "cat >> " not in system
        assert [t["function"]["name"] for t in calls[0]["tools"]] == ["execute_bash", "edit_file"]
        tool_msg = next(m for m in calls[1]["messages"] if m.get("role") == "tool")
        assert json.loads(tool_msg["content"])["stdout"] == "Created agents/w/out.md (1 lines)."

    def test_host_loop_offers_the_main_agents_tool(self):
        cli = _cli()
        assert [t["function"]["name"] for t in cli.TOOLS_DEFINITION] == ["execute_bash", "edit_file"]
        assert cli.TOOLS_DEFINITION[1] == cfg.TOOLS_DEFINITION[1]

    @pytest.mark.asyncio
    async def test_host_loop_dispatches_edit_file_with_read_only_dirs(self, monkeypatch):
        """A real run_subagent_host loop: the prompt teaches edit_file, the
        model's edit_file call goes to edit_file_async (not bash) with the
        turn's managed dirs, and its file side effects bubble up."""
        from unittest.mock import MagicMock

        from agent import agent_loop, subagent_host

        def _tc(cid, name, args):
            tc = MagicMock()
            tc.id, tc.type = cid, "function"
            tc.function.name, tc.function.arguments = name, json.dumps(args)
            return tc

        def _resp(content=None, tool_calls=None):
            msg = MagicMock()
            msg.role, msg.content, msg.tool_calls = "assistant", content, tool_calls
            msg.reasoning_content = None
            msg.model_dump = lambda **kw: {"role": "assistant", "content": content}
            r = MagicMock()
            r.choices = [MagicMock(message=msg)]
            r.usage = None
            return r

        edit_args = {"action": "create", "path": "outputs/report.md", "file_text": "# R\n"}
        create = AsyncMock(side_effect=[
            _resp(tool_calls=[_tc("c1", "edit_file", edit_args)]),
            _resp(content="DONE"),
        ])
        client = MagicMock()
        client.chat.completions.create = create
        client.with_options.return_value = client
        monkeypatch.setattr(agent_loop, "get_async_client", lambda model: client)

        async def _bash(sbx, command, timeout=600, envs=None):
            return {"exit_code": 0, "stdout": "", "stderr": ""}
        monkeypatch.setattr(subagent_host, "execute_bash_async", _bash)

        seen = {}

        async def _edit(sbx, args, read_only_dirs=()):
            seen["args"], seen["dirs"] = args, set(read_only_dirs)
            return {"exit_code": 0, "stdout": "Created outputs/report.md (1 lines).", "stderr": "",
                    "workspace_files": {"outputs/report.md": [1, 4]}}
        monkeypatch.setattr(subagent_host, "edit_file_async", _edit)

        sbx = MagicMock()
        res = await subagent_host.run_subagent_host(sbx, "writer", "write it",
                                                    read_only_dirs={"project"})

        assert res["result"] == "DONE"
        # + memories/: long-term memory is the main agent's to write
        assert seen == {"args": edit_args, "dirs": {"project", "memories"}}
        # The edit's scan reaches the main loop's live tree (its deliverable
        # went to the turn's uploader directly, inside edit_file_async).
        assert res["workspace_files"] == {"outputs/report.md": [1, 4]}
        first = create.call_args_list[0].kwargs
        assert [t["function"]["name"] for t in first["tools"]] == ["execute_bash", "edit_file"]
        system = first["messages"][0]["content"]
        assert "## Writing Files (edit_file)" in system and "cat >> " not in system
        tool_msg = next(m for m in create.call_args_list[1].kwargs["messages"]
                        if m.get("role") == "tool")
        assert json.loads(tool_msg["content"])["stdout"] == "Created outputs/report.md (1 lines)."

    @pytest.mark.asyncio
    async def test_dispatch_bash_threads_read_only_dirs_to_the_sub_agent(self, monkeypatch):
        from agent import subagent_host
        seen = {}

        async def _sub(sbx, agent_name, task, context=None, envs=None,
                       overall_timeout=None, max_tool_calls=None, depth=0, read_only_dirs=()):
            seen["dirs"] = set(read_only_dirs)
            return {"result": "ok", "tool_calls_count": 0, "execution_time": "0s",
                    "work_dir": "", "exit_code": 0}
        monkeypatch.setattr(subagent_host, "run_subagent_host", _sub)

        from unittest.mock import MagicMock
        await subagent_host.dispatch_bash(MagicMock(), 'dra-subagent w --task "t"',
                                          read_only_dirs={"project"})
        assert seen["dirs"] == {"project"}


class TestShippedIntoTheSandbox:
    def test_shipped_and_installed(self):
        import os

        from sandbox.sandbox_manager import cli_files_for_sandbox, cli_tool_path
        assert "file_editor.py" in cli_files_for_sandbox()
        assert os.path.samefile(cli_tool_path("file_editor.py"), fe.__file__)
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        install = open(os.path.join(root, "cli_tools", "install.sh")).read()
        assert 'install_tool "$SCRIPT_DIR/file_editor.py" "file_editor.py"' in install

    def test_imports_with_the_stdlib_only(self, tmp_path):
        """Alone in a directory, isolated (-I): no backend module on the path."""
        import shutil
        import subprocess
        import sys
        shutil.copyfile(fe.__file__, tmp_path / "file_editor.py")
        r = subprocess.run(
            [sys.executable, "-I", "-c",
             "import sys; sys.path.insert(0, %r); import file_editor as f; "
             "print(f.EDIT_FILE_TOOL['function']['name'])" % str(tmp_path)],
            capture_output=True, text=True)
        assert r.returncode == 0, r.stderr
        assert r.stdout.strip() == "edit_file"


def test_shared_module_imports_with_the_stdlib_only(tmp_path):
    """Kept identical to main's copy, which ships it into the sandbox: alone
    in a directory, isolated (-I), no backend module on the path."""
    import shutil
    import subprocess
    import sys
    shutil.copyfile(fe.__file__, tmp_path / "file_editor.py")
    r = subprocess.run(
        [sys.executable, "-I", "-c",
         "import sys; sys.path.insert(0, %r); import file_editor as f; "
         "print(f.EDIT_FILE_TOOL['function']['name'])" % str(tmp_path)],
        capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() == "edit_file"
