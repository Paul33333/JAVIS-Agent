"""Turn records: the backup behind cross-turn compression. A follow-up turn's
history keeps only final answers; the earlier turns' process is rendered from
messages.segments into files the agent can grep."""

import inspect
import json
from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest_asyncio

from agent import agent_loop as al, prompts, turn_records as tr
from core import config as cfg, db as db_mod
from routers import tasks

MODEL = cfg.config.model_name


def _segments(output="row 1 value 11\nrow 2 value 22"):
    return json.dumps([
        {"type": "think", "content": "I should list the rows"},
        {"type": "tool_call", "content": "gen rows", "command": "gen rows", "toolIndex": 1},
        {"type": "tool_resp", "content": "x", "responseText": json.dumps(
            {"exit_code": 0, "stdout": output, "stderr": ""}, indent=2), "exitCode": 0, "toolIndex": 1},
        {"type": "compaction", "content": "{}"},
        {"type": "steer", "content": "also check row 2"},
        {"type": "answer", "content": "Done."},
    ])


def _user(content="q1"):
    return {"role": "user", "content": content, "created_at": "2026-11-04T01:00:00"}


def _reply(**kw):
    return {"role": "assistant", "content": "Done.", "segments": _segments(), "error": None, **kw}


class TestRender:
    def test_a_turn_has_its_whole_process(self):
        text = tr.render_records([_user(), _reply(), _user("q2")], 10 ** 6)[1]
        for part in ("q1", "I should list the rows", "$ gen rows", "also check row 2", "Done."):
            assert part in text
        assert "[exit_code] 0" in text

    def test_each_output_line_is_its_own_line(self):
        text = tr.render_records([_user(), _reply()], 10 ** 6)[1]
        assert [ln for ln in text.splitlines() if "row 2 value" in ln] == ["row 2 value 22"]

    def test_an_output_cut_when_persisted_is_still_split_into_lines(self):
        """Rows saved before 2026-11-05 had the JSON cut, so it no longer parses."""
        cut = json.dumps({"exit_code": 0, "stdout": "row 1 value 11\nrow 2 value 22\nrow 3"})[:-7] + "..."
        seg = json.dumps([{"type": "tool_resp", "content": cut, "responseText": cut}])
        text = tr.render_records([_user(), _reply(segments=seg)], 10 ** 6)[1]
        assert "row 2 value 22" in text.splitlines()

    def test_plain_output_is_left_alone(self):
        seg = json.dumps([{"type": "tool_resp", "content": "plain {text}\\nkeeps escapes"}])
        assert "plain {text}\\nkeeps escapes" in tr.render_records([_user(), _reply(segments=seg)], 10 ** 6)[1]

    def test_the_question_being_started_is_left_out(self):
        assert list(tr.render_records([_user(), _reply(), _user("now")], 10 ** 6)) == [1]
        assert tr.render_records([_user("now")], 10 ** 6) == {}

    def test_a_cancelled_turn_is_labelled_and_keeps_its_number(self):
        records = tr.render_records([_user("cancelled"), _user("q2"), _reply(), _user("now")], 10 ** 6)
        assert sorted(records) == [1, 2]
        assert "cancelled" in records[1] and "not saved" in records[1]
        assert "Done." in records[2]

    def test_a_failed_turn_is_labelled(self):
        text = tr.render_records([_user(), _reply(error="gateway down")], 10 ** 6)[1]
        assert "FAILED: gateway down" in text and "$ gen rows" in text

    def test_rows_without_segments_fall_back_to_the_answer(self):
        for segments in (None, "", "not json", '{"a": 1}'):
            text = tr.render_records([_user(), _reply(segments=segments)], 10 ** 6)[1]
            assert "### ANSWER\nDone." in text

    def test_past_the_cap_the_oldest_turns_go(self):
        rows = []
        for i in range(4):
            rows += [_user(f"q{i}"), _reply(content="a", segments=json.dumps(
                [{"type": "answer", "content": "z" * 1000}]))]
        records = tr.render_records(rows, 2500)
        assert sorted(records) == [3, 4]
        assert sum(map(len, records.values())) <= 2500

    def test_a_single_huge_turn_is_cut_not_dropped(self):
        seg = json.dumps([{"type": "answer", "content": "z" * 5000}])
        records = tr.render_records([_user(), _reply(segments=seg)], 1000)
        assert len(records[1]) == 1000

    def test_secrets_are_redacted(self, monkeypatch):
        monkeypatch.setattr(tr, "redact_secrets", lambda t: t.replace("TOPSECRET", "***"))
        text = tr.render_records([_user("use TOPSECRET"), _reply()], 10 ** 6)[1]
        assert "TOPSECRET" not in text and "use ***" in text

    def test_paths(self):
        out = tr.conversation_records([_user(), _reply(), _user("q2"), _reply()])
        assert sorted(out) == ["/tmp/dra_history/turn-1.txt", "/tmp/dra_history/turn-2.txt"]


