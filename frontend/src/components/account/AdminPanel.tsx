import { useCallback, useEffect, useState } from 'react';
import { api } from '../../store/taskStore';
import { copyToClipboard, formatTokens } from '../../types';
import { formatDate, inviteLink } from '../../utils/usage';
import { card, sectionTitle } from '../projects/ProjectSections';
import { CheckIcon, CopyIcon } from '../icons';

interface Invite {
  code: string;
  note: string;
  created_at: string;
  expires_at: string;
  used_at: string | null;
  used_by_username: string | null;
  status: 'active' | 'used' | 'revoked' | 'expired';
}

interface MemberUsage {
  id: string | null;
  username: string | null;
  created_at: string | null;
  today: number;
  month: number;
  total: number;
  turns: number;
  last_active: string | null;
  is_admin: boolean;
  disabled_at: string | null;
}

const STATUS_LABEL: Record<Invite['status'], string> = {
  active: '可使用', used: '已使用', revoked: '已撤销', expired: '已过期',
};

function CopyLink({ code }: { code: string }) {
  const [state, setState] = useState<'idle' | 'copied' | 'failed'>('idle');
  const link = inviteLink(code);
  const copy = async () => {
    try {
      await copyToClipboard(link);
      setState('copied');
      setTimeout(() => setState('idle'), 1500);
    } catch {
      setState('failed');
    }
  };
  return (
    <>
      <button onClick={copy} className="inline-flex items-center gap-1 text-xs text-accent hover:underline">
        {state === 'copied' ? <CheckIcon className="w-3 h-3" /> : <CopyIcon className="w-3 h-3" />}
        {state === 'copied' ? '已复制' : '复制链接'}
      </button>
      {state === 'failed' && (
        <input readOnly value={link} aria-label="邀请链接" onFocus={e => e.currentTarget.select()}
               className="mt-1 w-full px-2 py-1 rounded border border-line bg-transparent text-xs text-ink2" />
      )}
    </>
  );
}

/** Admins: per-member usage (numbers only, never content), disabling an
    account (confirmed in place) and, when
    registration needs a code (DRA_REGISTRATION=invite), the invite codes. */
