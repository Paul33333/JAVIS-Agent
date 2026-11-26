/**
 * 技能草稿 — the agent (skill-creator) wrote a skill into this turn's
 * `outputs/skills/<dir>/`. A card per draft under the answer; 查看并保存
 * opens a dialog with the whole SKILL.md and the file list, and only the
 * user's 保存为技能 stores it (the agent can never save a skill itself).
 */
import { useEffect, useState } from 'react';
import { createPortal } from 'react-dom';
import { Link } from 'react-router-dom';
import { draftDirs, useSkillStore, type Skill, type SkillDraft } from '../../store/skillStore';
import { useChatStore } from '../../store/chatStore';
import { useProjectStore, formatBytes } from '../../store/projectStore';
import { TaskApiError } from '../../store/taskStore';
import MarkdownContent from '../markdown/MarkdownContent';
import { skillGhostBtn, skillPrimaryBtn } from '../skills/skillStyles';
import { FileTypeIcon, PuzzleIcon, XIcon } from '../icons';

/** SKILL.md → body without the frontmatter. */
export function skillBody(text: string): string {
  const m = text.replace(/^\ufeff/, '').match(/^---[ \t]*\r?\n[\s\S]*?\r?\n---[ \t]*(?:\r?\n|$)/);
  return m ? text.replace(/^\ufeff/, '').slice(m[0].length) : text;
}

/** 作用范围: every conversation, or one project. */
export function ScopeSelect({ value, onChange, disabled }: {
  value: string | null; onChange: (projectId: string | null) => void; disabled?: boolean;
}) {
  const projects = useProjectStore(s => s.projects);
  const loaded = useProjectStore(s => s.loaded);
  useEffect(() => { if (!loaded) useProjectStore.getState().fetchProjects(); }, [loaded]);
  return (
    <select value={value || ''} disabled={disabled} aria-label="作用范围"
            onChange={e => onChange(e.target.value || null)}
            className="text-xs rounded-lg border border-line bg-raised px-2 py-1 text-ink2 max-w-[220px]">
      <option value="">所有对话</option>
      {projects.map(p => <option key={p.id} value={p.id}>仅项目「{p.name}」</option>)}
    </select>
  );
}

