"""Context compaction: compress the agent's context (brain), never its
environment (sandbox / workspace). Covers the split rules, in-place rewrite,
the deterministic fallback, the context meter, and the AgentLoop wiring."""

import json
import os
from unittest.mock import AsyncMock, MagicMock

import pytest

from core import (
    config,  # noqa: F401  — wires the host settings into context_compaction
    config as _config,
)
from shared import context_compaction as cc

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

MODEL = _config.config.model_name


def _round(i, out="x" * 50, image=False):
    content = out
    if image:
        content = [{"type": "text", "text": out},
                   {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,AAAA"}}]
    return [
        {"role": "assistant", "content": f"step {i}", "tool_calls": [
            {"id": f"c{i}", "type": "function",
             "function": {"name": "execute_bash", "arguments": json.dumps({"command": f"echo {i}"})}}]},
        {"role": "tool", "tool_call_id": f"c{i}", "content": content},
    ]


def _conv(n_rounds, **kw):
    msgs = [{"role": "system", "content": "SYS"}, {"role": "user", "content": "QUESTION"}]
    for i in range(1, n_rounds + 1):
        msgs += _round(i, **kw)
    return msgs


SUMMARY = "## 任务与约束\n调研 X。\n## 关键发现\n- 事实 A（https://a.example/1）\n" + "细节 " * 100


class TestSplit:
    def test_tail_starts_at_a_round_boundary(self):
        msgs = _conv(5)
        mid, tail = cc.plan_split(msgs, head_len=2, keep_rounds=2)
        assert mid == 2
        assert msgs[tail]["role"] == "assistant"          # no orphaned tool result
        assert len(cc.find_rounds(msgs, tail)) == 2

    def test_nothing_to_compact(self):
        assert cc.plan_split(_conv(1), head_len=2, keep_rounds=4) is None

    def test_keeps_at_least_one_round_when_few(self):
        msgs = _conv(2)
        mid, tail = cc.plan_split(msgs, head_len=2, keep_rounds=4)
        assert len(cc.find_rounds(msgs, tail)) == 1


class TestCompactMessages:
    @pytest.mark.asyncio
    async def test_rewrites_in_place_head_and_tail_verbatim(self, monkeypatch):
        monkeypatch.setattr(cc.SETTINGS, "min_gain_tokens", 0)
        msgs = _conv(6, image=True)
        head = [dict(m) for m in msgs[:2]]
        tail_before = msgs[-4:]
        ident = id(msgs)
        monkeypatch.setattr(cc, "summarize", AsyncMock(return_value=SUMMARY))

        async def env():
            return "TODO.md: - [x] a"

        res = await cc.compact_messages(MagicMock(), MODEL, msgs, head_len=2,
                                        environment=env, keep_rounds=2)
        assert res["mode"] == "summary" and res["rounds"] == 4
        assert id(msgs) == ident                              # same list object
        assert msgs[:2] == head                               # question untouched
        assert msgs[-4:] == tail_before                       # recent rounds untouched
        note = msgs[2]
        assert note["role"] == "user" and "[上下文压缩]" in note["content"]
        assert "https://a.example/1" in note["content"]       # findings kept
        assert "TODO.md: - [x] a" in note["content"]          # live environment
        assert "环境没有被压缩" in note["content"]
        assert res["after"] < res["before"]

    @pytest.mark.asyncio
    async def test_second_compaction_folds_previous_note(self, monkeypatch):
        monkeypatch.setattr(cc.SETTINGS, "min_gain_tokens", 0)
        msgs = _conv(6)
        summarize = AsyncMock(return_value=SUMMARY)
        monkeypatch.setattr(cc, "summarize", summarize)
        await cc.compact_messages(MagicMock(), "m", msgs, head_len=2, keep_rounds=2)
        msgs += _round(7) + _round(8) + _round(9)
        await cc.compact_messages(MagicMock(), "m", msgs, head_len=2, keep_rounds=2)
        notes = [m for m in msgs if m["role"] == "user" and "[上下文压缩]" in str(m["content"])]
        assert len(notes) == 1                                # folded, not stacked
        middle_2nd = summarize.call_args_list[1].args[2]
        assert "[上下文压缩]" in middle_2nd[0]["content"]     # old note was re-summarized

    @pytest.mark.asyncio
    async def test_summary_failure_falls_back_to_trimming(self, monkeypatch):
        msgs = _conv(6, out="y" * 5000, image=True)
        monkeypatch.setattr(cc, "summarize", AsyncMock(side_effect=RuntimeError("gateway down")))
        res = await cc.compact_messages(MagicMock(), "m", msgs, head_len=2, keep_rounds=2)
        assert res["mode"] == "trim"
        old_tool = msgs[3]
        assert isinstance(old_tool["content"], str) and "trimmed" in old_tool["content"]
        assert "image(s) removed" in old_tool["content"]
        assert isinstance(msgs[-1]["content"], list)          # recent images kept

    @pytest.mark.asyncio
    async def test_summarize_folds_usage_and_disables_thinking(self):
        client = MagicMock()
        resp = MagicMock()
        resp.choices = [MagicMock()]
        resp.choices[0].message.content = SUMMARY
        resp.usage = {"prompt_tokens": 1000, "completion_tokens": 200, "total_tokens": 1200}
        client.chat.completions.create = AsyncMock(return_value=resp)
        acc = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0,
               "cached_tokens": 0, "image_tokens": 0}
        seen = []

        def on_usage(a, u):
            seen.append(u)
            a["total_tokens"] += u["total_tokens"]

        out = await cc.summarize(client, MODEL, _conv(3)[2:], acc, on_usage)
        assert out == SUMMARY.strip() and acc["total_tokens"] == 1200
        assert seen and seen[0]["total_tokens"] == 1200
        kw = client.chat.completions.create.call_args.kwargs
        # The summary call is extraction, not reasoning — thinking off.
        assert kw.get("extra_body") == _config.thinking_kwargs(MODEL, False).get("extra_body")


class TestWeightAwareSplit:
    def test_bulky_newest_rounds_do_not_stay_verbatim(self):
        """Measured in production-like testing: with 'keep the last 4 rounds'
        the 50k-char outputs sat in the tail and compaction freed nothing."""
        msgs = _conv(2) + _round(3, out="B" * 60_000) + _round(4, out="B" * 60_000) + _round(5)
        mid, tail = cc.plan_split(msgs, head_len=2, keep_rounds=4, tail_budget_tokens=10_000)
        kept = msgs[tail:]
        assert cc.estimate_tokens(kept) <= 10_000         # bulk folded into the note
        assert len(cc.find_rounds(msgs, tail)) == 1       # just the small newest round

    def test_newest_round_always_kept_even_if_huge(self):
        msgs = _conv(3) + _round(4, out="B" * 200_000)
        mid, tail = cc.plan_split(msgs, head_len=2, keep_rounds=4, tail_budget_tokens=1_000)
        assert msgs[tail]["content"] == "step 4"

    @pytest.mark.asyncio
    async def test_skips_when_gain_too_small(self, monkeypatch):
        """Folding a 38-char round into a 2-3k-token note GREW the context
        (35.2k → 36.0k, measured) and cost a model call."""
        summarize = AsyncMock(return_value=SUMMARY)
        monkeypatch.setattr(cc, "summarize", summarize)
        monkeypatch.setattr(cc.SETTINGS, "min_gain_tokens", 6000)
        msgs = _conv(5)                                   # tiny rounds
        assert await cc.compact_messages(MagicMock(), "m", msgs, head_len=2) is None
        summarize.assert_not_called()


class TestCompactionRecord:
    """The returned record is the audit trail: the note the model continues
    from, plus why there is none when the summary call failed."""

    @pytest.mark.asyncio
    async def test_record_carries_the_exact_note(self, monkeypatch):
        monkeypatch.setattr(cc.SETTINGS, "min_gain_tokens", 0)
        msgs = _conv(6)
        monkeypatch.setattr(cc, "summarize", AsyncMock(return_value=SUMMARY))

        async def env():
            return "TODO.md: - [x] a"

        res = await cc.compact_messages(MagicMock(), MODEL, msgs, head_len=2,
                                        environment=env, keep_rounds=2,
                                        tail_budget_tokens=10_000)
        assert res["mode"] == "summary" and res["error"] is None
        # Byte-identical to what was put into the message list: the UI shows
        # the agent's memory, not a reconstruction of it.
        assert res["note"] == msgs[2]["content"]
        assert res["note_chars"] == len(res["note"])
        assert res["env_chars"] == len("TODO.md: - [x] a")
        assert res["rounds"] == 4 and res["tail_rounds"] == 2
        assert res["model"] == MODEL
        assert res["keep_rounds"] == 2 and res["tail_budget"] == 10_000

    @pytest.mark.asyncio
    async def test_note_is_redacted_before_being_kept(self, monkeypatch):
        # Last chokepoint: tool outputs upstream are already scrubbed, but
        # this text is persisted to the DB and rendered to the user.
        secret = "sk-test-secret-0123456789abcdef"
        monkeypatch.setattr(config, "get_secret_redactor",
                            lambda: config.SecretRedactor([secret]))
        monkeypatch.setattr(cc.SETTINGS, "min_gain_tokens", 0)
        msgs = _conv(6)
        monkeypatch.setattr(cc, "summarize",
                            AsyncMock(return_value=SUMMARY + f"\n泄漏: {secret}"))
        res = await cc.compact_messages(MagicMock(), "m", msgs, head_len=2, keep_rounds=2)
        assert secret not in res["note"]
        assert secret not in msgs[2]["content"]

    @pytest.mark.asyncio
    async def test_trim_record_says_why_there_is_no_note(self, monkeypatch):
        msgs = _conv(6, out="y" * 5000)
        monkeypatch.setattr(cc, "summarize", AsyncMock(side_effect=RuntimeError("gateway down")))
        res = await cc.compact_messages(MagicMock(), "m", msgs, head_len=2, keep_rounds=2)
        assert res["mode"] == "trim" and res["note"] == "" and res["note_chars"] == 0
        assert "gateway down" in res["error"] and "RuntimeError" in res["error"]


class TestContextMeter:
    def test_chars_per_token_is_learned_from_measurements(self):
        m = cc.ContextMeter(MODEL, 64000)
        msgs = _conv(2) + _round(3, out="english words " * 4000)   # 56k chars
        m.before_request(msgs)
        chars, _ = cc._measure(msgs)
        m.observe_usage({"prompt_tokens": chars // 4})              # provider: 4 chars/token
        assert 3.9 < m.chars_per_token < 4.1
        more = msgs + _round(4, out="x" * 40_000)
        assert m.estimate(more) - m.last_prompt_tokens < 11_000     # not the 20k a fixed 2.0 gives

    def test_measured_plus_delta_and_threshold(self):
        m = cc.ContextMeter(MODEL, 64000)
        msgs = _conv(2)
        m.before_request(msgs)
        m.observe_usage({"prompt_tokens": 150_000})
        msgs += _round(3, out="z" * 20_000)                  # ~10k tokens appended
        est = m.estimate(msgs)
        assert 159_000 < est < 162_000
        assert m.threshold() == int((cc.context_window(MODEL) - 64_000) * cc.SETTINGS.ratio)
        assert m.estimate(msgs) > 150_000

    def test_round_max_tokens_shrinks_near_the_window(self):
        m = cc.ContextMeter(MODEL, 64000)
        msgs = _conv(1)
        m.before_request(msgs)
        m.observe_usage({"prompt_tokens": 970_000})
        mt = m.round_max_tokens(msgs)
        assert mt < 64000 and 970_000 + mt <= 1_000_000

    def test_after_compaction_falls_back_to_estimate(self):
        m = cc.ContextMeter("m", 64000)
        msgs = _conv(1)
        m.before_request(msgs)
        m.observe_usage({"prompt_tokens": 200_000})
        m.after_compaction()
        assert m.estimate(msgs) < 1000


class TestArchive:
    """A summary is lossy: the folded rounds' full record is saved to a file
    and the note names it."""

    @staticmethod
    def _saver():
        saved = []

        async def save(text):
            saved.append(text)
            return f"/home/user/temp/tool_outputs/{len(saved)}.compacted.txt"

        return saved, save

    @pytest.mark.asyncio
    async def test_full_record_is_saved_and_the_note_names_it(self, monkeypatch):
        monkeypatch.setattr(cc.SETTINGS, "min_gain_tokens", 0)
        monkeypatch.setattr(cc, "summarize", AsyncMock(return_value=SUMMARY))
        # Far beyond the summary transcript's per-output cap, and it must survive.
        msgs = _conv(5, out="HEAD" + "z" * 50_000 + "ENDMARK")
        saved, save = self._saver()
        res = await cc.compact_messages(MagicMock(), MODEL, msgs, head_len=2, keep_rounds=2, archive=save)
        assert len(saved) == 1
        assert saved[0].count("ENDMARK") == 3 and len(saved[0]) > 150_000  # nothing cut
        assert "$ echo 1" in saved[0] and "step 1" in saved[0]             # commands and narration too
        assert "QUESTION" not in saved[0] and "$ echo 5" not in saved[0]   # only what was folded
        assert res["archive"] == "/home/user/temp/tool_outputs/1.compacted.txt"
        assert "/home/user/temp/tool_outputs/1.compacted.txt" in msgs[2]["content"]
        assert "grep -n" in msgs[2]["content"]

    @pytest.mark.asyncio
    async def test_a_failed_save_only_drops_the_path(self, monkeypatch):
        monkeypatch.setattr(cc.SETTINGS, "min_gain_tokens", 0)
        monkeypatch.setattr(cc, "summarize", AsyncMock(return_value=SUMMARY))
        msgs = _conv(5)

        async def broken(text):
            raise OSError("sandbox gone")

        res = await cc.compact_messages(MagicMock(), MODEL, msgs, head_len=2, keep_rounds=2, archive=broken)
        assert res["mode"] == "summary" and res["archive"] is None
        assert "完整记录" not in msgs[2]["content"] and "原始记录已移出上下文" in msgs[2]["content"]

    @pytest.mark.asyncio
    async def test_no_archive_means_no_path_in_the_note(self, monkeypatch):
        monkeypatch.setattr(cc.SETTINGS, "min_gain_tokens", 0)
        monkeypatch.setattr(cc, "summarize", AsyncMock(return_value=SUMMARY))
        msgs = _conv(5)
        res = await cc.compact_messages(MagicMock(), MODEL, msgs, head_len=2, keep_rounds=2)
        assert res["archive"] is None and "完整记录" not in msgs[2]["content"]

    @pytest.mark.asyncio
    async def test_a_later_record_leads_back_to_the_earlier_one(self, monkeypatch):
        monkeypatch.setattr(cc.SETTINGS, "min_gain_tokens", 0)
        monkeypatch.setattr(cc, "summarize", AsyncMock(return_value=SUMMARY))
        msgs = _conv(5)
        saved, save = self._saver()
        await cc.compact_messages(MagicMock(), MODEL, msgs, head_len=2, keep_rounds=2, archive=save)
        msgs += _round(6) + _round(7) + _round(8)
        await cc.compact_messages(MagicMock(), MODEL, msgs, head_len=2, keep_rounds=2, archive=save)
        assert "1.compacted.txt" in saved[1]                       # via the folded earlier note
        assert "2.compacted.txt" in msgs[2]["content"]

    @pytest.mark.asyncio
    async def test_trim_fallback_names_the_record_where_it_cut(self, monkeypatch):
        monkeypatch.setattr(cc, "summarize", AsyncMock(side_effect=RuntimeError("gateway down")))
        msgs = _conv(6, out="y" * 5000, image=True)
        saved, save = self._saver()
        res = await cc.compact_messages(MagicMock(), MODEL, msgs, head_len=2, keep_rounds=2, archive=save)
        assert res["mode"] == "trim" and len(saved) == 1 and "y" * 5000 in saved[0]
        assert "image(s) not shown" in saved[0]
        assert "full record: /home/user/temp/tool_outputs/1.compacted.txt" in msgs[3]["content"]

    @pytest.mark.asyncio
    async def test_record_goes_through_the_redactor(self, monkeypatch):
        monkeypatch.setattr(cc.SETTINGS, "min_gain_tokens", 0)
        monkeypatch.setattr(cc, "summarize", AsyncMock(return_value=SUMMARY))
        monkeypatch.setattr(cc, "_redact", lambda t: t.replace("TOPSECRET", "***"))
        msgs = _conv(5, out="key=TOPSECRET")
        saved, save = self._saver()
        await cc.compact_messages(MagicMock(), MODEL, msgs, head_len=2, keep_rounds=2, archive=save)
        assert "TOPSECRET" not in saved[0] and "key=***" in saved[0]

    @pytest.mark.asyncio
    async def test_too_small_to_fold_saves_nothing(self, monkeypatch):
        monkeypatch.setattr(cc.SETTINGS, "min_gain_tokens", 10 ** 9)
        saved, save = self._saver()
        assert await cc.compact_messages(MagicMock(), MODEL, _conv(5), head_len=2, keep_rounds=2, archive=save) is None
        assert saved == []

    def test_tool_json_becomes_real_lines_so_grep_stays_small(self):
        """Measured on a live run: with the JSON left as is, grep for one row
        returned the whole 103K-char output."""
        stdout = "\n".join(f"row {i} value {i * 7}" for i in range(2000))
        msgs = [{"role": "tool", "tool_call_id": "c", "content": json.dumps(
            {"exit_code": 0, "stdout": stdout, "stderr": ""})}]
        text = cc.render_archive(msgs, 1)
        hits = [ln for ln in text.splitlines() if "row 1234 value" in ln]
        assert hits == ["row 1234 value 8638"]
        assert "[exit_code] 0" in text and "[stderr]" not in text    # empty stream left out

    @pytest.mark.parametrize("content", ["plain text output", "[1, 2, 3]", "{broken json"])
    def test_other_tool_output_is_kept_as_is(self, content):
        assert content in cc.render_archive([{"role": "tool", "content": content}], 1)

    def test_tool_output_with_images_keeps_its_text(self):
        msgs = _round(1, out=json.dumps({"stdout": "a\nb"}), image=True)
        text = cc.render_archive(msgs, 1)
        assert "image(s) not shown" in text and "[stdout]\na\nb" in text

    def test_sdk_message_objects_render(self):
        tc = MagicMock()
        tc.function.arguments = json.dumps({"command": "echo sdk"})
        msg = MagicMock(role="assistant", content="thinking aloud", tool_calls=[tc], reasoning_content=None)
        text = cc.render_archive([msg], 1)
        assert "$ echo sdk" in text and "thinking aloud" in text

    @pytest.mark.asyncio
    async def test_save_compacted_record_writes_into_the_sandbox(self):
        from sandbox import sandbox_manager as sm
        sbx = MagicMock()
        path = await sm.save_compacted_record(sbx, "short")  # no size floor, unlike a tool output
        assert path.startswith("/home/user/temp/tool_outputs/") and path.endswith(".compacted.txt")
        sbx.files.write.assert_called_once_with(path, "short")
        assert await sm.save_compacted_record(None, "x") is None
        sbx.files.write.side_effect = RuntimeError("gone")
        assert await sm.save_compacted_record(sbx, "x") is None


class TestContextUsage:
    def _loop(self, mock_sandbox_class, sample_history, sample_question):
        from agent import agent_loop as al
        return al.AgentLoop(user_question=sample_question, history=sample_history, model_name=MODEL)

    def test_reports_the_last_request_not_a_running_total(self, mock_sandbox_class, sample_history, sample_question):
        loop = self._loop(mock_sandbox_class, sample_history, sample_question)
        for prompt in (1000, 5000):
            loop.ctx_meter.before_request(loop.messages)
            loop._accumulate_usage({"prompt_tokens": prompt, "completion_tokens": 10, "total_tokens": prompt + 10})
        assert loop._context_usage()["tokens"] == 5000
        assert loop.token_usage["prompt_tokens"] == 6000       # the spend does add up

    def test_a_childs_spend_never_reaches_it(self, mock_sandbox_class, sample_history, sample_question):
        loop = self._loop(mock_sandbox_class, sample_history, sample_question)
        loop.ctx_meter.before_request(loop.messages)
        loop._accumulate_usage({"prompt_tokens": 5000, "completion_tokens": 10, "total_tokens": 5010})
        loop._accumulate_usage({"prompt_tokens": 799_857, "completion_tokens": 10, "total_tokens": 799_867},
                               observe_context=False)
        usage = loop._context_usage()
        assert usage["tokens"] == 5000 and usage["compactions"] == 0
        assert usage["window"] == cc.context_window(MODEL)
        assert 0 < usage["threshold"] < usage["window"]

    @pytest.mark.asyncio
    async def test_stream_reports_it_after_a_round(self, monkeypatch, mock_sandbox_class, mock_async_openai,
                                                   sample_history, sample_question):
        from types import SimpleNamespace

        from tests.test_agent_loop import (
            _make_stream_chunk,
            _MockStreamResponse,
            _patch_ctx,
        )
        usage_chunk = SimpleNamespace(choices=[], usage=SimpleNamespace(
            prompt_tokens=4321, completion_tokens=5, total_tokens=4326))

        async def respond(*a, **k):
            return _MockStreamResponse([_make_stream_chunk("Final.", finish_reason="stop"), usage_chunk])

        mock_async_openai.chat.completions.create = AsyncMock(side_effect=respond)
        loop = self._loop(mock_sandbox_class, sample_history, sample_question)
        loop.aclient = mock_async_openai
        _patch_ctx(loop)
        events = [json.loads(r[6:]) async for r in loop.run_stream() if r.startswith("data: {")]
        got = [e for e in events if e["type"] == "context_usage"]
        assert got and got[-1]["tokens"] == 4321


class TestAgentLoopCompaction:
    @pytest.mark.asyncio
    async def test_stream_compacts_and_keeps_environment(
            self, monkeypatch, mock_sandbox_class, mock_async_openai,
            sample_history, sample_question):
        from agent import agent_loop as al
        from tests.test_agent_loop import (
            _make_stream_chunk,
            _make_tool_call_stream_chunk,
            _MockStreamResponse,
            _patch_ctx,
        )
        n = [0]

        async def _response(*a, **k):
            n[0] += 1
            if n[0] <= 4:
                return _MockStreamResponse([_make_tool_call_stream_chunk(
                    f"echo round{n[0]}", finish="tool_calls")])
            return _MockStreamResponse([_make_stream_chunk("Final.", finish_reason="stop")])

        mock_async_openai.chat.completions.create = AsyncMock(side_effect=_response)

        async def fake_exec(sbx, bash_cmd, timeout=600, envs=None, **kw):
            return {"exit_code": 0, "stdout": "ok " + bash_cmd, "stderr": ""}

        monkeypatch.setattr(al, "dispatch_bash", fake_exec)
        monkeypatch.setattr(cc.SETTINGS, "keep_recent_rounds", 1)
        monkeypatch.setattr(cc.SETTINGS, "min_gain_tokens", 0)
        monkeypatch.setattr(cc, "summarize", AsyncMock(return_value=SUMMARY))
        loop = al.AgentLoop(user_question=sample_question, history=sample_history,
                            model_name=MODEL, max_tool_calls=10)
        loop.aclient = mock_async_openai
        _patch_ctx(loop)
        loop.ctx.sbx = MagicMock()    # the live sandbox a real turn has by then
        calls = [0]

        def needs(msgs):
            calls[0] += 1
            return calls[0] == 4      # full before the 4th model round

        monkeypatch.setattr(loop.ctx_meter, "needs_compaction", needs)

        async def fake_todo():
            return "- [x] round1\n- [ ] finish"

        monkeypatch.setattr(loop, "_read_todo_raw", fake_todo)
        head_before = list(loop.messages)

        events = []
        async for raw in loop.run_stream():
            if raw.startswith("data: {"):
                events.append(json.loads(raw[len("data: "):]))

        cmp_ev = [e for e in events if e["type"] == "context_compacted"]
        assert len(cmp_ev) == 1 and cmp_ev[0]["mode"] == "summary" and cmp_ev[0]["rounds"] == 2
        complete = [e for e in events if e["type"] == "complete"][0]
        assert complete["ok"] is True
        assert any(s["type"] == "compaction" for s in complete["segments"])  # persisted
        assert loop.compactions == 1
        # head (system + history + question) untouched, note right after it
        assert loop.messages[:len(head_before)] == head_before
        note = loop.messages[len(head_before)]
        assert "[上下文压缩]" in note["content"] and "- [ ] finish" in note["content"]
        # the folded rounds are saved into the turn's sandbox, the note names the file
        written = {c.args[0]: c.args[1] for c in loop.ctx.sbx.files.write.call_args_list
                   if ".compacted.txt" in c.args[0]}
        assert len(written) == 1
        path, record = next(iter(written.items()))
        assert path in note["content"] and "echo round1" in record
        # the environment was never touched: no sandbox reset / re-init
        loop.ctx.initialize_workspace.assert_awaited_once()
        # The ring hears about it at once, without waiting for the next round.
        names = [e["type"] for e in events]
        after = events[names.index("context_compacted") + 1]
        assert after["type"] == "context_usage" and after["compactions"] == 1
        assert after["window"] == cc.context_window(MODEL) and after["threshold"] == loop.ctx_meter.threshold()

    @pytest.mark.asyncio
    async def test_note_ships_to_the_ui_and_the_db_but_not_the_segment(
            self, tmp_path, monkeypatch, mock_sandbox_class, mock_async_openai,
            sample_history, sample_question):
        """Three destinations, three shapes: the live SSE event carries the
        note text (the divider expands with no round trip), the persisted
        segment carries the stats + row id only (a note per compaction would
        ride every conversation load), and the DB row carries the text."""
        from agent import agent_loop as al
        from core import db as db_mod
        from tests.test_agent_loop import (
            _make_stream_chunk,
            _make_tool_call_stream_chunk,
            _MockStreamResponse,
            _patch_ctx,
        )
        monkeypatch.setattr(db_mod, "DB_PATH", str(tmp_path / "compaction.db"))
        await db_mod.init_db()
        conv = await db_mod.create_conversation()

        n = [0]

        async def _response(*a, **k):
            n[0] += 1
            if n[0] <= 4:
                return _MockStreamResponse([_make_tool_call_stream_chunk(
                    f"echo round{n[0]}", finish="tool_calls")])
            return _MockStreamResponse([_make_stream_chunk("Final.", finish_reason="stop")])

        mock_async_openai.chat.completions.create = AsyncMock(side_effect=_response)

        async def fake_exec(sbx, bash_cmd, timeout=600, envs=None, **kw):
            return {"exit_code": 0, "stdout": "ok " + bash_cmd, "stderr": ""}

        monkeypatch.setattr(al, "dispatch_bash", fake_exec)
        monkeypatch.setattr(cc.SETTINGS, "keep_recent_rounds", 1)
        monkeypatch.setattr(cc.SETTINGS, "min_gain_tokens", 0)
        monkeypatch.setattr(cc, "summarize", AsyncMock(return_value=SUMMARY))
        loop = al.AgentLoop(user_question=sample_question, history=sample_history,
                            model_name=MODEL, max_tool_calls=10,
                            conversation_id=conv["id"])
        loop.aclient = mock_async_openai
        _patch_ctx(loop)
        calls = [0]

        def needs(msgs):
            calls[0] += 1
            return calls[0] == 4

        monkeypatch.setattr(loop.ctx_meter, "needs_compaction", needs)

        async def fake_todo():
            return "- [x] round1\n- [ ] finish"

        monkeypatch.setattr(loop, "_read_todo_raw", fake_todo)

        events = []
        async for raw in loop.run_stream():
            if raw.startswith("data: {"):
                events.append(json.loads(raw[len("data: "):]))

        ev = [e for e in events if e["type"] == "context_compacted"][0]
        assert "[上下文压缩]" in ev["note"] and ev["note_chars"] == len(ev["note"])
        assert isinstance(ev["compaction_id"], int)

        seg = [s for s in [e for e in events if e["type"] == "complete"][0]["segments"]
               if s["type"] == "compaction"][0]
        stored = json.loads(seg["content"])
        assert "note" not in stored                      # kept out of the payload
        assert stored["compaction_id"] == ev["compaction_id"]
        assert stored["rounds"] == ev["rounds"] and stored["before"] == ev["before"]

        row = await db_mod.get_compaction(conv["id"], ev["compaction_id"])
        assert row["note"] == ev["note"]                 # the text is recoverable
        assert row["mode"] == "summary" and row["rounds"] == ev["rounds"]
        assert json.loads(row["meta"])["tail_rounds"] == ev["tail_rounds"]
        listed = await db_mod.list_compactions(conv["id"])
        assert [c["id"] for c in listed] == [ev["compaction_id"]] and \
            listed[0]["note_chars"] == len(row["note"])
        # Connection-bound callers get the metadata in the result too.
        assert loop.compaction_log and "note" not in loop.compaction_log[0]

    def test_prompt_tells_agent_to_externalize_memory(self):
        from agent import prompts
        p = prompts.get_system_prompt()
        assert "research/notes.md" in p and "[上下文压缩]" in p


class TestSdkObjectsInMessages:
    def test_nonstream_sdk_messages_do_not_break_meter_or_pruning(self):
        """run_nonstream appends the provider's message objects as-is."""
        from agent import agent_loop as al
        loop = al.AgentLoop(user_question="q", history=[], model_name=MODEL)
        sdk_msg = MagicMock()
        sdk_msg.role = "assistant"
        sdk_msg.content = "thinking out loud"
        loop.messages.append(sdk_msg)
        assert cc.estimate_tokens(loop.messages) > 0
        assert cc.find_rounds(loop.messages, 0) == [len(loop.messages) - 1]


class TestSharedWithSandboxCli:
    """context_compaction.py is copied verbatim into the sandbox for the
    sub-agent CLI, which has no config module — so the module must import with
    stdlib only, and the CLI's env-derived settings must reach it."""

    @pytest.mark.skipif(
        "context_compaction.py" not in __import__("sandbox.sandbox_manager", fromlist=["_"]).cli_files_for_sandbox(),
        reason="this deployment ships no in-sandbox sub-agent compaction yet (host-side sub-agents)")
    def test_sandbox_copy_is_the_host_file(self):
        """One file, two importers: the sandbox gets the very same bytes the
        backend imports, so the two loops cannot drift apart."""
        from sandbox.sandbox_manager import cli_files_for_sandbox, cli_tool_path
        from shared import context_compaction as host_mod

        assert "context_compaction.py" in cli_files_for_sandbox()
        sandbox_copy = cli_tool_path("context_compaction.py")
        assert os.path.abspath(sandbox_copy) == os.path.abspath(host_mod.__file__)

    def test_imports_without_config(self, tmp_path):
        import shutil
        import subprocess
        import sys
        # The module ALONE in an empty directory, imported in isolated mode
        # (-I: no cwd / PYTHONPATH / user site on sys.path) — exactly how the
        # sandbox sees it. Putting the checkout on the path instead would
        # prove nothing: the whole backend (core/config.py) is importable there.
        shutil.copyfile(os.path.join(ROOT, "shared", "context_compaction.py"),
                        tmp_path / "context_compaction.py")
        out = subprocess.run(
            [sys.executable, "-I", "-c",
             "import sys; sys.path.insert(0, %r); import context_compaction as c; "
             "assert not {'config', 'core'} & set(sys.modules); "
             "print(c.SETTINGS.ratio, c.SETTINGS.keep_recent_rounds)" % str(tmp_path)],
            capture_output=True, text=True, cwd=str(tmp_path),
        )
        assert out.returncode == 0, out.stderr
        assert out.stdout.strip() == "0.8 4"

    def test_configure_overrides_every_host_knob(self):
        import importlib
        mod = importlib.reload(importlib.import_module("context_compaction"))
        mod.configure(settings=mod.CompactionSettings(
            context_window_tokens={"m": 123}, context_window_default=456,
            ratio=0.5, keep_recent_rounds=9, tail_budget_ratio=0.1,
            min_gain_tokens=1, summary_max_tokens=2, max_compactions=3,
            thinking_off_extra_body={"m": {"thinking": {"type": "disabled"}}},
        ))
        assert mod.context_window("m") == 123 and mod.context_window("other") == 456
        assert mod.SETTINGS.ratio == 0.5 and mod.SETTINGS.keep_recent_rounds == 9
        # restore the host wiring for the rest of the session
        from core import config as config_mod
        importlib.reload(mod)
        config_mod.configure_compaction()


# ── the sandbox CLI's shared compaction (cli_tools/dra_subagent.py) ───────

class TestSubagentCLICompaction:
    """The sub-agent CLI cannot import `config`; it loads the SAME
    context_compaction.py the host uses (install.sh lays both in one
    directory) and feeds it env-derived settings. This exercises that wiring —
    including the `asyncio.run` bridge, since the CLI's loop is synchronous."""

    @staticmethod
    def _load_cli(tmp_path, **env):
        import importlib.util
        import os
        import shutil
        # Lay the sandbox out exactly as install.sh does: CLI + shared module
        # side by side, imported from that directory.
        shutil.copyfile(os.path.join(ROOT, "cli_tools", "dra_subagent.py"),
                        tmp_path / "dra_subagent.py")
        shutil.copyfile(os.path.join(ROOT, "shared", "context_compaction.py"),
                        tmp_path / "context_compaction.py")
        old = {k: os.environ.get(k) for k in env}
        os.environ.update(env)
        try:
            spec = importlib.util.spec_from_file_location(
                f"cli_under_test_{id(tmp_path)}", tmp_path / "dra_subagent.py")
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
        finally:
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
        return mod

    @staticmethod
    def _sandbox_copy_of_the_module(cli, tmp_path, monkeypatch):
        """Attach a PRIVATE copy of context_compaction to the CLI, the way the
        sandbox has its own file. In-process the import resolves to the host's
        module (sys.modules), and configuring that would rewrite the host
        agent's settings for the whole process."""
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            f"cc_sandbox_{id(tmp_path)}", tmp_path / "context_compaction.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        monkeypatch.setattr(cli, "_cc", mod)
        return mod

    @staticmethod
    def _rounds(n, size=200):
        out = []
        for i in range(n):
            out += [
                {"role": "assistant", "content": f"step {i}", "tool_calls": [
                    {"id": f"c{i}", "type": "function",
                     "function": {"name": "execute_bash", "arguments": '{"command":"ls"}'}}]},
                {"role": "tool", "tool_call_id": f"c{i}", "content": "x" * size},
            ]
        return out

    def test_saves_the_folded_rounds_next_to_its_other_spills(self, tmp_path, monkeypatch):
        cli = self._load_cli(tmp_path, DRA_SUBAGENT_API_KEY="k", DRA_SUBAGENT_BASE_URL="http://x")
        mod = self._sandbox_copy_of_the_module(cli, tmp_path, monkeypatch)
        monkeypatch.setattr(mod.SETTINGS, "min_gain_tokens", 0)
        monkeypatch.setattr(mod, "summarize", AsyncMock(return_value=SUMMARY))
        monkeypatch.setattr(cli, "_compaction_client", lambda timeout=None: (MagicMock(), "m"))
        monkeypatch.setattr(cli, "SPILL_DIR", str(tmp_path / "spill"))
        msgs = [{"role": "system", "content": "S"}, {"role": "user", "content": "Q"}] + self._rounds(6)
        meter = mod.ContextMeter("m", 1000)
        res = cli._run_compaction(mod, msgs, meter, {})
        assert res["mode"] == "summary" and res["archive"].endswith(".compacted.txt")
        assert res["archive"] in msgs[2]["content"]
        with open(res["archive"], encoding="utf-8") as fh:
            assert "$ ls" in fh.read()

    def test_never_reconfigures_the_hosts_module(self, tmp_path):
        """Importing the CLI in-process must not touch the host's settings:
        `context_compaction` is a process-global and the CLI is normally a
        separate process, but a debug script (or a test) imports it here."""
        from shared import context_compaction as host_mod
        before = dict(host_mod.SETTINGS.context_window_tokens)
        before_default = host_mod.SETTINGS.context_window_default
        cli = self._load_cli(tmp_path, DRA_SUBAGENT_CONTEXT_TOKENS="200000",
                             DRA_SUBAGENT_API_KEY="sk-test")
        assert cli._cc is host_mod, "in-process, the import is the host's module"
        # …and the CLI must not have reconfigured it at import time.
        assert host_mod.SETTINGS.context_window_tokens == before
        assert host_mod.SETTINGS.context_window_default == before_default
        assert host_mod.context_window("deepseek-flash") != 200000

    def test_configures_its_own_copy_from_env(self, tmp_path, monkeypatch):
        cli = self._load_cli(tmp_path, DRA_SUBAGENT_CONTEXT_TOKENS="200000",
                             DRA_SUBAGENT_API_KEY="sk-test",
                             DRA_SUBAGENT_MAX_COMPACTIONS="3")
        cc = self._sandbox_copy_of_the_module(cli, tmp_path, monkeypatch)
        cli._configure_compaction()
        # The window the host injects is the one the meter uses; the cap comes
        # from its own env knob (sandbox_manager injects both).
        assert cc.context_window("anything") == 200000
        assert cc.SETTINGS.max_compactions == 3
        assert cc.SETTINGS.thinking_off_extra_body == {
            m: {"thinking": {"type": "disabled"}} for m in cli.DEEPSEEK_V4_MODELS}

    def test_sync_loop_bridges_into_the_async_compaction(self, tmp_path, monkeypatch):
        cli = self._load_cli(tmp_path, DRA_SUBAGENT_CONTEXT_TOKENS="200000",
                             DRA_SUBAGENT_API_KEY="sk-test")
        cc = self._sandbox_copy_of_the_module(cli, tmp_path, monkeypatch)
        cli._configure_compaction()
        meter = cc.ContextMeter("deepseek-flash", 64000)
        msgs = [{"role": "system", "content": "s"},
                {"role": "user", "content": "q"}] + self._rounds(6)
        seen = {}

        async def fake_compact(client, model, messages, head_len, **kw):
            seen.update(head_len=head_len, model=model, messages=len(messages),
                        timeout=kw.get("timeout"))
            return {"mode": "summary", "rounds": 4, "before": 100, "after": 10,
                    "note": "note", "note_chars": 4, "tail_rounds": 2}

        monkeypatch.setattr(cc, "compact_messages", fake_compact)
        monkeypatch.setattr(cli, "_compaction_client",
                            lambda timeout=None: (object(), "deepseek-flash"))
        monkeypatch.setattr(meter, "needs_compaction", lambda m: True)

        res = cli._maybe_compact(msgs, meter, {"total_tokens": 0}, timeout=180)
        assert res["mode"] == "summary"
        # head_len=2: the CLI's system + task prompt are never compacted.
        assert seen["head_len"] == 2 and seen["messages"] == len(msgs)
        assert meter.compactions == 1
        assert meter.last_prompt_tokens == 0        # re-anchored

    def test_summary_call_is_bounded(self, tmp_path, monkeypatch):
        """No timeout means the SDK's 600 s × retries can outlive the host's
        connection to this whole command, losing every finding."""
        # The client reads the key at CALL time, so the env must outlive the
        # import (the loader restores what it set).
        monkeypatch.setenv("DRA_SUBAGENT_API_KEY", "sk-test")
        monkeypatch.setenv("DRA_SUBAGENT_BASE_URL", "https://api.deepseek.com")
        cli = self._load_cli(tmp_path, DRA_SUBAGENT_CONTEXT_TOKENS="200000")
        client, _model = cli._compaction_client(timeout=120)
        assert client is not None
        assert client.timeout <= 120 and client.max_retries == 0
        # and it never exceeds its own configured ceiling
        assert cli._compaction_client(timeout=99999)[0].timeout <= 300

    def test_stops_at_the_compaction_cap(self, tmp_path, monkeypatch):
        cli = self._load_cli(tmp_path, DRA_SUBAGENT_API_KEY="sk-test")
        cc = self._sandbox_copy_of_the_module(cli, tmp_path, monkeypatch)
        cli._configure_compaction()
        meter = cc.ContextMeter("deepseek-flash", 64000)
        meter.compactions = cli.MAX_COMPACTIONS
        monkeypatch.setattr(meter, "needs_compaction", lambda m: True)
        called = []
        monkeypatch.setattr(cli, "_compaction_client",
                            lambda timeout=None: (called.append(1), (None, None))[1])
        assert cli._maybe_compact(self._rounds(4), meter, {}) is None
        assert called == []                          # no model call, no client

    def test_a_failing_compaction_never_kills_the_subagent(self, tmp_path, monkeypatch):
        cli = self._load_cli(tmp_path, DRA_SUBAGENT_API_KEY="sk-test")
        cc = self._sandbox_copy_of_the_module(cli, tmp_path, monkeypatch)
        cli._configure_compaction()
        meter = cc.ContextMeter("deepseek-flash", 64000)
        monkeypatch.setattr(meter, "needs_compaction", lambda m: True)
        monkeypatch.setattr(cli, "_compaction_client", lambda timeout=None: (object(), "m"))

        async def boom(*a, **k):
            raise RuntimeError("api down")

        monkeypatch.setattr(cc, "compact_messages", boom)
        assert cli._maybe_compact(self._rounds(4), meter, {}) is None
        assert meter.compactions == 0


# ── review findings (2026-10-14) — compaction regression guards ─────────────────────

class TestCompactionReviewRegressions:
    """Each of these pins a bug found reviewing the port; all of them were
    silent failures (a dead turn, a compaction that never fires, a secret that
    slips through), so none would surface without an explicit test."""

    def _loop(self, **kw):
        from agent import agent_loop as al
        return al.AgentLoop(user_question="q", history=[], model_name=MODEL, **kw)

    @pytest.mark.asyncio
    async def test_nothing_foldable_is_not_an_error(self, monkeypatch):
        """Over the threshold but the middle is below min_gain (or the tail
        holds it all): compact_messages returns None, and treating that as a
        record raised TypeError — killing the turn, its summary and its
        snapshot."""
        from agent import agent_loop as al
        loop = self._loop()
        monkeypatch.setattr(loop.ctx_meter, "needs_compaction", lambda m: True)
        monkeypatch.setattr(al, "compact_messages", AsyncMock(return_value=None))
        assert await loop._maybe_compact() is None
        assert loop.compactions == 0

    def test_child_usage_never_re_anchors_the_meter(self):
        """A sub-agent's prompt_tokens describe ITS context: observing them
        collapsed the host's anchor (799,857 → ~52,000) so needs_compaction()
        stayed False for every later round."""
        loop = self._loop()
        msgs = [{"role": "user", "content": "x" * 4000}]
        loop.ctx_meter.before_request(msgs)
        loop.ctx_meter.observe_usage({"prompt_tokens": 800_000})
        assert loop.ctx_meter.estimate(msgs) > 700_000
        # A sub-agent's marker arrives (same _accumulate_usage the loop uses)
        loop._accumulate_usage({"prompt_tokens": 52_000, "completion_tokens": 10,
                                "total_tokens": 52_010}, observe_context=False)
        assert loop.ctx_meter.estimate(msgs) > 700_000      # anchor held
        assert loop.token_usage["total_tokens"] == 52_010    # spend still counted

    @pytest.mark.asyncio
    async def test_recovery_still_summarizes_when_compaction_is_capped(self, monkeypatch):
        """All compactions used up + one more context-length 400: the final
        no-tools summary round must still run (it used to fall through to
        'fail' and lose the whole turn)."""
        from agent import agent_loop as al
        loop = self._loop()
        loop.ctx_meter.compactions = al.config.context_max_compactions
        monkeypatch.setattr(al, "compact_messages", AsyncMock(side_effect=AssertionError("no more")))
        action, rec = await loop._recover_context_overflow()
        assert action == "final" and rec is None
        assert "总结" in loop.messages[-1]["content"]
