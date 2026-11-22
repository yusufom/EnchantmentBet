"""Dixon-Coles adjusted Poisson model for football.

Builds a full scoreline probability matrix from expected goals, applies the
Dixon-Coles low-score correlation correction, and derives 1X2, over/under
and both-teams-to-score probabilities from it.
"""

import math

MAX_GOALS = 10
RHO = -0.10  # Dixon-Coles low-score correlation
LEAGUE_AVG_HOME_GOALS = 1.50
LEAGUE_AVG_AWAY_GOALS = 1.20
LEAGUE_AVG_GOALS = (LEAGUE_AVG_HOME_GOALS + LEAGUE_AVG_AWAY_GOALS) / 2


def _poisson_pmf(k: int, lam: float) -> float:
    return math.exp(-lam) * lam**k / math.factorial(k)


def _pmf_vector(lam: float, n: int = MAX_GOALS) -> list[float]:
    """P(0..n) for a Poisson(lam), built recursively (no factorials)."""
    out = [math.exp(-lam)]
    for k in range(1, n + 1):
        out.append(out[-1] * lam / k)
    return out


def _tau(i: int, j: int, lam_h: float, lam_a: float, rho: float = RHO) -> float:
    if i == 0 and j == 0:
        return 1.0 - lam_h * lam_a * rho
    if i == 0 and j == 1:
        return 1.0 + lam_h * rho
    if i == 1 and j == 0:
        return 1.0 + lam_a * rho
    if i == 1 and j == 1:
        return 1.0 - rho
    return 1.0


def expected_goals(
    home_scored_pg: float,
    home_conceded_pg: float,
    away_scored_pg: float,
    away_conceded_pg: float,
    home_strength_mult: float = 1.0,
    away_strength_mult: float = 1.0,
) -> tuple[float, float]:
    """Expected goals for each side from attack/defence rates.

    Attack and defence are expressed relative to the league average, then
    recombined with the home/away scoring baselines (multiplicative model).
    """
    home_attack = max(home_scored_pg, 0.1) / LEAGUE_AVG_GOALS
    home_defence = max(home_conceded_pg, 0.1) / LEAGUE_AVG_GOALS
    away_attack = max(away_scored_pg, 0.1) / LEAGUE_AVG_GOALS
    away_defence = max(away_conceded_pg, 0.1) / LEAGUE_AVG_GOALS

    lam_home = LEAGUE_AVG_HOME_GOALS * home_attack * away_defence * home_strength_mult
    lam_away = LEAGUE_AVG_AWAY_GOALS * away_attack * home_defence * away_strength_mult
    return max(0.15, min(lam_home, 5.0)), max(0.15, min(lam_away, 5.0))


def score_matrix(lam_home: float, lam_away: float, rho: float = RHO) -> list[list[float]]:
    """Dixon-Coles scoreline probabilities, home goals by row.

    rho is fitted per league pyramid when match history is available
    (engine.ratings); RHO is the fallback for contexts without one.
    """
    ph = _pmf_vector(lam_home)
    pa = _pmf_vector(lam_away)
    matrix = [[ph[i] * pa[j] for j in range(MAX_GOALS + 1)] for i in range(MAX_GOALS + 1)]
    for i in (0, 1):
        for j in (0, 1):
            matrix[i][j] *= max(_tau(i, j, lam_home, lam_away, rho), 0.0)
    total = sum(sum(row) for row in matrix)
    return [[p / total for p in row] for row in matrix]


def market_probs(lam_home: float, lam_away: float, rho: float = RHO) -> tuple[float, float, float, float, float]:
    """(home, draw, away, over 2.5, btts) without building the dict that
    derive_markets returns — the backtest calls this hundreds of thousands
    of times."""
    m = score_matrix(lam_home, lam_away, rho)
    home = draw = away = under = btts = 0.0
    for i, row in enumerate(m):
        for j, p in enumerate(row):
            if i > j:
                home += p
            elif i == j:
                draw += p
            else:
                away += p
            if i + j <= 2:
                under += p
            if i and j:
                btts += p
    return home, draw, away, 1.0 - under, btts


def derive_markets(matrix: list[list[float]]) -> dict:
    home = draw = away = over25 = btts = 0.0
    # Most likely scoreline overall AND conditional on each outcome — the
    # overall argmax is nearly always 1-1 or 1-0 in tight games, so callers
    # display the best score consistent with the predicted outcome instead.
    best: dict[str, tuple[tuple[int, int], float]] = {
        "any": ((0, 0), -1.0),
        "home": ((1, 0), -1.0),
        "draw": ((1, 1), -1.0),
        "away": ((0, 1), -1.0),
    }
    for i, row in enumerate(matrix):
        for j, p in enumerate(row):
            outcome = "home" if i > j else "draw" if i == j else "away"
            if outcome == "home":
                home += p
            elif outcome == "draw":
                draw += p
            else:
                away += p
            if i + j >= 3:
                over25 += p
            if i >= 1 and j >= 1:
                btts += p
            for key in ("any", outcome):
                if p > best[key][1]:
                    best[key] = ((i, j), p)
    return {
        "home": home,
        "draw": draw,
        "away": away,
        "over_2.5": over25,
        "under_2.5": 1.0 - over25,
        "btts_yes": btts,
        "btts_no": 1.0 - btts,
        "most_likely_score": best["any"][0],
        "score_by_outcome": {k: v[0] for k, v in best.items() if k != "any"},
    }
