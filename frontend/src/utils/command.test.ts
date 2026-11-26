import { describe, expect, it } from 'vitest';
import {
  classifyCommand, extractHosts, extractSubagentName, isAsk, isAskDesktop, isAskQuestion, maskData, mcpUse,
  parseEditHeader, skillUse, subagentInvocations, summarizeCommand, toolLabel, toolLabelParts, touchesDesktop,
} from './command';

describe('a call to a name that is not a tool', () => {
  // The backend shows it as `[未调用] <name> <json args>` (markers.unknown_call_display).
  it('is a failed plain row, never the tool it names', () => {
    const cmd = '[未调用] dra-ask {"question": "要哪个版本？"}';
    expect(classifyCommand(cmd)).toBe('bash');
    expect(isAsk(cmd)).toBe(false);
    expect(classifyCommand('[未调用] dra-look {"path": "/home/user/a.jpg"}')).toBe('bash');
    expect(touchesDesktop('[未调用] dra-desktop {"action": "click"}')).toBe(false);
    expect(summarizeCommand('[未调用] dra-look {"path": "/home/user/a.jpg"}', 'bash'))
      .toBe('[未调用] dra-look {"path": "/home/user/a.jpg"}');
  });
});

describe('toolLabel / toolLabelParts', () => {
  const parts = (cmd: string, desc?: string | null) => toolLabelParts(cmd, classifyCommand(cmd), desc);
  const label = (cmd: string, desc?: string | null) => toolLabel(cmd, classifyCommand(cmd), desc);

  it('the description is the label of every bash step; the rule label becomes the detail', () => {
    expect(parts('cd /home/user && grep -rn foo src | head', '查找 foo 的用法'))
      .toEqual({ label: '查找 foo 的用法', detail: 'cd /home/user && grep -rn foo src | head' });
    expect(parts("python3 - <<'EOF'\nprint(1)\nEOF", '核对计算结果')).toEqual({ label: '核对计算结果', detail: '运行 Python 代码' });
    expect(parts('dra-search "NVIDIA earnings preview"', '搜索 NVDA 财报前瞻'))
      .toEqual({ label: '搜索 NVDA 财报前瞻', detail: '搜索「NVIDIA earnings preview」' });
    expect(parts('dra-open-url https://api.fxtwitter.com/x', '抓取推文'))
      .toEqual({ label: '抓取推文', detail: '阅读 api.fxtwitter.com' });
    expect(parts('dra-mcp call longbridge now', '拉取账户余额')).toEqual({ label: '拉取账户余额', detail: 'MCP · longbridge.now' });
    expect(parts('dra-subagent alice --task "look up X"', '派子代理查 X').label).toBe('派子代理查 X');
    expect(parts('cat skills/longbridge-securities/SKILL.md', '查看长桥技能').label).toBe('查看长桥技能');
    expect(parts('dra-desktop open-url "file:///home/user/a.html"', '桌面打开成品').label).toBe('桌面打开成品');
    expect(parts('dra-computer-use --task "订票"', '订机票').label).toBe('订机票');
    expect(label('ls', '  列出目录  ')).toBe('列出目录');
  });

  it('no detail when the rules would say the same or nothing yet', () => {
    expect(parts('', '列出目录')).toEqual({ label: '列出目录', detail: null });     // command still streaming
    expect(parts('ls', 'ls')).toEqual({ label: 'ls', detail: null });
  });

  it('a question to the user and dra-look keep the rules', () => {
    expect(parts('dra-ask "要哪个版本？"', '问用户')).toEqual({ label: '请你回答 · 要哪个版本？', detail: null });
    expect(label('dra-desktop ask-human "请登录"', '请用户登录')).toBe('请你协助 · 请登录');
    expect(label('dra-look outputs/chart.png', '看图')).toBe('查看图片 chart.png');
    expect(label('cd figs && dra-look tweet_photo.jpg article_cover.jpg', '看两张图')).toBe('查看图片 tweet_photo.jpg 等 2 张');
    expect(label('dra-look "my dir/a.png" b.png 2>&1 | tail -3')).toBe('查看图片 a.png 等 2 张');
    expect(label('dra-look a.png; dra-look b.png')).toBe('查看图片 a.png 等 2 张');
  });

  it('falls back to the rules without one', () => {
    expect(parts('ls -la outputs')).toEqual({ label: 'ls -la outputs', detail: null });
    expect(label('ls -la outputs', '   ')).toBe('ls -la outputs');
    expect(label('python3 run.py', undefined)).toBe('运行 run.py');
    expect(label('dra-search "x y"', null)).toBe('搜索「x y」');
  });

  it('a description never changes what the step is', () => {
    expect(classifyCommand('echo hi')).toBe('bash');
    expect(isAsk('echo hi')).toBe(false);
    expect(label('echo hi', 'dra-ask 请确认')).toBe('dra-ask 请确认');   // only text
  });
});

