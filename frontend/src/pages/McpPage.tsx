/**
 * 连接器 — the user's MCP connectors (remote MCP servers). The agent lists and
 * calls their tools with `dra-mcp`; a connector's credential is added by the
 * sandbox's network proxy, so the agent never sees it. Each save runs a
 * 测试连接 (initialize + tools/list) and shows the tools it found.
 */
import { useEffect, useState } from 'react';
import { useMcpStore, type McpCatalogEntry, type McpServer, type McpServerInput } from '../store/mcpStore';
import { card, sectionTitle } from '../components/projects/ProjectSections';
import PageHeader, { Page } from '../components/shell/PageHeader';
import { SkillSwitch, skillGhostBtn, skillInput, skillPrimaryBtn } from './SkillsPage';
import { PlusIcon } from '../components/icons';

const errText = (err: unknown, fallback: string) => (err instanceof Error ? err.message : fallback);

function StatusChip({ server }: { server: McpServer }) {
  const testing = useMcpStore(s => !!s.testing[server.id]);
  const base = 'text-xs flex-shrink-0 num';
  if (testing) return <span className={`${base} text-ink3`}>测试中…</span>;
  if (server.oauth?.status === 'needs_login') {
    return <span className={`${base} font-medium text-warn`}>需要登录</span>;
  }
  if (server.check_error) {
    return <span className={`${base} font-medium text-bad`}>连接失败</span>;
  }
  if (!server.checked_at) return <span className={`${base} text-ink3`}>未测试</span>;
  return <span className={`${base} text-ok`}>已连接</span>;
}

/**
 * Sign in to an OAuth connector: the popup is opened synchronously in the
 * click (a window opened after an await is blocked), then pointed at the
 * provider. The callback page tells us (postMessage) and closes; the `mcp`
 * live event refreshes the row either way. Popup blocked → same tab.
 */
async function signIn(server: McpServer, opened?: Window | null): Promise<void> {
  const popup = opened !== undefined ? opened : window.open('', 'dra-mcp-oauth', 'width=560,height=720');
  try {
    const url = await useMcpStore.getState().oauthStart(server.id);
    if (popup && !popup.closed) popup.location.href = url;
    else window.location.href = url;
  } catch (err) {
    popup?.close();
    throw err;
  }
}

interface FormState {
  name: string;
  url: string;
  description: string;
  useAuth: boolean;
  header: string;
  format: string;
  value: string;
}

function initialForm(server?: McpServer, preset?: McpCatalogEntry): FormState {
  return {
    name: server?.name ?? preset?.id ?? '',
    url: server?.url ?? preset?.url ?? '',
    description: server?.description ?? preset?.description ?? '',
    useAuth: !!server?.auth || !!preset?.token,
    header: server?.auth?.header ?? preset?.token?.header ?? 'Authorization',
    format: server?.auth?.format ?? preset?.token?.format ?? 'Bearer {value}',
    value: '',
  };
}

