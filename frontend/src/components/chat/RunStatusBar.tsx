/**
 * Above the composer while a turn runs: what the agent has going on besides
 * the step in front of you.
 *
 * - background sub-agents still running (`dra-subagent … --background`), with
 *   a live elapsed time — the turn does not end before they do; a name opens
 *   its live steps in the tool panel;
 * - messages you sent mid-run that the agent has not read yet (it reads them
 *   at its next step; long tool calls delay that);
 * - the model call failed and is being retried, with a countdown;
 * - the turn waits for the previous turn's workspace save to finish.
 *
 * All are transient run state (SSE / the steer POST), cleared with the turn.
 */
import { useEffect, useState } from 'react';
import { useChatStore } from '../../store/chatStore';
import { LoaderIcon } from '../icons';
import type { ModelRetryReason } from '../../types';

const RETRY_LABEL: Record<ModelRetryReason, string> = {
  connection: '模型连接中断',
  timeout: '模型响应超时',
  rate_limit: '模型服务限流',
  server_error: '模型服务暂时不可用',
  stream_cut: '模型响应被中断',
};

/** The live turn's tool call that started (or continued) a background agent. */
function openBgAgent(toolIndex: number, name: string) {
  const s = useChatStore.getState();
  const last = s.messages[s.messages.length - 1];
  if (last && last.role === 'assistant') s.openToolDetail(last.id, toolIndex, 'user', { name });
}

function fmt(sec: number): string {
  const s = Math.max(0, Math.floor(sec));
  return s >= 60 ? `${Math.floor(s / 60)}m${String(s % 60).padStart(2, '0')}s` : `${s}s`;
}

export default function RunStatusBar() {
  const isStreaming = useChatStore(s => s.isStreaming);
  const bgAgents = useChatStore(s => s.bgAgents);
  const pendingSteers = useChatStore(s => s.pendingSteers);
  const modelRetry = useChatStore(s => s.modelRetry);
  const workspaceWait = useChatStore(s => s.workspaceWait);
  const running = Object.values(bgAgents).filter(a => a.status === 'running');
  const [, tick] = useState(0);
  const ticking = running.length > 0 || !!modelRetry;

  useEffect(() => {
    if (!ticking) return;
    const t = setInterval(() => tick(n => n + 1), 1000);
    return () => clearInterval(t);
  }, [ticking]);

  if (!isStreaming || (running.length === 0 && pendingSteers.length === 0 && !modelRetry && !workspaceWait)) return null;
  const now = Date.now() / 1000;
  const retryIn = modelRetry ? Math.ceil(modelRetry.retryAt - now) : 0;

  return (
    <div className="w-full mb-1.5 flex flex-wrap items-center gap-1.5 text-xs" aria-live="polite">
      {workspaceWait && (
        <span
          className="inline-flex items-center gap-1.5 px-2.5 h-7 rounded-lg bg-wash text-ink2"
          title="上一轮回答后还在保存它的工作区；保存完成后这一轮从那里接着做"
        >
          <LoaderIcon className="w-3 h-3 animate-spin-slow" />
          正在等待上一轮的工作区保存完成…
        </span>
      )}
      {modelRetry && (
        <span className="inline-flex items-center gap-1.5 px-2.5 h-7 rounded-lg bg-warn-wash text-warn num">
          <LoaderIcon className="w-3 h-3 animate-spin-slow" />
          {RETRY_LABEL[modelRetry.reason] ?? '模型调用失败'}，
          {retryIn > 0 ? `${retryIn} 秒后重试` : '正在重试'}（第 {modelRetry.attempt} 次）
        </span>
      )}
      {running.length > 0 && (
        <span
          className="inline-flex items-center gap-1.5 px-2.5 h-7 rounded-lg bg-wash text-ink2"
          title="后台子代理在运行；它们完成前这一轮不会结束，结果会自动交给 Javis"
        >
          <LoaderIcon className="w-3 h-3 animate-spin-slow" />
          后台运行中：
          {running.map((a, i) => (
            <span key={a.name} className="num">
              {i > 0 && '、'}
              {a.toolIndex != null ? (
                <button
                  type="button"
                  onClick={() => openBgAgent(a.toolIndex!, a.name)}
                  className="underline decoration-dotted underline-offset-2 hover:text-ink2"
                  title="查看它的执行过程"
                >
                  {a.name}
                </button>
              ) : a.name}{' '}{fmt(now - a.startedAt)}
            </span>
          ))}
        </span>
      )}
      {pendingSteers.length > 0 && (
        <span
          className="inline-flex items-center gap-1 px-2.5 h-7 rounded-lg bg-wash text-ink2 max-w-full"
          title={pendingSteers.map(p => p.text).join('\n\n')}
        >
          已发送 {pendingSteers.length} 条补充，Javis 下一步会读到
          {pendingSteers.length === 1 && (
            <span className="truncate max-w-[16rem] text-ink3">：{pendingSteers[0].text}</span>
          )}
        </span>
      )}
    </div>
  );
}
