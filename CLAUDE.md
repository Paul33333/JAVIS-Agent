# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

**This file is an index.** The full design notes (what each subsystem does, its invariants, and the measurements / incidents behind them) live in [`docs/architecture/`](docs/architecture/). **Before changing a subsystem, read its note** (table below); when behavior changes, update the note there, and add a line here only if it is an invariant every session must know. This file is loaded into every session and must stay far below the 150k-char limit. Don't use `@docs/...` imports here: they load eagerly too, which defeats the split.

## Javis (this repository)

**This repository is Javis**, an always-on personal agent rebuilt on top of DeepResearchAgent (DRA), whose code it started from.
- **Before touching the main line, events, notices, `dra-notify` or `dra-later`, read [docs/architecture/javis.md](docs/architecture/javis.md).** It holds the design as it is now; the decisions are in [javis-decisions.md](docs/architecture/javis-decisions.md).
- **Single owner.** The deployment's first account is the owner; registration is invite-only by default. The long-term target is a multi-user server on e2b: a feature that works only on docker refuses clearly on e2b and gets a line in javis.md "Gaps before a server".
- **Main line.** There is one per owner: an ordinary pinned conversation. Events (`dra-later` follow-ups, tasks in `javis` mode) are queued in `javis_events`, and one worker folds them into one main-line turn.
- **Delivery: web UI only** (external chat channels were tried and dropped). `dra-notify` stores a notice; the web UI shows a toast and an unread badge, and Web Push brings it to the owner's subscribed browsers as a system notification, tabs closed too (§P3.23). A turn of timers only is silent unless the agent calls `dra-notify`.
- **Ports.** Backend 6333, frontend 7333 (`BIND_PORT`, `JAVIS_FRONTEND_PORT` in `.env`).
- **Never share an OSS bucket between deployments**: with another database, the boot snapshot audit deletes that deployment's snapshots as orphans.

The rest of this file describes the DeepResearchAgent base, which still applies.

## Project Overview

The base is a local-first deep research agent that orchestrates an LLM-powered main agent inside a FastAPI backend, delegating work to sub-agents whose bash runs in e2b sandboxes (their LLM loop runs in the sandbox too by default, or on the backend in `host` sub-agent mode for a model endpoint the sandbox cannot reach). Computer use (`desktop/computer_use.py` / `desktop/desktop_manager.py`) adds a second, on-demand e2b **desktop** sandbox (Ubuntu XFCE + Chrome + noVNC) for GUI tasks, driven by a host-side LLM loop, with a view-only VNC 旁观 window and human takeover in the frontend. For a single-user machine the code sandbox can instead be a local Docker container on a host directory (`DRA_SANDBOX_BACKEND=docker`, `sandbox/docker_sandbox.py`: no snapshots, no OSS). Modularized into config / sandbox_manager / agent_loop / db / auth. Sub-agents call LLM APIs directly via OpenAI-compatible clients — no public URL or HTTP callback required. One codebase serves two deployment profiles (`DRA_MODEL_PROFILE`: `deepseek` / `openai`, see Model Configuration). Frontend supports multiple conversations with a left sidebar, SQLite-backed persistence, and user registration/login with JWT authentication.

## Commands

```bash
# One-click setup + start (recommended)
bash setup.sh      # .env from the example, Python deps (the active env, else .venv), npm, docker image
bash start.sh      # Start backend (:6333) + frontend (:7333)

# Local Docker code sandbox instead of e2b (DRA_SANDBOX_BACKEND=docker): docs/local-docker.md
bash scripts/build_docker_sandbox.sh [--check]       # build the sandbox image / check engine + image

# Or start them separately
python server.py                     # Backend only
cd frontend && npm install && npm run dev            # Frontend only

# Install Python dependencies
pip install -r requirements.txt

# Python dependencies are locked in constraints.txt (read by requirements.txt): bash scripts/update_constraints.sh [pkg …]

# Tests (also run by .github/workflows/ci.yml on every push / PR)
pip install -r requirements-dev.txt && python -m pytest -q   # backend (deepseek profile)
DRA_MODEL_PROFILE=openai python -m pytest -q                 # backend, the other profile
ruff check                                                   # lint gate: pyflakes rules only (ruff.toml)
cd frontend && npm test && npm run build                      # vitest + tsc -b + vite build
```

`tests/conftest.py` sets the test env **at import time** and disables `.env` loading (`PYTHON_DOTENV_DISABLED`): modules capture `config` on first import, and `load_dotenv()` used to pull the developer's real keys into every run — 90 tests passed locally only because a real `deepseek_api_keys` was present, and failed on a clean checkout. The suite also runs in a throwaway directory with a DB that cannot be opened (`NO_DB`), so a test never reaches the developer's `conversations.db`: one that needs a DB sets `db.DB_PATH` and calls `init_db()`.

