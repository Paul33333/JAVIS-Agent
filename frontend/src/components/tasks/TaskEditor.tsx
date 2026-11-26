/**
 * Create / edit a scheduled task (modal). Driven by taskStore.editor, so any
 * entry point (新建按钮, a starter template, 编辑 on the detail page) opens the
 * same dialog. The "接下来 3 次运行" preview comes from the server — it owns
 * the schedule math, so what the user sees is exactly what will fire.
 */
import { useEffect, useMemo, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { useNavigate } from 'react-router-dom';
import { useChatStore } from '../../store/chatStore';
import { useProjectStore } from '../../store/projectStore';
import { useTaskStore } from '../../store/taskStore';
import type { ConversationMode, ScheduleSpec, ScheduleType, TaskDraft } from '../../types';
import {
  COMMON_TIMEZONES, MODE_LABELS, SCHEDULE_TYPE_LABELS, WEEKDAY_LABELS,
  browserTimezone, formatFireTime, formatRelative, scheduleOfType,
} from '../../utils/schedule';
import { LoaderIcon, PuzzleIcon, XIcon } from '../icons';
import { pickableSkills, useSkillStore } from '../../store/skillStore';
import { useMcpStore } from '../../store/mcpStore';

const TYPES: ScheduleType[] = ['daily', 'weekly', 'monthly', 'interval', 'once'];

// No width here: callers add one (two width utilities would fight).
const inputCls =
  'text-sm px-3 py-2 rounded-xl border border-line bg-raised ' +
  'text-ink outline-none focus:border-ink3 ' +
  'transition-all ' +
  'placeholder:text-ink4 [color-scheme:light]';

function Label({ children, hint }: { children: React.ReactNode; hint?: React.ReactNode }) {
  return (
    <div className="flex items-baseline justify-between mb-1.5">
      <span className="text-xs font-semibold text-ink2">{children}</span>
      {hint && <span className="text-xs text-ink3">{hint}</span>}
    </div>
  );
}

function Chip({ active, onClick, children, title }: {
  active: boolean; onClick: () => void; children: React.ReactNode; title?: string;
}) {
  return (
    <button
      type="button"
      onClick={onClick}
      title={title}
      aria-pressed={active}
      className={`px-3 py-1.5 rounded-lg text-xs font-medium border transition-colors ${
        active
          ? 'border-ink bg-wash text-ink font-medium'
          : 'border-line text-ink2 hover:bg-wash'
      }`}
    >
      {children}
    </button>
  );
}

function ScheduleFields({ value, onChange, limits }: {
  value: ScheduleSpec;
  onChange: (s: ScheduleSpec) => void;
  limits: { min: number; max: number };
}) {
  const timeInput = (time: string, set: (t: string) => void) => (
    <input type="time" value={time} onChange={e => e.target.value && set(e.target.value)}
           className={`${inputCls} w-32`} aria-label="时间" />
  );

  switch (value.type) {
    case 'once':
      return (
        <input type="datetime-local" value={value.run_at}
               onChange={e => e.target.value && onChange({ type: 'once', run_at: e.target.value.slice(0, 16) })}
               className={`${inputCls} w-60`} aria-label="运行时间" />
      );
    case 'daily':
      return <div className="flex items-center gap-2 text-sm text-ink2 whitespace-nowrap">每天 {timeInput(value.time, t => onChange({ ...value, time: t }))}</div>;
    case 'weekly': {
      const toggle = (d: number) => {
        const has = value.days.includes(d);
        const days = has ? value.days.filter(x => x !== d) : [...value.days, d].sort((a, b) => a - b);
        if (days.length) onChange({ ...value, days });
      };
      const preset = (days: number[]) => onChange({ ...value, days });
      return (
        <div className="space-y-2.5">
          <div className="flex flex-wrap gap-1.5">
            {WEEKDAY_LABELS.map((l, d) => (
              <button
                key={d} type="button" onClick={() => toggle(d)} aria-pressed={value.days.includes(d)}
                className={`w-9 h-9 rounded-full text-xs font-semibold border transition-colors ${
                  value.days.includes(d)
                    ? 'bg-solid border-accent/30 text-onsolid'
                    : 'border-line text-ink2 hover:bg-wash'
                }`}
              >
                {l}
              </button>
            ))}
            <span className="mx-1 w-px bg-wash2" />
            <Chip active={value.days.join() === '0,1,2,3,4'} onClick={() => preset([0, 1, 2, 3, 4])}>工作日</Chip>
            <Chip active={value.days.join() === '5,6'} onClick={() => preset([5, 6])}>周末</Chip>
          </div>
          <div className="flex items-center gap-2 text-sm text-ink2 whitespace-nowrap">时间 {timeInput(value.time, t => onChange({ ...value, time: t }))}</div>
        </div>
      );
    }
    case 'monthly':
      return (
        <div className="flex flex-wrap items-center gap-2 text-sm text-ink2">
          每月
          <select value={value.day} onChange={e => onChange({ ...value, day: Number(e.target.value) })}
                  className={`${inputCls} w-20`} aria-label="日期">
            {Array.from({ length: 31 }, (_, i) => i + 1).map(d => <option key={d} value={d}>{d}</option>)}
          </select>
          日 {timeInput(value.time, t => onChange({ ...value, time: t }))}
          {value.day > 28 && <span className="text-xs text-ink3 w-full">没有 {value.day} 日的月份会在当月最后一天运行</span>}
        </div>
      );
    case 'interval':
      return (
        <div className="flex flex-wrap items-center gap-2 text-sm text-ink2">
          每隔
          <input type="number" min={limits.min} max={limits.max} value={value.hours}
                 onChange={e => {
                   const h = Math.round(Number(e.target.value));
                   if (Number.isFinite(h) && h > 0) onChange({ type: 'interval', hours: h }); // new grid origin
                 }}
                 className={`${inputCls} w-24`} aria-label="间隔小时数" />
          小时运行一次
          <span className="text-xs text-ink3 w-full">从保存时起算，范围 {limits.min}–{limits.max} 小时</span>
        </div>
      );
  }
}

function usePreview(schedule: ScheduleSpec, timezone: string) {
  const previewSchedule = useTaskStore(s => s.previewSchedule);
  const [state, setState] = useState<{ runs: string[]; error: string | null; loading: boolean }>(
    { runs: [], error: null, loading: true });
  const seq = useRef(0);
  const key = JSON.stringify([schedule, timezone]);
  useEffect(() => {
    const n = ++seq.current;
    setState(s => ({ ...s, loading: true }));
    const t = setTimeout(async () => {
      try {
        const runs = await previewSchedule(schedule, timezone);
        if (n === seq.current) setState({ runs, error: null, loading: false });
      } catch (err) {
        if (n === seq.current) setState({ runs: [], error: err instanceof Error ? err.message : '无法计算', loading: false });
      }
    }, 300);
    return () => clearTimeout(t);
  }, [key]); // eslint-disable-line react-hooks/exhaustive-deps
  return state;
}

/** 使用技能 — skills every run picks, like / in the composer. */
function SkillsField({ value, onChange }: { value: string[]; onChange: (names: string[]) => void }) {
  const builtin = useSkillStore(s => s.builtin);
  const mine = useSkillStore(s => s.mine);
  const loaded = useSkillStore(s => s.loaded);
  const max = useSkillStore(s => s.limits?.invoke_max ?? 3);
  useEffect(() => { if (!loaded) useSkillStore.getState().fetch(); }, [loaded]);
  const options = pickableSkills(builtin, mine).filter(s => !value.includes(s.name));
  if (!loaded || (!options.length && !value.length)) return null;
  return (
    <div>
      <Label hint="每次运行都按这些技能的说明来做">使用技能</Label>
      <div className="flex flex-wrap items-center gap-1.5">
        {value.map(name => (
          <span key={name} className="inline-flex items-center gap-1 pl-2 pr-1 py-1 rounded-lg border border-line bg-wash text-xs text-ink2">
            <PuzzleIcon className="w-3.5 h-3.5" /><span className="font-mono">{name}</span>
            <button type="button" aria-label={`移除技能 ${name}`} onClick={() => onChange(value.filter(n => n !== name))}
                    className="p-0.5 rounded-full text-ink2 hover:text-bad"><XIcon className="w-3 h-3" /></button>
          </span>
        ))}
        {value.length < max && options.length > 0 && (
          <select value="" aria-label="添加技能" onChange={e => e.target.value && onChange([...value, e.target.value])}
                  className={`${inputCls} w-auto text-xs py-1`}>
            <option value="">＋ 添加技能</option>
            {options.map(s => <option key={s.id} value={s.name}>{s.name}</option>)}
          </select>
        )}
      </div>
    </div>
  );
}

/** 使用连接器 — a run can use only these (none by default): the others get no
    proxy rule, so nothing in its sandbox can use their credentials. */
function ConnectorsField({ value, onChange }: { value: string[]; onChange: (ids: string[]) => void }) {
  const servers = useMcpStore(s => s.servers);
  const loaded = useMcpStore(s => s.loaded);
  const available = useMcpStore(s => s.enabled);
  useEffect(() => { if (!loaded) useMcpStore.getState().fetch().catch(() => {}); }, [loaded]);
  const shown = servers.filter(s => s.enabled || value.includes(s.id));
  if (!loaded || !available || !shown.length) return null;
  const selected = shown.some(s => value.includes(s.id));
  return (
    <div>
      <Label hint="只有选中的，这个任务才能使用">使用连接器</Label>
      <div className="flex flex-wrap gap-1.5">
        {shown.map(s => {
          const on = value.includes(s.id);
          const note = !s.enabled ? '已关闭' : s.oauth?.status === 'needs_login' ? '需登录' : null;
          return (
            <Chip key={s.id} active={on} title={s.description || s.host}
                  onClick={() => onChange(on ? value.filter(id => id !== s.id) : [...value, s.id])}>
              <span className="font-mono">{s.name}</span>
              {note && <span className="ml-1 text-warn">{note}</span>}
            </Chip>
          );
        })}
      </div>
      {selected && (
        <p className="mt-1.5 text-xs text-ink3 leading-relaxed">
          运行时无人值守，选中连接器的权限（包括写入）都可能被用到。只选这个任务需要的，并尽量使用权限小的凭据。
        </p>
      )}
    </div>
  );
}

/** 所属项目 — shown once the user has a project (or the task is in one). */
function ProjectField({ value, onChange }: { value: string | null; onChange: (id: string | null) => void }) {
  const projects = useProjectStore(s => s.projects);
  const loaded = useProjectStore(s => s.loaded);
  const fetchProjects = useProjectStore(s => s.fetchProjects);
  useEffect(() => { if (!loaded) fetchProjects(); }, [loaded, fetchProjects]);
  if (!projects.length && !value) return null;
  const known = !value || projects.some(p => p.id === value);
  return (
    <div>
      <Label hint="生成的对话会放进这个项目">所属项目</Label>
      <select value={value ?? ''} onChange={e => onChange(e.target.value || null)}
              aria-label="所属项目" className={`${inputCls} w-full sm:w-64`}>
        <option value="">不归入项目</option>
        {!known && <option value={value!}>（项目加载中）</option>}
        {projects.map(p => <option key={p.id} value={p.id}>{p.name}</option>)}
      </select>
      {value && (
        <p className="mt-1.5 text-xs text-ink3 leading-relaxed">
          每次运行都会带上该项目的指令和资料。
        </p>
      )}
    </div>
  );
}

function EditorDialog() {
  const editor = useTaskStore(s => s.editor)!;
  const closeEditor = useTaskStore(s => s.closeEditor);
  const createTask = useTaskStore(s => s.createTask);
  const updateTask = useTaskStore(s => s.updateTask);
  const limits = useTaskStore(s => s.limits);
  const navigate = useNavigate();

  const [draft, setDraft] = useState<TaskDraft>(editor.draft);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const editing = !!editor.task;
  const nameRef = useRef<HTMLInputElement>(null);
  // The keydown listener is bound once; read `saving` through a ref, or it
  // sees the mount-time `false` forever and Escape closes mid-save.
  const savingRef = useRef(false);
  savingRef.current = saving;

  useEffect(() => {
    nameRef.current?.focus();
    const onKey = (e: KeyboardEvent) => { if (e.key === 'Escape' && !savingRef.current) closeEditor(); };
    document.addEventListener('keydown', onKey);
    return () => document.removeEventListener('keydown', onKey);
  }, []); // eslint-disable-line react-hooks/exhaustive-deps

  const preview = usePreview(draft.schedule, draft.timezone);

  const timezones = useMemo(() => {
    const set = new Set([draft.timezone, browserTimezone(), ...COMMON_TIMEZONES]);
    return [...set];
  }, [draft.timezone]);

  const nameMax = limits?.name_max_chars ?? 60;
  const promptMax = limits?.prompt_max_chars ?? 8000;
  const canSave = draft.name.trim() && draft.prompt.trim() && !saving && draft.prompt.length <= promptMax;

  const save = async () => {
    if (!canSave) return;
    setSaving(true);
    setError(null);
    try {
      if (editor.task) {
        // `enabled` is left out: the list toggle owns it.
        const moved = (draft.project_id ?? null) !== (editor.task.project_id ?? null);
        await updateTask(editor.task.id, {
          name: draft.name, prompt: draft.prompt, schedule: draft.schedule,
          timezone: draft.timezone, conversation_mode: draft.conversation_mode,
          ...(moved ? { project_id: draft.project_id ?? null } : {}),
          skills: draft.skills || [],
          connectors: draft.connectors || [],
        });
        // A `continue` task's conversation moves with it (server-side).
        if (moved) useChatStore.getState().fetchConversations();
      } else {
        const task = await createTask(draft);
        // From a 定时任务草稿 card: stay in the chat (the card turns into 已创建).
        if (!draft.origin_proposal_id) navigate(`/tasks/${task.id}`);
      }
      closeEditor();
    } catch (err) {
      setError(err instanceof Error ? err.message : '保存失败');
    } finally {
      setSaving(false);
    }
  };

  return createPortal(
    <div className="fixed inset-0 z-50 flex items-end sm:items-center justify-center" role="dialog" aria-modal="true"
         aria-label={editing ? '编辑定时任务' : '新建定时任务'}>
      <div className="absolute inset-0 bg-black/30 animate-fade-in" onClick={() => !saving && closeEditor()} />
      <div className="relative w-full sm:max-w-xl max-h-[92dvh] flex flex-col bg-raised sm:rounded-2xl rounded-t-2xl shadow-2xl border border-line animate-fade-in-up">
        {/* Header */}
        <div className="flex items-center justify-between px-5 py-4 border-b border-line">
          <h2 className="flex items-center gap-2 text-sm font-semibold text-ink">
            {editing ? '编辑定时任务' : '新建定时任务'}
          </h2>
          <button onClick={closeEditor} disabled={saving} aria-label="关闭"
                  className="w-7 h-7 flex items-center justify-center rounded-lg text-ink3 hover:text-ink2 hover:bg-wash">
            <XIcon className="w-4 h-4" />
          </button>
        </div>

        {/* Body */}
        <div className="flex-1 overflow-y-auto px-5 py-4 space-y-5">
          <div>
            <Label>任务名称</Label>
            <input ref={nameRef} value={draft.name} maxLength={nameMax}
                   onChange={e => setDraft(d => ({ ...d, name: e.target.value }))}
                   placeholder="例如：每日 AI 前沿简报" className={`${inputCls} w-full`} />
          </div>

          <div>
            <Label hint={`${draft.prompt.length} / ${promptMax}`}>任务内容</Label>
            <textarea value={draft.prompt} rows={6}
                      onChange={e => setDraft(d => ({ ...d, prompt: e.target.value }))}
                      placeholder="写清楚要研究什么、关注哪些来源、输出什么格式。每次运行都按这段指令来做。"
                      className={`${inputCls} w-full resize-y min-h-[120px] leading-relaxed`} />
            <p className="mt-1.5 text-xs text-ink3 leading-relaxed">
              任务在后台自动运行，中途不会向你提问——需要的偏好（语言、篇幅、格式）请直接写进来。
            </p>
          </div>

          <div>
            <Label>重复</Label>
            <div className="flex flex-wrap gap-1.5 mb-3">
              {TYPES.map(t => (
                <Chip key={t} active={draft.schedule.type === t}
                      onClick={() => draft.schedule.type !== t && setDraft(d => ({ ...d, schedule: scheduleOfType(t, d.schedule) }))}>
                  {SCHEDULE_TYPE_LABELS[t]}
                </Chip>
              ))}
            </div>
            <ScheduleFields value={draft.schedule}
                            onChange={schedule => setDraft(d => ({ ...d, schedule }))}
                            limits={{ min: limits?.min_interval_hours ?? 1, max: limits?.max_interval_hours ?? 168 }} />
          </div>

          <div>
            <Label hint="时间按此时区解释">时区</Label>
            <select value={draft.timezone} onChange={e => setDraft(d => ({ ...d, timezone: e.target.value }))}
                    className={`${inputCls} w-full sm:w-64`}>
              {timezones.map(tz => (
                <option key={tz} value={tz}>{tz}{tz === browserTimezone() ? '（本机）' : ''}</option>
              ))}
            </select>
          </div>

          <div>
            <Label>结果保存</Label>
            <div className="grid sm:grid-cols-3 gap-2">
              {(['new', 'continue', 'javis'] as ConversationMode[]).map(m => (
                <button key={m} type="button" onClick={() => setDraft(d => ({ ...d, conversation_mode: m }))}
                        aria-pressed={draft.conversation_mode === m}
                        className={`text-left px-3.5 py-3 rounded-xl border transition-colors ${
                          draft.conversation_mode === m
                            ? 'border-ink bg-wash'
                            : 'border-line hover:bg-wash'
                        }`}>
                  <div className={`text-xs font-semibold ${draft.conversation_mode === m ? 'text-ink' : 'text-ink'}`}>
                    {MODE_LABELS[m].title}
                  </div>
                  <div className="text-xs mt-0.5 text-ink3 leading-relaxed">{MODE_LABELS[m].hint}</div>
                </button>
              ))}
            </div>
          </div>

          {/* A `javis` fire is an event in the main line (javis.enqueue_scheduled):
              it runs with the main line's project-less context and read-only
              connectors, so the task's own picks would do nothing there. */}
          {draft.conversation_mode === 'javis' ? (
            <div className="text-xs text-ink3 leading-relaxed">
              送入主线的任务在 Javis 主线里处理：用主线的记忆与工作区，连接器只读；项目、技能、连接器在这里不用选。
            </div>
          ) : (
            <>
              <ProjectField value={draft.project_id ?? null}
                            onChange={project_id => setDraft(d => ({ ...d, project_id }))} />

              <SkillsField value={draft.skills || []} onChange={skills => setDraft(d => ({ ...d, skills }))} />

              <ConnectorsField value={draft.connectors || []} onChange={connectors => setDraft(d => ({ ...d, connectors }))} />
            </>
          )}

          {/* Preview — three upcoming fires, straight from the server */}
          <div className="rounded-xl bg-wash border border-line px-3.5 py-3">
            <div className="text-xs font-semibold text-ink2 mb-1.5 flex items-center gap-1.5">
              接下来的运行时间
              {preview.loading && <LoaderIcon className="w-3 h-3 animate-spin-slow text-ink3" />}
            </div>
            {preview.error ? (
              <div className="text-xs text-bad">{preview.error}</div>
            ) : preview.runs.length === 0 && !preview.loading ? (
              <div className="text-xs text-warn">该时间已过，不会再运行</div>
            ) : (
              <ol className="space-y-1">
                {preview.runs.map((r, i) => (
                  <li key={r} className="flex items-center gap-2 text-xs text-ink2 num">
                    <span className={`w-1.5 h-1.5 rounded-full ${['bg-accent', 'bg-ink3', 'bg-ink3'][i % 3]}`} />
                    {formatFireTime(r)}
                    <span className="text-ink3">· {formatRelative(r)}</span>
                  </li>
                ))}
              </ol>
            )}
          </div>
        </div>

        {/* Footer */}
        <div className="px-5 py-3.5 border-t border-line flex items-center gap-3">
          <div className="flex-1 min-w-0 text-xs text-bad truncate" role="alert" title={error || undefined}>{error}</div>
          <button onClick={closeEditor} disabled={saving}
                  className="px-4 py-2 rounded-xl text-sm text-ink2 hover:bg-wash transition-colors">
            取消
          </button>
          <button onClick={save} disabled={!canSave}
                  className="px-4 py-2 rounded-xl text-sm font-semibold bg-solid hover:bg-solid2 text-onsolid transition-colors disabled:opacity-40 disabled:cursor-not-allowed flex items-center gap-1.5">
            {saving && <LoaderIcon className="w-3.5 h-3.5 animate-spin-slow" />}
            {editing ? '保存' : '创建任务'}
          </button>
        </div>
      </div>
    </div>,
    document.body,
  );
}

/** Mounted once in the app shell; renders only while the editor is open.
    Keyed on the edited task so reopening always starts from fresh state. */
export default function TaskEditor() {
  const editor = useTaskStore(s => s.editor);
  if (!editor) return null;
  return <EditorDialog key={editor.task?.id ?? 'new'} />;
}
