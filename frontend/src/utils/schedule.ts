/**
 * Scheduled-task display helpers: Chinese schedule descriptions, relative
 * times, status/trigger labels, editor defaults and the three starter
 * templates. The backend owns the schedule math (next fire times come from
 * the server, incl. the editor preview) — nothing here computes a fire time.
 */
import type {
  ConversationMode, ScheduleSpec, ScheduleType, TaskDraft, TaskRunStatus, TaskRunTrigger,
} from '../types';

export const WEEKDAY_LABELS = ['一', '二', '三', '四', '五', '六', '日'];

export const SCHEDULE_TYPE_LABELS: Record<ScheduleType, string> = {
  once: '仅一次',
  daily: '每天',
  weekly: '每周',
  monthly: '每月',
  interval: '按间隔',
};

export function describeSchedule(spec: ScheduleSpec): string {
  switch (spec.type) {
    case 'once': {
      const [d, t] = spec.run_at.split('T');
      const [, m, day] = d.split('-').map(Number);
      return `仅一次 · ${m}月${day}日 ${t}`;
    }
    case 'daily':
      return `每天 ${spec.time}`;
    case 'weekly': {
      const days = [...spec.days].sort((a, b) => a - b);
      if (days.length === 7) return `每天 ${spec.time}`;
      if (days.join() === '0,1,2,3,4') return `工作日 ${spec.time}`;
      if (days.join() === '5,6') return `周末 ${spec.time}`;
      return `每周${days.map(d => WEEKDAY_LABELS[d]).join('、')} ${spec.time}`;
    }
    case 'monthly':
      return `每月 ${spec.day} 日 ${spec.time}`;
    case 'interval':
      return spec.hours % 24 === 0 && spec.hours >= 24
        ? `每 ${spec.hours / 24} 天`
        : `每 ${spec.hours} 小时`;
  }
}

function startOfDay(d: Date): number {
  return new Date(d.getFullYear(), d.getMonth(), d.getDate()).getTime();
}

function hhmm(d: Date): string {
  return `${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}`;
}

/** "今天 08:00" / "明天 08:00" / "10月24日 周五 08:00" (browser local time). */
export function formatFireTime(iso: string | null | undefined): string {
  if (!iso) return '—';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return '—';
  const days = Math.round((startOfDay(d) - startOfDay(new Date())) / 86_400_000);
  if (days === 0) return `今天 ${hhmm(d)}`;
  if (days === 1) return `明天 ${hhmm(d)}`;
  if (days === -1) return `昨天 ${hhmm(d)}`;
  const wd = WEEKDAY_LABELS[(d.getDay() + 6) % 7];
  const year = d.getFullYear() !== new Date().getFullYear() ? `${d.getFullYear()}年` : '';
  return `${year}${d.getMonth() + 1}月${d.getDate()}日 周${wd} ${hhmm(d)}`;
}

/** "3 分钟后" / "2 小时前" / "5 天后". */
export function formatRelative(iso: string | null | undefined, now = Date.now()): string {
  if (!iso) return '';
  const t = new Date(iso).getTime();
  if (Number.isNaN(t)) return '';
  const diff = t - now;
  const abs = Math.abs(diff);
  const suffix = diff >= 0 ? '后' : '前';
  if (abs < 60_000) return diff >= 0 ? '即将' : '刚刚';
  if (abs < 3_600_000) return `${Math.round(abs / 60_000)} 分钟${suffix}`;
  if (abs < 86_400_000) return `${Math.round(abs / 3_600_000)} 小时${suffix}`;
  return `${Math.round(abs / 86_400_000)} 天${suffix}`;
}

export function formatDuration(seconds: number | null | undefined): string {
  if (seconds == null || !Number.isFinite(seconds)) return '';
  const s = Math.round(seconds);
  if (s < 60) return `${s} 秒`;
  const m = Math.floor(s / 60);
  if (m < 60) return `${m} 分 ${s % 60} 秒`;
  return `${Math.floor(m / 60)} 小时 ${m % 60} 分`;
}

export const TRIGGER_LABELS: Record<TaskRunTrigger, string> = {
  schedule: '定时',
  catchup: '补跑',
  manual: '手动',
};

