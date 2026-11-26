/**
 * 技能 — the skill library: built-in skills (switch on/off) and the user's
 * own (create from a form, import a zip / .skill archive). A row opens the
 * skill's page (SkillDetailPage).
 */
import { useEffect, useRef, useState } from 'react';
import SkillSwitch from '../components/ui/Switch';
import PageHeader, { Page } from '../components/shell/PageHeader';
import { useNavigate, useSearchParams } from 'react-router-dom';
import { useSkillStore, type Skill } from '../store/skillStore';
import { formatBytes, useProjectStore } from '../store/projectStore';
import { ScopeSelect } from '../components/chat/SkillDraftCard';
import { TaskApiError } from '../store/taskStore';
import { card, sectionTitle } from '../components/projects/ProjectSections';
import { LinkIcon, PlusIcon, UploadIcon } from '../components/icons';
import { UrlImportDialog } from './SkillImportReview';

import { skillGhostBtn, skillInput, skillPrimaryBtn } from '../components/skills/skillStyles';

export { skillGhostBtn, skillInput, skillPrimaryBtn };

const ORIGIN_LABEL: Record<string, string> = { builtin: '内置', created: '自建', imported: '导入', drafted: '对话提炼', url: '链接导入', shared: '他人分享' };

/** 「项目 · name」 for a skill bound to one project. */
export function ProjectScopeChip({ projectId }: { projectId: string | null }) {
  const name = useProjectStore(s => s.projects.find(p => p.id === projectId)?.name);
  if (!projectId) return null;
  return (
    <span title="只在这个项目的对话里自动使用"
          className="text-xs text-ink3 flex-shrink-0 max-w-[140px] truncate">
      项目 · {name || '…'}
    </span>
  );
}

export { default as SkillSwitch } from '../components/ui/Switch';

export function OriginBadge({ skill }: { skill: Skill }) {
  return <span className="text-xs text-ink3 flex-shrink-0">{ORIGIN_LABEL[skill.origin] || skill.origin}</span>;
}

function SkillRow({ skill, onError }: { skill: Skill; onError: (msg: string) => void }) {
  const navigate = useNavigate();
  const setEnabled = useSkillStore(s => s.setEnabled);
  const used = useSkillStore(s => s.usage30[skill.name]?.turns ?? 0);
  const days = useSkillStore(s => s.usageDays);
  return (
    <li>
      <div role="button" tabIndex={0}
           onClick={() => navigate(`/skills/${skill.ref}`)}
           onKeyDown={e => { if (e.key === 'Enter') navigate(`/skills/${skill.ref}`); }}
           className="group flex items-center gap-5 py-4 cursor-pointer outline-none">
        <div className={`flex-1 min-w-0 ${skill.enabled && !skill.shadowed ? '' : 'opacity-60'}`}>
          <div className="flex items-baseline gap-2.5 min-w-0">
            <span className="text-[15px] font-medium text-ink truncate group-hover:underline decoration-line2 underline-offset-4">{skill.name}</span>
            <OriginBadge skill={skill} />
            <ProjectScopeChip projectId={skill.project_id} />
            {skill.shadowed && <span className="text-xs text-warn flex-shrink-0">已被你的同名技能替代</span>}
            {used > 0 && <span className="text-xs text-ink3 num flex-shrink-0">{days} 天用了 {used} 次</span>}
          </div>
          <p className="mt-1 text-[13px] text-ink2 leading-relaxed line-clamp-2 max-w-[72ch]">{skill.description}</p>
        </div>
        <span className="hidden sm:block text-xs text-ink3 num flex-shrink-0 opacity-0 group-hover:opacity-100 transition-opacity">
          {skill.file_count} 个文件 · {formatBytes(skill.size)}
        </span>
        <SkillSwitch label={`启用 ${skill.name}`} checked={skill.enabled} disabled={skill.shadowed}
                     onChange={v => setEnabled(skill, v).catch(err => onError(err instanceof Error ? err.message : '保存失败'))} />
      </div>
    </li>
  );
}