CI runs the backend suite on Python 3.11 and 3.13 × every profile (`DRA_MODEL_PROFILE` = `deepseek` / `openai`, plus any a checkout registers in the optional `javis_private` package, see [models.md](docs/architecture/models.md)); conftest carries all their fake credentials. So a test never hard-codes a model (use `config.config.model_name`, or a registry constant when it tests that model's spelling), and a test of one sub-agent mode pins it (`monkeypatch.setattr(…config, "subagent_mode", "host")`).

## Deployment (Production)

Full checklist, plus the incident behind each rule: [docs/architecture/deployment.md](docs/architecture/deployment.md). In short:
- `bash deploy.sh` runs git pull → `pip install -r requirements.txt`, then import self-checks for `e2b_desktop` and `multipart` → frontend build → publish to `WEB_ROOT` (`/var/www/javis`) → restart the backend. The restart goes through `systemctl` once `javis.service` is installed, otherwise through nohup. A failed build never touches `WEB_ROOT`.
- Nginx: `location /api/` → `http://127.0.0.1:6333/` with the `/api` prefix stripped (`nginx.conf.example`). Set `root` once, at server level, and never to a directory under `/root` (that gives a 500 redirect cycle). The cache headers are required: `index.html` gets no-cache, hashed `/assets/*` get immutable.
- Keep the `bcrypt<4.1` pin: passlib reads `bcrypt.__about__`, which 5.x removed.
- The backend binds `127.0.0.1` (`BIND_HOST`), so nginx is the only public entry point.

## Architecture

```
React Frontend (frontend/*, port 7333) — react-router-dom v7 + Zustand
    │  Auth: /login, /register pages; layout routes (AuthInitializer → ProtectedRoute → AppShell → ChatPage)
    │  Rail (Javis / 后台 / 定时任务 / 对话 / 记忆 / 技能 / 连接器) + conversation list in 对话; main line = sky band + transcript + desk (docs/architecture/design.md)
    │  File upload: paste-to-upload, drag-drop on input card, inline file preview bar
    │  POST /api/DeepResearchAgent (SSE streaming) + /api/upload (multipart)
    │  GET/POST /api/conversations, GET/PATCH/DELETE /api/conversations/:id
    │  POST /api/auth/register, /api/auth/login, /api/auth/password, GET /api/auth/me, /api/usage, /api/admin/*
    ▼
Backend (FastAPI, port 6333) — one package per subsystem (absolute imports: `from agent import agent_loop`):
    │  server.py : FastAPI entry — lifespan + app assembly only (deploy/start/systemd run it by name)
    │  routers/   one APIRouter per domain — common (ownership/admin/notify/shared helpers), accounts, usage, research (/DeepResearchAgent, /runs, /events, desktop/human), conversations, projects, tasks, files, shares, javis, skills, mcp_servers, memories
    │  core/      the base
    │     config.py             : AgentConfig, model list, tool definitions
    │     db.py                 : SQLite (aiosqlite) — every table, async CRUD
    │     auth.py               : JWT (HS256, 7-day), bcrypt password hashing, get_api_or_jwt_user dependency
    │     login_limit.py        : password-guessing throttle
    │     setup_code.py         : the first account's setup code (made at boot while there is no account, logged; db.register_user checks it)
    │     data_layout.py        : runtime data in data/ (JAVIS_DATA_DIR); moves the old root layout in at start
    │     run_registry.py, user_events.py, async_utils.py : detached runs, live events, asyncio helpers
    │  shared/    shipped verbatim into the sandbox (stdlib only); importing the package also registers them under their sandbox names
    │     context_compaction.py : head/tail verbatim, middle → 7-section note + full record saved as a file, trim fallback
    │     file_editor.py        : `edit_file` tool, pure half (path confinement, view / str_replace / insert, UI display string)
    │     model_retry.py        : whether a failed model call is worth repeating, and how long to wait
    │  agent/     the loop and what runs inside a turn
    │     agent_loop.py         : Unified AgentLoop (stream + non-stream), history, per-round token usage, compaction wiring, marker dispatch (desktop/CU/ask)
    │     prompts.py            : System prompt (`get_system_prompt` + optional sections), `summarize_workspace`
    │     markers.py            : Sandbox → host `__DRA_*__` marker protocol, command-position gate, dra-ask standalone check, tool-result rendering, `fold_usage`
    │     subagent_host.py      : `dispatch_bash` — every command goes through it; in `host` sub-agent mode it runs `dra-subagent` on the backend (LLM here, bash in the sandbox), otherwise a pass-through
    │     subagent_bridge.py    : Host sub-agent mode: commands run as written; `dra-subagent` asks over request/answer files in the sandbox, one watcher per turn, tokens, heartbeat, cancel
    │     subagent_trace.py     : Live sub-agent trajectories — event schema + validation/redaction, per-tool-call traces (SSE + `subagent_traces` table), context-var link, sandbox-file tailing
    │     background_agents.py  : The turn's background sub-agents (`--background`, `dra-agents`): run, report once, wait, cancel, resume
    │     human_requests.py     : Run-level HumanRequestBroker — dra-ask + desktop ask-human waiting primitive (one pending per turn, UUID ids, timeout/extension/cancel)
    │     steering.py           : Run-level SteerQueue — messages the user sends mid-run, injected at the next round boundary
    │     vision.py             : Image sniff/encode (base64 data URLs), rolling in-context image window, log redaction, `never_shrink` for screenshots
    │     turn_records.py       : Earlier turns' process (messages.segments) as files a follow-up turn can grep: /tmp/dra_history/turn-<N>.txt
    │     turn_checkpoints.py   : a running turn's process kept, so a cut-short task can carry on
    │  sandbox/   the code sandbox
    │     sandbox_manager.py    : Sandbox lifecycle, bash execution, file scanning + Aliyun OSS upload, snapshots (private bucket) + startup ACL/orphan audit
    │     docker_sandbox.py     : Local Docker code-sandbox backend (single-user machines): e2b's Sandbox surface over the docker CLI + the host-directory workspace
    │     egress_proxy.py       : Docker backend's stand-in for e2b's egress proxy: adds a turn's skill / connector credential headers on the host, outside the container
    │     e2b_persist.py, sandbox_secrets.py : paused e2b workspaces; e2b-side secrets for the egress proxy
    │     workspace_io.py, workspace_saves.py, preview_store.py : host reads / writes of a workspace; snapshots still running after a turn; image previews
    │  desktop/   computer use
    │     desktop_manager.py    : E2B desktop sandbox lifecycle, GUI action layer, screenshots, VNC stream + takeover, ask-human hand-off, desktop snapshots
    │     computer_use.py       : Host-side computer-use loop (the dra-computer-use sub-agent): act → screenshot → decide
    │     desktop_persist.py    : the owner's one paused desktop
    │  javis/     the main line, events, tasks, watches, push (javis.md): javis.py, javis_db.py, javis_tasks.py, javis_handover.py, javis_watch.py, javis_push.py
    │  features/  what the owner adds
    │     skills.py, skill_fetch.py : Skills (技能): SKILL.md / archive validation, built-ins, per-turn context, prompt listing, picked-skill note, sandbox mirror; imports
    │     mcp_connectors.py     : MCP connectors (连接器): validation, per-turn context, proxy-auth rules, prompt info, sandbox servers.json, 测试连接 (+ sandbox fallback), OAuth state + token refresh
    │     mcp_oauth.py, mcp_relay.py, mcp_catalog.py : OAuth protocol steps (SSRF-guarded); the read-only relay for unattended turns; 常用连接器
    │     memory.py             : Long-term memory (记忆): per-turn context, prompt info, sandbox mirror zip, edit_file routing for `memories/`, restore/undo
    │     scheduler.py          : 定时任务
    │  Main agent loop: LLM API → tool_call (execute_bash | edit_file) → sandbox → tool_response → loop
    ▼
e2b Sandbox
    ├── dra-search        (cli_tools/dra_search.py)    — Tavily web search
    ├── dra-open-url      (cli_tools/dra_open_url.py)  — Tavily URL extraction
    ├── dra-subagent      (cli_tools/dra_subagent.py)  — Self-contained sub-agent loop
    ├── dra-look          (cli_tools/dra_look.py)      — Image-look stub (real work host-side / in the sub-agent loop)
    ├── dra-desktop       (cli_tools/dra_desktop.py)   — One virtual-desktop action (real work host-side)
    ├── dra-computer-use  (cli_tools/dra_desktop.py)   — GUI task (same file as dra-desktop; dispatches on argv[0])
    ├── dra-ask           (cli_tools/dra_ask.py)       — Ask the user a question (marker; real wait host-side)
    ├── dra-agents        (cli_tools/dra_agents.py)    — Manage background sub-agents (marker; real work host-side)
    ├── dra-schedule      (cli_tools/dra_schedule.py)  — Propose a scheduled task (marker → a card; only the user creates it)
    ├── dra-mcp           (cli_tools/dra_mcp.py)       — The user's MCP connectors (Streamable HTTP client, stdlib only)
    ├── dra-tools         (cli_tools/dra_tools.py)     — Tool listing
    ├── shared/context_compaction.py                          — the host's compaction module, copied in so sub-agents share it
    ├── shared/model_retry.py                                 — the host's rules for which failed model calls go again, copied in the same way
    └── shared/file_editor.py                                 — the host's edit_file logic, copied in so sub-agents share it
    ▼
e2b Desktop Sandbox (on demand, computer use only)
    └── Ubuntu XFCE + Chrome + noVNC, owned by desktop_manager — the code sandbox cannot reach it
```

## Design notes — where the details live

| Note | Covers | Read before touching |
|------|--------|----------------------|
| [javis.md](docs/architecture/javis.md) | the main line, events, notices, tasks, watches, the relay, push, e2b persistence, gaps before a server; why: [javis-decisions.md](docs/architecture/javis-decisions.md) | `javis/`, `features/mcp_relay.py`, `agent/turn_checkpoints.py`, `sandbox/e2b_persist.py`, `desktop/desktop_persist.py`, `routers/javis.py` |
| [security.md](docs/architecture/security.md) | SSRF guard, filename sanitizing, `/share` sanitizing, ownership (`_owns`), agent HTML origin, secret-redaction chokepoints, private snapshot bucket + audit, runtime secrets, blocking I/O off the event loop | any endpoint; anything that fetches, serves, stores or renders user / sandbox content |
| [conversations.md](docs/architecture/conversations.md) | SQLite + FK pragma, JWT auth, invites + admin + disabling accounts + password change, new-chat drafts, the placeholder message, server-side titles, token usage + the usage ledger, failed turns, retry | `core/db.py`, `core/auth.py`, `routers/accounts.py`, `routers/usage.py`, `routers/conversations.py`, the chat store's send path |
| [runs-and-streaming.md](docs/architecture/runs-and-streaming.md) | detached runs (re-attach / replay / cancel / client liveness), live events (`/events`, leader election, fallbacks) | `core/run_registry.py`, `core/user_events.py`, `routers/research.py`, `store/chat/sse.ts`, `streamSlice`, `liveEvents.ts`, `useLiveSync` |
| [agent-loop.md](docs/architecture/agent-loop.md) | `execute_bash` + `edit_file`, non-zero exits, the final round, `TODO.md` plan, `dra-ask`, context compaction, sub-agents (in-sandbox loop, time budget, live trajectories), background sub-agents + mid-run messages | `agent/agent_loop.py`, `shared/file_editor.py`, `agent/markers.py`, `agent/human_requests.py`, `agent/steering.py`, `agent/background_agents.py`, `shared/context_compaction.py`, `agent/subagent_trace.py`, `cli_tools/dra_subagent.py` |
| [sandbox.md](docs/architecture/sandbox.md) | time zone, custom templates, egress-proxy secrets + Tavily key rotation, snapshots, eager uploads, live tree, workspace summary, `upload/`, the local Docker backend | `sandbox/sandbox_manager.py`, `sandbox/docker_sandbox.py`, `sandbox/egress_proxy.py`, `sandbox/sandbox_secrets.py`, `cli_tools/install.sh`, `scripts/build_sandbox_templates.py` |
| [vision.md](docs/architecture/vision.md) | uploads as images, `dra-look`, the rolling `VisionWindow`, pixel cap | `agent/vision.py`, `cli_tools/dra_look.py`, image handling in `agent_loop` / `dra_subagent` |
| [computer-use.md](docs/architecture/computer-use.md) | desktop sandbox, marker dispatch, locks, takeover, ask-human, VNC credential, desktop snapshots, frontend panel | `desktop/desktop_manager.py`, `desktop/computer_use.py`, `cli_tools/dra_desktop.py`, `DesktopPanel` |
| [scheduler.md](docs/architecture/scheduler.md) | 定时任务: schedule specs, misfires, concurrency, unattended contract, result modes, inbox, proposals from chat (`dra-schedule`) | `features/scheduler.py`, `routers/tasks.py`, `Task*` components |
| [sidebar.md](docs/architecture/sidebar.md) | content search, ⋯ menu, share links + the public share page, unread, archive, batch, drag & drop, width, keyboard | `Sidebar.tsx`, `components/sidebar/`, `routers/conversations.py` (search / batch), `routers/shares.py`, `SharePage` |
| [memory.md](docs/architecture/memory.md) | 记忆: scopes, turn-start context, read-only mirror, `edit_file` routing, undo | `features/memory.py`, `routers/memories.py`, `MemoryManager` |
| [skills.md](docs/architecture/skills.md) | 技能 P1–P3: format, progressive disclosure, picks, mirror, trust, drafts, versions, scope, imports, shares, credentials, usage | `features/skills.py`, `features/skill_fetch.py`, `routers/skills.py`, `builtin_skills/`, `Skill*` components |
| [mcp.md](docs/architecture/mcp.md) | 连接器: why a CLI not native tools, Streamable HTTP client, proxy-injected credentials, OAuth sign-in + refresh + token keeper, sandbox fallback of 测试连接, 常用连接器, tool switches, turn wiring, UI | `features/mcp_connectors.py`, `features/mcp_oauth.py`, `routers/mcp_servers.py`, `cli_tools/dra_mcp.py`, `McpPage` |
| [projects.md](docs/architecture/projects.md) | 项目: instructions, files bundle, `project/` mirror, ownership, caps, outputs flowing back | `routers/projects.py`, `Project*` components, `AddToProject` |
| [design.md](docs/architecture/design.md) | the look: colour roles, "the day" (sky band, desk), rail / list / ⌘K palette / phone tabs, transcript, the mark, shared parts | anything the user sees |
| [frontend.md](docs/architecture/frontend.md) | routing, activity feed, tool detail panel + auto-open, file refs, sources, file-state paths, preview, responsive, turn outline, message layout, upload, code / thinking blocks, dark mode, floating buttons, column width, CSS rules, nullables | `frontend/src/**` |
| [models.md](docs/architecture/models.md) | the single model, thinking toggle, tool-call budgets, DeepSeek vision API limits | model lists in `core/config.py`, any model / API-parameter change |
| [deployment.md](docs/architecture/deployment.md) | the full production checklist | `deploy.sh`, `nginx.conf.example`, `javis.service` |
| [key-files.md](docs/architecture/key-files.md) | one-line role of every important file | finding where something lives |

## Invariants — do not regress

One line each. The reasons and details are in the linked notes.

**Security** ([security.md](docs/architecture/security.md))
- A server-side fetch of a client-supplied URL calls `_assert_fetchable(url)` first and uses `follow_redirects=False` (`/file-content`, `/download-all`, and any new endpoint that fetches).
- A client filename joined onto a server directory goes through `config.safe_filename()`, both at the endpoint and at the disk access. Uploads keep a random 8-hex prefix on the host disk only; `config.strip_upload_prefix()` removes it before anything the agent or the user sees.
- `/share/:token` renders others' content on the app's origin, so an XSS there is account takeover. Its data is a field whitelist (`_share_snapshot`), research process only when opted in; `MarkdownContent` takes no raw HTML (no `rehype-raw`, custom `urlTransform` or KaTeX `trust`); `SharePage` keeps its CSP meta tag, stays outside `AuthInitializer` and never sends the token. Details: [security.md](docs/architecture/security.md).
- Legacy `/share` HTML: bodies through `nh3.clean()`; every name / URL through `_escape_html()` **and** `_safe_http_url()`. `/share-html/{name}` serves only `share_*.html`, basename-stripped. Share pages are random-named and recorded.
- Every conversation-scoped endpoint, `/DeepResearchAgent` included, checks `_owns(conv, user_id)`. Owner-less rows are visible to the API key only, and the API key sees nothing else: it is off unless `DRA_API_KEYS` is set, is never an admin, and never goes into the frontend (no `VITE_*` secret: whatever Vite inlines is public). In `core/db.py` a per-owner list with `user_id=None` means owner-less rows, never everyone's.
- Password checks go through `login_limit` (counted before bcrypt, taken back on success; 429): `/auth/login`, `/auth/password`, and any new one. `/docs` and `/openapi.json` are off unless `DRA_API_DOCS=1`.
- Registration takes an invite code unless `DRA_REGISTRATION=open` (`db.register_user`, atomic). The first account takes the setup code instead, in every mode (`core/setup_code.py`: made at boot while there is no account, logged, 0600 beside the DB; no file = nobody gets in). Admin is derived (`DRA_ADMIN_USERNAMES`, else the first account), never stored; admin endpoints use `require_admin` and `/admin/usage` returns numbers only. A password change invalidates older JWTs (`decode_access_token`) and drops the account's Javis push subscriptions, and so does disabling an account, which also cancels its runs, ends its `/events` streams and stops its scheduled tasks; anything that starts a run re-checks `is_user_disabled` right before `start_run`.
- Agent-generated HTML never runs with the app's origin: `openHtmlSandboxed` / the preview iframe (sandboxed srcdoc, flags `HTML_PREVIEW_SANDBOX`). Never `allow-same-origin` or `allow-top-navigation`.
- Everything leaving the sandbox is redacted by `config.SecretRedactor`: `execute_bash_async`, `DeliverableUploader` (file scrub; files over `eager_upload_max_bytes` = the scrub's cap are never uploaded), `_read_todo_raw` (redact before truncating), `edit_file_async`, `/workspace-archive` + `/workspace-file`, sub-agent trace events (`subagent_trace.normalize`). A new sandbox secret also goes into `config._sandbox_secret_values()`; a per-sandbox secret goes through `register_runtime_secret()`.
- Snapshots go through `_snapshot_bucket()` (the private bucket) and their ACL is verified fail-closed. Presigned URLs never reach the client. The boot audit deletes only provably-ours orphans.
- User uploads and their thumbnails never touch the public-read bucket: `put_private_object` into `uploads/<conv>/` and `upload-thumbs/<owner>/`. The restore presigns only this conversation's keys (`upload_key_allowed`), and `/upload-thumb` derives the key from the caller. dra-look previews too: `look-images/<conv>/`, served by `/look-image` after `_owns`, their URL only on `tool_resp` (never in the model's message). Thumbnails and previews go through `preview_store` (without OSS: owner-only files under `config.preview_dir`, same endpoint checks; javis.md §P3.34).
- Blocking I/O in async code runs in `asyncio.to_thread`: e2b file I/O, sandbox creation, kill, local files, bcrypt, `getaddrinfo`. Sandbox creation is shielded, and a cancelled creation's orphan is killed.
- The docker sandbox backend is for a single-user machine only (container-level isolation, our own API keys in the container's env, and on Docker Desktop the container reaches the host's `127.0.0.1` services): never the backend of a deployment with open registration. Its read-only mirrors are per-container tmpfs mounts (`docker_sandbox.mirror_dirs`), never host directories — Docker Desktop does not enforce a chmod on the bind mount. Skill / MCP connector credentials stay out of the container there too: `sandbox/egress_proxy.py` sets them on the host side (token-guarded, refuses loopback / link-local destinations). Its workspace files are served only through `docker_sandbox.resolve_file` (symlinks resolved, confined to the conversation's directory) after `_owns`, and written from the host only through `docker_sandbox.write_file` (never follows a link the agent made). Details: [sandbox.md](docs/architecture/sandbox.md).
- The desktop sandbox gets no secrets (its only env var is `TZ`). The VNC URL rides only the owner's SSE event, never the DB, `/share` or the non-stream result.
- MCP connector credentials and OAuth access tokens, like skill credentials, reach a server only as egress-proxy header rules (`extra_network_rules`), never as sandbox env or files; the host's 测试连接 checks every request and redirect hop with `_assert_fetchable` (`mcp_connectors._guard`). A scheduled run gets only the connectors its task selected (none by default): `mcp_context(conv, only=…)`, so the others have no proxy rule. Details: [mcp.md](docs/architecture/mcp.md).
- A sandbox `__DRA_*__` marker is dispatched only when the command invokes the tool at command position (`_command_invokes_tool`, after heredoc bodies and quoted strings are stripped).

**Javis** ([javis.md](docs/architecture/javis.md))
- Producers only insert events (`javis.enqueue`); only the worker starts main-line turns. Intake is exactly-once by `dedup_key`. A failed event turn is retried with a backoff, alone on its last try, and the owner is told when it is given up (§P3.38).
- The owner is reached only through `javis_notifications` (`dra-notify`) and the main line itself. A deliverable reaches the owner as a reference, not a typed path: `dra-notify --file` (checked host-side, `javis_tasks.resolve_ref`), and `tasks/ID/PATH` always opens the task's original, never the main line's `get` copy. Outside the page a notice is Web Push (`javis/javis_push.py`): the endpoint is a client URL the server POSTs to, so only https on a known push service (`endpoint_allowed`, at subscribe and at send) + `_assert_fetchable`, no redirects; the VAPID private key stays on the host. The host's osascript notification is only the fallback for an owner with no push subscription and no web UI connected. Details: [javis.md](docs/architecture/javis.md) §P3.19, §P3.23.
- Event-started main-line turns (reminders, tasks, watches) are unattended: `mcp_context(read_only=True)`. Credentialed connectors offer only `readOnlyHint` tools, and their credential rides **no proxy rule** (not even a skill's on the same host): `dra-mcp` reaches them only through the host's MCP relay (`features/mcp_relay.py`, per-turn token), which forwards no other `tools/call` (every body checked, whatever the method; fail closed) — one mechanism on docker and e2b; on e2b without `DRA_PUBLIC_BASE_URL` they are unavailable (`relay_unreachable`). Never widen this without the maintainer. Details: [javis.md](docs/architecture/javis.md) §P3.25.
- `dra-watch` fetches run on the host: every URL and redirect hop goes through `_assert_fetchable`. Watch data reaches the model only inside `<watch_data>`, as data.
- `dra-notify` / `dra-later` / `dra-watch` / `dra-task` work only in the main line, only as standalone commands, and only for the tool the command invokes (marker `__DRA_JAVIS__`).
- Recurring work is only ever proposed (`dra-schedule propose` → a card the owner confirms; main-line default mode `javis`), never set up by the agent: `dra-later` is one-time only, and the prompt forbids chaining it. `dra-schedule` works only in a turn the owner typed (`javis_db.last_user_source` is None — the broker is no gate, event turns have one). Details: [javis.md](docs/architecture/javis.md) §P3.20.
- A `dra-task` task is an ordinary conversation (`conversations.javis_task_id`) run in the background (`javis/javis_tasks.py`). Its connectors follow the main-line turn that started it, judged on the host (`javis_db.last_user_source`: typed → full, event → read-only), never from the model; its memory is read-only; its end reaches the owner only as a `task` event through the main line. The main line reads a task's files only through `dra-task get` (host-side copies into its own `tasks/<id>/`, `resolve_file`-confined, redacted) and changes them only by asking the task (`dra-task send`): one writer per workspace, except the task's `from_javis/`, where `dra-task start / send --file` puts host-side copies (`javis/javis_handover.py`: `resolve_ref`, redacted, streamed, all or nothing; they wait in `javis_handover_dir` until the task's next turn installs them, §P3.35). An event turn never sends to a task whose running round has full access (`_round_access`, host-side), and a message from Javis always carries its sender head (`steering.JAVIS_SENDER`), never the owner's (§P3.36). A cut-short task is carried on with `dra-task retry` (host-written message; keeps the owner's access unless an event turn's words are in its conversation; from an event turn only `failed` tasks, capped), never restarted as a new task; its process is kept by `agent/turn_checkpoints.py`, in its own table until the turn ends, and settled before the next question is stored (§P3.37). A task ends with its answer (`[DONE]`), not with the run's clean-up, where the host can read its workspace (§P3.41). What the owner does inside a task reaches the main line only as lines of the next `<turn_context>` (`owner_rounds`), never as an event (§P3.38). A task's `dra-ask --javis` is answered unattended only by the turn that very question started (`javis.question_turn`, claimed alone) and only until it is passed on (`escalate`); it is material, never an approval (§P3.39). The main line's system prompt carries the steward workflow (`_JAVIS_WORKFLOW`), not the research one. Details: [javis.md](docs/architecture/javis.md) §P3.
- The main line has no desktop (prompt section left out, `dra-desktop` / `dra-computer-use` refused, `AgentLoop._in_mainline`): GUI work is a task's, and a task waiting on the owner (`ask-human` / `dra-ask`) notifies them on the host (`HumanRequestBroker.on_change` → `javis.notify_owner`, the notice opens the task). Main-line event turns start with `ask_available=False` (questions off, steering on). Details: [javis.md](docs/architecture/javis.md) §P3.21.
- The owner's browser profile (local desktop-snapshot store, `data/desktop_profiles/<owner>.zip`, 0600) is restored and saved only by runs the owner started (`_desktop_restore_key(conv_id, attended)`: typed turns, full-access tasks — never scheduled runs or event turns, and the workspace refresher keeps the same flag). The snapshot script closes the browser (main process only) before zipping. The profile is one per owner in both stores (`profile_key`: `local:<owner>` / `desktop-profiles/<owner>.zip`), and only a profile key saves. With `DRA_DESKTOP_PERSIST=pause` (default) the owner's desktop itself stays: ONE paused e2b desktop per owner (`desktop/desktop_persist.py`), claimed by one attended run at a time (a second gets a fresh desktop from the profile that saves nothing back); a resume first kills any leftover stream (old VNC password); turn end stops the stream, removes `~/outputs`, pauses; the profile is a live copy at most daily after the cookie flush. Housekeeping kills only `kind=desktop` sandboxes of this deployment that are not recorded, and the workspace audit skips them. Details: [javis.md](docs/architecture/javis.md) §P3.22, §P3.28.
- `javis.mainline()` is serialized (`_mainline_lock`): concurrent first requests once made three main lines. In the web UI `/` is home (the owner's main line, `HomeRoute`); new independent chats are drafted at `/new` (`openNewChat`). The mark is Javis's status light (`JavisMark` + `useJavisState`: idle / working / alert / offline — rail, mini window, the tab icon via `faviconSvg`); amber means only "needs you", read from the live runs' pending requests (`summary.waiting`, never from notices alone) plus unread notices, and an unopened task result is a separate green dot (`ready`, javis.md §P3.32). The look is [design.md](docs/architecture/design.md). Details: [javis.md](docs/architecture/javis.md) §P3.15–16.
- A rating of a notice (有用 / 不必打扰 + note) is data only: it never starts a turn and reaches the model only in the next main-line `<turn_context>` (ratings since the start of the last turn that answered — stateless, `javis._feedback_lines`), with Javis's own rules file `javis-notice-rules.md`. Details: [javis.md](docs/architecture/javis.md) §P3.24.
- Every main-line turn, typed or event-started, gets its history through `javis.cap_history` (the head is never compacted and the main line never ends; the window moves in steps); `TODO.md` is reset each main-line turn.
- The main line's system prompt must not change between turns (prompt cache): anything per-turn (time, threads, follow-ups, watches, memory file sizes, workspace listing, unattended / read-only state) goes into `<turn_context>` (`prompts.javis_turn_context`), never into the system prompt. Details: [javis.md](docs/architecture/javis.md) §6b.

**Backend**
- In `host` mode with the bridge (default), a command runs in the sandbox as written and `dra-subagent` is served over `subagent_bridge` — only for the token of a command running now; the command's end cancels its sub-agents. Never parse bash to find sub-agents again (the parser is the `DRA_SUBAGENT_BRIDGE=0` fallback, to be removed). The app's default thread pool is `config.blocking_io_threads`: a command holds a worker while its sub-agents run. Details: [agent-loop.md](docs/architecture/agent-loop.md).
- Sub-agents nest at most `config.subagent_max_depth` (3) levels below the main agent, in both modes; past it `dra-subagent` is refused (exit 3), never run or redirected to the sandbox. The CLI's default (`MAX_DEPTH`) is drift-guarded against config.
- Where `dra-subagent`'s model loop runs is `config.subagent_mode` (`DRA_SUBAGENT_MODE`, else the profile's: `deepseek` → `sandbox`, `openai` → `host`). `AgentLoop.execute_tool` always calls `subagent_host.dispatch_bash` — tests patch `agent_loop.dispatch_bash`, never `execute_bash_async` there. Details: [agent-loop.md](docs/architecture/agent-loop.md).
- Everything a deployment writes goes under `data_layout.DATA_DIR` (`data/`; logs in `logs/`), never a new path in the checkout's root; an old location gets a line in `data_layout.LEGACY` so the next start moves it.
- Every DB connection goes through `db._connect()`, which sets the per-connection `PRAGMA foreign_keys=ON`.
- e2b's `CommandExitException` is a normal `{exit_code, stdout, stderr}` result, never a retry.
- When the tool budget is hit, the loop runs one more round with `tool_choice="none"` to deliver the summary.
- Failed turns are persisted with `messages.error`, never snapshotted, and skipped by `_server_history`. A snapshot that does not save keeps the older snapshot and records the turn's files as an `overlay` with `stale: true` (`merge_unsaved_manifest`; the prompt says the workspace is partly older) — never clear or delete. Details: [sandbox.md](docs/architecture/sandbox.md).
- A streaming turn sends `complete` + `[DONE]` **before** its workspace snapshot (written as "unsaved" first, then overwritten on success). Whatever reads snapshot state — the next turn, scheduled fires, `/workspace-file`, `/workspace-archive` — first waits on `workspace_saves`. Deliverables upload in the background (`DeliverableUploader`); a tool result never waits for an upload.
- `_stream_with_persistence` writes the assistant row **before** forwarding `complete`. A closed run (`Run.closed`) no longer blocks the next one (no 409).
- Any write path that changes what the sidebar shows calls `_notify` / `_notify_conversations` after the commit.
- Tests patch the router that **uses** a name (`routers.research.stream_qa`), not the module that defines it.
- Keep `uvicorn.run(timeout_graceful_shutdown=10)`: an open `/events` stream would otherwise keep the old process alive.
- `shared/context_compaction.py`, `shared/file_editor.py` and `shared/model_retry.py` ship verbatim into the sandbox, so they stay stdlib-only with no `config` import. The host imports them as `shared.<name>` (the package registers their sandbox names too, so a CLI loaded on the host shares them); a CLI's `except ImportError` fallback must never be what runs on the host. Constants copied into the sandbox CLIs (vision caps, `EDIT_FILE_MAX_BYTES`, …) are drift-guarded by tests: change both sides.
- On e2b with `DRA_E2B_PERSIST=pause` (default) a conversation's workspace is ONE sandbox paused between turns (`sandbox/e2b_persist.py`, key `e2bsbx/…` in `snapshot_keys`): a resume always replaces the network rules with this turn's (empty included) or the turn fails; turn end kills the user's processes, clears `/tmp` and the mirrors, then pauses; a rotated e2bsbx key deletes nothing, a deleted conversation kills its sandbox. Host reads / writes of a workspace go through `workspace_io` (docker directory, or `e2b_persist.lease`: the running turn's sandbox, else resumed and paused again; holders counted so neither side pauses the other's). With a bucket, a changed workspace is backed up at most daily (`conversations.workspace_backup_key`, counted as referenced by the snapshot audit) and an idle one (30 days, never a main line) is backed up then killed; without a bucket nothing idle is killed. Housekeeping kills only sandboxes tagged with this database's `deployment` id. The per-turn OSS snapshot rules below apply to `snapshot` mode. Details: [javis.md](docs/architecture/javis.md) §P3.27.
- `TODO.md` is written with `sbx.files.write`, never a shell heredoc.
- Code that talks to the code sandbox uses only the e2b surface `DockerSandbox` also offers (`commands.run`, `files.read/write/write_files/remove`, `kill`, `set_timeout`, `update_network`); a new e2b call gets its `sandbox/docker_sandbox.py` counterpart. Backend differences live behind `docker_sandbox.enabled()`, and tests patch `docker_sandbox.config`.
- Sub-agent steps reach the UI only as `subagent_trace` events / the `subagent_traces` table, never inside message segments (the tool_call segment carries just `traceId` + a summary). The trace caps in `cli_tools/dra_subagent.py` (`TRACE_*`) mirror `agent/subagent_trace.py`: change both. Details: [agent-loop.md](docs/architecture/agent-loop.md).
- A turn ends only when no background sub-agent runs and no mid-run message is queued (`_has_followups`); new things reach the model only at a round boundary (`_inject_pending`, one merged user message). `BackgroundAgents` is the innermost `async with`, so jobs stop before the sandbox dies. Details: [agent-loop.md](docs/architecture/agent-loop.md).
- Tool output reaches a model only through `context_compaction.clip_output` (head + tail; oversized streams spilled to `temp/tool_outputs/`). In a parallel round only `dispatch_bash` runs concurrently; everything that touches per-call loop state stays in `execute_tool`, in call order, and `edit_file` is a barrier. Details: [agent-loop.md](docs/architecture/agent-loop.md).
- A model round is retried only inside the model call (`in_model_call`, `call_model_with_retries`, `retry_call`; rules in `shared/model_retry.py`), never past it: by then the assistant message is in the history, and a command or a desktop action must not repeat. Details: [agent-loop.md](docs/architecture/agent-loop.md).
- Token usage: the cached count is the **max** of its spellings, never the sum (cached ⊆ prompt ⊆ total).
- Usage pages read the append-only `usage_events`, written in the `finally` of `stream_qa` / `non_stream_qa` so failed and stopped turns count. Never sum `messages` (deletes and retries shrink it) or add `scheduled_task_runs` (double-counts). Each row carries the turn's origin (`source`: typed / event / javis_task / scheduled, from the newest user row) and its billed hold of an e2b code sandbox / desktop (`sandbox_seconds` + `sandbox_backend`, `desktop_seconds`; docker is free), so work nobody watched can be told apart (javis.md §P3.29).
- Never put an image in an `assistant` message (a hard 400). Image decoding is capped by pixels (`vision_max_pixels`) as well as by bytes.
- Use `asyncio.wait`-based helpers (`async_utils.wait_event` / `wait_get`), not `asyncio.wait_for`: on Python 3.10, `wait_for` can swallow a cancellation.

**Frontend** ([frontend.md](docs/architecture/frontend.md), [design.md](docs/architecture/design.md))
- Colour classes are roles (`bg-wash`, `text-ink2`, `text-warn`), written once: no `dark:` twins, no palette colours (`src/design.test.ts` fails on either). Colour only says a state (`accent` running, `ok`, `warn` = needs the owner, `bad`); sections are hairlines, not boxes; lists show plain text (`utils/plainText.ts`). Use the parts in `index.css` / `shell/PageHeader` / `ui/Switch` before writing new ones.
- The composer must not autofocus on a touch screen (the phone tab bar hides while a textarea has focus).
- A page holds part of a conversation: its last turns (`?turns=&light=1`), earlier ones on the way up or a jump, a settled turn's process when opened, new rows appended (`refreshConversation`, never a reload). A turn's history is rebuilt from the database (`server_history`), never sent by the page. Details: [frontend.md](docs/architecture/frontend.md) "Loading a conversation".
- Navigate only with react-router's `navigate()`. A new chat is a draft (`openNewChat()`); the conversation is created right before the run request.
- `startStream` pushes the empty assistant placeholder before its first `await`.
- A streamed token re-renders O(1) components, not one per tool step. Nothing above `ChatView` subscribes to `messages` itself; tool rows stay `memo(…, sameRowProps)`; a streaming message renders flat (no 执行过程 split, whose moving edge remounts rows); tokens apply once per frame (`flushTokens`). Details: [frontend.md](docs/architecture/frontend.md).
- Stopping is explicit (`POST /runs/{id}/cancel`). Switching away only detaches the subscription.
- Right-side slot priority is FilePreview > DesktopPanel > ToolDetailPanel > WorkspacePanel, and every explicit "open X" clears whatever outranks X.
- `.md-body` styles element-level typography only, never `code` / `a` / `pre` / `blockquote`. The theme stays a `dark` class on `<html>`, kept in sync with the pre-paint script in `index.html`.
- A `position: fixed` element inside a message wrapper must be portaled to `<body>` (any ancestor's transform, such as an animation with `both`, would anchor it there).
- Nullable DB numbers arrive as `null`, so guard with `!= null`. Use `parseTokenUsage` for `token_usage`.
- A step's type, icon, output parsing and hand-overs come from the command only; execute_bash's `description` is only its label (`toolLabelParts`: the rule label becomes the detail; dra-ask / dra-look keep the rules), never classification or dispatch, may arrive before or after the command, and may be missing.
- Command classification blanks heredoc bodies and quoted strings first (`maskData`, mirroring the backend's `_command_invokes_tool`) and matches tool names only at command position, never with `.includes()`. Names / `--task` are then read from the original text at the matched position.
- No bidi, zero-width or stray BOM characters in tracked source files (`tests/test_source_hygiene.py`); write them as escapes.

## Model Configuration

Models and deployments are configured in `core/config.py`. `MODEL_SPECS` is the model registry (endpoint, key env var, thinking style, window, `reasoning_effort` levels). `PROFILES` picks a deployment's models and budgets. `DRA_MODEL_PROFILE` chooses between `openai` (any OpenAI-compatible endpoint, described by `DRA_MODEL_*`), `deepseek` (the default and this deployment: the only model is `deepseek-flash`, DeepSeek-V4.1-Flash, `https://api.deepseek.com`, key `deepseek_api_keys`; it is DeepSeek's only image-capable model, and native vision is a hard requirement). Every thinking parameter goes through `config.thinking_kwargs()`: on for the main agent, off for sub-agents / CU / compaction. The composer reads the models and their `reasoning_effort` levels from `GET /model-info`; DeepSeek has no levels, so no thinking badge is shown. Budgets: `max_tool_calls = 250`, `subagent_max_tool_calls = 150`; the sandbox CLI gets them via `DRA_SUBAGENT_*` env vars. Full details and the DeepSeek vision API limits: [models.md](docs/architecture/models.md).

## Key Files

The module map above covers the backend; [key-files.md](docs/architecture/key-files.md) gives every important file (backend, `cli_tools/`, `scripts/`, frontend components / stores / hooks / utils) a one-line role.
