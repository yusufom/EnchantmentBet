"""football-data.co.uk: current-season results, expected goals and
bookmaker odds, free.

This is the engine's main source of team strength for the leagues it covers.
api-sports' free plan only serves seasons up to 2024, so its standings are
two seasons stale; football-data publishes every result of the season in
progress (with xG from 2026/27 on) plus pre-match odds from a dozen books.

Files used (all CSV):
  mmz4281/{season}/{div}.csv   one division-season: results, xG, odds
  fixtures.csv                 upcoming fixtures with pre-match odds
  new/{code}.csv               extra leagues, every season in one file
  new_league_fixtures.csv      upcoming fixtures for the extra leagues

Downloads are cached on disk under backend/.cache/footballdata. Completed
seasons never change and are kept; the season in progress and the fixture
lists are refetched after CACHE_TTL. External content, so every row is
validated and malformed rows are skipped.
"""

import asyncio
import csv
import io
import logging
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from difflib import SequenceMatcher
from pathlib import Path

import httpx

from ..engine import market
from ..engine.params import get_param
from ..engine.ratings import (
    DCModel,
    History,
    Match,
    build_history,
    fit_dixon_coles,
    season_line,
)
from ..schemas import MarketOdds, TeamStats
from .understat import normalise

logger = logging.getLogger(__name__)

BASE = "https://www.football-data.co.uk"
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; EnchantmentBet/1.0)"}
CACHE_DIR = Path(__file__).resolve().parents[2] / ".cache" / "footballdata"
CACHE_TTL = 6 * 3600
SEASONS_BACK = 2  # seasons loaded before the current one

# League pyramids, top division first. Fitting a whole pyramid in one model
# puts promoted and relegated clubs on the right scale.
PYRAMIDS: dict[str, list[str]] = {
    "ENG": ["E0", "E1", "E2", "E3", "EC"],
    "SCO": ["SC0", "SC1", "SC2", "SC3"],
    "ESP": ["SP1", "SP2"],
    "ITA": ["I1", "I2"],
    "GER": ["D1", "D2"],
    "FRA": ["F1", "F2"],
    "NED": ["N1"],
    "POR": ["P1"],
    "BEL": ["B1"],
    "TUR": ["T1"],
    # Single-file leagues (new/{code}.csv).
    "ARG": ["ARG"], "BRA": ["BRA"], "USA": ["USA"], "JPN": ["JPN"],
    "NOR": ["NOR"], "SWE": ["SWE"], "DNK": ["DNK"], "SWZ": ["SWZ"], "MEX": ["MEX"],
}
NEW_LEAGUE_COUNTRY = {
    "Argentina": "ARG", "Brazil": "BRA", "USA": "USA", "Japan": "JPN",
    "Norway": "NOR", "Sweden": "SWE", "Denmark": "DNK", "Switzerland": "SWZ",
    "Mexico": "MEX",
}
NEW_CODES = set(NEW_LEAGUE_COUNTRY.values())
DIV_PYRAMID = {div: pyr for pyr, divs in PYRAMIDS.items() for div in divs}

# api-sports league id -> football-data division.
LEAGUE_DIV: dict[int, str] = {
    39: "E0", 40: "E1", 41: "E2", 42: "E3",
    179: "SC0", 180: "SC1",
    140: "SP1", 141: "SP2", 135: "I1", 136: "I2",
    78: "D1", 79: "D2", 61: "F1", 62: "F2",
    88: "N1", 94: "P1", 144: "B1", 203: "T1",
    71: "BRA", 128: "ARG", 253: "USA", 98: "JPN", 103: "NOR",
    113: "SWE", 119: "DNK", 207: "SWZ", 262: "MEX",
}
# Domestic cups: no division of their own, but both clubs are in the pyramid.
CUP_PYRAMID: dict[int, str] = {45: "ENG", 48: "ENG", 143: "ESP"}


def pyramid_for_league(league_id: int) -> str | None:
    div = LEAGUE_DIV.get(league_id)
    return DIV_PYRAMID.get(div) if div else CUP_PYRAMID.get(league_id)


def covers(league_id: int) -> bool:
    return pyramid_for_league(league_id) is not None


def season_code(day: date) -> str:
    """2026-11-21 -> "2627" (seasons roll over on 1 July)."""
    start = day.year if day.month >= 7 else day.year - 1
    return f"{start % 100:02d}{(start + 1) % 100:02d}"


def season_start(day: date) -> date:
    return date(day.year if day.month >= 7 else day.year - 1, 7, 1)


def previous_season(code: str) -> str:
    a = int(code[:2]) - 1
    return f"{a % 100:02d}{(a + 1) % 100:02d}"


