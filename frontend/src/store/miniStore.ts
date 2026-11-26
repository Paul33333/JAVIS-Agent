/**
 * The Javis mini window (javis.md §P3.33): a Document Picture-in-Picture
 * window, always on top, drawn by `JavisMini` through a portal. The browser
 * opens it only on a click, allows one, and closes it with the page that
 * opened it (a reload too) — so nothing is remembered and nothing reopens.
 */
import { create } from 'zustand';

interface PipApi { requestWindow(o: { width: number; height: number }): Promise<Window> }

const pipApi = (): PipApi | undefined =>
  (globalThis as { documentPictureInPicture?: PipApi }).documentPictureInPicture;

/** Chrome / Edge 116+, Firefox 151+; no Safari, no phones. */
export const miniSupported = () => !!pipApi();

const SIZE = { width: 340, height: 200 };

interface MiniState {
  win: Window | null;
  open: () => Promise<void>;
  close: () => void;
}

/** Styles and theme of the page, kept in step in the mini window. */
function dress(w: Window): void {
  document.head.querySelectorAll('link[rel="stylesheet"], style')
    .forEach(n => w.document.head.appendChild(w.document.importNode(n, true)));
  w.document.title = 'Javis';
  w.document.documentElement.lang = document.documentElement.lang;
  const theme = () => { w.document.documentElement.className = document.documentElement.className; };
  theme();
  const watch = new MutationObserver(theme);
  watch.observe(document.documentElement, { attributes: true, attributeFilter: ['class'] });
  w.addEventListener('pagehide', () => watch.disconnect());
}

export const useMiniStore = create<MiniState>((set, get) => ({
  win: null,
  open: async () => {
    const api = pipApi();
    if (!api || get().win) return;
    try {
      const w = await api.requestWindow(SIZE);
      dress(w);
      w.addEventListener('pagehide', () => { if (get().win === w) set({ win: null }); });
      set({ win: w });
    } catch (e) {
      console.warn('Javis mini window:', e);   // no user gesture, or the browser refused
    }
  },
  close: () => {
    get().win?.close();
    set({ win: null });
  },
}));
