"""Team strengths fitted from match history.

Everything here is fitted only on matches played strictly before the
prediction date, so the same code serves production and a leakage-free
walk-forward backtest (scripts/backtest.py).

* fit_dixon_coles: attack/defence per team, home and away scoring baselines
  and the Dixon-Coles low-score correlation rho, by weighted Poisson maximum
  likelihood with exponential time decay (Dixon & Coles, 1997). It is fitted
  per league *pyramid* (e.g. Premier League down to the National League in
  one model): promoted and relegated clubs played in both tiers, which puts
  every division on one scale, so a newly promoted side is rated against its
  new opponents rather than the ones it beat last season.
* History: a walk-forward goal-difference Elo, recent form and head-to-head,
  as independent signals for the ensemble and for the prediction card.
"""

import math
from collections import defaultdict, deque
from dataclasses import dataclass, field
from datetime import date

from .poisson import RHO, _tau


@dataclass(frozen=True, slots=True)
class Match:
    date: date
    div: str
    home: str
    away: str
    hg: int | None = None  # None for a fixture not yet played
    ag: int | None = None
    hxg: float | None = None
    axg: float | None = None
    odds_1x2: tuple[float, float, float] | None = None  # decimal, pre-match
    odds_ou25: tuple[float, float] | None = None  # (over, under)
    closing_odds: bool = False  # odds are closing prices, not pre-match


def _clamp(x: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, x))


@dataclass
class DCModel:
    as_of: date
    attack: dict[str, float]
    defence: dict[str, float]
    gamma_home: float
    gamma_away: float
    rho: float
    weight: dict[str, float]  # decayed match weight behind each team's rating
    division: dict[str, str]  # each team's most recent division
    div_prior: dict[str, tuple[float, float]] = field(default_factory=dict)
    n_matches: int = 0

    def strength(self, team: str, div: str | None = None) -> tuple[float, float] | None:
        if team in self.attack:
            return self.attack[team], self.defence[team]
        # A club new to the data (promoted from below the lowest tier we
        # load) starts at its division's average.
        if div and div in self.div_prior:
            return self.div_prior[div]
        return None

    def lambdas(
        self, home: str, away: str, div: str | None = None
    ) -> tuple[float, float] | None:
        h = self.strength(home, div)
        a = self.strength(away, div)
        if h is None or a is None:
            return None
        lam_h = self.gamma_home * h[0] * a[1]
        lam_a = self.gamma_away * a[0] * h[1]
        return _clamp(lam_h, 0.15, 5.0), _clamp(lam_a, 0.15, 5.0)