# ---------------------------------------------------------------------------
# Download + cache
# ---------------------------------------------------------------------------

async def _fetch(client: httpx.AsyncClient, rel: str, permanent: bool) -> str | None:
    """Cached GET of BASE/rel. Falls back to a stale copy if the site is down."""
    path = CACHE_DIR / rel
    fresh = path.exists() and (permanent or time.time() - path.stat().st_mtime < CACHE_TTL)
    if fresh:
        return _decode(path.read_bytes())
    try:
        resp = await client.get(f"{BASE}/{rel}")
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        body = resp.content
        if not body.lstrip(b"\xef\xbb\xbf").startswith((b"Div", b"Country")):
            raise ValueError("unexpected content")
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_bytes(body)
        tmp.replace(path)
        return _decode(body)
    except Exception as exc:
        logger.warning("football-data fetch failed for %s: %s", rel, exc)
        return _decode(path.read_bytes()) if path.exists() else None


def _decode(body: bytes) -> str:
    try:
        return body.decode("utf-8-sig")
    except UnicodeDecodeError:
        return body.decode("latin-1")


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------

def _parse_date(s: str) -> date | None:
    for fmt in ("%d/%m/%Y", "%d/%m/%y"):
        try:
            return datetime.strptime(s.strip(), fmt).date()
        except (ValueError, AttributeError):
            continue
    return None


def _float(row: dict, *keys: str) -> float | None:
    for k in keys:
        v = (row.get(k) or "").strip()
        if v:
            try:
                x = float(v)
            except ValueError:
                continue
            if x > 0:
                return x
    return None


def _int(row: dict, *keys: str) -> int | None:
    for k in keys:
        v = (row.get(k) or "").strip()
        if v:
            try:
                return int(float(v))
            except ValueError:
                continue
    return None


def _odds(row: dict, closing: bool) -> tuple:
    c = "C" if closing else ""
    h = _float(row, f"Avg{c}H", f"PS{c}H", f"B365{c}H", f"Max{c}H")
    d = _float(row, f"Avg{c}D", f"PS{c}D", f"B365{c}D", f"Max{c}D")
    a = _float(row, f"Avg{c}A", f"PS{c}A", f"B365{c}A", f"Max{c}A")
    over = _float(row, f"Avg{c}>2.5", f"B365{c}>2.5", f"Max{c}>2.5")
    under = _float(row, f"Avg{c}<2.5", f"B365{c}<2.5", f"Max{c}<2.5")
    return (
        (h, d, a) if h and d and a else None,
        (over, under) if over and under else None,
    )


def parse_csv(text: str, fixed_div: str | None = None) -> list[Match]:
    """Rows of any of the four file layouts -> Match records."""
    out: list[Match] = []
    for row in csv.DictReader(io.StringIO(text)):
        try:
            if "Country" in row:  # new-league layouts
                div = NEW_LEAGUE_COUNTRY.get((row.get("Country") or "").strip())
                home, away = row.get("Home"), row.get("Away")
                hg, ag = _int(row, "HG"), _int(row, "AG")
                # Results rows carry closing odds only; fixture rows pre-match.
                closing = hg is not None
            else:
                div = fixed_div or (row.get("Div") or "").strip()
                home, away = row.get("HomeTeam"), row.get("AwayTeam")
                hg, ag = _int(row, "FTHG"), _int(row, "FTAG")
                closing = False
            day = _parse_date(row.get("Date") or "")
            if not (div and home and away and day):
                continue
            o1x2, ou = _odds(row, closing)
            out.append(Match(
                date=day, div=div, home=home.strip(), away=away.strip(),
                hg=hg, ag=ag,
                hxg=_float(row, "HxG"), axg=_float(row, "AxG"),
                odds_1x2=o1x2, odds_ou25=ou, closing_odds=closing,
            ))
        except Exception:
            continue
    return out


async def load_pyramid(
    client: httpx.AsyncClient,
    pyramid: str,
    seasons: list[str],
    current: str | None = None,
    fixtures: bool = True,
) -> tuple[list[Match], list[Match]]:
    """(played matches, unplayed fixture rows) for a pyramid.

    seasons: football-data season codes to load ("2627", …). current: the one
    still in progress (refetched after CACHE_TTL); the rest are permanent.
    """
    divs = PYRAMIDS[pyramid]
    if divs[0] in NEW_CODES:
        tasks = [_fetch(client, f"new/{divs[0]}.csv", permanent=False)]
        fixture_file = "new_league_fixtures.csv"
    else:
        tasks = [
            _fetch(client, f"mmz4281/{s}/{d}.csv", permanent=(s != current))
            for s in seasons for d in divs
        ]
        fixture_file = "fixtures.csv"
    texts = await asyncio.gather(*tasks)
    rows: list[Match] = []
    if divs[0] in NEW_CODES:
        rows = parse_csv(texts[0] or "")
    else:
        for (s, d), text in zip([(s, d) for s in seasons for d in divs], texts):
            if text:
                rows.extend(parse_csv(text, fixed_div=d))
    played = [m for m in rows if m.hg is not None and m.ag is not None]
    upcoming = [m for m in rows if m.hg is None]
    if fixtures:
        text = await _fetch(client, fixture_file, permanent=False)
        wanted = set(divs)
        upcoming += [m for m in parse_csv(text or "") if m.div in wanted]
    played.sort(key=lambda m: m.date)
    return played, upcoming


