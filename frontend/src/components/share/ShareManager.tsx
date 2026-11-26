/**
 * 已分享的链接 — every public share page this user created, with copy /
 * open / revoke and 全部撤销. Share pages are public and permanent until
 * revoked; before this existed there was no way to take one back.
 */
import { useCallback, useEffect, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { useNavigate } from 'react-router-dom';
import { absoluteShareUrl, shareApi, useShareStore } from '../../store/shareStore';
import { copyToClipboard } from '../../types';
import type { Share } from '../../types';
import { CheckIcon, CopyIcon, ExternalLinkIcon, LinkIcon, LoaderIcon, XIcon } from '../icons';

export function formatShareTime(iso: string): string {
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return '';
  const pad = (n: number) => String(n).padStart(2, '0');
  const sameYear = d.getFullYear() === new Date().getFullYear();
  return `${sameYear ? '' : `${d.getFullYear()}-`}${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

function scopeLabel(s: Share): string {
  if (s.scope === 'turn') return s.turn != null ? `第 ${s.turn + 1} 轮` : '单轮';
  if (s.scope === 'legacy') return '未关联对话';
  return '整个对话';
}

function ShareRow({ share, onRevoked, onOpenConversation }: {
  share: Share; onRevoked: (token: string) => void; onOpenConversation: (id: string) => void;
}) {
  const [confirm, setConfirm] = useState(false);
  const [busy, setBusy] = useState(false);
  const [copied, setCopied] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const url = absoluteShareUrl(share.url);

  const revoke = async () => {
    setBusy(true);
    setError(null);
    try {
      await shareApi.revoke(share.token);
      onRevoked(share.token);
    } catch (err) {
      setError(err instanceof Error ? err.message : '撤销失败');
      setBusy(false);
    }
  };

  const iconBtn = 'w-7 h-7 flex items-center justify-center rounded-lg text-ink3 hover:text-ink2 hover:bg-wash transition-colors';
  return (
    <li className="px-3 py-2.5 rounded-xl border border-line">
      <div className="flex items-center gap-2">
        <div className="flex-1 min-w-0">
          {share.conversation_id ? (
            <button onClick={() => onOpenConversation(share.conversation_id!)}
                    className="block max-w-full truncate text-left text-[13px] font-medium text-ink hover:text-accent">
              {share.title || '新对话'}
            </button>
          ) : (
            <div className="truncate text-[13px] font-medium text-ink">{share.title || '对话记录'}</div>
          )}
          <div className="mt-0.5 text-xs text-ink3">
            {scopeLabel(share)} · {formatShareTime(share.updated_at)}
          </div>
        </div>
        <button onClick={async () => { await copyToClipboard(url); setCopied(true); setTimeout(() => setCopied(false), 1500); }}
                className={iconBtn} title="复制链接" aria-label="复制链接">
          {copied ? <CheckIcon className="w-3.5 h-3.5 text-ok" /> : <CopyIcon className="w-3.5 h-3.5" />}
        </button>
        <a href={url} target="_blank" rel="noopener noreferrer" className={iconBtn} title="打开" aria-label="打开">
          <ExternalLinkIcon className="w-3.5 h-3.5" />
        </a>
        {confirm ? (
          <span className="flex items-center gap-1">
            <button onClick={() => setConfirm(false)} disabled={busy}
                    className="px-2 py-1 text-xs rounded-lg text-ink2 hover:bg-wash">取消</button>
            <button onClick={revoke} disabled={busy}
                    className="flex items-center gap-1 px-2 py-1 text-xs rounded-lg bg-bad hover:brightness-95 text-page disabled:opacity-60">
              {busy && <LoaderIcon className="w-3 h-3 animate-spin-slow" />}确认撤销
            </button>
          </span>
        ) : (
          <button onClick={() => setConfirm(true)}
                  className="px-2 py-1 text-xs rounded-lg text-ink3 hover:text-bad hover:bg-bad-wash transition-colors">
            撤销
          </button>
        )}
      </div>
      {error && <div className="mt-1.5 text-xs text-bad" role="alert">{error}</div>}
    </li>
  );
}

export default function ShareManager() {
  const open = useShareStore(s => s.managerOpen);
  const close = useShareStore(s => s.closeManager);
  const navigate = useNavigate();
  const [shares, setShares] = useState<Share[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [confirmAll, setConfirmAll] = useState(false);
  const [revokingAll, setRevokingAll] = useState(false);
  const busyRef = useRef(false);
  busyRef.current = revokingAll;

  const load = useCallback(async () => {
    try {
      setShares(await shareApi.list());
      setError(null);
    } catch (err) {
      setError(err instanceof Error ? err.message : '加载失败');
    }
  }, []);

  useEffect(() => {
    if (!open) return;
    setShares(null);
    setConfirmAll(false);
    load();
    const onKey = (e: KeyboardEvent) => { if (e.key === 'Escape' && !busyRef.current) close(); };
    document.addEventListener('keydown', onKey);
    return () => document.removeEventListener('keydown', onKey);
  }, [open, load, close]);

  const revokeAll = async () => {
    setRevokingAll(true);
    setError(null);
    try {
      const res = await shareApi.revokeAll();
      if (res.failed) setError(`${res.failed} 个链接撤销失败，公开页面可能仍可访问，请重试`);
    } catch (err) {
      setError(err instanceof Error ? err.message : '撤销失败');
    } finally {
      setRevokingAll(false);
      setConfirmAll(false);
      load();
    }
  };

  if (!open) return null;
  return createPortal(
    <div className="fixed inset-0 z-50 flex items-end sm:items-center justify-center" role="dialog" aria-modal="true" aria-label="已分享的链接">
      <div className="absolute inset-0 bg-black/30 animate-fade-in" onClick={() => !revokingAll && close()} />
      <div className="relative w-full sm:max-w-lg max-h-[85dvh] flex flex-col bg-raised sm:rounded-2xl rounded-t-2xl shadow-2xl border border-line animate-fade-in-up">
        <div className="flex items-center justify-between px-5 py-4 border-b border-line">
          <h2 className="flex items-center gap-2 text-sm font-semibold text-ink">
            <LinkIcon className="w-4 h-4 text-ink3" />已分享的链接
          </h2>
          <button onClick={close} disabled={revokingAll} aria-label="关闭"
                  className="w-7 h-7 flex items-center justify-center rounded-lg text-ink3 hover:text-ink2 hover:bg-wash">
            <XIcon className="w-4 h-4" />
          </button>
        </div>

        <div className="flex-1 min-h-0 overflow-y-auto px-5 py-4">
          <p className="mb-3 text-xs text-ink2 leading-relaxed">
            分享链接是公开的：拿到链接的任何人都能查看。撤销后链接立即失效；删除对话也会撤销它的分享。
          </p>
          {error && <div className="mb-3 text-xs text-bad" role="alert">{error}</div>}
          {shares === null ? (
            !error && <div className="py-8 flex justify-center text-ink3"><LoaderIcon className="w-4 h-4 animate-spin-slow" /></div>
          ) : shares.length === 0 ? (
            <div className="py-10 text-center text-xs text-ink3 rounded-2xl border border-dashed border-line">
              还没有分享过对话
            </div>
          ) : (
            <ul className="space-y-2">
              {shares.map(s => (
                <ShareRow key={s.token} share={s}
                          onRevoked={token => setShares(list => (list || []).filter(x => x.token !== token))}
                          onOpenConversation={id => { close(); navigate(`/chat/${id}`); }} />
              ))}
            </ul>
          )}
        </div>

        {shares && shares.length > 0 && (
          <div className="flex items-center justify-between gap-2 px-5 py-3 border-t border-line">
            <span className="text-xs text-ink3">共 {shares.length} 个链接</span>
            {confirmAll ? (
              <span className="flex items-center gap-2 text-xs text-ink2">
                撤销全部 {shares.length} 个链接？
                <button onClick={() => setConfirmAll(false)} disabled={revokingAll}
                        className="px-2 py-1 rounded-lg hover:bg-wash">取消</button>
                <button onClick={revokeAll} disabled={revokingAll}
                        className="flex items-center gap-1 px-2 py-1 rounded-lg bg-bad hover:brightness-95 text-page disabled:opacity-60">
                  {revokingAll && <LoaderIcon className="w-3 h-3 animate-spin-slow" />}全部撤销
                </button>
              </span>
            ) : (
              <button onClick={() => setConfirmAll(true)}
                      className="text-xs text-ink3 hover:text-bad transition-colors">全部撤销</button>
            )}
          </div>
        )}
      </div>
    </div>,
    document.body,
  );
}