export default function AdminPanel() {
  const [invites, setInvites] = useState<Invite[] | null>(null);
  const [members, setMembers] = useState<MemberUsage[] | null>(null);
  const [note, setNote] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [inviteMode, setInviteMode] = useState(false);
  const [confirming, setConfirming] = useState<string | null>(null);

  const fail = (err: unknown) => setError(err instanceof Error ? err.message : '操作失败');
  const loadInvites = useCallback(
    () => api<{ invites: Invite[] }>('/admin/invites').then(r => setInvites(r.invites)), []);

  const loadMembers = useCallback(() => {
    const tz = Intl.DateTimeFormat().resolvedOptions().timeZone;
    return api<{ users: MemberUsage[] }>(`/admin/usage?tz=${encodeURIComponent(tz)}`)
      .then(r => setMembers(r.users));
  }, []);

  useEffect(() => {
    api<{ invite_required: boolean }>('/auth/registration')
      .then(r => {
        setInviteMode(r.invite_required);
        return r.invite_required ? loadInvites() : undefined;
      })
      .catch(fail);
    loadMembers().catch(fail);
  }, [loadInvites, loadMembers]);

  const setDisabled = async (id: string, disabled: boolean) => {
    setError(null);
    setConfirming(null);
    try {
      await api(`/admin/users/${encodeURIComponent(id)}/${disabled ? 'disable' : 'enable'}`, { method: 'POST' });
      await loadMembers();
    } catch (err) {
      fail(err);
    }
  };

  const create = async (e: React.FormEvent) => {
    e.preventDefault();
    setBusy(true);
    setError(null);
    try {
      await api('/admin/invites', { method: 'POST', body: JSON.stringify({ note }) });
      setNote('');
      await loadInvites();
    } catch (err) {
      fail(err);
    } finally {
      setBusy(false);
    }
  };

  const revoke = async (code: string) => {
    setError(null);
    try {
      await api(`/admin/invites/${encodeURIComponent(code)}`, { method: 'DELETE' });
      await loadInvites();
    } catch (err) {
      fail(err);
    }
  };

  return (
    <div className="space-y-4">
      {error && <p role="alert" className="text-xs text-bad">{error}</p>}

      <section className={`${card} pt-6 pb-9 space-y-3`}>
        <div>
          <h2 className={sectionTitle}>成员用量</h2>
          <p className="mt-1 text-xs text-ink3">
            只显示 token 数量，看不到任何人的对话内容。停用后，该成员会立即退出登录，进行中的运行会被中止，定时任务暂停；数据保留，可随时恢复。
          </p>
        </div>
        {members && (
          <div className="overflow-x-auto">
            <table className="w-full text-xs num whitespace-nowrap">
              <thead className="text-ink3">
                <tr className="text-right">
                  <th scope="col" className="text-left font-medium py-1.5 pr-3">成员</th>
                  <th scope="col" className="font-medium px-2">今日</th>
                  <th scope="col" className="font-medium px-2">本月</th>
                  <th scope="col" className="font-medium px-2">累计</th>
                  <th scope="col" className="font-medium px-2">轮次</th>
                  <th scope="col" className="font-medium pl-2">最近使用</th>
                  <th scope="col" className="pl-4"><span className="sr-only">操作</span></th>
                </tr>
              </thead>
              <tbody className="text-ink2">
                {members.map(m => (
                  <tr key={m.id ?? 'api'} className="text-right border-t border-line">
                    <td className="text-left py-2 pr-3 max-w-[200px] truncate text-ink" title={m.username ?? 'API Key'}>
                      <span className={m.disabled_at ? 'text-ink3' : ''}>{m.username ?? 'API Key'}</span>
                      {m.is_admin && <span className="ml-1.5 text-xs text-ink3">管理员</span>}
                      {m.disabled_at && <span className="ml-1.5 text-xs text-bad">已停用</span>}
                    </td>
                    <td className="px-2">{formatTokens(m.today)}</td>
                    <td className="px-2">{formatTokens(m.month)}</td>
                    <td className="px-2">{formatTokens(m.total)}</td>
                    <td className="px-2">{m.turns.toLocaleString()}</td>
                    <td className="pl-2">{formatDate(m.last_active)}</td>
                    <td className="pl-4">
                      {m.id != null && !m.is_admin && (
                        m.disabled_at ? (
                          <button onClick={() => setDisabled(m.id!, false)}
                                  className="text-accent hover:underline">恢复</button>
                        ) : confirming === m.id ? (
                          <span className="inline-flex gap-2">
                            <button onClick={() => setDisabled(m.id!, true)}
                                    className="font-medium text-bad hover:underline">确认停用</button>
                            <button onClick={() => setConfirming(null)}
                                    className="text-ink2 hover:underline">取消</button>
                          </span>
                        ) : (
                          <button onClick={() => setConfirming(m.id)}
                                  className="text-ink3 hover:text-bad transition-colors">停用</button>
                        )
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>

      {inviteMode && (
        <section className={`${card} pt-6 pb-9 space-y-3`}>
          <div>
            <h2 className={sectionTitle}>邀请码</h2>
            <p className="mt-1 text-xs text-ink3">
              每个邀请链接只能注册一个账号，7 天内有效。把链接发给对方，打开后邀请码会自动填好。
            </p>
          </div>
          <form onSubmit={create} className="flex flex-wrap gap-2">
            <input value={note} onChange={e => setNote(e.target.value)} maxLength={60}
                   placeholder="备注（选填），比如发给谁" aria-label="邀请备注"
                   className="flex-1 min-w-[160px] px-3 py-2 rounded-xl border border-line bg-raised text-sm text-ink
                              focus:outline-none focus:border-ink3
                              placeholder:text-ink4" />
            <button type="submit" disabled={busy}
                    className="px-4 py-2 rounded-xl bg-solid hover:bg-solid2 text-onsolid text-sm font-medium transition-colors disabled:opacity-50">
              {busy ? '生成中…' : '生成邀请链接'}
            </button>
          </form>

          {invites && invites.length > 0 && (
            <ul className="divide-y divide-line">
              {invites.map(i => (
                <li key={i.code} className="py-2.5 flex items-start justify-between gap-3">
                  <div className="min-w-0 flex-1">
                    <div className="text-sm text-ink truncate">{i.note || '未备注'}</div>
                    <div className="mt-0.5 text-xs text-ink3">
                      {i.status === 'used'
                        ? `${i.used_by_username ?? '—'} 于 ${formatDate(i.used_at)} 注册`
                        : i.status === 'active'
                          ? `${formatDate(i.expires_at)} 前有效`
                          : `创建于 ${formatDate(i.created_at)}`}
                    </div>
                    {i.status === 'active' && <div className="mt-1"><CopyLink code={i.code} /></div>}
                  </div>
                  <div className="flex-shrink-0 flex items-center gap-3 text-xs">
                    <span className={i.status === 'active'
                      ? 'text-ok'
                      : 'text-ink3'}>
                      {STATUS_LABEL[i.status]}
                    </span>
                    {i.status === 'active' && (
                      <button onClick={() => revoke(i.code)}
                              className="text-ink3 hover:text-bad transition-colors">
                        撤销
                      </button>
                    )}
                  </div>
                </li>
              ))}
            </ul>
          )}
        </section>
      )}
    </div>
  );
}
