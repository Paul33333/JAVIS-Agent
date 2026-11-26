/**
 * Right-side live desktop window (computer use).
 *
 * Embeds the noVNC stream of the turn's E2B desktop sandbox. The
 * `desktop_stream` SSE event auto-opens this panel (that is the 旁观 point of
 * the feature); the top-bar 桌面 button reopens it after a close.
 *
 * By default the stream is VIEW-ONLY (read-only 旁观). 接管 hands the mouse
 * to the human: the server holds the desktop's input lock, the agent's next
 * GUI action blocks until release, and the iframe switches to the full
 * control URL (same server, same password — view_only is a client-side flag).
 *
 * When the AGENT asks for help (`dra-desktop ask-human`), a guidance card
 * replaces the generic 接管/释放 controls and walks a non-technical user
 * through it: ① 开始操作 (takes control) → ② do the step on the desktop →
 * ③ 我已完成 (answers the agent and hands the mouse back) — or 跳过.
 *
 * Both URLs carry the stream password — a live credential. They are used
 * ONLY as this iframe's src: never rendered as text, never copied, never
 * persisted. The stream (and the sandbox behind it) dies at turn end, so the
 * store drops them on complete/error/stop/conversation switch.
 */
import { useState } from 'react';
import { useChatStore } from '../../store/chatStore';
import { useRemaining, fmtRemaining } from '../../hooks/useRemaining';
import type { HumanRequest } from '../../types';
import { useResizablePanel, ResizeHandle } from '../../hooks/useResizablePanel';
import { MonitorIcon, XIcon, LoaderIcon, HandIcon, CheckIcon } from '../icons';

function HandoffCard({ handoff, inControl }: { handoff: HumanRequest; inControl: boolean }) {
  const takeoverBusy = useChatStore(s => s.takeoverBusy);
  const requestTakeover = useChatStore(s => s.requestTakeover);
  const answerHumanRequest = useChatStore(s => s.answerHumanRequest);
  const remaining = useRemaining(handoff);
  const [answering, setAnswering] = useState<'answered' | 'skipped' | null>(null);

  const answer = async (o: 'answered' | 'skipped') => {
    setAnswering(o);
    try { await answerHumanRequest(o); } finally { setAnswering(null); }
  };

  // Which step the user is on: 1 = not yet in control, 2/3 = operating.
  const step = inControl ? 2 : 1;
  const steps = [
    '点击「开始操作」，鼠标键盘交给你',
    '在下方桌面里完成上面这件事',
    '做完点「我已完成」，Javis 会接着往下做',
  ];

  return (
    <div className="px-4 py-3 border-b border-warn/30 bg-warn-wash flex-shrink-0">
      <div className="flex items-center gap-2 text-warn">
        <HandIcon className="w-4 h-4 flex-shrink-0" />
        <span className="text-sm font-semibold">Javis 需要你帮一下忙</span>
        {remaining > 0 && (
          <span
            className="ml-auto text-xs num text-warn"
            title="超过这个时间没人响应，Javis 会换别的办法继续"
          >
            最多等你 {fmtRemaining(remaining)}
          </span>
        )}
      </div>

      {/* What to do — the agent's own words */}
      <div className="mt-2 px-3 py-2 rounded-lg bg-raised/80 border border-warn/30 text-[13px] leading-relaxed text-ink whitespace-pre-wrap break-words">
        {handoff.prompt || '请在下方桌面中完成当前步骤'}
      </div>

      {/* How — three steps, current one highlighted */}
      <ol className="mt-2.5 space-y-1">
        {steps.map((text, i) => {
          const n = i + 1;
          const done = n < step;
          const current = n === step || (inControl && n === 3);
          return (
            <li key={n} className={`flex items-center gap-2 text-xs ${
              current ? 'text-warn font-medium'
                : done ? 'text-ink3 line-through'
                  : 'text-ink2'
            }`}>
              <span className={`flex items-center justify-center w-4 h-4 rounded-full text-xs flex-shrink-0 ${
                done ? 'bg-ok text-page'
                  : current ? 'bg-warn text-page'
                    : 'bg-wash2 text-ink2'
              }`}>
                {done ? <CheckIcon className="w-2.5 h-2.5" /> : n}
              </span>
              {text}
            </li>
          );
        })}
      </ol>

      <div className="mt-3 flex items-center gap-2">
        {inControl ? (
          <button
            onClick={() => answer('answered')}
            disabled={!!answering}
            className="flex items-center gap-1.5 px-3.5 py-1.5 rounded-lg bg-ok hover:brightness-95 text-page text-[13px] font-semibold transition-colors disabled:opacity-60"
          >
            {answering === 'answered' ? <LoaderIcon className="w-3.5 h-3.5 animate-spin" /> : <CheckIcon className="w-3.5 h-3.5" />}
            我已完成，交还给 Javis
          </button>
        ) : (
          <button
            onClick={requestTakeover}
            disabled={takeoverBusy}
            className="flex items-center gap-1.5 px-3.5 py-1.5 rounded-lg bg-warn hover:brightness-95 text-page text-[13px] font-semibold transition-colors disabled:opacity-60"
          >
            {takeoverBusy ? <LoaderIcon className="w-3.5 h-3.5 animate-spin" /> : <HandIcon className="w-3.5 h-3.5" />}
            {takeoverBusy ? '正在交接…' : '开始操作'}
          </button>
        )}
        <button
          onClick={() => answer('skipped')}
          disabled={!!answering}
          className="px-2.5 py-1.5 rounded-lg text-xs text-ink2 hover:bg-warn-wash transition-colors disabled:opacity-60"
          title="不做这一步，Javis 会换别的办法或在回答里说明"
        >
          {answering === 'skipped' ? '提交中…' : '跳过这一步'}
        </button>
      </div>
      {inControl && (
        <p className="mt-2 text-xs text-warn">
          提示：直接在下方画面里点击、打字即可，就像操作自己的电脑。
        </p>
      )}
    </div>
  );
}

