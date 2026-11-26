/**
 * /projects/:projectId — one project: its name, the instructions every
 * conversation in it carries, its reference files (mirrored read-only into
 * the sandbox's `project/` on every turn), the result files its conversations
 * produced, its scheduled tasks and its conversations. Edits apply from the
 * next turn of each conversation.
 */
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { Link, useNavigate, useParams } from 'react-router-dom';
import { useChatStore, openNewChat } from '../store/chatStore';
import { downloadProjectFile, formatBytes, useProjectStore } from '../store/projectStore';
import type { Project, ProjectFile } from '../types';
import AddToProjectButton from '../components/projects/AddToProject';
import FilePreview from '../components/panels/FilePreview';
import {
  ConversationsCard, OutputsCard, TasksCard, card, sectionTitle, type PreviewTarget,
} from '../components/projects/ProjectSections';
import { formatShareTime } from '../components/share/ShareManager';
import MemoryManager from '../components/memory/MemoryManager';
import {
  CheckIcon, DownloadIcon, FileTypeIcon, LoaderIcon, PencilIcon, PlusIcon, PuzzleIcon, Trash2Icon, UploadIcon,
} from '../components/icons';
import { useSkillStore } from '../store/skillStore';

function ProjectName({ project }: { project: Project }) {
  const updateProject = useProjectStore(s => s.updateProject);
  const limits = useProjectStore(s => s.limits);
  const [editing, setEditing] = useState(false);
  const [value, setValue] = useState(project.name);
  const [error, setError] = useState<string | null>(null);

  const commit = async () => {
    const name = value.trim();
    if (!name || name === project.name) { setEditing(false); setValue(project.name); return; }
    try {
      await updateProject(project.id, { name });
      setEditing(false);
      setError(null);
    } catch (err) {
      setError(err instanceof Error ? err.message : '重命名失败');
    }
  };

  if (editing) {
    return (
      <div className="min-w-0 flex-1">
        <input
          autoFocus value={value} maxLength={limits?.name_max_chars ?? 60}
          onChange={e => setValue(e.target.value)}
          onKeyDown={e => {
            if (e.key === 'Enter') commit();
            if (e.key === 'Escape') { setEditing(false); setValue(project.name); setError(null); }
          }}
          onBlur={commit}
          aria-label="项目名称"
          className="w-full text-lg font-bold px-2 py-0.5 -ml-2 rounded-lg border border-accent/30 bg-raised outline-none text-ink"
        />
        {error && <p className="mt-1 text-xs text-bad" role="alert">{error}</p>}
      </div>
    );
  }
  return (
    <button onClick={() => { setValue(project.name); setEditing(true); }} title="重命名"
            className="group/name min-w-0 flex items-center gap-2 text-left">
      <h1 className="text-lg font-bold text-ink truncate">{project.name}</h1>
      <PencilIcon className="w-3.5 h-3.5 flex-shrink-0 text-ink4 opacity-0 group-hover/name:opacity-100 transition-opacity" />
    </button>
  );
}

