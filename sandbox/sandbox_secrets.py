"""
E2B egress secrets — the code sandbox never holds a real API key.

The sandbox needs two credentials: the Tavily keys (dra-search / dra-open-url)
and the sub-agent's model key (dra-subagent calls the model API itself). They
used to ride the sandbox's env vars, and since the agent runs arbitrary,
user-driven bash, `echo $DRA_SUBAGENT_API_KEY` was one command away — the
SecretRedactor scrubbed outputs at four chokepoints, but by its own admission
not multi-step transforms (rev / xor / slicing) or keys inside archives.

With E2B secrets the values are stored write-only in the e2b project, the
sandbox is created with per-host network rules that reference them, and e2b's
egress proxy (outside the sandbox) writes the real `Authorization` header into
matching HTTPS requests. Inside the sandbox there is only a placeholder: no
transform of anything in there yields the key. Verified live 2026-10-27:

  * works with internet access left open — no allow-list needed;
  * the proxy OVERRIDES the placeholder `Authorization` the clients send;
  * plain HTTP and other hosts get nothing; the value is in no env / /proc;
  * streaming responses pass chunk by chunk;
  * the proxy re-signs TLS for rule hosts with "E2B Proxy CA" (in the system
    bundle). curl and the openai SDK trust it, but `requests` / `httpx` default
    to certifi and fail (tavily-python broke) — hence SSL_CERT_FILE /
    REQUESTS_CA_BUNDLE pointing at the system bundle.

Secret names are derived from the VALUE (`dra-tavily-<sha256[:12]>`), not from
this checkout: two checkouts sharing one e2b project and the same keys share
the secrets instead of overwriting each other's, and rotating a key creates a
new name rather than silently changing what an existing name means (stale
names are pruned with scripts/sandbox_secrets.py). The redactor stays as the
second line: a destination that echoes headers back would still show the
value, and the host-side redaction of real values costs nothing.

Fail-open to the old behaviour: if the secrets cannot be synced (SDK error,
the project's secret quota — Hobby allows 10), sandboxes get the env vars as
before and a warning is logged, rather than a turn that cannot search.
"""

import hashlib
import random
import re
import threading
import time
from dataclasses import dataclass
from typing import Awaitable, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlparse

from core.config import config, logger

TAVILY_HOST = "api.tavily.com"
# What the clients send; the proxy replaces the whole Authorization header.
# Shaped like real keys in case a client validates the prefix.
PLACEHOLDER_TAVILY_KEY = "tvly-injected-by-e2b-egress-proxy"
PLACEHOLDER_MODEL_KEY = "sk-injected-by-e2b-egress-proxy"
SYSTEM_CA_BUNDLE = "/etc/ssl/certs/ca-certificates.crt"
E2B_PROXY_CA = "/usr/local/share/ca-certificates/e2b-ca.crt"
NAME_PREFIX = "dra-"
_RETRY_AFTER_FAILURE = 300  # seconds before a failed sync is attempted again


@dataclass(frozen=True)
class SecretPlan:
    model_host: Optional[str]
    model_secret: Optional[str]
    tavily_secrets: Tuple[str, ...]

    def network(self, tavily_secret: Optional[str] = None) -> Dict:
        """`network=` for Sandbox.create / update_network: one rule per host.
        A header is a fixed value, so the sandbox uses ONE Tavily key at a
        time — picked healthy at creation, switched by the host when a search
        reports it refused (SharedSandboxContext.rotate_tavily_key). Complete
        every time: update_network replaces the whole configuration."""
        from e2b import Secret
        rules = {}
        if self.model_host and self.model_secret:
            rules[self.model_host] = [{"transform": {"headers": {
                "Authorization": f"Bearer {Secret.fill(self.model_secret)}"}}}]
        tavily_secret = tavily_secret or pick_tavily(self)
        if tavily_secret:
            rules[TAVILY_HOST] = [{"transform": {"headers": {
                "Authorization": f"Bearer {Secret.fill(tavily_secret)}"}}}]
        return {"rules": rules}

    def env_overrides(self) -> Dict[str, str]:
        """Sandbox env vars that replace the real keys, plus the CA settings
        that let certifi-based clients trust the proxy's re-signed TLS."""
        out = {
            "SSL_CERT_FILE": SYSTEM_CA_BUNDLE,
            "REQUESTS_CA_BUNDLE": SYSTEM_CA_BUNDLE,
            "NODE_EXTRA_CA_CERTS": E2B_PROXY_CA,
        }
        if self.tavily_secrets:
            out["TAVILY_API_KEYS"] = PLACEHOLDER_TAVILY_KEY
        # Always: either the proxy injects the model key, or nothing in the
        # sandbox needs it (config.sandbox_needs_model_key) — never the real one.
        out["DRA_SUBAGENT_API_KEY"] = PLACEHOLDER_MODEL_KEY
        return out


