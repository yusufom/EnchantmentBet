"use client";

import { useEffect, useState } from "react";

import AccuracyBar from "@/components/AccuracyBar";
import ConfidenceFilter, { type Band } from "@/components/ConfidenceFilter";
import DateNav, { todayISO } from "@/components/DateNav";
import ModeTabs, { type ViewMode } from "@/components/ModeTabs";
import PredictionCard from "@/components/PredictionCard";
import SkeletonCard from "@/components/SkeletonCard";
import SportTabs from "@/components/SportTabs";
import {
  usePredictions,
  useRefreshPredictions,
  useRefreshResults,
} from "@/hooks/usePredictions";
import type { Prediction, Sport } from "@/lib/types";

function BankerIntro({ bankers }: { bankers: Prediction[] }) {
  const pct = (v: number) => `${(v * 100).toFixed(0)}%`;
  const of = (m: "winner" | "double_chance") =>
    bankers.find((p) => p.banker?.market === m)?.banker ?? null;
  const w = of("winner");
  const dc = of("double_chance");
  const rates = [w?.expected_hit_rate, dc?.expected_hit_rate].filter(
    (v): v is number => v != null
  );
  return (
    <p className="mb-4 rounded-xl border border-warn/30 bg-surface px-4 py-3 text-xs leading-relaxed text-ink2">
      <span className="mr-1 font-semibold text-warn">★ Bankers</span>
      are the picks the model is surest about
      {w || dc ? (
        <>
          {" "}— a result at {w ? pct(w.threshold) : "the 1X2 bar"} or more, otherwise a
          double chance at {dc ? pct(dc.threshold) : "its bar"} or more
          {rates.length > 0 && (
            <>, which hit {rates.map(pct).join(" and ")} on unseen backtest games</>
          )}
        </>
      ) : null}
      . Claude reviews each one for risks the numbers can&apos;t see, and the
      day summary tracks whether the ones it backs do better than the ones it
      would avoid. Expect a few misses a day: 85% still loses one in seven.
    </p>
  );
}

function LastRefreshed({ iso }: { iso?: string }) {
  const [label, setLabel] = useState("");
  useEffect(() => {
    if (!iso) return;
    setLabel(new Date(iso).toLocaleString());
  }, [iso]);
  if (!iso) return null;
  return <span suppressHydrationWarning>Last refreshed {label}</span>;
}