function InstructionsCard({ project }: { project: Project }) {
  const updateProject = useProjectStore(s => s.updateProject);
  const draft = useProjectStore(s => s.drafts[project.id]);
  const setDraft = useProjectStore(s => s.setDraft);
  const limits = useProjectStore(s => s.limits);
  const max = limits?.instructions_max_chars ?? 8000;
  const value = draft ?? project.instructions;
  const dirty = draft !== undefined && draft !== project.instructions;
  const [saving, setSaving] = useState(false);
  const [saved, setSaved] = useState(false);
  const [error, setError] = useState<string | null>(null);

  // An unsaved draft survives in-app navigation (it lives in the store);
  // closing or reloading the tab would lose it — ask first.
  useEffect(() => {
    if (!dirty) return;
    const onBeforeUnload = (e: BeforeUnloadEvent) => { e.preventDefault(); };
    window.addEventListener('beforeunload', onBeforeUnload);
    return () => window.removeEventListener('beforeunload', onBeforeUnload);
  }, [dirty]);

  const save = async () => {
    setSaving(true);
    setError(null);
    try {
      await updateProject(project.id, { instructions: value });
      setDraft(project.id, null);
      setSaved(true);
      setTimeout(() => setSaved(false), 2000);
    } catch (err) {
      setError(err instanceof Error ? err.message : '保存失败');
    } finally {
      setSaving(false);
    }
  };

  return (
    <section className={`${card} pt-6 pb-9`}>
      <div className="flex items-center justify-between gap-2 mb-1">
        <h2 className={sectionTitle}>项目指令</h2>
        {dirty && <span className="text-xs text-warn">未保存</span>}
      </div>
      <p className="text-xs text-ink3 leading-relaxed mb-3">
        项目内每个对话的每一轮都会带上这段话，比如背景、要求、回答风格。修改从下一轮开始生效。
      </p>
      <textarea
        value={value}
        onChange={e => setDraft(project.id, e.target.value)}
        onKeyDown={e => { if ((e.metaKey || e.ctrlKey) && e.key === 'Enter' && dirty && !saving) { e.preventDefault(); save(); } }}
        maxLength={max}
        rows={7}
        placeholder={'例如：\n- 这个课题研究国内储能行业，只关注 2024 年以后的数据\n- 回答用中文，结论先行，关键数字标注来源'}
        aria-label="项目指令"
        className="w-full resize-y min-h-[120px] text-sm leading-relaxed px-3 py-2.5 rounded-lg border border-line2 bg-raised outline-none focus:border-ink3 text-ink placeholder:text-ink4"
      />
      <div className="mt-2 flex items-center gap-3">
        <span className={`text-xs num ${value.length > max * 0.9 ? 'text-warn' : 'text-ink3'}`}>
          {value.length} / {max}
        </span>
        {error && <span className="text-xs text-bad" role="alert">{error}</span>}
        <span className="ml-auto flex items-center gap-2">
          {dirty && (
            <button onClick={() => setDraft(project.id, null)} disabled={saving}
                    className="px-2.5 py-1 text-xs rounded-lg text-ink2 hover:bg-wash">
              撤销修改
            </button>
          )}
          <button onClick={save} disabled={!dirty || saving}
                  className="btn-solid btn-sm">
            {saving ? <LoaderIcon className="w-3 h-3 animate-spin-slow" /> : saved ? <CheckIcon className="w-3 h-3" /> : null}
            {saved && !dirty ? '已保存' : '保存'}
          </button>
        </span>
      </div>
    </section>
  );
}

/** Conversation titles are derived from the first question — often long. */
function shortTitle(title: string): string {
  const t = title || '新对话';
  return t.length > 16 ? `${t.slice(0, 16)}…` : t;
}

function FileRow({ project, file, onPreview }: {
  project: Project; file: ProjectFile; onPreview: (t: PreviewTarget) => void;
}) {
  const navigate = useNavigate();
  const deleteFile = useProjectStore(s => s.deleteFile);
  const addOutput = useProjectStore(s => s.addOutput);
  const [confirm, setConfirm] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const iconBtn = 'w-7 h-7 flex items-center justify-center rounded-lg text-ink3 hover:text-ink2 hover:bg-wash transition-colors';
  const src = file.source;

  const run = async (fn: () => Promise<void>) => {
    setBusy(true);
    setError(null);
    try { await fn(); } catch (err) {
      setError(err instanceof Error ? err.message : '操作失败');
      setBusy(false);
    }
  };

  return (
    <li className="flex items-center gap-2.5 px-3 py-2 rounded-xl hover:bg-wash">
      <FileTypeIcon name={file.name} className="w-4 h-4" />
      <div className="flex-1 min-w-0">
        <button onClick={() => onPreview({ name: file.name, url: `/api/projects/${project.id}/files/${file.id}` })}
                className="block max-w-full truncate text-left text-[13px] text-ink hover:text-accent"
                title={`预览 project/${file.name}`}>
          {file.name}
        </button>
        <div className="text-xs text-ink3 truncate">
          {formatBytes(file.size)} · {formatShareTime(file.created_at)}
          {src && (
            <>
              {' · '}
              <button onClick={() => navigate(`/chat/${src.conversation_id}`)}
                      className="hover:text-accent hover:underline" title={`来自对话《${src.title || '新对话'}》的产出 ${src.path}`}>
                来自《{shortTitle(src.title)}》
              </button>
            </>
          )}
          {error && <span className="ml-2 text-bad">{error}</span>}
        </div>
      </div>
      {src?.has_newer && src.latest_url && !confirm && (
        <button onClick={() => run(async () => {
                  await addOutput(project.id, { conversation_id: src.conversation_id, path: src.path, url: src.latest_url! });
                  setBusy(false);
                })}
                disabled={busy}
                title="对话后来生成了新版本，更新为最新版"
                className="flex-shrink-0 flex items-center gap-1 px-2 py-0.5 rounded-md text-xs font-semibold bg-warn-wash text-warn hover:brightness-95 disabled:opacity-60">
          {busy && <LoaderIcon className="w-3 h-3 animate-spin-slow" />}有新版本 · 更新
        </button>
      )}
      {confirm ? (
        <span className="flex items-center gap-1">
          <button onClick={() => setConfirm(false)} disabled={busy}
                  className="px-2 py-1 text-xs rounded-lg text-ink2 hover:bg-wash">取消</button>
          <button onClick={() => run(() => deleteFile(project.id, file.id))} disabled={busy}
                  className="flex items-center gap-1 px-2 py-1 text-xs rounded-lg bg-bad text-page disabled:opacity-60">
            {busy && <LoaderIcon className="w-3 h-3 animate-spin-slow" />}确认删除
          </button>
        </span>
      ) : (
        <>
          <button onClick={() => run(async () => { await downloadProjectFile(project.id, file.id, file.name); setBusy(false); })}
                  disabled={busy} className={iconBtn} title="下载" aria-label={`下载 ${file.name}`}>
            <DownloadIcon className="w-3.5 h-3.5" />
          </button>
          <button onClick={() => setConfirm(true)} className={`${iconBtn} hover:!text-bad`} title="删除" aria-label={`删除 ${file.name}`}>
            <Trash2Icon className="w-3.5 h-3.5" />
          </button>
        </>
      )}
    </li>
  );
}

