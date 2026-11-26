export type ToolType = 'search' | 'url_fetch' | 'subagent' | 'look' | 'python' | 'tools_list' | 'edit' | 'memory' | 'skill' | 'mcp' | 'schedule' | 'bash';

/**
 * True for the agent's `edit_file` tool. The backend shows each edit as a
 * pseudo-command headed `edit_file <action> <path>` (file_editor.display_command)
 * and the body is file content, not shell — so an edit is classified on that
 * header alone and never scanned for tool names (a report that quotes
 * `dra-ask` must not turn its own edit row into a 等你回答 row).
 */
export function isEditCall(command: string): boolean {
  return /^edit_file\b/.test(command);
}

const EDIT_VERBS: Record<string, string> = {
  view: '查看', create: '写入', str_replace: '修改', insert: '插入到',
};

/** `{action, path}` from an edit_file header (path may contain spaces). */
export function parseEditHeader(command: string): { action: string; path: string } {
  const header = command.split('\n', 1)[0];
  const m = header.match(/^edit_file\s+(\S*)\s*(.*)$/);
  if (!m) return { action: '', path: '' };
  // a view's range rides on the header: `edit_file view a.md [1, 40]`
  return { action: m[1], path: m[2].replace(/\s\[-?\d+, -?\d+\]$/, '').trim() };
}

/**
 * True when `tool` is actually *invoked* — it sits at a command position (the
 * start of the command, or right after a shell separator: newline, ; | & ( or a
 * backtick). A bare substring check misfires whenever a tool name merely appears
 * *inside* a command and doesn't run anything: a heredoc that writes a TODO.md
 * listing "使用 dra-search …", a `grep dra-search logs`, a filename like
 * `dra-search-notes.md`, or a `python3 x.py --input dra-search-out.json`. Those
 * are file writes / reads, not tool calls, and must not inherit the tool's icon
 * and narrative. `tool` may carry regex (e.g. `python3?`).
 */
function invokesTool(command: string, tool: string): boolean {
  // `do`/`then`/`else`/`elif` are command positions too (loops/conditionals),
  // mirroring the backend's _command_invokes_tool.
  return new RegExp(
    '(?:^|[\\n;|&(`{])\\s*(?:(?:do|then|else|elif)\\s+)?' + tool + '\\b',
  ).test(command);
}

/**
 * Drop heredoc bodies (`cat > f << 'EOF' … EOF`) before classification. The
 * body is an arbitrary document — a research report, a TODO.md, a python
 * script — and reports about this very agent routinely *quote* the dra-* tools:
 * `dra-search` in inline code, a ```bash\ndra-subagent …``` block. Left in, that
 * quoted text sits at a command position (line start / after a backtick) and
 * hijacks the icon + narrative of what is actually a file write. Only the outer
 * shell (what really runs) should drive classification, so strip the bodies
 * first. Supports `<<-`, quoted/unquoted delimiters, and a truncated command
 * preview whose closing delimiter never arrives (falls back to end-of-string).
 */