# Keys a search reported refused (invalid / out of quota), by secret name →
# when. Process-local, like the plan: a restart forgets, and the first
# refusal re-learns it. Tavily quotas reset monthly, so a refused key is
# avoided for hours, not forever.
_BAD_KEY_COOLDOWN = 6 * 3600
_bad_keys: Dict[str, float] = {}


def mark_bad(name: Optional[str]) -> None:
    if name:
        _bad_keys[name] = time.time()
        logger.warning(f"🔐 {name} refused by its API — avoided for {_BAD_KEY_COOLDOWN // 3600}h")


def pick_tavily(plan: "SecretPlan", exclude=()) -> Optional[str]:
    """A random Tavily secret, preferring keys not recently refused; None
    when there is no other key at all."""
    now = time.time()
    others = [n for n in plan.tavily_secrets if n not in exclude]
    healthy = [n for n in others if now - _bad_keys.get(n, 0) > _BAD_KEY_COOLDOWN]
    pool = healthy or others
    return random.choice(pool) if pool else None


def secret_name(kind: str, value: str) -> str:
    return f"{NAME_PREFIX}{kind}-{hashlib.sha256(value.encode()).hexdigest()[:12]}"


def wanted_secrets() -> Tuple[List[Tuple[str, str]], Optional[str], Optional[str], List[str]]:
    """([(name, value)], model_host, model_secret_name, [tavily names])."""
    pairs: List[Tuple[str, str]] = []
    tavily = []
    for key in dict.fromkeys(config.tavily_api_keys):  # de-dup, keep order
        name = secret_name("tavily", key)
        pairs.append((name, key))
        tavily.append(name)
    model_key = config.models_key.get(config.subagent_model_name, "")
    model_host = urlparse(config.models_api.get(config.subagent_model_name, "")).hostname
    model_secret = None
    if model_key and model_host and getattr(config, "sandbox_needs_model_key", True):
        model_secret = secret_name("model", model_key)
        pairs.append((model_secret, model_key))
    return pairs, model_host, model_secret, tavily


def existing_secret_names(api_key: str) -> List[str]:
    from e2b import Secret
    names = []
    pages = Secret.list(api_key=api_key)
    while pages.has_next:
        names.extend(s.name for s in pages.next_items())
    return names


_lock = threading.Lock()
_plan: Optional[SecretPlan] = None
_failed_at = 0.0


def ensure_secrets() -> Optional[SecretPlan]:
    """The plan for this process, syncing missing secrets on first use.
    Blocking (e2b API calls) — call via asyncio.to_thread. None = inject the
    keys as env vars the old way (disabled, or the sync failed)."""
    global _plan, _failed_at
    if not config.sandbox_secrets:
        return None
    with _lock:
        if _plan is not None:
            return _plan
        if _failed_at and time.time() - _failed_at < _RETRY_AFTER_FAILURE:
            return None
        try:
            from e2b import Secret
            pairs, model_host, model_secret, tavily = wanted_secrets()
            # Every e2b key a sandbox may be created with needs the secrets
            # in ITS project (secrets are per project, like templates).
            for api_key in dict.fromkeys(config.e2b_api_keys):
                have = set(existing_secret_names(api_key))
                for name, value in pairs:
                    if name not in have:
                        Secret.create(name, value, metadata={"app": "javis"}, api_key=api_key)
                        logger.info(f"🔐 e2b secret {name} created")
            _plan = SecretPlan(model_host=model_host, model_secret=model_secret,
                               tavily_secrets=tuple(tavily))
            logger.info(f"🔐 Sandbox API keys injected by the e2b egress proxy "
                        f"({len(tavily)} Tavily key(s){', model key → ' + model_host if model_secret else ''})")
            return _plan
        except Exception as e:
            _failed_at = time.time()
            logger.warning(f"e2b secrets unavailable ({e}) — sandboxes get the API keys as env vars "
                           f"(set DRA_SANDBOX_SECRETS=0 to silence; retry in {_RETRY_AFTER_FAILURE}s)")
            return None


