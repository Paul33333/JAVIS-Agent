/**
 * One memory scope's files: list, read (Markdown), edit, rename, delete,
 * history + roll back, and create. Used by the 记忆 page (the user's own
 * memory) and the project page (project memory).
 */
import { useEffect, useState } from 'react';
import {
  getScope, revisionActor, useMemoryStore,
  type MemoryFile, type MemoryRevision,
} from '../../store/memoryStore';
import { formatBytes } from '../../store/projectStore';
import MarkdownContent from '../markdown/MarkdownContent';
import { formatShareTime } from '../share/ShareManager';
import { HistoryIcon, PencilIcon, PlusIcon, Trash2Icon } from '../icons';

const btn = 'btn btn-sm';
const ghost = 'btn-quiet btn-sm';
const primary = 'btn-solid btn-sm';
const input = 'field';

type Mode = 'view' | 'edit' | 'history';

export default function MemoryManager({ projectId = null }: { projectId?: string | null }) {
  const scope = useMemoryStore(s => getScope(s.scopes, projectId));
  const fetchScope = useMemoryStore(s => s.fetchScope);
  const [openId, setOpenId] = useState<string | null>(null);
  const [creating, setCreating] = useState(false);

  useEffect(() => { fetchScope(projectId); }, [projectId, fetchScope]);

  const open = scope.files.find(f => f.id === openId) || null;
  const usage = scope.usage;

  return (
    <div>
      <div className="flex items-center justify-between gap-2 mb-2">
        <span className="text-xs text-ink3 num">
          {usage && `${usage.files} / ${usage.max_files} 个文件 · ${formatBytes(usage.bytes)} / ${formatBytes(usage.max_bytes)}`}
        </span>
        {!creating && (
          <button className={ghost} onClick={() => { setCreating(true); setOpenId(null); }}>
            <PlusIcon className="w-3.5 h-3.5" />新建
          </button>
        )}
      </div>

      {scope.error && <p className="text-xs text-bad mb-2">{scope.error}</p>}

      {creating && (
        <NewFile projectId={projectId}
                 suggest={scope.files.some(f => f.core) ? '' : scope.coreFile}
                 onDone={id => { setCreating(false); if (id) setOpenId(id); }} />
      )}

      {!scope.loaded ? (
        <p className="text-xs text-ink3 py-4">加载中…</p>
      ) : scope.files.length === 0 && !creating ? (
        <div className="py-4">
          <p className="text-[13px] text-ink2 leading-relaxed max-w-[60ch]">
            还没有记忆。对话中遇到值得长期记住的内容（你的偏好、课题进展），Javis 会自动写在这里；
            你也可以自己新建，比如 <code className="text-ink2">{scope.coreFile || 'profile.md'}</code>。
          </p>
        </div>
      ) : (
        <ul className="divide-y divide-line">
          {scope.files.map(f => (
            <li key={f.id}>
              <button
                onClick={() => setOpenId(openId === f.id ? null : f.id)}
                aria-expanded={openId === f.id}
                className="group w-full text-left py-3.5">
                <div className="flex items-center gap-2">
                  <span className="text-[15px] font-medium text-ink truncate group-hover:underline decoration-line2 underline-offset-4">{f.name}</span>
                  {f.core && (
                    <span title="每轮对话都会完整带上" className="text-xs text-ink3">每轮带上</span>
                  )}
                  <span className="ml-auto text-xs text-ink3 num flex-shrink-0">
                    {formatBytes(f.size)} · {formatShareTime(f.updated_at)}
                  </span>
                </div>
                {f.description && (
                  <p className="mt-0.5 text-[13px] text-ink2 truncate">{f.description}</p>
                )}
              </button>
              {open?.id === f.id && <FileDetail key={f.id} file={f} onDeleted={() => setOpenId(null)} />}
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

function NewFile({ projectId, suggest, onDone }: {
  projectId: string | null; suggest: string; onDone: (id: string | null) => void;
}) {
  const create = useMemoryStore(s => s.create);
  const [name, setName] = useState(suggest);
  const [content, setContent] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const submit = async () => {
    const n = name.trim();
    if (!n) return;
    setBusy(true);
    setError(null);
    try {
      const f = await create(/\.(md|txt)$/i.test(n) ? n : `${n}.md`, content, projectId);
      onDone(f.id);
    } catch (err) {
      setError(err instanceof Error ? err.message : '创建失败');
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="mb-4 rounded-xl border border-line p-4 space-y-3">
      <input value={name} onChange={e => setName(e.target.value)} placeholder="文件名，如 ev-batteries.md"
             aria-label="文件名" className={input} autoFocus />
      <textarea value={content} onChange={e => setContent(e.target.value)} rows={6}
                placeholder={'第一行写一句描述，Javis 看到的文件列表里会显示它。\n例如：# 储能课题档案'}
                aria-label="内容" className={`${input} resize-y font-mono text-[13px]`} />
      {error && <p className="text-xs text-bad">{error}</p>}
      <div className="flex gap-2 justify-end">
        <button className={ghost} onClick={() => onDone(null)} disabled={busy}>取消</button>
        <button className={primary} onClick={submit} disabled={busy || !name.trim()}>创建</button>
      </div>
    </div>
  );
}

function FileDetail({ file, onDeleted }: { file: MemoryFile; onDeleted: () => void }) {
  const { update, remove } = useMemoryStore.getState();
  const [mode, setMode] = useState<Mode>('view');
  const [name, setName] = useState(file.name);
  const [content, setContent] = useState(file.content);
  const [confirmDelete, setConfirmDelete] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const run = async (fn: () => Promise<unknown>) => {
    setBusy(true);
    setError(null);
    try {
      await fn();
      return true;
    } catch (err) {
      setError(err instanceof Error ? err.message : '操作失败');
      return false;
    } finally {
      setBusy(false);
    }
  };

  const save = async () => {
    const patch: { content?: string; name?: string } = {};
    if (content !== file.content) patch.content = content;
    if (name.trim() && name.trim() !== file.name) patch.name = name.trim();
    if (await run(() => (Object.keys(patch).length ? update(file, patch) : Promise.resolve()))) setMode('view');
  };

  return (
    <div className="pb-5">
      <div className="flex items-center gap-1 mb-2">
        <code className="text-xs text-ink3 truncate">{file.path}</code>
        <div className="ml-auto flex gap-1 flex-shrink-0">
          {mode !== 'edit' && (
            <button className={ghost} onClick={() => { setContent(file.content); setName(file.name); setMode('edit'); }}>
              <PencilIcon className="w-3.5 h-3.5" />编辑
            </button>
          )}
          <button className={ghost} aria-pressed={mode === 'history'}
                  onClick={() => setMode(mode === 'history' ? 'view' : 'history')}>
            <HistoryIcon className="w-3.5 h-3.5" />历史
          </button>
          {confirmDelete ? (
            <>
              <button className={`${btn} bg-bad text-page hover:brightness-95`} disabled={busy}
                      onClick={async () => { if (await run(() => remove(file))) onDeleted(); }}>确认删除</button>
              <button className={ghost} onClick={() => setConfirmDelete(false)}>取消</button>
            </>
          ) : (
            <button className={`${ghost} hover:text-bad`} onClick={() => setConfirmDelete(true)}>
              <Trash2Icon className="w-3.5 h-3.5" />删除
            </button>
          )}
        </div>
      </div>
      {error && <p className="text-xs text-bad mb-2">{error}</p>}

      {mode === 'edit' ? (
        <div className="space-y-2">
          <input value={name} onChange={e => setName(e.target.value)} aria-label="文件名" className={input} />
          <textarea value={content} onChange={e => setContent(e.target.value)} rows={12} aria-label="内容"
                    onKeyDown={e => { if ((e.metaKey || e.ctrlKey) && e.key === 'Enter') { e.preventDefault(); save(); } }}
                    className={`${input} resize-y font-mono text-[13px] leading-relaxed`} />
          <div className="flex gap-2 justify-end">
            <button className={ghost} onClick={() => setMode('view')} disabled={busy}>取消</button>
            <button className={primary} onClick={save} disabled={busy}>保存</button>
          </div>
        </div>
      ) : mode === 'history' ? (
        <History file={file} onRestored={() => setMode('view')} />
      ) : file.content.trim() ? (
        <div className="text-sm max-h-[520px] overflow-y-auto scrollbar-thin rounded-xl bg-wash/60 px-5 py-4 [&_.md-body]:text-[14px]">
          <MarkdownContent content={file.content} />
        </div>
      ) : (
        <p className="text-xs text-ink3">（空文件）</p>
      )}
    </div>
  );
}

function History({ file, onRestored }: { file: MemoryFile; onRestored: () => void }) {
  const { revisions, restore } = useMemoryStore.getState();
  const [revs, setRevs] = useState<MemoryRevision[] | null>(null);
  const [shown, setShown] = useState<number | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let alive = true;
    revisions(file.id).then(r => { if (alive) setRevs(r); })
      .catch(err => { if (alive) setError(err instanceof Error ? err.message : '加载历史失败'); });
    return () => { alive = false; };
  }, [file.id, file.updated_at, revisions]);

  if (error) return <p className="text-xs text-bad">{error}</p>;
  if (!revs) return <p className="text-xs text-ink3">加载中…</p>;
  return (
    <ol className="space-y-1">
      {revs.map((r, i) => (
        <li key={r.id} className="rounded-lg border border-line">
          <div className="flex items-center gap-2 px-3 py-1.5 text-xs">
            <span className="text-ink2">{revisionActor(r)}</span>
            <span className="text-ink3 num">{formatShareTime(r.created_at)} · {formatBytes(r.size)}</span>
            {i === 0 && <span className="text-xs text-accent">当前</span>}
            <div className="ml-auto flex gap-1">
              <button className={ghost} onClick={() => setShown(shown === r.id ? null : r.id)}>
                {shown === r.id ? '收起' : '查看'}
              </button>
              {i > 0 && (
                <button className={ghost} onClick={async () => {
                  try {
                    await restore(file, r.id, false);
                    onRestored();
                  } catch (err) {
                    setError(err instanceof Error ? err.message : '回滚失败');
                  }
                }}>恢复到此版本</button>
              )}
            </div>
          </div>
          {shown === r.id && (
            <pre className="px-3 pb-2 text-xs whitespace-pre-wrap break-words text-ink2 max-h-64 overflow-y-auto">{r.content}</pre>
          )}
        </li>
      ))}
    </ol>
  );
}
