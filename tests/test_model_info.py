"""Model profile at the HTTP edge — /model-info and per-model thinking_effort."""

import pytest
import pytest_asyncio
from fastapi import HTTPException

from core import config, db as db_mod
from routers import research


@pytest_asyncio.fixture
async def env(tmp_path, monkeypatch):
    monkeypatch.setattr(db_mod, "DB_PATH", str(tmp_path / "conversations.db"))
    await db_mod.init_db()
    return tmp_path


@pytest.fixture
def seen(monkeypatch):
    captured = {}

    async def fake_qa(question, **kw):
        captured.update(kw)
        return {"answer": "ok", "ok": True}

    monkeypatch.setattr(research, "non_stream_qa", fake_qa)
    return captured


@pytest.fixture
def offered(monkeypatch, effort_model):
    """Make every registered model selectable, whatever the profile — the
    effort rules are per model. (Patch the instance the router holds:
    test_config reloads `config`.)"""
    monkeypatch.setattr(research.config, "models_list", list(config.MODEL_SPECS))


@pytest.mark.asyncio
async def test_model_info_lists_the_profile_without_endpoints_or_keys():
    info = await research.model_info(current=("u", "jwt"))
    assert info["default_model"] == config.config.model_name
    assert [m["name"] for m in info["models"]] == config.config.models_list
    for m in info["models"]:
        assert m["reasoning_efforts"] == list(config.reasoning_efforts(m["name"]))
        assert m["default_reasoning_effort"] == config.default_reasoning_effort(m["name"])
    flat = repr(info)
    for model in config.config.models_list:
        url, key = config.config.models_api[model], config.config.models_key[model]
        assert (not url or url not in flat) and (not key or key not in flat)


@pytest.mark.asyncio
async def test_model_info_says_whether_each_model_is_configured(monkeypatch):
    """A new install with an unfilled .env: the home band says so instead of
    "all ready" — the same test as the loop's client (endpoint and key)."""
    model = config.config.models_list[0]
    assert (await research.model_info(current=("u", "jwt")))["models"][0]["configured"] is True
    monkeypatch.setitem(research.config.models_key, model, "")
    assert (await research.model_info(current=("u", "jwt")))["models"][0]["configured"] is False
    monkeypatch.undo()
    monkeypatch.setitem(research.config.models_api, model, None)
    assert (await research.model_info(current=("u", "jwt")))["models"][0]["configured"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["e2b", "docker"])
async def test_model_info_says_where_the_sandbox_runs(monkeypatch, backend):
    """The workspace panel words itself by the backend; the host directory
    is told only on the docker backend (single-user by contract)."""
    from sandbox import docker_sandbox
    monkeypatch.setattr(docker_sandbox.config, "sandbox_backend", backend)
    monkeypatch.setattr(research.config, "sandbox_backend", backend)
    monkeypatch.setattr(research.config, "workspace_root", "/srv/dra/workspaces")
    info = await research.model_info(current=("u", "jwt"))
    assert info["sandbox_backend"] == backend
    if backend == "docker":
        assert info["workspace_root"] == "/srv/dra/workspaces"
    else:
        assert info["workspace_root"] is None
        assert "/srv/dra/workspaces" not in repr(info)


@pytest.mark.asyncio
async def test_effort_reaches_the_loop_for_a_model_with_the_knob(env, seen, effort_model, offered):
    await research.deep_research_agent(
        research.Question(user_question="hi", model_name=effort_model,
                          thinking_effort="xhigh"),
        current=(None, "api"))
    assert seen["reasoning_effort"] == "xhigh"


@pytest.mark.asyncio
async def test_unknown_effort_is_rejected(env, seen, effort_model, offered):
    with pytest.raises(HTTPException) as e:
        await research.deep_research_agent(
            research.Question(user_question="hi", model_name=effort_model,
                              thinking_effort="max"),
            current=(None, "api"))
    assert e.value.status_code == 400 and "xhigh" in e.value.detail
    assert seen == {}


@pytest.mark.asyncio
async def test_effort_is_ignored_for_a_model_without_the_knob(env, seen, effort_model, offered):
    # An old tab may still send an effort after the deployment switched models.
    await research.deep_research_agent(
        research.Question(user_question="hi", model_name=config.DEEPSEEK_VISION_MODEL,
                          thinking_effort="xhigh"),
        current=(None, "api"))
    assert seen["reasoning_effort"] is None


@pytest.mark.asyncio
async def test_no_effort_means_the_models_default(env, seen, effort_model, offered, monkeypatch):
    await research.deep_research_agent(
        research.Question(user_question="hi", model_name=effort_model),
        current=(None, "api"))
    assert seen["reasoning_effort"] is None    # AgentLoop resolves it ...
    from agent import agent_loop
    monkeypatch.setattr(agent_loop, "get_async_client", lambda model: object())
    loop = agent_loop.AgentLoop(user_question="q", history=[], model_name=effort_model)
    assert loop.reasoning_effort == "medium"   # ... to the model's default
