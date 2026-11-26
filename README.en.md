# Javis

English · [中文](README.md)

**An always-on personal agent.** Ask once; it remembers, keeps watch, works in the background, and comes back to you when there is something to say. No juggling several chats and remembering which one is doing what: you talk to it alone, and it decides what to hand off, what to wait for and when to speak up. Self-hosted, Apache-2.0.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/home-dark.png">
  <img alt="Javis home: the sky of the day; in the main line, a finished task and a watch that fired" src="docs/images/home-light.png">
</picture>

> **Early (0.1), and the interface is in Chinese only.** The agent itself answers in the language you write in. The author uses it daily on one macOS machine. Linux was run through once on Ubuntu 24.04 (arm64, nested Docker); x86 Linux and server deployments (nginx + systemd) are untested. APIs and data may change.

## A day with Javis

This really ran in the demo account the screenshots come from (in Chinese there):

1. **You ask.** "Tell me as soon as Beijing drops below 4.5 °C." "Find out what to check before signing a lease in Beijing, as a one-page printable checklist. Do it in the background."
2. **It works, and the conversation stays free.** The checklist goes to a background task; the backend reads the temperature every ten minutes and calls no model until the line is crossed.
3. **It comes back.** A finished task, a crossed threshold or a due reminder starts a turn by itself, and you are notified only of what you need to know.
4. **You teach it.** Rate a notice "useful" or "don't bother me", or say "keep it short from now on": it writes that into its memory, which you can read and edit.

![Forty minutes of the demo: after three messages, a reminder, a finished task and a met condition each start a turn](docs/images/timeline.en.png)

## What it does

| | | Needs |
|---|---|---|
| **Main line** | One conversation that never ends. Messages, reminders, task results and watches all arrive here. | |
| **Reminders and follow-ups** | "Remind me in two minutes": it comes back by itself. Anything recurring is only *proposed*, as a card you confirm. | |
| **Background tasks** | Research, reports and analysis run as separate tasks with their own workspace. Open one to watch, steer or continue it; an interrupted task carries on. | |
| **Watches** | Checks a page, an API or a feed, and wakes up only when a threshold is crossed, something changes or there is a new entry. | |
| **Notices** | Toasts and system push, with no tab open. | HTTPS or a local address for push |
| **Memory** | Markdown files you can edit; every change can be undone. | |
| **Skills and connectors** | `SKILL.md` skills; MCP connectors with OAuth sign-in. | an account at each connector |
| **A sandbox to work in** | Shell, code, web search, vision, sub-agents. | Docker or e2b |
| **Virtual desktop** | A cloud desktop for GUI work that you can watch, take over, or sign in on. | **an e2b key** |

![The notices page of the console: each notice can be rated useful or "don't bother me"](docs/images/console.png)

## Before you start

- **"Always on" means the machine is on and the backend is running.** Nothing fires while it is off or asleep. A missed reminder or scheduled task runs once if you are back within 6 hours; **later than that it is skipped, one-time reminders included** (all that is left is a "missed" entry under scheduled tasks). For real always-on use, put it on a machine that stays up.
- **It reacts to what you asked for.** Only four things make it act: your message, a timer, news of a task, a watch. It does not go through your calendar or mail on its own, and there is no feed of suggestions.
- **Storage is on your machine, but content leaves it.** Conversations, images and the relevant memory and file contents go to the model endpoint you configure; search queries and page URLs go to Tavily; the virtual desktop and e2b sandboxes run in e2b's cloud; connectors talk to their services; push notices travel encrypted through the browser vendor.
- **Your key pays, and there is no spending limit.** Of the author's own use from 20 to 26 November, **64% of the tokens went to turns nobody typed and to background tasks**. Medians: about 120K tokens for a typed turn, 230K for an event turn, 2M for a background task (nearly 7M at most), with about three quarters of the input served from cache. A small sample: read it as orders of magnitude. Only counts are capped (3 running tasks, 20 watches). **Set a limit with your model provider first**; the usage page shows spending by origin.
- **One owner per deployment.** You can invite others, but the main line belongs to the first account.

## Quick start

