"""Ensemble layer: combines the sport model, Elo expectation, recent form,
head-to-head record, injuries and news into final market probabilities.
"""

from datetime import datetime, timezone

from ..schemas import Banker, Factor, FixtureContext, Market, MatchFact, Prediction, TeamStats
from . import basketball, elo, market, poisson, tennis
from .adjustments import build_factors, injury_multiplier, news_multiplier
from .params import get_param

# Weight of the statistical model vs the Elo expectation per sport. Football
# contexts with a fitted model use the tuned elo_weight instead.
MODEL_WEIGHT = {"football": 0.65, "basketball": 0.60, "tennis": 0.60}
HOME_ADVANTAGE_ELO = {"football": 65.0, "basketball": 80.0, "tennis": 0.0}
FORM_SWING = 0.04  # max probability shift from recent form (fallback path)
H2H_SWING = 0.02  # max probability shift from head-to-head record (fallback path)


def _clamp01(x: float, lo: float = 0.01, hi: float = 0.99) -> float:
    return max(lo, min(hi, x))


def context_edge(
    home_form: list[str], away_form: list[str],
    h2h: tuple[int, int, int], form_swing: float, h2h_swing: float,
) -> tuple[float, float, float]:
    """(home_form, away_form, home_edge) where home_edge shifts the home
    win-probability share by at most form_swing + h2h_swing."""
    hf = elo.form_score(home_form)
    af = elo.form_score(away_form)
    edge = (hf - af) / 2.0 * form_swing
    hw, aw, dr = h2h
    if hw + aw + dr >= 4:
        edge += (hw - aw) / (hw + aw + dr) * h2h_swing
    return hf, af, edge


def _context_edges(ctx: FixtureContext, fitted: bool) -> tuple[float, float, float]:
    form_swing = float(get_param("form_swing")) if fitted else FORM_SWING
    h2h_swing = float(get_param("h2h_swing")) if fitted else H2H_SWING
    return context_edge(
        ctx.home_stats.form, ctx.away_stats.form,
        (ctx.h2h_home_wins, ctx.h2h_away_wins, ctx.h2h_draws),
        form_swing, h2h_swing,
    )


def _confidence(top: float, second: float, data_quality: float) -> tuple[float, str]:
    margin = top - second
    conf = _clamp01((0.40 + margin * 1.1) * (0.75 + 0.25 * data_quality), 0.20, 0.95)
    label = "high" if conf >= 0.72 else "medium" if conf >= 0.52 else "low"
    return round(conf, 3), label


def football_confidence(top: float, data_quality: float) -> tuple[float, str]:
    """Confidence is the pick's own probability; the band thresholds are
    tuned so each band's measured hit rate matches its name (backtest).
    Thin data (team priors, no current-season fit) drops a band."""
    high, medium = float(get_param("conf_high")), float(get_param("conf_medium"))
    label = "high" if top >= high else "medium" if top >= medium else "low"
    if data_quality < 0.8:
        label = {"high": "medium", "medium": "low"}.get(label, label)
    return round(top, 3), label


def _pick(outcomes: dict[str, float]) -> tuple[str, float]:
    pick = max(outcomes, key=outcomes.get)
    return pick, round(outcomes[pick], 4)


def _market(name: str, outcomes: dict[str, float]) -> Market:
    rounded = {k: round(v, 4) for k, v in outcomes.items()}
    pick, prob = _pick(rounded)
    return Market(name=name, outcomes=rounded, pick=pick, pick_probability=prob)


SYMBOL = {"home": "1", "draw": "X", "away": "2"}


def double_chance_market(match_winner: dict[str, float]) -> Market:
    """Two of the three results: 1X (home or draw), X2, or 12."""
    h, d, a = match_winner["home"], match_winner["draw"], match_winner["away"]
    return _market("double_chance", {"1X": h + d, "X2": d + a, "12": h + a})


