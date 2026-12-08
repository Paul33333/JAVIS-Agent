import { useState, useCallback, useRef, useEffect, useMemo, memo } from 'react';
import { createPortal } from 'react-dom';
import { useChatStore, apiHeaders } from '../../store/chatStore';
import { absoluteShareUrl, shareApi } from '../../store/shareStore';
import { copyToClipboard, formatTokens } from '../../types';
import type { Message, Segment, CompactionInfo } from '../../types';
import { extractSources, SourcesContext, normalizeUrl } from '../../utils/sources';
import type { SourceItem } from '../../utils/sources';
import { FileRefContext, buildFileResolver, resultFiles, withTaskFiles } from '../../utils/fileRefs';
import { useJavisStore } from '../../store/javisStore';
import { taskFileConversation } from '../javis/JavisFiles';
import { useAuthBlobUrl } from '../../hooks/useAuthBlobUrl';
import { formatMessageTimeFull } from '../../utils/messageTime';
import ThinkingBlock from './ThinkingBlock';
import ToolCallBlock from './ToolCallBlock';
import { SteerNote, BgAgentNoticeRow } from './FeedNotes';
import { clock } from '../../utils/day';
import { parallelPosOf } from '../../utils/parallel';
import MarkdownContent from '../markdown/MarkdownContent';
import FileCards from './FileCards';
import PlanCard from './PlanCard';
import SourcesBar from './SourcesBar';
import PendingIndicator from './PendingIndicator';
import TurnProcess from './TurnProcess';
import { formatDuration } from '../../utils/schedule';
import { PaperclipIcon, ListChecksIcon, AlertTriangleIcon, ChevronRightIcon, CheckIcon, ClockIcon, PuzzleIcon, CopyIcon, PencilIcon, ShareIcon, RefreshCwIcon, ArrowDownIcon } from '../icons';
import SkillDraftCards from './SkillDraftCard';
import JavisEventCards from '../javis/JavisEventCards';
import { parseEventMessage } from '../../utils/javisEvent';
import { parseJavisSender } from '../../utils/javisSender';
import { errorText } from '../../utils/plainText';
import ScheduleProposalCards from './ScheduleProposalCard';
import { useSkillStore } from '../../store/skillStore';

/** The owner's words. Shared with the public share page. */
export const USER_BUBBLE_CLASS = 'w-fit max-w-full px-4 py-2.5 rounded-2xl bg-wash break-words';

interface MessageBubbleProps {
  message: Message;
  msgIndex: number;
  isLast: boolean;
  onShared?: () => void;
}

// Mirrors FilePreview's IMAGE_EXTS — what the preview panel can render as an
// <img> is what the user-message chip may thumbnail.
const IMAGE_EXTS = new Set(['.png', '.jpg', '.jpeg', '.gif', '.webp', '.svg', '.bmp']);

/** An image attachment's chip thumbnail (internal URLs need auth → blob). */
function ChipThumb({ url, name }: { url: string; name: string }) {
  const { src } = useAuthBlobUrl(url);
  return src
    ? <img src={src} alt={name} className="h-16 w-16 object-cover" loading="lazy" />
    : <span className="block h-16 w-16 bg-wash" />;
}

function getAnswerText(segments: Segment[]): string {
  return segments
    .filter(s => s.type === 'answer')
    .map(s => s.content)
    .join('\n\n')
    .trim();
}

function findLastAnswerIndex(segments: Segment[]): number {
  // A blank answer (e.g. a stray newline between tool calls) is not where the
  // answer starts — splitting there cut tool rows out of 执行过程.
  for (let i = segments.length - 1; i >= 0; i--) {
    if (segments[i].type === 'answer' && segments[i].content.trim()) return i;
  }
  return -1;
}

function RetryButton() {
  return (
    <button
      onClick={() => useChatStore.getState().retryLastTurn()}
      className="btn-line btn-sm ml-2"
    >
      <RefreshCwIcon className="w-3.5 h-3.5" />
      重试
    </button>
  );
}

/* ── Main Component ────────────────────────────────────────── */

/** 存成技能 — ask the agent (skill-creator) to turn this conversation's way
 *  of working into a skill draft: the skill is picked and a request is put
 *  in the composer, for the user to adjust and send. */
