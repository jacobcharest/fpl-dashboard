"""Player takes: where FPL Review's projections part from the crowd and from the
bookmakers.

Two markets are compared with the model, and every disagreement is listed with the leads
that most often explain one (minutes, set pieces, fitness news), so it can be checked
rather than trusted blind.

- **The crowd**: FPL's own ownership, this week's transfer traffic and FPL's `ep_next`
  projection, all from `bootstrap-static`. A player the model rates well above players
  of the same price and ownership is a differential the crowd hasn't priced; the reverse
  is a fade.
- **The bookmakers**: anytime-goalscorer odds per player and clean-sheet odds per team,
  de-vigged to probabilities. The model's equivalents come from FPL Review's components:
  `P(scores | plays) = 1 - exp(-xG / P(plays))` and, for a team, the best `xCS / P(60
  min)` among its players. Odds come from The Odds API (`ODDS_API_KEY`, `oddsFromApi`)
  or a CSV you type in from any odds site (`oddsFromCsv`). Clean-sheet odds are rarely
  quoted directly, so they're also derived from the match's 1X2 and over/under 2.5
  prices by fitting two Poisson rates (`poissonRatesFromMatchOdds`).

The thresholds are deliberately loose: the point is a short list to investigate each
week, not a trading signal.
"""

import csv
import json
import math
import os
import re
import unicodedata
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

from app.projection_sim import Components

ODDS_API = "https://api.the-odds-api.com/v4/sports/soccer_epl"
SINGLE_SIDE_MARGIN = (
    0.10  # overround assumed when only the "Yes" price of a market is known
)
SCORER_FLAG = 0.06  # probability gap that makes a goalscorer take worth a look
CLEAN_SHEET_FLAG = 0.08
TEAM_ALIASES = {
    "manchester city": "MCI",
    "man city": "MCI",
    "manchester united": "MUN",
    "man utd": "MUN",
    "tottenham hotspur": "TOT",
    "tottenham": "TOT",
    "spurs": "TOT",
    "nottingham forest": "NFO",
    "nott'm forest": "NFO",
    "wolverhampton wanderers": "WOL",
    "wolves": "WOL",
    "brighton and hove albion": "BHA",
    "brighton & hove albion": "BHA",
    "brighton": "BHA",
    "newcastle united": "NEW",
    "newcastle": "NEW",
    "west ham united": "WHU",
    "west ham": "WHU",
    "leeds united": "LEE",
    "leeds": "LEE",
    "ipswich town": "IPS",
    "ipswich": "IPS",
    "hull city": "HUL",
    "hull": "HUL",
    "coventry city": "COV",
    "coventry": "COV",
    "aston villa": "AVL",
    "crystal palace": "CRY",
    "afc bournemouth": "BOU",
    "bournemouth": "BOU",
    "sunderland": "SUN",
    "brentford": "BRE",
    "fulham": "FUL",
    "everton": "EVE",
    "liverpool": "LIV",
    "arsenal": "ARS",
    "chelsea": "CHE",
    "leicester city": "LEI",
    "leicester": "LEI",
    "southampton": "SOU",
    "burnley": "BUR",
    "sheffield united": "SHU",
    "luton town": "LUT",
    "west bromwich albion": "WBA",
    "norwich city": "NOR",
    "watford": "WAT",
}


def normalise(text: str) -> str:
    """Lower-case ASCII with punctuation stripped, for matching names across sources."""
    text = unicodedata.normalize("NFKD", text or "")
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    return re.sub(r"[^a-z0-9 ]+", " ", text.lower()).strip()


def teamCode(name: str, bootstrap: dict) -> str | None:
    """FPL short name ('MCI') for a team name as a bookmaker or odds site writes it."""
    key = normalise(name)
    key = re.sub(r"\bfc\b", "", key).strip()
    if key in TEAM_ALIASES:
        return TEAM_ALIASES[key]
    for team in bootstrap["teams"]:
        if normalise(team["name"]) == key or normalise(team["short_name"]) == key:
            return team["short_name"]
    return None


@dataclass
class Odds:
    """De-vigged market probabilities for one gameweek."""

    scorer: dict[int, float] = field(
        default_factory=dict
    )  # player code -> P(anytime goal)
    clean_sheet: dict[str, float] = field(
        default_factory=dict
    )  # team short name -> P(CS)
    team_goals: dict[str, float] = field(default_factory=dict)  # team -> expected goals
    source: str = ""
    notes: list[str] = field(default_factory=list)