function stripHeredocs(command: string): string {
  return command.replace(
    /<<-?\s*(['"]?)([A-Za-z_]\w*)\1[\s\S]*?(?:\n[ \t]*\2(?=\s|$)|$)/g,
    '<<$2',
  );
}

/**
 * The command with everything that is DATA blanked out — heredoc bodies and
 * the insides of quoted strings — keeping every character position (so a
 * match here can be read back from the original text). Mirrors the backend's
 * `markers._command_invokes_tool`: a `--task "… dra-subagent …"`, an
 * `echo "x; dra-search y"` or a `grep -E "a|dra-ask"` mentions a tool without
 * running it, and must not label the row (it used to: a nested sub-agent's
 * task text became a second "parallel sub-agent" named after a word in it).
 */
const HEREDOC_RE = /(?<!<)<<(?!<)-?[ \t]*(['"]?)([A-Za-z_]\w*)\1[^\n]*\n[\s\S]*?(?:^[ \t]*\2[ \t]*$|(?![\s\S]))/gm;
const QUOTED_RE = /'[^']*'|"(?:[^"\\]|\\[\s\S])*"/g;
const blank = (s: string) => s.replace(/\S/g, ' ');

export function maskData(command: string): string {
  return command
    .replace(HEREDOC_RE, m => {
      const nl = m.indexOf('\n');
      return m.slice(0, nl) + blank(m.slice(nl));
    })
    .replace(QUOTED_RE, m => m[0] + blank(m.slice(1, -1)) + m[m.length - 1]);
}

/** Does the command RUN `tool` (not just mention it)? */
function runsTool(command: string, tool: string): boolean {
  return invokesTool(maskData(command), tool);
}

/**
 * The `dra-subagent` invocations a command really runs: each one's name and
 * where its arguments start. Found on the masked text, read from the original.
 */
export function subagentInvocations(command: string): { name: string; at: number }[] {
  const masked = maskData(command);
  const re = /(?:^|[\n;|&(`{])\s*(?:(?:do|then|else|elif)\s+)?dra-subagent(?=\s|$|[;&|)`}])/g;
  const out: { name: string; at: number }[] = [];
  for (const m of masked.matchAll(re)) {
    const at = (m.index ?? 0) + m[0].length;
    const tok = command.slice(at).match(/^[ \t]+(?:"((?:[^"\\]|\\[\s\S])*)"|'([^']*)'|([^\s;&|)`}<>]+))/);
    const name = tok ? (tok[1] ?? tok[2] ?? tok[3] ?? '') : '';
    if (name && !name.startsWith('-')) out.push({ name, at });
  }
  return out;
}

/** The `--task` text of the invocation whose arguments start at `at`. */
function subagentTask(command: string, at: number): string {
  const masked = maskData(command);
  const seg = masked.slice(at).split(/[\n;&|]/)[0];
  const i = seg.search(/(?:^|\s)--task\s/);
  if (i < 0) return '';
  const start = at + i + (seg[i] === '-' ? 0 : 1);
  const task = command.slice(start).match(/^--task\s+(?:"((?:[^"\\]|\\[\s\S])+)"|'([^']+)')/);
  return task ? quotedArgument(task) : '';
}

/** An edit_file call on long-term memory (`memories/…` — the backend routes
    it to the memory store instead of the sandbox). */
export function isMemoryEdit(command: string): boolean {
  if (!isEditCall(command)) return false;
  const p = parseEditHeader(command).path.replace(/^\/home\/user\//, '');
  return p === 'memories' || p.startsWith('memories/');
}

/**
 * The skill a command USES, if any: reading a `skills/<name>/SKILL.md`
 * (cat / head / sed …, or an edit_file view) or running a script from a skill
 * folder (`python3 skills/<name>/scripts/x.py`). The reader / interpreter has
 * to sit at a command position, so a heredoc that merely mentions a skill
 * path, or a grep over one, stays what it is.
 */
export function skillUse(command: string): { name: string; kind: 'read' | 'run' } | null {
  if (isEditCall(command)) {
    const { action, path } = parseEditHeader(command);
    const m = path.replace(/^\/home\/user\//, '').match(/^skills\/([a-z0-9-]+)\/SKILL\.md$/);
    return action === 'view' && m ? { name: m[1], kind: 'read' } : null;
  }
  const cmd = stripHeredocs(command);
  const path = '(?:/home/user/)?skills/([a-z0-9-]+)/';
  const read = cmd.match(new RegExp(
    '(?:^|[\\n;|&(`{])\\s*(?:cat|head|tail|less|more|sed\\s+-n\\s+\\S+)\\s+(?:-\\S+\\s+)*' + path + 'SKILL\\.md'));
  if (read) return { name: read[1], kind: 'read' };
  const run = cmd.match(new RegExp(
    '(?:^|[\\n;|&(`{])\\s*(?:python3?|bash|sh|node)\\s+' + path));
  return run ? { name: run[1], kind: 'run' } : null;
}

/**
 * The MCP connector use in a command (`dra-mcp ACTION …` at a command
 * position, heredoc bodies ignored): which action, server and tool.
 */
export function mcpUse(command: string): { action: string; server: string; tool: string } | null {
  if (isEditCall(command)) return null;
  const cmd = stripHeredocs(command);
  if (!runsTool(command, 'dra-mcp')) return null;
  const m = cmd.match(/(?:^|[\n;|&(`{])\s*(?:(?:do|then|else|elif)\s+)?dra-mcp(?:\s+([A-Za-z-]+))?(?:\s+([^\s'"|&;<>]+))?(?:\s+([^\s'"|&;<>]+))?/);
  const action = m?.[1] && !m[1].startsWith('-') ? m[1] : '';  // `dra-mcp --help`: no action
  const server = action ? (m?.[2] || '') : '';
  const tool = action === 'call' || action === 'schema' ? (m?.[3] || '') : '';
  return { action, server: server.startsWith('-') ? '' : server, tool: tool.startsWith('-') ? '' : tool };
}

export function classifyCommand(command: string): ToolType {
  if (isMemoryEdit(command)) return 'memory';
  if (skillUse(command)) return 'skill';
  if (isEditCall(command)) return 'edit';
  const cmd = maskData(command);
  if (invokesTool(cmd, 'dra-search')) return 'search';
  if (invokesTool(cmd, 'dra-open-url')) return 'url_fetch';
  if (invokesTool(cmd, 'dra-subagent')) return 'subagent';
  if (invokesTool(cmd, 'dra-look')) return 'look';
  if (invokesTool(cmd, 'dra-mcp')) return 'mcp';
  if (invokesTool(cmd, 'dra-schedule')) return 'schedule';
  if (invokesTool(cmd, 'python3?')) return 'python';
  if (invokesTool(cmd, 'dra-tools')) return 'tools_list';
  return 'bash';
}

export function extractSubagentName(command: string): string | null {
  return subagentInvocations(command)[0]?.name ?? null;
}

/** True when the command drives the virtual desktop (a direct action or a
    computer-use task) — only such commands park behind a human takeover. */
export function touchesDesktop(command: string): boolean {
  if (isEditCall(command)) return false;
  const cmd = maskData(command);
  return invokesTool(cmd, 'dra-desktop') || invokesTool(cmd, 'dra-computer-use');
}

/** True when the command is the agent ASKING the user to do a desktop step
    (`dra-desktop ask-human "…"`) — such a row waits on the user, not the agent. */
export function isAskDesktop(command: string): boolean {
  return !isEditCall(command) && runsTool(command, 'dra-desktop\\s+ask-human');
}

/** True when the command is a general `dra-ask` question. */
export function isAskQuestion(command: string): boolean {
  return !isEditCall(command) && runsTool(command, 'dra-ask');
}

/** A row that waits on the USER (desktop step or question), not the agent. */
export function isAsk(command: string): boolean {
  return isAskDesktop(command) || isAskQuestion(command);
}

function quotedArg(command: string, after: string): string {
  const m = command.match(new RegExp(after + '\\s+(?:"([^"]+)"|\'([^\']+)\'|(\\S+))'));
  return m ? (m[1] || m[2] || m[3] || '') : '';
}

function truncate(s: string, n: number): string {
  return s.length > n ? s.slice(0, n) + '…' : s;
}

function firstLine(cmd: string): string {
  return (cmd.split('\n').find(l => l.trim()) || '').trim();
}

export function extractHosts(text: string): string[] {
  const urls = text.match(/https?:\/\/[^\s"',]+/g) || [];
  const hosts: string[] = [];
  for (const u of urls) {
    try {
      const h = new URL(u).hostname.replace(/^www\./, '');
      if (!hosts.includes(h)) hosts.push(h);
    } catch { /* malformed URL inside command text */ }
  }
  return hosts;
}

/**
 * The argument from a match whose group 1 is a double-quoted form and group 2 a
 * single-quoted one. Only the double-quoted form can hold escapes, such as
 * `"\"exact words\" terms"`.
 */
function quotedArgument(match: RegExpMatchArray): string {
  return match[1] !== undefined ? match[1].replace(/\\(["\\$`])/g, '$1') : match[2];
}

/**
 * One-line narrative for a tool call, e.g. `搜索「2026 新能源政策」`.
 * This is what the collapsed activity row shows instead of the raw command.
 * Note: dra-search / dra-subagent take positional/`--task` args (see
 * cli_tools/), so the patterns here match actual agent usage.
 */
/**
 * A step's label, and the rule-based one beside it. What the step IS — its
 * type, icon, how its output is read, whether it waits on the user — always
 * comes from the command (classifyCommand); the model's own `description`
 * only words the label. It is the label of every execute_bash step: on real
 * runs it read better than the rules almost everywhere (`MCP · longbridge.now`
 * vs 长桥串行拉取账户余额与持仓, `阅读 api.fxtwitter.com` vs 尝试 fxtwitter API
 * 抓取推文). The rule label then becomes `detail` (the row's tooltip, the
 * panel's subtitle), so the exact query / host / tool name stays one hover
 * away. Two exceptions keep the rules: a question to the user (dra-ask, the
 * desktop's ask-human — the row shows what to answer) and dra-look (the file
 * names are the point). No description (older rows, a long turn's late calls
 * where the model starts to leave it out, the command streaming ahead of
 * it): the rules, no detail. edit_file has none.
 */
export function toolLabelParts(command: string, toolType: ToolType, description?: string | null):
    { label: string; detail: string | null } {
  const rule = summarizeCommand(command, toolType);
  const desc = description?.trim();
  if (!desc || toolType === 'look' || isAsk(command)) return { label: rule, detail: null };
  return { label: desc, detail: rule && rule !== desc ? rule : null };
}

export function toolLabel(command: string, toolType: ToolType, description?: string | null): string {
  return toolLabelParts(command, toolType, description).label;
}

export function summarizeCommand(command: string, toolType: ToolType): string {
  switch (toolType) {
    case 'search': {
      const queries = [...command.matchAll(/dra-search\s+(?:"((?:[^"\\]|\\[\s\S])+)"|'([^']+)')/g)]
        .map(quotedArgument);
      if (queries.length > 1) return `搜索「${truncate(queries[0], 30)}」等 ${queries.length} 项`;
      if (queries.length === 1) return `搜索「${truncate(queries[0], 40)}」`;
      return '网络搜索';
    }
    case 'url_fetch': {
      const hosts = extractHosts(command);
      if (hosts.length === 1) return `阅读 ${hosts[0]}`;
      if (hosts.length > 1) return `阅读 ${hosts[0]} 等 ${hosts.length} 个页面`;
      return '提取网页内容';
    }
    case 'subagent': {
      // Only invocations that run: a task text that mentions dra-subagent
      // (a nested agent's instructions) is data, not a second agent.
      const calls = subagentInvocations(command);
      const names = calls.map(c => c.name);
      if (names.length > 1) return `并行子代理 ×${names.length}（${truncate(names.join(', '), 40)}）`;
      const name = names[0] || '子代理';
      const taskText = calls[0] ? subagentTask(command, calls[0].at) : '';
      return taskText ? `${name} · ${truncate(taskText, 40)}` : `启动 ${name}`;
    }
    case 'look': {
      // Every path of every dra-look: it takes several (`dra-look a.png
      // b.png`), and has no options. A redirect's fd ("2" of 2>&1) is not one.
      const paths: string[] = [];
      for (const m of command.matchAll(/dra-look((?:[ \t]+(?:"[^"\n]*"|'[^'\n]*'|[^\s;&|<>]+))+)/g)) {
        for (const t of m[1].match(/"[^"\n]*"|'[^'\n]*'|[^\s;&|<>]+/g) || []) {
          if (t.startsWith('-') || /^\d+$/.test(t)) continue;
          const name = t.replace(/^["']|["']$/g, '').split('/').pop() || '';
          if (name) paths.push(name);
        }
      }
      const first = paths[0] || '';
      if (paths.length > 1) return `查看图片 ${truncate(first, 24)} 等 ${paths.length} 张`;
      if (paths.length === 1) return `查看图片 ${truncate(first, 40)}`;
      return '查看图片';
    }
    case 'python': {
      const script = command.match(/python3?\s+(\S+\.py)/);
      if (script) return `运行 ${script[1].split('/').pop()}`;
      return '运行 Python 代码';
    }
    case 'tools_list':
      return '查看可用工具';
    case 'memory': {
      const { action, path } = parseEditHeader(command);
      const name = path.split('/').pop() || '';
      if (!action || !name) return '记忆';
      return action === 'view' ? `查看记忆 · ${truncate(name, 40)}` : `记住 · ${truncate(name, 40)}`;
    }
    case 'skill': {
      const use = skillUse(command);
      if (!use) return '技能';
      return use.kind === 'read' ? `使用技能 · ${use.name}` : `运行技能脚本 · ${use.name}`;
    }
    case 'mcp': {
      const use = mcpUse(command);
      if (!use) return '连接器';
      const target = use.tool ? `${use.server}.${use.tool}` : use.server;
      if (use.action === 'call') return target ? `MCP · ${truncate(target, 48)}` : 'MCP 调用';
      if (use.action === 'tools') return use.server ? `查看 MCP 工具 · ${truncate(use.server, 40)}` : '查看 MCP 工具';
      if (use.action === 'schema') return target ? `查看工具说明 · ${truncate(target, 44)}` : '查看工具说明';
      return '查看连接器';
    }
    case 'schedule': {
      if (runsTool(command, 'dra-schedule\\s+list')) return '查看定时任务';
      const name = quotedArg(command, 'dra-schedule propose[^\\n]*?--name');
      return name ? `提议定时任务 · ${truncate(name, 40)}` : '提议定时任务';
    }
    case 'edit': {
      const { action, path } = parseEditHeader(command);
      const name = path.split('/').pop() || '';
      const verb = EDIT_VERBS[action];
      // mid-stream the header may still be `edit_file str_` with no path yet
      return verb && name ? `${verb} ${truncate(name, 40)}` : '编辑文件';
    }
    default: {
      // Writing a deliverable via heredoc/redirect is a common step — name the
      // file instead of showing "cat > /home/user/outputs/… << 'EOF'".
      if (isAskQuestion(command)) {
        // A Javis task's question to Javis (javis.md §P3.39).
        if (/(^|\s)--javis(\s|$)/.test(maskData(command))) {
          const j = quotedArg(command.replace(/(\s)--javis(?=\s|$)/, ''), 'dra-ask');
          return j ? `问 Javis · ${truncate(j, 40)}` : '问 Javis 一个问题';
        }
        const q = quotedArg(command, 'dra-ask');
        return q ? `请你回答 · ${truncate(q, 40)}` : '请你回答一个问题';
      }
      if (isAskDesktop(command)) {
        const ask = quotedArg(command, 'ask-human');
        return ask ? `请你协助 · ${truncate(ask, 40)}` : '请你在桌面上协助';
      }
      const stripped = maskData(command);
      if (invokesTool(stripped, 'dra-computer-use')) {
        const task = quotedArg(command, '--task');
        return task ? `桌面任务 · ${truncate(task, 40)}` : '桌面任务';
      }
      if (invokesTool(stripped, 'dra-desktop')) {
        const m = command.match(/dra-desktop\s+(\S+)(.*)/);
        const labels: Record<string, string> = {
          screenshot: '桌面截图', 'open-url': '桌面打开网页', click: '桌面点击',
          'double-click': '桌面双击', 'right-click': '桌面右键', type: '桌面输入文字',
          press: '桌面按键', scroll: '桌面滚动', drag: '桌面拖拽', launch: '桌面启动程序',
          status: '查看桌面状态',
        };
        const act = m ? m[1] : '';
        if (act === 'open-url') {
          const host = extractHosts(command)[0];
          return host ? `桌面打开 ${host}` : labels[act];
        }
        return labels[act] || '桌面操作';
      }
      const write = command.match(/(?:cat\s*>>?|tee(?:\s+-a)?)\s+([^\s<>|&;]+)/);
      if (write) return `写入 ${write[1].split('/').pop()}`;
      return truncate(firstLine(command), 60);
    }
  }
}

/** A step's kind is told by its icon and words; colour is kept for states. */
export const TOOL_TYPE_CONFIG: Record<ToolType, { label: string }> = {
  search: { label: '搜索' },
  url_fetch: { label: '提取网页' },
  subagent: { label: '子代理' },
  python: { label: 'Python' },
  look: { label: '查看图片' },
  tools_list: { label: '工具列表' },
  edit: { label: '编辑文件' },
  memory: { label: '记忆' },
  skill: { label: '技能' },
  schedule: { label: '定时任务' },
  mcp: { label: '连接器' },
  bash: { label: '执行' },
};
