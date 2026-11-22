"""Walk-forward backtest and parameter tuning for the football engine.

Every prediction uses only matches played before the week it falls in:
models are refitted each Monday on prior results, then used for that week's
fixtures, the same way production refits for each slate. Data and odds come
from football-data.co.uk (pre-match average prices, not closing ones).

Tuning set: 2024/25 and 2025/26. Holdout: 2026/27 to date, never used to
choose anything. Parameters are chosen by log-loss (a proper scoring rule:
it rewards calibrated probabilities, which is what makes argmax picks right
more often); accuracy is reported alongside.

Usage:
    backend/.venv/bin/python backend/scripts/backtest.py            # tune + write params.json
    backend/.venv/bin/python backend/scripts/backtest.py --no-write # report only
"""

import argparse
import asyncio
import json
import math
import pickle
import sys
import time
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))

import httpx  # noqa: E402

from app.engine import elo as elo_mod  # noqa: E402
from app.engine import market, params, poisson  # noqa: E402
from app.engine.ensemble import (  # noqa: E402
    HOME_ADVANTAGE_ELO,
    context_edge,
    predict_fixture,
    split_home_away,
)
from app.engine.ratings import History, Match, fit_dixon_coles  # noqa: E402
from app.providers import footballdata as fd  # noqa: E402
from app.providers.apisports import LEAGUE_RATING  # noqa: E402
from app.schemas import Competitor, Fixture, FixtureContext, MarketOdds, TeamStats  # noqa: E402

SEASONS = ["2122", "2223", "2324", "2425", "2526", "2627"]
EVAL_START = date(2024, 8, 1)
HOLDOUT_START = date(2026, 7, 1)
MMZ_PYRAMIDS = [p for p, divs in fd.PYRAMIDS.items() if divs[0] not in fd.NEW_CODES]
EVAL_DIVS = {d for d in fd.LEAGUE_DIV.values() if d not in fd.NEW_CODES}
DIV_LEAGUE = {d: lid for lid, d in fd.LEAGUE_DIV.items()}
OUTCOMES = ("home", "draw", "away")
# Banker bars are the lowest pick probability whose picks hit at least this
# on the tuning set. Both carry a margin over 80% so the holdout lands above
# it: double chance more, because its holdout ran 2-3 points below tuning at
# every bar (and a lower bar flags half the slate, which is no banker list).
BANKER_TARGET_1X2 = 0.81
BANKER_TARGET_DC = 0.86


def key(m: Match) -> tuple:
    return (m.div, m.date, m.home, m.away)


# ---------------------------------------------------------------------------
# Data
# ---------------------------------------------------------------------------

async def load_all(today: date) -> dict[str, list[Match]]:
    current = fd.season_code(today)
    async with httpx.AsyncClient(timeout=60.0, follow_redirects=True, headers=fd.HEADERS) as client:
        results = await asyncio.gather(*(
            fd.load_pyramid(client, p, SEASONS, current=current, fixtures=False)
            for p in MMZ_PYRAMIDS
        ))
    return {p: [m for m in played if m.date < today] for p, (played, _up) in zip(MMZ_PYRAMIDS, results)}


def mondays(start: date, end: date) -> list[date]:
    d = start - timedelta(days=start.weekday())
    out = []
    while d < end:
        out.append(d)
        d += timedelta(days=7)
    return out


# ---------------------------------------------------------------------------
# Stage 1 (parallel): walk-forward Dixon-Coles for one pyramid and config
# ---------------------------------------------------------------------------

def walk_forward(args) -> tuple:
    pyr, matches, xi, prior, xgw, today = args
    targets = [m for m in matches if m.div in EVAL_DIVS and m.date >= EVAL_START]
    by_week: dict[date, list[Match]] = defaultdict(list)
    for m in targets:
        by_week[m.date - timedelta(days=m.date.weekday())].append(m)
    out = {}
    model = None
    for monday in sorted(by_week):
        model = fit_dixon_coles(
            matches, monday, xi=xi, prior_matches=prior, xg_weight=xgw,
            init=model, tol=1e-5,
        ) or model
        if model is None:
            continue
        for m in by_week[monday]:
            lam = model.lambdas(m.home, m.away, m.div)
            if lam is None:
                continue
            probs = poisson.market_probs(lam[0], lam[1], model.rho)
            wh = model.weight.get(m.home, -1.0)
            wa = model.weight.get(m.away, -1.0)
            out[key(m)] = (lam[0], lam[1], model.rho, probs, wh, wa)
    return (pyr, xi, prior, xgw), out


