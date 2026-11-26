/**
 * Rate a Javis notice: 有用 / 不必打扰, plus an optional note why
 * (javis.md §P3.24). The rating is data: Javis reads it in its next main-line
 * turn and keeps the lessons in its own rules file; it never starts a turn.
 *
 * Used by the toast (compact: the note field appears once a rating is
 * chosen) and by the 通知 tab of the Javis 后台 page (the note always shows
 * once rated). Clicking the chosen rating again clears it.
 */
import { useEffect, useState } from 'react';
import { useJavisStore, type JavisNotice, type NoticeFeedback } from '../../store/javisStore';

export const FEEDBACK_LABEL: Record<NoticeFeedback, string> = { useful: '有用', unwanted: '不必打扰' };
const NOTE_MAX = 300;

export function nextFeedback(current: NoticeFeedback | null | undefined, clicked: NoticeFeedback): NoticeFeedback | null {
  return current === clicked ? null : clicked;
}

export default function JavisNoticeRating({ notice, compact = false, onRated }: {
  notice: JavisNotice;
  compact?: boolean;
  onRated?: (n: JavisNotice) => void;
}) {
  const [feedback, setFeedback] = useState<NoticeFeedback | null>(notice.feedback ?? null);
  const [note, setNote] = useState(notice.feedback_note ?? '');
  const [saved, setSaved] = useState(notice.feedback_note ?? '');
  const [busy, setBusy] = useState(false);
  useEffect(() => {
    setFeedback(notice.feedback ?? null);
    setNote(notice.feedback_note ?? '');
    setSaved(notice.feedback_note ?? '');
  }, [notice.id, notice.feedback, notice.feedback_note]);

  const save = async (fb: NoticeFeedback | null, text: string) => {
    setBusy(true);
    const r = await useJavisStore.getState().rateNotice(notice.id, fb, fb ? text : undefined);
    setBusy(false);
    if (!r) return;
    setFeedback(r.feedback ?? null);
    setSaved(r.feedback_note ?? '');
    if (!r.feedback) setNote('');
    onRated?.(r);
  };
  const saveNote = () => { if (feedback && note.trim() !== saved) save(feedback, note.trim()); };

  return (
    <div className="flex flex-col gap-1.5 w-full max-w-md" data-testid="javis-notice-rating">
      <div className="flex items-center gap-0.5 -ml-2">
        {(['useful', 'unwanted'] as NoticeFeedback[]).map(fb => (
          <button key={fb} disabled={busy} onClick={() => save(nextFeedback(feedback, fb), note.trim())}
                  aria-pressed={feedback === fb}
                  title={feedback === fb ? '再点一次取消' : fb === 'useful' ? '这条值得打扰我' : '这类事不用打扰我'}
                  className={`h-7 px-2 rounded-md text-xs transition-colors disabled:opacity-50 ${
                    feedback === fb ? (fb === 'useful' ? 'bg-ok-wash text-ok font-medium' : 'bg-warn-wash text-warn font-medium') : 'text-ink3 hover:text-ink hover:bg-wash'}`}>
            {FEEDBACK_LABEL[fb]}
          </button>
        ))}
        {compact && feedback && !busy && <span className="text-xs text-ink3 ml-1">已记下</span>}
      </div>
      {feedback && (
        <input value={note} maxLength={NOTE_MAX} onChange={e => setNote(e.target.value)}
               onBlur={saveNote}
               onKeyDown={e => { if (e.key === 'Enter') { e.preventDefault(); saveNote(); (e.target as HTMLInputElement).blur(); } }}
               placeholder={feedback === 'unwanted' ? '为什么不必？（可选，回车保存）例如：小于 1% 的波动别报' : '补一句原因（可选，回车保存）'}
               className="field py-1 text-xs" />
      )}
    </div>
  );
}
