import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { dropPush, enablePush, keyBytes, onPushOpen, pushSupported, syncPush } from './webPush';

const KEY = 'BKj3' + 'A'.repeat(83);            // 87 base64url chars = 65 bytes
const OTHER = 'BOth' + 'B'.repeat(83);

function setup({ permission = 'granted', existing = null as null | { key: string }, enabled = true,
                 secure = true, ask = 'granted' } = {}) {
  const calls: { path: string; body?: unknown; auth?: string }[] = [];
  const unsubscribed: string[] = [];
  const listeners: ((e: MessageEvent) => void)[] = [];
  const makeSub = (key: string) => ({
    endpoint: `https://fcm.googleapis.com/fcm/send/${key.slice(0, 6)}`,
    options: { applicationServerKey: keyBytes(key).buffer },
    toJSON() { return { endpoint: this.endpoint, keys: { p256dh: 'p', auth: 'a' } }; },
    unsubscribe: vi.fn(async function (this: { endpoint: string }) { unsubscribed.push(this.endpoint); return true; }),
  });
  let current = existing ? makeSub(existing.key) : null;
  const pushManager = {
    getSubscription: vi.fn(async () => current),
    subscribe: vi.fn(async (o: { applicationServerKey: Uint8Array }) => {
      current = makeSub(o.applicationServerKey.length === 65 ? KEY : 'x');
      return current;
    }),
  };
  const reg = { pushManager };
  const Notification = { permission, requestPermission: vi.fn(async () => { Notification.permission = ask; return ask; }) };
  vi.stubGlobal('window', { isSecureContext: secure, PushManager: {}, Notification });
  vi.stubGlobal('Notification', Notification);
  vi.stubGlobal('localStorage', { getItem: () => 'tok' });
  vi.stubGlobal('navigator', {
    serviceWorker: {
      register: vi.fn(async () => reg),
      getRegistration: vi.fn(async () => reg),
      addEventListener: (_: string, l: (e: MessageEvent) => void) => listeners.push(l),
      removeEventListener: (_: string, l: (e: MessageEvent) => void) => listeners.splice(listeners.indexOf(l), 1),
    },
  });
  vi.stubGlobal('fetch', vi.fn(async (url: string, init: RequestInit = {}) => {
    const path = url.replace(/^\/api/, '');
    calls.push({ path, body: init.body ? JSON.parse(String(init.body)) : undefined,
                 auth: (init.headers as Record<string, string>)?.Authorization });
    const json = path === '/javis/push/key' ? { enabled, public_key: enabled ? KEY : null, devices: 0 } : { ok: true };
    return { ok: true, status: 200, json: async () => json } as Response;
  }));
  return { calls, unsubscribed, pushManager, Notification, listeners };
}

describe('webPush', () => {
  beforeEach(() => vi.spyOn(console, 'warn').mockImplementation(() => {}));
  afterEach(() => { vi.unstubAllGlobals(); vi.restoreAllMocks(); });

  it('decodes the server key to the 65 raw bytes', () => {
    const b = keyBytes(KEY);
    expect(b.length).toBe(65);
    expect(Array.from(keyBytes('AQID'))).toEqual([1, 2, 3]);
    expect(Array.from(keyBytes('-_8'))).toEqual([251, 255]);
  });

  it('needs a secure context, a service worker and the Push API', () => {
    setup({ secure: false });
    expect(pushSupported()).toBe(false);
    setup();
    expect(pushSupported()).toBe(true);
  });

  it('never asks on load: no permission means off, no subscription', async () => {
    const { calls, pushManager } = setup({ permission: 'default' });
    expect(await syncPush()).toBe('off');
    expect(pushManager.subscribe).not.toHaveBeenCalled();
    expect(calls).toEqual([]);
    setup({ permission: 'denied' });
    expect(await syncPush()).toBe('denied');
  });

  it('subscribes with the server key and hands the subscription over', async () => {
    const { calls, pushManager } = setup();
    expect(await syncPush()).toBe('on');
    expect(pushManager.subscribe).toHaveBeenCalledWith(expect.objectContaining({ userVisibleOnly: true }));
    expect(calls.map(c => c.path)).toEqual(['/javis/push/key', '/javis/push/subscribe']);
    expect(calls[1].body).toMatchObject({ keys: { p256dh: 'p', auth: 'a' } });
  });

  it('re-sends an existing subscription, and replaces one made with another key', async () => {
    let s = setup({ existing: { key: KEY } });
    expect(await syncPush()).toBe('on');
    expect(s.pushManager.subscribe).not.toHaveBeenCalled();
    expect(s.calls.map(c => c.path)).toContain('/javis/push/subscribe');
    s = setup({ existing: { key: OTHER } });
    expect(await syncPush()).toBe('on');
    expect(s.unsubscribed).toHaveLength(1);
    expect(s.pushManager.subscribe).toHaveBeenCalled();
  });

  it('says so when the server has push off', async () => {
    const { pushManager } = setup({ enabled: false });
    expect(await syncPush()).toBe('disabled');
    expect(pushManager.subscribe).not.toHaveBeenCalled();
  });

  it('the button asks first', async () => {
    const s = setup({ permission: 'default', ask: 'granted' });
    expect(await enablePush()).toBe('on');
    expect(s.Notification.requestPermission).toHaveBeenCalled();
    setup({ permission: 'default', ask: 'denied' });
    expect(await enablePush()).toBe('denied');
  });

  it('logout drops the row with the old token and unsubscribes', async () => {
    const s = setup({ existing: { key: KEY } });
    await dropPush('old-token');
    expect(s.calls).toEqual([{ path: '/javis/push/unsubscribe', body: { endpoint: expect.stringContaining('fcm') }, auth: 'Bearer old-token' }]);
    expect(s.unsubscribed).toHaveLength(1);
  });

  it('routes only same-origin paths from the service worker', () => {
    const s = setup();
    const seen: [string, number | null][] = [];
    const off = onPushOpen((p, id) => seen.push([p, id]));
    const send = (data: unknown) => s.listeners.forEach(l => l({ data } as MessageEvent));
    send({ type: 'javis-open', path: '/chat/abc', id: 7 });
    send({ type: 'javis-open', path: '/chat/def', id: '7; drop' });
    send({ type: 'javis-open', path: '//evil.example/x' });
    send({ type: 'javis-open', path: 'https://evil.example/' });
    send({ type: 'other', path: '/x' });
    expect(seen).toEqual([['/chat/abc', 7], ['/chat/def', null]]);
    off();
    expect(s.listeners).toHaveLength(0);
  });
});