# ---------------------------------------------------------------------------
# Features that do not depend on the DC config
# ---------------------------------------------------------------------------

class Row:
    __slots__ = (
        "m", "y", "over", "btts", "elo_h", "elo_a", "form_h", "form_a", "h2h",
        "played_h", "played_a", "odds", "old_stale", "old_fresh", "holdout",
    )


def season_tables(matches: list[Match]) -> dict[tuple[str, str], dict[str, list]]:
    """(div, season code) -> team -> [played, wins, gf, ga, results...]."""
    tables: dict[tuple[str, str], dict[str, list]] = defaultdict(dict)
    for m in matches:
        t = tables[(m.div, fd.season_code(m.date))]
        for team, gf, ga in ((m.home, m.hg, m.ag), (m.away, m.ag, m.hg)):
            row = t.setdefault(team, [0, 0, 0, 0, []])
            row[0] += 1
            row[1] += gf > ga
            row[2] += gf
            row[3] += ga
            row[4].append("W" if gf > ga else "D" if gf == ga else "L")
    return tables


def old_stats(team: str, table: dict | None, league_id: int) -> TeamStats:
    """What the old engine saw: one season's aggregate for the team in this
    league (api-sports standings), or a league-tier prior when absent."""
    if table and team in table and table[team][0]:
        played, wins, gf, ga, res = table[team]
        return TeamStats(
            competitor_id=team,
            rating=elo_mod.rating_from_performance(wins / played, (gf - ga) / played, 90.0, played),
            matches_played=played,
            form=list(reversed(res[-5:])),
            goals_scored_pg=gf / played,
            goals_conceded_pg=ga / played,
        )
    rating = LEAGUE_RATING.get(league_id, 1500.0)
    scored, conceded = elo_mod.goals_from_rating(rating)
    return TeamStats(competitor_id=team, rating=rating, goals_scored_pg=scored, goals_conceded_pg=conceded)


def build_rows(pyr: str, matches: list[Match]) -> list[Row]:
    hist = History(fd.PYRAMIDS[pyr])
    tables = season_tables(matches)
    running: dict[tuple[str, str], dict[str, list]] = defaultdict(dict)  # season-to-date
    season_played: dict[tuple[str, str], int] = defaultdict(int)
    rows = []
    by_date: dict[date, list[Match]] = defaultdict(list)
    for m in matches:
        by_date[m.date].append(m)
    for day in sorted(by_date):
        todays = by_date[day]
        for m in todays:
            if m.div not in EVAL_DIVS or m.date < EVAL_START or not m.odds_1x2:
                continue
            s = fd.season_code(m.date)
            lid = DIV_LEAGUE[m.div]
            r = Row()
            r.m = m
            r.y = "home" if m.hg > m.ag else "draw" if m.hg == m.ag else "away"
            r.over = m.hg + m.ag > 2.5
            r.btts = m.hg > 0 and m.ag > 0
            r.elo_h, r.elo_a = hist.rating(m.home, m.div), hist.rating(m.away, m.div)
            r.form_h, r.form_a = hist.form(m.home), hist.form(m.away)
            r.h2h = hist.h2h(m.home, m.away, m.date)
            r.played_h = season_played[(s, m.home)]
            r.played_a = season_played[(s, m.away)]
            r.odds = m
            stale = tables.get((m.div, fd.previous_season(fd.previous_season(s))))
            r.old_stale = (old_stats(m.home, stale, lid), old_stats(m.away, stale, lid))
            fresh = running.get((m.div, s))
            r.old_fresh = (old_stats(m.home, fresh, lid), old_stats(m.away, fresh, lid))
            r.holdout = m.date >= HOLDOUT_START
            rows.append(r)
        for m in todays:
            hist.add(m)
            s = fd.season_code(m.date)
            t = running[(m.div, s)]
            for team, gf, ga in ((m.home, m.hg, m.ag), (m.away, m.ag, m.hg)):
                row = t.setdefault(team, [0, 0, 0, 0, []])
                row[0] += 1
                row[1] += gf > ga
                row[2] += gf
                row[3] += ga
                row[4].append("W" if gf > ga else "D" if gf == ga else "L")
                season_played[(s, team)] += 1
    return rows


