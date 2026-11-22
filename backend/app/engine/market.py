"""Bookmaker odds: removing the margin, blending with the model, and turning
blended probabilities back into goal expectancies.

Pre-match odds aggregate every public signal plus real money, so they are the
strongest single predictor available for free. The engine treats them as a
prior blended with its own fitted model, with the weight tuned on
walk-forward history (scripts/backtest.py).
"""

import math

from . import poisson


def _implied(odds: dict[str, float]) -> dict[str, float] | None:
    if not odds or any(not o or o <= 1.0 for o in odds.values()):
        return None
    return {k: 1.0 / o for k, o in odds.items()}


def _bisect(f, lo: float, hi: float, iters: int = 60) -> float:
    flo = f(lo)
    for _ in range(iters):
        mid = (lo + hi) / 2.0
        fm = f(mid)
        if (fm > 0) == (flo > 0):
            lo, flo = mid, fm
        else:
            hi = mid
    return (lo + hi) / 2.0


def devig(odds: dict[str, float], method: str = "power") -> dict[str, float] | None:
    """Decimal odds -> probabilities summing to 1.

    proportional: scale implied probabilities down evenly.
    power:        p_i = q_i ** k, solving sum p = 1. Takes more margin off
                  long shots, matching the favourite-longshot bias.
    shin:         Shin's insider-trading model; similar intent to power.
    """
    q = _implied(odds)
    if q is None:
        return None
    total = sum(q.values())
    if method == "proportional" or abs(total - 1.0) < 1e-9:
        return {k: v / total for k, v in q.items()}
    if method == "shin" and total > 1.0:

        def shin_probs(z: float) -> dict[str, float]:
            return {
                k: (math.sqrt(z * z + 4 * (1 - z) * v * v / total) - z) / (2 * (1 - z))
                for k, v in q.items()
            }

        z = _bisect(lambda z: sum(shin_probs(z).values()) - 1.0, 0.0, 0.5)
        p = shin_probs(z)
        s = sum(p.values())
        if s > 0:
            return {k: v / s for k, v in p.items()}
    # power (also the fallback for an under-round book)
    k = _bisect(lambda k: sum(v**k for v in q.values()) - 1.0, 0.2, 5.0)
    p = {key: v**k for key, v in q.items()}
    s = sum(p.values())
    return {key: v / s for key, v in p.items()}


def blend(
    model: dict[str, float], market: dict[str, float], weight: float, method: str = "logit"
) -> dict[str, float]:
    """Pool model and market probabilities over the same outcomes.

    logit is a log-linear pool (p ∝ model^(1-w) · market^w): it combines the
    two as independent evidence and stays calibrated near the extremes.
    """
    w = max(0.0, min(1.0, weight))
    if method == "linear":
        pooled = {k: (1.0 - w) * model[k] + w * market[k] for k in model}
    else:
        pooled = {
            k: math.exp(
                (1.0 - w) * math.log(max(model[k], 1e-6)) + w * math.log(max(market[k], 1e-6))
            )
            for k in model
        }
    total = sum(pooled.values()) or 1.0
    return {k: v / total for k, v in pooled.items()}


def implied_lambdas(
    p_home: float,
    p_away: float,
    p_over: float,
    rho: float = poisson.RHO,
    start: tuple[float, float] = (1.4, 1.1),
) -> tuple[float, float]:
    """Goal expectancies whose Dixon-Coles matrix best reproduces the given
    home, away and over-2.5 probabilities (Gauss-Newton on log λ).

    Lets BTTS and the scoreline be read off a matrix that agrees with the
    blended 1X2 and totals, instead of with the model alone.
    """
    targets = (p_home, p_away, p_over)
    x = [math.log(max(start[0], 0.1)), math.log(max(start[1], 0.1))]

    def residuals(lh: float, la: float) -> list[float]:
        h, _d, a, over, _b = poisson.market_probs(math.exp(lh), math.exp(la), rho)
        return [h - targets[0], a - targets[1], over - targets[2]]

    eps = 1e-4
    for _ in range(12):
        r = residuals(*x)
        if max(abs(v) for v in r) < 1e-4:
            break
        r_h = residuals(x[0] + eps, x[1])
        r_a = residuals(x[0], x[1] + eps)
        j = [[(r_h[i] - r[i]) / eps, (r_a[i] - r[i]) / eps] for i in range(3)]
        # Normal equations, 2x2.
        a11 = sum(row[0] * row[0] for row in j)
        a12 = sum(row[0] * row[1] for row in j)
        a22 = sum(row[1] * row[1] for row in j)
        b1 = -sum(j[i][0] * r[i] for i in range(3))
        b2 = -sum(j[i][1] * r[i] for i in range(3))
        det = a11 * a22 - a12 * a12
        if abs(det) < 1e-12:
            break
        dx0 = (a22 * b1 - a12 * b2) / det
        dx1 = (a11 * b2 - a12 * b1) / det
        step = max(abs(dx0), abs(dx1))
        if step > 0.5:  # damp large steps
            dx0, dx1 = dx0 * 0.5 / step, dx1 * 0.5 / step
        x = [
            min(max(x[0] + dx0, math.log(0.1)), math.log(5.0)),
            min(max(x[1] + dx1, math.log(0.1)), math.log(5.0)),
        ]
    return math.exp(x[0]), math.exp(x[1])
