import { useChatStore } from '../../store/chatStore';
import { MonitorIcon } from '../icons';

/** The virtual desktop's live picture, while a turn drives it. */
export default function DesktopButton() {
  const desktopStreamUrl = useChatStore(s => s.desktopStreamUrl);
  const desktopOpen = useChatStore(s => s.desktopOpen);
  const previewFile = useChatStore(s => s.previewFile);
  const toggleDesktop = useChatStore(s => s.toggleDesktop);
  if (!desktopStreamUrl) return null;
  const visible = desktopOpen && !previewFile;
  return (
    <button onClick={toggleDesktop} title="查看虚拟桌面实时画面（只读）" aria-pressed={visible}
            className="icon-btn hit w-auto px-2 gap-1.5 text-[13px]">
      <MonitorIcon className="w-[17px] h-[17px]" />桌面
      <span className="w-1.5 h-1.5 rounded-full bg-ok animate-pulse-dot" />
    </button>
  );
}