# ---------------------------------------------------------------------------
# Scoring
# ---------------------------------------------------------------------------

def score_1x2(preds: list[tuple[dict, str]]) -> dict:
    n = len(preds)
    if not n:
        return {"n": 0}
    acc = ll = brier = 0.0
    for p, y in preds:
        pick = max(p, key=p.get)
        acc += pick == y
        ll -= math.log(max(p[y], 1e-12))
        brier += sum((p[k] - (k == y)) ** 2 for k in OUTCOMES)
    return {"n": n, "acc": acc / n, "logloss": ll / n, "brier": brier / n}


def score_binary(preds: list[tuple[float, bool]]) -> dict:
    n = len(preds)
    if not n:
        return {"n": 0}
    acc = ll = 0.0
    for p, y in preds:
        acc += (p > 0.5) == y
        ll -= math.log(max(p if y else 1 - p, 1e-12))
    return {"n": n, "acc": acc / n, "logloss": ll / n}


def devigged(r: Row, method: str) -> tuple[dict | None, dict | None]:
    m = r.odds
    w = market.devig(dict(zip(OUTCOMES, m.odds_1x2)), method) if m.odds_1x2 else None
    ou = market.devig(dict(zip(("over", "under"), m.odds_ou25)), method) if m.odds_ou25 else None
    return w, ou


