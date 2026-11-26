/*
 * Javis service worker (javis.md §P3.23): Web Push notices.
 *
 * The backend posts every dra-notify notice, encrypted, to this browser's
 * push service, which wakes this worker even with no Javis tab open.
 * - push: if a Javis window has the focus, its toast already shows the
 *   notice, so nothing more. (Chrome lets a push go unshown only while one
 *   is in front.) Otherwise a system notification, one per notice (tag).
 * - notificationclick: focus a Javis window and route it to the notice's
 *   conversation (postMessage → react-router, no reload), else open one;
 *   either way the page pins the notice so it can be rated (§P3.24).
 * Plain JS on purpose: served as-is at /sw.js by the dev server and the build.
 */
const UA = self.navigator.userAgent || '';
const WEBKIT = /Safari\//.test(UA) && !/Chrome\/|Chromium\/|Edg\/|Firefox\//.test(UA);

self.addEventListener('install', () => self.skipWaiting());
self.addEventListener('activate', event => event.waitUntil(self.clients.claim()));

/** Same-origin paths only: the payload names where the notice leads. */
function safePath(url) {
  try {
    const u = new URL(url || '/', self.location.origin);
    return u.origin === self.location.origin ? u.pathname + u.search + u.hash : '/';
  } catch (e) {
    return '/';
  }
}

self.addEventListener('push', event => {
  let data = {};
  try { data = event.data ? event.data.json() : {}; } catch (e) { data = { body: event.data ? event.data.text() : '' }; }
  event.waitUntil((async () => {
    const windows = await self.clients.matchAll({ type: 'window', includeUncontrolled: true });
    // Safari / iOS revoke a subscription after silent pushes: there, every
    // push is shown, focused or not (the tag keeps it to one per notice).
    if (!WEBKIT && windows.some(w => w.focused)) return;
    await self.registration.showNotification(data.title || 'Javis', {
      body: data.body || '',
      tag: data.id != null ? `javis-${data.id}` : 'javis',
      icon: '/javis-192.png',
      data: { path: safePath(data.url), id: Number.isInteger(data.id) ? data.id : null },
    });
  })());
});

self.addEventListener('notificationclick', event => {
  event.notification.close();
  const data = event.notification.data || {};
  const path = safePath(data.path);
  const id = Number.isInteger(data.id) ? data.id : null;
  event.waitUntil((async () => {
    const windows = await self.clients.matchAll({ type: 'window', includeUncontrolled: true });
    const win = windows.find(w => w.visibilityState === 'visible') || windows[0];
    if (win) {
      await win.focus();
      win.postMessage({ type: 'javis-open', path, id });
      return;
    }
    // A new window: the page pins the notice from ?notice=ID so it can be
    // rated (javis.md §P3.24).
    await self.clients.openWindow(id != null ? `${path}${path.includes('?') ? '&' : '?'}notice=${id}` : path);
  })());
});
