"""
Configuration, tool definitions, model metadata, logging.
"""

import base64
import logging
import os
import re
import sys
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, Iterator, List, Optional, Tuple

from dotenv import load_dotenv

from core.data_layout import CHECKOUT, DATA_DIR, LOG_DIR, path as data_path

load_dotenv()

# The release (GET /health, the API title). One place.
VERSION = "0.1.0"

# ============================================================================
# Logging
# ============================================================================
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    handlers=[logging.FileHandler((os.makedirs(LOG_DIR, exist_ok=True), os.path.join(LOG_DIR, "javis.log"))[1]),
              logging.StreamHandler()]
)
logger = logging.getLogger("javis")   # the app's one logger

# ============================================================================
# Native Tool Definition
# ============================================================================

from shared.file_editor import EDIT_FILE_TOOL  # noqa: E402 — stdlib-only, no cycle

# execute_bash's `description` argument (also in cli_tools/dra_subagent.py,
# drift-guarded). Probed 2026-11-16 on two models (164 calls of 7
# real tasks): never omitted. Qwen3.8 writes it before `command` as asked;
# DeepSeek-V4.1-Flash does so only on a turn's first call (it keeps
# `command` first for this field name whatever the history shows), so the UI
# must not depend on the order. Chinese-only examples made both models answer
# an English user in Chinese, hence one example in each language.
BASH_DESCRIPTION_PARAM = {
    "type": "string",
    "description": (
        "What this command does, in a few words, in the language of the user's latest message "
        "(shown to the user as this step's label). Examples: `ls outputs` → \"列出产出目录\" "
        "for a Chinese-speaking user; `python3 clean.py` → \"Run the data-cleaning script\" "
        "for an English-speaking one."
    ),
}

TOOLS_DEFINITION = [
    {
        "type": "function",
        "function": {
            "name": "execute_bash",
            "description": (
                "Execute a bash command in the sandbox environment. "
                "Use this for ALL operations: web search (dra-search), URL extraction (dra-open-url), "
                "sub-agent delegation (dra-subagent), Python code execution (python3), "
                "file operations (cat, ls, cp, mv, etc.), and any other shell commands. "
                "You may chain multiple commands with && or run them in parallel with & ... & wait. "
                "Provide `description` before `command` in the arguments."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    # Display text only: the step's label in the UI. What a call
                    # IS (search, sub-agent, ask, …) is always read from the
                    # command. The spec is shared verbatim with the sub-agent CLI.
                    "description": BASH_DESCRIPTION_PARAM,
                    "command": {
                        "type": "string",
                        "description": "The bash command(s) to execute in the sandbox."
                    }
                },
                "required": ["description", "command"]
            },
        }
    },
    # The one exception to "everything through bash": editing text files.
    # Multi-line old/new strings inside shell quoting are fragile, and
    # rewriting a whole report via heredoc to change one paragraph re-emits
    # every token of it. Executed host-side (sandbox_manager.edit_file_async)
    # on the same sandbox, with the same redaction and outputs/ upload as a
    # bash command. The schema lives in file_editor.py because the sub-agent
    # CLI ships that file and teaches its model the same tool.
    EDIT_FILE_TOOL,
]

# ============================================================================
# Models and deployment profiles
# ============================================================================
#
# One codebase, two deployments. A MODEL entry says how to call one model (its
# endpoint, its key, how its thinking is switched, its window, its reasoning
# levels); a PROFILE says which models a deployment offers, plus the budgets
# that follow from that provider's limits. `DRA_MODEL_PROFILE` picks the
# profile (default `deepseek`). Endpoints and keys come from the environment —
# a private server's URL is a deployment secret, never a tracked literal.
#
# Every model here is natively multimodal and hybrid-thinking: native vision
# is a hard requirement (uploaded images are injected as content parts,
# `dra-look` shows the model files from the sandbox), and a text-only model
# would silently lose every image, which is worse than not offering it.


@dataclass(frozen=True)
class ModelSpec:
    base_url: str
    api_key_env: str
    # How thinking is switched per request (see thinking_kwargs):
    #   "deepseek": extra_body={"thinking": {"type": "enabled" | "disabled"}}
    #   "qwen":     extra_body={"chat_template_kwargs": {"enable_thinking": bool}}
    #               — explicit both ways: the gateway defaults to thinking ON.
    #   "none":     nothing is sent (an unknown field is a 400 on strict APIs);
    #               only `reasoning_effort`, if the model lists levels.
    thinking_style: str
    # Tokens the provider accepts INCLUDING the max_tokens reservation (both
    # DeepSeek and vLLM count the output reservation against the window).
    context_window: int
    # Top-level `reasoning_effort` levels the model accepts; () = no such knob.
    reasoning_efforts: Tuple[str, ...] = ()
    default_reasoning_effort: Optional[str] = None
    # The request field that caps the output. Every caller says `max_tokens`;
    # agent_loop.get_async_client renames it for an API that rejects that
    # (OpenAI's own reasoning models: "max_completion_tokens").
    max_tokens_param: str = "max_tokens"


# DeepSeek-V4.1-Flash (released 2026-09-10), the only DeepSeek model that
# accepts image input (https://api-docs.deepseek.com/zh-cn/guides/vision). It
# supersedes `deepseek-v4-flash-vision-exp`, which went offline with the V4.1
# launch; DeepSeek temporarily routes the old name here, but we send the
# current one. 1M context / 384K max output, vision + thinking, and it is the
# cheap tier (`deepseek-v4-pro` is text-only and routes here from 2026-09-14).
DEEPSEEK_VISION_MODEL = "deepseek-flash"

MODEL_SPECS: Dict[str, ModelSpec] = {
    DEEPSEEK_VISION_MODEL: ModelSpec(
        base_url="https://api.deepseek.com", api_key_env="deepseek_api_keys",
        thinking_style="deepseek", context_window=1_000_000),
}


# ── Any other OpenAI-compatible endpoint (profile "openai") ─────────────────
# Everything about it comes from the environment; only the defaults are ours.
THINKING_STYLES = ("none", "deepseek", "qwen")
MAX_TOKENS_PARAMS = ("max_tokens", "max_completion_tokens")


def _env_list(name: str) -> Tuple[str, ...]:
    return tuple(dict.fromkeys(v.strip() for v in os.environ.get(name, "").split(",") if v.strip()))


def _env_int(name: str, default: int, minimum: int) -> int:
    raw = os.environ.get(name, "").strip()
    try:
        value = int(raw) if raw else default
    except ValueError:
        raise ValueError(f"{name}={raw!r} is not a whole number") from None
    if value < minimum:
        raise ValueError(f"{name}={value} is too small (at least {minimum})")
    return value


def _env_choice(name: str, choices: Tuple[str, ...]) -> str:
    value = os.environ.get(name, "").strip() or choices[0]
    if value not in choices:
        raise ValueError(f"{name}={value!r} — one of {choices}")
    return value


OPENAI_MODELS = _env_list("DRA_MODEL_NAME")


def _openai_specs() -> Dict[str, ModelSpec]:
    """The registry entries of DRA_MODEL_NAME's models (they share one endpoint
    and one set of limits). A bad value fails at boot, as a profile typo does."""
    efforts = _env_list("DRA_MODEL_REASONING_EFFORTS")
    default = os.environ.get("DRA_MODEL_REASONING_EFFORT", "").strip() or None
    if default and default not in efforts:
        raise ValueError(f"DRA_MODEL_REASONING_EFFORT={default!r} is not in DRA_MODEL_REASONING_EFFORTS")
    spec = ModelSpec(
        base_url=os.environ.get("DRA_MODEL_BASE_URL", "").strip(), api_key_env="DRA_MODEL_API_KEY",
        thinking_style=_env_choice("DRA_MODEL_THINKING", THINKING_STYLES),
        context_window=_env_int("DRA_MODEL_CONTEXT_WINDOW", 128_000, 32_000),
        reasoning_efforts=efforts, default_reasoning_effort=default,
        max_tokens_param=_env_choice("DRA_MODEL_MAX_TOKENS_PARAM", MAX_TOKENS_PARAMS))
    return {m: spec for m in OPENAI_MODELS}


@dataclass(frozen=True)
class DeploymentProfile:
    # Selectable models; the first is the default main and sub-agent model.
    models: Tuple[str, ...]
    # base64 image bytes held in context at once (vision.VisionWindow) — every
    # model round re-sends the whole message list.
    vision_total_b64_max_bytes: int
    computer_use_max_tokens: int
    # How much conversation history a scheduled turn carries (it sits in the
    # never-compacted head, so it must leave room in the window).
    scheduled_history_max_messages: int
    scheduled_history_max_chars: int
    # Where dra-subagent's model loop runs (DRA_SUBAGENT_MODE overrides):
    #   "sandbox": the CLI calls the model API from inside the e2b sandbox
    #              (cli_tools/dra_subagent.py) — needs the model key there;
    #   "host":    subagent_host runs the loop on the backend and only the
    #              bash in the sandbox — for an endpoint the e2b egress cannot
    #              reach (a server on this machine or its network).
    subagent_mode: str = "sandbox"
    # Output tokens a round may use; reserved inside the context window.
    max_tokens: int = 64_000


SUBAGENT_MODES = ("sandbox", "host")


PROFILES: Dict[str, DeploymentProfile] = {
    # DeepSeek's own limits are generous (48 MiB request body, 64 MiB of
    # images); the binding constraint is ours — see config.vision_*.
    "deepseek": DeploymentProfile(
        models=(DEEPSEEK_VISION_MODEL,),
        vision_total_b64_max_bytes=30 * 1024 * 1024,
        computer_use_max_tokens=8192,
        scheduled_history_max_messages=20, scheduled_history_max_chars=200_000,
        subagent_mode="sandbox"),
    # Any OpenAI-compatible endpoint, described by DRA_MODEL_*. Cautious limits:
    # the endpoint's own are unknown. `host`, so one on this machine (Ollama,
    # vLLM) works too and the key never enters a sandbox.
    "openai": DeploymentProfile(
        models=OPENAI_MODELS,
        vision_total_b64_max_bytes=8_000_000,
        computer_use_max_tokens=4096,
        scheduled_history_max_messages=10, scheduled_history_max_chars=40_000,
        subagent_mode="host",
        max_tokens=_env_int("DRA_MODEL_MAX_TOKENS", 16_384, 4096)),
}


