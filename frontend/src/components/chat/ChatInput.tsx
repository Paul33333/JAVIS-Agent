import { useState, useRef, useEffect, useCallback, useMemo } from 'react';
import { Link } from 'react-router-dom';
import { composerKey, useChatStore } from '../../store/chatStore';
import ContextRing from './ContextRing';
import { ComposerSizeContext, type ComposerSize } from './composerSize';
import { pickableSkills, useSkillStore, type Skill } from '../../store/skillStore';
import { useJavisStore } from '../../store/javisStore';
import { PaperclipIcon, ArrowUpIcon, StopIcon, XIcon, FileTypeIcon, PuzzleIcon, PencilIcon } from '../icons';

interface ChatInputProps {
  onSend: (message: string) => void;
  onStop: () => void;
  isStreaming: boolean;
  disabled: boolean;
  /** While a turn runs, sending goes to the RUNNING agent instead (mid-run
      steering). Resolves false when the run could not take it. */
  onSteer?: (message: string) => Promise<boolean>;
  /** Slot for model selector badge, rendered between file button and send */
  modelBadge?: React.ReactNode;
}

/** Format file size for display */
function fmtSize(bytes: number): string {
  if (bytes < 1024) return `${bytes}B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)}KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)}MB`;
}

/** Staged-file chip: images preview as a thumbnail (the agent will SEE them),
 *  everything else keeps the extension-colored icon. Object URL lifecycle is
 *  tied to the chip's mount (revoke on remove/unmount/re-stage). */
function PendingThumb({ file }: { file: File }) {
  const [url, setUrl] = useState<string | null>(null);
  useEffect(() => {
    if (!file.type.startsWith('image/')) { setUrl(null); return; }
    const u = URL.createObjectURL(file);
    setUrl(u);
    return () => URL.revokeObjectURL(u);
  }, [file]);
  return url
    ? <img src={url} alt={file.name} className="h-8 w-8 rounded object-cover flex-shrink-0" />
    : <FileTypeIcon name={file.name} className="w-3.5 h-3.5" />;
}

/** `/query` typed as the whole input opens the skill picker. */
const SLASH_RE = /^\/([a-z0-9-]*)$/;

/** The skill picker above the composer: `/` + a name prefix, or the 技能
 *  button. Picked skills become chips; their SKILL.md rides the next message. */