class TestPrompt:
    def test_only_when_the_files_will_exist(self):
        with_records = prompts.get_system_prompt(has_history=True, turn_records=True)
        assert "/tmp/dra_history/turn-<N>.txt" in with_records and "grep -n" in with_records
        assert tr.RECORDS_DIR in with_records
        assert "dra_history" not in prompts.get_system_prompt(has_history=True)
        assert "dra_history" not in prompts.get_system_prompt()

    def test_needs_the_history_section(self):
        assert "dra_history" not in prompts.get_system_prompt(turn_records=True)

    def test_paragraph_is_fixed_text_before_the_workspace_listing(self):
        manifest = {"files": {"a.txt": [1, 2]}, "total_files": 1}
        p = prompts.get_system_prompt(has_history=True, turn_records=True, workspace_manifest=manifest)
        assert p.index("dra_history") < p.index("## Workspace State")

    def test_both_entry_points_pass_it(self):
        from routers import research
        assert "turn_records=bool(conv_id and request.history)" in inspect.getsource(research)
        assert "turn_records=bool(history)" in inspect.getsource(tasks._start_scheduled_run)


@pytest_asyncio.fixture
async def conv(tmp_path, monkeypatch):
    monkeypatch.setattr(db_mod, "DB_PATH", str(tmp_path / "c.db"))
    await db_mod.init_db()
    c = await db_mod.create_conversation()
    await db_mod.add_message(c["id"], "user", "q1")
    await db_mod.add_message(c["id"], "assistant", "Done.", segments=_segments())
    await db_mod.add_message(c["id"], "user", "q2")
    return c["id"]


class TestInstall:
    def _loop(self, conv_id, history):
        loop = al.AgentLoop(user_question="q2", history=history, model_name=MODEL, conversation_id=conv_id)
        sbx = MagicMock()
        loop.ctx.ensure_sandbox = AsyncMock(return_value=sbx)
        return loop, sbx

    HISTORY = [{"role": "system", "content": "S"}, {"role": "user", "content": "q1"},
               {"role": "assistant", "content": "Done."}]

    @pytest.mark.asyncio
    async def test_a_follow_up_turn_writes_the_earlier_turns(self, conv, mock_sandbox_class):
        loop, sbx = self._loop(conv, self.HISTORY)
        await loop._install_turn_records()
        (path, text), = [c.args for c in sbx.files.write.call_args_list]
        assert path == "/tmp/dra_history/turn-1.txt"
        assert "$ gen rows" in text and "row 2 value 22" in text and "q2" not in text

    @pytest.mark.asyncio
    async def test_a_first_turn_writes_nothing_and_needs_no_sandbox(self, conv, mock_sandbox_class):
        loop, sbx = self._loop(conv, [{"role": "system", "content": "S"}])
        await loop._install_turn_records()
        sbx.files.write.assert_not_called()
        loop.ctx.ensure_sandbox.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_no_conversation_writes_nothing(self, conv, mock_sandbox_class):
        loop, sbx = self._loop(None, self.HISTORY)
        await loop._install_turn_records()
        sbx.files.write.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_failure_never_stops_the_turn(self, conv, mock_sandbox_class, monkeypatch):
        loop, sbx = self._loop(conv, self.HISTORY)
        sbx.files.write.side_effect = RuntimeError("sandbox gone")
        await loop._install_turn_records()
        monkeypatch.setattr(db_mod, "get_messages", AsyncMock(side_effect=RuntimeError("db gone")))
        await loop._install_turn_records()

    def test_prepare_installs_them(self):
        assert "self._install_turn_records()" in inspect.getsource(al.AgentLoop.prepare)

    def test_records_stay_out_of_the_workspace(self):
        assert tr.RECORDS_DIR.startswith("/tmp/")