def select_banker(markets: list[Market], ctx: FixtureContext) -> Banker | None:
    """Flag the pick as a banker when it clears the backtest-tuned bar.

    A 1X2 banker is preferred (one outcome); otherwise a double-chance one.
    Only offered where the bars were measured: football with a fitted model,
    bookmaker odds, and solid data. Elsewhere the probabilities are less
    trustworthy and an "80%" label would be a guess.
    """
    if ctx.fixture.sport != "football" or ctx.fitted_lambdas is None or not ctx.odds:
        return None
    if ctx.data_quality < 0.8:
        return None
    by_name = {m.name: m for m in markets}
    mw, dc = by_name.get("match_winner"), by_name.get("double_chance")
    t_1x2, t_dc = float(get_param("banker_1x2")), float(get_param("banker_dc"))
    if mw and mw.pick_probability >= t_1x2:
        return Banker(
            market="winner", pick=SYMBOL[mw.pick], probability=mw.pick_probability,
            threshold=t_1x2, expected_hit_rate=get_param("banker_1x2_hit_rate"),
        )
    if dc and dc.pick_probability >= t_dc:
        return Banker(
            market="double_chance", pick=dc.pick, probability=dc.pick_probability,
            threshold=t_dc, expected_hit_rate=get_param("banker_dc_hit_rate"),
        )
    return None


def predict_fixture(ctx: FixtureContext) -> Prediction:
    sport = ctx.fixture.sport
    home_mult = injury_multiplier(ctx.injuries, ctx.home_stats.competitor_id) * news_multiplier(
        ctx.news, ctx.home_stats.competitor_id
    )
    away_mult = injury_multiplier(ctx.injuries, ctx.away_stats.competitor_id) * news_multiplier(
        ctx.news, ctx.away_stats.competitor_id
    )
    fitted = sport == "football" and ctx.fitted_lambdas is not None
    home_form, away_form, home_edge = _context_edges(ctx, fitted)

    # Injuries also depress the Elo expectation (~120 rating pts at max penalty).
    elo_home = ctx.home_stats.rating - (1.0 - home_mult) * 650.0
    elo_away = ctx.away_stats.rating - (1.0 - away_mult) * 650.0
    elo_p_home = elo.win_probability(elo_home, elo_away, HOME_ADVANTAGE_ELO[sport])
    w = 1.0 - float(get_param("elo_weight")) if fitted else MODEL_WEIGHT[sport]

    if sport == "football":
        prediction = _predict_football(ctx, home_mult, away_mult, elo_p_home, w, home_edge)
    elif sport == "basketball":
        prediction = _predict_basketball(ctx, home_mult, away_mult, elo_p_home, w, home_edge)
    else:
        prediction = _predict_tennis(ctx, home_mult, away_mult, elo_p_home, w, home_edge)

    markets, predicted_score, exp_home, exp_away, algorithm = prediction
    model_view = dict(markets[0].outcomes)  # before any market blending
    if ctx.odds:
        markets, algorithm = _apply_market(markets, ctx, algorithm)
        if sport == "football" and algorithm.endswith("market odds"):
            predicted_score, exp_home, exp_away = _reconcile_football(
                markets, ctx, exp_home, exp_away
            )
    if sport == "football":
        markets.append(double_chance_market(markets[0].outcomes))
    banker = select_banker(markets, ctx)
    main = markets[0]
    sorted_probs = sorted(main.outcomes.values(), reverse=True)
    if sport == "football":
        conf, conf_label = football_confidence(sorted_probs[0], ctx.data_quality)
    else:
        conf, conf_label = _confidence(sorted_probs[0], sorted_probs[1], ctx.data_quality)

    factors: list[Factor] = build_factors(
        ctx.injuries,
        ctx.news,
        ctx.home_stats.competitor_id,
        ctx.away_stats.competitor_id,
        ctx.fixture.home.name,
        ctx.fixture.away.name,
        home_form,
        away_form,
    )
    for stats, comp, side in (
        (ctx.home_stats, ctx.fixture.home, "home"),
        (ctx.away_stats, ctx.fixture.away, "away"),
    ):
        if stats.xg_for_pg is None or stats.goals_scored_pg is None:
            continue
        # Scoring far above or below the chances created rarely persists, so
        # the table can flatter or hide a team. Worth saying out loud.
        gap = stats.goals_scored_pg - stats.xg_for_pg
        if abs(gap) >= 0.25:
            over = gap > 0
            verdict = (
                "finishing has flattered them" if over else "chances have not been converted"
            )
            factors.append(
                Factor(
                    label=f"{comp.name} {'over' if over else 'under'}performing their xG",
                    detail=(
                        f"Scoring {stats.goals_scored_pg:.2f}/game from "
                        f"{stats.xg_for_pg:.2f} xG — {verdict}"
                    ),
                    impact=("positive_away" if over else "positive_home")
                    if side == "home"
                    else ("positive_home" if over else "positive_away"),
                )
            )

    if abs(ctx.home_stats.rating - ctx.away_stats.rating) > 80:
        stronger = ctx.fixture.home if ctx.home_stats.rating > ctx.away_stats.rating else ctx.fixture.away
        factors.insert(
            0,
            Factor(
                label=f"{stronger.name} rated clearly stronger",
                detail=f"Rating {ctx.home_stats.rating:.0f} vs {ctx.away_stats.rating:.0f}",
                impact="positive_home" if stronger is ctx.fixture.home else "positive_away",
            ),
        )

    facts = list(ctx.match_facts)
    # Compare the model's own view, not the blend (which already leans on
    # the market), so the card shows where the model genuinely differs.
    disagreement = market_disagreement(
        model_view, ctx.odds, ctx.fixture.home.name, ctx.fixture.away.name
    )
    if disagreement:
        facts.append(disagreement)

    return Prediction(
        sport=sport,
        date=ctx.fixture.start_time.strftime("%Y-%m-%d") if ctx.fixture.start_time else "",
        fixture_id=ctx.fixture.id,
        fixture=ctx.fixture,
        markets=markets,
        predicted_score=predicted_score,
        expected_home=round(exp_home, 2) if exp_home is not None else None,
        expected_away=round(exp_away, 2) if exp_away is not None else None,
        confidence=conf,
        confidence_label=conf_label,
        factors=factors,
        injuries=ctx.injuries,
        news=ctx.news,
        match_facts=facts,
        odds=ctx.odds,
        banker=banker,
        algorithm=algorithm,
        data_source=ctx.source,
        data_quality=round(ctx.data_quality, 3),
        generated_at=datetime.now(timezone.utc),
    )


