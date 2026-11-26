"""
DeepResearchAgent — E2B Desktop sandbox lifecycle + computer-use action layer.

A computer-use task needs a SECOND, on-demand sandbox: e2b_desktop (Ubuntu
XFCE desktop, Google Chrome, noVNC), coexisting with the code-interpreter
sandbox for the same turn. The LLM loop that DECIDES the actions always runs
host-side — the desktop sandbox is only reachable with e2b credentials, which
the code sandbox does not have — so this module owns the machine and its
hands:

  * desktop sandbox lifecycle (lazy create, shielded against cancel-orphans,
    guaranteed cleanup — mirrors SharedSandboxContext);
  * the action execution layer (dict action → SDK call, all off the event
    loop — the single-worker invariant);
  * screenshots (PNG → budgeted JPEG data URL via vision.py, CU-specific cap);
  * the VNC stream — view-only and password-protected. The URL carries the
    password, so: it flows ONLY over this conversation's own live SSE stream,
    is never persisted, and the password is registered with the global
    redactor so it is scrubbed from logs/SSE/DB if it ever leaks into text;
  * handoff: files the GUI produced (outputs/) are copied back into the code
    sandbox, so the normal per-round scan surfaces them as result cards and
    the next snapshot picks them up. The desktop sandbox itself is NOT part
    of snapshot_keys (it is a separate machine).

One desktop sandbox per turn, shared by every computer-use task and every
dra-desktop call in that turn. There is one screen: all interactive use is
serialized behind DesktopContext.lock (a parallel GUI task waits its turn
instead of fighting over the mouse).
"""

import asyncio
import hashlib
import json
import os
import random
import re
import shlex
import time
from dataclasses import asdict
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from e2b import CommandExitException
from e2b_desktop import Sandbox as DesktopSandbox

from agent.human_requests import HumanRequestBroker
from agent.vision import encode_image_data_url, sniff_image_mime
from core.config import (
    config,
    logger,
    register_runtime_secret,
    unregister_runtime_secret,
)
from desktop import desktop_persist
from sandbox.sandbox_manager import (
    _cloud_enabled,
    _kill_orphan_sandbox,
    _redact_exec_result,
    _redact_file_content,
    _set_object_private,
    delete_snapshot_object,
    register_sandbox,
    sign_snapshot_url,
    unregister_sandbox,
)

# Deliverable files above this skip the handoff (same cap as /workspace-file).
_HANDOFF_MAX_BYTES = 100 * 1024 * 1024



# ── local desktop-snapshot store (javis.md §P3.22) ───────────────────────────
# One browser profile per owner on this host's disk: `local:<owner id>` is
# the "key" the AgentLoop carries. Only runs the owner started get it (the
# caller decides: a logged-in browser is a credential, like a connector), and
# a run without it neither restores nor saves, so it cannot overwrite it.

LOCAL_PREFIX = "local:"
_OWNER_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def desktop_store() -> str:
    """oss | local | off — config.desktop_snapshot_store, else oss when the
    private bucket is configured, local otherwise."""
    v = config.desktop_snapshot_store
    if v in ("oss", "local", "off"):
        return v
    return "oss" if _cloud_enabled() else "local"


def local_key(owner: Optional[str]) -> Optional[str]:
    return LOCAL_PREFIX + owner if owner and _OWNER_RE.match(owner) else None


def profile_key(owner: Optional[str]) -> Optional[str]:
    """The owner's ONE browser profile in the current store (javis.md
    §P3.22, §P3.28): `local:<owner>` on this host's disk, or
    `desktop-profiles/<owner>.zip` in the private bucket; None with the
    store off."""
    if not owner or not _OWNER_RE.match(owner):
        return None
    store = desktop_store()
    if store == "local":
        return LOCAL_PREFIX + owner
    if store == "oss":
        return f"{config.desktop_profile_prefix}/{owner}.zip"
    return None


def profile_owner(key: Optional[str]) -> Optional[str]:
    """The owner a profile key belongs to, or None for any other key."""
    if not isinstance(key, str):
        return None
    if key.startswith(LOCAL_PREFIX):
        owner = key[len(LOCAL_PREFIX):]
    elif key.startswith(config.desktop_profile_prefix + "/") and key.endswith(".zip"):
        owner = key[len(config.desktop_profile_prefix) + 1:-len(".zip")]
    else:
        return None
    return owner if _OWNER_RE.match(owner) else None


def local_profile_path(key: str) -> Optional[str]:
    owner = key[len(LOCAL_PREFIX):] if key and key.startswith(LOCAL_PREFIX) else ""
    if not _OWNER_RE.match(owner):
        return None
    return os.path.join(config.desktop_profile_dir, f"{owner}.zip")


def _read_profile(path: str) -> Optional[bytes]:
    try:
        if os.path.getsize(path) > config.desktop_local_snapshot_max_bytes:
            logger.warning(f"Desktop profile {path} over the cap — not restored")
            return None
        with open(path, "rb") as f:
            return f.read()
    except FileNotFoundError:
        return None


def _write_profile(path: str, data: bytes) -> None:
    """Atomic, owner-only (0700 dir, 0600 file): it holds browser cookies."""
    d = os.path.dirname(path)
    os.makedirs(d, mode=0o700, exist_ok=True)
    os.chmod(d, 0o700)
    tmp = f"{path}.{os.getpid()}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# Chrome commits its cookie store every 30 s (CookieMonster's commit
# interval); a live profile copy waits this long after the last use.
COOKIE_FLUSH_SECONDS = 31


class DesktopError(Exception):
    pass


# ── desktop snapshot scripts (run INSIDE the desktop sandbox) ─────────────
# The desktop machine is killed at turn end, so its browser SESSION (the
# Chrome profile — logged-in sites, cookies) would die with it. These scripts
# zip /home/user (minus outputs/ — already handed into the workspace — and
# caches) to a private OSS object at turn end, and restore it on the next
# turn's creation. Same pattern as the code-sandbox snapshot; no per-file
# manifest (the desktop has no workspace panel — a summary suffices).

_DESKTOP_SNAPSHOT_CREATE_PY = '''
import os, json, time, zipfile, signal

# Close the browser cleanly first: it writes cookies to its database only
# every ~30 s or on a clean exit, so a profile zipped while it runs loses a
# fresh login (live check 2026-11-19, javis.md 3.22). Only the MAIN browser
# process (no --type= argument) gets SIGTERM, and it shuts its children down;
# signalling them all at once kills the network service that holds the
# cookie store before it can flush (also seen live). The desktop is killed
# right after anyway. Matched on argv[0] via /proc, never with pkill -f, and
# nothing in this script spells the bare browser name.
def _browser_procs():
    out = []
    for pid in os.listdir('/proc'):
        if not pid.isdigit():
            continue
        try:
            argv = open('/proc/%s/cmdline' % pid, 'rb').read().split(b'\\0')
        except OSError:
            continue
        # Child processes rewrite their command line into ONE space-joined
        # string, so look for --type= anywhere in it (seen live).
        if argv and b'hrome' in os.path.basename(argv[0].split(b' ')[0]):
            whole = b' '.join(argv)
            out.append((int(pid), b'--type=' in whole or b'crashpad' in argv[0]))
    return out

# A live copy (the owner's paused desktop, javis.md §P3.28) keeps the
# browser running: its tabs and session cookies are the point of keeping the
# desktop, and the copy is only the fallback (cookies lag ~30 s).
if __CLOSE_BROWSER__:
    for pid, child in _browser_procs():
        if not child:
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass
    for _ in range(60):
        if not _browser_procs():
            break
        time.sleep(0.25)
    for pid, _child in _browser_procs():
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass

ROOT = '/home/user'
ZIP_PATH = '/tmp/desktop_snapshot.zip'
EXCL_DIRS = set(__EXCL_DIRS__)
EXCL_FILES = {'.DS_Store', 'Thumbs.db', '.profile', '.bashrc', '.bash_logout',
              '.sudo_as_admin_successful', '.wget-hsts'}
MAX_BYTES = __MAX_BYTES__

total = 0
count = 0
ok = True
zf = zipfile.ZipFile(ZIP_PATH, 'w', zipfile.ZIP_DEFLATED, compresslevel=1)
for dirpath, dirnames, filenames in os.walk(ROOT):
    dirnames[:] = [d for d in dirnames if d not in EXCL_DIRS]
    for fn in filenames:
        if fn in EXCL_FILES or fn.endswith('.pyc'):
            continue
        full = os.path.join(dirpath, fn)
        if os.path.islink(full):
            continue
        try:
            st = os.stat(full)
        except OSError:
            continue
        total += st.st_size
        if total > MAX_BYTES:
            ok = False
            break
        rel = os.path.relpath(full, ROOT).replace(os.sep, '/')
        try:
            zf.write(full, rel)
        except OSError:
            continue
        count += 1
    if not ok:
        break
zf.close()
if not ok:
    os.remove(ZIP_PATH)
    print('SNAPSHOT_ERROR:size_limit_exceeded')
else:
    manifest = {'total_files': count, 'total_size': total,
                'zip_size': os.path.getsize(ZIP_PATH),
                'generated_at': round(time.time(), 3)}
    print('SNAPSHOT_MANIFEST_JSON:' + json.dumps(manifest))
'''


