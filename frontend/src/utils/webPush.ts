/**
 * Web Push for Javis notices (javis.md §P3.23): this browser's subscription.
 *
 * The service worker (`public/sw.js`) shows a notice while no Javis window has
 * the focus — with every tab closed too — and its click opens the notice's
 * conversation. This module registers it, subscribes with the server's VAPID
 * key, and hands the subscription to the backend (`/javis/push/*`, owner only).
 */
import { apiHeaders } from '../store/chat/shared';

/** Its own small fetch, not taskStore's `api`: the auth slice calls dropPush
    on logout, and importing the stores here would make a cycle. */
async function call<T>(path: string, body?: unknown, headers?: Record<string, string>): Promise<T> {
  const res = await fetch(`/api${path}`, {
    method: body === undefined ? 'GET' : 'POST',
    headers: { ...(body === undefined ? {} : { 'Content-Type': 'application/json' }), ...(headers || apiHeaders()) },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  if (!res.ok) throw new Error(`HTTP ${res.status} on ${path}`);
  return res.json() as Promise<T>;
}

/** off: not allowed yet; disabled: the server has push off (JAVIS_PUSH=0). */
export type PushState = 'on' | 'off' | 'denied' | 'disabled' | 'unsupported' | 'error';

export function pushSupported(): boolean {
  return typeof window !== 'undefined' && window.isSecureContext
    && 'serviceWorker' in navigator && 'PushManager' in window && 'Notification' in window;
}

/** base64url → the bytes `applicationServerKey` wants. */
export function keyBytes(b64url: string): Uint8Array<ArrayBuffer> {
  const b64 = b64url.replace(/-/g, '+').replace(/_/g, '/') + '='.repeat((4 - (b64url.length % 4)) % 4);
  const raw = atob(b64);
  const out = new Uint8Array(new ArrayBuffer(raw.length));
  for (let i = 0; i < raw.length; i++) out[i] = raw.charCodeAt(i);
  return out;
}

function sameKey(a: ArrayBuffer | null | undefined, b: Uint8Array): boolean {
  if (!a) return false;
  const x = new Uint8Array(a);
  return x.length === b.length && x.every((v, i) => v === b[i]);
}

interface PushKey { enabled: boolean; public_key: string | null; devices: number }

/** Make sure this browser is subscribed, when the permission is already
    granted — never asks. Re-sends the subscription every time: that keeps it
    fresh on the server and moves it to whoever is logged in now. */
export async function syncPush(): Promise<PushState> {
  if (!pushSupported()) return 'unsupported';
  if (Notification.permission === 'denied') return 'denied';
  if (Notification.permission !== 'granted') return 'off';
  try {
    const reg = await navigator.serviceWorker.register('/sw.js');
    const { enabled, public_key } = await call<PushKey>('/javis/push/key');
    if (!enabled || !public_key) return 'disabled';
    const key = keyBytes(public_key);
    let sub = await reg.pushManager.getSubscription();
    if (sub && !sameKey(sub.options.applicationServerKey, key)) {
      await sub.unsubscribe();   // made with another server key: it would never verify
      sub = null;
    }
    if (!sub) sub = await reg.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: key });
    await call('/javis/push/subscribe', sub.toJSON());
    return 'on';
  } catch (e) {
    console.warn('Javis push: could not subscribe', e);
    return 'error';
  }
}

/** The 开启 button: ask the browser, then subscribe. */
export async function enablePush(): Promise<PushState> {
  if (!pushSupported()) return 'unsupported';
  const perm = await Notification.requestPermission();
  if (perm === 'denied') return 'denied';
  if (perm !== 'granted') return 'off';
  return syncPush();
}

/** On logout: this browser stops getting the account's notices. The server
    row goes with the token we still had; the push service's own unsubscribe
    makes any row left behind answer 410, which drops it on the next send. */
export async function dropPush(token: string | null): Promise<void> {
  if (!pushSupported()) return;
  try {
    const reg = await navigator.serviceWorker.getRegistration('/');
    const sub = await reg?.pushManager.getSubscription();
    if (!sub) return;
    if (token) {
      await call('/javis/push/unsubscribe', { endpoint: sub.endpoint },
                 { Authorization: `Bearer ${token}` }).catch(() => undefined);
    }
    await sub.unsubscribe();
  } catch { /* best effort */ }
}

/** A notification click routed by the service worker to an open window:
    where to go, and which notice (to pin it for rating). */
export function onPushOpen(handler: (path: string, noticeId: number | null) => void): () => void {
  if (typeof navigator === 'undefined' || !('serviceWorker' in navigator)) return () => {};
  const listener = (e: MessageEvent) => {
    const d = e.data as { type?: string; path?: unknown; id?: unknown } | null;
    if (d?.type === 'javis-open' && typeof d.path === 'string' && d.path.startsWith('/') && !d.path.startsWith('//')) {
      handler(d.path, typeof d.id === 'number' && Number.isInteger(d.id) ? d.id : null);
    }
  };
  navigator.serviceWorker.addEventListener('message', listener);
  return () => navigator.serviceWorker.removeEventListener('message', listener);
}
