/**
 * /share/:token — the public, read-only page of a shared conversation. No login,
 * and deliberately outside AuthInitializer / AppShell: it never touches the
 * viewer's session, and nothing here sends their token.
 *
 * Anyone can be sent this link, including a logged-in user of this site, so
 * someone else's content renders on the app's origin here. The renderer is the
 * safety (react-markdown without raw HTML, http(s)-only files, server-side field
 * whitelist); the CSP added on mount is the second line. Leave the page with a
 * real navigation (`<a href>`, never navigate()): that CSP lasts as long as the
 * document, and the app needs more than it allows.
 */
import { useEffect, useMemo, useState } from 'react';
import { useParams } from 'react-router-dom';
import { PublicViewContext } from '../hooks/useOpenFile';
import type { SharedMessage, SharedPage, Segment } from '../types';
import { classifyCommand, toolLabelParts } from '../utils/command';
import { FileRefContext, buildFileResolver } from '../utils/fileRefs';
import { sharedSources } from '../utils/shared';
import { SourcesContext, normalizeUrl } from '../utils/sources';
import { parseToolResponse } from '../utils/toolResponse';
import JavisMark from '../components/javis/JavisMark';
import TurnProcess from '../components/chat/TurnProcess';
import CodeBlock from '../components/markdown/CodeBlock';
import { BgAgentNoticeRow, SteerNote } from '../components/chat/FeedNotes';
import FileCards from '../components/chat/FileCards';
import MarkdownContent from '../components/markdown/MarkdownContent';
import { USER_BUBBLE_CLASS } from '../components/chat/MessageBubble';
import PlanCard from '../components/chat/PlanCard';
import SourcesBar from '../components/chat/SourcesBar';
import ThemeToggle from '../components/shell/ThemeToggle';
import ThinkingBlock from '../components/chat/ThinkingBlock';
import { AlertTriangleIcon, ChevronRightIcon, ClockIcon, LoaderIcon, TOOL_ICONS } from '../components/icons';

/** Added to <head> for this document. */
function useDocumentHardening(title: string | undefined) {
  useEffect(() => {
    const add = (attr: 'name' | 'httpEquiv', key: string, content: string) => {
      const meta = document.createElement('meta');
      meta[attr] = key;
      meta.content = content;
      document.head.appendChild(meta);
      return meta;
    };
    // The URL carries the token: external images and favicons must not get it in
    // a Referer. CSP last: from here on an injected handler or inline script
    // can't run, and no script could send a token elsewhere.
    const added = [
      add('name', 'referrer', 'no-referrer'),
      add('name', 'robots', 'noindex'),
      add('httpEquiv', 'Content-Security-Policy',
        "script-src 'self'; object-src 'none'; base-uri 'none'; form-action 'none'; connect-src 'self'"),
    ];
    return () => added.slice(0, 2).forEach(m => m.remove());
  }, []);

  useEffect(() => {
    if (title) document.title = `${title} · Javis`;
  }, [title]);
}

function ToolRow({ call, responses }: { call: Segment; responses: Segment[] }) {
  const command = call.command || call.content;
  const toolType = classifyCommand(command);
  const { label, detail } = toolLabelParts(command, toolType, call.description);
  const Icon = TOOL_ICONS[toolType];
  const failed = responses.some(r => r.exitCode != null && r.exitCode !== 0);
  return (
    <details className="group/tool my-0.5">
      <summary className="flex items-center gap-2 px-1 py-1 rounded-md cursor-pointer select-none text-[13px] text-ink2 hover:bg-wash [&::-webkit-details-marker]:hidden list-none">
        <ChevronRightIcon className="w-3 h-3 flex-shrink-0 text-ink3 transition-transform group-open/tool:rotate-90" />
        <Icon className="w-3.5 h-3.5 flex-shrink-0 text-ink3" />
        <span className="min-w-0 truncate" title={detail ?? undefined}>{label}</span>
        {failed && <span className="flex-shrink-0 text-xs text-bad">失败</span>}
      </summary>
      <div className="pl-5">
        <CodeBlock language="bash" code={command} maxLines={12} />
        {responses.map((r, i) => {
          const parsed = parseToolResponse(r.responseText || r.content);
          const output = parsed.parsed ? [parsed.stdout, parsed.stderr].filter(Boolean).join('\n') : parsed.raw;
          return output.trim() ? <CodeBlock key={i} language="text" code={output} maxLines={20} /> : null;
        })}
      </div>
    </details>
  );
}

function ProcessSection({ segments, seconds }: { segments: Segment[]; seconds?: number | null }) {
  const responses = useMemo(() => {
    const byCall = new Map<number | undefined, Segment[]>();
    for (const s of segments) {
      if (s.type !== 'tool_resp') continue;
      byCall.set(s.toolIndex, [...(byCall.get(s.toolIndex) || []), s]);
    }
    return byCall;
  }, [segments]);
  const [open, setOpen] = useState(false);

  return (
    <TurnProcess segments={segments} seconds={seconds} open={open} onToggle={() => setOpen(o => !o)}>
      {open && segments.map((seg, i) => {
          switch (seg.type) {
            case 'think':
              return <ThinkingBlock key={i} content={seg.content} isPending={false} startTime={seg.startTime}
                                    durationSec={Math.max(0, (segments[i + 1]?.startTime ?? seg.startTime) - seg.startTime)} />;
            case 'tool_call':
              return <ToolRow key={i} call={seg} responses={responses.get(seg.toolIndex) || []} />;
            case 'answer':
              return seg.content.trim() ? <div key={i} className="mb-2"><MarkdownContent content={seg.content} /></div> : null;
            case 'steer':
              return <SteerNote key={i} text={seg.content} />;
            case 'notice':
              return <BgAgentNoticeRow key={i} content={seg.content} />;
            default:
              return null;
          }
      })}
    </TurnProcess>
  );
}

