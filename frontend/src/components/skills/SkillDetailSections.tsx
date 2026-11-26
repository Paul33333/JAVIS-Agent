/**
 * Skill page sections added in phase 3: where it came from (+ 从来源更新),
 * the risk scan, usage over the last 30 days, the share link, and the
 * skill's credentials (set / replace / delete — the value is never shown
 * again, and only the egress proxy ever sends it).
 */
import { useCallback, useEffect, useState } from 'react';
import { Link } from 'react-router-dom';
import {
  shareUrl, useSkillStore, type SecretSpec, type SecretState, type SkillDetail,
} from '../../store/skillStore';
import { useChatStore } from '../../store/chatStore';
import { copyToClipboard } from '../../types';
import { formatShareTime } from '../share/ShareManager';
import { card, sectionTitle } from '../projects/ProjectSections';
import { RiskList, UrlImportDialog } from '../../pages/SkillImportReview';
import { skillGhostBtn, skillInput, skillPrimaryBtn } from './skillStyles';
import { CopyIcon, LinkIcon, RefreshCwIcon, Trash2Icon } from '../icons';

export function SourceLine({ skill }: { skill: SkillDetail }) {
  const [refresh, setRefresh] = useState(false);
  const src = skill.source_info;
  if (!src) return null;
  return (
    <p className="mt-1 flex flex-wrap items-center gap-2 text-xs text-ink3">
      来源：
      {src.type === 'url' && src.url ? (
        <>
          <a href={src.url} target="_blank" rel="noreferrer noopener" className="underline break-all hover:text-accent">{src.url}</a>
          {skill.source === 'user' && (
            <button className="inline-flex items-center gap-1 text-accent hover:underline" onClick={() => setRefresh(true)}>
              <RefreshCwIcon className="w-3 h-3" />从来源更新
            </button>
          )}
        </>
      ) : <span>用户 {src.owner} 的分享</span>}
      {refresh && src.url && <UrlImportDialog initialUrl={src.url} onClose={() => setRefresh(false)} />}
    </p>
  );
}

export function RiskSection({ skill }: { skill: SkillDetail }) {
  if (!skill.risks.length && !['url', 'shared', 'imported'].includes(skill.origin)) return null;
  return (
    <section className={`${card} pt-6 pb-9`}>
      <h2 className={`${sectionTitle} mb-2`}>安全检查</h2>
      <RiskList risks={skill.risks} />
    </section>
  );
}

export function UsageSection({ skill }: { skill: SkillDetail }) {
  const usage = useSkillStore(s => s.usage30[skill.name]);
  const days = useSkillStore(s => s.usageDays);
  const titles = useChatStore(s => s.conversations);
  useEffect(() => { useSkillStore.getState().fetchUsage(); }, [skill.name]);
  return (
    <section className={`${card} pt-6 pb-9`}>
      <h2 className={`${sectionTitle} mb-2`}>使用情况</h2>
      {!usage || usage.turns === 0 ? (
        <p className="text-xs text-ink3">近 {days} 天还没有用过。</p>
      ) : (
        <div className="space-y-2 text-xs text-ink2">
          <p>
            近 {days} 天用在 <b>{usage.turns}</b> 轮对话里：你指定 {usage.picked} 次 · Javis 读取说明 {usage.read} 次 ·
            运行脚本 {usage.run} 次。这些轮次成功 {usage.ok} 次{usage.failed ? `、失败 ${usage.failed} 次` : ''}。
            {usage.last_used && <span className="text-ink3"> 最近一次 {formatShareTime(usage.last_used)}</span>}
          </p>
          <ul className="space-y-0.5">
            {usage.recent.map(r => (
              <li key={`${r.conversation_id}-${r.at}`}>
                <Link to={`/chat/${r.conversation_id}`} className="text-accent hover:underline">
                  {titles.find(c => c.id === r.conversation_id)?.title || '对话'}
                </Link>
                <span className="text-ink3"> · {formatShareTime(r.at)}{r.ok === 0 ? ' · 失败' : ''}</span>
              </li>
            ))}
          </ul>
        </div>
      )}
    </section>
  );
}

