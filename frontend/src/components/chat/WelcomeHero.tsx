import { useState } from 'react';
import { useChatStore } from '../../store/chatStore';
import { useJavisStore } from '../../store/javisStore';
import { ArrowRightIcon } from '../icons';

// The Javis main line, empty: the three things only Javis does — a follow-up
// (dra-later), a watch (dra-watch), and a task it runs in the background
// (dra-task).
const JAVIS_PROMPTS = [
  ['提醒', '两小时后提醒我给客户回邮件'],
  ['盯着', '北京明天的预报一出现雨，就提醒我带伞'],
  ['去办', '调研本周 AI 圈的重要发布，整理成一份简报，做完告诉我'],
];

// An independent chat: the research assistant as it always was.
const EXAMPLE_PROMPTS = [
  ['检索', '调研今年全球人形机器人产业的最新进展，梳理头部公司、技术路线与融资动态'],
  ['分析', '对比主流大模型 API 的价格与性能变化，输出一份带表格的研究报告'],
  ['并行', '并行调研新能源汽车、光伏、储能三个赛道的本月动态，汇总成一份简报'],
];

/**
 * An empty conversation: one line, the composer, three ways to begin. The
 * composer itself is passed as children so it stays owned by ChatPage (which
 * tracks it with the --composer-inset ResizeObserver).
 */
export default function WelcomeHero({ children }: { children: React.ReactNode }) {
  const userName = useChatStore(s => s.userName);
  const setUserName = useChatStore(s => s.setUserName);
  const setComposerDraft = useChatStore(s => s.setComposerDraft);
  const mainlineId = useJavisStore(s => s.mainlineId);
  const currentConversationId = useChatStore(s => s.currentConversationId);
  // Both null on a new-chat draft before the Javis store loads (or for a
  // non-owner): that is not the main line.
  const onMainline = mainlineId !== null && mainlineId === currentConversationId;
  const prompts = onMainline ? JAVIS_PROMPTS : EXAMPLE_PROMPTS;
  const [editingName, setEditingName] = useState(false);
  const [nameDraft, setNameDraft] = useState('');
  const saveName = () => {
    const name = nameDraft.trim();
    if (name) setUserName(name);
    setEditingName(false);
  };

  return (
    <div className="w-full">
      <h2 className="text-[26px] md:text-[32px] font-semibold tracking-tight leading-tight text-ink">
        {onMainline ? '交代一件事。' : '想弄清楚什么？'}
      </h2>
      <p className="mt-2 mb-6 text-[15px] leading-relaxed text-ink2 max-w-[52ch]">
        {onMainline
          ? '提醒、盯梢、跟进，或者一件要花时间的活。我记着，做完来找你。'
          : mainlineId ? '这里是独立对话，不进主线：它不会跟进或提醒，记忆照常共用。' : '检索、分析、写报告、跑代码，结果都留在工作区里。'}
      </p>

      {children}

      <ul className="mt-5">
        {prompts.map(([label, text]) => (
          <li key={text}>
            <button onClick={() => setComposerDraft(text)}
                    className="group w-full flex items-baseline gap-4 px-1 py-2.5 text-left border-b border-line text-ink2 hover:text-ink transition-colors">
              <span className="w-9 flex-shrink-0 text-[13px] text-ink3">{label}</span>
              <span className="flex-1 min-w-0 text-sm leading-relaxed">{text}</span>
              <ArrowRightIcon className="w-4 h-4 self-center text-ink4 opacity-0 -translate-x-1 group-hover:opacity-100 group-hover:translate-x-0 transition-all" />
            </button>
          </li>
        ))}
      </ul>

      {!userName && (
        <div className="mt-5 px-1 text-[13px] text-ink3">
          {editingName ? (
            <span className="inline-flex items-center gap-2">
              <input autoFocus value={nameDraft} onChange={e => setNameDraft(e.target.value)}
                     onKeyDown={e => {
                       if (e.key === 'Enter' && !e.nativeEvent.isComposing) saveName();
                       if (e.key === 'Escape') setEditingName(false);
                     }}
                     onBlur={() => setEditingName(false)} placeholder="怎么称呼你？" className="field w-40 py-1" />
              <button onMouseDown={e => e.preventDefault()} onClick={saveName} className="btn-quiet btn-sm">确定</button>
            </span>
          ) : (
            <button onClick={() => { setNameDraft(''); setEditingName(true); }} className="hover:text-ink underline decoration-line2 underline-offset-[3px]">设置称呼</button>
          )}
        </div>
      )}
    </div>
  );
}