export default function DesktopPanel({ url }: { url: string }) {
  const closeDesktop = useChatStore(s => s.closeDesktop);
  const isStreaming = useChatStore(s => s.isStreaming);
  const desktopControlUrl = useChatStore(s => s.desktopControlUrl);
  const takeoverBusy = useChatStore(s => s.takeoverBusy);
  const takeoverActive = useChatStore(s => s.takeoverActive);
  const takeoverError = useChatStore(s => s.takeoverError);
  // Only a DESKTOP hand-off replaces the generic panel controls; a dra-ask
  // question has its own card above the composer and must not suppress them.
  const handoff = useChatStore(s =>
    s.humanRequest?.kind === 'desktop' ? s.humanRequest : null);
  const humanRequestError = useChatStore(s => s.humanRequestError);
  const requestTakeover = useChatStore(s => s.requestTakeover);
  const releaseTakeover = useChatStore(s => s.releaseTakeover);

  const inControl = !!desktopControlUrl;
  // Taken over, but not by this tab's iframe (another tab, or this page was
  // refreshed mid-takeover): the agent is parked all the same. Offer to pick
  // the control back up here (the takeover endpoint is idempotent) or release.
  const heldElsewhere = takeoverActive && !inControl;

  // 16:9 desktop — wider default than the text-centric panels.
  const { widthStyle, handleProps } = useResizablePanel({
    storageKey: 'dra-panel-width-desktop',
    defaultWidth: 560,
    minWidth: 380,
    maxWidth: 900,
  });

  return (
    <div
      className="flex fixed inset-0 z-40 w-full bg-page flex-col h-full
                 lg:relative lg:flex-shrink-0 lg:border-l lg:border-line"
      style={widthStyle}
    >
      <ResizeHandle {...handleProps} />

      {/* Header */}
      <div className="flex items-center justify-between pl-4 pr-2 h-[52px] border-b border-line flex-shrink-0">
        <div className="flex items-center gap-2 min-w-0">
          <MonitorIcon className="w-4 h-4 text-ink3 flex-shrink-0" />
          <span className="text-sm font-semibold text-ink">虚拟桌面</span>
          <span className="flex items-center gap-1.5 text-ok text-xs font-medium flex-shrink-0">
            <span className={`w-1.5 h-1.5 rounded-full bg-ok ${isStreaming ? 'animate-pulse' : ''}`} />
            实时
          </span>
          <span className="text-xs text-ink3 truncate">
            {inControl ? '你在操作' : heldElsewhere ? '已被接管' : handoff ? '等你操作' : '只读旁观'}
          </span>
        </div>
        <div className="flex items-center gap-1.5 flex-shrink-0">
          {/* During an agent hand-off the card owns the controls — two sets of
              buttons for the same mouse would only confuse. */}
          {!handoff && heldElsewhere && (
            <button
              onClick={requestTakeover}
              disabled={takeoverBusy}
              className="flex items-center gap-1 pl-2 pr-2.5 py-1 rounded-lg border border-ok/30 bg-ok-wash text-ok text-xs font-medium hover:brightness-95 transition-colors disabled:opacity-60"
              title="在此窗口继续操作"
            >
              在此操作
            </button>
          )}
          {!handoff && (inControl || heldElsewhere ? (
            <button
              onClick={releaseTakeover}
              className="flex items-center gap-1 pl-2 pr-2.5 py-1 rounded-lg border border-warn/30 bg-warn-wash text-warn text-xs font-medium hover:brightness-95 transition-colors"
              title="把鼠标键盘交还给 Javis"
            >
              交还给 Javis
            </button>
          ) : (
            <button
              onClick={requestTakeover}
              disabled={takeoverBusy}
              className="flex items-center gap-1 pl-2 pr-2.5 py-1 rounded-lg border border-ok/30 bg-ok-wash text-ok text-xs font-medium hover:brightness-95 transition-colors disabled:opacity-60"
              title="暂停 Javis 的桌面操作，由你亲自操作"
            >
              {takeoverBusy && <LoaderIcon className="w-3 h-3 animate-spin" />}
              {takeoverBusy ? '等待 Javis 停手…' : '我来操作'}
            </button>
          ))}
          <button
            onClick={closeDesktop}
            className="icon-btn"
            title="关闭桌面窗口（本轮结束前可随时重新打开）"
          >
            <XIcon className="w-4 h-4" />
          </button>
        </div>
      </div>

      {handoff && <HandoffCard handoff={handoff} inControl={inControl} />}

      {/* Self-initiated takeover banner (no hand-off) */}
      {!handoff && (inControl || heldElsewhere) && (
        <div className="px-4 py-2 text-xs text-warn bg-warn-wash border-b border-warn/30 flex-shrink-0">
          {inControl
            ? '现在由你操作：Javis 的桌面动作已暂停，它会等你 · 操作完点右上角「交还给 Javis」'
            : '桌面正被你在另一个窗口（或刷新前）操作，Javis 在等待 · 可点「在此操作」继续，或「交还给 Javis」'}
          {' · 太久没交还会自动交还'}
        </div>
      )}
      {takeoverError && !inControl && (
        <div className="px-4 py-2 text-xs text-bad bg-bad-wash border-b border-bad/30 flex-shrink-0">
          {takeoverError.includes('正在执行') ? 'Javis 正在做一个动作，几秒后再点一次即可' : `操作失败：${takeoverError}`}
        </div>
      )}
      {humanRequestError && handoff && (
        <div className="px-4 py-2 text-xs text-bad bg-bad-wash border-b border-bad/30 flex-shrink-0">
          {humanRequestError}
        </div>
      )}

      {/* Live desktop — ringed while the user is driving */}
      <div className={`flex-1 min-h-0 bg-page ${inControl ? 'ring-2 ring-inset ring-warn/25' : ''}`}>
        <iframe
          src={inControl ? desktopControlUrl : url}
          title="虚拟桌面"
          className="w-full h-full border-0 block"
          allow="fullscreen"
          referrerPolicy="no-referrer"
        />
      </div>

      {/* Footer hint */}
      <div className="px-4 py-2 text-xs text-ink3 border-t border-line flex-shrink-0">
        {inControl
          ? '你正在操作这台云端电脑 · 完成后记得交还，Javis 才能继续'
          : handoff
            ? 'Javis 已暂停，正在等你 · 先点上方「开始操作」'
            : '这是 Javis 正在使用的云端电脑，你可以随时观看 · 需要时可点「我来操作」亲自上手 · 本轮结束后自动关闭'}
      </div>
    </div>
  );
}