function NewSkill({ onDone, initialProject }: { onDone: (skill: Skill | null) => void; initialProject: string | null }) {
  const create = useSkillStore(s => s.create);
  const [projectId, setProjectId] = useState<string | null>(initialProject);
  const [name, setName] = useState('');
  const [description, setDescription] = useState('');
  const [instructions, setInstructions] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const submit = async () => {
    setBusy(true);
    setError(null);
    try {
      onDone(await create(name.trim(), description.trim(), instructions, projectId));
    } catch (err) {
      setError(err instanceof Error ? err.message : '创建失败');
      setBusy(false);
    }
  };

  return (
    <div className={`${card} pt-6 pb-9 space-y-3`}>
      <h2 className={sectionTitle}>新建技能</h2>
      <label className="block">
        <span className="text-xs text-ink2">名称（小写英文、数字和连字符）</span>
        <input className={`${skillInput} mt-1 font-mono`} value={name} autoFocus
               placeholder="weekly-market-brief" onChange={e => setName(e.target.value.toLowerCase())} />
      </label>
      <label className="block">
        <span className="text-xs text-ink2">
          什么时候用 —— Javis 靠这段描述判断要不要用它，写清楚它做什么、适用于哪类请求
        </span>
        <textarea className={`${skillInput} mt-1`} rows={2} value={description}
                  placeholder="按固定结构写每周市场简报：……当用户要周报、市场周报、本周动态时使用。"
                  onChange={e => setDescription(e.target.value)} />
      </label>
      <label className="block">
        <span className="text-xs text-ink2">做法（Markdown：步骤、要求、格式、注意事项）</span>
        <textarea className={`${skillInput} mt-1 font-mono text-[13px]`} rows={10} value={instructions}
                  placeholder={'# 每周市场简报\n\n## 步骤\n1. 检索本周……\n2. ……\n\n## 输出格式\n- ……'}
                  onChange={e => setInstructions(e.target.value)} />
      </label>
      <label className="flex items-center gap-2 text-xs text-ink2">
        作用范围 <ScopeSelect value={projectId} onChange={setProjectId} />
      </label>
      <p className="text-xs text-ink3">
        脚本、模板等附加文件可以在创建后到技能页面里添加。也可以在对话里点回答下方的「存成技能」，让 Javis 把做法整理成草稿。
      </p>
      {error && <p className="text-xs text-bad">{error}</p>}
      <div className="flex justify-end gap-2">
        <button className={skillGhostBtn} onClick={() => onDone(null)} disabled={busy}>取消</button>
        <button className={skillPrimaryBtn} onClick={submit}
                disabled={busy || !name.trim() || !description.trim()}>
          {busy ? '创建中…' : '创建'}
        </button>
      </div>
    </div>
  );
}