# Browser cache directories inside the profile (~/.config/google-chrome/…).
# Pure caches — the session lives in Cookies / Local Storage / IndexedDB /
# Login Data — yet they are typically most of a profile's bytes, so carrying
# them costs zip time, upload time and the byte cap on every turn.
#
# The second group is Chrome-managed MODEL AND BINARY stores: also
# re-downloadable on demand, also tens of MB, and none of them carries a
# logged-in session. Measured on the production template after one short
# browser session: the profile was 197 MB and 45 MB zipped with only the
# first group excluded — and the sandbox→OSS upload of that then exceeded the
# whole snapshot timeout, costing the turn ten minutes and delivering
# nothing. With both groups it is a few MB.
_BROWSER_CACHE_DIRS = {
    "Cache", "Code Cache", "GPUCache", "GrShaderCache", "ShaderCache",
    "DawnCache", "DawnGraphiteCache", "DawnWebGPUCache", "CacheStorage",
    "ScriptCache", "component_crx_cache", "Crashpad",
    # Chrome-managed binaries / models / dictionaries (re-downloaded by
    # Chrome itself; not user data).
    "extensions_crx_cache", "optimization_guide_model_store",
    "OnDeviceHeadSuggestModel", "WasmTtsEngine", "WidevineCdm",
    "Safe Browsing", "Dictionaries", "CertificateRevocation",
    "SSLErrorAssistant", "TpcdMetadata", "ZxcvbnData", "hyphen-data",
    "MEIPreload", "BrowserMetrics-spare.pma", "GraphiteDawnCache",
    "OriginTrials", "Subresource Filter",
}


def _desktop_snapshot_create_script(close_browser: bool = True) -> str:
    body = _DESKTOP_SNAPSHOT_CREATE_PY.replace(
        "__EXCL_DIRS__",
        json.dumps(sorted(set(config.snapshot_exclude_dirs) | {"outputs"} | _BROWSER_CACHE_DIRS)),
    ).replace("__MAX_BYTES__", str(config.desktop_snapshot_max_bytes)
    ).replace("__CLOSE_BROWSER__", "True" if close_browser else "False")
    # Detached (javis.md §P3.41): the zip must not hang on one long-lived
    # response. The job leaves its output and then its exit code in files; the
    # host asks for them in short calls it can repeat.
    return (f"cat > {SNAPSHOT_JOB}.py <<'PYEOF'" + body + "PYEOF\n"
            f"setsid nohup sh -c 'python3 {SNAPSHOT_JOB}.py > {SNAPSHOT_JOB}.out 2>&1; "
            f"echo $? > {SNAPSHOT_JOB}.rc' > /dev/null 2>&1 < /dev/null &")


SNAPSHOT_ZIP = "/tmp/desktop_snapshot.zip"
SNAPSHOT_JOB = "/tmp/desktop_snapshot_job"
# Its own command: one that also spells the job's name would kill itself.
SNAPSHOT_DISCARD = "pkill -9 -f '[d]esktop_snapshot_job' 2>/dev/null; rm -rf /tmp/desktop_snapshot* 2>/dev/null; true"
SNAPSHOT_POLL_SECONDS = 2
# Measured from the owner's network (2026-11-24, 4–8 reads each): up to 500 KB
# always arrived, 1–2 MB about half the time, 4 MB one in four, 8 MB never.
SNAPSHOT_PART_BYTES = 400_000
SNAPSHOT_PART_TRIES = 5


def _desktop_snapshot_restore_script(get_url: Optional[str], timeout: int) -> str:
    # python3 (falls back to unzip) + explicit chmod: zipfile records
    # permission bits but extractall ignores them. get_url None: the local
    # store already wrote /tmp/desktop_restore.zip through the files API.
    fetch = ("" if get_url is None else
             f"curl -fsSL --retry 2 --max-time {timeout} -o /tmp/desktop_restore.zip "
             f"'{get_url.replace(chr(39), '%27')}'\n")
    return f"""set -e
{fetch}# The template may autostart the browser on boot; stop it first so the
# restored profile isn't locked or clobbered while it runs. The [c]hrome
# character class stops pkill -f from matching this script's own command
# line (a bare pattern in the same script self-kills the shell — verified);
# note this comment must not contain the bare browser name either.
pkill -f '[c]hrome' 2>/dev/null || true
cd /home/user
if command -v python3 >/dev/null 2>&1; then
python3 - <<'PYEOF'
import zipfile, os
z = zipfile.ZipFile('/tmp/desktop_restore.zip')
z.extractall('.')
n = 0
for i in z.infolist():
    if i.is_dir():
        continue
    n += 1
    m = (i.external_attr >> 16) & 0o7777
    if m:
        try:
            os.chmod(i.filename, m)
        except OSError:
            pass
# A live copy (javis.md §P3.28) was taken with the browser running, so its
# profile says it crashed and the browser would open with a "Restore pages?"
# bubble over the page (seen live). Mark the exit clean.
# (A glob: this script must not spell the browser's name, see above.)
import glob, json
for prefs in glob.glob('.config/*/Default/Preferences'):
    try:
        with open(prefs) as f:
            p = json.load(f)
        p.setdefault('profile', {{}})['exit_type'] = 'Normal'
        p['profile']['exited_cleanly'] = True
        with open(prefs, 'w') as f:
            json.dump(p, f)
    except (OSError, ValueError):
        pass
print('RESTORED:' + str(n))
PYEOF
elif command -v unzip >/dev/null 2>&1; then
(cd /home/user && unzip -oq /tmp/desktop_restore.zip)
echo "RESTORED:unzip"
else
echo "NO_EXTRACTOR"
exit 1
fi
rm -f /tmp/desktop_restore.zip
"""


# The production desktop template (Ubuntu 22.04) ships NO CJK font —
# `fc-list :lang=zh` is empty (verified live), so every Chinese page renders
# as tofu boxes and the agent can read nothing on it. WenQuanYi Micro Hei is
# small and its .deb installs from the template's existing apt lists in ~6 s
# without `apt-get update` (verified live; 14–22 s to "fonts ready" end to
# end). The custom desktop template (DRA_DESKTOP_TEMPLATE) has it baked in,
# so this is then a no-op check. Idempotent: no-op once a zh font exists.
def _create_desktop_sandbox(**kwargs) -> DesktopSandbox:
    """DesktopSandbox(...) from config.desktop_template (CJK font baked in),
    falling back to e2b's default desktop template — the font is then
    installed at start (_CJK_FONT_INSTALL is a no-op when it is present).
    Blocking; runs in a thread."""
    template = config.desktop_template
    if template:
        try:
            return DesktopSandbox.create(template=template, **kwargs)
        except Exception as e:
            logger.warning(f"Desktop template {template!r} unavailable ({e}) — using the default template")
    # SDK 2.x: the display (Xvfb + XFCE) is started by create(); the deprecated
    # constructor alone would hand back a desktop with no screen.
    return DesktopSandbox.create(**kwargs)


def _system_timezone_cmd() -> str:
    """Point /etc/localtime at the sandbox zone (best effort, never fails the
    command it prefixes) — for whatever does not inherit $TZ."""
    tz = shlex.quote(config.sandbox_timezone)
    return (f"[ -f /usr/share/zoneinfo/{tz} ] && sudo -n ln -sf /usr/share/zoneinfo/{tz} "
            f"/etc/localtime >/dev/null 2>&1; ")