function FilesCard({ project, onPreview }: { project: Project; onPreview: (t: PreviewTarget) => void }) {
  const uploadFiles = useProjectStore(s => s.uploadFiles);
  const limits = useProjectStore(s => s.limits);
  const inputRef = useRef<HTMLInputElement>(null);
  const [dragging, setDragging] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const files = project.files || [];

  const upload = async (list: File[]) => {
    if (!list.length) return;
    setBusy(true);
    setError(null);
    setNotice(null);
    try {
      const { replaced } = await uploadFiles(project.id, list);
      setNotice(replaced.length ? `已替换同名文件：${replaced.join('、')}` : `已添加 ${list.length} 份资料`);
      setTimeout(() => setNotice(null), 4000);
    } catch (err) {
      setError(err instanceof Error ? err.message : '上传失败');
    } finally {
      setBusy(false);
      if (inputRef.current) inputRef.current.value = '';
    }
  };

  return (
    <section
      className={`${card} pt-6 pb-9 transition-colors ${dragging ? '!border-accent bg-accent-wash' : ''}`}
      onDragOver={e => { e.preventDefault(); setDragging(true); }}
      onDragLeave={e => { if (!e.currentTarget.contains(e.relatedTarget as Node)) setDragging(false); }}
      onDrop={e => { e.preventDefault(); setDragging(false); upload(Array.from(e.dataTransfer.files)); }}
    >
      <div className="flex items-center justify-between gap-2 mb-1">
        <h2 className={sectionTitle}>项目资料</h2>
        <button onClick={() => inputRef.current?.click()} disabled={busy}
                className="btn-line btn-sm">
          {busy ? <LoaderIcon className="w-3 h-3 animate-spin-slow" /> : <UploadIcon className="w-3 h-3" />}上传
        </button>
        <input ref={inputRef} type="file" multiple className="hidden" aria-label="上传项目资料"
               onChange={e => upload(Array.from(e.target.files || []))} />
      </div>
      <p className="text-xs text-ink3 leading-relaxed mb-3">
        每一轮开始时会放进沙箱的 <code className="px-1 rounded bg-wash text-xs">project/</code> 目录（只读），Javis 可以直接读取。同名文件会被替换。
        对话的结果文件也可以加入这里（见下方「产出」）。
      </p>
      {error && <div className="mb-2 text-xs text-bad" role="alert">{error}</div>}
      {notice && <div className="mb-2 text-xs text-ok" role="status">{notice}</div>}
      {files.length === 0 ? (
        <button onClick={() => inputRef.current?.click()} disabled={busy}
                className="w-full py-8 rounded-xl border border-dashed border-line text-xs text-ink3 hover:border-accent/50 hover:text-accent transition-colors">
          拖入文件，或点击上传
        </button>
      ) : (
        <ul className="-mx-1 space-y-0.5">
          {files.map(f => <FileRow key={f.id} project={project} file={f} onPreview={onPreview} />)}
        </ul>
      )}
      {limits && (
        <p className="mt-3 text-xs text-ink3 num">
          {files.length} / {limits.max_files} 份 · {formatBytes(project.files_size)} / {formatBytes(limits.total_max_bytes)}
          {' '}· 单个文件不超过 {formatBytes(limits.file_max_bytes)}
        </p>
      )}
    </section>
  );
}

