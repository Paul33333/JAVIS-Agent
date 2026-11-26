import type { ReactNode } from 'react';

/** The head of every page that is not a conversation. */
export default function PageHeader({ title, note, actions, children }: {
  title: ReactNode;
  /** One or two lines: what this page is for. */
  note?: ReactNode;
  actions?: ReactNode;
  /** Tabs, filters. */
  children?: ReactNode;
}) {
  return (
    <header className="pt-7 md:pt-12 mb-6 md:mb-8">
      <div className="flex items-start justify-between gap-x-8 gap-y-4 flex-wrap md:flex-nowrap">
        <div className="min-w-0 max-w-[60ch]">
          <h1 className="text-[22px] md:text-[26px] font-semibold tracking-tight text-ink leading-tight">{title}</h1>
          {note && <p className="mt-1.5 text-[13px] leading-relaxed text-ink2">{note}</p>}
        </div>
        {actions && <div className="flex items-center gap-2 flex-shrink-0">{actions}</div>}
      </div>
      {children && <div className="mt-5">{children}</div>}
    </header>
  );
}

/** A scrolling page with the shared column. */
export function Page({ children, wide }: { children: ReactNode; wide?: boolean }) {
  return (
    <div className="flex-1 min-w-0 overflow-y-auto scrollbar-thin">
      <div className={`page-col pb-16 ${wide ? 'max-w-[1080px]' : ''}`}>{children}</div>
    </div>
  );
}

/** Tabs as words on a hairline. */
export function Tabs<T extends string>({ tabs, value, onChange }: {
  tabs: [T, ReactNode][]; value: T; onChange: (t: T) => void;
}) {
  return (
    <div role="tablist" className="flex gap-6 border-b border-line overflow-x-auto [scrollbar-width:none]">
      {tabs.map(([key, label]) => (
        <button key={key} role="tab" aria-selected={value === key} onClick={() => onChange(key)}
                className={`relative pb-2.5 text-sm whitespace-nowrap transition-colors ${
                  value === key ? 'text-ink font-semibold after:absolute after:inset-x-0 after:-bottom-px after:h-[2px] after:bg-ink' : 'text-ink3 hover:text-ink'}`}>
          {label}
        </button>
      ))}
    </div>
  );
}