def _merge_private_profiles() -> None:
    """A private checkout may carry its own models and profiles in the package
    `javis_private`; the public one has none."""
    try:
        from javis_private.profiles import register
    except ModuleNotFoundError as e:
        if e.name not in ("javis_private", "javis_private.profiles"):
            raise
        return
    specs, profiles = register(ModelSpec, DeploymentProfile)
    MODEL_SPECS.update(specs)
    PROFILES.update(profiles)


_merge_private_profiles()


def _profile_name() -> str:
    name = os.environ.get("DRA_MODEL_PROFILE", "").strip() or "deepseek"
    if name not in PROFILES:
        # Fail at boot, not on the first request: a typo would otherwise
        # silently serve the wrong provider with the wrong key.
        raise ValueError(f"DRA_MODEL_PROFILE={name!r} — known profiles: {sorted(PROFILES)}")
    return name


MODEL_PROFILE = _profile_name()
PROFILE = PROFILES[MODEL_PROFILE]


def _check_openai_profile() -> None:
    missing = [n for n in ("DRA_MODEL_BASE_URL", "DRA_MODEL_API_KEY") if not os.environ.get(n, "").strip()]
    if not OPENAI_MODELS:
        missing.append("DRA_MODEL_NAME")
    if missing:
        raise ValueError(f"DRA_MODEL_PROFILE=openai needs {', '.join(missing)} "
                         "(a local server without keys still needs some value as the key)")
    spec = MODEL_SPECS[PROFILE.models[0]]
    if PROFILE.max_tokens * 2 > spec.context_window:
        raise ValueError(f"DRA_MODEL_MAX_TOKENS={PROFILE.max_tokens} leaves too little of "
                         f"DRA_MODEL_CONTEXT_WINDOW={spec.context_window} (at most half)")
    if spec.max_tokens_param != "max_tokens" and os.environ.get("DRA_SUBAGENT_MODE", "").strip() == "sandbox":
        raise ValueError("DRA_SUBAGENT_MODE=sandbox cannot be used with DRA_MODEL_MAX_TOKENS_PARAM="
                         f"{spec.max_tokens_param} (the sandbox CLI sends max_tokens)")


if MODEL_PROFILE == "openai":
    MODEL_SPECS.update(_openai_specs())
    _check_openai_profile()


def _sandbox_backend() -> str:
    backend = os.environ.get("DRA_SANDBOX_BACKEND", "").strip().lower() or "e2b"
    if backend not in ("e2b", "docker"):
        raise ValueError(f"DRA_SANDBOX_BACKEND must be 'e2b' or 'docker', got {backend!r}")
    return backend


def _docker_bin() -> str:
    """DRA_DOCKER_BIN, else `docker` on PATH, else where Docker Desktop puts
    it (a GUI install does not always add it to the PATH a service sees)."""
    explicit = os.environ.get("DRA_DOCKER_BIN", "").strip()
    if explicit:
        return explicit
    import shutil
    found = shutil.which("docker")
    if found:
        return found
    for path in (os.path.expanduser("~/.docker/bin/docker"), "/usr/local/bin/docker",
                 "/opt/homebrew/bin/docker", "/Applications/Docker.app/Contents/Resources/bin/docker"):
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    return "docker"


def _computer_use_enabled() -> bool:
    if os.environ.get("DRA_COMPUTER_USE", "1") in ("0", "false", "False"):
        return False
    # The desktop is always an e2b sandbox. A docker deployment without e2b
    # keys has none, so the tools are not offered at all.
    return _sandbox_backend() == "e2b" or bool(os.environ.get("e2b_api_keys", "").strip())


def _subagent_mode() -> str:
    mode = os.environ.get("DRA_SUBAGENT_MODE", "").strip() or PROFILE.subagent_mode
    if mode not in SUBAGENT_MODES:
        raise ValueError(f"DRA_SUBAGENT_MODE={mode!r} — one of {SUBAGENT_MODES}")
    return mode

# Every model in the registry streams reasoning_content and accepts images.
THINKING_MODELS = set(MODEL_SPECS)
VISION_MODELS = set(MODEL_SPECS)


def reasoning_efforts(model: str) -> Tuple[str, ...]:
    spec = MODEL_SPECS.get(model)
    return spec.reasoning_efforts if spec else ()


def default_reasoning_effort(model: str) -> Optional[str]:
    spec = MODEL_SPECS.get(model)
    return spec.default_reasoning_effort if spec else None


def thinking_kwargs(model: str, enabled: bool, effort: Optional[str] = None) -> Dict[str, Any]:
    """Request kwargs that switch `model`'s thinking on/off and, when on, set
    its depth — the one place that knows each provider's spelling. `effort`
    is dropped for a model without the knob (and while thinking is off)."""
    spec = MODEL_SPECS.get(model)
    if spec is None:
        return {}
    kwargs: Dict[str, Any] = {}
    if spec.thinking_style == "qwen":
        kwargs["extra_body"] = {"chat_template_kwargs": {"enable_thinking": enabled}}
    elif spec.thinking_style == "deepseek":
        kwargs["extra_body"] = {"thinking": {"type": "enabled" if enabled else "disabled"}}
    if enabled and effort and effort in spec.reasoning_efforts:
        kwargs["reasoning_effort"] = effort
    return kwargs


# ============================================================================
# Configuration
# ============================================================================


def _valid_timezone(name: Optional[str]) -> Optional[str]:
    """`name` if it is an IANA zone this host's tz database knows, else None."""
    from zoneinfo import ZoneInfo
    name = (name or "").strip()
    if not name or name.startswith(("/", ":")) or ".." in name:
        return None
    try:
        ZoneInfo(name)
    except Exception:
        return None
    return name


def detect_host_timezone() -> str:
    """The deployment machine's IANA time zone: $TZ, then /etc/timezone
    (Debian/Ubuntu), then the /etc/localtime symlink (…/zoneinfo/Area/City —
    Linux and macOS alike). "UTC" when none of them names a zone."""
    candidates = [os.environ.get("TZ", "").lstrip(":")]
    try:
        with open("/etc/timezone") as fh:
            candidates.append(fh.read().strip())
    except OSError:
        pass
    try:
        target = os.path.realpath("/etc/localtime")
        if "/zoneinfo/" in target:
            candidates.append(target.split("/zoneinfo/", 1)[1])
    except OSError:
        pass
    for name in candidates:
        if _valid_timezone(name):
            return name
    return "UTC"


def _sandbox_timezone() -> str:
    explicit = os.environ.get("DRA_SANDBOX_TZ", "").strip()
    if explicit:
        if _valid_timezone(explicit):
            return explicit
        logging.getLogger("javis").warning(
            f"DRA_SANDBOX_TZ={explicit!r} is not a known time zone — using the host's")
    return detect_host_timezone()


def _native_notify_default() -> bool:
    import shutil
    mode = os.environ.get("JAVIS_NATIVE_NOTIFY", "auto").strip().lower()
    if mode in ("0", "false", "off", "no"):
        return False
    # "auto" and "1" alike: only where osascript exists (forcing it on
    # elsewhere could only fail).
    return sys.platform == "darwin" and shutil.which("osascript") is not None


