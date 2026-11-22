"""Tuned engine parameters.

backend/scripts/backtest.py fits these on walk-forward historical data and
writes them to params.json next to this file. DEFAULTS apply until a
backtest has been run, and a value set in the environment (a non-None field
of the same name on Settings, e.g. ODDS_WEIGHT=0.6) overrides both, so
production can be steered without retuning.
"""

import json
import logging
from functools import lru_cache
from pathlib import Path

from ..config import get_settings

logger = logging.getLogger(__name__)

PARAMS_PATH = Path(__file__).with_name("params.json")

DEFAULTS: dict[str, float | str | None] = {
    # Dixon-Coles fit (engine.ratings)
    "xi": 0.0019,  # time decay per day: a match a year old weighs ~0.5
    "prior_matches": 3.0,  # pseudo-matches shrinking a team to its division mean
    "xg_weight": 0.7,  # weight of xG over actual goals where both are known
    # Ensemble
    "elo_weight": 0.0,  # Elo's share of the home/away split, fitted contexts
    "form_swing": 0.0,  # max home-share shift from recent form, fitted contexts
    "h2h_swing": 0.0,  # max home-share shift from head-to-head, fitted contexts
    # Market odds
    "odds_weight": 0.5,  # 1X2: weight of de-vigged odds vs the model
    "ou_odds_weight": 0.5,  # over/under 2.5: same, tuned separately
    "blend": "logit",  # "logit" (log-linear pool) or "linear"
    "devig": "power",  # "proportional", "power" or "shin"
    # Confidence bands on the pick's probability (football 1X2)
    "conf_high": 0.60,
    "conf_medium": 0.45,
    # Banker mode: probability bars tuned to hit >= 80% in the backtest,
    # and the holdout hit rates measured at those bars (shown on cards).
    "banker_1x2": 0.70,
    "banker_dc": 0.80,
    "banker_1x2_hit_rate": None,
    "banker_dc_hit_rate": None,
}


@lru_cache
def _file_params() -> dict:
    try:
        data = json.loads(PARAMS_PATH.read_text())
        return data.get("params", data) if isinstance(data, dict) else {}
    except FileNotFoundError:
        return {}
    except Exception:
        logger.warning("could not read %s; using default engine params", PARAMS_PATH)
        return {}


_overrides: dict = {}


def set_overrides(values: dict) -> None:
    """In-process overrides (the backtest evaluates candidates through the
    real engine before anything is written). Highest precedence."""
    _overrides.clear()
    _overrides.update(values)


def get_param(name: str):
    if name in _overrides:
        return _overrides[name]
    override = getattr(get_settings(), name, None)
    if override is not None:
        return override
    return _file_params().get(name, DEFAULTS[name])


def all_params() -> dict:
    return {name: get_param(name) for name in DEFAULTS}