def _apply_market(markets, ctx, algorithm):
    """Blend de-vigged bookmaker probabilities into the model's markets.

    Odds aggregate every public signal plus real money, so they are a strong
    prior. The weights (1X2 and totals separately) and the pooling method
    are tuned on walk-forward history; below 1.0 the model keeps a voice.
    """
    w_1x2 = max(0.0, min(1.0, float(get_param("odds_weight"))))
    w_goals = max(0.0, min(1.0, float(get_param("ou_odds_weight"))))
    method = str(get_param("blend"))
    odds = ctx.odds
    by_name = {m.name: m for m in markets}
    pairs = [("match_winner", odds.match_winner, w_1x2),
             ("over_under_2.5", odds.over_under_25, w_goals),
             ("btts", odds.btts, w_goals)]
    touched = False
    for name, market_probs, w in pairs:
        target = by_name.get(name)
        if not target or not market_probs or w <= 0:
            continue
        if set(market_probs) != set(target.outcomes):
            continue
        blended = market.blend(target.outcomes, market_probs, w, method)
        target.outcomes = {k: round(v, 4) for k, v in blended.items()}
        target.pick = max(target.outcomes, key=target.outcomes.get)
        target.pick_probability = round(target.outcomes[target.pick], 4)
        touched = True
    return markets, (algorithm + " + market odds" if touched else algorithm)