@dataclass
class AgentConfig:
    # Main agent model (thinking mode) — the profile's first model.
    model_name: str = PROFILE.models[0]
    # Sub-agent model (non-thinking mode by default). Same model: sub-agents
    # call `dra-look` too, so they need vision as much as the main agent.
    subagent_model_name: str = PROFILE.models[0]

    models_list: List[str] = field(default_factory=lambda: list(PROFILE.models))
    models_api: Dict[str, str] = field(default_factory=lambda: {
        m: MODEL_SPECS[m].base_url for m in PROFILE.models})
    models_key: Dict[str, str] = field(default_factory=lambda: {
        m: os.environ.get(MODEL_SPECS[m].api_key_env, "") for m in PROFILE.models})

    # Sampling params — thinking models ignore these for reasoning generation
    temperature: float = 1.3
    top_p: float = 0.9
    frequency_penalty: float = 1.0
    max_tokens: int = PROFILE.max_tokens
    subagent_max_tokens: int = PROFILE.max_tokens

    # A safety cap against runaway loops and cost — NOT the context guard
    # (that is compaction below). GUI work made 80 too tight: every look /
    # click / scroll of a `dra-desktop` step is a round, and a long reading task
    # driven that way ran out at 200 too.
    max_tool_calls: int = 250
    each_search_max_result: int = 10
    sandbox_timeout: int = 180 * 60
    # How an e2b workspace outlives a turn (javis.md §P3.27): "pause" — one
    # sandbox per conversation, paused between turns (e2b_persist.py) — or
    # "snapshot", the per-turn OSS zip of DRA. DRA_E2B_PERSIST.
    e2b_persist: str = field(default_factory=lambda: (
        os.environ.get("DRA_E2B_PERSIST", "pause").strip().lower() or "pause"))
    # Host reads of a paused workspace (P2): a resumed sandbox's timeout (it
    # pauses itself after it, on_timeout), and how long after the last read
    # it is paused again.
    e2b_host_read_timeout: int = 300
    e2b_host_pause_after: int = 20
    # P3: backups (only with a private bucket), housekeeping, templates.
    e2b_backup_interval_hours: float = 24
    e2b_idle_kill_days: float = 30
    e2b_housekeeping_interval: int = 6 * 3600
    e2b_housekeeping_first_delay: int = 120
    # Bump when the sandbox template is rebuilt: scripts/migrate_e2b_workspaces.py
    # moves workspaces whose sandbox carries an older one.
    e2b_template_version: str = field(default_factory=lambda: os.environ.get(
        "DRA_E2B_TEMPLATE_VERSION", "1").strip() or "1")
    # Where the CODE sandbox runs: "e2b" (cloud microVM, the default and the
    # multi-user deployments) or "docker" (a local container per turn, for a
    # single-user machine — docker_sandbox.py). With docker the conversation's
    # workspace is a host directory mounted at /home/user: no snapshot, no
    # per-file upload, files are served from disk.
    sandbox_backend: str = field(default_factory=_sandbox_backend)
    docker_bin: str = field(default_factory=_docker_bin)
    docker_image: str = field(default_factory=lambda: os.environ.get("DRA_DOCKER_IMAGE", "").strip() or "dra-sandbox:local")
    # Optional `docker run` limits (e.g. "4g", "2"); empty = Docker's default.
    docker_memory: str = field(default_factory=lambda: os.environ.get("DRA_DOCKER_MEMORY", "").strip())
    docker_cpus: str = field(default_factory=lambda: os.environ.get("DRA_DOCKER_CPUS", "").strip())
    # Processes per container. Inside it `ulimit -u` is unlimited, and a fork
    # bomb would take the whole Docker VM (every other container) with it.
    # DRA_DOCKER_PIDS_LIMIT=0 (or empty) → no limit.
    docker_pids_limit: str = field(default_factory=lambda: (
        lambda v: "" if v in ("0", "-1") else v)(os.environ.get("DRA_DOCKER_PIDS_LIMIT", "4096").strip()))
    # One directory per conversation: <workspace_root>/<conversation id>/.
    workspace_root: str = field(default_factory=lambda: os.path.abspath(
        os.environ.get("DRA_WORKSPACE_DIR", "").strip() or data_path("workspaces")))
    # Custom e2b templates (scripts/build_sandbox_templates.py) with the pinned
    # sandbox deps / the desktop's CJK font baked in. Empty → e2b's default
    # templates + install at sandbox start (the original path). A template
    # that cannot be created from (deleted, typo) falls back to the default.
    sandbox_template: str = field(default_factory=lambda: os.environ.get("DRA_SANDBOX_TEMPLATE", "").strip())
    desktop_template: str = field(default_factory=lambda: os.environ.get("DRA_DESKTOP_TEMPLATE", "").strip())
    # The code sandbox gets placeholder API keys; e2b's egress proxy injects
    # the real ones into requests to the model / Tavily hosts (sandbox_secrets).
    # Falls back to env-var keys when the secrets cannot be synced. 0 = always
    # env vars (the pre-2026-10-27 behaviour).
    sandbox_secrets: bool = field(
        default_factory=lambda: os.environ.get("DRA_SANDBOX_SECRETS", "1") not in ("0", "false", "False"))
    # Where dra-subagent's model loop runs — see DeploymentProfile.subagent_mode.
    subagent_mode: str = field(default_factory=_subagent_mode)
    # In "sandbox" mode the CLI calls the model API from inside the sandbox, so
    # the model key is synced as an egress secret too; in "host" mode the
    # sandbox needs none (it gets a placeholder and no model secret is synced).
    sandbox_needs_model_key: bool = field(default_factory=lambda: _subagent_mode() == "sandbox")
    # Per sub-agent run (→ DRA_SUBAGENT_MAX_TOOLS). 80 stopped 6 of 113 runs on the
    # gateway while the slowest command took 1365 s of the time budget (2026-11-06).
    subagent_max_tool_calls: int = 150
    # Sub-agent nesting cap: levels below the main agent (→ DRA_SUBAGENT_MAX_DEPTH).
    # Same in both sub-agent modes. Each level has its own tool budget and the
    # time budget barely shrinks per level, so without it a parallel fan-out
    # (3 → 9 → 27 → 81 agents) was bounded by nothing but the clock.
    subagent_max_depth: int = 3
    # Host mode: run commands as written and serve `dra-subagent` over the
    # sub-agent bridge (subagent_bridge.py) instead of parsing bash to intercept
    # it. DRA_SUBAGENT_BRIDGE=0 falls back to the parser (one release).
    subagent_bridge: bool = field(default_factory=lambda: os.environ.get(
        "DRA_SUBAGENT_BRIDGE", "1").strip().lower() not in ("0", "false", "no", "off"))
    # Worker threads for blocking I/O (asyncio.to_thread: e2b calls, files).
    # A sandbox command holds one for its whole run — with the bridge, a
    # command that starts sub-agents holds it while they run their own
    # commands, so the default pool (cpu + 4, 8 on a 4-core server) could run
    # out on a fan-out and wait on itself.
    blocking_io_threads: int = 128
    subagent_result_max_length: int = 80000
    # Max chars of one tool output stream fed back to the model. Past it,
    # context_compaction.clip_output keeps the head (2/3) AND the tail (1/3) —
    # errors, tracebacks and summary lines sit at the end — and the whole
    # stream is saved in the sandbox (tool_output_spill_dir) for the agent to
    # read on demand. 60K: big enough for a full page extract or a long log,
    # small enough that a single dump cannot eat the window by itself.
    tool_stdout_max_length: int = 60000
    tool_stderr_max_length: int = 10000
    # Where an oversized output is saved (workspace-relative; temp/ is never
    # eagerly uploaded, so it stays out of the result cards). Larger streams
    # are saved up to this many chars.
    tool_output_spill_dir: str = "temp/tool_outputs"
    tool_output_spill_max_chars: int = 20_000_000
    # Background sub-agents (`dra-subagent … --background`, background_agents.py):
    # at most this many run at once; `dra-agents wait` defaults to / is capped
    # at these seconds; a finish notification carries this much of the result
    # (the whole of it is in <work_dir>/result.md and `dra-agents result`).
    bg_agents_max_running: int = 6
    bg_agents_wait_default: int = 600
    bg_agents_wait_max: int = 2700
    bg_agent_notice_max_chars: int = 20000
    # Tool calls the model emits in ONE round run concurrently (consecutive
    # execute_bash calls; edit_file is a barrier). Results still come back in
    # order. Kill switch: DRA_PARALLEL_TOOLS=0.
    parallel_tool_calls: bool = field(
        default_factory=lambda: os.environ.get("DRA_PARALLEL_TOOLS", "1") not in ("0", "false", "False"))

    # ── edit_file (file_editor.py) ──
    # Largest file edit_file reads or rewrites (it round-trips the whole file
    # through the host). Anything bigger is data, not a document — use bash.
    edit_file_max_bytes: int = 10 * 1024 * 1024
    # A `view` returns at most this many chars of numbered lines, cut at a line
    # boundary with a note to page with view_range — below the generic stdout
    # cap, so the outer truncation never cuts a line in half silently.
    edit_view_max_chars: int = 50000

    bash_timeout_default: int = 600
    # Host-side e2b timeout for a command that runs `dra-subagent`. It must sit
    # well ABOVE the sub-agent's own budget (subagent_max_timeout): the
    # sub-agent only checks its clock between rounds, so after the last check
    # it can still run one model call + one command + its closing summary.
    # With the two equal, the host dropped the connection first and every
    # result of the command — including parallel `& wait` siblings — was lost.
    bash_timeout_subagent: int = 3900
    # The sub-agent's own wall-clock budget (the in-sandbox CLI clamps
    # `--timeout` to this; it reads it from DRA_SUBAGENT_MAX_TIMEOUT).
    subagent_max_timeout: int = 3000

    # ── Context compaction (context_compaction.py) ──
    # Every round re-sends the whole turn, and a long turn (deep research, and
    # especially GUI work where every look / click / scroll is a round) grows
    # the message list until it no longer fits the window — the round then 400s
    # and the whole turn is lost (no summary, no snapshot).
    #
    # Compaction rewrites ONLY the message list: the head (system + history +
    # this turn's question) and the newest rounds stay verbatim, the middle
    # folds into one 7-section note. Rewriting history invalidates the prompt
    # cache from that point on, so it fires LATE (near the window) and cuts
    # DEEP — one cache miss per long turn, not one per round.
    #
    # Windows come from MODEL_SPECS (documented / measured per model, keyed
    # by model so a rename can't silently fall back to the conservative
    # default); each includes the output reservation, which both DeepSeek and
    # vLLM count against the window.
    context_window_tokens: Dict[str, int] = field(default_factory=lambda: {
        m: spec.context_window for m, spec in MODEL_SPECS.items()})
    context_window_default: int = 131_072     # unknown model → assume the small window
    context_compact_ratio: float = 0.80       # of (window - max_tokens): compact past this
    context_keep_recent_rounds: int = 4       # at most this many newest rounds kept verbatim…
    context_tail_budget_ratio: float = 0.25   # …and only while they fit this share of the threshold
    context_compact_min_gain_tokens: int = 6000  # skip when the foldable part is smaller (note costs ~2-3k)
    context_compact_summary_max_tokens: int = 6000
    context_max_compactions: int = 8          # per turn (main loop and each sub-agent)

    # turn_records.py: the earlier turns' process, as files a follow-up turn can
    # search. Oldest turns are left out past this total.
    turn_records_max_chars: int = 20_000_000

    # ── Computer use (E2B Desktop sandbox) ──
    # A second, on-demand sandbox (Ubuntu XFCE + Chrome + noVNC) for GUI
    # tasks, coexisting with the code-interpreter sandbox. The LLM loop that
    # decides the actions always runs host-side: the desktop sandbox is only
    # reachable with e2b credentials, which the code sandbox does not have.
    # Kill switch: DRA_COMPUTER_USE=0.
    computer_use_enabled: bool = field(default_factory=_computer_use_enabled)
    # Empty → subagent_model_name. Reserved slot for a stronger
    # vision/GUI-grounding model if one becomes available.
    computer_use_model: str = ""
    # Tool calls per GUI task, then one forced summary round. 30 stopped 11 of 23
    # tasks on the gateway, in 135-460 s (2026-11-06). This
    # loop has no compaction, so its text grows: connect it before going far past this.
    computer_use_max_steps: int = 60
    computer_use_max_tokens: int = PROFILE.computer_use_max_tokens  # CU replies are short: an action + one line of narration
    computer_use_resolution: Tuple[int, int] = (1024, 720)
    computer_use_dpi: int = 96
    computer_use_desktop_timeout: int = 30 * 60   # desktop sandbox idle cap (re-armed at each step of a task)
    computer_use_overall_timeout: int = 30 * 60   # wall-clock cap per GUI task, then the forced summary round
    computer_use_stream: bool = True             # VNC view-only stream (frontend 旁观 window)
    # Screenshots ride EVERY model round of the CU loop; the rolling window
    # (computer_use_screenshot_window) bounds how many are in context at once,
    # and this per-shot target keeps a long task well inside the request-body
    # limits of the provider.
    computer_use_screenshot_b64_max_bytes: int = 110_000
    computer_use_screenshot_window: int = 5
    # Human takeover auto-releases after this long: a forgotten takeover
    # (closed tab, switched conversation) would otherwise park the agent's
    # next GUI action — and so the whole turn — indefinitely.
    computer_use_takeover_max_seconds: int = 600
    # Agent-initiated hand-off ("ask-human"): the agent asks the user to do a
    # step only a human can (log in, captcha, 2FA, confirm a payment…) and
    # parks until the user clicks 完成 / 跳过 — or this many seconds of nobody
    # responding. Capped per turn so a confused agent can't nag forever.
    computer_use_handoff_timeout: int = 900
    computer_use_handoff_max_per_turn: int = 3

    # ── General human-in-the-loop questions (dra-ask) ──
    # The main agent can ask a clarifying question mid-turn without a desktop
    # sandbox. The command parks the tool call until the user answers in the
    # browser card or the timeout fires; every non-answer tells the model to
    # continue with a stated assumption instead of re-asking. Kill switch:
    # DRA_HUMAN_ASK=0 (also removes the prompt section).
    human_ask_enabled: bool = field(
        default_factory=lambda: os.environ.get("DRA_HUMAN_ASK", "1") not in ("0", "false", "False"))
    human_ask_timeout: int = 300          # default seconds to wait for an answer
    human_ask_timeout_min: int = 5        # floor for --timeout
    human_ask_timeout_max: int = 1800     # ceiling for --timeout
    human_ask_max_per_turn: int = 3       # questions per turn (desktop has its own cap)
    human_ask_prompt_max_chars: int = 2000
    human_ask_max_options: int = 6
    human_ask_option_max_chars: int = 200
    human_ask_answer_max_chars: int = 4000
    human_ask_default_max_chars: int = 500

    # ── Scheduled tasks (定时任务) ──
    # An in-process scheduler (single uvicorn worker) fires the user's saved
    # research prompts on a schedule. Each fire is an ordinary detached run
    # (run_registry), so it shows in the sidebar, can be watched live and
    # stopped like any turn. Kill switch: DRA_SCHEDULER=0 stops the loop —
    # tasks stay editable but never fire.
    scheduler_enabled: bool = field(
        default_factory=lambda: os.environ.get("DRA_SCHEDULER", "1") not in ("0", "false", "False"))
    scheduler_tick_seconds: int = 20            # max sleep between due-checks
    scheduled_default_timezone: str = field(
        default_factory=lambda: os.environ.get("DRA_SCHEDULE_TZ", "Asia/Shanghai"))
    # The sandboxes' clock zone (code + desktop): `date`, python's now(),
    # file times and the desktop's panel clock / browser follow it, and the
    # system prompt's date is computed in it. e2b sandboxes boot in UTC, so
    # without this the agent was told the host's date (Asia/Shanghai) while
    # `date` in its shell said UTC — 8 h apart, a different DAY from 00:00 to
    # 08:00 Beijing time. Default: the deployment machine's zone; set
    # DRA_SANDBOX_TZ when that is not the users' zone (cloud servers are
    # often UTC).
    sandbox_timezone: str = field(default_factory=_sandbox_timezone)
    # Every fire costs a sandbox and a full research turn — these are cost
    # guards, not technical limits.
    scheduled_max_tasks_per_user: int = 20
    scheduled_max_concurrent_runs: int = 2      # scheduled fires in flight at once (manual "run now" bypasses)
    scheduled_min_interval_hours: int = 1
    scheduled_max_interval_hours: int = 24 * 7
    scheduled_name_max_chars: int = 60
    scheduled_prompt_max_chars: int = 8000
    # A fire found overdue (backend down, laptop asleep) by more than this is
    # recorded as `missed` instead of run late; within it, the missed
    # occurrences coalesce into ONE catch-up run.
    scheduled_misfire_grace_seconds: int = 6 * 3600
    # Auto-pause after this many failed runs in a row (cancelled ≠ failed).
    scheduled_max_consecutive_failures: int = 3
    # "Continue" mode replays the task conversation's recent turns as history.
    # Both caps apply (oldest dropped first): the history is part of the
    # turn's head, which compaction never folds, so its size must be bounded
    # here or a long-lived task eventually overflows the window. Per profile:
    # a 262K window (CJK ≈ one token per character) needs far tighter caps
    # than a 1M one.
    scheduled_history_max_messages: int = PROFILE.scheduled_history_max_messages
    scheduled_history_max_chars: int = PROFILE.scheduled_history_max_chars
    scheduled_runs_keep_per_task: int = 100     # older run records are pruned

    # ── Javis: the always-on main line (docs/architecture/javis.md) ──
    # The worker turns queued events (dra-later follow-ups, tasks in `javis`
    # mode) into main-line turns. JAVIS_WORKER=0 stops it (events still queue
    # up and run once it is back on).
    javis_worker_enabled: bool = field(
        default_factory=lambda: os.environ.get("JAVIS_WORKER", "1") not in ("0", "false", "False"))
    javis_worker_tick_seconds: int = 15         # max sleep between inbox checks
    javis_event_max_attempts: int = 4           # an event whose turns keep failing is failed, and the owner told
    javis_event_retry_delays: Tuple[int, ...] = (60, 300, 1200)   # seconds before the next try
    javis_batch_max_events: int = 50            # events folded into one turn at most
    # The main line never ends, so its history is capped for EVERY turn, typed or
    # event-started (javis.cap_history): the head (system + history + question)
    # is exempt from compaction, and an uncapped one would outgrow the window.
    # Older turns stay greppable in /tmp/dra_history (turn_records).
    javis_history_max_messages: int = 30
    javis_history_max_chars: int = 60_000
    # The window's start moves in steps of this many messages, not one turn at
    # a time: a start that slid every turn changed the prompt right after the
    # system message, so no turn could reuse the previous one's prompt cache.
    javis_history_step_messages: int = 10
    javis_event_text_max_chars: int = 8000      # one message's text in the turn
    javis_notify_max_chars: int = 2000          # one dra-notify notice
    javis_notify_max_per_turn: int = 3          # a runaway loop must not spam the owner
    javis_notify_max_files: int = 5             # `dra-notify --file` attachments (cli_tools/dra_notify.MAX_FILES)
    # dra-notify also raises a native desktop notification on the host itself
    # (macOS: osascript) — only while no web UI of the owner is connected
    # (javis.md §P3.19): an open tab shows its own toast / browser
    # notification, whose click opens the main line. So it reaches the owner
    # with the browser closed. JAVIS_NATIVE_NOTIFY = auto (default: on a Mac) | 1 | 0.
    javis_native_notify: bool = field(default_factory=lambda: _native_notify_default())
    # Web Push (javis_push.py, javis.md §P3.23): every notice also goes,
    # encrypted, to the owner's subscribed browsers, so it arrives with no tab
    # open; osascript is then only the fallback for an owner without any.
    # JAVIS_PUSH=0 turns it off. The VAPID key is made on first use and stays
    # on the host (0600, git-ignored). The contact is the JWT's `sub` claim
    # the push services ask for; never the owner's own address by default.
    javis_push_enabled: bool = field(default_factory=lambda: os.environ.get("JAVIS_PUSH", "1").strip() != "0")
    javis_vapid_key_file: str = field(default_factory=lambda: os.path.abspath(
        os.environ.get("JAVIS_VAPID_KEY_FILE", "").strip() or data_path("javis_vapid.pem")))
    javis_push_contact: str = field(default_factory=lambda: os.environ.get(
        "JAVIS_PUSH_CONTACT", "").strip() or "mailto:javis@example.com")
    javis_push_max_subscriptions: int = 10      # browsers per owner; the least recently seen goes
    javis_push_ttl_seconds: int = 12 * 3600     # older than this, the unread badge has it
    javis_push_timeout_seconds: int = 10
    javis_push_max_failures: int = 5            # consecutive non-2xx before a subscription is dropped
    javis_push_body_max_chars: int = 180
    javis_later_max_pending: int = 50           # follow-ups the agent may have set at once
    # dra-task (javis_tasks.py): long work leaves the main line for a linked
    # ordinary conversation; its end comes back as a `task` event.
    javis_task_max_running: int = 3             # tasks running at once; more wait queued
    javis_task_max_queued: int = 10
    javis_task_brief_max_chars: int = 12_000    # the brief rides one marker line
    javis_task_title_max_chars: int = 80
    javis_task_summary_max_chars: int = 2000    # head of the answer carried by the event
    javis_task_list_recent: int = 10            # finished tasks shown by list / turn context
    javis_task_strip_hours: int = 24            # the main line's strip: tasks ended this recently
    javis_task_strip_max: int = 12              # … at most this many chips (the 后台 page has all)
    javis_task_files_max_listed: int = 300      # dra-task files: entries shown
    javis_task_get_max_files: int = 20          # dra-task get: files per call
    javis_task_get_max_bytes: int = 20 * 1024 * 1024   # dra-task get: one file
    javis_task_questions_max: int = 3           # dra-ask --javis, per task round
    javis_task_question_wait: int = 300         # seconds before an unanswered one goes to the owner
    javis_owner_rounds_max_lines: int = 8       # the owner's own rounds in tasks, per turn context
    javis_task_event_retries: int = 2           # dra-task retry from event turns, per task
    # The main line's workspace is swept by the host, not judged by a model
    # (javis_workspace.py, javis.md §P3.6): where a file is says how long it
    # lives. Scratch (temp/, loose files at the top) and reading copies
    # (tasks/, fetched again with `dra-task get`) go after these ages; what
    # must last is kept in outputs/ or research/<topic>/, never swept.
    javis_sweep_scratch_hours: int = 48
    javis_sweep_copies_days: int = 14
    javis_sweep_cache_days: int = 7             # ~/.cache (pip, npm): files untouched this long
    javis_sweep_interval_hours: int = 6         # at most this often, at the start of a main-line turn
    javis_task_progress_max_chars: int = 1200   # where a failed / stopped task had got to, in its event
    turn_checkpoint_seconds: float = 10.0       # turn_checkpoints.py: at most this often
    javis_task_send_max_chars: int = 4000       # dra-task send: one message
    # dra-task start / send --file (javis_handover.py). Copied as a stream, so
    # the caps are about disk, not memory.
    javis_handover_max_files: int = 20
    javis_handover_max_bytes: int = 1024 ** 3               # one file, docker (local disk)
    javis_handover_max_bytes_e2b: int = 200 * 1024 * 1024   # one file, over the network
    javis_handover_max_total_bytes: int = 2 * 1024 ** 3     # one command
    javis_handover_keep_free_bytes: int = 2 * 1024 ** 3     # disk left after the copies
    # Where files wait for a task that has not started yet; owner-only.
    javis_handover_dir: str = field(default_factory=lambda: os.path.abspath(
        os.environ.get("JAVIS_HANDOVER_DIR", "").strip() or data_path("handover")))
    sandbox_handover_dir: str = "from_javis"    # in a task's workspace
    javis_threads_max_chars: int = 6000         # javis-threads.md shown in the prompt
    javis_notice_rules_max_chars: int = 3000    # javis-notice-rules.md shown in the turn context (§P3.24)
    javis_feedback_max_lines: int = 20          # ratings of notices carried into one turn context
    javis_feedback_note_max_chars: int = 300
    # dra-watch (javis_watch.py): deterministic checks on the host, no model
    # call until a condition holds. JAVIS_WATCH_MIN_INTERVAL lowers the floor
    # for tests only — every check is a fetch from this machine.
    javis_watch_enabled: bool = field(
        default_factory=lambda: os.environ.get("JAVIS_WATCH", "1") not in ("0", "false", "False"))
    javis_watch_min_interval_seconds: int = field(
        default_factory=lambda: int(os.environ.get("JAVIS_WATCH_MIN_INTERVAL", "300")))
    javis_watch_default_interval_seconds: int = 1800
    javis_watch_max_active: int = 20            # active watches per owner
    javis_watch_fetch_max_bytes: int = 2 * 1024 * 1024
    javis_watch_timeout_seconds: int = 20
    javis_watch_max_errors: int = 6             # consecutive failures before a watch pauses
    javis_watch_concurrency: int = 4
    javis_watch_feed_items_max: int = 10        # new feed entries carried into one event

    # ── Vision (native multimodal input) ──
    # DeepSeek's own limits are generous: 32 MiB per image, 48 MiB request body,
    # 64 MiB of images per request, 600 images per request, ≤1024 tokens billed
    # per image (and a 4096 px edge cap once a request carries 15+ images — far
    # above our 1568). The binding constraint is *ours*: every model round
    # re-sends the whole message list, so a base64 image costs its bytes once
    # per round for the rest of the turn.
    #
    # The volume numbers below were measured on the now-retired
    # `deepseek-v4-flash-vision-exp` (2026-09-09) and have NOT been re-measured
    # on V4.1 Flash, whose documented per-image ceiling went 384 → 1024 — treat
    # them as indicative and re-probe before tuning the caps. (What *was*
    # re-verified on `deepseek-flash`, 2026-09-10: user-role and tool-role
    # images are both accepted and read correctly, and `prompt_tokens_details`
    # still breaks out no `image_tokens`.) 20 images / ~25 MB in one request:
    # HTTP 200, ~368 prompt tokens per image (linear — nothing silently
    # dropped), the model counted all 20, and round-trip went 1.2s → ~8s versus a
    # single-image request. Caching was probed separately: **image tokens never
    # hit the prompt cache** (0% on a byte-identical repeat, even 90s later), but
    # they do not poison it either — text before AND after an image still caches
    # at 97–100%. So the running cost of a full budget is ~7.4k uncached prompt
    # tokens per round plus the upload, not a lost cache.
    #
    # The two caps are aligned on purpose: 20 images × the 1.5 MB per-image cap
    # is 30 MB, so the count is the knob that actually binds and the byte budget
    # only catches pathological cases.
    #
    # They bound what is IN CONTEXT AT ONCE (vision.VisionWindow), not a
    # per-turn allowance: older dra-look images are evicted to make room. The
    # per-turn version counted down for good — and with a 1M window compaction
    # (the only refund) almost never fires, so a look-heavy turn lost dra-look
    # outright (2026-09-10, a "where is this photo?" turn: 20 images, then five
    # refused looks at the very crops the agent made to read details).
    # Eviction also stops paying for stale images: image tokens never hit the
    # prompt cache (see above), so each one held costs uncached tokens every round.
    vision_max_images_per_turn: int = 20      # images in context at once (per agent loop)
    vision_max_edge: int = 1568               # longest edge after downscale (px)
    vision_jpeg_quality: int = 82
    vision_image_b64_max_bytes: int = 1_500_000            # base64 cap per image
    vision_image_total_b64_max_bytes: int = PROFILE.vision_total_b64_max_bytes  # in context at once (re-sent every round; per profile — some OpenAI-compatible gateways cap request bodies at 10 MB)
    # Eviction hysteresis: once a new image would cross the caps above, the
    # oldest dra-look images are evicted until the window is back under this
    # share of its room — one batch, not one image per look. Replacing an
    # image with a text stub rewrites an early message, so the TEXT after it
    # (which does cache) misses once — measured 2026-10-14 on deepseek-flash:
    # 18.3k-token prompt, warm hit 18176 with the image (only the image's ~150
    # tokens missed); after swapping it for a stub, hit 9472 = exactly the
    # prefix before it, the 8.7k after it all missed, then warm again. With a
    # 1M window that tail can be hundreds of k tokens, so evicting one image
    # per look would re-prefill it every round. Mirrored in
    # cli_tools/dra_subagent.py (drift-guarded).
    vision_window_low_ratio: float = 0.6
    vision_decode_max_bytes: int = 32 * 1024 * 1024        # source files above this are never decoded
    # Decoded-size cap. The byte cap above bounds the *compressed* file; a
    # few-hundred-KB PNG can still declare ~170M pixels (Pillow only warns
    # below 179M) and decode to >1 GB — enough to OOM the single worker and
    # take every in-flight run down with it. Checked from the header, before
    # any pixel is decoded.
    vision_max_pixels: int = 40_000_000

    upload_file_path: str = data_path("uploads") + os.sep
    upload_max_bytes: int = 100 * 1024 * 1024  # per-file cap for /upload
    sandbox_upload_dir: str = "upload"  # sandbox subdir where user uploads land (/home/user/upload/)

    # Projects: a group of conversations sharing instructions + reference
    # files. The files are mirrored read-only into `project/` at the sandbox
    # root at the start of EVERY turn (from one cached zip per project
    # version) and kept out of the workspace snapshot and file scan — so the
    # snapshot never stores a second copy, and an edit or delete takes effect
    # on the next turn instead of leaving the old version behind. Because the
    # bundle travels every turn, the total is capped.
    project_files_path: str = data_path("project_files") + os.sep
    project_bundle_path: str = data_path("project_files", "_bundles") + os.sep
    sandbox_project_dir: str = "project"
    project_max_files: int = 30
    project_file_max_bytes: int = 20 * 1024 * 1024
    project_total_max_bytes: int = 50 * 1024 * 1024
    # The instructions ride the system prompt head, which compaction never
    # folds — ~5k tokens is the ceiling (a 262K window).
    project_instructions_max_chars: int = 8000
    project_name_max_chars: int = 60
    project_prompt_max_files: int = 50
    project_bundle_timeout: int = 300

    # ── Memory (memory.py) ──
    # Markdown files that persist across conversations: user scope (follows
    # the person) and project scope. Stored in the DB, mirrored read-only into
    # `memories/` each turn, written only through edit_file (host-side). The
    # core files ride every system prompt; the rest are listed and read on
    # demand. Kill switch: DRA_MEMORY=0 (no prompt section, no mirror, no writes).
    memory_enabled: bool = field(
        default_factory=lambda: os.environ.get("DRA_MEMORY", "1") not in ("0", "false", "False"))
    sandbox_memory_dir: str = "memories"
    memory_file_max_bytes: int = 64 * 1024
    # Past this, an agent write that does not shrink the file gets a reminder
    # in its result to condense it. A memory file is the current state of a
    # topic; in one deployment a scheduled task's file grew ~4 KB a day as a run log
    # (37 KB by 2026-11-07) because nothing ever said it was getting big.
    memory_file_soft_bytes: int = 16 * 1024
    memory_scope_max_files: int = 50
    memory_scope_max_bytes: int = 1024 * 1024
    # Core file (profile.md / overview.md) as injected into the prompt head,
    # which compaction never folds.
    memory_core_max_chars: int = 4000
    memory_prompt_max_listed: int = 60
    memory_revisions_keep: int = 20
    memory_mirror_timeout: int = 60

    # ── Skills (skills.py) ──
    # Packaged procedures (Agent Skills format: a folder with SKILL.md —
    # YAML frontmatter `name` + `description`, Markdown instructions — plus
    # optional scripts/, references/, assets/). Built-in ones ship in
    # `builtin_skills/`; users add their own (DB). The enabled set is mirrored
    # read-only into `skills/` each turn (never snapshotted); the prompt lists
    # name + description only and the agent reads SKILL.md when a task fits —
    # or the user picks a skill in the composer and its SKILL.md rides that
    # turn's question. Nothing in the sandbox can change a stored skill.
    # Kill switch: DRA_SKILLS=0 (no prompt section, no mirror).
    skills_enabled: bool = field(
        default_factory=lambda: os.environ.get("DRA_SKILLS", "1") not in ("0", "false", "False"))
    sandbox_skills_dir: str = "skills"
    builtin_skills_path: str = os.path.join(CHECKOUT, "builtin_skills")
    # One skill (uncompressed), the uploaded archive itself, all of a user's
    # skills — the enabled ones travel into every turn's sandbox.
    skill_max_files: int = 100
    skill_max_bytes: int = 5 * 1024 * 1024
    skill_upload_max_bytes: int = 10 * 1024 * 1024
    user_skills_max: int = 50
    user_skills_max_bytes: int = 30 * 1024 * 1024
    # The listing rides the system prompt head, which compaction never folds.
    skill_prompt_max_listed: int = 40
    skill_prompt_description_max_chars: int = 400
    # Skills the user picks for one turn: their SKILL.md is put into the question.
    skill_invoke_max: int = 3
    skill_invoke_max_chars: int = 20000
    skill_mirror_timeout: int = 120
    skill_versions_keep: int = 10
    # Phase 3: imports from a URL / GitHub / a share link are reviewed first;
    # the reviewed bytes wait this long for the user's confirm.
    skill_import_ttl_seconds: int = 3600
    skill_fetch_timeout: int = 20
    skill_github_max_requests: int = 40
    skill_usage_days: int = 30
    # Per-skill credentials (encrypted at rest). Unset → derived from
    # JWT_SECRET; rotating either makes stored values unreadable (the UI then
    # asks for them again).
    skill_secrets_key: str = field(default_factory=lambda: os.environ.get("DRA_SKILL_SECRETS_KEY", ""))
    skill_secrets_max_per_skill: int = 5
    # MCP connectors (mcp.py, cli_tools/dra_mcp.py): remote MCP servers a user
    # connects; the agent calls them with `dra-mcp` from the sandbox. Their
    # credentials are header values in the egress proxy's rules (like skill
    # credentials) — never inside the sandbox. Kill switch: DRA_MCP=0.
    mcp_enabled: bool = field(
        default_factory=lambda: os.environ.get("DRA_MCP", "1") not in ("0", "false", "False"))
    user_mcp_servers_max: int = 20
    mcp_prompt_max_listed: int = 20
    mcp_prompt_description_max_chars: int = 300
    # Tool names shown per server in the prompt (the rest via `dra-mcp tools`).
    mcp_prompt_tool_names_max: int = 12
    # "测试连接" on the host: initialize + tools/list, per HTTP request.
    mcp_test_timeout: int = 20
    # The MCP relay of unattended turns (mcp_relay.py, javis.md §P3.25): where
    # the sandbox reaches it (default: host.docker.internal:BIND_PORT on
    # docker, DRA_PUBLIC_BASE_URL/api on e2b, else none), and how long one
    # relayed request may take.
    mcp_relay_base: str = field(default_factory=lambda: os.environ.get("JAVIS_MCP_RELAY_BASE", "").strip().rstrip("/"))
    mcp_relay_timeout_seconds: int = 120
    bind_port: int = field(default_factory=lambda: int(os.environ.get("BIND_PORT", "6333") or 6333))
    # OAuth sign-in (mcp_oauth.py). The callback is
    # {public base}/api/mcp-oauth/callback: DRA_PUBLIC_BASE_URL in production
    # (e.g. https://javis.example.com), else the browser's origin.
    public_base_url: str = field(default_factory=lambda: os.environ.get("DRA_PUBLIC_BASE_URL", "").rstrip("/"))
    mcp_oauth_state_ttl_seconds: int = 900
    # A turn starts with at least this much token life left (refreshed if
    # not); during the turn each token is refreshed this long before expiry.
    mcp_oauth_min_valid_seconds: int = 600
    mcp_oauth_refresh_ahead_seconds: int = 300
    # 测试连接 falls back to a short-lived sandbox when the backend's own
    # network cannot reach the server (e.g. GitHub from mainland China).
    mcp_test_sandbox_fallback: bool = field(
        default_factory=lambda: os.environ.get("DRA_MCP_SANDBOX_TEST", "1") not in ("0", "false", "False"))
    mcp_test_sandbox_timeout: int = 90
    logdir: str = data_path("turn_logs") + os.sep   # one JSON per turn (agent_loop.log_call)
    file_path: str = data_path("files") + os.sep     # result-file copies, legacy share pages

    tavily_api_keys: List[str] = field(default_factory=lambda: [
        k.strip() for k in os.environ.get("TAVILY_API_KEYS", "").split(",") if k.strip()
    ])
    e2b_api_keys: List[str] = field(default_factory=lambda: [
        k.strip() for k in os.environ.get("e2b_api_keys", "").split(",") if k.strip()
    ])

    # Cloud storage (optional — set to empty to disable)
    oss_path: str = os.environ.get("oss_path", "") or "http://oss-cn-hangzhou.aliyuncs.com"
    bucket_name: str = os.environ.get("bucket_name", "")  # no default: OSS stays off without it (_cloud_enabled)
    # Snapshot objects (workspace + desktop) live in their OWN bucket whose
    # ACL is private — structural isolation from the artifacts bucket, so a
    # full workspace / browser session can never be anonymously downloadable
    # even if an object ACL were ever forgotten. Empty → fall back to
    # bucket_name (dev setups without a second bucket).
    snapshot_bucket_name: str = os.environ.get("snapshot_bucket_name", "")
    aliyun_AccessKey_ID: str = os.environ.get("aliyun_AccessKey_ID", "")
    aliyun_AccessKey_Secret: str = os.environ.get("aliyun_AccessKey_Secret", "")

    # Workspace snapshots — cross-turn sandbox state inheritance.
    # At the end of each successful turn the whole /home/user tree is zipped
    # inside the sandbox and uploaded to OSS as ONE private object; the next
    # turn restores it with a single curl+unzip instead of re-downloading
    # every file individually (see SharedSandboxContext.snapshot_workspace).
    snapshot_prefix: str = "snapshots"       # OSS key prefix: snapshots/{conv_id}/{ts}.zip
    snapshot_keep: int = 2                   # snapshots retained per conversation (latest first)
    snapshot_max_bytes: int = 2 * 1024 ** 3  # workspace size cap — beyond this, skip snapshotting
    snapshot_create_timeout: int = 600       # in-sandbox zip, seconds
    snapshot_restore_timeout: int = 600      # in-sandbox download + unzip, seconds
    # The sandbox→OSS PUT of the zip. It runs after the turn's answer has been
    # delivered (agent_loop: `complete` first, snapshot in the tail), so it
    # can afford patience — but each curl attempt must end well before the
    # e2b command does, or `--retry` never gets a turn: both were 600 s on
    # 2026-11-07, and a 21:29 PUT hung the full 600 s with no retry. One
    # attempt gets max(min, zip_size / min_rate) capped at attempt_max; an
    # attempt below 10 KB/s for 60 s is abandoned and retried on a fresh
    # connection; the whole upload is capped at total_max.
    snapshot_upload_min_rate: int = 100 * 1024     # bytes/s an attempt is sized for
    snapshot_upload_attempt_min: int = 120
    snapshot_upload_attempt_max: int = 900
    snapshot_upload_total_max: int = 1800
    # How long a follow-up turn (or /workspace-file) waits for the previous
    # turn's snapshot to finish. Past it, the follow-up proceeds from the
    # state the previous turn persisted before its answer (the older snapshot
    # plus that turn's deliverables — see AgentLoop._mark_workspace_unsaved).
    snapshot_wait_max: int = 600 + 1800 + 120
    workspace_file_wait: int = 20      # /workspace-file, /workspace-archive
    # Dirs never worth persisting (reinstallable caches). `.git` and `temp/`
    # are deliberately NOT here: cloned repos must survive as real repos, and
    # sub-agent redirect files in temp/ are cheap to keep.
    snapshot_exclude_dirs: tuple = ("node_modules", "__pycache__", ".venv", ".cache", ".ipynb_checkpoints")
    # The workspace panel's listing (snapshot manifest, docker live manifest,
    # live workspace_update feed) keeps only this many files, the newest: the
    # whole listing is one JSON blob per conversation open / per changed
    # round, and a cloned repo or an unpacked dataset is easily 10^5 files.
    # The panel says when it is cut (`files_truncated` + `total_files`).
    workspace_list_max_files: int = 5000

    # User uploads live in the same PRIVATE bucket as snapshots, never on the
    # public-read artifacts bucket (they are the user's own documents):
    #   uploads/{conv_id}/{ts}_{name}  (no conversation: uploads/_direct/{uuid}/{name})
    #     the original, kept for the prior_files fallback restore
    #   upload-thumbs/{owner}/{prefixed name}.jpg
    #     the 512px chat-chip thumbnail, served by /upload-thumb to its owner
    #   look-images/{conv_id}/{uuid hex}.jpg
    #     the exact JPEG a dra-look showed the model, for the activity feed;
    #     served by /look-image to the conversation's owner
    # Without OSS the last two are files under preview_dir (preview_store.py).
    upload_object_prefix: str = "uploads"
    upload_thumb_prefix: str = "upload-thumbs"
    look_image_prefix: str = "look-images"
    preview_dir: str = field(default_factory=lambda: os.path.abspath(
        os.environ.get("JAVIS_PREVIEW_DIR", "").strip() or data_path("previews")))

    # Desktop-sandbox snapshot: the desktop machine is killed at turn end like
    # the code sandbox, so its browser SESSION (the Chrome profile = logged-in
    # sites, cookies) would die with it. At turn end the desktop's /home/user
    # (minus outputs/ — already handed into the workspace — and caches) is
    # zipped to a private OSS object; the next turn restores it right after
    # desktop creation, so logins survive across turns.
    desktop_snapshot_prefix: str = "desktop-snapshots"  # OSS key prefix: desktop-snapshots/{conv_id}/{ts}.zip
    desktop_snapshot_keep: int = 2             # retained per conversation (latest first)
    # Where desktop snapshots live (javis.md §P3.22): "oss" (DRA: private
    # bucket, one per conversation), "local" (this host's disk, ONE browser
    # profile per owner, so a login made in one task serves the next; only
    # runs the owner started use it), "off". Default: oss when Aliyun keys are
    # configured, else local.
    desktop_snapshot_store: str = field(default_factory=lambda: os.environ.get(
        "DRA_DESKTOP_SNAPSHOT_STORE", "").strip().lower())
    desktop_profile_dir: str = field(default_factory=lambda: os.path.abspath(
        os.environ.get("JAVIS_DESKTOP_PROFILE_DIR", "").strip() or data_path("desktop_profiles")))
    # The local store reads the zip into memory: a cap well above a real
    # browser profile (~1 MB measured with the caches excluded).
    desktop_local_snapshot_max_bytes: int = 64 * 1024 ** 2
    desktop_snapshot_max_bytes: int = 512 * 1024 ** 2  # /home/user size cap — beyond this, skip
    # The sandbox→OSS upload gets its own, much shorter budget than the
    # in-sandbox zip: a slow link must degrade to "no desktop snapshot", not
    # stall a finished turn (measured: 45 MB exceeded 600 s).
    desktop_snapshot_upload_timeout: int = 240
    # The whole live copy of the owner's paused desktop (zip + transfer). It
    # is only the fallback of a desktop that stays, so a slow one is given up
    # and tried again later; a desktop about to be killed keeps the full
    # snapshot_create_timeout (javis.md §P3.41).
    desktop_live_snapshot_budget: int = 180
    desktop_backup_retry_hours: float = 3
    # One profile per owner in the oss store too (javis.md §P3.28):
    # desktop-profiles/<owner>.zip in the private bucket.
    desktop_profile_prefix: str = "desktop-profiles"
    # The owner's desktop stays alive between runs (javis.md §P3.28):
    # "pause" (default) keeps ONE e2b desktop per owner, paused between the
    # runs the owner started (desktop_persist.py); "off" = a fresh desktop per
    # turn, its profile restored from the store.
    desktop_persist: str = field(default_factory=lambda: (
        os.environ.get("DRA_DESKTOP_PERSIST", "").strip().lower() or "pause"))
    # A live copy of the profile to its store, at most this often (the
    # fallback when the paused desktop is lost).
    desktop_backup_interval_hours: float = 24

    # Only files under these prefixes are uploaded to OSS per-file (they
    # become the user-facing result cards). Everything else is listed in the
    # live workspace manifest and served on demand from the snapshot — a
    # `git clone` producing hundreds of files must not turn into hundreds of
    # OSS uploads.
    eager_upload_prefixes: tuple = ("outputs/",)
    # Uploads run in the background (sandbox_manager.DeliverableUploader): a
    # tool result never waits for them; the turn waits once, before
    # `complete`, for whatever is still in flight.
    eager_upload_concurrency: int = 4
    # A path's first version this turn uploads at once; later versions only
    # once the file has not changed for this long (else at turn end) — a
    # version overwritten before the answer is never needed.
    eager_upload_quiet_seconds: float = 20.0
    # Larger deliverables stay in the workspace (panel + snapshot) and get no
    # card. Same bound as the credential scrub (_REDACT_FILE_MAX_BYTES), which
    # skips bigger files — so nothing unscrubbed reaches the public bucket.
    eager_upload_max_bytes: int = 50 * 1024 ** 2
    eager_upload_read_timeout: int = 600   # one sandbox read of one file
    eager_upload_flush_timeout: int = 600  # turn end: wait for in-flight uploads
    eager_upload_flush_timeout_failed: int = 60  # same, for a failed turn
    workspace_archive_max_bytes: int = 500 * 1024 ** 2  # /workspace-archive size cap
    workspace_file_max_bytes: int = 100 * 1024 ** 2     # /workspace-file per-member cap

    # A model call that fails transiently is retried for this long from its
    # first failure (model_retry.py). 0 = no retries.
    model_retry_max_wait: int = field(
        default_factory=lambda: int(os.environ.get("DRA_MODEL_RETRY_MAX_WAIT", "300")))
    # Silence on a stream that means the connection is dead. Longest gap seen
    # between a tool result and the next model output: 37 s of 5718 rounds on
    # the gateway, 5.9 s of 625 on DeepSeek (2026-11-06).
    model_stream_idle_timeout: int = field(
        default_factory=lambda: int(os.environ.get("DRA_MODEL_STREAM_IDLE_TIMEOUT", "180")))
    model_connect_timeout: int = 15
    request_timeout: int = 1800  # no bytes until it is done: covers a whole non-streaming call

    API_KEY_NAME: str = "DeepResearchAgent"
    # Keys for server-side scripts (auth.get_api_or_jwt_user). Empty = off, the
    # default. NOT the old `API_KEYS`: setup.sh used to copy that one into the
    # web bundle, where every visitor could read it, so it is never honoured.
    API_KEYS: List[str] = field(default_factory=lambda: [
        k.strip() for k in os.environ.get("DRA_API_KEYS", "").split(",") if k.strip()
    ])

    # /docs, /redoc and /openapi.json (public: no login). Off unless asked for.
    api_docs: bool = field(
        default_factory=lambda: os.environ.get("DRA_API_DOCS", "0") in ("1", "true", "True"))

    # Who may create an account: holders of a code from an admin (the default;
    # the first account needs none), or with DRA_REGISTRATION=open anyone.
    registration_open: bool = field(
        default_factory=lambda: os.environ.get("DRA_REGISTRATION", "").strip().lower() == "open")
    # Admins (per-user usage, invites). Empty: the deployment's first account.
    # In invite mode, these names alone may take the code-free first-account slot.
    admin_usernames: frozenset = field(default_factory=lambda: frozenset(
        u.strip() for u in os.environ.get("DRA_ADMIN_USERNAMES", "").split(",") if u.strip()
    ))