function AssistantTurn({ message, allFiles }: { message: SharedMessage; allFiles: Record<string, string> }) {
  const files = useMemo(() => message.files || {}, [message.files]);
  const sources = useMemo(() => sharedSources(message.sources), [message.sources]);
  const sourcesMap = useMemo(() => new Map(sources.map(s => [normalizeUrl(s.url), s])), [sources]);
  const resolver = useMemo(() => buildFileResolver(files, allFiles, undefined, null), [files, allFiles]);

  const segments = message.segments || [];
  const plan = [...segments].reverse().find(s => s.type === 'plan');
  // The final answer is message.content, shown below; what comes before the last
  // answer segment is the process, the chat's own split.
  let lastAnswer = segments.length - 1;
  while (lastAnswer >= 0 && !(segments[lastAnswer].type === 'answer' && segments[lastAnswer].content.trim())) lastAnswer--;
  const process = segments.slice(0, Math.max(lastAnswer, 0)).filter(s => s.type !== 'plan');

  return (
    <div className="mt-4">
      <div className="min-w-0">
        {plan && <PlanCard content={plan.content} isStreaming={false} />}
        <SourcesContext.Provider value={sourcesMap}>
          <FileRefContext.Provider value={resolver}>
            {process.length > 0 && <ProcessSection segments={process} seconds={message.processingTime} />}
            <MarkdownContent content={message.content} />
          </FileRefContext.Provider>
        </SourcesContext.Provider>
        {message.failed && (
          <div className="mt-3 flex items-center gap-1.5 text-[13px] text-warn">
            <AlertTriangleIcon className="w-3.5 h-3.5 flex-shrink-0" />这一轮没有正常完成，内容可能不完整
          </div>
        )}
        <FileCards files={files} />
        <div className="mt-3 -ml-2"><SourcesBar sources={sources} /></div>
      </div>
    </div>
  );
}

function Shell({ children }: { children: React.ReactNode }) {
  return (
    <div className="flex-1 min-w-0 overflow-y-auto">
      <header className="sticky top-0 z-20 bg-page/90 backdrop-blur">
        <div className="max-w-3xl mx-auto px-4 h-14 flex items-center justify-between gap-3">
          <a href="/" className="flex items-center gap-2 text-[15px] font-semibold text-ink">
            <JavisMark size={22} />Javis
          </a>
          <ThemeToggle />
        </div>
      </header>
      {/* Clipped: a citation's hidden hover card still counts as scrollable
          overflow, and made the whole page slide sideways on a phone. */}
      <main className="max-w-3xl mx-auto px-4 py-6 md:py-8 overflow-x-clip">{children}</main>
    </div>
  );
}

export default function SharePage() {
  const { token } = useParams();
  const [page, setPage] = useState<SharedPage | null>(null);
  const [state, setState] = useState<'loading' | 'missing' | 'error' | 'ready'>('loading');
  useDocumentHardening(page?.title);

  useEffect(() => {
    let stale = false;
    setState('loading');
    fetch(`/api/public/shares/${encodeURIComponent(token || '')}`)
      .then(async res => {
        if (stale) return;
        if (res.status === 404) { setState('missing'); return; }
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        const data: SharedPage = await res.json();
        if (stale) return;
        setPage(data);
        setState('ready');
      })
      .catch(() => { if (!stale) setState('error'); });
    return () => { stale = true; };
  }, [token]);

  // A file named in one turn can be the result of another.
  const allFiles = useMemo(
    () => Object.assign({}, ...(page?.messages || []).map(m => m.files || {})) as Record<string, string>,
    [page],
  );

  if (state !== 'ready' || !page) {
    return (
      <Shell>
        <div className="py-24 text-center text-sm text-ink2">
          {state === 'loading' ? <LoaderIcon className="w-5 h-5 mx-auto animate-spin-slow" />
            : state === 'missing' ? (
              <>
                <p className="text-base font-semibold text-ink">这个分享不存在或已被撤销</p>
                <p className="mt-2">请向分享者确认链接是否正确。</p>
              </>
            ) : '加载失败，请刷新重试。'}
        </div>
      </Shell>
    );
  }

  return (
    <PublicViewContext.Provider value={true}>
      <Shell>
        <div className="mb-8 pt-4">
          <h1 className="text-[26px] leading-tight font-semibold tracking-tight text-ink break-words">{page.title}</h1>
          <p className="mt-2 text-[13px] text-ink3">
            分享于 {new Date(page.updated_at).toLocaleDateString('zh-CN')}
          </p>
        </div>

        {page.messages.map((m, i) => m.role === 'user' ? (
          <div key={i} className="pt-8 first:pt-0">
            {m.source === 'scheduled' && (
              <div className="mb-1.5 flex items-center gap-1.5 text-xs text-ink3"><ClockIcon className="w-3.5 h-3.5" />定时任务自动发送</div>
            )}
            <div className={USER_BUBBLE_CLASS}>
              <MarkdownContent content={m.content} breaks />
            </div>
          </div>
        ) : (
          <AssistantTurn key={i} message={m} allFiles={allFiles} />
        ))}

        <footer className="mt-10 pt-5 border-t border-line text-center text-xs text-ink3">
          由 Javis 生成。AI 生成内容可能有误，请核查重要信息。
        </footer>
      </Shell>
    </PublicViewContext.Provider>
  );
}
