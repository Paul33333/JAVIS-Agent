/**
 * 记忆 — the user's long-term memory: the two switches and their own files.
 * Project memory lives on each project's page.
 */
import { useEffect, useState } from 'react';
import { useMemoryStore, type MemorySettings } from '../store/memoryStore';
import MemoryManager from '../components/memory/MemoryManager';
import { card, sectionTitle } from '../components/projects/ProjectSections';
import PageHeader, { Page } from '../components/shell/PageHeader';
import Switch from '../components/ui/Switch';

export default function MemoryPage() {
  const settings = useMemoryStore(s => s.settings);
  const { fetchSettings, updateSettings } = useMemoryStore.getState();
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    fetchSettings().catch(err => setError(err instanceof Error ? err.message : '加载设置失败'));
  }, [fetchSettings]);

  const set = (patch: Partial<MemorySettings>) =>
    updateSettings(patch).catch(err => setError(err instanceof Error ? err.message : '保存失败'));

  return (
    <Page>
        <PageHeader title="记忆" note={<>跨对话保留的笔记：你的偏好、关于你的信息、长期跟踪的课题。<code>profile.md</code> 每轮都会完整带上，其他文件需要时再读。项目专属的记忆在各项目页里。</>} />

        <section className="pb-9">
          <MemoryManager />
        </section>

        <section className={`${card} pt-6 pb-9 space-y-3`}>
          <h2 className={sectionTitle}>设置</h2>
          {error && <p className="text-xs text-bad">{error}</p>}
          <div className="flex items-center gap-6 py-1">
            <div className="flex-1">
              <p className="text-[15px] text-ink">使用记忆</p>
              <p className="mt-0.5 text-[13px] text-ink2 leading-relaxed max-w-[60ch]">关闭后 Javis 完全看不到记忆，记忆本身保留。</p>
            </div>
            <Switch label="使用记忆" checked={!!settings?.enabled} disabled={!settings}
                    onChange={v => set({ enabled: v })} />
          </div>
          <div className={`flex items-start gap-3 ${settings && !settings.enabled ? 'opacity-50' : ''}`}>
            <div className="flex-1">
              <p className="text-[15px] text-ink">自动记忆</p>
              <p className="mt-0.5 text-[13px] text-ink2 leading-relaxed max-w-[60ch]">
                允许 Javis 在对话中自己写入记忆（定时任务也包括在内）；每次写入都会显示在对话里，可以撤销。关闭后记忆只读，只能在这里手动编辑。
              </p>
            </div>
            <Switch label="自动记忆" checked={!!settings?.auto_write}
                    disabled={!settings || !settings.enabled}
                    onChange={v => set({ auto_write: v })} />
          </div>
        </section>
    </Page>
  );
}