config = AgentConfig()

# Matches the 8-hex random prefix added by /upload to prevent name collisions
# and cross-user file access in the shared upload directory.
_UPLOAD_PREFIX_RE = re.compile(r"^[0-9a-f]{8}_")


def strip_upload_prefix(name: str) -> str:
    """Remove the /upload random 8-hex prefix, yielding the user-visible filename.

    The prefix exists only to isolate uploads on the host disk.  Everything
    downstream — sandbox paths, OSS keys, system-prompt listings, file cards —
    should use the stripped name so neither the agent nor the user ever sees it.
    """
    return _UPLOAD_PREFIX_RE.sub("", name)


def is_upload_path(path: str) -> bool:
    """A `files_url` key under `upload/` is one of the turn's uploads.

    `prepare()` keeps uploads in `files_url` because its keys double as the
    `prior_files` restore manifest, but they are inputs, not results: every
    "result files" listing (cards, share page, export) skips them.
    """
    return path.startswith(f"{config.sandbox_upload_dir}/")


def newest_files(files: Dict[str, Any], limit: int) -> Tuple[Dict[str, Any], bool]:
    """(the `limit` most recently modified entries of a path → [mtime, size]
    listing, whether any were dropped). Callers pass their module's
    `config.workspace_list_max_files` (tests patch that one). Entries
    without metadata sort last."""
    if len(files) <= limit:
        return files, False

    def mtime(item):
        v = item[1]
        return v[0] if isinstance(v, (list, tuple)) and v else 0

    return dict(sorted(files.items(), key=mtime, reverse=True)[:limit]), True


