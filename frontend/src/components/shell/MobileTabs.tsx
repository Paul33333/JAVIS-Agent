/**
 * Phones: the places as a bar under the thumb. 对话 opens the list drawer
 * (the list is the section), 更多 holds the rest. Hidden while something is
 * being typed (index.css): the keyboard needs the room.
 */
import { useState } from 'react';
import { createPortal } from 'react-dom';
import { useNavigate } from 'react-router-dom';
import { useResponsiveContext } from '../../contexts/ResponsiveContext';
import { useChatStore } from '../../store/chatStore';
import { useShareStore } from '../../store/shareStore';
import ThemeToggle from './ThemeToggle';
import { LinkIcon, LogOutIcon, MoreHorizontalIcon, SearchIcon, SunIcon, UserIcon } from '../icons';
import { useSection } from './sections';
import { PlaceBadge, usePlaces } from './Rail';
import { usePaletteStore } from './paletteStore';

export default function MobileTabs() {
  const navigate = useNavigate();
  const section = useSection();
  const { setMobileSidebarOpen } = useResponsiveContext();
  const { main, tools } = usePlaces();
  const [more, setMore] = useState(false);
  const go = (to: string) => { setMore(false); navigate(to); };
  const inMore = tools.some(t => t.key === section) || section === 'account';
  const tab = (on: boolean) => `flex-1 flex flex-col items-center justify-center gap-0.5 h-[52px] ${on ? 'text-ink' : 'text-ink3'}`;
  return (
    <>
      <nav aria-label="主导航" className="mobile-tabs md:hidden flex-shrink-0 flex bg-panel border-t border-line pb-[env(safe-area-inset-bottom)]">
        {main.map(p => (
          <button key={p.key} aria-label={p.title} aria-current={section === p.key ? 'page' : undefined}
                  onClick={() => (p.key === 'chat' ? setMobileSidebarOpen(true) : go(p.to))} className={tab(section === p.key)}>
            <span className="relative h-6 flex items-center">{p.icon}<PlaceBadge badge={p.badge} low={p.badgeLow} /></span>
            <span className="text-[11px]">{p.label}</span>
          </button>
        ))}
        <button onClick={() => setMore(true)} aria-haspopup="menu" aria-expanded={more} className={tab(inMore)}>
          <span className="h-6 flex items-center"><MoreHorizontalIcon className="w-[19px] h-[19px]" /></span>
          <span className="text-[11px]">更多</span>
        </button>
      </nav>
      {more && createPortal(
        <div className="md:hidden fixed inset-0 z-50 flex items-end bg-black/40 animate-fade-in" onClick={() => setMore(false)}>
          <div role="menu" className="w-full bg-raised rounded-t-2xl max-h-[88dvh] overflow-y-auto p-3 pb-[calc(12px+env(safe-area-inset-bottom))] animate-slide-up" onClick={e => e.stopPropagation()}>
            <div className="mx-auto mb-2 w-9 h-1 rounded-full bg-line2" />
            <button role="menuitem" className="w-full flex items-center gap-3 px-3 h-12 rounded-xl text-[15px] hover:bg-wash"
                    onClick={() => { setMore(false); usePaletteStore.getState().open(); }}>
              <SearchIcon className="w-5 h-5 text-ink3" />搜索
            </button>
            {tools.map(p => (
              <button key={p.key} role="menuitem" onClick={() => go(p.to)}
                      className="w-full flex items-center gap-3 px-3 h-12 rounded-xl text-[15px] hover:bg-wash">
                <span className="text-ink3">{p.icon}</span>{p.title}
              </button>
            ))}
            <button role="menuitem" className="w-full flex items-center gap-3 px-3 h-12 rounded-xl text-[15px] hover:bg-wash" onClick={() => go('/account')}>
              <UserIcon className="w-5 h-5 text-ink3" />账户与用量
            </button>
            <button role="menuitem" className="w-full flex items-center gap-3 px-3 h-12 rounded-xl text-[15px] hover:bg-wash"
                    onClick={() => { setMore(false); useShareStore.getState().openManager(); }}>
              <LinkIcon className="w-5 h-5 text-ink3" />已分享的链接
            </button>
            <div className="flex items-center gap-3 px-3 h-12 text-[15px]">
              <SunIcon className="w-5 h-5 text-ink3" /><span className="flex-1">主题</span><ThemeToggle />
            </div>
            <button role="menuitem" className="w-full flex items-center gap-3 px-3 h-12 rounded-xl text-[15px] hover:bg-wash"
                    onClick={() => { setMore(false); useChatStore.getState().logout({ clearDrafts: true }); navigate('/login'); }}>
              <LogOutIcon className="w-5 h-5 text-ink3" />退出登录
            </button>
          </div>
        </div>,
        document.body,
      )}
    </>
  );
}