function DraftDialog({ conversationId, dir, onClose }: { conversationId: string; dir: string; onClose: () => void }) {
  const convProject = useChatStore(s => s.conversations.find(c => c.id === conversationId)?.project_id ?? null);
  const [draft, setDraft] = useState<SkillDraft | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [projectId, setProjectId] = useState<string | null>(convProject);
  const [busy, setBusy] = useState(false);
  const [saved, setSaved] = useState<Skill | null>(null);

  useEffect(() => {
    useSkillStore.getState().drafts(conversationId)
      .then(list => {
        const d = list.find(x => x.dir === dir);
        if (d) setDraft(d); else setError('这个技能草稿已不在对话的结果文件里');
      })
      .catch(err => setError(err instanceof Error ? err.message : '加载草稿失败'));
  }, [conversationId, dir]);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => { if (e.key === 'Escape') onClose(); };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [onClose]);

  const save = async () => {
    if (!draft) return;
    setBusy(true);
    setError(null);
    try {
      setSaved(await useSkillStore.getState().saveDraft(conversationId, dir, !!draft.existing, projectId));
    } catch (err) {
      setError(err instanceof TaskApiError && err.status === 409
        ? `${err.message}（刚刚有同名技能被创建，请关闭后重试）`
        : err instanceof Error ? err.message : '保存失败');
    } finally {
      setBusy(false);
    }
  };

  return createPortal(
    <div className="fixed inset-0 z-50 flex items-center justify-center p-4 bg-black/30" onClick={onClose}>
      <div role="dialog" aria-modal="true" aria-label="技能草稿"
           onClick={e => e.stopPropagation()}
           className="w-full max-w-2xl max-h-[88vh] flex flex-col rounded-2xl border border-line bg-raised shadow-xl">
        <div className="flex items-center gap-2 px-5 py-3 border-b border-line">
          <PuzzleIcon className="w-4 h-4 text-ink2" />
          <h2 className="text-sm font-semibold text-ink">
            技能草稿 · <span className="font-mono">{draft?.name || dir}</span>
          </h2>
          <button onClick={onClose} aria-label="关闭" className="ml-auto p-1 rounded text-ink3 hover:text-ink2">
            <XIcon className="w-4 h-4" />
          </button>
        </div>

        <div className="flex-1 min-h-0 overflow-y-auto px-5 py-4 space-y-3">
          {!draft && !error && <p className="text-xs text-ink3">加载中…</p>}
          {saved ? (
            <div className="py-6 text-center space-y-2">
              <p className="text-sm text-ink">
                已保存为技能 <span className="font-mono">{saved.name}</span>
                {saved.version && saved.version > 1 ? `（第 ${saved.version} 版）` : ''}
              </p>
              <p className="text-xs text-ink3">之后的对话里，任务合适时 Javis 会自动使用它；也可以在输入框里输入 / 指定。</p>
            </div>
          ) : draft && (
            <>
              {draft.description && <p className="text-sm text-ink2 leading-relaxed">{draft.description}</p>}
              {draft.error && (
                <p className="text-xs text-bad">草稿有问题，不能保存：{draft.error}。可以请 Javis 修改后再保存。</p>
              )}
              {draft.existing && (
                <p className="text-xs text-warn bg-warn-wash rounded-lg px-3 py-2">
                  你已有同名技能 <span className="font-mono">{draft.existing.name}</span>（第 {draft.existing.version} 版）——
                  保存后会成为它的新版本，旧版本可以在技能页的历史里恢复。
                </p>
              )}
              <p className="text-xs text-ink3">
                这是 Javis 写的草稿，保存前请看一遍：技能会作为指令出现在之后的对话里。
              </p>
              <div className="rounded-xl border border-line px-4 py-3 text-sm">
                <MarkdownContent content={skillBody(draft.skill_md)} />
              </div>
              <ul className="text-xs space-y-1">
                {draft.files.map(f => (
                  <li key={f.path} className="flex items-center gap-2">
                    <FileTypeIcon name={f.path} className="w-3.5 h-3.5" />
                    <span className="font-mono text-ink2">{f.path}</span>
                    {f.size != null && <span className="text-ink3 num">{formatBytes(f.size)}</span>}
                  </li>
                ))}
              </ul>
            </>
          )}
          {error && <p className="text-xs text-bad">{error}</p>}
        </div>

        <div className="flex items-center gap-2 px-5 py-3 border-t border-line">
          {saved ? (
            <>
              <Link to={`/skills/${saved.ref}`} onClick={onClose} className={`${skillGhostBtn} ml-auto`}>查看技能</Link>
              <button className={skillPrimaryBtn} onClick={onClose}>完成</button>
            </>
          ) : (
            <>
              {draft && !draft.existing && (
                <label className="flex items-center gap-2 text-xs text-ink2">
                  作用范围 <ScopeSelect value={projectId} onChange={setProjectId} />
                </label>
              )}
              <button className={`${skillGhostBtn} ml-auto`} onClick={onClose}>取消</button>
              <button className={skillPrimaryBtn} onClick={save} disabled={!draft || !!draft.error || busy}>
                {busy ? '保存中…' : draft?.existing ? '保存为新版本' : '保存为技能'}
              </button>
            </>
          )}
        </div>
      </div>
    </div>,
    document.body,
  );
}

/** The draft cards under an answer (nothing when the turn wrote no draft). */
export default function SkillDraftCards({ filesUrl }: { filesUrl: Record<string, string> }) {
  const conversationId = useChatStore(s => s.currentConversationId);
  const [open, setOpen] = useState<string | null>(null);
  const dirs = draftDirs(filesUrl);
  if (!dirs.length || !conversationId) return null;
  return (
    <div className="mt-3 space-y-2">
      {dirs.map(dir => (
        <div key={dir} className="flex items-center gap-3 rounded-xl border border-line bg-wash px-4 py-3">
          <PuzzleIcon className="w-5 h-5 text-ink2 flex-shrink-0" />
          <div className="flex-1 min-w-0">
            <p className="text-sm font-medium text-ink">
              技能草稿 · <span className="font-mono">{dir}</span>
            </p>
            <p className="text-xs text-ink2">看过内容后保存，之后的对话就能用上这个做法。</p>
          </div>
          <button className={skillPrimaryBtn} onClick={() => setOpen(dir)}>查看并保存</button>
        </div>
      ))}
      {open && <DraftDialog conversationId={conversationId} dir={open} onClose={() => setOpen(null)} />}
    </div>
  );
}
