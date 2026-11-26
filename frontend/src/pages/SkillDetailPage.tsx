/**
 * One skill: its SKILL.md (rendered, editable for own skills), its files
 * (preview; own skills: add / delete), switch, scope (every conversation or
 * one project), version history + 恢复到此版本, 试用 (a new chat with the
 * skill picked), download, delete. Routes: /skills/:skillId, /skills/builtin/:name.
 */
import { useCallback, useEffect, useRef, useState } from 'react';
import { Link, useNavigate, useParams } from 'react-router-dom';
import {
  downloadSkill, useSkillStore, type SkillDetail, type SkillFile, type SkillVersion,
} from '../store/skillStore';
import { ScopeSelect } from '../components/chat/SkillDraftCard';
import { RiskSection, SecretsSection, ShareSection, SourceLine, UsageSection } from '../components/skills/SkillDetailSections';
import { formatShareTime } from '../components/share/ShareManager';
import { formatBytes } from '../store/projectStore';
import { openNewChat, useChatStore } from '../store/chatStore';
import MarkdownContent from '../components/markdown/MarkdownContent';
import CodeBlock from '../components/markdown/CodeBlock';
import { card, sectionTitle } from '../components/projects/ProjectSections';
import { OriginBadge, SkillSwitch, skillGhostBtn, skillInput, skillPrimaryBtn } from './SkillsPage';
import {
  ChevronLeftIcon, DownloadIcon, FileTypeIcon, PencilIcon, PlayIcon, PlusIcon, Trash2Icon,
} from '../components/icons';

const ORIGIN_VERB: Record<string, string> = { created: '新建', imported: '导入', drafted: '从对话保存', url: '链接导入', shared: '他人分享' };

/** Version history of an own skill: every save, newest first; 恢复 makes an
 *  old version current again as a NEW version (so it can be undone too). */