export const STATUS_META: Record<TaskRunStatus, { label: string; cls: string }> = {
  running: { label: '运行中', cls: 'text-accent' },
  succeeded: { label: '成功', cls: 'text-ok' },
  failed: { label: '失败', cls: 'text-bad' },
  cancelled: { label: '已停止', cls: 'text-ink2' },
  skipped: { label: '已跳过', cls: 'text-warn' },
  missed: { label: '已错过', cls: 'text-warn' },
};

export const MODE_LABELS: Record<ConversationMode, { title: string; hint: string }> = {
  new: { title: '每次新建对话', hint: '每次运行互不干扰，适合独立的简报' },
  continue: { title: '延续同一对话', hint: '能看到上次的结果和工作区文件，适合追踪变化' },
  javis: { title: '送入 Javis 主线', hint: '交给 Javis 在主线里处理，值得告诉你时才通知你' },
};

export function browserTimezone(): string {
  try {
    return Intl.DateTimeFormat().resolvedOptions().timeZone || 'Asia/Shanghai';
  } catch {
    return 'Asia/Shanghai';
  }
}

export const COMMON_TIMEZONES = [
  'Asia/Shanghai', 'Asia/Hong_Kong', 'Asia/Taipei', 'Asia/Tokyo', 'Asia/Singapore',
  'Europe/London', 'Europe/Berlin', 'America/New_York', 'America/Los_Angeles', 'UTC',
];

/** Local "YYYY-MM-DDTHH:MM" an hour from now, rounded to the next quarter. */
export function defaultOnceRunAt(): string {
  const d = new Date(Date.now() + 3_600_000);
  d.setMinutes(Math.ceil(d.getMinutes() / 15) * 15, 0, 0);
  const pad = (n: number) => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

/** A schedule of `type`, carrying over the time-of-day from `prev` if any. */
export function scheduleOfType(type: ScheduleType, prev?: ScheduleSpec): ScheduleSpec {
  const time = prev && 'time' in prev ? prev.time : prev?.type === 'once' ? prev.run_at.slice(11) : '08:00';
  switch (type) {
    case 'once': return { type, run_at: defaultOnceRunAt() };
    case 'daily': return { type, time };
    case 'weekly': return { type, days: prev?.type === 'weekly' ? prev.days : [0], time };
    case 'monthly': return { type, day: prev?.type === 'monthly' ? prev.day : 1, time };
    case 'interval': return { type, hours: prev?.type === 'interval' ? prev.hours : 6 };
  }
}

export function emptyDraft(): TaskDraft {
  return {
    name: '',
    prompt: '',
    schedule: { type: 'daily', time: '08:00' },
    timezone: browserTimezone(),
    conversation_mode: 'new',
    enabled: true,
  };
}

export interface TaskTemplate {
  title: string;
  blurb: string;
  draft: Omit<TaskDraft, 'timezone' | 'enabled'>;
}

export const TASK_TEMPLATES: TaskTemplate[] = [
  {
    title: '每日 AI 前沿简报',
    blurb: '每天早上 8:30 汇总过去 24 小时的 AI 重要进展',
    draft: {
      name: '每日 AI 前沿简报',
      prompt: '检索过去 24 小时内人工智能领域最重要的 5–8 条进展（大模型发布、重要论文、产业与融资动态）。每条给出一句话摘要、为什么重要，并附上原始来源链接。最后用 3 句话总结今天的整体趋势。',
      schedule: { type: 'daily', time: '08:30' },
      conversation_mode: 'new',
    },
  },
  {
    title: '每周行业动态追踪',
    blurb: '每周一对比上周，找出新能源汽车行业的新变化',
    draft: {
      name: '新能源汽车周报',
      prompt: '追踪新能源汽车行业过去一周的重要动态：政策变化、主要车企销量与新品、电池供应链与价格变动。与上一次的报告对比，重点指出新的变化，并把完整周报保存为 Markdown 文件到 outputs/。',
      schedule: { type: 'weekly', days: [0], time: '09:00' },
      conversation_mode: 'continue',
    },
  },
  {
    title: '论文追踪',
    blurb: '每周五傍晚精选本周 arXiv 上值得读的 RAG 论文',
    draft: {
      name: 'RAG 论文周选',
      prompt: '在 arXiv 上检索本周新发布的关于检索增强生成（RAG）的论文，挑选最值得读的 5 篇：说明各自要解决的问题、核心方法、主要实验结论与局限，并附上论文链接。',
      schedule: { type: 'weekly', days: [4], time: '18:00' },
      conversation_mode: 'new',
    },
  },
];