def listing_size(files: Dict[str, Any]) -> int:
    """Total bytes of a path → [mtime, size] listing (entries without
    metadata count 0) — the `files_size` that goes with `files_total`."""
    return sum(int(v[1]) for v in files.values()
               if isinstance(v, (list, tuple)) and len(v) > 1 and isinstance(v[1], (int, float)))


def safe_filename(name: str) -> str:
    """
    Strip any directory components from a user-supplied filename.

    Guards against path traversal when the name is later joined onto a
    server-side directory: an absolute path ('/tmp/x') makes os.path.join
    discard the base dir, and '../' escapes it upward. Returns '' for
    empty/invalid names so callers can reject them.
    """
    if not name:
        return ""
    base = os.path.basename(name.replace("\\", "/"))
    if base in ("", ".", ".."):
        return ""
    return base


# ============================================================================
# Secret redaction
# ============================================================================
#
# The sandbox receives real credentials via env vars (Tavily keys + the
# sub-agent model key — see SharedSandboxContext.sandbox_envs), and the main
# agent runs arbitrary bash whose output streams back to the user. Anything
# in the sandbox is therefore readable by the user; this layer scrubs the
# known credential values (and their one-step base64/hex encodings) from
# every channel that leaves the sandbox: tool stdout/stderr (→ model context,
# SSE stream, DB, /share) and generated files (→ OSS, local Downloads copy).
#
# Defense in depth, not a boundary: deliberate multi-step transforms (rev,
# xor, per-char slicing) pass through. Those are covered by credential
# scoping/rotation and audit, not by filtering.