function ServerForm({ server, preset, onDone }: { server?: McpServer; preset?: McpCatalogEntry; onDone: () => void }) {
  const { create, update } = useMcpStore.getState();
  const [f, setF] = useState<FormState>(() => initialForm(server, preset));
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const set = (patch: Partial<FormState>) => setF(prev => ({ ...prev, ...patch }));
  const hasStored = !!server?.auth;

  const submit = async (e: React.FormEvent) => {
    e.preventDefault();
    setBusy(true);
    setError(null);
    const auth = f.useAuth
      ? { header: f.header.trim() || undefined, format: f.format.trim() || undefined,
          ...(f.value.trim() ? { value: f.value.trim() } : {}) }
      : null;
    const input: McpServerInput = { name: f.name.trim(), url: f.url.trim(), description: f.description.trim() };
    try {
      if (server) {
        await update(server.id, {
          ...input,
          ...(auth ? { auth } : {}),
          ...(!f.useAuth && hasStored ? { clear_auth: true } : {}),
        });
      } else {
        await create({ ...input, ...(auth ? { auth } : {}) });
      }
      onDone();
    } catch (err) {
      setError(errText(err, '保存失败'));
    } finally {
      setBusy(false);
    }
  };

  const label = 'block text-xs font-medium text-ink2 mb-1';
  return (
    <form onSubmit={submit} className="space-y-3 p-3 rounded-xl bg-page border border-line">
      <div className="grid gap-3 sm:grid-cols-[180px_1fr]">
        <div>
          <label className={label} htmlFor="mcp-name">名称</label>
          <input id="mcp-name" className={`${skillInput} font-mono`} value={f.name} placeholder="github"
                 onChange={e => set({ name: e.target.value })} required autoFocus={!server} />
        </div>
        <div>
          <label className={label} htmlFor="mcp-url">服务地址（Streamable HTTP）</label>
          <input id="mcp-url" className={`${skillInput} font-mono`} value={f.url}
                 placeholder="https://mcp.example.com/mcp" onChange={e => set({ url: e.target.value })} required />
        </div>
      </div>
      <div>
        <label className={label} htmlFor="mcp-desc">描述（可选）</label>
        <input id="mcp-desc" className={skillInput} value={f.description}
               placeholder="它能做什么 —— Javis 靠这句话判断什么时候用它；留空则用服务自己的说明"
               onChange={e => set({ description: e.target.value })} />
      </div>
      <div className="space-y-2">
        <label className="flex items-center gap-2 text-sm text-ink">
          <input type="checkbox" checked={f.useAuth} onChange={e => set({ useAuth: e.target.checked })} />
          需要凭据（API key / token）
        </label>
        {f.useAuth && (
          <div className="space-y-2 pl-6">
            <div className="grid gap-x-10 sm:grid-cols-2">
              <div>
                <label className={label} htmlFor="mcp-header">请求头</label>
                <input id="mcp-header" className={`${skillInput} font-mono`} value={f.header}
                       onChange={e => {
                         const header = e.target.value;
                         // keep the format's default in step with the header
                         const format = f.format === 'Bearer {value}' || f.format === '{value}'
                           ? (header.trim().toLowerCase() === 'authorization' ? 'Bearer {value}' : '{value}')
                           : f.format;
                         set({ header, format });
                       }} />
              </div>
              <div>
                <label className={label} htmlFor="mcp-format">取值格式</label>
                <input id="mcp-format" className={`${skillInput} font-mono`} value={f.format}
                       onChange={e => set({ format: e.target.value })} />
              </div>
            </div>
            {preset?.token && (
              <p className="text-xs text-ink2">
                {preset.token.hint} · <a href={preset.token.help_url} target="_blank" rel="noreferrer noopener"
                                         className="text-accent hover:underline">去生成</a>
              </p>
            )}
            <div>
              <label className={label} htmlFor="mcp-value">凭据</label>
              <input id="mcp-value" type="password" autoComplete="off" className={`${skillInput} font-mono`}
                     value={f.value} onChange={e => set({ value: e.target.value })}
                     placeholder={hasStored ? '已保存 —— 留空则保持不变' : '粘贴 token'}
                     required={!hasStored} />
            </div>
            <p className="text-xs leading-relaxed text-ink3">
              凭据加密保存，只由网络代理在沙箱之外加到发往 <code>{hostOf(f.url) || '该域名'}</code> 的 HTTPS 请求上，Javis 和沙箱都看不到。
              只填官方服务的地址：会回显请求的服务可能把凭据暴露给沙箱。
            </p>
          </div>
        )}
      </div>
      {error && <p className="text-xs text-bad">{error}</p>}
      <div className="flex items-center gap-2 justify-end">
        <button type="button" className={skillGhostBtn} onClick={onDone} disabled={busy}>取消</button>
        <button type="submit" className={skillPrimaryBtn} disabled={busy}>
          {busy ? '保存并测试中…' : server ? '保存' : '添加并测试'}
        </button>
      </div>
    </form>
  );
}

function hostOf(url: string): string {
  try {
    return new URL(url).hostname;
  } catch {
    return '';
  }
}

/** Tools of this connector the user switched off (only ones it still has). */
function offCount(server: McpServer): number {
  const off = new Set(server.disabled_tools);
  return server.tools.filter(t => off.has(t.name)).length;
}

const hintBadge = 'text-xs flex-shrink-0';

/**
 * The connector's tools, each with a switch. A switched-off tool is hidden
 * from the agent and refused by dra-mcp. 只开只读工具 keeps only the tools
 * the server itself marks read-only (MCP annotations) — unmarked ones count
 * as not read-only.
 */