export function ShareSection({ skill }: { skill: SkillDetail }) {
  const store = useSkillStore.getState();
  const [token, setToken] = useState<string | null | undefined>(undefined);
  const [copied, setCopied] = useState(false);
  const [error, setError] = useState<string | null>(null);
  useEffect(() => { store.shareLink(skill).then(setToken).catch(() => setToken(null)); }, [skill.id]); // eslint-disable-line react-hooks/exhaustive-deps

  const act = (p: Promise<unknown>) => p.catch(err => setError(err instanceof Error ? err.message : '操作失败'));
  const copy = async (t: string) => { await copyToClipboard(shareUrl(t)); setCopied(true); setTimeout(() => setCopied(false), 2000); };
  return (
    <section className={`${card} pt-6 pb-9`}>
      <h2 className={`${sectionTitle} mb-1`}>分享</h2>
      <p className="text-xs text-ink3 mb-2">
        拿到链接的用户登录后可以查看并复制一份到自己的技能库（他们看到的是打开链接时的版本）。密钥不会随技能分享。
      </p>
      {error && <p className="text-xs text-bad mb-1">{error}</p>}
      {token === undefined ? null : token ? (
        <div className="flex flex-wrap items-center gap-2">
          <code className="text-xs text-ink2 break-all">{shareUrl(token)}</code>
          <button className={skillGhostBtn} onClick={() => copy(token)}><CopyIcon className="w-3.5 h-3.5" />{copied ? '已复制' : '复制链接'}</button>
          <button className={`${skillGhostBtn} hover:text-bad`} onClick={() => act(store.revokeShare(skill).then(() => setToken(null)))}>撤销</button>
        </div>
      ) : (
        <button className={skillGhostBtn} onClick={() => act(store.createShare(skill).then(t => { setToken(t); copy(t); }))}>
          <LinkIcon className="w-3.5 h-3.5" />生成分享链接
        </button>
      )}
    </section>
  );
}

function SecretForm({ spec, onSave, onCancel }: {
  spec: Partial<SecretSpec> & { name?: string }; onSave: (s: SecretSpec & { value: string }) => Promise<void>; onCancel: () => void;
}) {
  const fixed = !!spec.host;  // declared by the skill: only the value is asked for
  const [name, setName] = useState(spec.name || '');
  const [host, setHost] = useState(spec.host || '');
  const [header, setHeader] = useState(spec.header || 'Authorization');
  const [format, setFormat] = useState(spec.format || 'Bearer {value}');
  const [value, setValue] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const save = async () => {
    setBusy(true);
    setError(null);
    try {
      await onSave({ name, host, header, format, value });
    } catch (err) {
      setError(err instanceof Error ? err.message : '保存失败');
      setBusy(false);
    }
  };
  return (
    <div className="mt-2 space-y-2 rounded-xl border border-line p-3">
      {!fixed && (
        <div className="grid grid-cols-1 sm:grid-cols-2 gap-2">
          <input className={skillInput} placeholder="名称，如 WEATHER_KEY" value={name} onChange={e => setName(e.target.value)} />
          <input className={skillInput} placeholder="域名，如 api.example.com" value={host} onChange={e => setHost(e.target.value)} />
          <input className={skillInput} placeholder="请求头" value={header} onChange={e => setHeader(e.target.value)} />
          <input className={skillInput} placeholder="取值格式，含 {value}" value={format} onChange={e => setFormat(e.target.value)} />
        </div>
      )}
      <input className={skillInput} type="password" autoComplete="off" placeholder="密钥值（保存后不会再显示）"
             value={value} onChange={e => setValue(e.target.value)} />
      {host && (
        <p className="text-xs text-warn leading-relaxed">
          这个值会随每个发往 <b className="font-mono">{host}</b> 的 HTTPS 请求一起发出去。只在它确实是这家 API 的官方域名时填写——
          如果对方会把请求原样回显，沙箱里的代码也能读到它。
        </p>
      )}
      {error && <p className="text-xs text-bad">{error}</p>}
      <div className="flex justify-end gap-2">
        <button className={skillGhostBtn} onClick={onCancel} disabled={busy}>取消</button>
        <button className={skillPrimaryBtn} onClick={save} disabled={busy || !value || !name || !host}>保存</button>
      </div>
    </div>
  );
}

