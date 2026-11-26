/** Between steps: the model is reading what came back. */
export default function PendingIndicator({ label = '正在看结果' }: { label?: string }) {
  return <div className="h-7 px-1.5 flex items-center text-[13px]" role="status"><span className="live-text">{label}…</span></div>;
}