export default function Home() {
  const [date, setDate] = useState(todayISO);
  const [sport, setSport] = useState<Sport>("football");
  const [mode, setMode] = useState<ViewMode>("all");
  const [bands, setBands] = useState<Band[]>([]);

  const { data, isLoading, isError, error, refetch } = usePredictions(date, sport);
  const refresh = useRefreshPredictions();
  const results = useRefreshResults();

  const predictions = data?.predictions ?? [];
  const bankers = predictions.filter((p) => p.banker);
  // Bankers are football-only; other sports always show every pick.
  const bankerMode = sport === "football" && mode === "bankers";
  const inMode = bankerMode ? bankers : predictions;
  // Counts follow the mode, so in banker mode each chip counts bankers.
  const bandCounts: Record<Band, number> = { high: 0, medium: 0, low: 0 };
  for (const p of inMode) bandCounts[p.confidence_label] += 1;
  const shown =
    bands.length === 0 ? inMode : inMode.filter((p) => bands.includes(p.confidence_label));
  const meta = data?.meta ?? [];
  const latestRefresh = meta
    .map((m) => m.refreshed_at)
    .sort()
    .at(-1);
  const isMock = meta.some((m) => m.data_source === "mock");

  const doRefresh = () => refresh.mutate({ date, sport });

  return (
    <main className="mx-auto max-w-6xl px-4 py-8">
      <header className="mb-6 flex flex-wrap items-end justify-between gap-4">
        <div>
          <h1 className="text-2xl font-bold tracking-tight">
            ✨ EnchantmentBet
          </h1>
          <p className="mt-1 text-sm text-ink2">
            Statistical football &amp; basketball predictions — form, injuries
            and team news factored in. Each sport refreshes and settles
            independently.
          </p>
        </div>
        <div className="text-right text-xs text-muted">
          <LastRefreshed iso={latestRefresh} />
          {isMock && (
            <div className="mt-1 inline-block rounded-full border border-line bg-raised px-2 py-0.5">
              sample data — add API keys for live fixtures
            </div>
          )}
        </div>
      </header>

      <div className="mb-6 flex flex-wrap items-center justify-between gap-3">
        <div className="flex flex-wrap items-center gap-3">
          <DateNav date={date} onChange={setDate} />
          <SportTabs sport={sport} onChange={setSport} />
          {sport === "football" && (
            <ModeTabs mode={mode} onChange={setMode} bankerCount={bankers.length} />
          )}
          {predictions.length > 0 && (
            <ConfidenceFilter selected={bands} onChange={setBands} counts={bandCounts} />
          )}
        </div>
        <div className="flex items-center gap-2">
          {predictions.length > 0 && (
            <button
              onClick={() => results.mutate({ date, sport })}
              disabled={results.isPending}
              className="inline-flex items-center gap-2 rounded-lg border border-line bg-surface px-4 py-2 text-sm font-semibold text-ink2 transition-colors hover:bg-raised hover:text-ink disabled:opacity-50"
            >
              {results.isPending && (
                <span
                  aria-hidden
                  className="h-3.5 w-3.5 animate-spin rounded-full border-2 border-ink2/40 border-t-ink2"
                />
              )}
              {results.isPending ? "Fetching scores…" : "Update results"}
            </button>
          )}
          <button
            onClick={doRefresh}
            disabled={refresh.isPending}
            className="inline-flex items-center gap-2 rounded-lg bg-home px-4 py-2 text-sm font-semibold text-white transition-opacity hover:opacity-90 disabled:opacity-50"
          >
            {refresh.isPending && (
              <span
                aria-hidden
                className="h-3.5 w-3.5 animate-spin rounded-full border-2 border-white/40 border-t-white"
              />
            )}
            {refresh.isPending ? "Refreshing…" : "Refresh predictions"}
          </button>
        </div>
      </div>

      {data?.accuracy && <AccuracyBar accuracy={data.accuracy} />}

      {(data?.errors?.length ?? 0) > 0 && (
        <div className="mb-4 rounded-lg border border-warn/40 bg-surface px-4 py-3 text-xs text-warn">
          <span aria-hidden className="mr-1.5">⚠</span>
          {data!.errors!.map((e, i) => (
            <div key={i} className="inline">{e} </div>
          ))}
        </div>
      )}

      {refresh.isError && (
        <p className="mb-4 rounded-lg border border-serious/40 bg-surface px-4 py-3 text-sm text-serious">
          Refresh failed: {(refresh.error as Error).message}
        </p>
      )}
      {results.isError && (
        <p className="mb-4 rounded-lg border border-serious/40 bg-surface px-4 py-3 text-sm text-serious">
          Fetching results failed: {(results.error as Error).message}
        </p>
      )}

      {isLoading ? (
        <div className="grid gap-4 sm:grid-cols-2 lg:grid-cols-3">
          {Array.from({ length: 6 }).map((_, i) => (
            <SkeletonCard key={i} />
          ))}
        </div>
      ) : isError ? (
        <div className="rounded-2xl border border-line bg-surface p-10 text-center">
          <p className="text-sm text-serious">
            Could not reach the prediction API — is the backend running on port
            8000?
          </p>
          <p className="mt-2 text-xs text-muted">{(error as Error).message}</p>
          <button
            onClick={() => refetch()}
            className="mt-4 rounded-lg border border-line bg-raised px-4 py-2 text-sm text-ink hover:bg-line"
          >
            Retry
          </button>
        </div>
      ) : predictions.length === 0 ? (
        <div className="rounded-2xl border border-line bg-surface p-10 text-center">
          <p className="text-lg font-semibold">No predictions for {date} yet</p>
          <p className="mt-1 text-sm text-ink2">
            Pull the latest fixtures, form, injuries and news, then run the
            model for this date.
          </p>
          <button
            onClick={doRefresh}
            disabled={refresh.isPending}
            className="mt-5 rounded-lg bg-home px-5 py-2.5 text-sm font-semibold text-white hover:opacity-90 disabled:opacity-50"
          >
            {refresh.isPending ? "Generating…" : "Generate predictions"}
          </button>
        </div>
      ) : bankerMode && bankers.length === 0 ? (
        <div className="rounded-2xl border border-line bg-surface p-10 text-center">
          <p className="text-lg font-semibold">No bankers on {date}</p>
          <p className="mx-auto mt-1 max-w-md text-sm text-ink2">
            No pick cleared the banker bar. Bankers need bookmaker odds and a
            fitted model, and they are rare by design: about one game in five
            qualifies. Predictions made before banker mode existed have none;
            refresh the date to generate them.
          </p>
        </div>
      ) : shown.length === 0 ? (
        <div className="rounded-2xl border border-line bg-surface p-10 text-center">
          <p className="text-lg font-semibold">
            No {bands.join(" or ")} confidence {bankerMode ? "bankers" : "picks"} on {date}
          </p>
          <button
            onClick={() => setBands([])}
            className="mt-4 rounded-lg border border-line bg-raised px-4 py-2 text-sm text-ink hover:bg-line"
          >
            Show all bands
          </button>
        </div>
      ) : (
        <>
          {bankerMode && <BankerIntro bankers={bankers} />}
          <div className="grid items-start gap-4 sm:grid-cols-2 lg:grid-cols-3">
            {shown.map((p) => (
              <PredictionCard key={`${p.sport}-${p.fixture_id}`} prediction={p} />
            ))}
          </div>
        </>
      )}

      <footer className="mt-10 border-t border-line pt-4 text-center text-xs text-muted">
        Predictions are statistical estimates, not guarantees. If you bet,
        bet responsibly.
      </footer>
    </main>
  );
}
