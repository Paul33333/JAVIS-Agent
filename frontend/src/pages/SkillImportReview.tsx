/**
 * Reviewing a skill before it enters the library — imports from a link /
 * GitHub (SkillsPage 从链接导入) and another user's share link
 * (/skills/shared/:token). Shows what the server fetched and will save:
 * the risk scan, the credentials it asks for, SKILL.md in full, the files.
 * Only the user's 确认导入 saves it (the server saves exactly these bytes).
 */
import { useEffect, useState } from 'react';
import { createPortal } from 'react-dom';
import { Link, useNavigate, useParams } from 'react-router-dom';
import { useSkillStore, type ImportPreview, type Skill, type SkillRisk } from '../store/skillStore';
import { formatBytes } from '../store/projectStore';
import { TaskApiError } from '../store/taskStore';
import MarkdownContent from '../components/markdown/MarkdownContent';
import { ScopeSelect, skillBody } from '../components/chat/SkillDraftCard';
import { card } from '../components/projects/ProjectSections';
import { skillGhostBtn, skillInput, skillPrimaryBtn } from './SkillsPage';
import { AlertTriangleIcon, ChevronLeftIcon, FileTypeIcon, PuzzleIcon, XIcon } from '../components/icons';

const LEVEL_STYLE: Record<SkillRisk['level'], string> = {
  high: 'text-bad bg-bad-wash border-bad/30',
  medium: 'text-warn bg-warn-wash border-warn/30',
  low: 'text-ink2 bg-wash border-line',
};
const LEVEL_LABEL: Record<SkillRisk['level'], string> = { high: '高', medium: '中', low: '提示' };

export function RiskList({ risks }: { risks: SkillRisk[] }) {
  if (!risks.length) {
    return <p className="text-xs text-ok">静态检查没有发现可疑内容（仍建议看一遍说明和脚本）。</p>;
  }
  return (
    <ul className="space-y-1">
      {risks.map((r, i) => (
        <li key={i} className={`flex items-start gap-2 rounded-lg border px-2.5 py-1.5 text-xs ${LEVEL_STYLE[r.level]}`}>
          <span className="font-semibold flex-shrink-0">{LEVEL_LABEL[r.level]}</span>
          <span className="flex-1">{r.message}</span>
          <span className="font-mono opacity-70 truncate max-w-[40%]" title={r.path}>{r.path}</span>
        </li>
      ))}
    </ul>
  );
}

/** The review itself: everything the user should see before saving. */
export function ImportReview({ preview, onSaved, onCancel }: {
  preview: ImportPreview; onSaved: (skill: Skill) => void; onCancel: () => void;
}) {
  const [projectId, setProjectId] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const high = preview.risks.filter(r => r.level === 'high').length;
  const [ack, setAck] = useState(high === 0);

  const save = async () => {
    setBusy(true);
    setError(null);
    try {
      onSaved(await useSkillStore.getState().confirmImport(preview.token, !!preview.existing, projectId));
    } catch (err) {
      setError(err instanceof TaskApiError && err.status === 409
        ? `${err.message}（刚刚有同名技能被创建，请重新打开）`
        : err instanceof Error ? err.message : '导入失败');
      setBusy(false);
    }
  };

  const src = preview.source;
  return (
    <div className="space-y-3">
      <div>
        <div className="flex items-center gap-2">
          <PuzzleIcon className="w-5 h-5 text-ink2" />
          <span className="font-mono text-base font-bold text-ink">{preview.name}</span>
        </div>
        <p className="mt-1 text-sm text-ink2 leading-relaxed">{preview.description}</p>
        <p className="mt-1 text-xs text-ink3 break-all">
          来源：{src.type === 'share' ? `${src.own ? '你自己' : `用户 ${src.owner}`}分享的技能` : src.url}
        </p>
      </div>

      {preview.existing && (
        <p className="text-xs text-warn bg-warn-wash rounded-lg px-3 py-2">
          你已有同名技能 <span className="font-mono">{preview.existing.name}</span>（第 {preview.existing.version} 版）——
          导入后会成为它的新版本，旧版本可以在历史里恢复。
        </p>
      )}
      {!preview.existing && preview.builtin && (
        <p className="text-xs text-ink2">和内置技能同名：导入后会替代内置版本（作用范围内）。</p>
      )}

      <div>
        <h3 className="text-xs font-semibold text-ink2 mb-1.5">安全检查</h3>
        <RiskList risks={preview.risks} />
      </div>

      {preview.secrets_declared.length > 0 && (
        <div className="text-xs text-ink2">
          <h3 className="font-semibold mb-1">需要的密钥</h3>
          <ul className="list-disc pl-5 space-y-0.5">
            {preview.secrets_declared.map(s => (
              <li key={s.name}><span className="font-mono">{s.name}</span> → 只发给 <span className="font-mono">{s.host}</span>
                {s.description ? `（${s.description}）` : ''}</li>
            ))}
          </ul>
          <p className="mt-1 text-xs text-ink3">
            导入后在技能页面里填写；密钥只由网络代理加到发往这些域名的请求上。请核对这些域名确实是对应 API 的官方域名——密钥会发给它们。
          </p>
        </div>
      )}

      <div className="rounded-xl border border-line px-4 py-3 text-sm max-h-[45vh] overflow-y-auto">
        <MarkdownContent content={skillBody(preview.skill_md)} />
      </div>
      <ul className="text-xs space-y-1">
        {preview.files.map(f => (
          <li key={f.path} className="flex items-center gap-2">
            <FileTypeIcon name={f.path} className="w-3.5 h-3.5" />
            <span className="font-mono text-ink2">{f.path}</span>
            {f.executable && <span className="text-xs text-ok">可执行</span>}
            <span className="text-ink3 num">{formatBytes(f.size)}</span>
          </li>
        ))}
      </ul>

      {high > 0 && (
        <label className="flex items-start gap-2 text-xs text-bad">
          <input type="checkbox" checked={ack} onChange={e => setAck(e.target.checked)} className="mt-0.5" />
          有 {high} 项高风险提示。我已看过说明和脚本，确认这个技能可信。
        </label>
      )}
      {error && <p className="text-xs text-bad">{error}</p>}

      <div className="flex items-center gap-2 pt-1">
        {!preview.existing && (
          <label className="flex items-center gap-2 text-xs text-ink2">
            作用范围 <ScopeSelect value={projectId} onChange={setProjectId} />
          </label>
        )}
        <button className={`${skillGhostBtn} ml-auto`} onClick={onCancel} disabled={busy}>取消</button>
        <button className={skillPrimaryBtn} onClick={save} disabled={busy || !ack}>
          {busy ? '导入中…' : preview.existing ? '导入为新版本' : '确认导入'}
        </button>
      </div>
    </div>
  );
}

