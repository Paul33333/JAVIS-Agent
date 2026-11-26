import { useState, useEffect, useRef, useContext } from 'react';
import { THINKING_EFFORT_LABELS } from '../../types';
import { useChatStore } from '../../store/chatStore';
import { effectiveEffort } from '../../store/chat/streamSlice';
import { CheckIcon } from '../icons';
import { ComposerSizeContext } from './composerSize';

const EFFORT_HINTS: Record<string, string> = {
  low: '快速 · 思考最省',
  medium: '均衡',
  high: '思考更深',
  xhigh: '思考最深 · 最慢',
};

const label = (e: string) => THINKING_EFFORT_LABELS[e] ?? e;

/** Reasoning-depth picker. Renders nothing for a model without the knob
    (e.g. deepseek-flash) — the levels come from /api/model-info. */
export default function ThinkingBadge() {
  const models = useChatStore(s => s.models);
  const selectedModel = useChatStore(s => s.selectedModel);
  const picked = useChatStore(s => s.thinkingEffort);
  const setThinkingEffort = useChatStore(s => s.setThinkingEffort);
  const isStreaming = useChatStore(s => s.isStreaming);
  const size = useContext(ComposerSizeContext);
  const [open, setOpen] = useState(false);
  const containerRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (!open) return;
    const handler = (e: MouseEvent) => {
      if (containerRef.current && !containerRef.current.contains(e.target as Node)) {
        setOpen(false);
      }
    };
    document.addEventListener('mousedown', handler);
    return () => document.removeEventListener('mousedown', handler);
  }, [open]);

  const info = models.find(m => m.name === selectedModel);
  const thinkingEffort = effectiveEffort(models, selectedModel, picked);
  if (!info || !thinkingEffort) return null;

  return (
    <div ref={containerRef} className="relative flex-shrink-0">
      <button
        onClick={() => !isStreaming && setOpen(!open)}
        disabled={isStreaming}
        title="思考强度"
        className="flex items-center gap-1 h-8 px-2 rounded-lg
          text-[13px] text-ink3 hover:bg-wash hover:text-ink
          disabled:opacity-50 disabled:cursor-not-allowed transition-colors"
      >
        <span className="whitespace-nowrap">{size === 'full' ? '思考 ' : ''}{label(thinkingEffort)}</span>
      </button>
      {open && (
        <div className="absolute bottom-full mb-1 right-0 pop p-1 min-w-[170px] z-50">
          <div className="px-3 py-1.5 text-xs text-ink3">思考强度</div>
          {info.reasoning_efforts.map(e => (
            <button
              key={e}
              onClick={() => { setThinkingEffort(e); setOpen(false); }}
              className={`w-full flex items-center gap-2 px-3 py-2 rounded-lg text-[13px] transition-colors
                ${e === thinkingEffort
                  ? 'bg-wash text-ink font-medium'
                  : 'text-ink2 hover:bg-wash'}`}
            >
              <span className="flex-1 text-left">
                {label(e)}
                <span className="block text-xs font-normal text-ink3">
                  {EFFORT_HINTS[e] ?? ''}{e === info.default_reasoning_effort ? ' · 默认' : ''}
                </span>
              </span>
              {e === thinkingEffort && <CheckIcon className="w-3.5 h-3.5 flex-shrink-0" />}
            </button>
          ))}
        </div>
      )}
    </div>
  );
}