describe('classifyCommand', () => {
  it('recognizes each tool at a command position', () => {
    expect(classifyCommand('dra-search "llm agents"')).toBe('search');
    expect(classifyCommand('dra-open-url https://example.com')).toBe('url_fetch');
    expect(classifyCommand('dra-subagent alice --task "x"')).toBe('subagent');
    expect(classifyCommand('dra-look outputs/chart.png')).toBe('look');
    expect(classifyCommand('python3 plot.py')).toBe('python');
    expect(classifyCommand('python plot.py')).toBe('python');
    expect(classifyCommand('dra-tools')).toBe('tools_list');
    expect(classifyCommand('ls -la')).toBe('bash');
  });

  it('matches after shell separators and loop/conditional keywords', () => {
    expect(classifyCommand('cd research && dra-look chart.png')).toBe('look');
    expect(classifyCommand('mkdir -p x; dra-search "q"')).toBe('search');
    expect(classifyCommand('echo hi | dra-search "q"')).toBe('search');
    expect(classifyCommand('for f in *.png; do dra-look "$f"; done')).toBe('look');
    expect(classifyCommand('if true; then dra-search "q"; fi')).toBe('search');
    expect(classifyCommand('ls\ndra-search "q"')).toBe('search');
  });

  it('does not match a tool name that is only mentioned', () => {
    // Bare-substring matching mislabeled all of these as 网络搜索.
    expect(classifyCommand('grep dra-search logs/run.log')).toBe('bash');
    expect(classifyCommand('cat dra-search-notes.md')).toBe('bash');
    expect(classifyCommand('python3 x.py --input dra-search-out.json')).toBe('python');
  });

  it('ignores tool names inside heredoc bodies', () => {
    const cmd = [
      "cat > TODO.md << 'EOF'",
      '- [ ] 使用 dra-search 检索资料',
      'dra-subagent bob --task "y"',
      'EOF',
    ].join('\n');
    expect(classifyCommand(cmd)).toBe('bash');
  });

  it('handles <<- and unquoted delimiters, and a truncated heredoc', () => {
    expect(classifyCommand('cat <<-END > a.md\n\tdra-search "q"\n\tEND')).toBe('bash');
    expect(classifyCommand('cat > r.md << EOF\n```bash\ndra-search "q"\n```')).toBe('bash');
  });

  it('still classifies the command that follows a heredoc', () => {
    const cmd = "cat > q.txt << 'EOF'\nhello\nEOF\ndra-search \"q\"";
    expect(classifyCommand(cmd)).toBe('search');
  });
});

describe('desktop / ask detection', () => {
  it('detects desktop commands', () => {
    expect(touchesDesktop('dra-desktop screenshot')).toBe(true);
    expect(touchesDesktop('cd x && dra-computer-use --task "t"')).toBe(true);
    expect(touchesDesktop('grep dra-desktop log')).toBe(false);
  });

  it('separates the two kinds of ask', () => {
    expect(isAskDesktop('dra-desktop ask-human "log in"')).toBe(true);
    expect(isAskQuestion('dra-desktop ask-human "log in"')).toBe(false);
    expect(isAskQuestion('dra-ask "which one?" --options "A|B"')).toBe(true);
    expect(isAsk('dra-ask "q"')).toBe(true);
    expect(isAsk('echo dra-ask')).toBe(false);
  });
});