def fit_dixon_coles(
    matches: list[Match],
    as_of: date,
    xi: float = 0.0019,
    prior_matches: float = 3.0,
    xg_weight: float = 0.7,
    max_days: int = 1100,
    init: DCModel | None = None,
    iters: int = 80,
    tol: float = 1e-6,
) -> DCModel | None:
    """Fit on matches played strictly before as_of.

    xi: decay per day (weight = exp(-xi * days ago)).
    prior_matches: pseudo-matches pulling each team toward its division's
        mean, which keeps a side with a handful of games from extreme values.
    xg_weight: where a match has expected goals, the target is
        xg_weight * xG + (1 - xg_weight) * goals.
    init: a previous fit to warm-start from (much faster when refitting
        daily or weekly) and to take division priors from.
    """
    rows = [
        m for m in matches
        if m.hg is not None and m.ag is not None and m.date < as_of
        and (as_of - m.date).days <= max_days
    ]
    if len(rows) < 20:
        return None
    # Leakage guard: nothing on or after the prediction date may be used.
    assert max(m.date for m in rows) < as_of, "fit would use future matches"
    rows.sort(key=lambda m: m.date)

    teams = sorted({m.home for m in rows} | {m.away for m in rows})
    idx = {t: i for i, t in enumerate(teams)}
    n = len(teams)
    hi = [idx[m.home] for m in rows]
    ai = [idx[m.away] for m in rows]
    w = [math.exp(-xi * (as_of - m.date).days) for m in rows]
    xw = _clamp(xg_weight, 0.0, 1.0)
    th = [
        xw * m.hxg + (1 - xw) * m.hg if m.hxg is not None and m.axg is not None else float(m.hg)
        for m in rows
    ]
    ta = [
        xw * m.axg + (1 - xw) * m.ag if m.hxg is not None and m.axg is not None else float(m.ag)
        for m in rows
    ]
    division: dict[str, str] = {}
    for m in rows:  # chronological: the last write is the latest division
        division[m.home] = m.div
        division[m.away] = m.div

    tw = [0.0] * n
    for k in range(len(rows)):
        tw[hi[k]] += w[k]
        tw[ai[k]] += w[k]

    sw = sum(w)
    gh = sum(wk * x for wk, x in zip(w, th)) / sw
    ga = sum(wk * x for wk, x in zip(w, ta)) / sw
    att = [1.0] * n
    dfc = [1.0] * n
    if init is not None:
        att = [init.attack.get(t, 1.0) for t in teams]
        dfc = [init.defence.get(t, 1.0) for t in teams]
        gh, ga = init.gamma_home, init.gamma_away

    def priors(div_prior: dict[str, tuple[float, float]]) -> tuple[list[float], list[float]]:
        pa = [div_prior.get(division[t], (1.0, 1.0))[0] for t in teams]
        pd = [div_prior.get(division[t], (1.0, 1.0))[1] for t in teams]
        return pa, pd

    def run(pa: list[float], pd: list[float]) -> None:
        nonlocal gh, ga
        kp = max(prior_matches, 0.0)
        for _ in range(iters):
            # Attack: goals scored / exposure (each a Poisson MLE step).
            num = [0.0] * n
            den = [0.0] * n
            for k in range(len(rows)):
                h, a, wk = hi[k], ai[k], w[k]
                num[h] += wk * th[k]
                den[h] += wk * gh * dfc[a]
                num[a] += wk * ta[k]
                den[a] += wk * ga * dfc[h]
            delta = 0.0
            for t in range(n):
                e = den[t] / tw[t] if tw[t] > 0 else 1.0
                new = (num[t] + kp * e * pa[t]) / (den[t] + kp * e) if den[t] + kp * e > 0 else pa[t]
                new = max(new, 0.05)
                delta = max(delta, abs(math.log(new / att[t])))
                att[t] = new
            # Defence: goals conceded / exposure.
            num = [0.0] * n
            den = [0.0] * n
            for k in range(len(rows)):
                h, a, wk = hi[k], ai[k], w[k]
                num[h] += wk * ta[k]
                den[h] += wk * ga * att[a]
                num[a] += wk * th[k]
                den[a] += wk * gh * att[h]
            for t in range(n):
                e = den[t] / tw[t] if tw[t] > 0 else 1.0
                new = (num[t] + kp * e * pd[t]) / (den[t] + kp * e) if den[t] + kp * e > 0 else pd[t]
                new = max(new, 0.05)
                delta = max(delta, abs(math.log(new / dfc[t])))
                dfc[t] = new
            # Home and away baselines.
            eh = sum(w[k] * att[hi[k]] * dfc[ai[k]] for k in range(len(rows)))
            ea = sum(w[k] * att[ai[k]] * dfc[hi[k]] for k in range(len(rows)))
            gh = sum(wk * x for wk, x in zip(w, th)) / eh
            ga = sum(wk * x for wk, x in zip(w, ta)) / ea
            if delta < tol:
                break

    def division_means() -> dict[str, tuple[float, float]]:
        acc: dict[str, list[float]] = defaultdict(lambda: [0.0, 0.0, 0.0])
        for t, team in enumerate(teams):
            if tw[t] <= 0:
                continue
            row = acc[division[team]]
            row[0] += tw[t] * math.log(att[t])
            row[1] += tw[t] * math.log(dfc[t])
            row[2] += tw[t]
        return {
            div: (math.exp(s_a / s_w), math.exp(s_d / s_w))
            for div, (s_a, s_d, s_w) in acc.items() if s_w > 0
        }

    if init is not None and init.div_prior:
        run(*priors(init.div_prior))
    else:
        # Cold start: shrink to the pyramid mean, then refit shrinking each
        # team to its own division's mean.
        run([1.0] * n, [1.0] * n)
        run(*priors(division_means()))

    # Normalise so the weighted geometric mean of attack and defence is 1
    # (a=1 is an average team in the pyramid); baselines absorb the scale.
    c_a = math.exp(sum(tw[t] * math.log(att[t]) for t in range(n)) / sum(tw))
    c_d = math.exp(sum(tw[t] * math.log(dfc[t]) for t in range(n)) / sum(tw))
    att = [x / c_a for x in att]
    dfc = [x / c_d for x in dfc]
    gh *= c_a * c_d
    ga *= c_a * c_d

    model = DCModel(
        as_of=as_of,
        attack={t: att[i] for i, t in enumerate(teams)},
        defence={t: dfc[i] for i, t in enumerate(teams)},
        gamma_home=gh,
        gamma_away=ga,
        rho=RHO,
        weight={t: tw[i] for i, t in enumerate(teams)},
        division=division,
        n_matches=len(rows),
    )
    model.div_prior = division_means_of(model)
    model.rho = _fit_rho(model, rows, w)
    return model


