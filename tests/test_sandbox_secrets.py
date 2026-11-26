"""E2B egress secrets: real API keys never enter the code sandbox."""

import re
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import e2b
import pytest

from sandbox import sandbox_manager, sandbox_secrets as ss

REAL_TAVILY = "tvly-test-key"            # conftest TEST_ENV
REAL_MODEL = "sk-test-deepseek-key"


@pytest.fixture(autouse=True)
def _sandbox_mode_deepseek(monkeypatch):
    """These pin the sandbox-sub-agent plan for the DeepSeek model, whatever
    profile the suite runs as (the host-mode plan, which syncs no model key,
    is test_host_mode_syncs_no_model_key)."""
    # conftest reloads config per test: both modules' instances need the pin
    for cfg in {id(c): c for c in (ss.config, sandbox_manager.config)}.values():
        monkeypatch.setattr(cfg, "sandbox_needs_model_key", True)
        monkeypatch.setattr(cfg, "subagent_model_name", "deepseek-flash")
        monkeypatch.setitem(cfg.models_api, "deepseek-flash", "https://api.deepseek.com")
        monkeypatch.setitem(cfg.models_key, "deepseek-flash", REAL_MODEL)


class FakeSecret:
    """Stands in for e2b.Secret: an in-memory project."""
    store: dict = {}
    fail = False
    created: list = []

    @staticmethod
    def fill(name):
        return "${e2b.secrets.%s}" % name

    @classmethod
    def list(cls, api_key=None):
        if cls.fail:
            raise RuntimeError("409: secret quota exceeded")
        items = [SimpleNamespace(name=n) for n in cls.store.get(api_key, [])]
        pager = SimpleNamespace(has_next=True)

        def next_items():
            pager.has_next = False
            return items
        pager.next_items = next_items
        return pager

    @classmethod
    def create(cls, name, value, metadata=None, api_key=None):
        cls.store.setdefault(api_key, []).append(name)
        cls.created.append((api_key, name, value))


@pytest.fixture
def secrets_on(monkeypatch):
    FakeSecret.store, FakeSecret.fail, FakeSecret.created = {}, False, []
    monkeypatch.setattr(e2b, "Secret", FakeSecret)
    monkeypatch.setattr(ss.config, "sandbox_secrets", True)
    ss.reset()
    yield
    ss.reset()


class TestNames:
    def test_derived_from_the_value(self):
        assert ss.secret_name("tavily", "k1") == ss.secret_name("tavily", "k1")
        assert ss.secret_name("tavily", "k1") != ss.secret_name("tavily", "k2")
        assert ss.secret_name("tavily", "k1") != ss.secret_name("model", "k1")

    def test_valid_e2b_name_and_no_key_material(self):
        name = ss.secret_name("model", REAL_MODEL)
        assert re.fullmatch(r"[a-z0-9_-]{1,128}", name) and not name.startswith("sec_")
        assert REAL_MODEL not in name

    def test_wanted(self, monkeypatch):
        monkeypatch.setattr(ss.config, "tavily_api_keys", ["a", "b", "a"])
        pairs, host, model, tavily = ss.wanted_secrets()
        assert len(tavily) == 2 and host == "api.deepseek.com"
        assert dict(pairs)[model] == REAL_MODEL

    def test_host_mode_syncs_no_model_key(self, monkeypatch):
        # host sub-agent mode: the LLM loop runs on the backend, the sandbox
        # needs no model key (and gets no model secret / network rule).
        monkeypatch.setattr(ss.config, "sandbox_needs_model_key", False)
        monkeypatch.setattr(ss.config, "tavily_api_keys", ["a", "b"])
        pairs, host, model, tavily = ss.wanted_secrets()
        assert len(tavily) == 2 and model is None and len(pairs) == 2