describe('summarizeCommand', () => {
  it('names a search query, or counts several', () => {
    expect(summarizeCommand('dra-search "新能源政策"', 'search')).toBe('搜索「新能源政策」');
    expect(summarizeCommand('dra-search "a" & dra-search \'b\' & wait', 'search')).toBe('搜索「a」等 2 项');
    // Quoted phrases inside the query, in both ways a shell can write them.
    expect(summarizeCommand('dra-search "\\"exact words\\" terms" --exact-match', 'search')).toBe('搜索「"exact words" terms」');
    expect(summarizeCommand('dra-search \'"exact words" terms\' --exact-match', 'search')).toBe('搜索「"exact words" terms」');
    expect(summarizeCommand('dra-search "\\"a\\" b" & dra-search "c" & wait', 'search')).toBe('搜索「"a" b」等 2 项');
    expect(summarizeCommand('dra-search', 'search')).toBe('网络搜索');
  });

  it('names fetched hosts without www.', () => {
    expect(summarizeCommand('dra-open-url https://www.example.com/a', 'url_fetch')).toBe('阅读 example.com');
    expect(summarizeCommand('dra-open-url https://a.com https://b.org', 'url_fetch')).toBe('阅读 a.com 等 2 个页面');
  });

  it('describes sub-agents by name and task', () => {
    expect(summarizeCommand('dra-subagent alice --task "调研 X"', 'subagent')).toBe('alice · 调研 X');
    expect(summarizeCommand('dra-subagent alice --task "读 \\"a.json\\" 再汇总"', 'subagent')).toBe('alice · 读 "a.json" 再汇总');
    expect(summarizeCommand('dra-subagent alice --task \'读 "a.json" 再汇总\'', 'subagent')).toBe('alice · 读 "a.json" 再汇总');
    expect(summarizeCommand('dra-subagent alice & dra-subagent bob & wait', 'subagent'))
      .toBe('并行子代理 ×2（alice, bob）');
  });

  it('names looked-at images by basename, quoted or not', () => {
    expect(summarizeCommand('dra-look outputs/chart.png', 'look')).toBe('查看图片 chart.png');
    expect(summarizeCommand('dra-look "my chart.png" b.png', 'look')).toBe('查看图片 my chart.png 等 2 张');
  });

  it('names a written file instead of the raw heredoc', () => {
    expect(summarizeCommand("cat > /home/user/outputs/report.md << 'EOF'\n# R\nEOF", 'bash')).toBe('写入 report.md');
  });

  it('labels questions and desktop actions', () => {
    expect(summarizeCommand('dra-ask "选哪个？"', 'bash')).toBe('请你回答 · 选哪个？');
    expect(summarizeCommand('dra-ask --javis "选哪个？" --options "A|B"', 'bash')).toBe('问 Javis · 选哪个？');
    expect(summarizeCommand('dra-ask "选哪个？" --javis', 'bash')).toBe('问 Javis · 选哪个？');
    expect(summarizeCommand('dra-ask "要用 --javis 吗？"', 'bash')).toBe('请你回答 · 要用 --javis 吗？');
    expect(summarizeCommand('dra-desktop ask-human "请登录"', 'bash')).toBe('请你协助 · 请登录');
    expect(summarizeCommand('dra-desktop screenshot', 'bash')).toBe('桌面截图');
    expect(summarizeCommand('dra-desktop open-url https://x.com', 'bash')).toBe('桌面打开 x.com');
    expect(summarizeCommand('dra-computer-use --task "订票"', 'bash')).toBe('桌面任务 · 订票');
  });

  it('truncates long first lines', () => {
    const long = 'echo ' + 'x'.repeat(100);
    const out = summarizeCommand(long, 'bash');
    expect(out.length).toBe(61);
    expect(out.endsWith('…')).toBe(true);
  });
});

describe('extractHosts', () => {
  it('dedupes and skips malformed URLs', () => {
    expect(extractHosts('https://a.com/x https://www.a.com/y http://[bad')).toEqual(['a.com']);
  });
});

// The header format comes from the backend's file_editor.display_command.
describe('edit_file calls', () => {
  const replace = 'edit_file str_replace outputs/研究 报告.md\n─── 原文 ───\nold\n─── 替换为 ───\nnew';

  it('classifies on the header and names the file', () => {
    expect(classifyCommand(replace)).toBe('edit');
    expect(summarizeCommand(replace, 'edit')).toBe('修改 研究 报告.md');
    expect(summarizeCommand('edit_file create outputs/r.md\n# Title', 'edit')).toBe('写入 r.md');
    expect(summarizeCommand('edit_file insert TODO.md\n─── 插入到第 3 行之后 ───\n- [ ] x', 'edit'))
      .toBe('插入到 TODO.md');
  });

  it('drops a view range from the path', () => {
    expect(parseEditHeader('edit_file view research/notes.md [10, -1]'))
      .toEqual({ action: 'view', path: 'research/notes.md' });
    expect(summarizeCommand('edit_file view research/notes.md [10, -1]', 'edit')).toBe('查看 notes.md');
  });

  it('has a neutral label while the header is still streaming', () => {
    expect(classifyCommand('edit_file str_')).toBe('edit');
    expect(summarizeCommand('edit_file str_', 'edit')).toBe('编辑文件');
  });

  it('never reads tool names out of the file content', () => {
    const body = 'edit_file create outputs/guide.md\ndra-search "q"\ndra-ask "ok?"\ndra-desktop click 1 2';
    expect(classifyCommand(body)).toBe('edit');
    expect(isAsk(body)).toBe(false);
    expect(touchesDesktop(body)).toBe(false);
  });

  it('only matches the header at the very start', () => {
    expect(classifyCommand('echo edit_file view x')).toBe('bash');
  });
});