# ---------------------------------------------------------------------------
# Team-name matching (football-data <-> api-sports)
# ---------------------------------------------------------------------------

_EXPAND = {
    "man": "manchester", "utd": "united", "nott": "nottingham", "weds": "wednesday",
    "wolverhampton": "wolves", "bor": "borussia", "ein": "eintracht",
    "mgladbach": "monchengladbach", "m": "", "sp": "sporting", "ath": "athletic",
}
_ALIASES = {  # normalised football-data name -> normalised api-sports name
    "wolverhampton wanderers": "wolves",
    "qpr": "queens park rangers",
    "mk dons": "milton keynes dons",
    "sheffield united": "sheffield utd",
    "bayern munich": "bayern munchen",
    "psg": "paris saint germain",
    "paris sg": "paris saint germain",
}


def _key(name: str) -> str:
    tokens = [_EXPAND.get(t, t) for t in normalise(name).split()]
    return " ".join(t for t in tokens if t)


def similarity(a: str, b: str) -> float:
    ka, kb = _key(a), _key(b)
    if not ka or not kb:
        return 0.0
    if ka == kb or _ALIASES.get(ka) == kb or _ALIASES.get(kb) == ka:
        return 1.0
    ta, tb = set(ka.split()), set(kb.split())
    if ta <= tb or tb <= ta:
        return 0.9
    return SequenceMatcher(None, ka, kb).ratio()


def find_fixture(
    candidates: list[Match], home: str, away: str, day: date
) -> tuple[Match, float] | None:
    """The football-data row for an api-sports fixture: best pair of names
    among the division's matches within a day of the date (football-data
    dates are UK-local, api-sports' UTC). Pairing both sides makes the match
    unambiguous even when one club's name differs a lot between providers."""
    scored = []
    for m in candidates:
        if abs((m.date - day).days) > 1:
            continue
        sh, sa = similarity(home, m.home), similarity(away, m.away)
        if min(sh, sa) < 0.4:
            continue
        scored.append((sh + sa + (0.05 if m.date == day else 0.0), m))
    if not scored:
        return None
    scored.sort(key=lambda x: -x[0])
    best, m = scored[0]
    if best < 1.25 or (len(scored) > 1 and best - scored[1][0] < 0.2):
        return None
    return m, best


def resolve_team(name: str, teams: set[str]) -> str | None:
    """Single-name fallback (cups, fixtures absent from the CSVs)."""
    ranked = sorted(((similarity(name, t), t) for t in teams), reverse=True)
    if not ranked or ranked[0][0] < 0.8:
        return None
    if len(ranked) > 1 and ranked[0][0] - ranked[1][0] < 0.1:
        return None
    return ranked[0][1]


# ---------------------------------------------------------------------------
# Slate preparation and lookup
# ---------------------------------------------------------------------------

@dataclass
class PyramidState:
    pyramid: str
    as_of: date
    model: DCModel | None
    history: History
    played: list[Match]
    upcoming: list[Match]
    fitted_at: float


@dataclass
class FDView:
    """Everything football-data contributes to one fixture."""

    home_stats: TeamStats
    away_stats: TeamStats
    lambdas: tuple[float, float] | None
    rho: float | None
    odds: MarketOdds | None
    h2h: tuple[int, int, int]
    quality: float
    fd_home: str
    fd_away: str


_states: dict[tuple[str, date], PyramidState] = {}
_team_alias: dict[tuple[str, str], str] = {}  # (pyramid, api name) -> fd name


def _params_key() -> tuple:
    return (get_param("xi"), get_param("prior_matches"), get_param("xg_weight"))


