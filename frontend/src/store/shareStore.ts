/**
 * Share links + export. Share pages are public, so each one is recorded
 * server-side (owned, listable, revocable) and built from the DB — the
 * client only names the conversation (and turn). This store holds which
 * share dialog / manager is open; the requests themselves are stateless.
 */
import { create } from 'zustand';
import { apiHeaders, useChatStore } from './chatStore';
import { api } from './taskStore';
import type { Share } from '../types';

export interface ShareTarget {
  conversationId: string;
  title: string;
  scope: 'all' | 'turn';
  /** 0-based, scope 'turn' only. */
  turn?: number;
}

interface ShareState {
  dialog: ShareTarget | null;
  managerOpen: boolean;
  openShareDialog: (target: ShareTarget) => void;
  closeShareDialog: () => void;
  openManager: () => void;
  closeManager: () => void;
}

export const useShareStore = create<ShareState>(set => ({
  dialog: null,
  managerOpen: false,
  openShareDialog: target => set({ dialog: target }),
  closeShareDialog: () => set({ dialog: null }),
  openManager: () => set({ managerOpen: true }),
  closeManager: () => set({ managerOpen: false }),
}));

export const shareApi = {
  forConversation: (id: string) =>
    api<{ shares: Share[] }>(`/conversations/${id}/shares`).then(r => r.shares),
  /** Create — or, when this conversation/turn is already shared, refresh in place. */
  publish: (t: ShareTarget, includeProcess?: boolean) =>
    api<{ share: Share; updated: boolean }>(`/conversations/${t.conversationId}/share`, {
      method: 'POST',
      body: JSON.stringify({
        scope: t.scope,
        turn: t.scope === 'turn' ? t.turn : null,
        // Left out: the server keeps what the link already has (new links: off).
        ...(includeProcess !== undefined ? { include_process: includeProcess } : {}),
      }),
    }),
  list: () => api<{ shares: Share[] }>('/shares').then(r => r.shares),
  revoke: (token: string) => api<{ ok: boolean }>(`/shares/${encodeURIComponent(token)}`, { method: 'DELETE' }),
  revokeAll: () => api<{ revoked: number; failed: number }>('/shares', { method: 'DELETE' }),
};

/** In-app share URLs are origin-relative (/share/…) unless DRA_PUBLIC_BASE_URL
    is set, so a link follows the address the site is being used at. */
export function absoluteShareUrl(url: string): string {
  return url.startsWith('/') ? `${window.location.origin}${url}` : url;
}

function safeFileName(name: string): string {
  return (name.replace(/[\\/:*?"<>|\n\r\t]+/g, ' ').trim() || '对话').slice(0, 80);
}

/** Download a conversation as Markdown (rendered server-side, so it works
    from the sidebar without loading the conversation). */
export async function exportConversationMarkdown(id: string, title: string): Promise<void> {
  const res = await fetch(`/api/conversations/${id}/export?format=md`, { headers: apiHeaders() });
  if (res.status === 401) {
    useChatStore.getState().logout();
    throw new Error('登录已过期，请重新登录');
  }
  if (!res.ok) throw new Error(`导出失败（HTTP ${res.status}）`);
  const blob = await res.blob();
  const url = URL.createObjectURL(blob);
  const d = new Date();
  const stamp = `${d.getFullYear()}${String(d.getMonth() + 1).padStart(2, '0')}${String(d.getDate()).padStart(2, '0')}`;
  const a = document.createElement('a');
  a.href = url;
  a.download = `${safeFileName(title)}_${stamp}.md`;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}