def _reconcile_football(markets, ctx, exp_home, exp_away):
    """Re-derive the scoreline-based markets from the blended ones.

    Solves for the goal expectancies whose Dixon-Coles matrix reproduces the
    blended 1X2 and over/under, then reads BTTS (unless the market priced it)
    and the predicted score off that matrix, so every market on the card
    tells the same story.
    """
    by_name = {m.name: m for m in markets}
    mw, ou = by_name["match_winner"], by_name.get("over_under_2.5")
    rho = ctx.fitted_rho if ctx.fitted_rho is not None else poisson.RHO
    lam_h, lam_a = market.implied_lambdas(
        mw.outcomes["home"], mw.outcomes["away"],
        ou.outcomes["over"] if ou else 0.5,
        rho, start=(exp_home or 1.4, exp_away or 1.1),
    )
    dc = poisson.derive_markets(poisson.score_matrix(lam_h, lam_a, rho))
    if not (ctx.odds and ctx.odds.btts) and "btts" in by_name:
        by_name["btts"].outcomes = {"yes": round(dc["btts_yes"], 4), "no": round(dc["btts_no"], 4)}
        b = by_name["btts"]
        b.pick = max(b.outcomes, key=b.outcomes.get)
        b.pick_probability = b.outcomes[b.pick]
    score = dc["score_by_outcome"][mw.pick]
    return f"{score[0]}-{score[1]}", lam_h, lam_a


def market_disagreement(model_probs: dict, odds, home: str, away: str) -> MatchFact | None:
    """Flag where the model and the market see the game differently.

    A gap is either an edge or a sign the model is missing something — either
    way it is the most interesting thing on the card.
    """
    if not odds or not odds.match_winner:
        return None
    labels = {"home": home, "draw": "a draw", "away": away}
    gaps = {
        k: model_probs.get(k, 0.0) - odds.match_winner.get(k, 0.0)
        for k in odds.match_winner
    }
    outcome = max(gaps, key=gaps.get)
    gap = gaps[outcome]
    if gap < 0.08:
        return None
    return MatchFact(
        category="market",
        label="Model disagrees with the market",
        value=(f"Model rates {labels[outcome]} at "
               f"{model_probs.get(outcome, 0)*100:.0f}% vs the market's "
               f"{odds.match_winner[outcome]*100:.0f}%"),
    )


def _blend_two_way(model_p: float, elo_p: float, w: float, home_edge: float) -> float:
    return _clamp01(w * model_p + (1.0 - w) * elo_p + home_edge)


def scoring_rates(stats: TeamStats) -> tuple[float, float]:
    """Effective (scored, conceded) per game, blending expected goals with
    actual ones where xG is available.

    Actual scorelines carry finishing luck that does not repeat; xG measures
    the chances created and conceded, which does. The blend keeps some actual
    signal because xG models have their own error.
    """
    scored = stats.goals_scored_pg if stats.goals_scored_pg is not None else 1.35
    conceded = stats.goals_conceded_pg if stats.goals_conceded_pg is not None else 1.35
    if stats.xg_for_pg is None or stats.xg_against_pg is None:
        return scored, conceded
    w = max(0.0, min(1.0, float(get_param("xg_weight"))))
    return (
        w * stats.xg_for_pg + (1.0 - w) * scored,
        w * stats.xg_against_pg + (1.0 - w) * conceded,
    )


def split_home_away(
    dc_home: float, dc_draw: float, dc_away: float,
    elo_p_home: float, model_weight: float, home_edge: float,
) -> tuple[float, float, float]:
    """Keep the Dixon-Coles draw probability; blend the home/away split
    with Elo and shift it by the form/H2H edge."""
    dc_home_share = dc_home / max(dc_home + dc_away, 1e-9)
    home_share = _blend_two_way(dc_home_share, elo_p_home, model_weight, home_edge)
    return home_share * (1.0 - dc_draw), dc_draw, (1.0 - home_share) * (1.0 - dc_draw)