function ToolList({ server, onError }: { server: McpServer; onError: (msg: string) => void }) {
  const update = useMcpStore(s => s.update);
  const off = new Set(server.disabled_tools);
  const save = (names: string[]) =>
    update(server.id, { disabled_tools: names }).catch(err => onError(errText(err, '保存失败')));
  const toggle = (name: string, on: boolean) => {
    const next = new Set(off);
    if (on) next.delete(name); else next.add(name);
    save([...next]);
  };
  const anyHint = server.tools.some(t => t.read_only === true);
  const unmarked = server.tools.filter(t => t.read_only == null).length;
  return (
    <div className="rounded-xl border border-line max-h-[420px] overflow-y-auto scrollbar-thin">
      <div className="flex items-center gap-1 px-3 py-1.5 border-b border-line flex-wrap">
        <span className="text-xs text-ink3 flex-1 min-w-[180px]">
          关掉的工具 Javis 看不到，也无法通过 dra-mcp 调用。这是防误用的开关：沙箱里的代码若直接请求该服务，仍会带上你的凭据。
        </span>
        {anyHint && (
          <button className={skillGhostBtn}
                  title={unmarked ? `${unmarked} 个工具没有标注是否只读，会一并关闭` : undefined}
                  onClick={() => save(server.tools.filter(t => t.read_only !== true).map(t => t.name))}>
            只开只读工具
          </button>
        )}
        {off.size > 0 && <button className={skillGhostBtn} onClick={() => save([])}>全部开启</button>}
      </div>
      <ul className="divide-y divide-line">
        {server.tools.map(t => (
          <li key={t.name} className="flex items-start gap-2 px-3 py-1.5">
            <div className={`flex-1 min-w-0 ${off.has(t.name) ? 'opacity-50' : ''}`}>
              <span className="font-mono text-xs text-ink">{t.name}</span>
              {t.read_only === true && (
                <span className={`${hintBadge} ml-1.5 text-ok`}>只读</span>
              )}
              {t.destructive === true && (
                <span className={`${hintBadge} ml-1.5 text-bad`}>会修改</span>
              )}
              {t.description && <span className="text-xs text-ink3"> — {t.description}</span>}
            </div>
            <SkillSwitch label={`${t.name} 开关`} checked={!off.has(t.name)} onChange={v => toggle(t.name, v)} />
          </li>
        ))}
      </ul>
    </div>
  );
}