def impliedProbability(
    yes: float, no: float | None = None, margin: float = SINGLE_SIDE_MARGIN
) -> float:
    """Probability from decimal odds, the bookmaker's margin removed.

    Parameters
    ----------
    yes : float
        Decimal price of the outcome.
    no : float, optional
        Decimal price of the opposite outcome; when given the two are normalised to one.
    margin : float
        Overround assumed when `no` is missing.

    Returns
    -------
    float
    """
    p_yes = 1.0 / yes
    if no:
        return p_yes / (p_yes + 1.0 / no)
    return min(1.0, p_yes / (1.0 + margin))


def devig(prices: list[float]) -> list[float]:
    """Normalise a full set of mutually exclusive decimal prices to probabilities."""
    raw = [1.0 / p for p in prices]
    total = sum(raw)
    return [r / total for r in raw]


def poissonRatesFromMatchOdds(
    p_home: float, p_draw: float, p_away: float, p_over25: float | None = None
) -> tuple[float, float]:
    """Home and away expected goals that best reproduce 1X2 (and over 2.5)
    probabilities.

    A grid search over independent Poisson rates; the Dixon-Coles low-score correction
    is skipped, which moves clean-sheet probabilities by a point or two at most.

    Parameters
    ----------
    p_home, p_draw, p_away : float
        De-vigged match-result probabilities.
    p_over25 : float, optional
        De-vigged probability of three or more goals.

    Returns
    -------
    tuple[float, float]
        (home expected goals, away expected goals).
    """
    best, best_err = (1.3, 1.1), float("inf")
    grid = [0.3 + 0.05 * i for i in range(70)]
    for lam_h in grid:
        for lam_a in grid:
            ph, pd, pa, po = _matchProbabilities(lam_h, lam_a)
            err = (ph - p_home) ** 2 + (pd - p_draw) ** 2 + (pa - p_away) ** 2
            if p_over25 is not None:
                err += (po - p_over25) ** 2
            if err < best_err:
                best, best_err = (lam_h, lam_a), err
    return best


def _matchProbabilities(
    lam_h: float, lam_a: float, max_goals: int = 10
) -> tuple[float, float, float, float]:
    pmf_h = [
        math.exp(-lam_h) * lam_h**k / math.factorial(k) for k in range(max_goals + 1)
    ]
    pmf_a = [
        math.exp(-lam_a) * lam_a**k / math.factorial(k) for k in range(max_goals + 1)
    ]
    home = draw = away = over = 0.0
    for h, ph in enumerate(pmf_h):
        for a, pa in enumerate(pmf_a):
            p = ph * pa
            if h > a:
                home += p
            elif h == a:
                draw += p
            else:
                away += p
            if h + a >= 3:
                over += p
    return home, draw, away, over


def _median(values: list[float]) -> float:
    ordered = sorted(values)
    mid = len(ordered) // 2
    return ordered[mid] if len(ordered) % 2 else (ordered[mid - 1] + ordered[mid]) / 2


def _getJson(url: str) -> tuple[dict | list, dict]:
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.load(resp), dict(resp.headers)


def matchPlayer(description: str, team_codes: list[str], bootstrap: dict) -> int | None:
    """FPL code for a bookmaker's player name, looked up in the match's two teams."""
    short_to_id = {t["short_name"]: t["id"] for t in bootstrap["teams"]}
    team_ids = {short_to_id[c] for c in team_codes if c in short_to_id}
    wanted = normalise(description)
    candidates = [e for e in bootstrap["elements"] if e["team"] in team_ids]
    for element in candidates:
        full = normalise(f"{element['first_name']} {element['second_name']}")
        known = normalise(element.get("known_name") or "")
        if wanted in (full, known, normalise(element["web_name"])):
            return element["code"]
    last = wanted.split()[-1] if wanted else ""
    by_last = [
        e
        for e in candidates
        if normalise(e["second_name"]).split()[-1:] == [last]
        or normalise(e["web_name"]) == last
    ]
    if len(by_last) == 1:
        return by_last[0]["code"]
    return None


