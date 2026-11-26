import { useState } from 'react';
import { useChatStore } from '../../store/chatStore';
import { useJavisStore } from '../../store/javisStore';
import { api } from '../../store/taskStore';
import { formatDate } from '../../utils/usage';
import { card, sectionTitle } from '../projects/ProjectSections';

const PASSWORD_MIN_CHARS = 8;
const input = `w-full px-3 py-2 rounded-xl border border-line bg-raised text-sm text-ink
  focus:outline-none focus:border-ink3`;
const label = 'block text-xs font-medium text-ink2 mb-1';

function Row({ name, children }: { name: string; children: React.ReactNode }) {
  return (
    <div className="flex items-center justify-between gap-4 text-sm">
      <span className="text-ink2">{name}</span>
      <span className="min-w-0 truncate text-ink">{children}</span>
    </div>
  );
}

/** Account facts and the password change. */
export default function ProfilePanel() {
  const currentUser = useChatStore(s => s.currentUser);
  const setToken = useChatStore(s => s.setToken);
  const [current, setCurrent] = useState('');
  const [next, setNext] = useState('');
  const [confirm, setConfirm] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [done, setDone] = useState(false);

  const submit = async (e: React.FormEvent) => {
    e.preventDefault();
    setError(null);
    setDone(false);
    if (next.length < PASSWORD_MIN_CHARS) { setError(`新密码不能少于 ${PASSWORD_MIN_CHARS} 位`); return; }
    if (next !== confirm) { setError('两次输入的新密码不一致'); return; }
    setBusy(true);
    try {
      const { token } = await api<{ token: string }>('/auth/password', {
        method: 'POST',
        body: JSON.stringify({ current_password: current, new_password: next }),
      });
      setToken(token); // the old one is dead now
      // The server dropped every push subscription (other devices are cut
      // off); this browser subscribes again with the new token.
      void useJavisStore.getState().syncPush();
      setCurrent(''); setNext(''); setConfirm('');
      setDone(true);
    } catch (err) {
      setError(err instanceof Error ? err.message : '修改失败');
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="space-y-4">
      <section className={`${card} pt-6 pb-9 space-y-3`}>
        <h2 className={sectionTitle}>账户信息</h2>
        <Row name="用户名">{currentUser?.username ?? '…'}</Row>
        <Row name="注册时间">{formatDate(currentUser?.created_at)}</Row>
        <Row name="角色">{currentUser?.is_admin ? '管理员' : '成员'}</Row>
      </section>

      <section className={`${card} pt-6 pb-9`}>
        <h2 className={sectionTitle}>修改密码</h2>
        <p className="mt-1 mb-3 text-xs text-ink3">修改后，其他设备上的登录会失效，需要重新登录。</p>
        <form onSubmit={submit} className="space-y-3 max-w-sm">
          {/* Lets password managers file the change under the right account. */}
          <input type="text" autoComplete="username" value={currentUser?.username ?? ''} readOnly hidden />
          <div>
            <label htmlFor="pw-current" className={label}>当前密码</label>
            <input id="pw-current" type="password" autoComplete="current-password" required
                   value={current} onChange={e => setCurrent(e.target.value)} className={input} />
          </div>
          <div>
            <label htmlFor="pw-new" className={label}>新密码</label>
            <input id="pw-new" type="password" autoComplete="new-password" required
                   value={next} onChange={e => setNext(e.target.value)}
                   placeholder={`至少 ${PASSWORD_MIN_CHARS} 位`} className={`${input} placeholder:text-ink4`} />
          </div>
          <div>
            <label htmlFor="pw-confirm" className={label}>确认新密码</label>
            <input id="pw-confirm" type="password" autoComplete="new-password" required
                   value={confirm} onChange={e => setConfirm(e.target.value)} className={input} />
          </div>
          {error && <p role="alert" className="text-xs text-bad">{error}</p>}
          {done && <p role="status" className="text-xs text-ok">密码已修改</p>}
          <button type="submit" disabled={busy}
                  className="px-4 py-2 rounded-xl bg-solid hover:bg-solid2 text-onsolid text-sm font-medium transition-colors disabled:opacity-50">
            {busy ? '保存中…' : '修改密码'}
          </button>
        </form>
      </section>
    </div>
  );
}
