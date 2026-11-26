import { useState, useEffect, useRef, useContext } from 'react';
import { ComposerSizeContext } from './composerSize';
import { useChatStore } from '../../store/chatStore';

export default function ModelBadge() {
  const models = useChatStore(s => s.models);
  const selectedModel = useChatStore(s => s.selectedModel);
  const setModel = useChatStore(s => s.setModel);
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

  const displayName = selectedModel.split('/').pop() || selectedModel;
  // Nothing to pick from until /api/model-info answers.
  if (models.length === 0) return null;
  // The narrowest phones: the model is the deployment's choice anyway.
  if (size === 'tiny') return null;

  return (
    <div ref={containerRef} className="relative min-w-0">
      <button
        onClick={() => !isStreaming && setOpen(!open)}
        disabled={isStreaming}
        title={displayName}
        className="max-w-full flex items-center gap-1 h-8 px-2 rounded-lg
          text-[13px] text-ink3 hover:bg-wash hover:text-ink
          disabled:opacity-50 disabled:cursor-not-allowed transition-colors"
      >
        <span className={`truncate ${size === 'compact' ? 'max-w-[56px]' : 'max-w-[100px]'}`}>{displayName}</span>
      </button>
      {open && (
        <div className="absolute bottom-full mb-1 right-0 pop p-1 min-w-[200px] z-50">
          {models.map(({ name: m }) => (
            <button
              key={m}
              onClick={() => { setModel(m); setOpen(false); }}
              className={`w-full text-left px-3 py-2 rounded-lg text-[13px] transition-colors
                ${m === selectedModel
                  ? 'bg-wash text-ink font-medium'
                  : 'text-ink2 hover:bg-wash'}`}
            >
              {m}
            </button>
          ))}
        </div>
      )}
    </div>
  );
}