export function SecretsSection({ skill }: { skill: SkillDetail }) {
  const store = useSkillStore.getState();
  const [declared, setDeclared] = useState<SecretSpec[]>([]);
  const [configured, setConfigured] = useState<SecretState[]>([]);
  const [editing, setEditing] = useState<string | null>(null);  // a name, or '+' for a custom one
  const [error, setError] = useState<string | null>(null);
  const load = useCallback(() => store.secrets(skill).then(out => { setDeclared(out.declared); setConfigured(out.configured); })
    .catch(err => setError(err instanceof Error ? err.message : '加载失败')), [skill.id]); // eslint-disable-line react-hooks/exhaustive-deps
  useEffect(() => { load(); }, [load]);

  const byName = new Map(configured.map(c => [c.name, c]));
  const rows: (SecretSpec & { state?: SecretState; declared: boolean })[] = [
    ...declared.map(d => ({ ...d, state: byName.get(d.name), declared: true })),
    ...configured.filter(c => !declared.some(d => d.name === c.name)).map(c => ({ ...c, state: c, declared: false })),
  ];
  const save = async (s: SecretSpec & { value: string }) => {
    setConfigured(await store.putSecret(skill, s.name, { host: s.host, header: s.header, format: s.format, value: s.value }));
    setEditing(null);
  };
  return (
    <section className={`${card} pt-6 pb-9`}>
      <div className="flex items-center gap-2 mb-1">
        <h2 className={sectionTitle}>密钥</h2>
        {editing !== '+' && <button className={`${skillGhostBtn} ml-auto`} onClick={() => setEditing('+')}>添加</button>}
      </div>
      <p className="text-xs text-ink3 mb-2">
        技能要调用的 API 凭据。只由网络代理在 HTTPS 请求发往指定域名时加到请求头里——不放进沙箱的环境和文件，输出里出现也会被遮盖。加密保存，不随分享和下载带走。
        密钥会发给你填写的域名，请只用于你信任的官方 API。
      </p>
      {error && <p className="text-xs text-bad">{error}</p>}
      {rows.length === 0 && editing !== '+' && <p className="text-xs text-ink3">这个技能没有声明需要密钥。</p>}
      <ul className="space-y-1.5">
        {rows.map(r => (
          <li key={r.name} className="text-xs">
            <div className="flex flex-wrap items-center gap-2">
              <span className="font-mono text-ink">{r.name}</span>
              <span className="text-ink3">→ {r.host} · {r.header}</span>
              {r.description && <span className="text-ink3">（{r.description}）</span>}
              <span className={`ml-auto ${!r.state ? 'text-warn' : !r.state.readable ? 'text-bad' : 'text-ok'}`}>
                {!r.state ? '未设置' : !r.state.readable ? '需要重新填写' : `已设置 · ${formatShareTime(r.state.updated_at)}`}
              </span>
              <button className={skillGhostBtn} onClick={() => setEditing(r.name)}>{r.state ? '更换' : '填写'}</button>
              {r.state && (
                <button className="p-1 rounded text-ink4 hover:text-bad" aria-label={`删除密钥 ${r.name}`}
                        onClick={() => store.deleteSecret(skill, r.name).then(setConfigured).catch(err => setError(err.message))}>
                  <Trash2Icon className="w-3.5 h-3.5" />
                </button>
              )}
            </div>
            {editing === r.name && <SecretForm spec={r} onSave={save} onCancel={() => setEditing(null)} />}
          </li>
        ))}
      </ul>
      {editing === '+' && <SecretForm spec={{}} onSave={save} onCancel={() => setEditing(null)} />}
    </section>
  );
}