REDACTED_MARKER = "***REDACTED***"
WITHHELD_MARKER = "[输出已拦截:内容包含沙箱凭证 / output withheld: contained sandbox credentials]"

# Values shorter than this are never registered — replacing very short
# strings would mangle unrelated output (and an 11-char "key" isn't one).
_MIN_SECRET_LEN = 12

_WS_RE = re.compile(r"\s+")


class SecretRedactor:
    """Scrubs a fixed set of credential values from text and file bytes.

    For each secret, precomputes the literal value plus its common one-step
    encodings: base64 of the bare value (printf | base64), base64 with a
    trailing newline (echo | base64 — echo appends '\\n', which changes the
    encoding), and lower/upper hex. Plain replacement handles contiguous
    matches; a whitespace-stripped scan catches line-wrapped forms (GNU
    base64 wraps at 76 cols, `xxd -p` at 60) — those can't be spot-replaced,
    so the whole field is withheld instead.
    """

    def __init__(self, secrets: Iterable[str]):
        self._raw: List[str] = [s for s in secrets
                                if s and len(s) >= _MIN_SECRET_LEN]
        # De-duplicate, preserving order, then build once.
        seen = set()
        self._raw = [s for s in self._raw if not (s in seen or seen.add(s))]
        self._variants: List[str] = []
        self._rebuild()

    def _rebuild(self) -> None:
        """Recompute the variant list and publish it with ONE assignment.

        Redaction runs in worker threads (`asyncio.to_thread` around tool
        outputs and file reads) while `add`/`remove` run on the event loop, so
        mutating `_variants` in place — or clearing it before repopulating —
        leaves a window in which `redact()` sees an empty or partial list and
        returns a secret verbatim. Rebinding an already-built list is atomic.
        """
        variants: List[str] = []
        for s in self._raw:
            raw = s.encode()
            variants += [s, base64.b64encode(raw).decode(),
                         base64.b64encode(raw + b"\n").decode(),
                         raw.hex(), raw.hex().upper()]
        # Longest first so an overlapping shorter variant can't leave a
        # recognizable fragment of a longer one behind.
        variants.sort(key=len, reverse=True)
        self._variants = variants

    def _register(self, secret: str) -> bool:
        if not secret or len(secret) < _MIN_SECRET_LEN or secret in self._raw:
            return False
        self._raw.append(secret)
        self._rebuild()
        return True

    def add(self, secret: str) -> bool:
        """Register a runtime-generated secret after construction (e.g. the
        VNC stream password — created per desktop sandbox, so it cannot live
        in _sandbox_secret_values()). Returns False when too short to matter."""
        return self._register(secret)

    def remove(self, secret: str) -> bool:
        """Forget a runtime secret once it is dead (its sandbox was killed).
        Rebuilds the variant list from the remaining secrets."""
        if secret not in self._raw:
            return False
        self._raw = [s for s in self._raw if s != secret]
        self._rebuild()
        return True

    def redact(self, text: str) -> str:
        if not text or not self._variants:
            return text
        for v in self._variants:
            if v in text:
                text = text.replace(v, REDACTED_MARKER)
        stripped = _WS_RE.sub("", text)
        for v in self._variants:
            if v in stripped:
                return WITHHELD_MARKER
        return text

    def redact_bytes(self, content: bytes) -> bytes:
        """Scrub credential values from file content.

        Byte-level replacement first: the secrets are ASCII, and ASCII bytes
        are identical in every ASCII-compatible encoding (UTF-8, GBK,
        latin-1), so this covers text files regardless of their encoding.
        The wrapped-form check needs a decoded view — best-effort UTF-8;
        undecodable (binary) content passes through, which is the accepted
        boundary of this layer (a key inside a zip/docx is not caught).
        """
        if not content or not self._variants:
            return content
        for v in self._variants:
            bv = v.encode()
            if bv in content:
                content = content.replace(bv, REDACTED_MARKER.encode())
        try:
            text = content.decode("utf-8")
        except UnicodeDecodeError:
            return content
        stripped = _WS_RE.sub("", text)
        for v in self._variants:
            if v in stripped:
                return WITHHELD_MARKER.encode()
        return content


    def redact_stream(self, chunks: Iterable[bytes]) -> Iterator[bytes]:
        """`redact_bytes` for content too big to hold: every contiguous value
        and encoding, across chunk borders too. Not the wrapped-form check,
        which needs the whole text."""
        variants = [v.encode() for v in self._variants]      # longest first
        if not variants:
            yield from chunks
            return
        rx = re.compile(b"|".join(map(re.escape, variants)))
        keep = len(variants[0]) - 1
        marker = REDACTED_MARKER.encode()

        def scrub(buf: bytes, limit: int) -> Tuple[bytes, bytes]:
            """(clean output, rest): what starts before `limit` is decided."""
            pos, out = 0, []
            if any(v in buf for v in variants):          # ~2x faster than the regex alone
                for m in rx.finditer(buf):
                    if m.start() >= limit:
                        break
                    out += [buf[pos:m.start()], marker]
                    pos = m.end()
            cut = max(pos, limit)
            out.append(buf[pos:cut])
            return b"".join(out), buf[cut:]

        rest = b""
        for chunk in chunks:
            buf = rest + bytes(chunk)
            if len(buf) <= keep:
                rest = buf
                continue
            out, rest = scrub(buf, len(buf) - keep)
            if out:
                yield out
        out, _ = scrub(rest, len(rest))
        if out:
            yield out