const SKILL_CREATOR = 'skill-creator';
function SaveAsSkillButton() {
  const available = useSkillStore(s =>
    s.builtin.some(b => b.name === SKILL_CREATOR && !b.shadowed) || s.mine.some(m => m.name === SKILL_CREATOR));
  if (!available) return null;
  const go = () => {
    const st = useChatStore.getState();
    if (!st.pendingSkills.includes(SKILL_CREATOR)) st.setPendingSkills([...st.pendingSkills, SKILL_CREATOR]);
    st.setComposerDraft('把这次对话里的做法整理成一个可复用的技能（名称、什么时候用、步骤、输出要求，能复用的脚本也带上）。');
  };
  return (
    <button onClick={go}
            className="icon-btn icon-btn-sm hit" aria-label="存成技能"
            title="把这次的做法存成技能：Javis 写好草稿，你看过后再保存">
      <PuzzleIcon className="w-[15px] h-[15px]" />
    </button>
  );
}

/** A long message of one's own (a pasted brief) is folded: it was written once
    and is read once. */
const LONG_TEXT_CHARS = 900;
const LONG_TEXT_LINES = 16;
function UserText({ text }: { text: string }) {
  const long = text.length > LONG_TEXT_CHARS || text.split('\n').length > LONG_TEXT_LINES;
  const [open, setOpen] = useState(false);
  return (
    <div className={USER_BUBBLE_CLASS}>
      <div className={long && !open ? 'max-h-[220px] overflow-hidden [mask-image:linear-gradient(to_bottom,#000_70%,transparent)]' : ''}>
        <MarkdownContent content={text} breaks />
      </div>
      {long && (
        <button onClick={() => setOpen(o => !o)} aria-expanded={open} className="mt-1 text-[13px] text-ink3 hover:text-ink">
          {open ? '收起' : '展开全文'}
        </button>
      )}
    </div>
  );
}

/** When the turn ended and how long it took; the rest of the numbers on hover. */
function TurnMeta({ message, quiet, onCompaction }: { message: Message; quiet: boolean; onCompaction: () => void }) {
  // `!= null`, not `!== undefined`: these columns are nullable in SQLite and
  // arrive as JSON null, which used to reach .toFixed() and white-screen.
  const at = message.createdAt;
  const tu = message.tokenUsage;
  const nCmp = message.segments.filter(x => x.type === 'compaction').length;
  const parts: string[] = [];
  if (at != null) parts.push(clock(at));
  if (message.processingTime != null) parts.push(formatDuration(message.processingTime));
  const details: string[] = [];
  if (at != null) details.push(`完成于 ${formatMessageTimeFull(at)}`);
  if (message.searchCount != null) details.push(`${message.searchCount} 次工具调用`);
  if (tu && tu.total_tokens > 0) details.push(`${formatTokens(tu.total_tokens)} tokens（含思考与子代理）`);
  if (tu && tu.image_tokens > 0) details.push(`图片 ${formatTokens(tu.image_tokens)}`);
  if (tu && tu.cached_tokens > 0) details.push(`缓存命中 ${formatTokens(tu.cached_tokens)}`);
  if (!parts.length && !nCmp) return null;
  return (
    <span className={`ml-auto pt-1.5 flex-shrink-0 text-xs text-ink3 num select-none ${quiet ? 'md:opacity-0 md:group-hover:opacity-100 transition-opacity' : ''}`}
          title={details.join('\n')}>
      {parts.join(' · ')}
      {nCmp > 0 && (
        <>
          {parts.length > 0 && ' · '}
          <button onClick={onCompaction} className="underline decoration-line2 underline-offset-2 hover:text-ink"
                  title="本轮触发了上下文自动压缩，点击查看压缩后留下的笔记（沙箱文件与环境未受影响）">
            压缩 {nCmp} 次
          </button>
        </>
      )}
    </span>
  );
}

/** The id of the transcript's last user message (scans from the end). */
function lastQuestionId(messages: Message[]): string | undefined {
  for (let i = messages.length - 1; i >= 0; i--) {
    if (messages[i].role === 'user') return messages[i].id;
  }
  return undefined;
}

