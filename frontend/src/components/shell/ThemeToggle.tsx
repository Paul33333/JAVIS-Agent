import type { ReactNode } from 'react';
import { useThemeStore, type ThemeMode } from '../../store/themeStore';

const SunIcon = () => (
  <svg className="w-3.5 h-3.5" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
    <circle cx="12" cy="12" r="4" />
    <path d="M12 2v2M12 20v2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M2 12h2M20 12h2M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4" />
  </svg>
);

const MoonIcon = () => (
  <svg className="w-3.5 h-3.5" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
    <path d="M21 12.8A9 9 0 1 1 11.2 3a7 7 0 0 0 9.8 9.8z" />
  </svg>
);

const SystemIcon = () => (
  <svg className="w-3.5 h-3.5" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
    <rect x="2" y="4" width="20" height="13" rx="2" />
    <path d="M8 21h8M12 17v4" />
  </svg>
);

const MODES: { mode: ThemeMode; icon: ReactNode; title: string }[] = [
  { mode: 'light', icon: <SunIcon />, title: '浅色' },
  { mode: 'dark', icon: <MoonIcon />, title: '深色' },
  { mode: 'system', icon: <SystemIcon />, title: '跟随系统' },
];

/** Three-way theme switch: light / dark / follow-OS. */
export default function ThemeToggle() {
  const mode = useThemeStore(s => s.mode);
  const setMode = useThemeStore(s => s.setMode);

  return (
    <div
      className="flex items-center gap-0.5 p-0.5 rounded-lg bg-wash2"
      role="radiogroup"
      aria-label="主题"
    >
      {MODES.map(({ mode: m, icon, title }) => (
        <button
          key={m}
          onClick={() => setMode(m)}
          role="radio"
          aria-checked={mode === m}
          title={title}
          className={`flex items-center justify-center w-6 h-6 rounded-md transition-colors
            ${mode === m
              ? 'bg-raised text-accent'
              : 'text-ink3 hover:text-ink2'
            }`}
        >
          {icon}
        </button>
      ))}
    </div>
  );
}