describe('memory edits', () => {
  it('are their own type, labelled 记住 / 查看记忆', () => {
    const write = 'edit_file str_replace memories/user/profile.md\n─── 原文 ───\na\n─── 替换为 ───\nb';
    expect(classifyCommand(write)).toBe('memory');
    expect(summarizeCommand(write, 'memory')).toBe('记住 · profile.md');
    expect(summarizeCommand('edit_file create /home/user/memories/project/ev.md\n# EV', 'memory')).toBe('记住 · ev.md');
    expect(classifyCommand('edit_file view memories/user/profile.md')).toBe('memory');
    expect(summarizeCommand('edit_file view memories/user/profile.md', 'memory')).toBe('查看记忆 · profile.md');
  });

  it('only for paths under memories/', () => {
    expect(classifyCommand('edit_file create outputs/memories.md\n#')).toBe('edit');
    expect(classifyCommand('edit_file create research/memories/x.md\n#')).toBe('edit');
    expect(classifyCommand('cat memories/user/profile.md')).toBe('bash');
  });
});

describe('skill use', () => {
  it('labels reading a SKILL.md and running a skill script', () => {
    const read = 'cat skills/research-report/SKILL.md';
    expect(classifyCommand(read)).toBe('skill');
    expect(summarizeCommand(read, 'skill')).toBe('使用技能 · research-report');
    expect(skillUse('cd /home/user && cat /home/user/skills/data-charts/SKILL.md')).toEqual({ name: 'data-charts', kind: 'read' });
    expect(skillUse("sed -n '1,80p' skills/a-b/SKILL.md")).toEqual({ name: 'a-b', kind: 'read' });
    expect(skillUse('edit_file view skills/a/SKILL.md')).toEqual({ name: 'a', kind: 'read' });
    const run = 'python3 skills/research-report/scripts/build_report.py research/report.md outputs/r.html';
    expect(classifyCommand(run)).toBe('skill');
    expect(summarizeCommand(run, 'skill')).toBe('运行技能脚本 · research-report');
  });

  it('ignores mentions that are not a use', () => {
    expect(skillUse('grep -r name skills/a/SKILL.md')).toBeNull();
    expect(skillUse("cat > notes.md << 'EOF'\ncat skills/a/SKILL.md\nEOF")).toBeNull();
    expect(skillUse('cat outputs/SKILL.md')).toBeNull();
    expect(skillUse('edit_file create skills/a/SKILL.md\n---')).toBeNull();
    expect(classifyCommand('python3 plot.py')).toBe('python');
  });
});

