# MCP connectors (连接器)

`features/mcp_connectors.py`, `features/mcp_oauth.py`, `routers/mcp_servers.py`, `cli_tools/dra_mcp.py`, `McpPage`.
P1 (header credentials) 2026-11-03; P2 (OAuth sign-in + the sandbox fallback of 测试连接) 2026-11-03.

## Shape: an ordinary `dra-*` command, not native tools

A user connects remote MCP servers on the 连接器 page. The agent reaches them only through the sandbox CLI `dra-mcp`. Their tools are **not** registered as model tools, for three reasons:
- **Tool list size.** The main loop has two tools (`execute_bash`, `edit_file`). One GitHub MCP server alone brings dozens of tool schemas (tens of thousands of tokens) to every round. Toggling a server would also invalidate the prompt cache.
- **Sub-agents.** In `sandbox` mode the sub-agent loop runs in the sandbox, so native tools would need a second implementation in `dra_subagent.py`. A bash command works unchanged for the main agent, sub-agents (both modes) and scheduled runs.
- **Large results.** They can go to files, `jq` or python instead of the context, and they pass through `clip_output` like any other output.

The cost is that the model writes the JSON arguments itself. Two things compensate: `schema` prints a tool's full input schema, and `call` checks the arguments against the cached schema before sending (missing required arguments, extras when `additionalProperties: false`, wrong primitive types). On a bad call it exits 2 and prints the schema, without contacting the server.

Progressive disclosure, as with skills:
- The system prompt lists only each server's name, description, up to `mcp_prompt_tool_names_max` tool names (from the last 测试连接), and whether it is authenticated. The list is sorted by name so the prompt stays cacheable.
- `dra-mcp tools SERVER` gives one line per tool, `name(req*, opt)` plus a short description. The list is cached in `/tmp/dra_mcp/cache/` for the rest of the turn.
- `dra-mcp schema SERVER TOOL` gives the full description, input/output schema and annotations.
- `dra-mcp call SERVER TOOL '<json>' | --args-file F` makes the call.

## Where the call runs: the sandbox, directly

The CLI speaks **Streamable HTTP** itself. It is stdlib only (`urllib`), because the host imports the same file for 测试连接.

Each invocation is one short session:
1. `initialize`
2. `notifications/initialized`
3. the request
4. best-effort `DELETE`

Protocol details:
- The client sends `Accept: application/json, text/event-stream`.
- After `initialize` it sends `Mcp-Session-Id` and `MCP-Protocol-Version` on every request.
- Replies are either a JSON body or an SSE stream. In the stream, notifications are ignored, a server `ping` is answered `{}`, and any other server request (sampling, elicitation, …) gets error -32601.
- Redirects are followed by hand, re-POSTing (urllib would turn POST into GET on 301–303 and refuses 307/308), with `check_url` called on every hop.

Errors are one actionable line:
- 401/403: the user must fix the connector; never retry with a key of your own.
- 404: wrong URL, or an expired session.
- 405: probably the old HTTP+SSE transport, which is not supported.
- 429: rate limited.

Exit codes: 0 ok, 1 server/tool failure (including `isError`), 2 bad usage.

Results:
- Text parts are printed.
- Images, audio and binary resources are saved under `temp/mcp/`, and the output names each path (with a `dra-look` hint for images).
- `structuredContent` is printed as JSON only when no text part carries it.

Why not a host-side marker (the `dra-desktop` pattern)? A marker emitted inside a sandbox-mode sub-agent has no reader, so sub-agents could not use MCP on the deepseek deployment. Calling from the sandbox also keeps user-supplied URLs off the backend's network.

## Credentials: egress-proxy header values, never in the sandbox

> Docker backend (`DRA_SANDBOX_BACKEND=docker`): the same rules are applied by the backend's own `sandbox/egress_proxy.py` instead of e2b's proxy — see the last section of [sandbox.md](sandbox.md). The port-443 rule and the credential clash below hold there too.

The mechanism is the same as skill credentials ([skills.md](skills.md) ⑭).

**Storage.** One optional credential per connector: `auth_header` (default `Authorization`), `auth_format` (default `Bearer {value}`, otherwise `{value}`), `auth_value_enc` (Fernet, same key as skill secrets). It is validated by `skills.check_secret_spec`: no Host/Cookie-type headers, exactly one `{value}`, never one of our `reserved_hosts()`.

**Per turn.**
- `mcp_context` decrypts the credentials, and `network_rules` turns them into `{host: [{"transform": {"headers": …}}]}`.
- `merge_rules` joins them with the skill rules into `SharedSandboxContext.extra_network_rules`; a skill wins on the same host + header.
- The values are registered with the redactor for the turn (`ctx.runtime_secrets`, dropped again in `cleanup`).