def division_means_of(model: DCModel) -> dict[str, tuple[float, float]]:
    acc: dict[str, list[float]] = defaultdict(lambda: [0.0, 0.0, 0.0])
    for team, div in model.division.items():
        wt = model.weight.get(team, 0.0)
        if wt <= 0:
            continue
        row = acc[div]
        row[0] += wt * math.log(model.attack[team])
        row[1] += wt * math.log(model.defence[team])
        row[2] += wt
    return {
        div: (math.exp(s_a / s_w), math.exp(s_d / s_w))
        for div, (s_a, s_d, s_w) in acc.items() if s_w > 0
    }


def _fit_rho(model: DCModel, rows: list[Match], w: list[float]) -> float:
    """Grid-search rho: only 0-0, 1-0, 0-1 and 1-1 depend on it, and the
    Dixon-Coles correction keeps the matrix summing to 1, so the
    rho-dependent log-likelihood is just the sum of log tau terms."""
    low = []
    for m, wk in zip(rows, w):
        if m.hg <= 1 and m.ag <= 1:
            lam = model.lambdas(m.home, m.away)
            if lam:
                low.append((m.hg, m.ag, lam[0], lam[1], wk))
    if not low:
        return RHO
    best, best_ll = RHO, -math.inf
    for step in range(31):
        rho = -0.25 + step * 0.01
        ll = 0.0
        for i, j, lh, la, wk in low:
            ll += wk * math.log(max(_tau(i, j, lh, la, rho), 1e-9))
        if ll > best_ll:
            best, best_ll = rho, ll
    return best


# ---------------------------------------------------------------------------
# Walk-forward Elo, form and head-to-head
# ---------------------------------------------------------------------------

ELO_K = 20.0
ELO_HOME = 65.0
ELO_TIER_STEP = 110.0  # rating gap between adjacent divisions at entry


def _gd_multiplier(gd: int) -> float:
    """World Football Elo goal-difference weighting."""
    gd = abs(gd)
    if gd <= 1:
        return 1.0
    if gd == 2:
        return 1.5
    return (11.0 + gd) / 8.0