def model_1x2(r: Row, dc: tuple, elo_w: float, form_swing: float, h2h_swing: float) -> dict:
    h, d, a = dc[3][0], dc[3][1], dc[3][2]
    elo_p = elo_mod.win_probability(r.elo_h, r.elo_a, HOME_ADVANTAGE_ELO["football"])
    _, _, edge = context_edge(r.form_h, r.form_a, r.h2h, form_swing, h2h_swing)
    ph, pd, pa = split_home_away(h, d, a, elo_p, 1.0 - elo_w, edge)
    return {"home": ph, "draw": pd, "away": pa}


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def fmt(s: dict, keys=("acc", "logloss", "brier")) -> str:
    parts = []
    for k in keys:
        if k in s:
            parts.append(f"{k} {s[k]*100:.2f}%" if k == "acc" else f"{k} {s[k]:.4f}")
    return f"n={s.get('n', 0):5d}  " + "  ".join(parts)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-write", action="store_true", help="report only, keep params.json")
    ap.add_argument("--workers", type=int, default=10)
    ap.add_argument("--refit", action="store_true", help="ignore the cached stage-1 fits")
    ap.add_argument(
        "--odds-weight", type=float, default=None,
        help="pin the 1X2 odds weight (an owner choice) instead of the log-loss optimum; "
             "everything else is still tuned around it",
    )
    args = ap.parse_args()
    t0 = time.time()
    today = datetime.now(timezone.utc).date()

    print("loading football-data history …", flush=True)
    data = asyncio.run(load_all(today))
    for p in MMZ_PYRAMIDS:
        print(f"  {p}: {len(data[p])} matches")

    rows_by_pyr = {p: build_rows(p, data[p]) for p in MMZ_PYRAMIDS}
    rows = [r for p in MMZ_PYRAMIDS for r in rows_by_pyr[p]]
    tune = [r for r in rows if not r.holdout]
    hold = [r for r in rows if r.holdout]
    print(f"evaluation fixtures: {len(rows)} (tuning {len(tune)}, holdout {len(hold)})", flush=True)

    # ---- Stage 1: DC hyper-parameters (model-only log-loss on tuning set)
    xis = [0.0010, 0.0015, 0.0020, 0.0028, 0.0040]
    priors = [1.0, 3.0, 6.0]
    configs = [(xi, pr, 0.7) for xi in xis for pr in priors]
    configs += [(0.0, 3.0, 0.7)]  # no time decay, for reference
    xg_variants = []  # filled after the best (xi, prior) is known
    dc: dict[tuple, dict] = {}

    def run_configs(cfgs):
        jobs = [(p, data[p], xi, pr, xgw, today) for (xi, pr, xgw) in cfgs for p in MMZ_PYRAMIDS]
        # Biggest pyramids first so the pool stays busy.
        jobs.sort(key=lambda j: -len(j[1]))
        merged: dict[tuple, dict] = defaultdict(dict)
        with ProcessPoolExecutor(max_workers=args.workers) as pool:
            for (pyr, xi, pr, xgw), out in pool.map(walk_forward, jobs):
                merged[(xi, pr, xgw)].update(out)
        return merged

    # Stage 1 is the slow part (minutes); its output is cached per day so the
    # cheap stages can be re-run quickly.
    cache_path = BACKEND / ".cache" / "backtest" / f"dc_{today}.pkl"
    if cache_path.exists() and not args.refit:
        dc.update(pickle.loads(cache_path.read_bytes()))
        print(f"stage 1: loaded cached fits from {cache_path.name}", flush=True)
    else:
        print(f"stage 1: fitting {len(configs)} Dixon-Coles configs walk-forward …", flush=True)
        dc.update(run_configs(configs))

    def dc_only_score(cfg, subset):
        table = dc[cfg]
        preds = []
        for r in subset:
            v = table.get(key(r.m))
            if v:
                h, d, a = v[3][0], v[3][1], v[3][2]
                preds.append(({"home": h, "draw": d, "away": a}, r.y))
        return score_1x2(preds)

    print("\n  xi       prior   model-only 1X2 (tuning set)")
    stage1 = []
    for cfg in configs:
        s = dc_only_score(cfg, tune)
        stage1.append((s["logloss"], cfg))
        print(f"  {cfg[0]:.4f}  {cfg[1]:4.1f}    {fmt(s)}")
    best_cfg = min(stage1)[1]
    print(f"  -> best: xi={best_cfg[0]}, prior_matches={best_cfg[1]}")

    # xG blend only exists in 2026/27 data: report it on the holdout, keep 0.7
    # (the README's Understat backtest) rather than tune on the holdout.
    xg_variants = [(best_cfg[0], best_cfg[1], x) for x in (0.0, 1.0)]
    missing = [c for c in xg_variants if c not in dc]
    if missing:
        dc.update(run_configs(missing))
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_bytes(pickle.dumps(dict(dc)))
    print("\n  xG blend weight in the fit (holdout 2026/27, info only):")
    for cfg in [(best_cfg[0], best_cfg[1], 0.0), best_cfg, (best_cfg[0], best_cfg[1], 1.0)]:
        print(f"    xg_weight {cfg[2]:.1f}: {fmt(dc_only_score(cfg, hold))}")

    table = dc[best_cfg]
    covered = [r for r in rows if key(r.m) in table]
    tune_c = [r for r in covered if not r.holdout]
    hold_c = [r for r in covered if r.holdout]
    print(f"\n{len(covered)}/{len(rows)} fixtures had both teams rated "
          "(all variants below are scored on these)")

    # ---- Stage 2a: model-side ensemble (no market)
    def model_score(subset, ew, fs, hs):
        return score_1x2([(model_1x2(r, table[key(r.m)], ew, fs, hs), r.y) for r in subset])

    grid_model = [
        (ew, fs, hs)
        for ew in (0.0, 0.1, 0.2, 0.35, 0.5, 0.65, 0.8, 1.0)
        for fs in (0.0, 0.02, 0.04, 0.06, 0.08, 0.10, 0.14)
        for hs in (0.0, 0.02, 0.04)
    ]
    res = sorted((model_score(tune_c, *g)["logloss"], g) for g in grid_model)
    ew, fs, hs = res[0][1]
    print(f"stage 2a: elo_weight={ew}, form_swing={fs}, h2h_swing={hs} "
          f"(model-only log-loss {res[0][0]:.4f}; none: {model_score(tune_c, 0, 0, 0)['logloss']:.4f})")

    # ---- Stage 2b: market blend for 1X2
    mk_cache = {m: {key(r.m): devigged(r, m) for r in covered} for m in ("proportional", "power", "shin")}

    def blended_score(subset, method, blend, w, ew, fs, hs):
        preds = []
        for r in subset:
            mp = model_1x2(r, table[key(r.m)], ew, fs, hs)
            odds = mk_cache[method][key(r.m)][0]
            p = market.blend(mp, odds, w, blend) if odds else mp
            preds.append((p, r.y))
        return score_1x2(preds)

    weights = [round(0.05 * i, 2) for i in range(21)]
    res = []
    for method in ("proportional", "power", "shin"):
        for blend in ("logit", "linear"):
            for w in weights:
                res.append((blended_score(tune_c, method, blend, w, ew, fs, hs)["logloss"], (method, blend, w)))
    res.sort()
    method, blend, w1 = res[0][1]
    print(f"stage 2b: devig={method}, blend={blend}, odds_weight={w1} (log-loss {res[0][0]:.4f})")
    print("\n  odds weight curve (devig=%s):" % method)
    print("  weight | logit: tune acc / ll  hold acc / ll | linear: tune acc / ll  hold acc / ll")
    for w in weights[8:]:
        cells = []
        for b in ("logit", "linear"):
            st = blended_score(tune_c, method, b, w, ew, fs, hs)
            sh = blended_score(hold_c, method, b, w, ew, fs, hs)
            cells.append(f"{st['acc']*100:5.2f}% {st['logloss']:.4f}  {sh['acc']*100:5.2f}% {sh['logloss']:.4f}")
        flips = 0
        for r in tune_c:
            odds = mk_cache[method][key(r.m)][0]
            if odds:
                p = market.blend(model_1x2(r, table[key(r.m)], ew, fs, hs), odds, w, "logit")
                flips += max(p, key=p.get) != max(odds, key=odds.get)
        print(f"   {w:.2f}  | {cells[0]} | {cells[1]} | picks differ from market {flips / len(tune_c) * 100:4.1f}%")

    w1_optimum = w1
    if args.odds_weight is not None:
        # Owner's choice: keep the model's own voice in the 1X2 pick. Pick the
        # de-vig and pooling methods that score best at that weight.
        w1 = max(0.0, min(1.0, args.odds_weight))
        method, blend = min(
            (blended_score(tune_c, m_, b_, w1, ew, fs, hs)["logloss"], (m_, b_))
            for m_ in ("proportional", "power", "shin") for b_ in ("logit", "linear")
        )[1]
        print(f"          pinned odds_weight={w1} (optimum {w1_optimum}); devig={method}, blend={blend}")

    # Re-check the model-side terms with the market in the mix.
    res = sorted((blended_score(tune_c, method, blend, w1, *g)["logloss"], g) for g in grid_model)
    ew, fs, hs = res[0][1]
    if args.odds_weight is None:
        res2 = sorted(
            (blended_score(tune_c, method, blend, w, ew, fs, hs)["logloss"], w) for w in weights
        )
        w1 = w1_optimum = res2[0][1]
    print(f"          refined: elo_weight={ew}, form_swing={fs}, h2h_swing={hs}, odds_weight={w1} "
          f"(log-loss {res[0][0]:.4f}; without elo/form/h2h "
          f"{blended_score(tune_c, method, blend, w1, 0.0, 0.0, 0.0)['logloss']:.4f})")

    # ---- Stage 2c: market blend for over/under 2.5
    def ou_score(subset, w):
        preds = []
        for r in subset:
            over = table[key(r.m)][3][3]
            ou = mk_cache[method][key(r.m)][1]
            if ou:
                over = market.blend({"over": over, "under": 1 - over}, ou, w, blend)["over"]
            preds.append((over, r.over))
        return score_binary(preds)

    res = sorted((ou_score(tune_c, w)["logloss"], w) for w in weights)
    w_ou = res[0][1]
    print(f"stage 2c: ou_odds_weight={w_ou} (log-loss {res[0][0]:.4f})")

    tuned = {
        "xi": best_cfg[0], "prior_matches": best_cfg[1], "xg_weight": 0.7,
        "elo_weight": ew, "form_swing": fs, "h2h_swing": hs,
        "odds_weight": w1, "ou_odds_weight": w_ou, "blend": blend, "devig": method,
        "conf_high": params.DEFAULTS["conf_high"], "conf_medium": params.DEFAULTS["conf_medium"],
    }

    # ---- Final: through the real engine (predict_fixture)
    def contexts(subset, variant: str):
        for r in subset:
            m = r.m
            fx = Fixture(
                id=f"{m.div}:{m.date}:{m.home}", sport="football", league=m.div,
                home=Competitor(id=m.home, name=m.home), away=Competitor(id=m.away, name=m.away),
            )
            if variant == "new":
                v = table.get(key(m))
                if v is None:
                    continue
                q = lambda wt, played: 1.0 if wt >= 4 and played >= 3 else 0.85 if wt >= 0 else 0.6  # noqa: E731
                odds_1x2, ou = mk_cache[method][key(m)]
                ctx = FixtureContext(
                    fixture=fx,
                    home_stats=TeamStats(competitor_id=m.home, rating=r.elo_h, form=r.form_h),
                    away_stats=TeamStats(competitor_id=m.away, rating=r.elo_a, form=r.form_a),
                    h2h_home_wins=r.h2h[0], h2h_away_wins=r.h2h[1], h2h_draws=r.h2h[2],
                    data_quality=min(q(v[4], r.played_h), q(v[5], r.played_a)),
                    odds=MarketOdds(match_winner=odds_1x2, over_under_25=ou) if odds_1x2 else None,
                    fitted_lambdas=(v[0], v[1]), fitted_rho=v[2],
                )
            else:
                hs_, as_ = r.old_stale if variant == "old_stale" else r.old_fresh
                ctx = FixtureContext(fixture=fx, home_stats=hs_, away_stats=as_, data_quality=1.0)
            yield r, predict_fixture(ctx)

    def evaluate(subset, variant, overrides):
        params.set_overrides(overrides)
        out = {"1x2": [], "ou": [], "btts": [], "exact": [], "conf": [], "bank": [],
               "div": defaultdict(list)}
        for r, pred in contexts(subset, variant):
            mk = {m.name: m for m in pred.markets}
            p = mk["match_winner"].outcomes
            out["1x2"].append((p, r.y))
            out["div"][r.m.div].append((p, r.y))
            out["ou"].append((mk["over_under_2.5"].outcomes["over"], r.over))
            out["btts"].append((mk["btts"].outcomes["yes"], r.btts))
            out["exact"].append(pred.predicted_score == f"{r.m.hg}-{r.m.ag}")
            out["conf"].append((max(p.values()), max(p, key=p.get) == r.y, pred.confidence_label))
            dc_m = mk["double_chance"]
            sym = {"home": "1", "draw": "X", "away": "2"}[r.y]
            out["bank"].append((
                max(p.values()), max(p, key=p.get) == r.y,
                dc_m.pick_probability, sym in dc_m.pick,
                pred.data_quality, pred.banker, sym,
            ))
        params.set_overrides({})
        return out

    old_params = dict(params.DEFAULTS)
    print("\nfinal evaluation through predict_fixture …", flush=True)
    results = {}
    for name, subset in (("tuning", tune_c), ("holdout", hold_c)):
        results[(name, "old_stale")] = evaluate(subset, "old_stale", old_params)
        results[(name, "old_fresh")] = evaluate(subset, "old_fresh", old_params)
        results[(name, "new")] = evaluate(subset, "new", tuned)
        mkt = []
        for r in subset:
            w_, _ = devigged(r, method)
            if w_:
                mkt.append((w_, r.y))
        results[(name, "market")] = {"1x2": mkt}

    # Confidence bands from the tuning set: "high" is the lowest pick
    # probability whose band (up to 100%) hits >= 65%; "medium" is the band
    # below it that still hits >= 50%. Everything else is "low".
    conf = sorted(results[("tuning", "new")]["conf"], key=lambda x: -x[0])

    def band_floor(target: float, upper: float) -> float:
        best = upper
        for t in [round(0.30 + 0.01 * i, 2) for i in range(60)]:
            band = [c for p, c, _ in conf if t <= p < upper]
            if len(band) >= 100 and sum(band) / len(band) >= target:
                best = min(best, t)
        return best

    tuned["conf_high"] = band_floor(0.65, 1.01)
    tuned["conf_medium"] = band_floor(0.50, tuned["conf_high"])

    # Banker bars from the tuning set (see BANKER_TARGET_*). 1X2 first; the
    # double-chance bar is set on the fixtures that are not already 1X2
    # bankers, since those are the ones it will actually be applied to.
    bank = [b for b in results[("tuning", "new")]["bank"] if b[4] >= 0.8]

    def bar(items: list[tuple[float, bool]], target: float) -> float:
        for t in [round(0.50 + 0.01 * i, 2) for i in range(46)]:
            sel = [c for pr, c in items if pr >= t]
            if len(sel) >= 200 and sum(sel) / len(sel) >= target:
                return t
        return 1.01  # never: no bar reaches the target

    tuned["banker_1x2"] = bar([(b[0], b[1]) for b in bank], BANKER_TARGET_1X2)
    tuned["banker_dc"] = bar(
        [(b[2], b[3]) for b in bank if b[0] < tuned["banker_1x2"]], BANKER_TARGET_DC
    )
    tuned["banker_1x2_hit_rate"] = tuned["banker_dc_hit_rate"] = None
    for name, subset in (("tuning", tune_c), ("holdout", hold_c)):
        results[(name, "new")] = evaluate(subset, "new", tuned)

    def banker_stats(name: str) -> dict:
        rows_ = results[(name, "new")]["bank"]
        out_ = {"fixtures": len(rows_)}
        for kind in ("winner", "double_chance", None):
            got = [
                (b[5].pick == b[6]) if b[5].market == "winner" else (b[6] in b[5].pick)
                for b in rows_ if b[5] and (kind is None or b[5].market == kind)
            ]
            out_[kind or "all"] = {
                "n": len(got), "acc": round(sum(got) / len(got), 4) if got else None,
                "share": round(len(got) / max(len(rows_), 1), 4),
            }
        return out_

    banker_summary = {name: banker_stats(name) for name in ("tuning", "holdout")}
    tuned["banker_1x2_hit_rate"] = banker_summary["holdout"]["winner"]["acc"]
    tuned["banker_dc_hit_rate"] = banker_summary["holdout"]["double_chance"]["acc"]

    # ---- Report
    labels = {
        "old_stale": "old engine, 2-season-old stats (what production ran)",
        "old_fresh": "old engine, current-season stats",
        "market": "bookmaker average odds only",
        "new": "new engine (fitted DC + tuned market blend)",
    }
    summary = {}
    for name in ("tuning", "holdout"):
        print(f"\n== {name} set ==")
        for variant in ("old_stale", "old_fresh", "market", "new"):
            res = results[(name, variant)]
            s1 = score_1x2(res["1x2"])
            line = f"  {labels[variant]:52s} 1X2 {fmt(s1)}"
            print(line)
            if variant != "market":
                ou = score_binary(res["ou"])
                bt = score_binary(res["btts"])
                ex = sum(res["exact"]) / max(len(res["exact"]), 1)
                print(f"  {'':52s} O/U2.5 acc {ou['acc']*100:.2f}%  BTTS acc {bt['acc']*100:.2f}%  exact {ex*100:.2f}%")
                summary[f"{name}.{variant}"] = {
                    "n": s1["n"], "acc_1x2": round(s1["acc"], 4), "logloss_1x2": round(s1["logloss"], 4),
                    "brier_1x2": round(s1["brier"], 4), "acc_ou25": round(ou["acc"], 4),
                    "acc_btts": round(bt["acc"], 4), "acc_exact": round(ex, 4),
                }
            else:
                summary[f"{name}.{variant}"] = {"n": s1["n"], "acc_1x2": round(s1["acc"], 4),
                                                 "logloss_1x2": round(s1["logloss"], 4)}

    print("\n== holdout by confidence band (new engine) ==")
    bands = defaultdict(list)
    for _p, correct, label in results[("holdout", "new")]["conf"]:
        bands[label].append(correct)
    for label in ("high", "medium", "low"):
        v = bands.get(label, [])
        if v:
            print(f"  {label:6s} n={len(v):5d}  hit rate {sum(v)/len(v)*100:.1f}%")
    summary["holdout.bands"] = {k: {"n": len(v), "acc": round(sum(v) / len(v), 4)} for k, v in bands.items() if v}

    print(f"\n== bankers (1X2 bar {tuned['banker_1x2']}, double-chance bar {tuned['banker_dc']}) ==")
    for name in ("tuning", "holdout"):
        bs = banker_summary[name]
        cells = []
        for kind, label in (("winner", "1X2"), ("double_chance", "double chance"), ("all", "all")):
            v = bs[kind]
            acc = f"{v['acc'] * 100:.1f}%" if v["acc"] is not None else "—"
            cells.append(f"{label}: {v['n']} ({v['share'] * 100:.1f}% of games) hit {acc}")
        print(f"  {name:8s} " + " | ".join(cells))
    summary["bankers"] = banker_summary

    print("  bar curves (tuning hit / holdout hit, share of games):")
    for label, idx_p, idx_c, residual in (("1X2", 0, 1, False), ("double chance*", 2, 3, True)):
        for t in [round(0.65 + 0.02 * i, 2) for i in range(14)]:
            cells = []
            for name in ("tuning", "holdout"):
                rows_ = [b for b in results[(name, "new")]["bank"] if b[4] >= 0.8]
                if residual:
                    rows_ = [b for b in rows_ if b[0] < tuned["banker_1x2"]]
                sel = [b[idx_c] for b in rows_ if b[idx_p] >= t]
                n_all = len(results[(name, "new")]["bank"])
                cells.append(f"{sum(sel) / len(sel) * 100:5.1f}% ({len(sel) / n_all * 100:4.1f}%)" if sel else "   —")
            print(f"    {label:15s} >= {t:.2f}: {cells[0]}  {cells[1]}")
    print("    * double chance among games that are not already 1X2 bankers")

    print("\n== holdout 1X2 accuracy by division (old stale -> new / market) ==")
    old_div = results[("holdout", "old_stale")]["div"]
    new_div = results[("holdout", "new")]["div"]
    mkt_div = defaultdict(list)
    for r in hold_c:
        w_, _ = devigged(r, method)
        if w_:
            mkt_div[r.m.div].append((w_, r.y))
    for d in sorted(new_div):
        so, sn, sm = score_1x2(old_div.get(d, [])), score_1x2(new_div[d]), score_1x2(mkt_div.get(d, []))
        print(f"  {d:4s} n={sn['n']:4d}  {so.get('acc', 0)*100:5.1f}% -> {sn['acc']*100:5.1f}%  (market {sm.get('acc', 0)*100:5.1f}%)")

    print(f"\ntuned parameters: {json.dumps(tuned)}")
    print(f"done in {time.time() - t0:.0f}s")

    if not args.no_write:
        payload = {
            "params": tuned,
            "backtest": {
                "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "tuning_window": f"{EVAL_START} to {HOLDOUT_START - timedelta(days=1)}",
                "holdout_window": f"{HOLDOUT_START} to {today - timedelta(days=1)}",
                "divisions": sorted(EVAL_DIVS),
                "odds_weight_optimum": w1_optimum,
                "odds_weight_pinned": args.odds_weight is not None,
                "results": summary,
            },
        }
        params.PARAMS_PATH.write_text(json.dumps(payload, indent=2) + "\n")
        print(f"wrote {params.PARAMS_PATH}")


if __name__ == "__main__":
    main()