_CJK_FONT_INSTALL = (
    "fc-list :lang=zh | grep -q . && echo FONTS_PRESENT && exit 0; "
    "sudo -n apt-get install -y -q --no-install-recommends fonts-wqy-microhei "
    ">/tmp/cjk-fonts.log 2>&1 || "
    "(sudo -n apt-get update -q >/dev/null 2>&1 && "
    "sudo -n apt-get install -y -q --no-install-recommends fonts-wqy-microhei "
    ">>/tmp/cjk-fonts.log 2>&1); "
    # The XFCE panel started before the font existed and keeps drawing
    # window titles as boxes until restarted.
    # Build the user font cache now — otherwise the browser's first start
    # rebuilds it ("Unable to revert mtime"), adding seconds to a cold start.
    "if fc-list :lang=zh | grep -q .; then fc-cache -f >/dev/null 2>&1; "
    "(xfce4-panel -r >/dev/null 2>&1 &); "
    "echo FONTS_INSTALLED; else echo FONTS_MISSING; fi"
)

# Chrome flags for an unattended desktop: no first-run / default-browser
# dialogs and no "Can't update Chrome" bubble (the template's build is old
# enough to trigger it — verified live, it covers the page's top-right) over
# the page, and the "basic" password store — with no keyring daemon Chrome
# would otherwise prompt for one, and a keyring-encrypted cookie store would
# not survive the cross-turn profile snapshot.
_CHROME_FLAGS = ("--no-first-run --no-default-browser-check --password-store=basic "
                 "--simulate-outdated-no-au='Tue, 31 Dec 2099 23:59:59 GMT'")


async def run_desktop_bash(sbx: DesktopSandbox, command: str, timeout: int = 120) -> Dict[str, Any]:
    """Bash inside the DESKTOP sandbox.

    Unlike execute_bash_async there is NO file scan / OSS upload: the desktop
    template has no code-interpreter runtime (scan_files would crash on
    sbx.run_code), and its deliverables move via DesktopContext.handoff_outputs
    at task end instead. No secret env vars are passed (see ensure_desktop);
    redaction still runs as defense in depth, and a non-zero exit is a normal
    result.
    """
    try:
        execution = await asyncio.to_thread(
            sbx.commands.run, command, timeout=timeout
        )
        result = asdict(execution)
    except CommandExitException as e:
        result = {
            "exit_code": e.exit_code,
            "stdout": e.stdout,
            "stderr": e.stderr,
            "error": e.error,
        }
    result = await asyncio.to_thread(_redact_exec_result, result)
    return {
        "exit_code": result.get("exit_code", -1),
        "stdout": result.get("stdout") or "",
        "stderr": result.get("stderr") or "",
    }


