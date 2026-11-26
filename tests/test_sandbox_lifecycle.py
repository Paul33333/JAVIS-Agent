"""Sandbox lifecycle edge cases: cancellation during creation, workspace init."""

import asyncio
import threading
import time
from unittest.mock import MagicMock, patch

import pytest

from sandbox import sandbox_manager
from sandbox.sandbox_manager import SharedSandboxContext, WorkspaceManager


class TestCancelDuringCreation:
    @pytest.mark.asyncio
    async def test_orphaned_sandbox_is_killed(self):
        # Regression: to_thread keeps running after its awaiter is cancelled,
        # so the sandbox got created but was never assigned to ctx.sbx —
        # cleanup() couldn't see it and it billed until sandbox_timeout.
        created = MagicMock()
        created.sandbox_id = "orphan-1"
        killed = threading.Event()
        created.kill.side_effect = lambda: killed.set()

        def slow_sandbox(**kw):
            time.sleep(0.2)
            return created

        with patch.object(sandbox_manager.Sandbox, "create", side_effect=slow_sandbox):
            ctx = SharedSandboxContext()
            task = asyncio.create_task(ctx.ensure_sandbox())
            await asyncio.sleep(0.05)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert ctx.sbx is None
            for _ in range(50):
                if killed.is_set():
                    break
                await asyncio.sleep(0.02)
        assert killed.is_set()


class TestWorkspaceInit:
    @pytest.mark.asyncio
    async def test_task_text_never_reaches_the_shell(self):
        # A line equal to the old heredoc terminator used to end the heredoc
        # early and run the rest of the question as bash under `set -e`.
        question = "summarize this\nTODOEOF\nrm -rf / ; exit 1\n$(whoami) `id`"
        sbx = MagicMock()
        sbx.commands.run.return_value = MagicMock(stdout="ok")
        ctx = SharedSandboxContext()
        ctx.sbx = sbx
        ctx.cli_installed = True
        await ctx.initialize_workspace(question)

        path, content = sbx.files.write.call_args.args
        assert path == "/home/user/TODO.md"
        assert question in content  # verbatim, no shell escaping artifacts
        script = sbx.commands.run.call_args.args[0]
        assert "TODOEOF" not in script and question not in script

    def test_template_keeps_the_plan_section(self):
        t = WorkspaceManager.get_todo_template("do X")
        assert "## Original Task" in t and "do X" in t and "- [ ]" in t