def oddsFromApi(
    bootstrap: dict,
    fixtures: list[dict],
    gw: int,
    api_key: str | None = None,
    regions: str = "uk",
    props_regions: str = "us",
) -> Odds:
    """Anytime-scorer and derived clean-sheet probabilities from The Odds API.

    Costs about 2 credits for the match odds plus 1 per fixture for the scorer props,
    out of the free tier's 500 a month. Fixtures are matched to events by team names and
    kick-off week.

    Parameters
    ----------
    bootstrap : dict
        `bootstrap-static`.
    fixtures : list[dict]
        FPL fixtures for the gameweek (`/api/fixtures/?event=N`).
    gw : int
        Gameweek, for the note.
    api_key : str, optional
        Defaults to the `ODDS_API_KEY` environment variable.
    regions : str
        Bookmaker regions for match odds.
    props_regions : str
        Regions for player props (the API only quotes them from US books).

    Returns
    -------
    Odds
    """
    key = api_key or os.environ.get("ODDS_API_KEY")
    if not key:
        raise ValueError("No Odds API key: set ODDS_API_KEY or pass api_key.")
    odds = Odds(source=f"the-odds-api.com, GW{gw}")
    teams = {t["id"]: t["short_name"] for t in bootstrap["teams"]}
    pairs = {frozenset((teams[f["team_h"]], teams[f["team_a"]])): f for f in fixtures}
    query = urllib.parse.urlencode(
        {
            "apiKey": key,
            "regions": regions,
            "markets": "h2h,totals",
            "oddsFormat": "decimal",
        }
    )
    events, headers = _getJson(f"{ODDS_API}/odds/?{query}")
    odds.notes.append(f"credits remaining {headers.get('x-requests-remaining', '?')}")
    for event in events:
        home, away = (
            teamCode(event["home_team"], bootstrap),
            teamCode(event["away_team"], bootstrap),
        )
        if home is None or away is None or frozenset((home, away)) not in pairs:
            continue
        h2h, totals = [], []
        for book in event.get("bookmakers", []):
            for market in book.get("markets", []):
                prices = {o["name"]: o["price"] for o in market["outcomes"]}
                if market["key"] == "h2h" and len(prices) == 3:
                    h2h.append(
                        devig(
                            [
                                prices[event["home_team"]],
                                prices["Draw"],
                                prices[event["away_team"]],
                            ]
                        )
                    )
                if market["key"] == "totals":
                    over = [
                        o
                        for o in market["outcomes"]
                        if o["name"] == "Over" and o.get("point") == 2.5
                    ]
                    under = [
                        o
                        for o in market["outcomes"]
                        if o["name"] == "Under" and o.get("point") == 2.5
                    ]
                    if over and under:
                        totals.append(devig([over[0]["price"], under[0]["price"]])[0])
        if not h2h:
            continue
        p_home = _median([x[0] for x in h2h])
        p_draw = _median([x[1] for x in h2h])
        p_away = _median([x[2] for x in h2h])
        lam_h, lam_a = poissonRatesFromMatchOdds(
            p_home, p_draw, p_away, _median(totals) if totals else None
        )
        odds.team_goals[home], odds.team_goals[away] = lam_h, lam_a
        odds.clean_sheet[home], odds.clean_sheet[away] = (
            math.exp(-lam_a),
            math.exp(-lam_h),
        )
        props_query = urllib.parse.urlencode(
            {
                "apiKey": key,
                "regions": props_regions,
                "markets": "player_goal_scorer_anytime",
                "oddsFormat": "decimal",
            }
        )
        try:
            detail, _ = _getJson(f"{ODDS_API}/events/{event['id']}/odds?{props_query}")
        except Exception as exc:  # props are optional; the match odds still stand
            odds.notes.append(f"{home} v {away}: no scorer odds ({exc})")
            continue
        per_player: dict[int, list[float]] = {}
        for book in detail.get("bookmakers", []):
            for market in book.get("markets", []):
                if market["key"] != "player_goal_scorer_anytime":
                    continue
                yes = {
                    o["description"]: o["price"]
                    for o in market["outcomes"]
                    if o["name"] == "Yes"
                }
                no = {
                    o["description"]: o["price"]
                    for o in market["outcomes"]
                    if o["name"] == "No"
                }
                for name, price in yes.items():
                    code = matchPlayer(name, [home, away], bootstrap)
                    if code is None:
                        odds.notes.append(f"unmatched scorer name: {name}")
                        continue
                    per_player.setdefault(code, []).append(
                        impliedProbability(price, no.get(name))
                    )
        for code, probs in per_player.items():
            odds.scorer[code] = _median(probs)
    return odds