function SkillMenu({ query, active, items, onPick, onHover }: {
  query: string; active: number; items: Skill[];
  onPick: (s: Skill) => void; onHover: (i: number) => void;
}) {
  const loaded = useSkillStore(s => s.loaded);
  return (
    <div role="listbox" aria-label="选择技能"
         className="absolute left-0 right-0 bottom-full mb-2 z-20 text-left pop overflow-hidden">
      <div className="px-3 py-1.5 text-xs text-ink3 border-b border-line flex items-center gap-2">
        <span className="flex-1">指定这一轮使用的技能{query && <> · 匹配「{query}」</>}</span>
        <span className="hidden md:inline">↑↓ 选择 · Enter 确定 · Esc 关闭</span>
      </div>
      {!loaded ? (
        <p className="px-3 py-3 text-xs text-ink3">加载中…</p>
      ) : items.length === 0 ? (
        <p className="px-3 py-3 text-xs text-ink3">
          {query ? '没有匹配的技能。' : '还没有可用的技能。'}
          <Link to="/skills" className="ml-1 text-accent hover:underline">管理技能</Link>
        </p>
      ) : (
        <ul className="max-h-64 overflow-y-auto py-1">
          {items.map((s, i) => (
            <li key={s.id} role="option" aria-selected={i === active}>
              <button type="button" onMouseDown={e => { e.preventDefault(); onPick(s); }}
                      onMouseEnter={() => onHover(i)}
                      className={`w-full text-left px-3 py-1.5 flex items-baseline gap-2 ${
                        i === active ? 'bg-wash' : ''}`}>
                <span className="font-mono text-[13px] text-ink flex-shrink-0">{s.name}</span>
                {!s.enabled && <span className="text-xs text-ink3 flex-shrink-0">未启用</span>}
                <span className="text-xs text-ink3 truncate">{s.description}</span>
              </button>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

/** Below these the badges go compact (short model name, 思考 level only),
    then the model badge goes. */
const TOOLBAR_COMPACT_PX = 400;
const TOOLBAR_TINY_PX = 280;

export default function ChatInput({ onSend, onStop, isStreaming, disabled, onSteer, modelBadge }: ChatInputProps) {
  // In the store, not here: this component is unmounted by leaving the page and
  // remounted whenever the transcript goes empty (see composerDrafts.ts).
  const value = useChatStore(s => s.composerText);
  const setValue = useChatStore(s => s.setComposerText);
  // The Javis main line talks to Javis, not to a research assistant.
  const mainlineId = useJavisStore(s => s.mainlineId);
  const currentConversationId = useChatStore(s => s.currentConversationId);
  const onMainline = mainlineId !== null && mainlineId === currentConversationId;
  const [steering, setSteering] = useState(false);
  const [steerError, setSteerError] = useState<string | null>(null);
  const textareaRef = useRef<HTMLTextAreaElement>(null);
  const fileInputRef = useRef<HTMLInputElement>(null);
  // How much room the toolbar has: the composer narrows with a side panel
  // open (the tool panel auto-opens on every run) and on phones, and a run
  // adds the context ring + stop button. Measured on the toolbar itself (a
  // viewport breakpoint cannot see the panel): first the keyboard hint goes,
  // then the 文件 / 技能 labels. They used to break into vertical two-line
  // stacks instead (at 1440 wide, 2026-11-12).
  const toolbarRef = useRef<HTMLDivElement>(null);
  const [toolbarWidth, setToolbarWidth] = useState(Infinity);
  useEffect(() => {
    const el = toolbarRef.current;
    if (!el || typeof ResizeObserver === 'undefined') return;
    const ro = new ResizeObserver(entries => setToolbarWidth(entries[0].contentRect.width));
    ro.observe(el);
    return () => ro.disconnect();
  }, []);
  // The badges shrink next (the toolbar's content box is 324px at 390 wide,
  // 294 at 360, 254 at 320): with full-size badges the send / stop button
  // was pushed out of the composer, fully invisible at 360 (2026-11-12).
  const size: ComposerSize = toolbarWidth < TOOLBAR_TINY_PX ? 'tiny'
    : toolbarWidth < TOOLBAR_COMPACT_PX ? 'compact' : 'full';
  const [dragOver, setDragOver] = useState(false);
  const dragCounterRef = useRef(0);

  const pendingFiles = useChatStore(s => s.pendingFiles);
  const setPendingFiles = useChatStore(s => s.setPendingFiles);
  const composerDraft = useChatStore(s => s.composerDraft);
  const pendingSkills = useChatStore(s => s.pendingSkills);
  const setPendingSkills = useChatStore(s => s.setPendingSkills);
  // 编辑 on a user message: a banner says what sending will do, 取消 restores
  // the composer, and the replaced turn's attachments ride along as chips.
  const composerEdit = useChatStore(s => s.composerEdit);
  const keptFiles = composerEdit?.replace ? Object.keys(composerEdit.keepFiles) : [];

  const totalFiles = pendingFiles.length;

  // ── Skill picker ───────────────────────────────────────────

  const builtinSkills = useSkillStore(s => s.builtin);
  const mySkills = useSkillStore(s => s.mine);
  const skillsLoaded = useSkillStore(s => s.loaded);
  const invokeMax = useSkillStore(s => s.limits?.invoke_max ?? 3);
  const [menuOpen, setMenuOpen] = useState(false);   // opened by the 技能 button
  const [menuIndex, setMenuIndex] = useState(0);
  const slash = value.match(SLASH_RE);
  const query = slash ? slash[1] : '';
  const showMenu = menuOpen || !!slash;

  // Loaded with the composer (once per session), not when the menu opens: a
  // quick "/name" + Enter would otherwise land on an empty, still-loading list.
  useEffect(() => {
    if (!skillsLoaded) useSkillStore.getState().fetch();
  }, [skillsLoaded]);

  const menuItems = useMemo(() => {
    if (!showMenu) return [];
    return pickableSkills(builtinSkills, mySkills)
      .filter(s => !pendingSkills.includes(s.name))
      .filter(s => !query || s.name.includes(query));
  }, [showMenu, builtinSkills, mySkills, pendingSkills, query]);

  useEffect(() => { setMenuIndex(0); }, [query, menuOpen]);

  const closeMenu = useCallback(() => {
    setMenuOpen(false);
    if (SLASH_RE.test(value)) setValue('');
  }, [value, setValue]);

  const pickSkill = useCallback((s: Skill) => {
    if (pendingSkills.length < invokeMax) setPendingSkills([...pendingSkills, s.name]);
    setMenuOpen(false);
    if (SLASH_RE.test(value)) setValue('');
    textareaRef.current?.focus();
  }, [pendingSkills, invokeMax, setPendingSkills, value, setValue]);

  // "Edit" on a user message loads its text here for tweaking and resending.
  useEffect(() => {
    if (composerDraft != null) {
      setValue(composerDraft);
      useChatStore.getState().setComposerDraft(null);
      textareaRef.current?.focus();
    }
  }, [composerDraft, setValue]);

  const autoResize = useCallback(() => {
    const el = textareaRef.current;
    if (!el) return;
    el.style.height = 'auto';
    el.style.height = Math.min(el.scrollHeight, 200) + 'px';
  }, []);

  useEffect(() => { autoResize(); }, [value, autoResize]);

  // A restored draft is continued from its end, not typed in front of.
  useEffect(() => {
    const el = textareaRef.current;
    el?.setSelectionRange(el.value.length, el.value.length);
  }, []);

  useEffect(() => {
    // Not on a touch screen: focus there means the keyboard, and the tab bar
    // gives way to it (index.css .mobile-tabs).
    if (!isStreaming && !window.matchMedia('(pointer: coarse)').matches) textareaRef.current?.focus();
    setSteerError(null);
  }, [isStreaming]);

  // ── File handling ──────────────────────────────────────────

  const addFiles = useCallback((files: File[]) => {
    if (files.length === 0) return;
    setPendingFiles([...pendingFiles, ...files]);
  }, [pendingFiles, setPendingFiles]);

  const removeFile = useCallback((idx: number) => {
    setPendingFiles(pendingFiles.filter((_, i) => i !== idx));
  }, [pendingFiles, setPendingFiles]);

  const handleFileChange = (e: React.ChangeEvent<HTMLInputElement>) => {
    addFiles(Array.from(e.target.files || []));
    e.target.value = '';
  };

  // ── Paste-to-upload ────────────────────────────────────────

  const handlePaste = useCallback((e: React.ClipboardEvent) => {
    const items = e.clipboardData?.items;
    if (!items) return;
    const files: File[] = [];
    for (let i = 0; i < items.length; i++) {
      if (items[i].kind === 'file') {
        const file = items[i].getAsFile();
        if (file) files.push(file);
      }
    }
    if (files.length > 0) {
      e.preventDefault(); // Don't insert file name as text
      addFiles(files);
    }
  }, [addFiles]);

  // ── Drag & drop on the textarea ────────────────────────────

  const handleDragOver = useCallback((e: React.DragEvent) => {
    e.preventDefault();
    e.stopPropagation();
    e.dataTransfer.dropEffect = 'copy';
  }, []);

  const handleDragEnter = useCallback((e: React.DragEvent) => {
    e.preventDefault();
    e.stopPropagation();
    dragCounterRef.current++;
    if (e.dataTransfer.types.includes('Files')) {
      setDragOver(true);
    }
  }, []);

  const handleDragLeave = useCallback((e: React.DragEvent) => {
    e.preventDefault();
    e.stopPropagation();
    dragCounterRef.current--;
    if (dragCounterRef.current <= 0) {
      dragCounterRef.current = 0;
      setDragOver(false);
    }
  }, []);

  const handleDrop = useCallback((e: React.DragEvent) => {
    e.preventDefault();
    e.stopPropagation();
    dragCounterRef.current = 0;
    setDragOver(false);
    const files = Array.from(e.dataTransfer.files);
    if (files.length > 0) addFiles(files);
  }, [addFiles]);

  // ── Send ───────────────────────────────────────────────────

  const handleSend = () => {
    const trimmed = value.trim();
    if (isStreaming && useChatStore.getState().composerEdit) {
      // An edited question is a turn of its own, never a mid-run message.
      setSteerError('这一轮还在运行：等它结束再发送修改后的问题，或先停止');
      return;
    }
    if (isStreaming) {
      // Mid-run: the text goes to the running agent (attachments stay
      // pending for the next question). Cleared only once the run took it.
      if (!trimmed || !onSteer || steering) return;
      setSteering(true);
      setSteerError(null);
      const key = composerKey(useChatStore.getState());
      onSteer(trimmed).then(ok => {
        if (ok) {
          // The answer can land after a switch, or after more typing: what is
          // in the composer by then was not sent.
          const st = useChatStore.getState();
          if (composerKey(st) === key && st.composerText === value) setValue('');
        } else {
          setSteerError('这一轮刚好结束，没能送达 —— 文字还在，可以直接作为新问题发送');
        }
      }).finally(() => setSteering(false));
      return;
    }
    // Files without text are allowed — substitute a default question, since the
    // backend rejects an empty user_question.
    if ((!trimmed && pendingFiles.length === 0) || isStreaming || disabled) return;
    // Cleared first: a draft's send saves its question (startStream), which
    // this emptying must not overwrite.
    setValue('');
    onSend(trimmed || '请分析我上传的文件');
  };

  const handleKeyDown = (e: React.KeyboardEvent) => {
    if (showMenu && !e.nativeEvent.isComposing) {
      if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
        e.preventDefault();
        const n = menuItems.length || 1;
        setMenuIndex(i => (i + (e.key === 'ArrowDown' ? 1 : n - 1)) % n);
        return;
      }
      if ((e.key === 'Enter' || e.key === 'Tab') && menuItems[menuIndex]) {
        e.preventDefault();
        pickSkill(menuItems[menuIndex]);
        return;
      }
      if (e.key === 'Escape') {
        e.preventDefault();
        closeMenu();
        return;
      }
      if (e.key === 'Enter' && slash) {  // "/xyz" with no match: never send it
        e.preventDefault();
        return;
      }
    }
    if (e.key === 'Escape' && composerEdit && !e.nativeEvent.isComposing) {
      e.preventDefault();
      useChatStore.getState().cancelEdit();
      return;
    }
    // isComposing: Enter that confirms an IME candidate must not send.
    if (e.key === 'Enter' && !e.shiftKey && !e.nativeEvent.isComposing) {
      e.preventDefault();
      handleSend();
    }
  };

  // ── Render ─────────────────────────────────────────────────

  return (
    <div
      className={`relative rounded-2xl border bg-raised transition-[border-color,box-shadow] duration-150 shadow-[0_1px_2px_rgb(0_0_0/.04),0_8px_24px_-12px_rgb(0_0_0/.12)]
        ${dragOver ? 'border-accent ring-4 ring-accent/15' : 'border-line2 focus-within:border-ink4'}`}
      onDragOver={handleDragOver}
      onDragEnter={handleDragEnter}
      onDragLeave={handleDragLeave}
      onDrop={handleDrop}
    >
      {showMenu && (
        <SkillMenu query={query} active={menuIndex} items={menuItems}
                   onPick={pickSkill} onHover={setMenuIndex} />
      )}

      {/* Drag overlay hint */}
      {dragOver && (
        <div className="absolute inset-0 z-10 flex items-center justify-center rounded-2xl bg-raised/95 pointer-events-none">
          <span className="text-sm font-medium text-accent">松手即可附上</span>
        </div>
      )}

      {composerEdit && (
        <div className="flex items-center gap-1.5 px-5 pt-2.5 -mb-1 text-xs text-ink2">
          <PencilIcon className="w-3.5 h-3.5 flex-shrink-0" />
          <span className="min-w-0 truncate">
            {composerEdit.replace
              ? '修改上一条问题：发送后替换原来的这一轮'
              : '载入了较早的问题：发送后作为新一轮追加在末尾'}
          </span>
          <button onClick={() => useChatStore.getState().cancelEdit()}
                  className="relative hit ml-auto flex-shrink-0 px-1.5 py-0.5 rounded font-medium text-ink hover:bg-wash"
                  title="取消编辑，恢复输入框原来的内容（Esc）">
            取消
          </button>
        </div>
      )}

      {/* Textarea — stays editable while streaming: what is sent then goes to
          the running agent (mid-run steering). */}
      <div className="px-4 pt-3.5 pb-1.5">
        <textarea
          ref={textareaRef}
          value={value}
          onChange={e => setValue(e.target.value)}
          onKeyDown={handleKeyDown}
          onPaste={handlePaste}
          onBlur={() => setMenuOpen(false)}
          placeholder={isStreaming
            ? (onSteer ? '补充一句，回车发给正在做事的它' : '正在做，可以先写下一句')
            : onMainline
              ? '交代一件事'
              : '问点什么，输入 / 选技能'}
          rows={1}
          className="w-full resize-none border-0 bg-transparent px-0.5 py-0.5 text-base leading-[1.6]
            text-ink
            placeholder:text-ink4
            focus:outline-none focus:ring-0
            max-h-[200px]"
        />
        {steerError && (
          <div className="px-1 pb-1 text-xs text-warn">{steerError}</div>
        )}
      </div>

      {/* File preview bar (+ picked skills) */}
      {(pendingFiles.length > 0 || pendingSkills.length > 0 || keptFiles.length > 0) && (
        <div className="flex flex-wrap gap-2 px-4 pb-2">
          {keptFiles.map(name => (
            <div key={`kept-${name}`} title="原来这一轮的附件，会随修改后的问题一起再发送"
                 className="flex items-center gap-1.5 pl-2 pr-1 py-1 rounded-lg bg-wash text-xs text-ink2">
              <PaperclipIcon className="w-3.5 h-3.5 text-ink3" />
              <span className="max-w-[160px] truncate">{name}</span>
              <button onClick={() => useChatStore.getState().dropKeptFile(name)}
                      className="ml-0.5 p-0.5 rounded-full text-ink3 hover:text-bad hover:bg-bad-wash"
                      title="不再发送这个附件" aria-label={`移除附件 ${name}`}>
                <XIcon className="w-3 h-3" />
              </button>
            </div>
          ))}
          {pendingSkills.map(name => (
            <div key={`skill-${name}`} title="这一轮会按这个技能的说明来做"
                 className="flex items-center gap-1.5 pl-2 pr-1 py-1 rounded-lg bg-wash text-xs text-ink2">
              <PuzzleIcon className="w-3.5 h-3.5" />
              <span className="font-mono max-w-[160px] truncate">{name}</span>
              <button onClick={() => setPendingSkills(pendingSkills.filter(n => n !== name))}
                      className="ml-0.5 p-0.5 rounded-full text-ink2 hover:text-bad hover:bg-bad-wash"
                      title="移除" aria-label={`移除技能 ${name}`}>
                <XIcon className="w-3 h-3" />
              </button>
            </div>
          ))}
          {pendingFiles.map((f, i) => (
            <div
              key={`${f.name}-${i}`}
              className="group relative flex items-center gap-1.5 pl-2 pr-1 py-1 rounded-lg bg-wash text-xs text-ink2"
            >
              <PendingThumb file={f} />
              <span className="max-w-[120px] truncate" title={f.name}>{f.name}</span>
              <span className="text-xs text-ink3">{fmtSize(f.size)}</span>
              <button
                onClick={() => removeFile(i)}
                className="ml-0.5 p-0.5 rounded-full text-ink3 hover:text-bad hover:bg-bad-wash opacity-0 group-hover:opacity-100 transition-opacity"
                title="移除"
              >
                <XIcon className="w-3 h-3" />
              </button>
            </div>
          ))}
        </div>
      )}

      {/* Bottom toolbar */}
      <div ref={toolbarRef} className="flex items-center justify-between gap-2 px-2.5 pb-2.5">
        {/* Left: file upload + skill buttons */}
        <div className="flex items-center gap-1 touch:gap-2 flex-shrink-0">
        <button onClick={() => fileInputRef.current?.click()} title="附上文件（也可以粘贴或拖进来）" aria-label="上传文件" className="icon-btn hit">
          <PaperclipIcon className="w-[18px] h-[18px]" />
          {totalFiles > 0 && (
            <span className="absolute top-0 right-0 min-w-[15px] h-[15px] rounded-full bg-ink text-page text-[10px] leading-[15px] text-center px-0.5 font-semibold num">{totalFiles}</span>
          )}
        </button>
        {/* No `accept`: any file type may be attached (docs/architecture/frontend.md). */}
        <input
          ref={fileInputRef}
          type="file"
          multiple
          onChange={handleFileChange}
          className="hidden"
        />
        <button
          onMouseDown={e => e.preventDefault()}
          onClick={() => { if (showMenu) closeMenu(); else { setMenuOpen(true); textareaRef.current?.focus(); } }}
          className={`icon-btn hit ${showMenu ? 'text-ink bg-wash' : ''}`}
          title="指定这一轮使用的技能（也可以输入 /）" aria-label="技能"
          aria-expanded={showMenu}
        >
          <PuzzleIcon className="w-[18px] h-[18px]" />
        </button>
        </div>

        {/* Right: model badge + send/stop. Only the model badge shrinks
            (its name truncates); nothing here clips — the badges' menus open
            upward out of this row. */}
        <div className="flex items-center gap-2 min-w-0">
          {isStreaming && <ContextRing />}
          <div className="flex items-center gap-2 min-w-0">
            <ComposerSizeContext.Provider value={size}>{modelBadge}</ComposerSizeContext.Provider>
          </div>
          {isStreaming && onSteer && value.trim() && (
            <button
              onClick={handleSend}
              disabled={steering}
              title="发给正在做事的 Javis（它会在下一步读到）"
              aria-label="补充"
              className="btn-solid h-9 flex-shrink-0"
            >
              <ArrowUpIcon className="w-4 h-4" />补充
            </button>
          )}
          {isStreaming ? (
            <button
              onClick={onStop}
              title="停止"
              aria-label="停止"
              className="flex-shrink-0 w-9 h-9 rounded-xl bg-wash2 text-ink flex items-center justify-center hover:bg-line2 transition-colors"
            >
              <StopIcon className="w-4 h-4" />
            </button>
          ) : (
            <button
              onClick={handleSend}
              disabled={(!value.trim() && pendingFiles.length === 0) || disabled}
              title="发送"
              aria-label="发送"
              className="flex-shrink-0 w-9 h-9 rounded-xl bg-solid text-onsolid flex items-center justify-center hover:bg-solid2 disabled:bg-wash2 disabled:text-ink4 disabled:cursor-default transition-colors"
            >
              <ArrowUpIcon className="w-[18px] h-[18px]" />
            </button>
          )}
        </div>
      </div>
    </div>
  );
}