function DeleteProject({ project, conversationCount: n }: { project: Project; conversationCount: number }) {
  const navigate = useNavigate();
  const deleteProject = useProjectStore(s => s.deleteProject);
  const [confirm, setConfirm] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const run = async () => {
    setBusy(true);
    setError(null);
    try {
      await deleteProject(project.id);
      navigate('/', { replace: true });
    } catch (err) {
      setError(err instanceof Error ? err.message : '删除失败');
      setBusy(false);
    }
  };

  if (!confirm) {
    return (
      <button onClick={() => setConfirm(true)}
              className="text-xs text-ink3 hover:text-bad transition-colors">删除项目</button>
    );
  }
  return (
    <div className="rounded-xl bg-bad-wash p-4" role="alertdialog" aria-label="删除项目">
      <p className="text-xs text-ink2 leading-relaxed">
        删除项目「{project.name}」？{n > 0 ? `其中 ${n} 个对话会移回对话列表，不会被删除；` : ''}项目指令和 {project.file_count} 份资料会被删除。
      </p>
      {error && <p className="mt-1 text-xs text-bad" role="alert">{error}</p>}
      <div className="mt-2 flex justify-end gap-2">
        <button onClick={() => setConfirm(false)} disabled={busy}
                className="px-3 py-1 text-xs rounded-lg text-ink2 hover:bg-wash">取消</button>
        <button onClick={run} disabled={busy}
                className="flex items-center gap-1 px-3 py-1 text-xs rounded-lg bg-bad text-page disabled:opacity-60">
          {busy && <LoaderIcon className="w-3 h-3 animate-spin-slow" />}确认删除
        </button>
      </div>
    </div>
  );
}

/** 项目记忆: what the agent learned in this project's conversations. Kept
    apart from the instructions — those are the user's, these the agent's. */
function MemoryCard({ project }: { project: Project }) {
  return (
    <section className={`${card} pt-6 pb-9`}>
      <h2 className={`${sectionTitle} mb-1`}>项目记忆</h2>
      <p className="text-xs text-ink3 leading-relaxed mb-3">
        Javis 在本项目的对话里积累的笔记（课题档案、已确认的结论、可靠信源），只在本项目内使用。
        <code>overview.md</code> 每轮都会完整带上，其他文件需要时再读。项目删除时一并删除。
      </p>
      <MemoryManager projectId={project.id} />
    </section>
  );
}

/** 项目技能: skills bound to this project — used automatically only in its
    conversations (a same-named built-in is replaced there). Managed on the
    skills page; this card lists them and starts a new one preset here. */