def oddsFromCsv(path: Path, bootstrap: dict) -> Odds:
    """Odds typed in by hand: columns `market,name,price[,price_no]`.

    `market` is `anytime` (name = player) or `clean_sheet` (name = team); prices are
    decimal. A fourth column with the opposite price removes the margin exactly.
    """
    odds = Odds(source=str(path))
    with open(path, newline="") as handle:
        for row in csv.DictReader(handle):
            price = float(row["price"])
            no = float(row["price_no"]) if row.get("price_no") else None
            prob = impliedProbability(price, no)
            if row["market"].strip() == "clean_sheet":
                code = teamCode(row["name"], bootstrap)
                if code:
                    odds.clean_sheet[code] = prob
                else:
                    odds.notes.append(f"unknown team: {row['name']}")
            else:
                all_teams = [t["short_name"] for t in bootstrap["teams"]]
                code = matchPlayer(row["name"], all_teams, bootstrap)
                if code:
                    odds.scorer[code] = prob
                else:
                    odds.notes.append(f"unknown player: {row['name']}")
    return odds


def modelScorerProbability(comp: Components, gw: int) -> float | None:
    """P(scores at least once | plays), from the gameweek's xG and xMins."""
    parts = comp.weeks.get(gw)
    if not parts or parts.get("xMins", 0) <= 0:
        return None
    p_app = min(1.0, parts["xMins"] / 70)
    return 1 - math.exp(-parts.get("xG", 0.0) / p_app)


def modelCleanSheet(components: dict[int, Components], gw: int) -> dict[str, float]:
    """Each team's clean-sheet probability: its best xCS / P(60 min)."""
    out: dict[str, float] = {}
    for comp in components.values():
        parts = comp.weeks.get(gw)
        if not parts or parts.get("xMins", 0) < 60:
            continue
        p_60 = min(1.0, parts["xMins"] / 88)
        prob = min(1.0, parts.get("xCS", 0.0) / p_60)
        if prob > out.get(comp.team, 0.0):
            out[comp.team] = prob
    return out


@dataclass
class Lead:
    """Facts from the FPL feed that often explain a disagreement."""

    status: str
    chance: int | None
    news: str
    xmins: float
    penalties: int | None
    corners: int | None
    free_kicks: int | None
    net_transfers: int
    risks: list[str]

    def summary(self) -> str:
        bits = [f"xMins {self.xmins:.0f}"]
        if self.status != "a":
            bits.append(
                f"status {self.status}"
                + (f" ({self.chance}%)" if self.chance is not None else "")
            )
        if self.news:
            bits.append(self.news)
        if self.penalties == 1:
            bits.append("on penalties")
        if self.corners and self.corners <= 2:
            bits.append(f"corners #{self.corners}")
        if self.free_kicks == 1:
            bits.append("direct free kicks")
        bits.append(f"net transfers {self.net_transfers:+,}")
        bits.extend(self.risks)
        return "; ".join(bits)


def leadFor(element: dict, comp: Components | None, gw: int) -> Lead:
    parts = (comp.weeks.get(gw) if comp else None) or {}
    return Lead(
        status=element.get("status", "a"),
        chance=element.get("chance_of_playing_next_round"),
        news=element.get("news") or "",
        xmins=parts.get("xMins", 0.0),
        penalties=element.get("penalties_order"),
        corners=element.get("corners_and_indirect_freekicks_order"),
        free_kicks=element.get("direct_freekicks_order"),
        net_transfers=int(element.get("transfers_in_event", 0))
        - int(element.get("transfers_out_event", 0)),
        risks=[r.get("property", "") for r in element.get("scout_risks") or []],
    )


@dataclass
class Take:
    """One disagreement between the model and a market."""

    kind: str  # 'scorer', 'clean_sheet', 'crowd'
    code: int | None
    name: str
    team: str
    model: float
    market: float
    detail: str
    lead: str
    score: float = 0.0  # crowd takes: rank gap as a share of the price band

    @property
    def gap(self) -> float:
        return self.model - self.market


@dataclass
class MarketReport:
    gw: int
    odds_source: str
    scorer_takes: list[Take]
    clean_sheet_takes: list[Take]
    crowd_takes: list[Take]
    notes: list[str]