class History:
    """Steps through matches in date order, exposing each team's pre-match
    Elo, last results and head-to-head. Feed it with add(); read before
    adding the match being predicted."""

    def __init__(self, tiers: list[str] | None = None):
        # Divisions top to bottom; a club entering the data starts at its
        # division's tier rating, and promotion/relegation carries ratings
        # between tiers from then on.
        self.tier_base = {
            div: 1600.0 - ELO_TIER_STEP * i for i, div in enumerate(tiers or [])
        }
        self.elo: dict[str, float] = {}
        self.last_played: dict[str, date] = {}
        self.division: dict[str, str] = {}
        self.results: dict[str, deque] = defaultdict(lambda: deque(maxlen=6))
        self.meetings: dict[frozenset, deque] = defaultdict(lambda: deque(maxlen=6))

    def _base(self, div: str) -> float:
        return self.tier_base.get(div, 1500.0)

    def rating(self, team: str, div: str | None = None) -> float:
        if team in self.elo:
            return self.elo[team]
        return self._base(div) if div else 1500.0

    def form(self, team: str) -> list[str]:
        """Most recent first."""
        return list(reversed(self.results[team]))[:5]

    def h2h(self, home: str, away: str, as_of: date, years: int = 4) -> tuple[int, int, int]:
        hw = aw = dr = 0
        for when, winner in self.meetings[frozenset((home, away))]:
            if (as_of - when).days > years * 365:
                continue
            if winner is None:
                dr += 1
            elif winner == home:
                hw += 1
            else:
                aw += 1
        return hw, aw, dr

    def add(self, m: Match) -> None:
        if m.hg is None or m.ag is None:
            return
        for team in (m.home, m.away):
            if team not in self.elo:
                self.elo[team] = self._base(m.div)
            else:
                # Summer break: drift a fifth of the way back to the tier.
                prev = self.last_played.get(team)
                if prev and (m.date - prev).days > 60:
                    self.elo[team] += 0.2 * (self._base(m.div) - self.elo[team])
            self.last_played[team] = m.date
            self.division[team] = m.div
        rh, ra = self.elo[m.home], self.elo[m.away]
        expected = 1.0 / (1.0 + 10 ** (-(rh + ELO_HOME - ra) / 400.0))
        score = 1.0 if m.hg > m.ag else 0.5 if m.hg == m.ag else 0.0
        change = ELO_K * _gd_multiplier(m.hg - m.ag) * (score - expected)
        self.elo[m.home] = rh + change
        self.elo[m.away] = ra - change

        h_res = "W" if m.hg > m.ag else "D" if m.hg == m.ag else "L"
        a_res = {"W": "L", "D": "D", "L": "W"}[h_res]
        self.results[m.home].append(h_res)
        self.results[m.away].append(a_res)
        winner = m.home if m.hg > m.ag else m.away if m.ag > m.hg else None
        self.meetings[frozenset((m.home, m.away))].append((m.date, winner))


def build_history(matches: list[Match], as_of: date, tiers: list[str]) -> History:
    hist = History(tiers)
    for m in sorted(matches, key=lambda m: m.date):
        if m.date >= as_of:
            break
        hist.add(m)
    return hist


@dataclass
class SeasonLine:
    played: int
    scored_pg: float | None
    conceded_pg: float | None
    xg_for_pg: float | None
    xg_against_pg: float | None


def season_line(matches: list[Match], team: str, since: date, as_of: date) -> SeasonLine:
    """Per-game scoring for one team, season to date (all tiers we load)."""
    played = scored = conceded = 0
    xgf = xga = 0.0
    xg_n = 0
    for m in matches:
        if m.hg is None or not (since <= m.date < as_of):
            continue
        if m.home == team:
            gf, gaa, xf, xa = m.hg, m.ag, m.hxg, m.axg
        elif m.away == team:
            gf, gaa, xf, xa = m.ag, m.hg, m.axg, m.hxg
        else:
            continue
        played += 1
        scored += gf
        conceded += gaa
        if xf is not None and xa is not None:
            xgf += xf
            xga += xa
            xg_n += 1
    if not played:
        return SeasonLine(0, None, None, None, None)
    has_xg = xg_n >= max(3, played // 2)
    return SeasonLine(
        played=played,
        scored_pg=round(scored / played, 3),
        conceded_pg=round(conceded / played, 3),
        xg_for_pg=round(xgf / xg_n, 3) if has_xg else None,
        xg_against_pg=round(xga / xg_n, 3) if has_xg else None,
    )