class TestSync:
    def test_disabled_never_calls_e2b(self, monkeypatch):
        monkeypatch.setattr(ss.config, "sandbox_secrets", False)
        monkeypatch.setattr(e2b, "Secret", None)  # any use would blow up
        assert ss.ensure_secrets() is None

    def test_creates_only_missing_in_every_project_and_caches(self, secrets_on):
        keys = ss.config.e2b_api_keys
        FakeSecret.store = {keys[0]: [ss.secret_name("tavily", REAL_TAVILY)]}
        plan = ss.ensure_secrets()
        assert plan and plan.model_host == "api.deepseek.com" and len(plan.tavily_secrets) == 1
        created = {(k, n) for k, n, _ in FakeSecret.created}
        assert (keys[0], ss.secret_name("tavily", REAL_TAVILY)) not in created
        assert (keys[1], ss.secret_name("tavily", REAL_TAVILY)) in created
        n = len(FakeSecret.created)
        assert ss.ensure_secrets() is plan and len(FakeSecret.created) == n

    def test_failure_falls_back_and_backs_off(self, secrets_on):
        FakeSecret.fail = True
        assert ss.ensure_secrets() is None
        FakeSecret.fail = False
        assert ss.ensure_secrets() is None  # within the retry window
        ss._failed_at -= ss._RETRY_AFTER_FAILURE + 1
        assert ss.ensure_secrets() is not None


class TestPlan:
    def test_network_rules_and_placeholder_envs(self, secrets_on):
        plan = ss.ensure_secrets()
        rules = plan.network()["rules"]
        assert set(rules) == {"api.deepseek.com", "api.tavily.com"}
        auth = rules["api.deepseek.com"][0]["transform"]["headers"]["Authorization"]
        assert auth == "Bearer ${e2b.secrets.%s}" % plan.model_secret
        envs = plan.env_overrides()
        assert envs["TAVILY_API_KEYS"] == ss.PLACEHOLDER_TAVILY_KEY
        assert envs["DRA_SUBAGENT_API_KEY"] == ss.PLACEHOLDER_MODEL_KEY
        assert envs["SSL_CERT_FILE"] == envs["REQUESTS_CA_BUNDLE"] == ss.SYSTEM_CA_BUNDLE
        assert REAL_TAVILY not in str(rules) + str(envs) and REAL_MODEL not in str(rules) + str(envs)


class TestSandboxWiring:
    @pytest.mark.asyncio
    async def test_sandbox_never_sees_the_real_keys(self, secrets_on):
        created = {}

        def fake_create(**kw):
            created.update(kw)
            return MagicMock(sandbox_id="sbx-sec")

        with patch.object(sandbox_manager.Sandbox, "create", side_effect=fake_create):
            ctx = sandbox_manager.SharedSandboxContext()
            await ctx.ensure_sandbox()
            assert "rules" in created["network"]
            seen = str(created["envs"]) + str(ctx.sandbox_envs)
            assert REAL_TAVILY not in seen and REAL_MODEL not in seen
            assert ctx.sandbox_envs["TAVILY_API_KEYS"] == ss.PLACEHOLDER_TAVILY_KEY
            await ctx.cleanup()

    @pytest.mark.asyncio
    async def test_fallback_keeps_env_keys(self, secrets_on):
        FakeSecret.fail = True
        created = {}

        def fake_create(**kw):
            created.update(kw)
            return MagicMock(sandbox_id="sbx-env")

        with patch.object(sandbox_manager.Sandbox, "create", side_effect=fake_create):
            ctx = sandbox_manager.SharedSandboxContext()
            await ctx.ensure_sandbox()
            assert "network" not in created
            assert created["envs"]["TAVILY_API_KEYS"] == REAL_TAVILY
            assert ctx.sandbox_envs["DRA_SUBAGENT_API_KEY"] == REAL_MODEL
            await ctx.cleanup()


# ── refused keys: health-aware choice + switching mid-turn ────────────────

@pytest.fixture
def three_keys(secrets_on, monkeypatch):
    monkeypatch.setattr(ss.config, "tavily_api_keys", ["tvly-a", "tvly-b", "tvly-c"])
    return ss.ensure_secrets()


class TestKeyHealth:
    def test_refused_key_is_avoided(self, three_keys):
        bad = three_keys.tavily_secrets[0]
        ss.mark_bad(bad)
        assert all(ss.pick_tavily(three_keys) != bad for _ in range(50))

    def test_all_refused_still_picks_one_other_than_excluded(self, three_keys):
        for n in three_keys.tavily_secrets:
            ss.mark_bad(n)
        a = three_keys.tavily_secrets[0]
        assert ss.pick_tavily(three_keys, exclude={a}) in three_keys.tavily_secrets[1:]

    def test_single_key_has_no_alternative(self, secrets_on):
        plan = ss.ensure_secrets()
        assert ss.pick_tavily(plan, exclude=set(plan.tavily_secrets)) is None