You need Python 3.11+, Node.js 22.12+, Docker, **a model that accepts images and tool calls** (text-only models do not work) and a [Tavily](https://tavily.com) key.

```bash
git clone https://github.com/Paul33333/JAVIS-Agent javis && cd javis
bash setup.sh             # creates .env, installs dependencies, builds the sandbox image (~1.8 GB)
# edit .env and fill in the two items below
bash start.sh             # backend :6333, frontend :7333
```

```dotenv
# Model, option 1: DeepSeek (default)
deepseek_api_keys=sk-...

# Model, option 2: any OpenAI-compatible endpoint
# DRA_MODEL_PROFILE=openai
# DRA_MODEL_BASE_URL=https://api.example.com/v1
# DRA_MODEL_API_KEY=...
# DRA_MODEL_NAME=...

# Web search
TAVILY_API_KEYS=tvly-...

# Optional: the virtual desktop (https://e2b.dev)
# e2b_api_keys=e2b_...
```

`start.sh` ends with a register link that carries a setup code: register with it. **The first account is the owner**; after that, registering takes an invite code. From then on, open <http://localhost:7333>. `bash status.sh` shows the state, `bash stop.sh` stops it.

Without an active virtualenv or conda environment, Python dependencies go into `.venv` here. Everything else has a default: [`.env.example`](.env.example). Model settings: [models.md](docs/architecture/models.md). Docker trouble: [local-docker.md](docs/local-docker.md) (Chinese).

### The first five minutes

1. **Turn on notices:** 后台 (Console) → 通知 (Notices) → 开启 (Turn on).
2. **A reminder:** "Remind me to drink water in two minutes", then close the tab.
3. **A watch:** "Tell me when Beijing drops below 5 °C, using the open-meteo API."
4. **A background task:** "Find out …, make it a one-page HTML, in the background, and tell me when it is done."
5. **Its character:** 记忆 (Memory) → `javis-persona.md`: how it addresses you, its tone, its language.

## Data, backup, upgrade

All runtime data lives in `data/` (`JAVIS_DATA_DIR` moves it), outside git; settings are the checkout's `.env`, logs are in `logs/`.

| What | Where (under `data/`) |
|---|---|
| Conversations, memory, tasks, skills, connectors | `conversations.db` (plus `-wal` and `-shm` while running) |
| Push key | `javis_vapid.pem` |
| Workspaces and results | `workspaces/`, `files/` |
| Uploads, project files, image previews | `uploads/`, `project_files/`, `previews/` |
| Browser sign-ins (with the virtual desktop) | `desktop_profiles/` |

**Back up** by copying `data/` and `.env` after `bash stop.sh`. They hold keys, sign-ins and every conversation: keep them confidential.

**Upgrade:**

```bash
bash stop.sh && git pull && bash setup.sh && bash start.sh
```

The database migrates itself at start, so back up first. If `docker/sandbox/` changed, also run `bash scripts/build_docker_sandbox.sh`.

## Security boundaries

Javis runs commands the model writes, in a sandbox, and reads web pages.

**Enforced by code:**
- In main-line turns nobody typed (reminders, timers, watches, task results) and the tasks they start, signed-in connectors offer read-only tools only.
- A recurring task exists only after you confirm its card.
- Connector and skill credentials are injected outside the sandbox and never enter it.
- Known secrets are removed from sandbox output; HTML made by the model runs isolated; watches cannot reach private addresses.

**Left to the model's judgment:**
- **A turn you typed, and the tasks it starts, have full access to your connectors.** Nothing forces a confirmation before sending, publishing or spending.
- **Scheduled tasks outside the main line** (those that run in their own conversation) have full access to the connectors you picked for them; none by default.
- The sandbox has internet access, and connectors that need no sign-in are not limited to read-only.
- Prompt injection cannot be ruled out: a page it reads may try to direct it. **Do not give a connector more than you can afford to lose.**

**When you deploy:**
- **The Docker sandbox is for a single user's own machine.** Isolation is the container's; it can reach services on the host's `127.0.0.1`, and model and Tavily keys may enter it as environment variables. Never put it behind open registration.
- Loopback only by default. For other devices, use an HTTPS reverse proxy ([`nginx.conf.example`](nginx.conf.example)); do not expose the frontend dev server.
- On Linux with Docker and default settings, turns nobody typed cannot use signed-in connectors: [local-docker.md](docs/local-docker.md) (Chinese).

Report vulnerabilities as described in [SECURITY.md](SECURITY.md); all the rules are in [security.md](docs/architecture/security.md).

## How it works

![Architecture: what you type starts a turn directly; timers, watches and task ends go through an inbox, which a worker takes in batches; results come back to you as notices; the host is trusted, the sandbox is not](docs/images/architecture.en.png)

- **A thin spine and ordinary tools.** The host gives an event table, one worker and notices; everything else is a `dra-*` command the model may choose to call. Nothing is forced on every turn.
- **Instructions unfold on demand.** The main loop has two tools, run a command and edit a file. Connector tools are not registered as model tools: each connector is one line in the prompt, and `dra-mcp tools` / `schema` show more only when needed. The tool list never changes, so connecting a service does not break the prompt cache. A connector that cannot be used is named with the reason, never silently dropped.
- **Quiet by default.** In a turn nobody typed, you hear something only if it calls `dra-notify`; when unsure, it does not.
- **Rights follow whoever started the turn.** A turn you typed has every connector tool; main-line turns started by a reminder, a timer, a watch or a task result have only the read-only tools of signed-in connectors. The host decides, not the model.
- **The steward does no long work.** The main line listens and judges, tasks do the work, so you can always talk to it.

Built with React + Vite, FastAPI + SQLite, and Docker or e2b. Start with [javis.md](docs/architecture/javis.md) (how it works), [javis-decisions.md](docs/architecture/javis-decisions.md) (why), [key-files.md](docs/architecture/key-files.md) (where things are) and [deployment.md](docs/architecture/deployment.md) (production). [`CLAUDE.md`](CLAUDE.md) indexes all the design notes, and serves coding agents too.

## Contributing

Issues and pull requests are welcome in English or Chinese: [CONTRIBUTING.md](CONTRIBUTING.md). The author has run Javis only on macOS and arm64 Linux, so test reports from x86 Linux and server deployments (nginx + systemd) are especially useful; help with an English interface is welcome too.

Javis was rebuilt from the author's DeepResearchAgent, a research workstation, hence the `dra-*` commands, the `DRA_*` variables and the `/DeepResearchAgent` endpoint.

## Design article and credits

The reasoning behind the design is in [this article](https://github.com/Paul33333/tinymind-blog/blob/main/content/blog/javis-%E4%B8%80%E4%B8%AA%E5%B8%B8%E9%A9%BB%E4%B8%AA%E4%BA%BA%E6%99%BA%E8%83%BD%E4%BD%93%E7%9A%84%E8%AE%BE%E8%AE%A1.md) (Chinese). Two public articles shaped it most: Anthropic's [Building always-on agents](https://claude.com/resources/articles/building-always-on-agents) and the DeepSeek Harness team's [Super-agent design](https://mp.weixin.qq.com/s/zoS7GlReWPhfCjENGxXCdg) (Chinese).

## License

[Apache-2.0](LICENSE). Fonts and icons: [THIRD_PARTY_LICENSES.md](THIRD_PARTY_LICENSES.md).