def _sandbox_secret_values() -> List[str]:
    """Every sensitive value injected into sandbox env vars.

    MUST stay in sync with SharedSandboxContext.sandbox_envs / ensure_sandbox
    in sandbox_manager.py — any secret added there needs to be listed here,
    or it streams back to users unredacted. The comma-joined Tavily string is
    included as its own value because that's what $TAVILY_API_KEYS literally
    expands to (its base64/hex differ from the individual keys').
    """
    values = list(config.tavily_api_keys)
    values.append(",".join(config.tavily_api_keys))
    values.append(config.models_key.get(config.subagent_model_name, ""))
    return values


_redactor: Optional[SecretRedactor] = None


def get_secret_redactor() -> SecretRedactor:
    global _redactor
    if _redactor is None:
        _redactor = SecretRedactor(_sandbox_secret_values())
    return _redactor


def reset_secret_redactor():
    """Drop the cached redactor so the next use rebuilds it from config —
    needed after key rotation, and by tests that swap config values.
    NOTE: this also drops any runtime-registered secrets (e.g. VNC stream
    passwords); callers that created runtime secrets should re-register them."""
    global _redactor
    _redactor = None


def register_runtime_secret(value: str) -> bool:
    """Register a runtime-generated secret with the global redactor.

    Sandbox env secrets are known at startup (_sandbox_secret_values); some
    credentials are born at runtime — the VNC stream password, which rides in
    the desktop stream URL — and must be scrubbed from logs/SSE/DB the same
    way. Returns False for values too short to be worth replacing.
    """
    return get_secret_redactor().add(value)


