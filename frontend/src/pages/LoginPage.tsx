import { useState } from 'react';
import { useNavigate, Link, Navigate } from 'react-router-dom';
import { useChatStore } from '../store/chatStore';
import AuthShell from '../components/AuthShell';

export default function LoginPage() {
  const navigate = useNavigate();
  const login = useChatStore(s => s.login);
  const authLoading = useChatStore(s => s.authLoading);
  const token = useChatStore(s => s.token);

  const [username, setUsername] = useState('');
  const [password, setPassword] = useState('');
  const [error, setError] = useState('');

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
    if (!username.trim() || !password) {
      setError('请输入用户名和密码');
      return;
    }
    try {
      await login(username.trim(), password);
      // Navigate to root — NavigateToNewChat will pick an existing conversation
      // or create one if none exist
      navigate('/', { replace: true });
    } catch (err) {
      setError(err instanceof Error ? err.message : '登录失败');
    }
  };

  return (
    <AuthShell title="欢迎回来" subtitle="登录后接着办事">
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
            autoComplete="current-password"
            className="field py-2.5"
            placeholder="请输入密码"
          />
        </div>

        <button
          type="submit"
          disabled={authLoading}
          className="btn-solid w-full h-11 text-sm"
        >
          {authLoading ? '登录中…' : '登录'}
        </button>

        <div className="pt-1 text-[13px] text-ink3">
          没有账号？
          <Link to="/register" className="text-ink underline decoration-line2 underline-offset-[3px] hover:decoration-ink ml-1">
            注册
          </Link>
        </div>
      </form>
    </AuthShell>
  );
}