function MessageBubble({ message, msgIndex, isLast, onShared }: MessageBubbleProps) {
  const isUser = message.role === 'user';
  // Booleans, false for answers: a streamed token re-renders no bubble.
  const busy = useChatStore(s => isUser && s.isStreaming);
  const isLastQuestion = useChatStore(s => isUser && lastQuestionId(s.messages) === message.id);
  const isRecovering = useChatStore(s => s.isRecovering);
  const panelOpen = useChatStore(s => !!s.previewFile || !!s.toolDetail);
  const [copied, setCopied] = useState(false);
  const [userCopied, setUserCopied] = useState(false);
  const [sharing, setSharing] = useState(false);
  const [shared, setShared] = useState(false);
  const [shareError, setShareError] = useState(false);

  // Plan segments carry the agent's TODO.md — pulled out of the flow and
  // rendered as a PlanCard; everything else renders inline as before.
  const segments = useMemo(
    () => message.segments.filter(s => s.type !== 'plan'),
    [message.segments],
  );
  const planContent = useMemo(() => {
    for (let i = message.segments.length - 1; i >= 0; i--) {
      if (message.segments[i].type === 'plan') return message.segments[i].content;
    }
    return null;
  }, [message.segments]);

  // Execution-section collapse state
  const lastAnswerIdx = findLastAnswerIndex(segments);
  const hasAnswer = lastAnswerIdx >= 0;
  const hasContentBeforeAnswer = lastAnswerIdx > 0;
  // The split into 执行过程 + answer only once the turn has settled. While it
  // streams, every narration between tool calls moves "the last answer", and
  // the rows before it would move from the flat list into the <details> — a
  // new parent, so React tore them down and rebuilt them (and a thinking block
  // the reader had opened snapped shut). Streaming, the box is open anyway.
  const splitExecution = hasContentBeforeAnswer && !message.isStreaming;
  const [executionOpen, setExecutionOpen] = useState(message.isStreaming || !hasContentBeforeAnswer);
  // Bumped by the stats line's "压缩 N 次" chip: the compaction divider lives
  // inside the collapsed 执行过程 block, so the chip is the always-visible way
  // in — it expands the block and opens the (first) divider's note.
  const [compactionJump, setCompactionJump] = useState(0);
  const firstCompactionIdx = segments.findIndex(s => s.type === 'compaction');

  // Streaming starts → open; the turn settles → collapse if there is a process
  // to fold away. Adjusted during render, not in an effect: the settling render
  // would otherwise mount every row of a long turn into the box, and the effect
  // collapse it (and unmount them) one render later. (The box only exists once
  // settled, so the reader cannot have toggled it before this point.)
  const [wasStreaming, setWasStreaming] = useState(message.isStreaming);
  if (message.isStreaming !== wasStreaming) {
    setWasStreaming(message.isStreaming);
    setExecutionOpen(message.isStreaming || !hasContentBeforeAnswer);
  }

  // A settled turn loaded without its process (conversationPage.ts): the
  // steps are fetched the first time 执行过程 opens.
  const [processFailed, setProcessFailed] = useState(false);
  const processPartial = !!message.processPartial;
  useEffect(() => {
    if (!executionOpen || !processPartial) return;
    let alive = true;
    setProcessFailed(false);
    void useChatStore.getState().loadProcess(message.id).then(ok => { if (alive && !ok) setProcessFailed(true); });
    return () => { alive = false; };
  }, [executionOpen, processPartial, message.id]);

  // Tool responses indexed by the call they belong to. Scanning `segments` per
  // tool_call instead made rendering O(n²) in segment count — and it re-ran on
  // every streamed token.
  const respByToolIndex = useMemo(() => {
    const map = new Map<number | undefined, Segment[]>();
    for (const seg of segments) {
      if (seg.type !== 'tool_resp') continue;
      const bucket = map.get(seg.toolIndex);
      if (bucket) bucket.push(seg);
      else map.set(seg.toolIndex, [seg]);
    }
    return map;
  }, [segments]);

  // Sources power the SourcesBar and the citation hover cards. Parsing search
  // output on every streamed token would be wasted work — both consumers only
  // matter once the answer has settled, so skip while streaming.
  const sources: SourceItem[] = useMemo(
    () => (message.isStreaming ? [] : extractSources(segments)),
    [segments, message.isStreaming],
  );
  const sourcesMap = useMemo(() => {
    const map = new Map<string, SourceItem>();
    for (const s of sources) map.set(normalizeUrl(s.url), s);
    return map;
  }, [sources]);

  // File names in the answer open the file. Only once the turn has settled:
  // the deliverables (filesUrl) arrive with `complete`, and a reference that
  // turns into a link mid-stream would shift under the reader's cursor.
  const allFiles = useChatStore(s => s.files);
  const manifestFiles = useChatStore(s => s.workspace?.files);
  const conversationId = useChatStore(s => s.currentConversationId);
  const isMainline = useJavisStore(s => !!s.mainlineId && s.mainlineId === conversationId);
  const fileResolver = useMemo(() => {
    if (message.role !== 'assistant' || message.isStreaming) return null;
    const base = buildFileResolver(resultFiles(message.filesUrl), resultFiles(allFiles), manifestFiles, conversationId);
    // The main line's `tasks/<id>/…` opens the task's original (javis.md §P3.19).
    return isMainline ? withTaskFiles(base, (id, path) => taskFileConversation(id, path, manifestFiles)) : base;
  }, [message.role, message.isStreaming, message.filesUrl, allFiles, manifestFiles, conversationId, isMainline]);
  const resultFileMap = useMemo(() => resultFiles(message.filesUrl), [message.filesUrl]);

  const handleCopy = useCallback(async () => {
    const text = getAnswerText(message.segments);
    if (!text) return;
    await copyToClipboard(text);
    setCopied(true);
    setTimeout(() => setCopied(false), 2000);
  }, [message.segments]);

  const handleShare = useCallback(async () => {
    if (sharing) return;
    // Read the list at click time rather than taking it as a prop: as a prop its
    // identity changed on every streamed token, which defeated memo() below.
    // The page is rendered server-side from the DB, addressed by turn index
    // (count of user messages before this turn's question — the server's
    // turn split follows the same rule as deriveTurns).
    const { messages: allMessages, currentConversationId, conversations, olderTurns } = useChatStore.getState();
    if (!currentConversationId) return;
    let start = msgIndex;
    while (start > 0 && allMessages[start].role !== 'user') start--;
    // The turns before the loaded ones count too.
    const turn = olderTurns.length + allMessages.slice(0, start).filter(m => m.role === 'user').length;
    setShareError(false);
    setSharing(true);
    try {
      const { share } = await shareApi.publish({
        conversationId: currentConversationId,
        title: conversations.find(c => c.id === currentConversationId)?.title || '',
        scope: 'turn', turn,
      });
      await copyToClipboard(absoluteShareUrl(share.url));
      setShared(true);
      setTimeout(() => setShared(false), 2500);
      onShared?.();
    } catch (err) {
      console.error('Share failed:', err);
      setShareError(true);
      setTimeout(() => setShareError(false), 3000);
    } finally {
      setSharing(false);
    }
  }, [sharing, msgIndex, onShared]);

  /* ── User message ─────────────────────────────────────── */

  const handleUserCopy = useCallback(async () => {
    if (!message.content) return;
    await copyToClipboard(message.content);
    setUserCopied(true);
    setTimeout(() => setUserCopied(false), 2000);
  }, [message.content]);

  // The last turn's question is replaced on send; an earlier one is loaded
  // into the composer as a new turn (startEdit says why).
  const handleUserEdit = useCallback(() => {
    useChatStore.getState().startEdit(message);
  }, [message]);

  if (message.role === 'user') {
    // Attachment names ride in filesUrl for user messages. Values are empty
    // strings for plain files; images carry their thumbnail URL (set by
    // addUserMessage in-session, persisted by the backend) — rendered as
    // clickable thumbnails. New ones are the auth-only /api/upload-thumb;
    // older rows hold a public OSS URL.
    const attachments = Object.entries(message.filesUrl || {});
    // A Javis event turn's input: compact cards, the long parts folded.
    const eventBlocks = message.source === 'event' ? parseEventMessage(message.content) : null;
    const fromJavis = message.source === 'javis_task' ? parseJavisSender(message.content) : null;
    const isImageName = (n: string) => IMAGE_EXTS.has(n.toLowerCase().slice(n.lastIndexOf('.')));
    const origin = message.source === 'scheduled' ? { label: '定时任务自动发送', title: '这条消息由定时任务在计划时间自动发送' }
      : fromJavis ? {
        label: fromJavis.label,
        title: fromJavis.sender === 'event' ? '提醒、盯梢或任务事件触发的一轮里，Javis 自己发给这个任务的'
          : fromJavis.sender === 'retry' ? '上一轮没做完，接着做：说明不变（dra-task retry）'
          : 'Javis 按你在主线说的话发给这个任务的',
      } : null;
    const text = fromJavis ? fromJavis.text : message.content;
    return (
      <div id={`turn-${message.id}`} className={"group pt-8 first:pt-2"}>
        {eventBlocks ? (
          <JavisEventCards blocks={eventBlocks} at={message.createdAt} />
        ) : (
          <>
            {origin && (
              <div className="mb-1.5 flex items-center gap-1.5 text-xs text-ink3" title={origin.title}>
                <ClockIcon className="w-3.5 h-3.5" />{origin.label}
              </div>
            )}
            <UserText text={text} />
          </>
        )}
        {/* Skills the user picked for this turn, and what they attached. Images
            with a preview URL are thumbnails (they are the agent's input, they
            deserve to be seen); everything else stays a name. */}
        {((message.skills && message.skills.length > 0) || attachments.length > 0) && (
          <div className="flex flex-wrap items-end gap-1.5 mt-2">
            {attachments.map(([name, url]) => (
              url && isImageName(name) ? (
                <button key={name} onClick={() => useChatStore.getState().openPreview(name, url)} title={name}
                        className="block rounded-lg overflow-hidden hover:opacity-90 transition-opacity">
                  <ChipThumb url={url} name={name} />
                </button>
              ) : (
                <span key={name} title={name} className="inline-flex items-center gap-1.5 h-7 px-2.5 rounded-lg border border-line text-xs text-ink2">
                  <PaperclipIcon className="w-3.5 h-3.5 flex-shrink-0 text-ink3" /><span className="max-w-[180px] truncate">{name}</span>
                </span>
              )
            ))}
            {message.skills?.map(name => (
              <span key={name} title="这一轮指定使用的技能" className="inline-flex items-center gap-1.5 h-7 px-2.5 rounded-lg border border-line text-xs text-ink2">
                <PuzzleIcon className="w-3.5 h-3.5 flex-shrink-0 text-ink3" /><span className="max-w-[180px] truncate">{name}</span>
              </span>
            ))}
          </div>
        )}
        {!eventBlocks && (
          <div className="flex items-center gap-0.5 touch:gap-[18px] h-7 mt-0.5 -mb-1 -ml-1 md:opacity-0 md:group-hover:opacity-100 focus-within:opacity-100 transition-opacity">
            <button onClick={handleUserCopy} className="icon-btn icon-btn-sm hit" title="复制" aria-label="复制消息">
              {userCopied ? <CheckIcon className="w-[15px] h-[15px] text-ok" /> : <CopyIcon className="w-[15px] h-[15px]" />}
            </button>
            {/* Not while a turn runs: what is sent then goes to the running
                agent, so the old question would land there as a mid-run message. */}
            {!busy && (
              <button onClick={handleUserEdit} className="icon-btn icon-btn-sm hit" aria-label="编辑"
                      title={isLastQuestion ? '编辑并重新发送（替换这一轮）' : '编辑（载入输入框，作为新一轮发送）'}>
                <PencilIcon className="w-[15px] h-[15px]" />
              </button>
            )}
            {message.createdAt != null && (
              <span className="px-1.5 text-xs text-ink3 num select-none" title={`发送于 ${formatMessageTimeFull(message.createdAt)}`}>
                {clock(message.createdAt)}
              </span>
            )}
          </div>
        )}
      </div>
    );
  }

  /* ── Assistant message ────────────────────────────────── */

  // The running tool row shows its own spinner; the gap this indicator bridges
  // is the model "reading" the results between rounds (last event = tool_resp).
  const lastSeg = segments[segments.length - 1];
  // A mid-run message or a finished background sub-agent is the same kind of
  // gap: the agent is about to read it.
  const showPending = message.isStreaming && !!lastSeg
    && (lastSeg.type === 'tool_resp' || lastSeg.type === 'steer' || lastSeg.type === 'notice');

  if (segments.length === 0 && !planContent) {
    if (message.error) {
      return (
        <div className="mt-3 flex items-start gap-2 text-sm text-bad">
          <AlertTriangleIcon className="w-4 h-4 mt-0.5 flex-shrink-0" /><span className="min-w-0 break-words">{errorText(message.error)}</span>
          {isLast && !message.isStreaming && <RetryButton />}
        </div>
      );
    }
    return null;
  }

  // Hidden while a preview / tool detail panel is open — it owns the right
  // side of the screen.
  const showJumpButton = isLast && hasContentBeforeAnswer && hasAnswer
    && executionOpen && !message.isStreaming && !panelOpen;

  function renderSegment(seg: Segment, originalIndex: number) {
    const nextSeg = segments[originalIndex + 1];
    const duration = nextSeg ? nextSeg.startTime - seg.startTime : 0;

    switch (seg.type) {
      case 'think':
        return (
          <ThinkingBlock
            key={`think-${originalIndex}`}
            content={seg.content}
            isPending={message.isStreaming && originalIndex === segments.length - 1 && seg.type === 'think'}
            durationSec={duration}
            startTime={seg.startTime}
          />
        );
      case 'tool_call': {
        const cmd = seg.command || seg.content;
        const responses = respByToolIndex.get(seg.toolIndex) || [];
        // Measured to the call's OWN response, not to the next segment: the
        // calls of one parallel round are emitted back to back, so the next
        // segment is usually the sibling call, not this call's result.
        const callDuration = responses.length
          ? Math.max(0, responses[0].startTime - seg.startTime) : duration;
        return (
          <ToolCallBlock
            key={`tc-${originalIndex}`}
            messageId={message.id}
            index={seg.toolIndex || 0}
            command={cmd}
            isPending={message.isStreaming && responses.length === 0}
            durationSec={callDuration}
            startTime={seg.startTime}
            responses={responses}
            parallelSize={seg.parallelSize}
            parallelPos={parallelPosOf(seg)}
            traceId={seg.traceId}
            subagents={seg.subagents}
            description={seg.description}
          />
        );
      }
      case 'tool_resp':
        return null;
      case 'steer':
        return <SteerNote key={`steer-${originalIndex}`} text={seg.content} sender={seg.sender} />;
      case 'notice':
        return <BgAgentNoticeRow key={`bgn-${originalIndex}`} content={seg.content} messageId={message.id} />;
      case 'compaction':
        return (
          <CompactionDivider
            key={`cmp-${originalIndex}`}
            content={seg.content}
            startTime={seg.startTime}
            jumpSignal={originalIndex === firstCompactionIdx ? compactionJump : 0}
          />
        );
      case 'answer':
        return (
          <div key={`ans-${originalIndex}`} id={`ans-${message.id}-${originalIndex}`} className="mb-2">
            <MarkdownContent content={seg.content} />
          </div>
        );
      default:
        return null;
    }
  }

  const handleJumpToResults = () => {
    const el = document.getElementById(`ans-${message.id}-${lastAnswerIdx}`);
    if (el) {
      el.scrollIntoView({ behavior: 'smooth', block: 'start' });
    }
    setExecutionOpen(false);
  };

  const collapsedSegments = splitExecution ? segments.slice(0, lastAnswerIdx) : [];
  const visibleSegments = splitExecution ? segments.slice(lastAnswerIdx) : segments;

  return (
    <div className="group mt-3">
      <div className="min-w-0">
        {/* The research plan from the agent's TODO.md (RunPlanBar's while the turn runs) */}
        {planContent && !message.isStreaming && (
          <PlanCard content={planContent} isStreaming={false} />
        )}

        <SourcesContext.Provider value={sourcesMap}>
        <FileRefContext.Provider value={fileResolver}>
          {splitExecution ? (
            <>
              <TurnProcess segments={collapsedSegments} seconds={message.processingTime}
                           open={executionOpen} onToggle={() => setExecutionOpen(o => !o)}>
                {/* Rendered only while open: a settled long turn would
                    otherwise mount hundreds of hidden rows — on every
                    conversation load, and once more as the turn ends. */}
                {executionOpen && (processPartial
                  ? <ProcessLoading failed={processFailed} />
                  : collapsedSegments.map((seg, i) => renderSegment(seg, i)))}
              </TurnProcess>
              {visibleSegments.map((seg, i) => renderSegment(seg, lastAnswerIdx + i))}
            </>
          ) : (
            segments.map((seg, i) => renderSegment(seg, i))
          )}
          {showPending && <PendingIndicator />}
        </FileRefContext.Provider>
        </SourcesContext.Provider>

        {/* Files shown after streaming ends */}
        {!message.isStreaming && (
          <FileCards files={resultFileMap} />
        )}

        {/* A skill draft this turn wrote (skill-creator) — saved only by the user */}
        {!message.isStreaming && <SkillDraftCards filesUrl={message.filesUrl} />}

        {/* A scheduled task the agent proposed (dra-schedule) — created only by the user */}
        {!message.isStreaming && <ScheduleProposalCards segments={message.segments} />}

        {/* Recovery indicator */}
        {isRecovering && isLast && !message.error && (
          <div className="mt-3 flex items-center gap-2 text-sm text-warn">
            <span className="inline-block w-3.5 h-3.5 border-2 border-current border-t-transparent rounded-full animate-spin-slow" />
            连接中断，正在恢复…
          </div>
        )}

        {message.error && (
          <div className="mt-3 flex items-start gap-2 text-sm text-bad">
            <AlertTriangleIcon className="w-4 h-4 mt-0.5 flex-shrink-0" /><span className="min-w-0 break-words">{errorText(message.error)}</span>
            {isLast && !message.isStreaming && <RetryButton />}
          </div>
        )}

        {/* What can be done with the answer, its sources, and when it was done. */}
        {!message.isStreaming && !isRecovering && (
          <div className="mt-2 flex flex-wrap items-start gap-x-2 min-h-[32px]">
            <div className={`flex items-center gap-0.5 touch:gap-[18px] -ml-1 ${isLast ? '' : 'md:opacity-0 md:group-hover:opacity-100 focus-within:opacity-100 transition-opacity'}`}>
              <button onClick={handleCopy} className="icon-btn icon-btn-sm hit" title="复制回答" aria-label="复制回答">
                {copied ? <CheckIcon className="w-[15px] h-[15px] text-ok" /> : <CopyIcon className="w-[15px] h-[15px]" />}
              </button>
              <button onClick={handleShare} disabled={sharing} className="icon-btn hit w-auto h-7 px-1.5" title="分享此轮对话" aria-label="分享此轮对话">
                {shareError ? <span className="text-bad text-xs">分享失败</span>
                  : shared ? <span className="text-ok text-xs">链接已复制</span>
                  : sharing ? <span className="text-xs">生成中…</span>
                  : <ShareIcon className="w-[15px] h-[15px]" />}
              </button>
              {isLast && !message.error && <SaveAsSkillButton />}
            </div>
            {hasAnswer && <SourcesBar sources={sources} />}
            <TurnMeta message={message} quiet={!isLast}
                      onCompaction={() => { setExecutionOpen(true); setCompactionJump(n => n + 1); }} />
          </div>
        )}

        {/* Floating jump-to-results button.
            Portaled to <body> on purpose: an ancestor with a transform
            (the wrapper used to keep one from an entrance animation)
            becomes the containing block for position:fixed children — so the
            button was anchored to the bubble instead of the viewport and landed
            on top of the composer. `above-fab` then keeps it clear of the
            composer and of the turn-outline FAB below it; at lg the FAB is gone,
            and the floating outline stops above this row. */}
        {showJumpButton && createPortal(
          <button
            onClick={handleJumpToResults}
            className="above-fab fixed right-4 z-30 btn pop shadow-lg hover:bg-wash"
          >
            <ArrowDownIcon className="w-3.5 h-3.5" />
            跳到结果
          </button>,
          document.body,
        )}
      </div>
    </div>
  );
}