class TestRotate:
    @pytest.mark.asyncio
    async def test_switches_the_proxy_to_another_key(self, three_keys):
        ctx = sandbox_manager.SharedSandboxContext()
        ctx.sbx = MagicMock(sandbox_id="sbx-rot")
        ctx._secret_plan = three_keys
        ctx._tavily_secret = old = three_keys.tavily_secrets[0]
        note = await ctx.rotate_tavily_key()
        assert "switched to another key" in note and ctx._tavily_secret != old
        net = ctx.sbx.update_network.call_args.args[0]
        auth = net["rules"]["api.tavily.com"][0]["transform"]["headers"]["Authorization"]
        assert ctx._tavily_secret in auth and old not in auth
        assert "api.deepseek.com" in net["rules"]  # complete config: update replaces, not merges
        assert ss.pick_tavily(three_keys) != old or len(three_keys.tavily_secrets) == 1

    @pytest.mark.asyncio
    async def test_env_var_mode_does_nothing(self):
        ctx = sandbox_manager.SharedSandboxContext()
        ctx.sbx = MagicMock()
        assert await ctx.rotate_tavily_key() is None
        ctx.sbx.update_network.assert_not_called()


class TestExecWiring:
    """execute_bash_async — the path every host-run command takes — strips the
    marker and switches keys when the command really ran a search tool."""
    MARK = 'ERROR: Search failed: Unauthorized\n__DRA_KEY_REJECTED__ {"service": "tavily", "reason": "InvalidAPIKeyError"}\n'

    async def _run(self, monkeypatch, command):
        from e2b import CommandExitException
        sbx = MagicMock(sandbox_id="sbx-wire")
        sbx.commands.run.side_effect = CommandExitException(stderr=self.MARK, stdout="", exit_code=1, error=None)
        monkeypatch.setattr(sandbox_manager, "scan_files", lambda s: _async({}))
        calls = []

        async def rotate():
            calls.append(1)
            return "[search API key was refused — switched to another key]"
        ss.register_rotator("sbx-wire", rotate)
        try:
            return await sandbox_manager.execute_bash_async(sbx, command), calls
        finally:
            ss.unregister_rotator("sbx-wire")

    @pytest.mark.asyncio
    async def test_search_refusal_rotates_and_tells_the_model(self, monkeypatch):
        r, calls = await self._run(monkeypatch, 'cd research && dra-search "x"')
        assert calls == [1] and "switched" in r["stderr"] and "__DRA_KEY_REJECTED__" not in r["stderr"]

    @pytest.mark.asyncio
    async def test_marker_from_a_file_cannot_burn_keys(self, monkeypatch):
        for cmd in ("cat research/page.html", "grep -E 'dra-search|x' notes.md",
                    "cat > f.md <<'EOF'\ndra-search x\nEOF"):
            r, calls = await self._run(monkeypatch, cmd)
            assert calls == [] and "__DRA_KEY_REJECTED__" not in r["stderr"], cmd


async def _async(v):
    return v


def test_cli_classifies_refused_keys():
    import importlib.machinery
    import importlib.util
    import os
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    for f in ("dra_search.py", "dra_open_url.py"):
        loader = importlib.machinery.SourceFileLoader("m_" + f[:-3], os.path.join(root, "cli_tools", f))
        mod = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
        loader.exec_module(mod)

        class UsageLimitExceededError(Exception):
            pass
        assert mod.key_rejected(UsageLimitExceededError("over"))
        assert mod.key_rejected(Exception("Unauthorized: missing or invalid API key."))
        assert not mod.key_rejected(Exception("Read timed out"))


def test_subagent_collects_and_strips_refusals(tmp_path):
    import importlib.machinery
    import importlib.util
    import os
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    loader = importlib.machinery.SourceFileLoader("dra_subagent_t", os.path.join(root, "cli_tools", "dra_subagent.py"))
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(mod)
    mod._run_shell = lambda cmd, timeout: mod._ShellResult(
        1, "", 'found\n__DRA_KEY_REJECTED__ {"service": "tavily"}\n')
    r = mod.execute_bash_local('dra-search "x"', timeout=20)
    assert "__DRA_KEY_REJECTED__" not in r["stderr"] and "found" in r["stderr"]
    assert mod._KEY_REJECTIONS == [{"service": "tavily"}]
