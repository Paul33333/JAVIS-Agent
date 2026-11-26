"""Sandbox clock zone: e2b boots in UTC, the deployment (and its users) may not."""

from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest

from agent import prompts
from agent.prompts import current_date_line, get_system_prompt
from core import config as cfg
from sandbox import sandbox_manager


class TestDetection:
    def test_tz_env_wins(self, monkeypatch):
        monkeypatch.setenv("TZ", "Europe/Berlin")
        assert cfg.detect_host_timezone() == "Europe/Berlin"

    def test_posix_colon_prefix(self, monkeypatch):
        monkeypatch.setenv("TZ", ":America/New_York")
        assert cfg.detect_host_timezone() == "America/New_York"

    def test_garbage_tz_falls_through_to_a_real_zone(self, monkeypatch):
        monkeypatch.setenv("TZ", "Not/AZone")
        assert cfg._valid_timezone(cfg.detect_host_timezone())

    def test_nothing_known_is_utc(self, monkeypatch):
        monkeypatch.delenv("TZ", raising=False)
        monkeypatch.setattr(cfg.os.path, "realpath", lambda p: "/nowhere")
        with patch("builtins.open", side_effect=OSError):
            assert cfg.detect_host_timezone() == "UTC"

    @pytest.mark.parametrize("bad", ["", "../etc/passwd", "/etc/localtime", ":", "Mars/Base"])
    def test_rejects_non_zones(self, bad):
        assert cfg._valid_timezone(bad) is None

    def test_explicit_override(self, monkeypatch):
        monkeypatch.setenv("DRA_SANDBOX_TZ", "Asia/Tokyo")
        assert cfg._sandbox_timezone() == "Asia/Tokyo"

    def test_invalid_override_falls_back_to_host(self, monkeypatch):
        monkeypatch.setenv("DRA_SANDBOX_TZ", "Mars/Base")
        monkeypatch.setenv("TZ", "Europe/Paris")
        assert cfg._sandbox_timezone() == "Europe/Paris"


class TestSandbox:
    @pytest.mark.asyncio
    async def test_code_sandbox_gets_tz(self, monkeypatch):
        monkeypatch.setattr(cfg.config, "sandbox_timezone", "Asia/Shanghai")
        created = {}

        def fake_sandbox(**kw):
            created.update(kw)
            return MagicMock(sandbox_id="sbx-tz")

        with patch.object(sandbox_manager.Sandbox, "create", side_effect=fake_sandbox):
            ctx = sandbox_manager.SharedSandboxContext()
            await ctx.ensure_sandbox()
            assert created["envs"]["TZ"] == "Asia/Shanghai"
            await ctx.cleanup()  # unregisters from the global registry

    def test_init_script_sets_system_zone(self, monkeypatch):
        monkeypatch.setattr(cfg.config, "sandbox_timezone", "America/New_York")
        script = sandbox_manager.WorkspaceManager.get_init_bash_script()
        assert "ln -sf /usr/share/zoneinfo/America/New_York /etc/localtime" in script
        # best effort: a missing sudo / zone never fails the `set -e` init
        assert "|| true" in script


class TestPrompt:
    def test_date_is_computed_in_the_sandbox_zone(self, monkeypatch):
        monkeypatch.setattr(prompts.config, "sandbox_timezone", "Asia/Shanghai")
        late_utc = datetime(2026, 10, 27, 20, 30, tzinfo=timezone.utc)  # 04:30 next day in Beijing
        line = current_date_line(late_utc)
        assert line.startswith("Current date: 2026-10-28 (Wednesday), time zone Asia/Shanghai (UTC+08:00)")

    def test_negative_offset(self, monkeypatch):
        monkeypatch.setattr(prompts.config, "sandbox_timezone", "America/New_York")
        line = current_date_line(datetime(2026, 10, 27, 2, 0, tzinfo=timezone.utc))
        assert "2026-10-26" in line and "(UTC-04:00)" in line

    def test_date_only_so_the_prompt_cache_holds(self):
        # A clock time would change the system prompt every turn.
        a = current_date_line(datetime(2026, 10, 27, 1, 0, tzinfo=timezone.utc))
        b = current_date_line(datetime(2026, 10, 27, 9, 59, tzinfo=timezone.utc))
        assert a == b

    def test_system_prompt_carries_it(self):
        assert "time zone " + prompts.config.sandbox_timezone in get_system_prompt(None)