class DesktopContext:
    """One desktop sandbox per conversation turn (lazy, shared).

    Usage (from AgentLoop):
        async with self.ctx, self.dctx:
            ...  # a computer-use task or dra-desktop call does:
            async with self.dctx.lock:
                sbx = await self.dctx.ensure_desktop()
    """

    def __init__(self, human: Optional[HumanRequestBroker] = None):
        # The run-level human broker is shared with `dra-ask`, so a desktop
        # hand-off and a question can never be pending at the same time.
        # Direct/test construction gets an available broker of its own; the
        # AgentLoop passes its run broker in.
        self.human = human or HumanRequestBroker(available=True)
        self.sbx: Optional[DesktopSandbox] = None
        self.sandbox_id: Optional[str] = None
        # run_stream flips this on: the view-only stream exists for the
        # frontend 旁观 window, which only the streaming path has.
        self.stream_enabled: bool = False
        # Two lock levels:
        #  - lock: TASK level — a whole dra-computer-use task (or a
        #    dra-desktop call) holds it, so parallel GUI tasks serialize
        #    instead of interleaving on one screen.
        #  - input_lock: MOUSE level — held around each individual
        #    action+screenshot. The human takeover competes for THIS one, so
        #    it can grab the mouse between the agent's actions even mid-task
        #    (the agent's pending action then blocks until release). Ordering
        #    is always task lock → input lock; the takeover waits on input
        #    lock only, so there is no deadlock.
        self.lock = asyncio.Lock()
        self.input_lock = asyncio.Lock()
        self.screen_size: tuple = tuple(config.computer_use_resolution)
        self._stream_url: Optional[str] = None
        self._browser: Optional[str] = None
        self._stream_auth_key: Optional[str] = None
        # Background task holding input_lock while a human has taken over.
        self._takeover_task: Optional[asyncio.Task] = None
        # When the active takeover grabbed the mouse (wall clock), and the
        # last COMPLETED takeover interval — consumed once by the agent loop
        # so the model is told a human was operating the desktop while it
        # was paused (its screen memory is stale after that).
        self._takeover_started_at: Optional[float] = None
        self._last_takeover: Optional[Tuple[datetime, datetime]] = None
        # Previous turn's desktop snapshot (browser session etc.), restored
        # exactly once — right after creation, before the first action.
        self._restore_key: Optional[str] = None
        self._restore_done: bool = False
        # The owner's paused desktop (javis.md §P3.28): whose profile this
        # run carries (an attended run's profile key), whether this context
        # holds the owner's persistent desktop (paused, not killed, at the
        # end), and whether it may save the profile back (not when another
        # run holds the owner's desktop).
        self._owner: Optional[str] = None
        self.persistent: bool = False
        self.no_save: bool = False
        self._alive_refreshed_at: float = 0.0
        # Last time the screen was used (an agent action or a takeover's
        # end): a live profile copy waits until the browser's cookie store
        # has flushed since then (javis.md §P3.28).
        self._last_used_at: float = 0.0
        # How long this turn held an e2b desktop, for the usage ledger
        # (javis.md §P3.29): creation / resume to kill / pause.
        self.held_seconds: float = 0.0
        self._held_since: Optional[float] = None
        # CJK font install, started right after creation; the first browser
        # launch waits for it (a browser started before the font exists keeps
        # rendering tofu until restarted).
        self._fonts_task: Optional[asyncio.Task] = None
        # Set whenever state the live UI must learn about MID-tool-call
        # changes: the stream starting, a takeover starting or ending. The
        # streaming run loop waits on it alongside the running tool call, so
        # the 旁观 window opens while the GUI task is still working (not after
        # it returned) and an auto-released takeover reaches the frontend.
        self.changed = asyncio.Event()

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        await self.cleanup()
        return False

    # ── lifecycle ────────────────────────────────────────────────────────

    async def ensure_desktop(self) -> DesktopSandbox:
        """The turn's desktop sandbox, created on first use.

        Deliberately created WITHOUT the code sandbox's env vars (Tavily keys,
        sub-agent model key). Nothing on the desktop needs them — computer use
        is host-only — and this machine has two exits the secret redactor
        cannot see: its SCREEN (the human takeover gets a full GUI, so a
        terminal + `env` would show the keys in pixels) and its BROWSER (a
        prompt-injected page could get the CU agent to type `$KEY` into a web
        form). Least privilege beats filtering here: the secrets simply are
        not on the machine. The one env var it does get is TZ (not a
        secret): Xvfb, XFCE and every browser it launches inherit it, so the
        panel clock and pages' JS Date show the deployment's zone, not UTC.
        """
        if self.sbx is not None:
            await self._keep_alive()
        if self.sbx is None:
            t0 = time.monotonic()
            owner = self._owner if desktop_persist.enabled() else None
            resumed = False
            if owner and desktop_persist.claim(owner, self):
                try:
                    sbx = await desktop_persist.resume(owner)
                    if sbx is not None:
                        self.sbx, resumed = sbx, True
                    else:
                        await self._create(desktop_persist.metadata(owner), persist_owner=owner)
                    self.persistent = True
                except desktop_persist.Unavailable as e:
                    # Kept for a later run; this one gets a fresh desktop.
                    logger.warning(f"Desktop of {owner} unreachable now ({e}) — a fresh one for this run")
                    desktop_persist.release(owner, self)
                    self.no_save = True
                    await self._create()
                except BaseException:
                    desktop_persist.release(owner, self)
                    raise
            else:
                # Another run holds the owner's desktop (decision 1): a fresh
                # one from the profile, which saves nothing back.
                self.no_save = bool(owner)
                await self._create()
            if resumed:
                # Resuming IS the restore: the browser is as it was.
                self._restore_key, self._restore_done = None, True
            self._held_since = t0
            self.sandbox_id = self.sbx.sandbox_id
            self._alive_refreshed_at = time.time()
            register_sandbox(self.sbx)
            self.screen_size = tuple(await asyncio.to_thread(self.sbx.get_screen_size))
            self._browser = await self._detect_browser()
            logger.info(
                f"🖥️ Desktop sandbox {self.sandbox_id} started "
                f"({self.screen_size[0]}x{self.screen_size[1]}, browser={self._browser or 'none'})"
            )
            # Previous turn's browser session (logins, cookies): restore it
            # now, before any action — or a template-autostarted browser —
            # can rewrite the profile.
            await self._restore_snapshot()
            self._fonts_task = asyncio.ensure_future(self._install_cjk_fonts())
        return self.sbx

    def held_seconds_now(self) -> float:
        live = time.monotonic() - self._held_since if self._held_since is not None else 0.0
        return self.held_seconds + live

    async def _create(self, metadata: Optional[Dict[str, str]] = None,
                      persist_owner: Optional[str] = None) -> None:
        api_key = random.choice(config.e2b_api_keys)
        w, h = config.computer_use_resolution
        extra: Dict[str, Any] = {}
        if metadata:
            # The owner's desktop: tagged for housekeeping, and paused (not
            # killed) by its timeout when the backend dies mid-turn.
            extra = {"metadata": metadata, "lifecycle": {"on_timeout": "pause"}}
        # Same shielded-creation pattern as SharedSandboxContext:
        # cancelling a to_thread await does NOT stop the thread, so an
        # orphaned desktop sandbox would bill until its timeout without
        # the done-callback kill.
        create = asyncio.ensure_future(asyncio.to_thread(
            _create_desktop_sandbox,
            resolution=(w, h), dpi=config.computer_use_dpi,
            timeout=config.computer_use_desktop_timeout,
            api_key=api_key,
            envs={"TZ": config.sandbox_timezone},
            **extra,
        ))
        try:
            self.sbx = await asyncio.shield(create)
        except asyncio.CancelledError:
            create.add_done_callback(_kill_orphan_sandbox)
            raise
        if persist_owner:
            await desktop_persist.set_record(persist_owner, self.sbx.sandbox_id, api_key)

    async def _install_cjk_fonts(self) -> None:
        try:
            r = await asyncio.to_thread(self.sbx.commands.run,
                                        _system_timezone_cmd() + _CJK_FONT_INSTALL, timeout=180)
            out = (r.stdout or "").strip()
            if "FONTS_MISSING" in out:
                logger.warning(f"Desktop CJK font install failed ({self.sandbox_id}) — Chinese pages will render as boxes")
            else:
                logger.info(f"🈶 Desktop CJK fonts ready ({out.splitlines()[-1] if out else '?'})")
        except Exception as e:
            logger.warning(f"Desktop CJK font install failed: {e}")

    async def ensure_fonts(self) -> None:
        """Wait for the CJK font install (bounded). Called before anything
        that may start the browser."""
        t = self._fonts_task
        if t is None or t.done():
            return
        try:
            await asyncio.wait_for(asyncio.shield(t), 120)
        except Exception:
            pass

    async def _keep_alive(self) -> None:
        """Push the desktop's e2b timeout forward on use.

        The creation-time timeout is a lifetime cap counted from creation, but
        a deep-research turn can outlive it (hundreds of tool calls): a desktop created
        early would then be killed by e2b mid-turn — later GUI actions fail
        and, worse, the turn-end snapshot of the browser session is lost.
        Re-arming on every use (throttled) makes the cap an IDLE timeout; the
        turn's cleanup still kills the machine explicitly."""
        if self.sbx is None or time.time() - self._alive_refreshed_at < 300:
            return
        self._alive_refreshed_at = time.time()
        try:
            await asyncio.to_thread(self.sbx.set_timeout, config.computer_use_desktop_timeout)
        except Exception as e:
            logger.warning(f"Desktop keep-alive failed: {e}")

    def set_restore_key(self, key: Optional[str]) -> None:
        """Remember the desktop snapshot to restore on first creation.

        AgentLoop.prepare sets it from the conversation's newest
        desktop_snapshot_keys (the turn is decided before the desktop — if
        ever — gets created)."""
        if key and not self._restore_done:
            self._restore_key = key
            self._owner = profile_owner(key)

    async def _restore_snapshot(self) -> None:
        """One curl + one in-sandbox unzip of the previous turn's desktop
        state. Failure is non-fatal: the turn proceeds on a fresh desktop
        (worst case the agent logs in again) — but it is logged loudly."""
        key, self._restore_key = self._restore_key, None
        self._restore_done = True  # attempt exactly once, even on failure
        if not key or self.sbx is None:
            return
        local = key.startswith(LOCAL_PREFIX)
        if not local and (not _cloud_enabled() or desktop_store() != "oss"):
            return
        try:
            if local:
                path = local_profile_path(key)
                data = await asyncio.to_thread(_read_profile, path) if path else None
                if not data:
                    return          # no profile yet: a fresh browser
                await asyncio.to_thread(self.sbx.files.write, "/tmp/desktop_restore.zip", data)
                cmd = _desktop_snapshot_restore_script(None, config.snapshot_restore_timeout)
            else:
                cmd = _desktop_snapshot_restore_script(
                    sign_snapshot_url(key, "GET"), config.snapshot_restore_timeout)
            t0 = time.time()
            result = await asyncio.to_thread(
                self.sbx.commands.run, cmd, timeout=config.snapshot_restore_timeout + 30)
            if "RESTORED:" not in (result.stdout or ""):
                raise RuntimeError(
                    f"no marker: {(result.stdout or '')[:200]} | {(result.stderr or '')[:200]}")
            logger.info(f"🔄 Desktop state restored from {key} in {time.time() - t0:.1f}s")
        except CommandExitException as e:
            if profile_owner(key) and "404" in (e.stderr or ""):
                # An owner's first desktop: no profile in the bucket yet.
                logger.info(f"No desktop profile at {key} yet — a fresh browser")
                return
            logger.warning(
                f"Desktop snapshot restore failed: exit={e.exit_code} "
                f"stderr={(e.stderr or '')[:300]}")
        except Exception as e:
            logger.warning(f"Desktop snapshot restore failed: {e}")

    async def _detect_browser(self) -> Optional[str]:
        try:
            r = await asyncio.to_thread(
                self.sbx.commands.run,
                "command -v google-chrome || command -v firefox-esr || command -v chromium || true",
                timeout=30,
            )
            lines = [l.strip() for l in (r.stdout or "").splitlines() if l.strip()]
            return lines[-1] if lines else None
        except Exception as e:
            logger.warning(f"Browser detection failed: {e}")
            return None

    # ── VNC stream (view-only, password-protected) ───────────────────────

    async def start_stream(self) -> Optional[str]:
        """Start (once) the view-only, password-protected VNC stream.

        Returns the stream URL — which CARRIES THE PASSWORD — or None. The
        caller must treat it as a live credential: it only ever rides the
        owner's SSE stream (desktop_stream event) and is never persisted.
        """
        if self._stream_url:
            return self._stream_url
        if not self.stream_enabled or not config.computer_use_stream:
            return None
        sbx = await self.ensure_desktop()
        try:
            await asyncio.to_thread(sbx.stream.start, require_auth=True)
        except Exception as e:
            # A start that fails AFTER launching x11vnc (the SDK's port wait
            # can time out) leaves the stream "already running", and every
            # later start() then refuses — the conversation would have no live
            # view at all, which also means no ask-human and no takeover. Clear
            # it and retry once.
            logger.warning(f"Desktop stream start failed ({e}) — resetting and retrying")
            try:
                await asyncio.to_thread(sbx.stream.stop)
                await asyncio.to_thread(sbx.stream.start, require_auth=True)
            except Exception as e2:
                logger.warning(f"Desktop stream start failed twice: {e2}")
                return None
        try:
            key = await asyncio.to_thread(sbx.stream.get_auth_key)
            self._stream_auth_key = key
            url = await asyncio.to_thread(
                sbx.stream.get_url, view_only=True, auth_key=key
            )
        except Exception as e:
            logger.warning(f"Desktop stream URL failed: {e}")
            return None
        # The password is a live take-over credential for the desktop.
        # Registering it with the global redactor scrubs it (and its
        # base64/hex one-step encodings) from logs / SSE / DB everywhere.
        register_runtime_secret(key)
        self._stream_url = url
        self.changed.set()
        logger.info(f"📺 Desktop stream started for {self.sandbox_id}")
        return url

    @property
    def stream_url(self) -> Optional[str]:
        """The live view-only stream URL (a credential — see start_stream)."""
        return self._stream_url

    async def stop_stream(self) -> None:
        # Deliberately NOT gated on _stream_url: a half-started stream (start
        # raised after x11vnc was already up) must still be torn down with its
        # sandbox, and that is the only way to clear it.
        if self.sbx is None:
            return
        try:
            await asyncio.to_thread(self.sbx.stream.stop)
        except Exception as e:
            logger.warning(f"Desktop stream stop failed: {e}")
        self._stream_url = None

    # ── human takeover ───────────────────────────────────────────────────
    # While a takeover is active a background task holds input_lock, so every
    # agent action (CU loop / dra-desktop) blocks on the mouse until
    # release_takeover — or until the turn ends (cleanup releases it). The
    # agent keeps THINKING between actions; only its hands are parked.

    @property
    def takeover_active(self) -> bool:
        return self._takeover_task is not None and not self._takeover_task.done()

    async def start_takeover(self, timeout: float = 45.0) -> bool:
        """Grab the mouse for the human. Waits up to `timeout` seconds for an
        in-flight agent action to finish, then holds the input lock in a
        background task (survives the HTTP request that asked for it).
        Idempotent while active. False when the lock is still busy after the
        wait — the client should retry.

        The hold is capped at config.computer_use_takeover_max_seconds and
        then auto-released. Without the cap a forgotten takeover (tab closed,
        conversation switched, user walked away) parked the agent's next GUI
        action forever: the CU loop's overall timeout is only checked between
        actions, and the cleanup that releases takeovers runs at turn END —
        which a parked turn never reaches."""
        if self.takeover_active:
            return True
        held = asyncio.Event()
        max_hold = config.computer_use_takeover_max_seconds

        async def _hold():
            acquired = False
            try:
                await self.input_lock.acquire()
                acquired = True
                self._takeover_started_at = time.time()
                held.set()
                self.changed.set()
                await asyncio.sleep(max_hold)
            finally:
                # Cancelled (release / cleanup / start timeout) or expired →
                # give the mouse back, but only if we actually got it (a
                # timeout cancellation can land while still waiting on acquire).
                if acquired:
                    self.input_lock.release()
            # Natural expiry (not cancelled): record the interval like a
            # manual release, so the agent is still told a human was there.
            logger.warning(f"🖐️ Desktop takeover auto-released after {max_hold}s for {self.sandbox_id}")
            self._finish_takeover()

        task = asyncio.ensure_future(_hold())
        self._takeover_task = task
        # Done when the mouse is ours — or when the hold ended without it (a
        # release / turn cleanup arrived while still waiting): don't keep the
        # HTTP request hanging for the full timeout then.
        held_wait = asyncio.ensure_future(held.wait())
        try:
            await asyncio.wait({held_wait, task}, timeout=timeout,
                               return_when=asyncio.FIRST_COMPLETED)
        finally:
            held_wait.cancel()
        if held.is_set() and not task.done():
            logger.info(f"🖐️ Desktop takeover active for {self.sandbox_id}")
            return True
        task.cancel()
        if self._takeover_task is task:
            self._takeover_task = None
        # The cancel may land after the lock was acquired (the wait timed out
        # in the same tick) — then the finally releases it, and no human ever
        # had the mouse: nothing to disclose.
        self._takeover_started_at = None
        self.changed.set()
        return False

    def _finish_takeover(self) -> None:
        """Close the active takeover interval (manual release or expiry)."""
        self._takeover_task = None
        self._last_used_at = time.time()
        # Record the completed interval — the agent loop consumes it once to
        # tell the model the human had the mouse (its screen memory is stale:
        # the user may have logged in, typed, navigated, moved windows…). A
        # timeout-cancel that never acquired the mouse leaves
        # _takeover_started_at unset → nothing to disclose.
        if self._takeover_started_at is not None:
            self._last_takeover = (
                datetime.fromtimestamp(self._takeover_started_at),
                datetime.now(),
            )
            self._takeover_started_at = None
        self.changed.set()

    def release_takeover(self) -> None:
        task = self._takeover_task
        if task is not None and not task.done():
            task.cancel()
            self._finish_takeover()
            logger.info(f"🖐️ Desktop takeover released for {self.sandbox_id}")
        else:
            self._takeover_task = None

    def consume_takeover(self) -> Optional[Tuple[datetime, datetime]]:
        """One-shot: the last completed takeover interval, or None.

        The agent loop calls this right after its action unblocks; at most
        one loop consumes it (GUI tasks serialize on the task lock, and a
        takeover can only interleave while exactly one is running).
        """
        tk, self._last_takeover = self._last_takeover, None
        return tk

    # ── agent-initiated hand-off (ask-human) ─────────────────────────────
    # The agent ASKS for a human step (login, captcha, 2FA…) instead of the
    # user having to guess when to grab the mouse. The asking tool call parks
    # here — the agent loop is blocked by an ordinary pending tool call, no
    # sleep-polling — until the user clicks 完成 / 跳过 in the desktop panel
    # (POST …/desktop/handoff), or nobody responds within the timeout.
    # Taking control still goes through the normal takeover (input_lock); the
    # hand-off only adds "what to do" and "tell me when you're done".

    @property
    def handoff(self) -> Optional[Dict[str, Any]]:
        """Public view of the pending desktop hand-off (no future), or None.

        Keeps the historic `id`/`reason` keys in addition to the broker's
        `request_id`/`prompt` so existing tests and callers keep working.
        """
        h = self.human.pending
        if not h or h["kind"] != "desktop":
            return None
        return {"id": h["request_id"], "request_id": h["request_id"],
                "reason": h["prompt"], "prompt": h["prompt"],
                "timeout": h["timeout"], "started_at": h["started_at"]}

    async def request_human(self, reason: str,
                            timeout: Optional[float] = None) -> Tuple[str, float]:
        """Park until the user finishes or skips the requested step.

        Returns (outcome, waited_seconds); outcome is one of
        done / skipped / timeout / unavailable / limit / busy / cancelled.
        Must be called with the task lock held (one screen, one request at a
        time). The input lock is NOT held while waiting — the human needs it.

        The wait itself lives on the run-level `HumanRequestBroker`, shared
        with `dra-ask`, so one pending human request covers both kinds."""
        if not self.stream_enabled or not self._stream_url:
            return "unavailable", 0.0  # no live UI: nobody could ever answer
        # dctx.changed is the UI wakeup for stream/takeover changes; keep
        # setting it around the wait so the existing event pump and tests see
        # the hand-off transition. The broker has its own changed event too.
        self.changed.set()
        ans = None
        try:
            ans = await self.human.request(
                kind="desktop", prompt=reason, timeout=timeout,
                extend_if=lambda: self.takeover_active,
            )
        finally:
            # The human's grip ends WITH the request. A request that never
            # started (unavailable/limit/busy) must not release a takeover
            # owned by another pending request or another CU task.
            if ans is None or ans.status not in ("unavailable", "limit", "busy"):
                self.release_takeover()
            self.changed.set()
        outcome = "done" if ans.status == "answered" else ans.status
        logger.info(f"🙋 Desktop hand-off {outcome} after {ans.waited:.0f}s ({self.sandbox_id})")
        return outcome, ans.waited

    def complete_handoff(self, outcome: str) -> bool:
        """The user's answer to the pending desktop hand-off (done / skipped).

        Kind-scoped: a generic `dra-ask` question must never be answered by
        the desktop card or by turn cleanup.
        """
        h = self.human.pending
        if not h or h["kind"] != "desktop":
            return False
        status = "answered" if outcome == "done" else "skipped"
        return self.human.answer(h["request_id"], status)

    def get_control_url(self) -> Optional[str]:
        """Full-control noVNC URL (same server, same password as the
        view-only stream — `view_only` is a noVNC client-side flag, the
        password is the credential). Returned only to the owning user by the
        takeover endpoint; like the view-only URL it is never persisted."""
        if self.sbx is None or not self._stream_url or not self._stream_auth_key:
            return None
        return self.sbx.stream.get_url(
            view_only=False, auth_key=self._stream_auth_key
        )

    async def cleanup(self) -> None:
        # A pending hand-off dies with the turn (its waiter is being
        # cancelled anyway; this just unblocks it promptly if not).
        self.complete_handoff("skipped")
        if self._fonts_task is not None and not self._fonts_task.done():
            self._fonts_task.cancel()
        # Turn is over: even an un-released takeover must let go (the sandbox
        # is about to be killed anyway, but the lock must not outlive the
        # context — a cancelled predecessor's cleanup runs in the same turn
        # the next run reuses the registry slot).
        self.release_takeover()
        if self.sbx is not None:
            sid = self.sandbox_id
            try:
                await self.stop_stream()
                unregister_sandbox(sid)
                if self.persistent:
                    # The owner's desktop (javis.md §P3.28): paused, not killed.
                    await desktop_persist.park(self._owner, self.sbx)
                else:
                    # kill() is a blocking e2b HTTP call — off the event loop.
                    await asyncio.to_thread(self.sbx.kill)
                    logger.info(f"🧹 Desktop sandbox {sid} cleaned up")
            except Exception as e:
                logger.error(f"Desktop cleanup failed: {e}")
            finally:
                if self._held_since is not None:
                    self.held_seconds += time.monotonic() - self._held_since
                    self._held_since = None
                if self.persistent:
                    desktop_persist.release(self._owner, self)
                    self.persistent = False
                # The password dies with the sandbox — drop it from the
                # global redactor, which would otherwise grow by one secret
                # (5 variants, each scanned on every tool output) per desktop
                # ever created, for the life of the process.
                if self._stream_auth_key:
                    unregister_runtime_secret(self._stream_auth_key)
                self.sbx = None
                self.sandbox_id = None
                self._stream_url = None
                self._stream_auth_key = None
                self._browser = None

    # ── screenshots ──────────────────────────────────────────────────────

    async def screenshot_data_url(self) -> Optional[str]:
        """Fresh desktop screenshot as a budgeted JPEG data URL.

        The CU target is much smaller than the general vision cap: these
        images ride every CU model round, and the rolling window in the CU
        loop keeps several of them in context at once.
        """
        if self.sbx is None:
            return None
        try:
            raw = await asyncio.to_thread(self.sbx.screenshot)
            raw = bytes(raw)
        except Exception as e:
            logger.warning(f"Desktop screenshot failed: {e}")
            return None
        if not sniff_image_mime(raw):
            logger.warning("Desktop screenshot: not a recognized image")
            return None
        # never_shrink=True: the model reads click coordinates off this image,
        # so it must stay 1:1 with the screen (1024x720). Only JPEG quality
        # steps down under the cap — never the pixel geometry.
        return await asyncio.to_thread(
            encode_image_data_url, raw, max(self.screen_size),
            config.computer_use_screenshot_b64_max_bytes, True,
        )

    # ── desktop snapshot (cross-turn browser session) ─────────────────────

    async def save_profile(self, key: Optional[str]) -> None:
        """Turn end of a successful run: the owner's profile to its store.
        Only a profile key saves (javis.md §P3.28 — per-conversation desktop
        snapshots are no longer made). The owner's paused desktop takes a
        live copy when one is due (it is only the fallback); a run that
        borrowed a fresh desktop while another held the owner's saves
        nothing; a fresh-per-turn desktop (persistence off) saves each time,
        browser closed."""
        owner = profile_owner(key)
        if self.sbx is None or not owner or self.no_save:
            return
        if self.persistent:
            if not await desktop_persist.backup_due(owner):
                return
            # The browser writes its cookie store every ~30 s: a login made
            # just before this copy would not be in it (seen live). Wait
            # until a flush has passed since the screen was last used — once
            # a day at most, after the answer went out.
            wait = self._last_used_at + COOKIE_FLUSH_SECONDS - time.time()
            if wait > 0:
                await asyncio.sleep(wait)
            if await self.snapshot_desktop(key, close_browser=False):
                await desktop_persist.mark_backup(owner)
            else:
                await desktop_persist.mark_backup_failed(owner)
            return
        await self.snapshot_desktop(key)

    async def snapshot_desktop(self, key: str, close_browser: bool = True) -> Optional[Dict[str, Any]]:
        """Zip the desktop's /home/user inside the sandbox and upload it to a
        PRIVATE OSS object via presigned PUT (same pattern as the code-sandbox
        snapshot, minus the per-file manifest). Returns a summary dict or
        None on any failure.

        Fail-closed on the ACL step: a desktop snapshot holds the user's
        browser session (logged-in sites, cookies) — if it can't be made
        private it must not survive at all.
        """
        local = key.startswith(LOCAL_PREFIX)
        # An OSS key outside the oss store (an unattended run under `local`,
        # or `off`) saves nothing.
        if self.sbx is None or (not local and (not _cloud_enabled() or desktop_store() != "oss")):
            return None
        sbx = self.sbx
        # A live copy is the fallback of a desktop that stays; with the browser
        # closed it is the last one before the desktop is killed.
        timeout = config.snapshot_create_timeout if close_browser else config.desktop_live_snapshot_budget
        t0 = time.time()
        deadline = t0 + timeout
        stdout = await self._run_snapshot_job(sbx, close_browser, deadline)
        if stdout is None:
            await self._discard_snapshot(sbx)
            return None
        manifest = None
        for line in stdout.splitlines():
            if line.startswith("SNAPSHOT_MANIFEST_JSON:"):
                try:
                    manifest = json.loads(line[len("SNAPSHOT_MANIFEST_JSON:"):])
                except json.JSONDecodeError:
                    pass
                break
            if line.startswith("SNAPSHOT_ERROR:"):
                logger.warning(f"Desktop snapshot skipped: {line.strip()}")
                return None
        if not isinstance(manifest, dict):
            logger.warning(
                f"Desktop snapshot produced no manifest: {stdout[:300]}")
            return None
        if local:
            return await self._save_local(key, manifest, t0, deadline)
        put_url = sign_snapshot_url(key, "PUT")
        # Bounded well under the script's own budget: the sandbox↔OSS link can
        # be slow, and a snapshot is worth at most a browser session — stalling
        # a finished turn for ten minutes to save one must not happen (live
        # measurement: a 45 MB payload exceeded the 600 s script timeout and
        # the turn paid for it). Degrading to "no desktop snapshot" is fine.
        upload_timeout = min(timeout, config.desktop_snapshot_upload_timeout)
        upload_cmd = (
            f"curl -fsS --retry 1 --max-time {upload_timeout} "
            f"-H 'Content-Type: application/zip' -T /tmp/desktop_snapshot.zip "
            f"'{put_url.replace(chr(39), '%27')}' && rm -f /tmp/desktop_snapshot.zip"
        )
        try:
            await asyncio.to_thread(sbx.commands.run, upload_cmd,
                                   timeout=upload_timeout + 30)
        except Exception as e:
            logger.warning(f"Desktop snapshot upload failed: {e}")
            return None
        try:
            await asyncio.to_thread(_set_object_private, key)
        except Exception as e:
            logger.warning(f"Desktop snapshot ACL set failed for {key}, deleting object: {e}")
            await delete_snapshot_object(key)
            return None
        logger.info(
            f"📸 Desktop snapshot saved: {key} "
            f"({manifest.get('zip_size', 0) / 1e6:.1f} MB zip, "
            f"{manifest.get('total_files', '?')} files) in {time.time() - t0:.1f}s"
        )
        return manifest

    async def _run_snapshot_job(self, sbx, close_browser: bool, deadline: float) -> Optional[str]:
        """Zip the desktop in a detached job and wait for it in short calls:
        its output, or None (failed, or not done by `deadline`). A call that
        fails is repeated — the job does not depend on it."""
        try:
            await asyncio.to_thread(sbx.commands.run, SNAPSHOT_DISCARD, timeout=20)
            await asyncio.to_thread(sbx.commands.run, _desktop_snapshot_create_script(close_browser), timeout=20)
        except Exception as e:
            # The job may have started all the same (a lost answer): ask.
            logger.info(f"Desktop snapshot job: no answer to its start ({e})")
        while True:
            try:
                r = await asyncio.to_thread(
                    sbx.commands.run,
                    f"cat {SNAPSHOT_JOB}.rc 2>/dev/null && cat {SNAPSHOT_JOB}.out; true", timeout=15)
                code, _, out = (r.stdout or "").partition("\n")
                if code.strip():
                    if code.strip() != "0":
                        logger.warning(f"Desktop snapshot script failed: exit={code.strip()} {out[:300]}")
                        return None
                    return out
            except Exception as e:
                logger.info(f"Desktop snapshot job: poll failed ({e})")
            if time.time() >= deadline:
                logger.warning("Desktop snapshot not done in time — given up")
                return None
            await asyncio.sleep(SNAPSHOT_POLL_SECONDS)

    async def _discard_snapshot(self, sbx) -> None:
        """Nothing of a snapshot that was given up stays behind (it is the
        owner's browser profile). A failure is left to the turn-end cleanup."""
        try:
            await asyncio.to_thread(sbx.commands.run, SNAPSHOT_DISCARD, timeout=20)
        except Exception as e:
            logger.info(f"Desktop snapshot leftovers not removed now: {e}")

    async def _read_snapshot(self, sbx, size: int, deadline: float) -> bytes:
        """The zip, in parts small enough for a link that drops big bodies
        (SNAPSHOT_PART_BYTES), each tried a few times, checked as a whole."""
        async def again(call):
            for attempt in range(1, SNAPSHOT_PART_TRIES + 1):
                try:
                    return await asyncio.to_thread(call)
                except Exception:
                    if attempt == SNAPSHOT_PART_TRIES or time.time() >= deadline:
                        raise
                    await asyncio.sleep(0.5 * attempt)

        r = await again(lambda: sbx.commands.run(
            f"rm -f {SNAPSHOT_ZIP}.part.*; split -b {SNAPSHOT_PART_BYTES} -d -a 4 {SNAPSHOT_ZIP} {SNAPSHOT_ZIP}.part. "
            f"&& sha256sum {SNAPSHOT_ZIP}", timeout=30))
        digest = (r.stdout or "").split()[0] if (r.stdout or "").split() else ""
        out = bytearray()
        for i in range((size + SNAPSHOT_PART_BYTES - 1) // SNAPSHOT_PART_BYTES):
            if time.time() >= deadline:
                raise TimeoutError("transfer not done in time")
            part = f"{SNAPSHOT_ZIP}.part.{i:04d}"
            out += bytes(await again(lambda: sbx.files.read(part, format="bytes", request_timeout=30)))
        if len(out) != size or hashlib.sha256(out).hexdigest() != digest:
            raise ValueError(f"profile zip does not match ({len(out)} of {size} bytes)")
        return bytes(out)

    async def _save_local(self, key: str, manifest: Dict[str, Any], t0: float,
                          deadline: float) -> Optional[Dict[str, Any]]:
        """The local store: pull the zip through the files API and replace
        the owner's profile. Any failure keeps the previous profile."""
        path = local_profile_path(key)
        if not path:
            return None
        if (manifest.get("zip_size") or 0) > config.desktop_local_snapshot_max_bytes:
            logger.warning(f"Desktop snapshot too big for the local store "
                           f"({manifest.get('zip_size')} bytes) — kept the previous profile")
            return None
        try:
            size = int(manifest.get("zip_size") or 0)
            if size <= 0:
                raise ValueError("empty zip")
            data = await self._read_snapshot(self.sbx, size, deadline)
            await asyncio.to_thread(_write_profile, path, data)
        except Exception as e:
            logger.warning(f"Desktop snapshot (local) failed: {e}")
            await self._discard_snapshot(self.sbx)
            return None
        logger.info(f"📸 Desktop profile saved locally ({len(data) / 1e6:.1f} MB, "
                    f"{manifest.get('total_files', '?')} files) in {time.time() - t0:.1f}s")
        return manifest

    # ── action layer ─────────────────────────────────────────────────────

    async def execute_action(self, action: Dict[str, Any]) -> Dict[str, Any]:
        """Execute one desktop action. Every SDK call is blocking (e2b HTTP)
        — off the event loop. Returns {"ok": bool, "detail": str}; detail is
        short by design, it goes straight into the model's tool result."""
        if self.sbx is None:
            return {"ok": False, "detail": "desktop sandbox not available"}
        self._last_used_at = time.time()
        try:
            return await self._execute_action(action)
        finally:
            self._last_used_at = time.time()

    async def _execute_action(self, action: Dict[str, Any]) -> Dict[str, Any]:
        sbx = self.sbx
        w, h = self.screen_size
        a = str(action.get("action") or "").strip().replace("-", "_")
        if a in ("open_url", "launch"):
            await self.ensure_fonts()

        def _xy(kx: str, ky: str) -> Tuple[int, int]:
            # Reject, don't clamp: a model that reads coordinates off a
            # differently-sized mental image (production: click 1231,91 on a
            # 1024-wide screen) would otherwise click the screen EDGE — where
            # window close buttons live — and be told it succeeded.
            x, y = int(action.get(kx, -1)), int(action.get(ky, -1))
            if not (0 <= x < w and 0 <= y < h):
                raise ValueError(
                    f"({x}, {y}) is outside the {w}x{h} screen — x must be 0..{w - 1}, "
                    f"y 0..{h - 1}. Measure on the latest screenshot (it is exactly {w}x{h}).")
            return x, y

        def _exec() -> str:
            if a == "screenshot":
                return "screenshot taken"
            if a == "open_url":
                url = str(action.get("url") or "")
                if not url:
                    raise ValueError("open_url requires 'url'")
                if not self._browser:
                    raise ValueError("no browser found in the desktop sandbox")
                # NOT sbx.launch(): that is `gtk-launch <app>`, which wants a
                # .desktop id — given the binary path it fails ("no such
                # application", verified live) inside a background command,
                # so nothing opened while we reported success. Start the
                # binary directly; with a browser already running this opens
                # a new tab in it.
                flags = _CHROME_FLAGS if "chrom" in self._browser else ""
                sbx.commands.run(
                    f"nohup {shlex.quote(self._browser)} {flags} {shlex.quote(url)} "
                    f">/tmp/browser.log 2>&1 &",
                    background=True, timeout=0,
                )
                # Return only once a browser WINDOW is on screen: a cold start
                # on a fresh profile takes ~16 s (measured), and returning
                # earlier handed the model a screenshot of an empty desktop —
                # it then slept, re-clicked and relaunched (production).
                win_class = "chrome" if "chrom" in self._browser else "firefox"
                state = sbx.commands.run(
                    f"timeout 30 xdotool search --sync --onlyvisible --class {win_class} "
                    f">/dev/null 2>&1 && echo UP || "
                    f"(pgrep -x chrome >/dev/null || pgrep -f '[f]irefox' >/dev/null) "
                    f"&& echo SLOW || echo DOWN", timeout=45).stdout or ""
                if "DOWN" in state:
                    raise RuntimeError("the browser did not start — check with a screenshot and retry")
                sbx.wait(1500)  # let the page paint a first frame
                if "SLOW" in state:
                    state = sbx.commands.run(
                        f"xdotool search --onlyvisible --class {win_class} >/dev/null 2>&1 "
                        f"&& echo UP || echo SLOW", timeout=15).stdout or ""
                if "SLOW" in state:
                    return (f"browser is starting but no window yet for {url} — "
                            "take a screenshot in a few seconds")
                return f"opened {url} in browser (page may still be loading — take a screenshot to check)"
            if a == "launch":
                app = str(action.get("app") or "")
                if not app:
                    raise ValueError("launch requires 'app'")
                # Same gtk-launch trap as open_url: run the program directly
                # when it is a command; fall back to gtk-launch for .desktop ids.
                q = shlex.quote(app)
                flags = _CHROME_FLAGS if "chrom" in app else ""
                sbx.commands.run(
                    f"if command -v {q} >/dev/null 2>&1; then nohup {q} {flags} >/tmp/launch.log 2>&1 & "
                    f"else gtk-launch {q} >/tmp/launch.log 2>&1 & fi",
                    background=True, timeout=0,
                )
                sbx.wait(2000)
                return f"launched {app}"
            if a in ("click", "right_click", "double_click", "middle_click"):
                x, y = _xy("x", "y")
                {
                    "click": sbx.left_click,
                    "right_click": sbx.right_click,
                    "double_click": sbx.double_click,
                    "middle_click": sbx.middle_click,
                }[a](x, y)
                sbx.wait(500)
                return f"{a.replace('_', ' ')} at ({x}, {y})"
            if a == "type":
                text = str(action.get("text") or "")
                if not text:
                    raise ValueError("type requires 'text'")
                sbx.write(text, chunk_size=50, delay_in_ms=15)
                sbx.wait(300)
                return f"typed {len(text)} chars"
            if a == "press":
                keys = action.get("keys") or action.get("key") or ""
                if isinstance(keys, str):
                    keys = [k.strip() for k in keys.split(",") if k.strip()]
                if not keys:
                    raise ValueError("press requires 'keys'")
                sbx.press(keys[0] if len(keys) == 1 else keys)
                sbx.wait(300)
                return f"pressed {'+'.join(str(k) for k in keys)}"
            if a == "scroll":
                direction = action.get("direction") or "down"
                if direction not in ("up", "down"):
                    raise ValueError("scroll direction must be 'up' or 'down'")
                try:
                    amount = max(1, min(int(action.get("amount", 1)), 20))
                except (TypeError, ValueError):
                    amount = 1
                sbx.scroll(direction, amount)
                sbx.wait(300)
                return f"scrolled {direction} {amount}"
            if a == "drag":
                x1, y1 = _xy("x", "y")
                x2, y2 = _xy("x2", "y2")
                sbx.drag((x1, y1), (x2, y2))
                sbx.wait(300)
                return f"dragged ({x1},{y1}) -> ({x2},{y2})"
            if a == "status":
                title = ""
                try:
                    title = sbx.get_window_title(sbx.get_current_window_id())
                except Exception:
                    pass
                cur = sbx.get_cursor_position()
                return f"screen {w}x{h}, window: {title or '(none)'}, cursor: {cur}"
            raise ValueError(f"unknown action '{action.get('action')}'")

        try:
            detail = await asyncio.to_thread(_exec)
            return {"ok": True, "detail": detail}
        except Exception as e:
            return {"ok": False, "detail": f"action failed: {e}"}

    # ── handoff ──────────────────────────────────────────────────────────

    async def handoff_outputs(self, main_sbx: Optional[Any]) -> List[str]:
        """Copy files under /home/user/outputs from the desktop sandbox into
        the code sandbox (same relative paths). The next main-loop bash round
        scans the code sandbox, so these surface as result cards and the next
        snapshot persists them. SDK files API directly — no OSS round-trip."""
        sbx = self.sbx
        if sbx is None or main_sbx is None:
            return []
        try:
            r = await asyncio.to_thread(
                sbx.commands.run,
                "find /home/user/outputs -type f -printf '%s\\t%p\\n' 2>/dev/null | head -200",
                timeout=30,
            )
        except Exception as e:
            logger.warning(f"Desktop handoff: outputs listing failed: {e}")
            return []
        moved: List[str] = []
        for line in (r.stdout or "").splitlines():
            line = line.strip()
            if not line:
                continue
            size_s, _, path = line.partition("\t")
            path = path.strip()
            if not path.startswith("/home/user/outputs/"):
                continue
            rel = path[len("/home/user/"):]
            try:
                size = int(size_s)
            except ValueError:
                size = 0
            if size > _HANDOFF_MAX_BYTES:
                logger.warning(f"Desktop handoff: skipping {rel} ({size} bytes > cap)")
                continue
            try:
                content = await asyncio.to_thread(sbx.files.read, path, "bytes")
                content = bytes(content)
                # GUI-generated files are an exfil channel just like sandbox
                # files — scrub before they enter the shared workspace.
                content = await asyncio.to_thread(_redact_file_content, content)
                await asyncio.to_thread(main_sbx.files.write, f"/home/user/{rel}", content)
                moved.append(rel)
            except Exception as e:
                logger.warning(f"Desktop handoff: {rel} failed: {e}")
        if moved:
            logger.info(f"🔁 Handed {len(moved)} desktop file(s) to the workspace: {moved}")
        return moved


def takeover_note(start: datetime, end: datetime, lang: str = "en") -> str:
    """Disclosure text for the agent: a HUMAN had the mouse while the agent
    was paused, so its memory of the screen is stale. Injected into the tool
    result that follows the agent's unblock (CU loop: en; main loop: zh)."""
    secs = int((end - start).total_seconds())
    span = f"{start:%H:%M:%S}–{end:%H:%M:%S}"
    if lang == "zh":
        return (
            f"[接管披露] 你暂停期间，人类用户从 {span}（约 {secs} 秒）直接接管并操作了桌面。"
            "屏幕状态可能已被改变（登录、输入、跳转页面、移动/关闭窗口、滚动等），"
            "你之前看到的画面已不可信——以本条附带的最新截图为唯一依据，"
            "先核对当前状态再继续操作。"
        )
    return (
        f"[TAKEOVER NOTICE] While you were paused, a human user directly "
        f"controlled the desktop from {span} (~{secs}s). They may have changed "
        "the screen (logged in, typed, navigated, moved or closed windows, "
        "scrolled). Your earlier view is stale — treat the attached fresh "
        "screenshot as the only source of truth; verify the current state "
        "before your next action."
    )


def handoff_result_text(outcome: str, reason: str, waited: float, lang: str = "en") -> str:
    """What the agent is told after an ask-human hand-off. Every non-done
    outcome says explicitly NOT to ask again — otherwise a model that hit a
    login wall re-asks in a loop."""
    secs = int(waited)
    if lang == "zh":
        return {
            "done": (f"[人工协助完成] 用户已在桌面上完成你请求的操作（约 {secs} 秒）：{reason}\n"
                     "期间屏幕已被人改变，你之前看到的画面已不可信——以附带的最新截图核对结果，再继续任务。"),
            "skipped": (f"[人工协助被跳过] 用户选择不做这一步：{reason}\n"
                        "不要再次请求同一件事。换一种不需要它的方法，或在最终回答中说明这一步无法完成。"),
            "timeout": (f"[人工协助超时] 等待 {secs} 秒无人响应（用户可能不在电脑前）：{reason}\n"
                        "不要反复请求。换一种方法，或在最终回答中说明需要用户协助的步骤。"),
            "unavailable": "[人工协助不可用] 当前没有可交互的用户界面，无法请求人工操作。换一种方法，或在最终回答中说明。",
            "limit": "[人工协助次数已用完] 本轮已多次请求人工操作。不要再请求，换方法或在最终回答中说明。",
            "busy": "[人工协助繁忙] 已有另一个问题在等待用户回答。不要并发请求，先等当前请求结束或换方法。",
            "cancelled": "[人工协助已取消] 本轮已停止，不需要继续这一步。",
        }.get(outcome, f"[人工协助结束] {outcome}")
    return {
        "done": (f"[HUMAN HELP DONE] The user completed the step you asked for (~{secs}s): {reason}\n"
                 "A human changed the screen — your earlier view is stale. Verify the result on the "
                 "attached fresh screenshot, then continue."),
        "skipped": (f"[HUMAN HELP SKIPPED] The user chose not to do this step: {reason}\n"
                    "Do NOT ask again. Work around it, or report in your summary that this step could not be done."),
        "timeout": (f"[HUMAN HELP TIMED OUT] Nobody responded within {secs}s (the user may be away): {reason}\n"
                    "Do NOT ask again. Work around it, or report the step that needs the user in your summary."),
        "unavailable": ("[HUMAN HELP UNAVAILABLE] There is no interactive user right now. "
                        "Work around it, or report it in your summary."),
        "limit": ("[HUMAN HELP LIMIT REACHED] You already asked several times this turn. "
                  "Do not ask again; work around it or report it in your summary."),
        "busy": ("[HUMAN HELP BUSY] Another question is already waiting for the user. "
                 "Do not ask concurrently; wait for it to finish or work around it."),
        "cancelled": "[HUMAN HELP CANCELLED] The turn was stopped.",
    }.get(outcome, f"[HUMAN HELP ENDED] {outcome}")