function VersionHistory({ skill, onRestored }: { skill: SkillDetail; onRestored: () => void }) {
  const [open, setOpen] = useState(false);
  const [versions, setVersions] = useState<SkillVersion[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const keep = useSkillStore(s => s.limits?.versions_keep ?? 10);

  useEffect(() => {
    if (!open) return;
    useSkillStore.getState().versions(skill)
      .then(setVersions)
      .catch(err => setError(err instanceof Error ? err.message : '加载历史失败'));
  }, [open, skill]);

  const restore = (v: SkillVersion) => {
    setError(null);
    useSkillStore.getState().restoreVersion(skill, v.id)
      .then(onRestored)
      .catch(err => setError(err instanceof Error ? err.message : '恢复失败'));
  };

  return (
    <section className={`${card} pt-6 pb-9`}>
      <button onClick={() => setOpen(o => !o)} aria-expanded={open}
              className={`${sectionTitle} flex items-center gap-1.5 w-full text-left`}>
        历史版本
        <span className="ml-auto text-xs font-normal text-ink3">{open ? '收起' : `最近 ${keep} 个版本`}</span>
      </button>
      {open && (
        <div className="mt-2">
          {error && <p className="text-xs text-bad mb-2">{error}</p>}
          {!versions ? <p className="text-xs text-ink3">加载中…</p> : (
            <ul className="divide-y divide-line ">
              {versions.map(v => (
                <li key={v.id} className="flex items-center gap-3 py-2.5 text-[13px]">
                  <span className="font-medium text-ink num">第 {v.version} 版</span>
                  <span className="text-ink3">{ORIGIN_VERB[v.source] || v.source} · {formatShareTime(v.created_at)}</span>
                  <span className="text-ink3 truncate hidden sm:inline">{v.file_count} 个文件 · {formatBytes(v.size)}</span>
                  {v.current
                    ? <span className="ml-auto text-accent">当前</span>
                    : <button className={`${skillGhostBtn} ml-auto`} onClick={() => restore(v)}>恢复到此版本</button>}
                </li>
              ))}
            </ul>
          )}
        </div>
      )}
    </section>
  );
}

const ADD_DIRS = [['scripts', 'scripts/'], ['references', 'references/'], ['assets', 'assets/'], ['', '根目录']] as const;

/** SKILL.md → (frontmatter text, body) for display. */
function splitFrontmatter(text: string): [string, string] {
  const m = text.replace(/^\ufeff/, '').match(/^---[ \t]*\r?\n([\s\S]*?)\r?\n---[ \t]*(?:\r?\n|$)/);
  return m ? [m[1], text.slice(m[0].length)] : ['', text];
}

function langOf(path: string): string {
  const ext = path.split('.').pop()?.toLowerCase() || '';
  return ({ py: 'python', sh: 'bash', js: 'javascript', ts: 'typescript', md: 'markdown', yml: 'yaml' } as Record<string, string>)[ext] || ext;
}

export default function SkillDetailPage() {
  const { skillId, name } = useParams();
  const ref = name ? `builtin/${name}` : skillId || '';
  const navigate = useNavigate();
  const store = useSkillStore.getState();
  const [skill, setSkill] = useState<SkillDetail | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [editing, setEditing] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const [openFile, setOpenFile] = useState<SkillFile | null>(null);
  const [confirmDelete, setConfirmDelete] = useState(false);
  const [addDir, setAddDir] = useState('scripts');
  const fileRef = useRef<HTMLInputElement>(null);
  const own = skill?.source === 'user';
  // Re-read when the list changes (live event from another tab, a switch here).
  const listVersion = useSkillStore(s => s.mine.find(x => x.ref === ref)?.version ?? s.builtin.find(x => x.ref === ref)?.enabled);

  const load = useCallback(async () => {
    try {
      setSkill(await useSkillStore.getState().detail(ref));
      setError(null);
    } catch (err) {
      setError(err instanceof Error ? err.message : '加载失败');
    }
  }, [ref]);

  useEffect(() => { load(); }, [load, listVersion]);
  useEffect(() => { setOpenFile(null); setEditing(null); setConfirmDelete(false); }, [ref]);

  const fail = (err: unknown, fallback: string) => setNotice(err instanceof Error ? err.message : fallback);

  if (error) {
    return (
      <div className="flex-1 min-w-0 overflow-y-auto">
        <div className="max-w-3xl mx-auto px-4 py-8 space-y-3">
          <Link to="/skills" className="text-xs text-accent hover:underline">← 技能</Link>
          <p className="text-sm text-ink2">{error === 'Skill not found' ? '技能不存在或已被删除' : error}</p>
        </div>
      </div>
    );
  }
  if (!skill) return <div className="flex-1 p-8 text-xs text-ink3">加载中…</div>;

  const [front, body] = splitFrontmatter(skill.skill_md);

  const save = async () => {
    if (editing == null) return;
    setSaving(true);
    setNotice(null);
    try {
      const out = await store.updateSkillMd(skill, editing);
      setEditing(null);
      if (out.ref !== ref) navigate(`/skills/${out.ref}`, { replace: true });
      else await load();
    } catch (err) {
      fail(err, '保存失败');
    } finally {
      setSaving(false);
    }
  };

  const tryIt = () => {
    openNewChat(navigate);
    useChatStore.getState().setPendingSkills([skill.name]);
  };

  const showFile = async (path: string) => {
    if (openFile?.path === path) { setOpenFile(null); return; }
    try {
      setOpenFile(await store.file(skill.ref, path));
    } catch (err) {
      fail(err, '读取文件失败');
    }
  };

  return (
    <div className="flex-1 min-w-0 overflow-y-auto scrollbar-thin">
      <div className="page-col pb-16 pt-5 md:pt-8 space-y-5">
        <div className="flex items-start gap-3">
          <div className="min-w-0 flex-1">
            <Link to="/skills" className="inline-flex items-center gap-1 text-[13px] text-ink3 hover:text-ink">
              <ChevronLeftIcon className="w-4 h-4" />技能
            </Link>
            <div className="mt-3 flex items-baseline flex-wrap gap-x-3 gap-y-1 min-w-0">
              <h1 className="text-[22px] md:text-[26px] leading-tight font-semibold tracking-tight text-ink break-words">{skill.name}</h1>
              <OriginBadge skill={skill} />
              <span className="ml-auto flex items-center gap-2.5 text-[13px] text-ink2 self-center">
                {skill.shadowed ? '已被同名技能替代' : skill.enabled ? '已启用' : '未启用'}
                <SkillSwitch label="启用" checked={skill.enabled} disabled={skill.shadowed}
                             onChange={v => store.setEnabled(skill, v).then(load).catch(err => fail(err, '保存失败'))} />
              </span>
            </div>
            <p className="mt-2 text-[15px] text-ink2 leading-relaxed max-w-[68ch]">{skill.description}</p>
            <SourceLine skill={skill} />
            {own && (
              <label className="mt-2 flex items-center gap-2 text-xs text-ink2">
                作用范围
                <ScopeSelect value={skill.project_id}
                             onChange={pid => store.setProject(skill, pid).then(load).catch(err => fail(err, '保存失败'))} />
                <span className="text-ink3">{skill.project_id ? '只在这个项目的对话里自动使用' : '所有对话都会自动使用'}</span>
              </label>
            )}
          </div>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <button className={skillPrimaryBtn} onClick={tryIt} disabled={skill.shadowed}
                  title="开一个新对话，并在输入框里选好这个技能">
            <PlayIcon className="w-3.5 h-3.5" />试用
          </button>
          <button className={skillGhostBtn} onClick={() => downloadSkill(skill).catch(err => fail(err, '下载失败'))}>
            <DownloadIcon className="w-3.5 h-3.5" />下载
          </button>
          {own && editing == null && (
            <button className={skillGhostBtn} onClick={() => { setNotice(null); setEditing(skill.skill_md); }}>
              <PencilIcon className="w-3.5 h-3.5" />编辑 SKILL.md
            </button>
          )}
          {own && (confirmDelete ? (
            <span className="inline-flex items-center gap-2 text-xs text-bad">
              删除后无法恢复（可以先下载备份）
              <button className={skillGhostBtn} onClick={() => setConfirmDelete(false)}>取消</button>
              <button className={`${skillPrimaryBtn} bg-bad hover:bg-bad`}
                      onClick={() => store.remove(skill).then(() => navigate('/skills')).catch(err => fail(err, '删除失败'))}>
                确认删除
              </button>
            </span>
          ) : (
            <button className={`${skillGhostBtn} hover:text-bad`} onClick={() => setConfirmDelete(true)}>
              <Trash2Icon className="w-3.5 h-3.5" />删除
            </button>
          ))}
          <span className="ml-auto text-xs text-ink3 num">
            沙箱路径 <code>{skill.path}</code>
            {skill.version != null && ` · 第 ${skill.version} 版`}
          </span>
        </div>
        {!own && (
          <p className="text-xs text-ink3">
            内置技能只读。想改的话：下载后修改，再到「技能」页导入 —— 同名的自己的技能会替代内置版本。
          </p>
        )}
        {notice && <p className="text-xs text-bad">{notice}</p>}

        <section className={`${card} pt-6 pb-9`}>
          <h2 className={`${sectionTitle} mb-2`}>SKILL.md</h2>
          {editing != null ? (
            <div className="space-y-2">
              <textarea className={`${skillInput} font-mono text-[13px] leading-relaxed`} rows={22}
                        value={editing} onChange={e => setEditing(e.target.value)} spellCheck={false} />
              <p className="text-xs text-ink3">开头 --- 之间的 name 和 description 必填；改 name 会给技能改名。</p>
              <div className="flex justify-end gap-2">
                <button className={skillGhostBtn} onClick={() => { setNotice(null); setEditing(null); }} disabled={saving}>取消</button>
                <button className={skillPrimaryBtn} onClick={save} disabled={saving}>{saving ? '保存中…' : '保存'}</button>
              </div>
            </div>
          ) : (
            <>
              {front && (
                <pre className="mb-3 text-xs leading-relaxed text-ink3 bg-wash/60 rounded-xl px-4 py-3 whitespace-pre-wrap break-words">{front}</pre>
              )}
              <div className="[&_.md-body]:text-[15px]"><MarkdownContent content={body} /></div>
            </>
          )}
        </section>

        {skill.files.some(f => f.path === 'requirements.txt') && (
          <p className="text-xs text-ink2">
            带有 <code>requirements.txt</code>：Javis 第一次运行这个技能的脚本前会先安装依赖（只在用到它的那一轮）。
          </p>
        )}

        <section className={`${card} pt-6 pb-9`}>
          <div className="flex items-center gap-2 mb-2">
            <h2 className={sectionTitle}>文件</h2>
            <span className="text-xs text-ink3 num">{skill.files.length} 个 · {formatBytes(skill.size)}</span>
            {own && (
              <span className="ml-auto flex items-center gap-1.5">
                <select value={addDir} onChange={e => setAddDir(e.target.value)} aria-label="添加到"
                        className="text-xs rounded-lg border border-line bg-transparent px-1.5 py-1 text-ink2">
                  {ADD_DIRS.map(([v, label]) => <option key={v} value={v}>{label}</option>)}
                </select>
                <button className={skillGhostBtn} onClick={() => fileRef.current?.click()}>
                  <PlusIcon className="w-3.5 h-3.5" />添加文件
                </button>
                <input ref={fileRef} type="file" multiple className="hidden"
                       onChange={e => {
                         const files = Array.from(e.target.files || []);
                         e.target.value = '';
                         if (files.length) store.addFiles(skill, files, addDir).then(setSkill).catch(err => fail(err, '上传失败'));
                       }} />
              </span>
            )}
          </div>
          <ul className="divide-y divide-line">
            {skill.files.map(f => (
              <li key={f.path}>
                <div className="group flex items-center gap-2 py-2">
                  <button onClick={() => showFile(f.path)} aria-expanded={openFile?.path === f.path}
                          className="flex-1 min-w-0 flex items-center gap-2 text-left">
                    <FileTypeIcon name={f.path} className="w-3.5 h-3.5 flex-shrink-0" />
                    <span className="text-[13px] text-ink truncate">{f.path}</span>
                    {f.executable && <span className="text-xs text-ok flex-shrink-0">可执行</span>}
                  </button>
                  <span className="text-xs text-ink3 num flex-shrink-0">{formatBytes(f.size)}</span>
                  {own && f.path !== 'SKILL.md' && (
                    <button title="删除文件" aria-label={`删除 ${f.path}`}
                            onClick={() => store.deleteFile(skill, f.path).then(d => { setSkill(d); if (openFile?.path === f.path) setOpenFile(null); }).catch(err => fail(err, '删除失败'))}
                            className="p-1 rounded text-ink4 hover:text-bad opacity-0 group-hover:opacity-100 focus:opacity-100 transition-opacity">
                      <Trash2Icon className="w-3.5 h-3.5" />
                    </button>
                  )}
                </div>
                {openFile?.path === f.path && (
                  <div className="px-3 pb-3">
                    {openFile.text && openFile.content != null
                      ? <CodeBlock language={langOf(f.path)} code={openFile.content} maxLines={40} />
                      : <p className="text-xs text-ink3">二进制文件，不能预览（{formatBytes(openFile.size)}）。</p>}
                  </div>
                )}
              </li>
            ))}
          </ul>
        </section>

        <RiskSection skill={skill} />
        {own && <SecretsSection skill={skill} />}
        <UsageSection skill={skill} />
        {own && <ShareSection skill={skill} />}
        {own && <VersionHistory skill={skill} onRestored={load} />}
      </div>
    </div>
  );
}