def unregister_runtime_secret(value: str) -> bool:
    """Drop a runtime secret registered via register_runtime_secret once it
    is dead. Static sandbox secrets are never removed (they stay live)."""
    if not value or value in _sandbox_secret_values():
        return False
    return get_secret_redactor().remove(value)


def redact_secrets(text: str) -> str:
    """Scrub sandbox-injected credentials from text. See SecretRedactor."""
    return get_secret_redactor().redact(text)


def redact_secret_bytes(content: bytes) -> bytes:
    """Scrub sandbox-injected credentials from file bytes. See SecretRedactor."""
    return get_secret_redactor().redact_bytes(content)


def redact_secret_stream(chunks: Iterable[bytes]) -> Iterator[bytes]:
    """Scrub credentials from a big file as it is copied. See SecretRedactor."""
    return get_secret_redactor().redact_stream(chunks)


# Context compaction is shared verbatim with the in-sandbox sub-agent CLI
# (which has no config module), so it holds no config import of its own — the
# host wires the real knobs in here. Imported last: context_compaction imports
# nothing from this package, so there is no cycle.
from shared import context_compaction as _context_compaction


def configure_compaction() -> None:
    """Hand the host's knobs to context_compaction (and again after a test
    reloads that module)."""
    _context_compaction.configure(
        settings=_context_compaction.CompactionSettings(
            context_window_tokens=dict(config.context_window_tokens),
            context_window_default=config.context_window_default,
            ratio=config.context_compact_ratio,
            keep_recent_rounds=config.context_keep_recent_rounds,
            tail_budget_ratio=config.context_tail_budget_ratio,
            min_gain_tokens=config.context_compact_min_gain_tokens,
            summary_max_tokens=config.context_compact_summary_max_tokens,
            max_compactions=config.context_max_compactions,
            thinking_off_extra_body={
                m: body for m in MODEL_SPECS
                if (body := thinking_kwargs(m, False).get("extra_body"))},
        ),
        log=logger,
        redact=redact_secrets,
    )


configure_compaction()

# Ensure runtime directories exist
def private_dir(path: str, adopt: bool = True) -> str:
    """Make `path`, readable by this user alone: runtime data (conversations,
    uploads, workspaces) is nobody else's on a shared machine. A directory that
    is not ours is left as it is, and with `adopt` off any that already exists."""
    existed = os.path.isdir(path)
    os.makedirs(path, mode=0o700, exist_ok=True)
    if existed and not adopt:
        return path
    try:
        if not hasattr(os, "geteuid") or os.stat(path).st_uid == os.geteuid():
            os.chmod(path, 0o700)
    except OSError:
        pass
    return path


for _d in (DATA_DIR, config.logdir, config.file_path, config.upload_file_path,
           config.project_files_path, config.project_bundle_path):
    private_dir(_d)
for _h in logging.getLogger().handlers:  # the log quotes commands and their output
    if isinstance(_h, logging.FileHandler):
        try:
            os.chmod(_h.baseFilename, 0o600)
        except OSError:
            pass
