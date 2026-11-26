import { miniSupported, useMiniStore } from '../../store/miniStore';
import { PipIcon } from '../icons';

/** The mini window's switch. Nothing where the browser has no Document
    Picture-in-Picture. */
export default function JavisMiniToggle() {
  const open = useMiniStore(s => !!s.win);
  if (!miniSupported()) return null;
  const label = open ? '收起小窗' : '小窗：置顶显示 Javis 在做什么';
  return (
    <button onClick={() => (open ? useMiniStore.getState().close() : useMiniStore.getState().open())}
            title={label} aria-label={label} aria-pressed={open} data-testid="javis-mini-toggle"
            className="icon-btn hit hidden md:inline-flex">
      <PipIcon className="w-[17px] h-[17px]" />
    </button>
  );
}