/** 从链接导入: a URL field → fetch → the review in a dialog. */
export function UrlImportDialog({ initialUrl = '', onClose }: { initialUrl?: string; onClose: () => void }) {
  const navigate = useNavigate();
  const [url, setUrl] = useState(initialUrl);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [preview, setPreview] = useState<ImportPreview | null>(null);

  const fetchIt = async () => {
    setBusy(true);
    setError(null);
    try {
      setPreview(await useSkillStore.getState().previewUrl(url.trim()));
    } catch (err) {
      setError(err instanceof Error ? err.message : '获取失败');
    } finally {
      setBusy(false);
    }
  };

  useEffect(() => { if (initialUrl) fetchIt(); }, []); // eslint-disable-line react-hooks/exhaustive-deps
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => { if (e.key === 'Escape') onClose(); };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [onClose]);

  return createPortal(
    <div className="fixed inset-0 z-50 flex items-center justify-center p-4 bg-black/30" onClick={onClose}>
      <div role="dialog" aria-modal="true" aria-label="从链接导入技能" onClick={e => e.stopPropagation()}
           className="w-full max-w-2xl max-h-[90vh] overflow-y-auto rounded-2xl border border-line bg-raised shadow-xl p-5">
        <div className="flex items-center gap-2 mb-3">
          <h2 className="text-sm font-semibold text-ink">从链接导入技能</h2>
          <button onClick={onClose} aria-label="关闭" className="ml-auto p-1 rounded text-ink3 hover:text-ink2"><XIcon className="w-4 h-4" /></button>
        </div>
        {!preview ? (
          <div className="space-y-2">
            <input className={skillInput} value={url} autoFocus placeholder="https://github.com/owner/repo/tree/main/skills/xxx"
                   onChange={e => setUrl(e.target.value)} onKeyDown={e => { if (e.key === 'Enter' && url.trim()) fetchIt(); }} />
            <p className="text-xs text-ink3 leading-relaxed">
              支持 GitHub 上技能所在文件夹（或其中 SKILL.md）的链接，以及 .zip / .skill 压缩包、SKILL.md 文件的直链。
              导入前会先给你看完整内容和安全检查结果。
            </p>
            {error && <p className="text-xs text-bad">{error}</p>}
            <div className="flex justify-end gap-2">
              <button className={skillGhostBtn} onClick={onClose}>取消</button>
              <button className={skillPrimaryBtn} onClick={fetchIt} disabled={busy || !url.trim()}>{busy ? '获取中…' : '获取并检查'}</button>
            </div>
          </div>
        ) : (
          <ImportReview preview={preview} onCancel={onClose}
                        onSaved={skill => { onClose(); navigate(`/skills/${skill.ref}`); }} />
        )}
      </div>
    </div>,
    document.body,
  );
}

/** /skills/shared/:token — another user's shared skill, reviewed before copying. */
export default function SharedSkillPage() {
  const { token = '' } = useParams();
  const navigate = useNavigate();
  const [preview, setPreview] = useState<ImportPreview | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    useSkillStore.getState().previewShared(token)
      .then(setPreview)
      .catch(err => setError(err instanceof Error ? err.message : '打开分享失败'));
  }, [token]);

  return (
    <div className="flex-1 min-w-0 overflow-y-auto">
      <div className="page-col pb-16 pt-5 md:pt-8 space-y-5">
        <div className="flex items-start gap-3">
          <div>
            <Link to="/skills" className="inline-flex items-center gap-0.5 text-xs text-ink3 hover:text-ink">
              <ChevronLeftIcon className="w-3.5 h-3.5" />技能
            </Link>
            <h1 className="mt-3 text-[22px] md:text-[26px] leading-tight font-semibold tracking-tight text-ink">别人分享给你的技能</h1>
            <p className="text-xs text-ink3">导入会在你的技能库里复制一份，之后对方怎么改都不影响你的这份。</p>
          </div>
        </div>
        <section className={`${card} pt-6`}>
          {error ? (
            <p className="flex items-center gap-2 text-sm text-ink2"><AlertTriangleIcon className="w-4 h-4 text-warn" />{error}</p>
          ) : !preview ? (
            <p className="text-xs text-ink3">加载中…</p>
          ) : (
            <ImportReview preview={preview} onCancel={() => navigate('/skills')}
                          onSaved={skill => navigate(`/skills/${skill.ref}`)} />
          )}
        </section>
      </div>
    </div>
  );
}