describe('MCP connector use', () => {
  it('classifies dra-schedule at a command position only, labelled with the task name', () => {
    const cmd = 'dra-schedule propose --name "AI 早报" --prompt-file task.md --weekly weekdays@09:00';
    expect(classifyCommand(cmd)).toBe('schedule');
    expect(toolLabel(cmd, 'schedule')).toBe('提议定时任务 · AI 早报');
    expect(toolLabel('dra-schedule --help', 'schedule')).toBe('提议定时任务');
    expect(toolLabel('dra-schedule list', 'schedule')).toBe('查看定时任务');
    expect(toolLabel('cd /home/user && dra-schedule list', 'schedule')).toBe('查看定时任务');
    expect(classifyCommand('grep dra-schedule notes.md')).toBe('bash');
    expect(classifyCommand("cat > n.md << 'EOF'\ndra-schedule propose --name x\nEOF")).toBe('bash');
  });

  it('classifies dra-mcp at a command position only', () => {
    expect(classifyCommand(`dra-mcp call github search_issues '{"q": "x"}'`)).toBe('mcp');
    expect(classifyCommand('cd /home/user && dra-mcp tools github > temp/t.txt')).toBe('mcp');
    expect(classifyCommand('grep dra-mcp notes.md')).toBe('bash');
    expect(classifyCommand("cat > n.md << 'EOF'\ndra-mcp call a b\nEOF")).toBe('bash');
  });

  it('names the action, server and tool', () => {
    expect(mcpUse(`dra-mcp call github search_issues '{"q": "x"}'`))
      .toEqual({ action: 'call', server: 'github', tool: 'search_issues' });
    expect(mcpUse('dra-mcp schema notion query_db')).toEqual({ action: 'schema', server: 'notion', tool: 'query_db' });
    expect(mcpUse('dra-mcp tools wiki --refresh')).toEqual({ action: 'tools', server: 'wiki', tool: '' });
    expect(mcpUse('dra-mcp servers')).toEqual({ action: 'servers', server: '', tool: '' });
    expect(mcpUse('dra-mcp --help')).toEqual({ action: '', server: '', tool: '' });
    expect(mcpUse('ls')).toBeNull();
  });

  it('summarizes each action', () => {
    const s = (c: string) => summarizeCommand(c, classifyCommand(c));
    expect(s(`dra-mcp call github search_issues '{}'`)).toBe('MCP · github.search_issues');
    expect(s('dra-mcp tools github')).toBe('查看 MCP 工具 · github');
    expect(s('dra-mcp schema github get_file')).toBe('查看工具说明 · github.get_file');
    expect(s('dra-mcp servers')).toBe('查看连接器');
  });
});

describe('a tool named inside data does not run (mirrors markers._command_invokes_tool)', () => {
  // The real command from a nesting test: L3's task text tells it to run
  // dra-subagent — that is ITS instruction, not a second agent of this call.
  const nested = 'dra-subagent L4 --task "启动下一层子代理并汇报它的结果。做法是执行 dra-subagent 加上下一个名字加上 --task 加上用双引号括起来的这整段话。"';

  it('a task text that mentions dra-subagent is not another agent', () => {
    expect(subagentInvocations(nested).map(c => c.name)).toEqual(['L4']);
    expect(summarizeCommand(nested, 'subagent')).toBe('L4 · 启动下一层子代理并汇报它的结果。做法是执行 dra-subagent 加上下一个…');
    expect(extractSubagentName(nested)).toBe('L4');
  });

  it('parallel agents still count, each with its own name', () => {
    const cmd = 'dra-subagent a --task "use dra-subagent x" > /tmp/a.txt &\n'
      + "dra-subagent b --task 'then dra-subagent y; dra-search z' &\nwait";
    expect(subagentInvocations(cmd).map(c => c.name)).toEqual(['a', 'b']);
    expect(summarizeCommand(cmd, 'subagent')).toBe('并行子代理 ×2（a, b）');
  });

  it('the task belongs to its own invocation, not a later one', () => {
    expect(summarizeCommand('dra-subagent a --output json; echo "--task nope"', 'subagent')).toBe('启动 a');
    expect(summarizeCommand('dra-subagent a --context "c; d" --task "real" > f', 'subagent')).toBe('a · real');
  });

  it('classification ignores tool names inside quotes and heredoc bodies', () => {
    expect(classifyCommand('echo "x; dra-search y"')).toBe('bash');
    expect(classifyCommand('grep -E "a|dra-subagent" log.txt')).toBe('bash');
    expect(classifyCommand("cat > n.md << 'EOF'\ndra-subagent x --task t\nEOF")).toBe('bash');
    expect(classifyCommand("cat > n.md << 'EOF'\nnotes\nEOF\ndra-search 'q'")).toBe('search');
    expect(isAsk('echo "then dra-ask \\"q\\""')).toBe(false);
    expect(touchesDesktop("grep 'dra-desktop click' x")).toBe(false);
  });

  it('masking keeps every position', () => {
    const cmd = "a \"b c\" 'd' << EOF | tee x\nbody dra-x\nEOF\nz";
    const m = maskData(cmd);
    expect(m).toHaveLength(cmd.length);
    // quote insides and the heredoc body (+ its terminator) blanked; the
    // opener line (`| tee x` runs) and what follows the heredoc kept
    expect(m).toBe(`a "   " ' ' << EOF | tee x\n${' '.repeat(10)}\n   \nz`);
  });
});
