"use client";

export type Band = "high" | "medium" | "low";

// Same colours as ConfidenceBadge, so a chip and a card badge read as one thing.
const BANDS: { value: Band; label: string; dot: string; text: string }[] = [
  { value: "high", label: "High", dot: "bg-good", text: "text-good" },
  { value: "medium", label: "Medium", dot: "bg-warn", text: "text-warn" },
  { value: "low", label: "Low", dot: "bg-serious", text: "text-serious" },
];

/** Multi-select band filter. No band selected means no filter. */
export default function ConfidenceFilter({
  selected,
  onChange,
  counts,
}: {
  selected: Band[];
  onChange: (selected: Band[]) => void;
  counts: Record<Band, number>;
}) {
  const toggle = (band: Band) =>
    onChange(
      selected.includes(band)
        ? selected.filter((b) => b !== band)
        : BANDS.map((b) => b.value).filter((b) => b === band || selected.includes(b))
    );

  return (
    <div
      role="group"
      aria-label="Filter by confidence"
      className="flex items-center gap-1 rounded-xl border border-line bg-surface p-1"
    >
      {BANDS.map((band) => {
        const on = selected.includes(band.value);
        return (
          <button
            key={band.value}
            aria-pressed={on}
            onClick={() => toggle(band.value)}
            title={`${on ? "Hide" : "Show only"} ${band.label.toLowerCase()} confidence picks`}
            className={`inline-flex items-center gap-1.5 rounded-lg px-3 py-1.5 text-sm tabular-nums transition-colors ${
              on ? `bg-raised font-semibold ${band.text}` : "text-ink2 hover:text-ink"
            }`}
          >
            <span aria-hidden className={`h-2 w-2 rounded-full ${band.dot}`} />
            {band.label} ({counts[band.value]})
          </button>
        );
      })}
      {selected.length > 0 && (
        <button
          onClick={() => onChange([])}
          className="rounded-lg px-2.5 py-1.5 text-xs text-muted hover:text-ink"
        >
          Clear
        </button>
      )}
    </div>
  );
}