function SkillsCard({ project }: { project: Project }) {
  const mine = useSkillStore(s => s.mine);
  const loaded = useSkillStore(s => s.loaded);
  useEffect(() => { if (!loaded) useSkillStore.getState().fetch(); }, [loaded]);
  const bound = mine.filter(s => s.project_id === project.id);
  return (
    <section className={`${card} pt-6 pb-9`}>
      <div className="flex items-center gap-2 mb-1">
        <h2 className={sectionTitle}>项目技能</h2>
        <Link to={`/skills?new=1&project=${encodeURIComponent(project.id)}`}
              className="ml-auto inline-flex items-center gap-1 text-xs text-accent hover:underline">
          <PlusIcon className="w-3.5 h-3.5" />新建
        </Link>
      </div>
      <p className="text-xs text-ink3 leading-relaxed mb-3">
        只在本项目的对话里自动使用的技能。已有的技能可以在它的页面上把「作用范围」改到这个项目。
      </p>
      {bound.length === 0 ? (
        <p className="text-xs text-ink3">{loaded ? '还没有项目技能。' : '加载中…'}</p>
      ) : (
        <ul className="space-y-1">
          {bound.map(s => (
            <li key={s.id}>
              <Link to={`/skills/${s.ref}`} className="flex items-center gap-2 rounded-lg px-2 py-1.5 hover:bg-wash">
                <PuzzleIcon className={`w-3.5 h-3.5 ${s.enabled ? 'text-ink2' : 'text-ink4'}`} />
                <span className="font-mono text-xs text-ink">{s.name}</span>
                {!s.enabled && <span className="text-xs text-ink3">未启用</span>}
                <span className="text-xs text-ink3 truncate">{s.description}</span>
              </Link>
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}

export default function ProjectPage() {
  const { projectId = '' } = useParams<{ projectId: string }>();
  const navigate = useNavigate();
  const project = useProjectStore(s => s.details[projectId]);
  const fetchProject = useProjectStore(s => s.fetchProject);
  const fetchProjects = useProjectStore(s => s.fetchProjects);
  const limitsLoaded = useProjectStore(s => !!s.limits);
  const conversations = useChatStore(s => s.conversations);
  const [notFound, setNotFound] = useState(false);
  const [error, setError] = useState<string | null>(null);
  // The project page's own preview (the chat's FilePreview state is kept
  // for the way back to the chat).
  const [preview, setPreview] = useState<PreviewTarget | null>(null);
  useEffect(() => setPreview(null), [projectId]);

  useEffect(() => {
    setNotFound(false);
    setError(null);
    fetchProject(projectId).catch(err => {
      if ((err as { status?: number }).status === 404) setNotFound(true);
      else setError(err instanceof Error ? err.message : '加载失败');
    });
    if (!limitsLoaded) fetchProjects();
  }, [projectId]); // eslint-disable-line react-hooks/exhaustive-deps

  const convs = useMemo(
    () => conversations.filter(c => c.project_id === projectId)
      .sort((a, b) => b.updated_at.localeCompare(a.updated_at)),
    [conversations, projectId]);

  const startChat = useCallback(() => openNewChat(navigate, projectId), [navigate, projectId]);

  return (
    <>
    <div className="flex-1 min-w-0 overflow-y-auto">
      <div className="page-col pb-16 pt-7 md:pt-12">
        {notFound ? (
          <div className="py-16 text-center">
            <div className="text-sm font-semibold text-ink">项目不存在或已被删除</div>
            <Link to="/" className="mt-2 inline-block text-xs text-accent hover:underline">回到对话</Link>
          </div>
        ) : !project ? (
          error ? (
            <div className="px-3.5 py-2.5 rounded-xl border border-bad/30 bg-bad-wash text-xs text-bad">{error}</div>
          ) : (
            <div className="space-y-3">
              {[0, 1, 2].map(i => <div key={i} className="h-32 rounded-2xl bg-wash2 animate-pulse" />)}
            </div>
          )
        ) : (
          <>
            {/* Narrow screens: the button drops below, the name keeps the width. */}
            <div className="flex flex-col sm:flex-row sm:items-start sm:justify-between gap-3 mb-6">
              <div className="flex items-start gap-3 min-w-0 flex-1">
                <div className="min-w-0 flex-1">
                  <div className="flex items-center gap-2 min-w-0">
                    <ProjectName project={project} />
                  </div>
                  <p className="mt-1.5 text-[13px] text-ink2 num">
                    {convs.length} 个对话 · {project.file_count} 份资料
                    {project.instructions.trim() ? ' · 已设置指令' : ''}
                  </p>
                </div>
              </div>
              <button onClick={startChat}
                      className="btn-solid">
                <PlusIcon className="w-4 h-4" />在项目中新对话
              </button>
            </div>
            {error && <div className="mb-4 text-xs text-bad" role="alert">{error}</div>}

            <div>
              {/* Conversations first: the sidebar lists projects one line
                  each, so this page is where a project's conversations are
                  found (they used to sit below three cards, off the first
                  screen of a laptop). */}
              <ConversationsCard project={project} convs={convs} />
              <InstructionsCard project={project} />
              <FilesCard project={project} onPreview={setPreview} />
              <OutputsCard project={project} onPreview={setPreview} />
              <TasksCard project={project} />
              <MemoryCard project={project} />
              <SkillsCard project={project} />
              <div className="pt-2 flex justify-end">
                <DeleteProject project={project} conversationCount={convs.length} />
              </div>
            </div>
          </>
        )}
      </div>
    </div>
    {preview && (
      <FilePreview key={preview.url} file={preview} onClose={() => setPreview(null)}
                   actions={preview.output && !project?.files?.some(f => f.source?.conversation_id === preview.output!.conversation_id
                     && f.source.path === preview.output!.path && !f.source.has_newer) && (
                     <AddToProjectButton variant="pill" output={preview.output} />
                   )} />
    )}
    </>
  );
}