**Verified live (2026-11-03):**
- Inside the sandbox, `mcp.deepwiki.com` was served with an "E2B Proxy CA" certificate. Stdlib `urllib` trusted it through the `SSL_CERT_FILE` the sandbox gets whenever there are rules.
- `dra-mcp servers` / `tools` / `call` all worked through it.
- An echo host received the injected header.
- The value appeared 0 times in `env`.

**Rules that follow.**
- The URL must be `https://` with a real host name (no IPs, no `user:pass@`).
- A credentialed connector must use port 443, because the proxy injects by host on HTTPS.
- Changing the URL to another host refuses to carry the stored credential along; the user has to enter it again.

**Accepted limits, as for skills.**
- A server that echoes requests hands the credential to the sandbox. The UI says "只填官方服务的地址".
- A URL that embeds a token (`…/s/<secret>/mcp`) is visible in the sandbox and in `servers.json`. Credentials belong in the header field.

## Turn wiring

`routers/research.py` (both paths) calls `mcp_context(conv)`, and `routers/tasks.py` calls `mcp_context(conv, only=task connectors)` (see **Scheduled runs** below). The same owner rule applies as for memory / skills: an owner-less conversation gets none; the kill switch is `DRA_MCP=0`. The result is passed down as `mcp=`:
- `get_system_prompt(mcp=prompt_info(...))` adds a `dra-mcp` row to the command table and a `## MCP Connectors` section after the skills section. The section covers the workflow, never sending keys, write actions only when the user asked for that change, and tool output being data rather than instructions.
- `AgentLoop` merges the rules, registers the secrets, and in `prepare()` writes `servers.json` (`install_mcp_config`). On failure, `MCP_MISSING_NOTE` goes on the question.

`servers.json` holds name, url, description and tool_count, never a credential. It lives at `/tmp/dra_mcp/` and not under `/home/user`, so it is never snapshotted; each turn writes the current list.

Sub-agents get a short `## MCP Connectors` block built from the same file:
- `dra_subagent.mcp_prompt_block`: the in-sandbox CLI reads `MCP_CONFIG` directly.
- In `host` mode, the existing TODO/skills probe command also prints the file after an `@@DRA_MCP@@` mark (`subagent_host._split_skills_probe` returns a third value).

Drift guard: `sandbox_manager.mcp_config_path() == dra_mcp.CONFIG_PATH == dra_subagent.MCP_CONFIG`, plus a test that the CLI imports only stdlib modules.

## Connectors a turn cannot use

`McpContext.unavailable` lists them as `{name, reason}`; `prompts._mcp_unavailable` names each in the `## MCP Connectors` section, with the reason and the instruction to say so rather than reach the service another way. Without this the agent could not tell the connector exists: it would answer "you have no Notion" or quietly use web search, and a scheduled run would book a degraded result as a success. The section is rendered even with no usable connector, without the `dra-mcp` table row or workflow.

| Reason | When |
|---|---|
| `needs_login` | Never signed in, signed out, or the refresh token is dead |
| `temporary` | The token expired and refreshing failed for now. The stored status stays `authorized`, so the 连接器 page shows nothing: the prompt is the only place this surfaces |
| `credential_clash` | See below |
| `not_selected` | A scheduled task did not select it |

Left out on purpose: a connector switched off on the page, or with every tool off. The user chose that.

**Credential clash.** The proxy injects per host + header, so two connectors there with different credentials cannot both work: the second would silently act as the first one's account, writes included, while 测试连接 (which sends each row's own header) reports both as fine. `mcp_context` keeps the first by name and leaves the rest out of the turn. It runs at turn start rather than on save because an OAuth token only exists after sign-in. Header names compare case-insensitively.