export default function SkillsPage() {
  const navigate = useNavigate();
  const { builtin, mine, usage, limits, loaded, error, serverEnabled } = useSkillStore();
  const fetchSkills = useSkillStore(s => s.fetch);
  const importArchive = useSkillStore(s => s.importArchive);
  const [params, setParams] = useSearchParams();
  const presetProject = params.get('project');
  const [creating, setCreating] = useState(params.get('new') === '1');
  const [notice, setNotice] = useState<string | null>(null);
  const [conflict, setConflict] = useState<{ file: File; message: string } | null>(null);
  const [importing, setImporting] = useState(false);
  const fileRef = useRef<HTMLInputElement>(null);

  const [urlImport, setUrlImport] = useState(false);
  useEffect(() => { fetchSkills(); useSkillStore.getState().fetchUsage(); }, [fetchSkills]);

  const doImport = async (file: File, replace = false) => {
    setImporting(true);
    setNotice(null);
    setConflict(null);
    try {
      const skill = await importArchive(file, replace);
      navigate(`/skills/${skill.ref}`);
    } catch (err) {
      if (err instanceof TaskApiError && err.status === 409) setConflict({ file, message: err.message });
      else setNotice(err instanceof Error ? err.message : '导入失败');
    } finally {
      setImporting(false);
    }
  };

  return (
    <Page>
        <PageHeader title="技能" note={<>打包好的做事方法：说明、脚本和模板。启用后会按任务自动选用，也可以在输入框里输入 <code>/</code> 指定。格式兼容 Agent Skills（SKILL.md）。</>}
          actions={<>
            <button className="btn-quiet" onClick={() => fileRef.current?.click()} disabled={importing} title="导入 .zip / .skill">
              <UploadIcon className="w-4 h-4" />{importing ? '导入中…' : '导入'}
            </button>
            <button className="btn-quiet" onClick={() => setUrlImport(true)} title="从链接导入">
              <LinkIcon className="w-4 h-4" />链接
            </button>
            <button className="btn-solid" onClick={() => setCreating(true)} disabled={creating}>
              <PlusIcon className="w-4 h-4" />新建
            </button>
          </>} />
        <input ref={fileRef} type="file" accept=".zip,.skill" className="hidden"
               onChange={e => { const f = e.target.files?.[0]; e.target.value = ''; if (f) doImport(f); }} />

        {!serverEnabled && (
          <p className="text-xs text-warn">技能功能已在服务器上关闭（DRA_SKILLS=0），这里的设置暂时不会生效。</p>
        )}
        {(notice || error) && <p className="text-xs text-bad">{notice || error}</p>}
        {conflict && (
          <div className="flex flex-wrap items-center gap-2 rounded-xl border border-warn/30 bg-warn-wash px-3 py-2 text-xs text-warn">
            <span className="flex-1">{conflict.message}。要用压缩包里的版本覆盖它吗？</span>
            <button className={skillGhostBtn} onClick={() => setConflict(null)}>取消</button>
            <button className={skillPrimaryBtn} onClick={() => doImport(conflict.file, true)}>覆盖</button>
          </div>
        )}
        {urlImport && <UrlImportDialog onClose={() => setUrlImport(false)} />}
        {creating && (
          <NewSkill initialProject={presetProject}
                    onDone={skill => {
                      setCreating(false);
                      setParams({}, { replace: true });
                      if (skill) navigate(`/skills/${skill.ref}`);
                    }} />
        )}

        <section className={`${card} pt-6 pb-9`}>
          <div className="flex items-baseline justify-between mb-1">
            <h2 className={sectionTitle}>我的</h2>
            {usage && <span className="text-xs text-ink3 num">{usage.skills} / {usage.max_skills} 个 · {formatBytes(usage.bytes)} / {formatBytes(usage.max_bytes)}</span>}
          </div>
          {!loaded ? (
            <p className="text-xs text-ink3 py-4">加载中…</p>
          ) : mine.length === 0 ? (
            <div className="py-4">
              <p className="text-[13px] text-ink2 leading-relaxed max-w-[60ch]">
                还没有自己的技能。把你反复交代的做法（报告结构、分析框架、固定的数据处理流程）写成技能，
                以后 Javis 遇到同类任务会自动照做。
                {limits && <> 单个技能最多 {limits.max_files} 个文件、{formatBytes(limits.max_bytes)}。</>}
              </p>
            </div>
          ) : (
            <ul className="divide-y divide-line">
              {mine.map(s => <SkillRow key={s.id} skill={s} onError={setNotice} />)}
            </ul>
          )}
        </section>

        <section className={`${card} pt-6 pb-9`}>
          <h2 className={`${sectionTitle} mb-1`}>内置</h2>
          {loaded && (
            <ul className="divide-y divide-line">
              {builtin.map(s => <SkillRow key={s.id} skill={s} onError={setNotice} />)}
            </ul>
          )}
        </section>
    </Page>
  );
}
