/**
 * Share a conversation: one public link per conversation (ChatGPT-style).
 * The page is a snapshot built server-side from the DB; sharing again
 * refreshes the same link to the latest content, and the link can be
 * revoked here or in ShareManager. The research process stays out unless the
 * owner ticks it in. Opened from the sidebar ⋯ menu and the chat top bar via
 * shareStore.openShareDialog.
 */
import { useCallback, useEffect, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { absoluteShareUrl, shareApi, useShareStore } from '../../store/shareStore';
import { copyToClipboard } from '../../types';
import type { Share } from '../../types';
import { isLocalOnlyUrl } from '../../utils/shared';
import { CheckIcon, CopyIcon, ExternalLinkIcon, LinkIcon, LoaderIcon, RefreshCwIcon, XIcon } from '../icons';
import { formatShareTime } from './ShareManager';

export default function ShareDialog() {
  const target = useShareStore(s => s.dialog);
  const close = useShareStore(s => s.closeShareDialog);
  const openManager = useShareStore(s => s.openManager);

  const [share, setShare] = useState<Share | null>(null);
  const [loading, setLoading] = useState(false);
  const [busy, setBusy] = useState<'publish' | 'revoke' | null>(null);
  const [copied, setCopied] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [includeProcess, setIncludeProcess] = useState(false);
  const busyRef = useRef(false);
  busyRef.current = busy !== null;

  const conversationId = target?.conversationId;
  const scope = target?.scope ?? 'all';
  const turn = target?.turn ?? null;

  useEffect(() => {
    if (!conversationId) return;
    let stale = false;
    setShare(null);
    setError(null);
    setCopied(false);
    setIncludeProcess(false);
    setLoading(true);
    shareApi.forConversation(conversationId)
      .then(list => {
        if (stale) return;
        const found = list.find(s => s.scope === scope && (scope !== 'turn' || s.turn === turn)) ?? null;
        setShare(found);
        setIncludeProcess(found?.include_process ?? false);
      })
      .catch(err => { if (!stale) setError(err instanceof Error ? err.message : '加载失败'); })
      .finally(() => { if (!stale) setLoading(false); });
    return () => { stale = true; };
  }, [conversationId, scope, turn]);

  useEffect(() => {
    if (!target) return;
    const onKey = (e: KeyboardEvent) => { if (e.key === 'Escape' && !busyRef.current) close(); };
    document.addEventListener('keydown', onKey);
    return () => document.removeEventListener('keydown', onKey);
  }, [target, close]);

  const copy = useCallback(async (url: string) => {
    try {
      await copyToClipboard(absoluteShareUrl(url));
      setCopied(true);
      setTimeout(() => setCopied(false), 2000);
    } catch { /* the link stays visible to copy by hand */ }
  }, []);

  const publish = useCallback(async () => {
    if (!target) return;
    setBusy('publish');
    setError(null);
    try {
      const res = await shareApi.publish(target, includeProcess);
      setShare(res.share);
      await copy(res.share.url);
    } catch (err) {
      setError(err instanceof Error ? err.message : '分享失败');
    } finally { setBusy(null); }
  }, [target, copy, includeProcess]);

  const revoke = useCallback(async () => {
    if (!share) return;
    setBusy('revoke');
    setError(null);
    try {
      await shareApi.revoke(share.token);
      setShare(null);
    } catch (err) {
      setError(err instanceof Error ? err.message : '撤销失败');
    } finally { setBusy(null); }
  }, [share]);

  if (!target) return null;
  const url = share ? absoluteShareUrl(share.url) : '';
  // Unsaved: the page shows what was last published until the owner updates it.
  const processChanged = !!share && share.include_process !== includeProcess;
  const processToggle = (
    <label className="flex items-start gap-2 text-xs text-ink2 cursor-pointer select-none">
      <input type="checkbox" checked={includeProcess} disabled={!!busy}
             onChange={e => setIncludeProcess(e.target.checked)}
             className="mt-0.5 accent-accent" />
      <span>
        包含研究过程
        <span className="block text-xs text-ink3">思考、执行的命令和工具输出也会公开，其中可能有你不想公开的内容。</span>
      </span>
    </label>
  );
  const btn = 'flex items-center gap-1.5 px-3 py-1.5 rounded-xl text-xs font-medium transition-colors disabled:opacity-50';

  return createPortal(
    <div className="fixed inset-0 z-50 flex items-end sm:items-center justify-center" role="dialog" aria-modal="true" aria-label="分享对话">
      <div className="absolute inset-0 bg-black/30 animate-fade-in" onClick={() => !busy && close()} />
      <div className="relative w-full sm:max-w-md bg-raised sm:rounded-2xl rounded-t-2xl shadow-2xl border border-line animate-fade-in-up">
        <div className="flex items-center justify-between px-5 py-4 border-b border-line">
          <h2 className="flex items-center gap-2 text-sm font-semibold text-ink min-w-0">
            <LinkIcon className="w-4 h-4 text-ink3 flex-shrink-0" />
            <span className="truncate">分享「{target.title || '新对话'}」{scope === 'turn' && turn != null ? ` 第 ${turn + 1} 轮` : ''}</span>
          </h2>
          <button onClick={close} disabled={!!busy} aria-label="关闭"
                  className="w-7 h-7 flex items-center justify-center rounded-lg text-ink3 hover:text-ink2 hover:bg-wash">
            <XIcon className="w-4 h-4" />
          </button>
        </div>

        <div className="px-5 py-4 space-y-3">
          <p className="text-xs text-ink2 leading-relaxed">
            获得链接的任何人都能查看分享那一刻的问题、回答、来源和结果文件，无需登录。之后的新消息不会自动同步，可以随时更新或撤销链接。
          </p>

          {loading ? (
            <div className="h-20 flex items-center justify-center text-xs text-ink3">
              <LoaderIcon className="w-4 h-4 animate-spin-slow" />
            </div>
          ) : share ? (
            <>
              <div className="flex items-center gap-2">
                <input readOnly value={url} onFocus={e => e.currentTarget.select()} aria-label="分享链接"
                       className="flex-1 min-w-0 px-3 py-2 rounded-xl text-xs bg-wash border border-line text-ink2 outline-none" />
                <button onClick={() => copy(share.url)}
                        className={`${btn} bg-solid hover:bg-solid2 text-onsolid font-semibold`}>
                  {copied ? <CheckIcon className="w-3.5 h-3.5" /> : <CopyIcon className="w-3.5 h-3.5" />}
                  {copied ? '已复制' : '复制'}
                </button>
              </div>
              <div className="text-xs text-ink3">
                {share.updated_at !== share.created_at ? `更新于 ${formatShareTime(share.updated_at)}` : `创建于 ${formatShareTime(share.created_at)}`}
              </div>
              {share.legacy && (
                <div className="text-xs leading-relaxed text-warn">
                  这是旧版链接，打开时会下载文件。点“更新到最新内容”会换成可直接打开的新地址，旧地址随之失效。
                </div>
              )}
              {isLocalOnlyUrl(url) && (
                <div role="note" className="text-xs leading-relaxed text-warn">
                  这个链接只有本机能打开。要分享给别人，请从对方能访问的地址打开本站后再分享。
                </div>
              )}
              {processToggle}
              {processChanged && (
                <div className="text-xs text-accent">点“更新到最新内容”后生效。</div>
              )}
              <div className="flex flex-wrap items-center gap-2 pt-1">
                <a href={url} target="_blank" rel="noopener noreferrer"
                   className={`${btn} border border-line text-ink2 hover:bg-wash`}>
                  <ExternalLinkIcon className="w-3.5 h-3.5" />打开
                </a>
                <button onClick={publish} disabled={!!busy}
                        className={`${btn} border border-line text-ink2 hover:bg-wash`}>
                  {busy === 'publish' ? <LoaderIcon className="w-3.5 h-3.5 animate-spin-slow" /> : <RefreshCwIcon className="w-3.5 h-3.5" />}
                  更新到最新内容
                </button>
                <div className="flex-1" />
                <button onClick={revoke} disabled={!!busy}
                        className={`${btn} text-bad hover:bg-bad-wash`}>
                  {busy === 'revoke' && <LoaderIcon className="w-3.5 h-3.5 animate-spin-slow" />}撤销链接
                </button>
              </div>
            </>
          ) : (
            <>
              {processToggle}
              <button onClick={publish} disabled={!!busy}
                      className={`${btn} w-full justify-center py-2.5 bg-solid hover:bg-solid2 text-onsolid font-semibold`}>
                {busy === 'publish' ? <LoaderIcon className="w-3.5 h-3.5 animate-spin-slow" /> : <LinkIcon className="w-3.5 h-3.5" />}
                创建并复制链接
              </button>
            </>
          )}

          {error && <div className="text-xs text-bad" role="alert">{error}</div>}
        </div>

        <div className="px-5 py-3 border-t border-line">
          <button onClick={() => { close(); openManager(); }} disabled={!!busy}
                  className="text-xs text-ink3 hover:text-accent transition-colors">
            管理我的全部分享链接
          </button>
        </div>
      </div>
    </div>,
    document.body,
  );
}
