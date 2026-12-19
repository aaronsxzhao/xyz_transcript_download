export default function ExportTranscriptOption({
  checked, onChange, quotes = false,
}: {
  checked: boolean;
  onChange: (checked: boolean) => void;
  quotes?: boolean;
}) {
  return (
    <label className="flex min-h-[44px] cursor-pointer items-center gap-[9px] border-b border-[var(--ui-border)] px-3 py-2 font-sans text-[13px] text-[var(--ui-text)]">
      <input
        type="checkbox"
        className="h-4 w-4 shrink-0 accent-[var(--ui-accent)]"
        checked={checked}
        onChange={(event) => onChange(event.target.checked)}
      />
      {quotes ? "Include transcript quotes" : "Include full transcript"}
    </label>
  );
}