function ServerRow({ server }: { server: McpServer }) {
  const { update, remove, test, oauthLogout } = useMcpStore.getState();
  const testing = useMcpStore(s => !!s.testing[server.id]);
  const [editing, setEditing] = useState(false);
  const [showTools, setShowTools] = useState(false);
  const [confirmDelete, setConfirmDelete] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const run = (p: Promise<unknown>, fallback: string) => {
    setError(null);
    p.catch(err => setError(errText(err, fallback)));
  };

  if (editing) {
    return <li className="py-5"><ServerForm server={server} onDone={() => setEditing(false)} /></li>;
  }
  const description = server.description || server.server_info?.title || server.server_info?.instructions?.split('\n')[0] || '';
  const notes: { text: string; title?: string; warn?: boolean }[] = [];
  if (server.oauth?.status === 'authorized') notes.push({ text: 'OAuth 已登录', title: `已通过 OAuth 登录（${server.oauth.issuer}）` });
  if (server.server_info?.checked_via === 'sandbox' && !server.check_error) notes.push({ text: '沙箱中验证', title: '后端网络连不上这个服务，测试是在沙箱里完成的 —— Javis 在沙箱里调用它，不受影响' });
  if (offCount(server) > 0) notes.push({ text: `关闭了 ${offCount(server)} 个工具`, title: '这些工具不会出现在 Javis 面前，dra-mcp 也会拒绝调用' });
  if (server.auth) notes.push(server.auth.readable
    ? { text: '已设凭据', title: `${server.auth.header}: ${server.auth.format}` }
    : { text: '凭据需重填', title: '凭据无法解密，请重新填写', warn: true });
  return (
    <li className="group py-5">
      <div className="flex items-start gap-5">
        <div className="flex-1 min-w-0">
          <div className="flex items-baseline gap-x-2.5 gap-y-0.5 min-w-0 flex-wrap">
            <span className={`text-[15px] font-medium truncate ${server.enabled ? 'text-ink' : 'text-ink3'}`}>{server.name}</span>
            <StatusChip server={server} />
            {notes.map(n => <span key={n.text} title={n.title} className={`text-xs ${n.warn ? 'text-warn font-medium' : 'text-ink3'}`}>{n.text}</span>)}
          </div>
          {description && <p className="mt-1 text-[13px] text-ink2 leading-relaxed line-clamp-2 max-w-[72ch]">{description}</p>}
          {server.check_error && !testing && (
            <p className={`mt-1 text-[13px] leading-relaxed break-words max-w-[72ch] line-clamp-3 ${server.oauth?.status === 'needs_login' ? 'text-warn' : 'text-bad'}`} title={server.check_error}>{server.check_error}</p>
          )}
          {server.oauth?.status === 'needs_login' && !server.check_error && !testing && (
            <p className="mt-1 text-[13px] text-warn">这个服务需要你登录授权（{server.oauth.issuer}）。登录前 Javis 不会使用它。</p>
          )}
          <div className="mt-1.5 flex items-center gap-0.5 -ml-2.5 flex-wrap">
            {server.oauth?.status === 'needs_login' && (
              <button className={`${skillPrimaryBtn} ml-2.5 mr-1`} onClick={() => run(signIn(server), '无法开始登录')}>登录授权</button>
            )}
            {server.tools.length > 0 && (
              <button className={skillGhostBtn} onClick={() => setShowTools(v => !v)} aria-expanded={showTools}>
                {showTools ? '收起工具' : `${server.tools.length - offCount(server)} / ${server.tools.length} 个工具`}
              </button>
            )}
            <span className={`flex items-center gap-0.5 flex-wrap transition-opacity ${confirmDelete ? '' : 'md:opacity-0 md:group-hover:opacity-100 focus-within:opacity-100'}`}>
              <button className={skillGhostBtn} disabled={testing} onClick={() => run(test(server.id), '测试失败')}>测试连接</button>
              {server.oauth?.status === 'authorized' && (
                <>
                  <button className={skillGhostBtn} onClick={() => run(signIn(server), '无法开始登录')}>重新授权</button>
                  <button className={skillGhostBtn} onClick={() => run(oauthLogout(server.id), '退出失败')}>退出登录</button>
                </>
              )}
              <button className={skillGhostBtn} onClick={() => setEditing(true)}>编辑</button>
              {confirmDelete ? (
                <>
                  <span className="text-xs text-ink2 ml-1">删除这个连接器？</span>
                  <button className={`${skillGhostBtn} text-bad hover:text-bad`} onClick={() => run(remove(server.id), '删除失败')}>删除</button>
                  <button className={skillGhostBtn} onClick={() => setConfirmDelete(false)}>取消</button>
                </>
              ) : (
                <button className={skillGhostBtn} onClick={() => setConfirmDelete(true)}>删除</button>
              )}
              <span className="px-2 text-xs text-ink3 truncate max-w-[280px]" title={server.url}>{hostOf(server.url)}</span>
            </span>
          </div>
        </div>
        <span className="pt-1"><SkillSwitch label={`启用 ${server.name}`} checked={server.enabled}
                     onChange={v => run(update(server.id, { enabled: v }), '保存失败')} /></span>
      </div>
      {error && <p className="text-[13px] text-bad">{error}</p>}
      {showTools && <div className="mt-3"><ToolList server={server} onError={setError} /></div>}
    </li>
  );
}

const AUTH_LABEL: Record<McpCatalogEntry['auth'], string> = { oauth: 'OAuth 登录', token: '需要 token', none: '无需登录' };

/**
 * 常用连接器 — one click adds the connector (and, for OAuth ones, opens the
 * sign-in right away: the popup is opened in the click, before the awaits,
 * or the browser blocks it). Token entries open the form prefilled.
 */