def reset() -> None:
    """Forget the cached plan and key health (tests)."""
    global _plan, _failed_at
    with _lock:
        _plan, _failed_at = None, 0.0
        _bad_keys.clear()


# ── refused keys reported by the sandbox CLIs ───────────────────────────
#
# dra-search / dra-open-url print `__DRA_KEY_REJECTED__ {…}` on stderr when
# Tavily refuses the key (invalid / out of quota); a sub-agent re-reports its
# children's once, after its result. execute_bash_async — the one path every
# host-run command takes, the main agent's and the host-side
# sub-agents' alike — hands each result to handle_key_markers(), which strips
# the line and asks the sandbox's context to switch keys.

KEY_MARKER = "__DRA_KEY_REJECTED__"
_KEY_MARKER_RE = re.compile(r"^" + re.escape(KEY_MARKER) + r" \{.*\}[ \t]*(?:\n|$)", re.M)
_KEY_TOOLS = ("dra-search", "dra-open-url", "dra-subagent")
# Same command-position gate as markers._command_invokes_tool: heredoc bodies
# and quoted strings are data, not commands.
_HEREDOC_RE = re.compile(
    r"(?<!<)<<(?!<)-?[ \t]*(['\"]?)([A-Za-z_]\w*)\1([^\n]*)\n[\s\S]*?(?:^[ \t]*\2[ \t]*$|\Z)",
    re.M)
_QUOTED_RE = re.compile(r"'[^']*'|\"(?:[^\"\\]|\\.)*\"")
_TOOL_RE = re.compile(r"(?:^|[\n;|&(`{])\s*(?:(?:do|then|else|elif)\s+)?(?:"
                      + "|".join(map(re.escape, _KEY_TOOLS)) + r")(?=\s|$|[;&|)`}])")

_rotators: Dict[str, Callable[[], Awaitable[Optional[str]]]] = {}


def register_rotator(sandbox_id: str, rotate: Callable[[], Awaitable[Optional[str]]]) -> None:
    _rotators[sandbox_id] = rotate


def unregister_rotator(sandbox_id: Optional[str]) -> None:
    if sandbox_id:
        _rotators.pop(sandbox_id, None)


def invokes_key_tool(command: str) -> bool:
    cmd = _HEREDOC_RE.sub(lambda m: "<<" + m.group(2) + m.group(3), command or "")
    cmd = _QUOTED_RE.sub("''", cmd)
    return _TOOL_RE.search(cmd) is not None


async def handle_key_markers(sandbox_id: Optional[str], command: str, result: Dict) -> Dict:
    """Strip `__DRA_KEY_REJECTED__` lines from a command result; when the
    command really ran a search tool (a fetched page that contains the line
    must not burn keys), switch the sandbox's key and append the note."""
    found = False
    for k in ("stdout", "stderr"):
        v = result.get(k)
        if isinstance(v, str) and KEY_MARKER in v:
            v, n = _KEY_MARKER_RE.subn("", v)
            if n:
                found, result[k] = True, v
    if found and invokes_key_tool(command):
        rotate = _rotators.get(sandbox_id or "")
        note = await rotate() if rotate else None
        if note:
            err = (result.get("stderr") or "").rstrip("\n")
            result["stderr"] = (err + "\n" if err else "") + note
    return result
