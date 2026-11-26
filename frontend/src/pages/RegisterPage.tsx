import { useEffect, useState } from 'react';
import { useNavigate, Link, Navigate, useSearchParams } from 'react-router-dom';
import { useChatStore } from '../store/chatStore';
import AuthShell from '../components/AuthShell';

const PASSWORD_MIN_CHARS = 8;

export default function RegisterPage() {
  const navigate = useNavigate();
  const register = useChatStore(s => s.register);
  const authLoading = useChatStore(s => s.authLoading);
  const token = useChatStore(s => s.token);

  const [username, setUsername] = useState('');
  const [password, setPassword] = useState('');
  const [confirmPassword, setConfirmPassword] = useState('');
  const [error, setError] = useState('');
  const [params] = useSearchParams();
  const [inviteCode, setInviteCode] = useState(() => params.get('invite') ?? '');
  // Hidden until the server asks for it, so open registration never flashes the
  // field, and a failed check can't block someone who needs no code (the
  // backend decides either way).
  const [inviteRequired, setInviteRequired] = useState(() => params.has('invite'));
  // No account yet: the first one (the owner) registers with the setup code
  // the backend printed at start (setup_code.py), in the same field.
  const [setupRequired, setSetupRequired] = useState(false);
  const askCode = inviteRequired || setupRequired;

  useEffect(() => {
    let stale = false;
    fetch('/api/auth/registration')
      .then(res => (res.ok ? res.json() : null))
      .then(data => {
        if (stale || !data) return;
        setInviteRequired(!!data.invite_required);
        setSetupRequired(!!data.setup_required);
      })
      .catch(() => { /* keep the current state */ });
    return () => { stale = true; };
  }, []);

  // Already logged in — redirect to chat root. Must be the <Navigate>
  // component, not navigate(): calling navigate() during render is a
  // setState-in-render and React warns about it.
  if (token) {
    return <Navigate to="/" replace />;
  }

  // Plain function, not useCallback: a hook after the early return above would
  // make the hook count differ between renders.
  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    setError('');
    if (!username.trim()) {
      setError('请输入用户名');
      return;
    }
    if (username.trim().length > 30) {
      setError('用户名长度不能超过 30 个字符');
      return;
    }
    if (password.length < PASSWORD_MIN_CHARS) {
      setError(`密码长度不能少于 ${PASSWORD_MIN_CHARS} 位`);
      return;
    }
    if (password !== confirmPassword) {
      setError('两次输入的密码不一致');
      return;
    }
    if (askCode && !inviteCode.trim()) {
      setError(setupRequired ? '请输入初始化码' : '请输入邀请码');
      return;
    }
    try {
      await register(username.trim(), password, askCode ? inviteCode.trim() : undefined);
      // Navigate to root — NavigateToNewChat will create the first conversation
      navigate('/', { replace: true });
    } catch (err) {
      setError(err instanceof Error ? err.message : '注册失败');
    }
  };

  return (
    <AuthShell title="创建账号" subtitle="几秒钟就好">
      <form onSubmit={handleSubmit} className="space-y-4">
        {error && (
          <div className="text-sm text-bad bg-bad-wash rounded-lg px-3 py-2">
            {error}
          </div>
        )}

        <div>
          <label className="block text-[13px] text-ink2 mb-1.5">用户名</label>
          <input
            type="text"
            value={username}
            onChange={e => setUsername(e.target.value)}
            autoFocus
            autoComplete="username"
            className="field py-2.5"
            placeholder="请输入用户名"
          />
        </div>

        <div>
          <label className="block text-[13px] text-ink2 mb-1.5">密码</label>
          <input
            type="password"
            value={password}
            onChange={e => setPassword(e.target.value)}
            autoComplete="new-password"
            className="field py-2.5"
            placeholder={`至少 ${PASSWORD_MIN_CHARS} 位密码`}
          />
        </div>

        <div>
          <label className="block text-[13px] text-ink2 mb-1.5">确认密码</label>
          <input
            type="password"
            value={confirmPassword}
            onChange={e => setConfirmPassword(e.target.value)}
            autoComplete="new-password"
            className="field py-2.5"
            placeholder="再次输入密码"
          />
        </div>

        {askCode && (
          <div>
            <label htmlFor="invite-code" className="block text-[13px] text-ink2 mb-1.5">
              {setupRequired ? '初始化码' : '邀请码'}
            </label>
            <input
              id="invite-code"
              type="text"
              value={inviteCode}
              onChange={e => setInviteCode(e.target.value)}
              autoComplete="off"
              spellCheck={false}
              className="field py-2.5"
              placeholder={setupRequired ? '启动 Javis 时打印在终端里' : '向管理员索取'}
            />
            {setupRequired && (
              <p className="mt-1.5 text-[13px] text-ink3">
                第一个账号就是主人。初始化码在启动 Javis 的终端和后端日志里，也在服务器上的 javis_setup_code 文件里。
              </p>
            )}
          </div>
        )}

        <button
          type="submit"
          disabled={authLoading}
          className="btn-solid w-full h-11 text-sm"
        >
          {authLoading ? '注册中...' : '注册'}
        </button>

        <div className="pt-1 text-[13px] text-ink3">
          已有账号？
          <Link to="/login" className="text-ink underline decoration-line2 underline-offset-[3px] hover:decoration-ink ml-1">
            登录
          </Link>
        </div>
      </form>
    </AuthShell>
  );
}