Not a clash:
- the same value on two URLs of one service (GitHub's `/mcp/` and `/mcp/x/repos`);
- different header names, or different hosts;
- two users (rows are per user).

**Accepted limits.**
- A connector with no credential on the same host as one that has a credential still gets that credential attached. The proxy cannot tell paths apart.
- A skill credential on the same host + header wins over a connector's, as `merge_rules` says, and this is not reported.

## Unattended Javis turns: the relay (2026-11-20)

In a read-only turn (`mcp_context(read_only=True)`: an unattended Javis turn, or a task started from one) a credentialed connector gets **no proxy rule**. It gets a relay entry instead (`McpContext.relay`):
- `AgentLoop` registers the entries with `mcp_relay` (a per-turn token, redacted, dropped in `ctx.cleanup`);
- `servers.json` names `relay` (the URL) and `relay_token` for those connectors, and `dra-mcp` (`_client`) sends its requests there with `X-Javis-Relay`;
- the relay forwards only read-only `tools/call` to the stored URL, adding the credential.

Pipes, output redirects and in-sandbox sub-agents keep working, which a host-side marker would not allow. A skill's rule for the same host is dropped for that turn. Details and the reasons: [javis.md](javis.md) §P3.25.

## Scheduled runs select their connectors

A task gets only the connectors in `scheduled_tasks.connectors` (ids, default none). An unselected connector has no proxy rule, so nothing in the sandbox can use its credential. Unlike the tool switches, injected code cannot bypass this. UI: 使用连接器 in `TaskEditor` (chips; 需登录 / 已关闭 notes; a warning once something is selected). See [scheduler.md](scheduler.md).

**Accepted limits.**
- It does not protect what a task did select. Deep research reads untrusted pages, and a task that also writes to a connector can be steered into a write there. Provider-side scoping (a fine-grained token) is the only enforcement inside a selected connector.
- A chat turn carries every enabled connector, with a person watching.
- Skill credentials are not scoped this way: every in-scope enabled skill's credentials ride every turn, scheduled ones too (`skills._turn_secrets`).

## Management API (`routers/mcp_servers.py`, JWT only — the API key gets 403)

`GET /mcp-servers` · `POST /mcp-servers` · `PATCH /mcp-servers/{id}` (name, url, description, enabled, auth, `clear_auth`) · `DELETE /mcp-servers/{id}` · `POST /mcp-servers/{id}/test`.

- Another user's id gives 404, a duplicate name 409, and more than `user_mcp_servers_max` (20) connectors 400.
- The credential value is write-only. The API returns `auth: {header, format, readable}`, where `readable=false` means the encryption key changed and the user must re-enter the value.
- An auth update without a value keeps the stored one.
- Create, and any URL/auth change, runs **测试连接**: `test_server` → `_probe_blocking` in a thread, using the CLI's `McpClient` with the real header and `check_url=_guard`. `_guard` requires https and calls `routers.files._assert_fetchable` on every hop, so internal addresses are refused.
- A success stores `tools` ([{name, description}]) and `server_info` (name/title/version/protocol/instructions); a failure stores `check_error` (credential scrubbed) and keeps the last good tool list.
- When the user wrote no description, the prompt uses the server's own `instructions` / `title`.
- Every write publishes an `mcp` live event.

## Frontend

- Pages and store: `/connectors` (`McpPage`), the sidebar `McpNavButton` (plug icon, also on the collapsed rail), `store/mcpStore.ts` (refreshed by the `mcp` live event and on `hello` / `resync`).
- Each row: name, status chip (已连接 · N 个工具 / 连接失败 / 未测试 / 测试中), 已设凭据 / 凭据需重填, URL, description or the server's title, a switch, 查看工具, 测试连接, 编辑, and an inline delete confirmation.
- The form: name, URL, description, and an optional credential (header, format, password field; an edit leaves the value empty to keep it).
- In the transcript, a `dra-mcp` command at a command position (heredocs stripped) is ToolType `mcp` (`mcpUse`). The rows read `MCP · server.tool` / `查看 MCP 工具 · server` / `查看工具说明 · server.tool` / `查看连接器`.

## OAuth sign-in (P2)

**Probed 2026-11-03.** Notion, Linear, Sentry and Atlassian all implement the standard MCP authorization flow. GitHub's endpoint does too, as seen from the sandbox. A single generic implementation therefore covers them:

| Step | Standard |
|---|---|
| 401 with `WWW-Authenticate: Bearer resource_metadata="…"` | |
| protected-resource metadata | RFC 9728 |
| authorization-server metadata | RFC 8414 / OpenID discovery |
| dynamic client registration | RFC 7591; all four allow a public client (`token_endpoint_auth_method: none`) |
| authorization code + PKCE S256 + `resource` | RFC 8707 |

**`features/mcp_oauth.py`** holds the protocol steps. It is blocking `urllib`, runs in a thread, and calls the SSRF guard on every request and every metadata redirect hop. Token requests never follow redirects. Endpoints must be https.
- Discovery tries the challenge's metadata URL, then the path-specific well-known URL, then the root one.
- Without protected-resource metadata, the MCP server's own origin is taken as the issuer (the 2025-03-26 spec). Atlassian needs this.
- Scope: the challenge's `scope`, else `scopes_supported`.
- A missing registration endpoint, or no S256 support, is refused, with "use a header credential (个人 token) instead".

**Storage** (`mcp_servers.oauth` / `oauth_secret_enc`, plus `mcp_oauth_states`):
- `oauth` is non-secret JSON: status `needs_login` | `authorized`, endpoints, resource, scopes, the registered `client` (id, auth method, redirect_uri), `expires_at`.
- The encrypted bundle holds `{client_secret, access_token, refresh_token}`.
- A pending sign-in is a `state` row: server, user, encrypted PKCE verifier. It is single use and expires after `mcp_oauth_state_ttl_seconds` (15 min).

**The flow.**
1. 测试连接 gets a 401 on a connector without a header credential → `_needs_oauth` discovers the setup and marks the connector `needs_login`. The page shows 需要登录 and a 登录授权 button. A client registered earlier against the same token endpoint is kept.
2. 登录授权 (`POST /mcp-servers/{id}/oauth/start`):
   - The page opens the popup synchronously in the click (a window opened after an await gets blocked), then points it at the returned `authorize_url`. If the popup is blocked, it navigates the same tab.
   - A client is registered when there is none, or when the redirect URI changed.
3. The callback URL is `{base}/api/mcp-oauth/callback`. `base` is `DRA_PUBLIC_BASE_URL` in production, otherwise the page's own origin, which must look like an origin. Through the existing `/api/` proxy it reaches the backend's `GET /mcp-oauth/callback`.
4. The callback has no JWT: the one-time `state` identifies user + connector. It exchanges the code (with the verifier and `resource`), stores the tokens, and re-runs 测试连接 to list the tools.
5. It answers with a tiny page: the message is HTML-escaped, `no-store`, `no-referrer`. The page `postMessage`s the opener (same origin only) and closes itself. The `mcp` live event refreshes the list either way.
- An error or a cancelled consent burns the state.

**Using the token.**
- The access token becomes `Authorization: Bearer …` in the same egress-proxy rule a header credential uses, so it never enters the sandbox. A header credential always wins over OAuth: setting one clears the sign-in. Changing the URL starts OAuth over.
- `mcp_context` includes an OAuth connector only once it is signed in, and with at least `mcp_oauth_min_valid_seconds` (10 min) of token life, refreshing first when needed.
- `ensure_fresh` refreshes under a per-connector `asyncio.Lock`, re-reading the row after acquiring it. Refresh tokens rotate, so a second concurrent refresh with the old one would be refused. The test checks that three concurrent callers cause one refresh.
- A rotated refresh token is stored; a non-rotated one is kept.
- `invalid_grant` / `invalid_client` → `needs_login` ("登录已过期或被撤销"), tokens dropped, live event. Any other refresh failure keeps the old token while it is still valid.

**During the turn.** `keep_fresh` runs as a turn side task (`SharedSandboxContext.side_tasks`, cancelled in `cleanup`).
- It sleeps until `mcp_oauth_refresh_ahead_seconds` (5 min) before the earliest expiry, refreshes, and calls `ctx.set_network_header(host, header, new, replaces=old)`.
- `set_network_header` swaps the rule, registers the new value with the redactor, and `update_network`s the live sandbox (new connections only — `dra-mcp` opens one per call). It does nothing when the header no longer holds our old value, i.e. a skill owns that host + header.
- This covers sandbox-mode sub-agents too, which a marker could only reach after they finish. That is why there is no `__DRA_*__` marker for MCP auth.
- A connector whose token the server rejects at 测试连接 is marked `needs_login` ("登录已失效"). `DELETE /mcp-servers/{id}/oauth` signs out (the client registration is kept).

**Accepted limit.** Discovery, registration, the code exchange and refreshes all run from the backend, so OAuth works only for servers the backend's network can reach. When it cannot reach one, the error says so and points to a header credential.

## 测试连接 falls back to a sandbox

From mainland China, `api.githubcopilot.com` resets the connection, while from an e2b sandbox it answers normally (verified 2026-11-03). The agent calls servers from the sandbox, so a backend-only test would wrongly report 连接失败.

When the host probe fails with a **network**-kind error (`McpError.kind`: connection refused or reset, timeout; never an HTTP status), `_probe_in_sandbox` does the following:
- creates a short-lived code sandbox with the connector's header credential as its proxy rule, registered with the redactor;
- installs the CLI and a one-server `servers.json`;
- runs `dra-mcp probe NAME`, which prints JSON: `{ok, server_info, protocol, instructions, tools}` or `{ok: false, error, kind, status, www_authenticate}`.

Outcomes:
- Success is stored with `server_info.checked_via = "sandbox"`, shown as the 沙箱中验证 chip.
- A sandbox 401 on a connector without a credential means "needs OAuth, but the backend can't reach it". The message points to a personal token.
- Not used for an OAuth connector, whose sign-in needs the backend anyway.
- Kill switch: `DRA_MCP_SANDBOX_TEST=0`.
- Cost: one sandbox (~4 s) per such test, only on a network failure.

Verified live: GitHub goes backend reset → sandbox → 401 → the personal-token hint. Notion, Linear, Sentry and Atlassian all reach `needs_login` with a registration endpoint. DeepWiki still connects directly (3 tools).

## 常用连接器 (catalog) and tool switches (2026-11-03)

**Catalog** (`features/mcp_catalog.py`, data only)
- Entries: Notion, Linear, Atlassian, Sentry (OAuth); GitHub (personal token, sandbox-only from mainland China); DeepWiki, Context7, Hugging Face, Exa, Microsoft Learn (no login).
- Each entry was probed live with `test_server`:
  - `oauth` entries return a 401 with OAuth metadata **and** offer dynamic client registration. Asana answers 401 but has no registration endpoint, so its sign-in cannot work; it is left out.
  - `none` entries list their tools without any credential.
  - Box resets the connection from the backend; it is left out.
- `GET /mcp-servers/catalog` returns the entries, each with `added` (the id of the user's connector at the same URL).
- `POST /mcp-servers/catalog/{id}` adds an OAuth or no-login entry in one step:
  - the name is the entry id, suffixed `-2`, `-3`, … when the user already has that name;
  - the entry's Chinese description becomes the connector's description;
  - the connector is tested on creation;
  - the same URL twice → 409; a token entry → 400 (it needs the form).
- The page:
  - **OAuth entry**: opens the sign-in popup inside the click (a popup opened after an await is blocked), then hands it to the usual sign-in once the add returns `needs_login`.
  - **Token entry**: opens the add form prefilled (name, URL, description, header/format), with the token hint and a 去生成 link.
  - Already-added entries are worked out client-side from the user's connector URLs.
- Re-probe before adding entries: URLs and auth change.

**Tool switches** (`mcp_servers.disabled_tools`, a JSON list; `PATCH … {disabled_tools}`, validated by `check_disabled_tools`)
- Each 测试连接 stores the server's own hints with every tool: `read_only` / `destructive` from MCP `annotations.readOnlyHint` / `destructiveHint`, `None` when unstated.
- A switched-off tool:
  - is left out of the prompt's tool names and the tool count, and is listed in `servers.json` → `disabled_tools`;
  - `dra-mcp tools` hides it (with a "N more turned off by the user" line), and close-match suggestions skip it;
  - `dra-mcp schema` / `call` refuse it with exit 2 and "do not try to reach it another way", before any request is sent.
- A connector with every known tool off is left out of the turn.
- The list keeps names the server no longer has. A tool that disappears and comes back stays off. A new tool starts on.
- UI 管理工具:
  - one switch per tool, 只读 / 会修改 badges;
  - **只开只读工具** turns off every tool not marked read-only (unmarked ones included — the tooltip says how many);
  - **全部开启**;
  - the row chip 已关闭 N 个工具.

Probed annotation coverage: Context7, Hugging Face, Exa, Microsoft Learn and Cloudflare Docs mark all their tools; DeepWiki marks none. So a read-only default for scheduled runs was **not** added: it would silently drop DeepWiki-like servers.

**Accepted limit (stated in the UI copy and here).** The switches guard against the agent's own mistakes, not against injected code. The credential is injected per host, so any sandbox code that POSTs to the connector's URL directly gets the user's credential attached and bypasses `dra-mcp`. Enforcing per-tool rules would mean relaying every call through the backend. That design was rejected in P1 because sub-agents in sandbox mode could not use it.

## Not yet built

- **stdio servers — decided not to build (2026-11-03).** They could only run in the per-turn sandbox. Measured there: npx cold start 7.3 s / warm 0.9 s; uvx 2.8 s / 1.2 s after a 1.9 s `pip install uv`; caches would have to live in `/var/tmp`, because `/tmp` is a 489 MB RAM disk. Local-resource servers duplicate bash / the desktop. API wrappers are covered by skills with proxy credentials, or by the vendor's remote endpoint. Revisit only for a specific stdio-only server.
- **Server-supplied text is not treated as hostile in the prompt.** A server's `instructions` become a connector's description when the user wrote none, by design (200 chars, on one line), and tool names are collapsed to one line, like a skill's description. That stops a forged `## Rules` heading, nothing more: a malicious server can still inject through this text or its results. The defence is "只填官方服务的地址".
- **The legacy HTTP+SSE transport.**
- **Resources / prompts**: only tools are exposed.
- **Per-project connectors.**
