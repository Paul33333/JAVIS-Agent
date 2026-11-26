import { create } from 'zustand';

export type ThemeMode = 'light' | 'dark' | 'system';

const STORAGE_KEY = 'dra-theme';

function readStored(): ThemeMode {
  try {
    const v = localStorage.getItem(STORAGE_KEY);
    if (v === 'light' || v === 'dark' || v === 'system') return v;
  } catch { /* private mode */ }
  // Keep in sync with the pre-paint script in index.html.
  return 'system';
}

function prefersDark(): boolean {
  return typeof window !== 'undefined'
    && window.matchMedia('(prefers-color-scheme: dark)').matches;
}

export function resolveTheme(mode: ThemeMode): 'light' | 'dark' {
  return mode === 'system' ? (prefersDark() ? 'dark' : 'light') : mode;
}

/** The `dark` class on <html> is what the colour roles in index.css key off. */
function applyTheme(mode: ThemeMode): void {
  document.documentElement.classList.toggle('dark', resolveTheme(mode) === 'dark');
}

interface ThemeState {
  mode: ThemeMode;
  setMode: (mode: ThemeMode) => void;
  /** Subscribes to OS theme changes; returns an unsubscribe fn. */
  init: () => () => void;
}

export const useThemeStore = create<ThemeState>((set, get) => ({
  mode: readStored(),

  setMode: (mode: ThemeMode) => {
    try { localStorage.setItem(STORAGE_KEY, mode); } catch { /* private mode */ }
    applyTheme(mode);
    set({ mode });
  },

  init: () => {
    applyTheme(get().mode);

    const mq = window.matchMedia('(prefers-color-scheme: dark)');
    const onChange = () => {
      if (get().mode === 'system') applyTheme('system');
    };
    mq.addEventListener('change', onChange);
    return () => mq.removeEventListener('change', onChange);
  },
}));