// Without memo every streamed token re-rendered every message in the
// conversation, not just the one being written.
export default memo(MessageBubble);

function ProcessLoading({ failed }: { failed: boolean }) {
  return failed
    ? <div className="py-1 text-[13px] text-warn">执行过程没能载入。收起后再展开，可以重试。</div>
    : <div className="py-1"><PendingIndicator label="正在载入执行过程" /></div>;
}

function fmtK(n: number): string {
  return n >= 10000 ? `${(n / 10000).toFixed(1)} 万` : `${n}`;
}

/** Where the agent's context was compressed mid-turn. The point for the
    user: the agent "forgot details, not the work" — the files in the sandbox
    and everything it produced were never touched.

    Expandable, because the interesting part is WHAT it was compressed into:
    the note is the agent's working memory from here on, and "why did it
    forget X / why did it keep Y" is answered by reading it. The note rides
    the live SSE event inline; once persisted it lives in the DB
    (`context_compactions`) and is fetched on first expand — segments carry
    only the stats, so a conversation load stays lean. */
function CompactionDivider({ content, startTime, jumpSignal = 0 }:
  { content: string; startTime?: number; jumpSignal?: number }) {
  const conversationId = useChatStore(s => s.currentConversationId);
  const [open, setOpen] = useState(false);
  const [fetched, setFetched] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const [failed, setFailed] = useState<string | null>(null);
  const [copied, setCopied] = useState(false);
  const boxRef = useRef<HTMLDivElement>(null);

  let info: CompactionInfo = { mode: 'summary', rounds: 0, before: 0, after: 0 };
  try { info = { ...info, ...JSON.parse(content) }; } catch { /* tolerate old/malformed */ }

  const note = info.note ?? fetched;
  const trim = info.mode === 'trim';
  const sizes = info.before && info.after ? `（约 ${fmtK(info.before)} → ${fmtK(info.after)} tokens）` : '';
  const what = trim
    ? `精简了较早的工具输出${sizes}`
    : `把较早的 ${info.rounds ?? ''} 轮操作整理成了笔记${sizes}`;
  const clock = startTime ? new Date(startTime).toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit' }) : '';

  // Replayed/refreshed segment: the text is one fetch away (once). A trim
  // compaction has no note by definition — the panel explains the fallback
  // itself, so there is nothing to fetch.
  const load = async () => {
    if (trim || note != null || !info.compaction_id || !conversationId || loading) return;
    setLoading(true);
    setFailed(null);
    try {
      const res = await fetch(
        `/api/conversations/${conversationId}/compactions/${info.compaction_id}`,
        { headers: apiHeaders() },
      );
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      setFetched((await res.json()).note || '');
    } catch (e) {
      setFailed(e instanceof Error ? e.message : String(e));
    } finally {
      setLoading(false);
    }
  };

  const toggle = () => {
    if (open) { setOpen(false); return; }
    setOpen(true);
    void load();
  };

  // Opened from the stats line's 压缩 N 次 chip (which also expands the
  // collapsed 执行过程 block this divider lives in).
  useEffect(() => {
    if (!jumpSignal) return;
    setOpen(true);
    void load();
    const t = setTimeout(() => boxRef.current?.scrollIntoView(
      { behavior: 'smooth', block: 'center' }), 80);
    return () => clearTimeout(t);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [jumpSignal]);

  const copy = async () => {
    if (!note) return;
    await copyToClipboard(note);
    setCopied(true);
    setTimeout(() => setCopied(false), 2000);
  };

  return (
    <div className="my-2">
      <div className="flex items-center gap-2 text-xs text-ink3">
        <span className="h-px flex-1 bg-wash2" />
        <button
          onClick={toggle}
          className="flex-shrink-0 flex items-center gap-1.5 hover:text-ink2 transition-colors"
          title="对话太长时会自动压缩上下文。沙箱里的文件和产出都不受影响，任务会接着往下做。点开可以看到压缩后的笔记。"
        >
          <ChevronRightIcon
            className={`w-3 h-3 transition-transform ${open ? 'rotate-90' : ''}`}
          />
          <span>上下文已自动压缩 · {what} · 文件与环境保持不变</span>
          <span className="text-accent">
            {open ? '收起' : '查看笔记'}
          </span>
        </button>
        <span className="h-px flex-1 bg-wash2" />
      </div>

      {open && (
        <div
          ref={boxRef}
          className="mt-2 rounded-lg border border-line bg-panel overflow-hidden"
        >
          <div className="flex items-center gap-2 flex-wrap px-3 py-1.5 border-b border-line text-xs text-ink2">
            {trim
              ? <AlertTriangleIcon className="w-3.5 h-3.5 text-warn flex-shrink-0" />
              : <ListChecksIcon className="w-3.5 h-3.5 text-ink3 flex-shrink-0" />}
            <span className="font-medium text-ink2">
              {trim ? '精简记录（未生成笔记）' : '压缩笔记'}
            </span>
            {info.rounds != null && <span>折叠 {info.rounds} 轮</span>}
            {info.tail_rounds != null && <span>· 保留最近 {info.tail_rounds} 轮</span>}
            {clock && <span className="hidden sm:inline">· {clock}</span>}
            <span className="ml-auto flex items-center gap-2">
              {info.model && <span className="hidden sm:inline">{info.model}</span>}
              {note && (
                <button
                  onClick={copy}
                  className="flex items-center gap-1 px-1.5 py-px rounded hover:bg-wash2 transition-colors"
                  title="复制笔记全文"
                >
                  {copied ? <CheckIcon className="w-3 h-3 text-ok" /> : <CopyIcon className="w-3 h-3" />}
                  {copied ? '已复制' : '复制'}
                </button>
              )}
            </span>
          </div>

          <div className="max-h-[28rem] overflow-y-auto px-3 py-2 text-xs leading-relaxed">
            {loading ? (
              <span className="text-ink3">读取笔记…</span>
            ) : failed ? (
              <span className="text-warn">
                笔记读取失败（{failed}）——记录可能已被清理，不影响任务本身。
              </span>
            ) : note ? (
              <MarkdownContent content={note} />
            ) : trim ? (
              <div className="space-y-1.5">
                <p className="text-ink2">
                  生成笔记的模型调用失败了，所以改用了<strong>确定性精简</strong>：直接把较早的工具输出截断成首尾两段、丢弃旧截图，任务继续往下做。这次<strong>没有留下笔记</strong>——细节已经丢了。
                </p>
                {info.error && (
                  <p className="text-xs text-ink3 font-mono break-all">
                    原因：{info.error}
                  </p>
                )}
              </div>
            ) : (
              <span className="text-ink3">
                这条压缩没有留下笔记正文（更早版本的历史记录）。
              </span>
            )}
          </div>
        </div>
      )}
    </div>
  );
}