def _predict_football(ctx, home_mult, away_mult, elo_p_home, w, home_edge):
    hs, as_ = ctx.home_stats, ctx.away_stats
    if ctx.fitted_lambdas is not None:
        # Fitted on current match history; injuries/news still scale it.
        lam_h = max(0.15, min(5.0, ctx.fitted_lambdas[0] * home_mult))
        lam_a = max(0.15, min(5.0, ctx.fitted_lambdas[1] * away_mult))
        rho = ctx.fitted_rho if ctx.fitted_rho is not None else poisson.RHO
        base = "fitted dixon-coles"
        if w < 1.0:
            base += " + elo"
    else:
        home_scored, home_conceded = scoring_rates(hs)
        away_scored, away_conceded = scoring_rates(as_)
        lam_h, lam_a = poisson.expected_goals(
            home_scored,
            home_conceded,
            away_scored,
            away_conceded,
            home_mult,
            away_mult,
        )
        rho = poisson.RHO
        base = "dixon-coles-poisson + elo ensemble"
    dc = poisson.derive_markets(poisson.score_matrix(lam_h, lam_a, rho))
    p_home, p_draw, p_away = split_home_away(
        dc["home"], dc["draw"], dc["away"], elo_p_home, w, home_edge
    )

    markets = [
        _market("match_winner", {"home": p_home, "draw": p_draw, "away": p_away}),
        _market("over_under_2.5", {"over": dc["over_2.5"], "under": dc["under_2.5"]}),
        _market("btts", {"yes": dc["btts_yes"], "no": dc["btts_no"]}),
    ]
    # Show the most likely score consistent with the predicted outcome, not
    # the overall argmax (which is 1-1 for almost any close match).
    score = dc["score_by_outcome"][markets[0].pick]
    return (
        markets,
        f"{score[0]}-{score[1]}",
        lam_h,
        lam_a,
        base + (" + xg" if hs.xg_for_pg is not None or as_.xg_for_pg is not None else ""),
    )


def _predict_basketball(ctx, home_mult, away_mult, elo_p_home, w, home_edge):
    hs, as_ = ctx.home_stats, ctx.away_stats
    home_pts, away_pts = basketball.expected_points(
        hs.off_rating or basketball.LEAGUE_AVG_RATING,
        hs.def_rating or basketball.LEAGUE_AVG_RATING,
        as_.off_rating or basketball.LEAGUE_AVG_RATING,
        as_.def_rating or basketball.LEAGUE_AVG_RATING,
        hs.pace or basketball.LEAGUE_AVG_PACE,
        as_.pace or basketball.LEAGUE_AVG_PACE,
        home_mult,
        away_mult,
    )
    model = basketball.derive_markets(home_pts, away_pts)
    p_home = _blend_two_way(model["home"], elo_p_home, w, home_edge)

    markets = [
        _market("match_winner", {"home": p_home, "away": 1.0 - p_home}),
        _market(
            f"total_{model['total_line']}",
            {"over": 0.5, "under": 0.5},
        ),
    ]
    return (
        markets,
        f"{round(home_pts)}-{round(away_pts)}",
        home_pts,
        away_pts,
        "pace-adjusted efficiency + elo ensemble",
    )


def _predict_tennis(ctx, home_mult, away_mult, elo_p_home, w, home_edge):
    hs, as_ = ctx.home_stats, ctx.away_stats
    # Fitness doubts shave points off serve/return performance.
    pa_serve, pa_return = tennis.point_probs(
        (hs.serve_pts_won or tennis.AVG_SERVE_PTS_WON) * (0.96 + 0.04 * home_mult),
        (hs.return_pts_won or tennis.AVG_RETURN_PTS_WON) * (0.96 + 0.04 * home_mult),
        (as_.serve_pts_won or tennis.AVG_SERVE_PTS_WON) * (0.96 + 0.04 * away_mult),
        (as_.return_pts_won or tennis.AVG_RETURN_PTS_WON) * (0.96 + 0.04 * away_mult),
    )
    best_of = ctx.fixture.best_of or 3
    set_p = tennis.set_win_prob(pa_serve, pa_return)
    match_p = tennis.match_win_prob(set_p, best_of)
    p_home = _blend_two_way(match_p, elo_p_home, w, home_edge)

    score_dist = tennis.set_score_distribution(set_p, best_of)
    predicted_score = max(score_dist, key=score_dist.get)

    markets = [
        _market("match_winner", {"home": p_home, "away": 1.0 - p_home}),
        _market("set_score", score_dist),
    ]
    return (
        markets,
        predicted_score,
        None,
        None,
        "serve-model markov chain + elo ensemble",
    )
