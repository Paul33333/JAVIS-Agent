/** Where the owner is: the rail, the mobile tabs and the list panel agree on it. */
import { useLocation } from 'react-router-dom';
import { useChatStore } from '../../store/chatStore';
import { useMainlineForLayout } from '../../store/javisStore';

export type Section = 'home' | 'back' | 'schedule' | 'chat' | 'memory' | 'skills' | 'connectors' | 'account';

export function useSection(): Section {
  const { pathname } = useLocation();
  const mainlineId = useMainlineForLayout();
  const chatId = pathname.startsWith('/chat/') ? pathname.slice('/chat/'.length) : null;
  const isTask = useChatStore(s => !!chatId && !!s.conversations.find(c => c.id === chatId)?.javis_task_id);
  if (chatId) return chatId === mainlineId ? 'home' : isTask ? 'back' : 'chat';
  if (pathname.startsWith('/javis')) return 'back';
  if (pathname.startsWith('/tasks')) return 'schedule';
  if (pathname.startsWith('/memory')) return 'memory';
  if (pathname.startsWith('/skills')) return 'skills';
  if (pathname.startsWith('/connectors')) return 'connectors';
  if (pathname.startsWith('/account')) return 'account';
  return 'chat';
}
