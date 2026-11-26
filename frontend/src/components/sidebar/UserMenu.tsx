import { useEffect, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { useMatch, useNavigate } from 'react-router-dom';
import { useChatStore } from '../../store/chatStore';
import { useShareStore } from '../../store/shareStore';
import ThemeToggle from '../shell/ThemeToggle';
import { ChartIcon, ChevronsUpDownIcon, LinkIcon, LogOutIcon, UsersIcon } from '../icons';

const MENU_WIDTH = 224;

/** The account entry at the sidebar's foot: avatar + name, opening a menu with
    account & usage, members (admins), share links, theme and sign-out. `mini`
    is the collapsed rail's avatar-only form, whose menu opens to its right.
    Portaled, because the sidebar clips and a `fixed` child of a transformed
    ancestor would mis-position. */
export default function UserMenu({ mini, onNavigate }: { mini?: boolean; onNavigate?: () => void }) {
  const navigate = useNavigate();
  const currentUser = useChatStore(s => s.currentUser);
  const logout = useChatStore(s => s.logout);
  const openShareManager = useShareStore(s => s.openManager);
  const onAccount = !!useMatch('/account');
  const [open, setOpen] = useState(false);
  const buttonRef = useRef<HTMLButtonElement>(null);
  const panelRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (!open) return;
    const onMouseDown = (e: MouseEvent) => {
      const t = e.target as Node;
      // The button toggles on its own click; closing here too would reopen it.
      if (panelRef.current?.contains(t) || buttonRef.current?.contains(t)) return;
      setOpen(false);
    };
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') { setOpen(false); buttonRef.current?.focus(); return; }
      if (e.key !== 'ArrowDown' && e.key !== 'ArrowUp') return;
      const items = Array.from(panelRef.current?.querySelectorAll<HTMLElement>('[role="menuitem"]') || []);
      if (!items.length) return;
      e.preventDefault();
      const i = items.indexOf(document.activeElement as HTMLElement);
      const next = e.key === 'ArrowDown' ? (i + 1) % items.length : (i - 1 + items.length) % items.length;
      items[next].focus();
    };
    document.addEventListener('mousedown', onMouseDown);
    document.addEventListener('keydown', onKeyDown);
    panelRef.current?.querySelector<HTMLElement>('[role="menuitem"]')?.focus();
    return () => {
      document.removeEventListener('mousedown', onMouseDown);
      document.removeEventListener('keydown', onKeyDown);
    };
  }, [open]);

  const username = currentUser?.username || '…';
  const avatar = (
    <span className="flex-shrink-0 w-7 h-7 rounded-full bg-solid flex items-center justify-center text-[11px] font-semibold text-onsolid select-none">
      {(currentUser?.username || '?')[0].toUpperCase()}
    </span>
  );

  const go = (path: string) => { setOpen(false); navigate(path); onNavigate?.(); };
  const rect = open ? buttonRef.current?.getBoundingClientRect() : undefined;
  const item = 'w-full flex items-center gap-2.5 px-2.5 py-2 rounded-lg text-[13px] text-left text-ink outline-none transition-colors focus:bg-wash hover:bg-wash';
  const icon = 'w-3.5 h-3.5 text-ink3';

  return (
    <>
      <button
        ref={buttonRef}
        onClick={() => setOpen(v => !v)}
        aria-haspopup="menu"
        aria-expanded={open}
        aria-label={`账户菜单：${username}`}
        title={mini ? username : undefined}
        className={mini
          ? 'w-10 h-10 flex items-center justify-center rounded-lg hover:bg-wash transition-colors'
          : `w-full flex items-center gap-2 px-2 py-1.5 rounded-lg transition-colors ${
              open || onAccount
                ? 'bg-wash2'
                : 'hover:bg-wash2'
            }`}
      >
        {avatar}
        {!mini && (
          <>
            <span className="flex-1 min-w-0 truncate text-left text-xs font-medium text-ink2">
              {username}
            </span>
            <ChevronsUpDownIcon className="w-3.5 h-3.5 flex-shrink-0 text-ink3" />
          </>
        )}
      </button>

      {open && rect && createPortal(
        <div
          ref={panelRef}
          role="menu"
          aria-label="账户菜单"
          className="fixed z-[9999] pop p-1.5 animate-fade-in-up"
          style={{
            width: MENU_WIDTH,
            left: Math.min(mini ? rect.right + 8 : rect.left, window.innerWidth - MENU_WIDTH - 8),
            bottom: window.innerHeight - (mini ? rect.bottom : rect.top - 6),
          }}
        >
          <div className="px-2.5 pt-1.5 pb-2 text-xs text-ink2 truncate" title={username}>
            {username}{currentUser?.is_admin ? ' · 管理员' : ''}
          </div>
          <button role="menuitem" className={item} onClick={() => go('/account')}>
            <ChartIcon className={icon} />账户与用量
          </button>
          {currentUser?.is_admin && (
            <button role="menuitem" className={item} onClick={() => go('/account?tab=admin')}>
              <UsersIcon className={icon} />成员
            </button>
          )}
          <button role="menuitem" className={item}
                  onClick={() => { setOpen(false); openShareManager(); onNavigate?.(); }}>
            <LinkIcon className={icon} />已分享的链接
          </button>
          <div className="my-1 border-t border-line" />
          <div className="flex items-center justify-between gap-2 px-2.5 py-1.5">
            <span className="text-[13px] text-ink">主题</span>
            <ThemeToggle />
          </div>
          <div className="my-1 border-t border-line" />
          <button role="menuitem" className={item}
                  onClick={() => { setOpen(false); logout({ clearDrafts: true }); navigate('/login'); onNavigate?.(); }}>
            <LogOutIcon className={icon} />退出登录
          </button>
        </div>,
        document.body,
      )}
    </>
  );
}
