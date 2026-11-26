/** The one switch. */
export default function Switch({ checked, disabled, onChange, label, title }: {
  checked: boolean; disabled?: boolean; onChange: (v: boolean) => void; label: string; title?: string;
}) {
  return (
    <button type="button" role="switch" aria-checked={checked} aria-label={label} title={title} disabled={disabled}
            onClick={e => { e.stopPropagation(); onChange(!checked); }}
            className={`relative hit inline-flex w-[34px] h-5 flex-shrink-0 rounded-full transition-colors disabled:opacity-40 ${checked ? 'bg-solid' : 'bg-line2'}`}>
      <span className={`absolute top-[3px] left-[3px] w-3.5 h-3.5 rounded-full bg-page transition-transform ${checked ? 'translate-x-[14px]' : ''}`} />
    </button>
  );
}
