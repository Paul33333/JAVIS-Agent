/**
 * Above the composer: the agent is waiting for the USER.
 *
 * - kind 'question' (`dra-ask`): a card with the question, option buttons, a
 *   free-text answer and 跳过. The agent's tool call is parked until one is
 *   chosen or the timeout fires. This replaces the old desktop-only banner.
 * - kind 'desktop' (`dra-desktop ask-human`): the existing reminder banner
 *   when the desktop window is not visible. When it is visible, the panel's
 *   HandoffCard owns the controls and this renders nothing.
 *
 * The pending state is transient (an SSE event, replayed on re-attach); it is
 * never persisted. The tab title is flagged in App.tsx.
 */
import { useEffect, useState } from 'react';
import { useChatStore } from '../../store/chatStore';
import { useRemaining, fmtRemaining } from '../../hooks/useRemaining';
import type { HumanRequest } from '../../types';
import { HandIcon, CheckIcon, LoaderIcon } from '../icons';

/** Mirrors config.human_ask_answer_max_chars on the backend. */
const ANSWER_MAX_CHARS = 4000;

function QuestionCard({ request, error }: { request: HumanRequest; error: string | null }) {
  const answerHumanRequest = useChatStore(s => s.answerHumanRequest);
  const [text, setText] = useState('');
  const [submitting, setSubmitting] = useState(false);
  const remaining = useRemaining(request);

  useEffect(() => {
    setText('');
    setSubmitting(false);
  }, [request.requestId]);

  const submit = async (outcome: 'answered' | 'skipped', answer = '') => {
    if (submitting) return;
    setSubmitting(true);
    try {
      await answerHumanRequest(outcome, answer);
    } finally {
      setSubmitting(false);
    }
  };

  const canSubmit = text.trim().length > 0 && !submitting;

  return (
    <div
      id="human-request-bar"
      role="region"
      aria-label="Javis 在等你的回答"
      className={`w-full mb-2 px-4 pt-3 pb-3.5 rounded-2xl ${request.toJavis ? 'opacity-80' : ''} bg-warn-wash`}
    >
      <div className="flex items-center gap-2 text-warn">
        <HandIcon className={`w-4 h-4 flex-shrink-0 ${request.toJavis ? '' : 'animate-pulse'}`} />
        <span className="text-[13px] font-semibold">{request.toJavis ? '任务正在问 Javis' : '想跟你确认一件事'}</span>
        <span
          className="ml-auto text-xs num text-warn"
          title={request.toJavis ? 'Javis 答不上来，或超过这个时间，就会来问你；你也可以现在直接回答'
            : '超过这个时间没人回答，Javis 会按最合理的假设继续'}
        >
          {request.toJavis ? `Javis 没答就问你 ${remaining > 0 ? fmtRemaining(remaining) : ''}`
            : remaining > 0 ? `最多等你 ${fmtRemaining(remaining)}` : '已超时，Javis 会继续'}
        </span>
      </div>

      <div
        role="alert"
        className="mt-1.5 text-[15px] leading-relaxed text-ink whitespace-pre-wrap break-words max-h-36 overflow-y-auto"
      >
        {request.prompt || '请回答下面的问题'}
      </div>

      {request.options.length > 0 && (
        <div className="mt-2 flex flex-wrap gap-1.5">
          {request.options.map((opt, i) => (
            <button
              key={`${i}:${opt}`}
              type="button"
              disabled={submitting}
              onClick={() => submit('answered', opt)}
              className="btn-line bg-raised h-auto min-h-[32px] py-1.5 whitespace-normal text-left"
            >
              {opt}
            </button>
          ))}
        </div>
      )}

      <div className="mt-2 flex items-end gap-2">
        <textarea
          id="human-request-input"
          value={text}
          onChange={e => setText(e.target.value)}
          onKeyDown={e => {
            // Enter submits; Shift+Enter is a newline; never submit mid-IME.
            if (e.key === 'Enter' && !e.shiftKey && !e.nativeEvent.isComposing) {
              e.preventDefault();
              if (canSubmit) submit('answered', text.trim());
            }
          }}
          rows={2}
          maxLength={ANSWER_MAX_CHARS}
          aria-label="回答"
          placeholder="也可以直接输入回答…"
          className="flex-1 min-w-0 w-auto resize-none field"
        />
        <div className="flex flex-col gap-1.5 flex-shrink-0">
          <button
            type="button"
            onClick={() => submit('answered', text.trim())}
            disabled={!canSubmit}
            className="btn-solid"
          >
            {submitting ? <LoaderIcon className="w-3.5 h-3.5 animate-spin" /> : <CheckIcon className="w-3.5 h-3.5" />}
            提交回答
          </button>
          <button
            type="button"
            onClick={() => submit('skipped')}
            disabled={submitting}
            className="btn-quiet"
          >
            跳过
          </button>
        </div>
      </div>

      {request.defaultAnswer && (
        <div className="mt-1.5 text-xs text-ink2">
          若未回答，Javis 将按「{request.defaultAnswer}」继续
        </div>
      )}
      {error && (
        <div className="mt-1.5 text-xs text-bad">{error}</div>
      )}
    </div>
  );
}

export default function HumanRequestBar() {
  const humanRequest = useChatStore(s => s.humanRequest);
  const humanRequestError = useChatStore(s => s.humanRequestError);
  // The QUESTION card is always shown. The desktop reminder is only needed
  // when the panel (which owns the hand-off card) is not on screen.
  const desktopVisible = useChatStore(
    s => s.desktopOpen && !!s.desktopStreamUrl && !s.previewFile,
  );
  const openDesktop = useChatStore(s => s.openDesktop);

  if (!humanRequest) return null;
  if (humanRequest.kind === 'question') {
    return <QuestionCard request={humanRequest} error={humanRequestError} />;
  }
  if (desktopVisible) return null;

  // Desktop hand-off, panel hidden: make the blocked agent impossible to miss
  // and one click away.
  return (
    <button
      type="button"
      onClick={openDesktop}
      className="w-full mb-2 flex items-center gap-2.5 px-3.5 py-2.5 rounded-2xl bg-warn-wash text-left hover:brightness-95 transition-colors"
    >
      <HandIcon className="w-4 h-4 text-warn flex-shrink-0 animate-pulse" />
      <span className="min-w-0 flex-1">
        <span className="block text-[13px] font-semibold text-warn">Javis 在等你帮忙</span>
        <span className="block text-xs text-warn truncate">{humanRequest.prompt}</span>
      </span>
      <span className="flex-shrink-0 px-2.5 py-1 rounded-lg bg-warn text-page text-xs font-semibold">去操作</span>
    </button>
  );
}