function CatalogSection({ onPreset, full }: { onPreset: (e: McpCatalogEntry) => void; full: boolean }) {
  const catalog = useMcpStore(s => s.catalog);
  const servers = useMcpStore(s => s.servers);
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const added = new Set(servers.map(s => s.url));

  const add = async (e: McpCatalogEntry) => {
    if (e.auth === 'token') {
      onPreset(e);
      return;
    }
    setError(null);
    setBusy(e.id);
    const popup = e.auth === 'oauth' ? window.open('', 'dra-mcp-oauth', 'width=560,height=720') : undefined;
    try {
      const row = await useMcpStore.getState().addFromCatalog(e.id);
      if (row.oauth?.status === 'needs_login') await signIn(row, popup);
      else popup?.close();
    } catch (err) {
      popup?.close();
      setError(errText(err, '添加失败'));
    } finally {
      setBusy(null);
    }
  };

  if (!catalog.length) return null;
  const categories = [...new Set(catalog.map(e => e.category))];
  return (
    <section className={`${card} pt-6 pb-9 space-y-3`}>
      <h2 className={sectionTitle}>常用</h2>
      {error && <p className="text-xs text-bad">{error}</p>}
      {categories.map(cat => (
        <div key={cat}>
          <p className="text-[13px] text-ink3 pt-3">{cat}</p>
          <div className="grid gap-x-10 sm:grid-cols-2">
            {catalog.filter(e => e.category === cat).map(e => {
              const isAdded = added.has(e.url);
              return (
                <div key={e.id} className="flex items-start gap-4 py-3 border-b border-line">
                  <div className="flex-1 min-w-0">
                    <div className="flex items-center gap-1.5 flex-wrap">
                      <span className="text-sm font-medium text-ink">{e.title}</span>
                      <span className="text-xs text-ink3">
                        {AUTH_LABEL[e.auth]}
                      </span>
                    </div>
                    <p className="text-xs text-ink2 mt-0.5">{e.description}</p>
                    {e.sandbox_only && (
                      <p className="text-xs text-ink3 mt-0.5">国内服务器通常直连不了，会在沙箱中验证</p>
                    )}
                  </div>
                  <button className={isAdded ? skillGhostBtn : 'btn-line btn-sm'}
                          disabled={isAdded || !!busy || (full && !isAdded)} onClick={() => add(e)}>
                    {isAdded ? '已添加' : busy === e.id ? '添加中…' : e.auth === 'oauth' ? '添加并登录' : '添加'}
                  </button>
                </div>
              );
            })}
          </div>
        </div>
      ))}
    </section>
  );
}

export default function McpPage() {
  const servers = useMcpStore(s => s.servers);
  const loaded = useMcpStore(s => s.loaded);
  const max = useMcpStore(s => s.max);
  const enabled = useMcpStore(s => s.enabled);
  const [adding, setAdding] = useState(false);
  const [preset, setPreset] = useState<McpCatalogEntry | undefined>(undefined);
  const [error, setError] = useState<string | null>(null);
  const full = max > 0 && servers.length >= max;

  useEffect(() => {
    useMcpStore.getState().fetch().catch(err => setError(errText(err, '加载失败')));
    useMcpStore.getState().fetchCatalog().catch(() => { /* the catalog is optional */ });
    // The OAuth popup reports back (same origin only); the live event also
    // refreshes, this just makes it immediate.
    const onMessage = (e: MessageEvent) => {
      if (e.origin === window.location.origin && e.data?.type === 'dra-mcp-oauth') {
        useMcpStore.getState().fetch().catch(() => { /* live event retries */ });
      }
    };
    window.addEventListener('message', onMessage);
    return () => window.removeEventListener('message', onMessage);
  }, []);

  return (
    <Page>
        <PageHeader title="连接器" note={<>接入远程 MCP 服务，Javis 和子代理需要时用 <code>dra-mcp</code> 调用。凭据和登录令牌由网络代理在沙箱外添加，Javis 看不到。</>}
          actions={!adding && (
            <button className="btn-solid" onClick={() => { setPreset(undefined); setAdding(true); }} disabled={!loaded || full}>
              <PlusIcon className="w-4 h-4" />添加
            </button>
          )} />

        {!enabled && (
          <p className="mb-5 text-[13px] text-warn">
            服务器已关闭连接器功能（DRA_MCP=0）：这里的配置会保留，但对话中不会使用。
          </p>
        )}

        <section className="pt-6 pb-9">
          {error && <p className="text-xs text-bad mb-2">{error}</p>}
          {adding && (
            <div className="mb-12" id="mcp-add-form">
              <ServerForm key={preset?.id ?? 'blank'} preset={preset} onDone={() => { setAdding(false); setPreset(undefined); }} />
            </div>
          )}
          {loaded && servers.length === 0 && !adding && (
            <p className="text-xs text-ink3 py-6 text-center">
              还没有连接器。从下面的常用连接器里选一个，或点「添加」填写 MCP 服务地址。
            </p>
          )}
          {servers.length > 0 && (
            <ul className="divide-y divide-line border-t border-line -mt-6">
              {servers.map(s => <ServerRow key={s.id} server={s} />)}
            </ul>
          )}
        </section>

        <CatalogSection full={full} onPreset={e => {
          setPreset(e);
          setAdding(true);
          requestAnimationFrame(() => document.getElementById('mcp-add-form')?.scrollIntoView({ behavior: 'smooth', block: 'center' }));
        }} />
    </Page>
  );
}
