"use client";

export type ViewMode = "all" | "bankers";

export default function ModeTabs({
  mode,
  onChange,
  bankerCount,
}: {
  mode: ViewMode;
  onChange: (mode: ViewMode) => void;
  bankerCount: number;
}) {
  const tabs: { value: ViewMode; label: string }[] = [
    { value: "all", label: "All picks" },
    { value: "bankers", label: `★ Bankers${bankerCount ? ` (${bankerCount})` : ""}` },
  ];
  return (
    <div role="tablist" className="flex gap-1 rounded-xl border border-line bg-surface p-1">
      {tabs.map((tab) => {
        const active = tab.value === mode;
        return (
          <button
            key={tab.value}
            role="tab"
            aria-selected={active}
            onClick={() => onChange(tab.value)}
            className={`rounded-lg px-3.5 py-1.5 text-sm tabular-nums transition-colors ${
              active ? "bg-raised font-semibold text-ink" : "text-ink2 hover:text-ink"
            }`}
          >
            {tab.label}
          </button>
        );
      })}
    </div>
  );
}