async def prepare(day: str, league_ids: set[int]) -> None:
    """Download data and fit a model for every pyramid on the slate."""
    as_of = date.fromisoformat(day)
    needed = {p for lid in league_ids if (p := pyramid_for_league(lid))}
    todo = [
        p for p in needed
        if not ((s := _states.get((p, as_of))) and time.time() - s.fitted_at < CACHE_TTL)
    ]
    if not todo:
        return
    current = season_code(as_of)
    seasons = [current]
    for _ in range(SEASONS_BACK):
        seasons.append(previous_season(seasons[-1]))
    xi, prior, xgw = (float(x) for x in _params_key())

    async with httpx.AsyncClient(timeout=40.0, follow_redirects=True, headers=HEADERS) as client:
        loaded = await asyncio.gather(
            *(load_pyramid(client, p, seasons, current) for p in todo),
            return_exceptions=True,
        )

    def fit(p: str, played: list[Match]) -> tuple[DCModel | None, History]:
        model = fit_dixon_coles(played, as_of, xi=xi, prior_matches=prior, xg_weight=xgw)
        return model, build_history(played, as_of, PYRAMIDS[p])

    # Drop fits for other dates once stale, so a long-running server does
    # not accumulate one copy of the match history per refreshed date.
    for k in [k for k, s in _states.items() if time.time() - s.fitted_at > CACHE_TTL]:
        del _states[k]

    for p, result in zip(todo, loaded):
        if isinstance(result, BaseException):
            logger.warning("football-data load failed for %s: %r", p, result)
            continue
        played, upcoming = result
        model, history = await asyncio.to_thread(fit, p, played)
        _states[(p, as_of)] = PyramidState(p, as_of, model, history, played, upcoming, time.time())
        logger.info(
            "football-data: %s fitted on %d matches before %s (%d teams, rho %.2f)",
            p, model.n_matches if model else 0, as_of,
            len(model.attack) if model else 0, model.rho if model else 0.0,
        )


def _market_odds(m: Match) -> MarketOdds | None:
    if not m.odds_1x2:
        return None
    method = str(get_param("devig"))
    winner = market.devig(dict(zip(("home", "draw", "away"), m.odds_1x2)), method)
    if not winner:
        return None
    ou = market.devig(dict(zip(("over", "under"), m.odds_ou25)), method) if m.odds_ou25 else None
    return MarketOdds(match_winner=winner, over_under_25=ou, bookmakers=1)


def lookup(
    league_id: int, day: str, home: str, away: str, home_id: str, away_id: str
) -> FDView | None:
    """Fitted strength, odds and season stats for one api-sports fixture.
    Call prepare() for the slate first."""
    pyr = pyramid_for_league(league_id)
    as_of = date.fromisoformat(day)
    state = _states.get((pyr, as_of)) if pyr else None
    if state is None or state.model is None:
        return None
    div = LEAGUE_DIV.get(league_id)

    candidates = [m for m in state.upcoming + state.played if div is None or m.div == div]
    found = find_fixture(candidates, home, away, as_of)
    row = found[0] if found else None
    if row:
        fd_home, fd_away = row.home, row.away
        _team_alias[(pyr, home)] = fd_home
        _team_alias[(pyr, away)] = fd_away
    else:
        teams = set(state.model.attack)
        fd_home = _team_alias.get((pyr, home)) or resolve_team(home, teams)
        fd_away = _team_alias.get((pyr, away)) or resolve_team(away, teams)
        if not fd_home or not fd_away:
            logger.info("football-data: no match for %s v %s (%s)", home, away, pyr)
            return None

    lam = state.model.lambdas(fd_home, fd_away, row.div if row else div)
    if lam is None:
        return None
    since = season_start(as_of)

    def stats(fd_name: str, api_id: str) -> tuple[TeamStats, float]:
        line = season_line(state.played, fd_name, since, as_of)
        if line.played < 3:  # season barely started: use the last 12 months
            line = season_line(state.played, fd_name, as_of - timedelta(days=365), as_of)
        known = fd_name in state.model.attack
        weight = state.model.weight.get(fd_name, 0.0)
        quality = 1.0 if known and weight >= 4 and line.played >= 3 else 0.85 if known else 0.6
        return TeamStats(
            competitor_id=api_id,
            rating=round(state.history.rating(fd_name, row.div if row else div), 1),
            matches_played=line.played,
            form=state.history.form(fd_name),
            goals_scored_pg=line.scored_pg,
            goals_conceded_pg=line.conceded_pg,
            xg_for_pg=line.xg_for_pg,
            xg_against_pg=line.xg_against_pg,
        ), quality

    home_stats, q1 = stats(fd_home, home_id)
    away_stats, q2 = stats(fd_away, away_id)
    return FDView(
        home_stats=home_stats,
        away_stats=away_stats,
        lambdas=lam,
        rho=state.model.rho,
        odds=_market_odds(row) if row else None,
        h2h=state.history.h2h(fd_home, fd_away, as_of),
        quality=min(q1, q2),
        fd_home=fd_home,
        fd_away=fd_away,
    )