def crowdTakes(
    components: dict[int, Components],
    bootstrap: dict,
    gw: int,
    horizon: list[int],
    fade_ownership: float = 8.0,
    top: int = 8,
) -> list[Take]:
    """Players whose model rank differs most from their ownership rank at a similar
    price.

    Ranks are within position and a +/-£1.0m price band; the model's rank uses the
    horizon sum of projections, the crowd's uses `selected_by_percent`. The score is the
    rank gap as a share of the band, so a player the model has first and the crowd has
    last in a band of twenty scores near 1. A "like" must project at least three
    quarters of the band's best (a real option, not the least bad of the fringe); a
    "fade" must be owned by `fade_ownership` percent or more (bench fodder nobody starts
    isn't a take).

    Parameters
    ----------
    components : dict[int, Components]
    bootstrap : dict
    gw : int
        Gameweek, for the lead text.
    horizon : list[int]
        Gameweeks summed for the model's view.
    fade_ownership : float
        Minimum ownership for a fade.
    top : int
        Takes to return in each direction.

    Returns
    -------
    list[Take]
        Positive scores are players the model likes more than the crowd.
    """
    by_code = {e["code"]: e for e in bootstrap["elements"]}
    rows = []
    for comp in components.values():
        element = by_code.get(comp.code)
        if element is None or element.get("status") in ("u", "n"):
            continue
        model = sum(comp.pts(g) for g in horizon)
        if model <= 0:
            continue
        rows.append((comp, element, model, float(element["selected_by_percent"])))
    takes = []
    for comp, element, model, owned in rows:
        band = [
            r
            for r in rows
            if r[0].pos == comp.pos and abs(r[0].price - comp.price) <= 1.0
        ]
        if len(band) < 6:
            continue
        best = max(r[2] for r in band)
        model_rank = sum(1 for r in band if r[2] > model)
        crowd_rank = sum(1 for r in band if r[3] > owned)
        score = (crowd_rank - model_rank) / (len(band) - 1)
        if score > 0 and model < 0.75 * best:
            continue
        if score < 0 and owned < fade_ownership:
            continue
        ep_next = float(element.get("ep_next") or 0)
        takes.append(
            Take(
                kind="crowd",
                code=comp.code,
                name=comp.name,
                team=comp.team,
                model=model_rank + 1,
                market=crowd_rank + 1,
                detail=(
                    f"{comp.pos} £{comp.price:.1f}m, owned {owned:.1f}%, model "
                    f"{model:.1f} pts over GW{horizon[0]}-{horizon[-1]} (rank "
                    f"{model_rank + 1} of {len(band)} in band, "
                    f"crowd rank {crowd_rank + 1}), FPL ep_next {ep_next:.1f}"
                ),
                lead=leadFor(element, comp, gw).summary(),
                score=score,
            )
        )
    takes.sort(key=lambda t: -t.score)
    liked = [t for t in takes if t.score > 0][:top]
    faded = [t for t in takes if t.score < 0][-top:]
    return liked + faded


def marketReport(
    components: dict[int, Components],
    bootstrap: dict,
    gw: int,
    horizon: list[int],
    odds: Odds | None = None,
    watch: list[int] | None = None,
) -> MarketReport:
    """Compare the model with the bookmakers (when odds are given) and with the crowd.

    Parameters
    ----------
    components : dict[int, Components]
    bootstrap : dict
    gw : int
        Gameweek the odds are for.
    horizon : list[int]
        Gameweeks for the crowd comparison.
    odds : Odds, optional
    watch : list[int], optional
        Player codes always listed in the scorer table (the squad and targets), flagged
        or not.

    Returns
    -------
    MarketReport
    """
    by_code = {e["code"]: e for e in bootstrap["elements"]}
    scorer, clean = [], []
    notes = (
        list(odds.notes) if odds else ["no odds source: bookmaker comparison skipped"]
    )
    if odds:
        watch_set = set(watch or [])
        for code, market in odds.scorer.items():
            comp = components.get(code)
            if comp is None:
                continue
            model = modelScorerProbability(comp, gw)
            if model is None:
                continue
            if abs(model - market) >= SCORER_FLAG or code in watch_set:
                scorer.append(
                    Take(
                        "scorer",
                        code,
                        comp.name,
                        comp.team,
                        model,
                        market,
                        f"v {comp.opponents.get(gw, '?')}",
                        leadFor(by_code.get(code, {}), comp, gw).summary(),
                    )
                )
        scorer.sort(key=lambda t: -abs(t.gap))
        model_cs = modelCleanSheet(components, gw)
        for team, market in odds.clean_sheet.items():
            model = model_cs.get(team)
            if model is None:
                continue
            if abs(model - market) >= CLEAN_SHEET_FLAG:
                goals = odds.team_goals.get(team)
                clean.append(
                    Take(
                        "clean_sheet",
                        None,
                        team,
                        team,
                        model,
                        market,
                        f"market expects {goals:.2f} goals for them" if goals else "",
                        "",
                    )
                )
        clean.sort(key=lambda t: -abs(t.gap))
    return MarketReport(
        gw=gw,
        odds_source=odds.source if odds else "",
        scorer_takes=scorer,
        clean_sheet_takes=clean,
        crowd_takes=crowdTakes(components, bootstrap, gw, horizon),
        notes=notes,
    )
