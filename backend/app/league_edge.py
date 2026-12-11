"""Game theory for the mini-league: how a pick plays against the rivals who actually
matter.

Points are the same whoever scores them, but a mini-league is won on the *gap* to each
rival, and a pick changes that gap in two ways. Its mean adds to the gap for everyone.
Its variance adds to the gap's variance against rivals who don't hold it and takes away
from it against rivals who do. Behind, you want variance (differentials); ahead, you
want to cover.

The model behind every number here: the season-end gap to rival r is normal with mean
`gap_r + (my xP - their xP this week)` and variance `this week's gap variance + (weeks
left - 1) x sd_r^2`, where sd_r is the week-to-week standard deviation of (my points -
their points) from the two managers' histories, shrunk to a prior. Utility is either the
expected finishing rank (`sum_r P(ahead of r)`) or the chance of winning (`prod_r
P(ahead of r)`). Each rival's weight is the derivative of that utility, so a rival 150
points away contributes nothing and a rival level with you contributes most.

Two outputs feed the rest of the model:

- `leagueAdjustments`: per player, the points-equivalent of the variance effect of
  starting (and captaining) them, to add to projections in the optimiser. Early in the
  season with 25 weeks of noise ahead these are fractions of a point; they grow as the
  season shortens.
- `simulateSeasonEnd`: a Monte Carlo over this week's scores and the remaining weeks'
  noise, giving expected finishing rank and win chance for each alternative XI and
  captain.

Rivals' squads are the latest public picks (the gameweek in play), so their transfers
for the coming week are not known; the comparison is against where they stand now.
"""

import math
from dataclasses import dataclass, field

import numpy as np

from app.my_team import (
    API_BASE,
    _get_json,
    fetch_bootstrap,
    fetch_picks,
    latest_available_event,
)
from app.projection_sim import Components, drawScores, scoreVariance

FT_CAP = 5
TRANSFER_CHIPS = ("wildcard", "freehit")
PRIOR_GAP_SD = 12.0  # weekly sd of (my points - a rival's), before any history
PRIOR_WEIGHT = 4.0  # weeks of history the prior counts for
OBJECTIVES = ("rank", "win")


@dataclass
class Manager:
    """One league member's state going into the planned gameweek."""

    entry_id: int
    name: str
    team_name: str
    total: int
    multipliers: dict[int, int] = field(default_factory=dict)  # code -> multiplier
    captain: int | None = None
    vice: int | None = None
    chip: str | None = None  # chip active in the picks' gameweek
    chips_left: list[str] = field(default_factory=list)
    free_transfers: int = 1
    bank: int = 0
    value: int = 0
    net_points: dict[int, int] = field(
        default_factory=dict
    )  # event -> points net of hits

    def startersOf(self) -> list[int]:
        return [c for c, m in self.multipliers.items() if m > 0]


@dataclass
class LeagueState:
    league_id: int
    name: str
    event: int  # gameweek the picks are from
    next_event: int  # gameweek being planned
    weeks_left: int  # gameweeks still to play, the planned one included
    me: Manager
    rivals: list[Manager]

    def gap(self, rival: Manager) -> int:
        return self.me.total - rival.total

    def rankNow(self) -> int:
        return 1 + sum(1 for r in self.rivals if r.total > self.me.total)

    def effectiveOwnership(self) -> dict[int, float]:
        """Average multiplier across the rivals (so 1.0 = every rival starts him)."""
        out: dict[int, float] = {}
        for rival in self.rivals:
            for code, mult in rival.multipliers.items():
                out[code] = out.get(code, 0.0) + mult
        return {c: v / max(len(self.rivals), 1) for c, v in out.items()}

    def holders(self, code: int) -> list[str]:
        return [r.name for r in self.rivals if r.multipliers.get(code, 0) > 0]


def reconstructFreeTransfers(
    history: list[dict], chips: dict[int, str], started_event: int, cap: int = FT_CAP
) -> int:
    """Free transfers available for the gameweek after the last one in `history`.

    FPL doesn't publish them, but the rules are deterministic: one is added every week
    up to the cap, each transfer not paid for with a hit uses one, and a Wildcard or
    Free Hit week leaves the count untouched (no use, no addition). Checked against the
    counts the GW12 plan reconstructed by hand for all seven managers.

    Parameters
    ----------
    history : list[dict]
        `current` from the entry's history endpoint.
    chips : dict[int, str]
        Event -> chip name played.
    started_event : int
        The entry's first gameweek (unlimited transfers before it).
    cap : int
        Maximum banked transfers.

    Returns
    -------
    int
    """
    ft = 1
    for week in sorted(history, key=lambda h: h["event"]):
        event = week["event"]
        if event < started_event:
            continue
        if event == started_event:
            ft = 1
            continue
        if chips.get(event) in TRANSFER_CHIPS:
            continue
        free_used = week["event_transfers"] - week["event_transfers_cost"] // 4
        ft = min(cap, max(ft - free_used, 0) + 1)
    return ft


def chipsRemaining(
    used: list[dict], definitions: list[dict], next_event: int
) -> list[str]:
    """Chips still playable from `next_event` on, as 'name (GWa-b)'."""
    out = []
    for chip in definitions:
        if chip["stop_event"] < next_event:
            continue
        window = range(chip["start_event"], chip["stop_event"] + 1)
        if any(u["name"] == chip["name"] and u["event"] in window for u in used):
            continue
        out.append(f"{chip['name']} (GW{chip['start_event']}-{chip['stop_event']})")
    return out


def _manager(
    entry: dict,
    standing: dict,
    history: dict,
    picks: dict | None,
    bootstrap: dict,
    next_event: int,
) -> Manager:
    code_by_element = {e["id"]: e["code"] for e in bootstrap["elements"]}
    chips_used = history.get("chips", [])
    chips_by_event = {c["event"]: c["name"] for c in chips_used}
    manager = Manager(
        entry_id=standing["entry"],
        name=standing["player_name"],
        team_name=standing["entry_name"],
        total=standing["total"],
        chips_left=chipsRemaining(chips_used, bootstrap.get("chips", []), next_event),
        free_transfers=reconstructFreeTransfers(
            history.get("current", []), chips_by_event, entry.get("started_event") or 1
        ),
    )
    previous = None
    for week in sorted(history.get("current", []), key=lambda h: h["event"]):
        total = week["total_points"]
        if previous is not None:
            manager.net_points[week["event"]] = total - previous
        previous = total
    if picks:
        manager.chip = picks.get("active_chip")
        bank = (picks.get("entry_history") or {}).get("bank")
        manager.bank = int(bank or 0)
        manager.value = int((picks.get("entry_history") or {}).get("value") or 0)
        for pick in picks["picks"]:
            code = code_by_element.get(pick["element"])
            if code is None:
                continue
            manager.multipliers[code] = pick["multiplier"]
            if pick["is_captain"]:
                manager.captain = code
            if pick["is_vice_captain"]:
                manager.vice = code
    return manager


def fetchLeagueState(
    entry_id: int, league_id: int, bootstrap: dict | None = None
) -> LeagueState:
    """Everything the league model needs, live from the FPL API.

    Parameters
    ----------
    entry_id : int
        The user's FPL team id.
    league_id : int
        A classic mini-league the entry is in.
    bootstrap : dict, optional
        `bootstrap-static` payload, fetched if not given.

    Returns
    -------
    LeagueState
    """
    bootstrap = bootstrap or fetch_bootstrap()
    event = latest_available_event(bootstrap)
    if event is None:
        raise ValueError("The season hasn't started: no picks are public yet.")
    events = bootstrap["events"]
    next_event = min((e["id"] for e in events if e["id"] > event), default=event)
    weeks_left = len([e for e in events if e["id"] >= next_event])
    standings = _get_json(f"{API_BASE}/leagues-classic/{league_id}/standings/")
    members = standings["standings"]["results"]
    managers = []
    for standing in members:
        eid = standing["entry"]
        entry = _get_json(f"{API_BASE}/entry/{eid}/")
        history = _get_json(f"{API_BASE}/entry/{eid}/history/")
        picks = fetch_picks(eid, event)
        managers.append(
            _manager(entry, standing, history, picks, bootstrap, next_event)
        )
    me = next((m for m in managers if m.entry_id == entry_id), None)
    if me is None:
        raise ValueError(f"Entry {entry_id} is not in league {league_id}.")
    return LeagueState(
        league_id=league_id,
        name=standings["league"]["name"],
        event=event,
        next_event=next_event,
        weeks_left=weeks_left,
        me=me,
        rivals=[m for m in managers if m.entry_id != entry_id],
    )


def weeklyGapSd(me: Manager, rival: Manager, exclude_event: int | None = None) -> float:
    """Standard deviation of (my net points - the rival's) per gameweek, shrunk to a
    prior.

    Parameters
    ----------
    me, rival : Manager
    exclude_event : int, optional
        A gameweek still in play, left out.

    Returns
    -------
    float
    """
    shared = [e for e in me.net_points if e in rival.net_points and e != exclude_event]
    diffs = np.array(
        [me.net_points[e] - rival.net_points[e] for e in shared], dtype=float
    )
    n = len(diffs)
    sample_var = float(diffs.var()) if n > 1 else PRIOR_GAP_SD**2
    var = (n * sample_var + PRIOR_WEIGHT * PRIOR_GAP_SD**2) / (n + PRIOR_WEIGHT)
    return math.sqrt(var)


def _phi(z: float) -> float:
    return math.exp(-0.5 * z * z) / math.sqrt(2 * math.pi)


def _cdf(z: float) -> float:
    return 0.5 * (1 + math.erf(z / math.sqrt(2)))


@dataclass
class RivalWeight:
    """How much one rival matters, and in which direction."""

    rival: Manager
    gap_mean: float  # expected season-end gap, me minus rival
    gap_sd: float
    d_mean: float  # dU / d(gap mean)
    d_var: float  # dU / d(gap variance)
    p_ahead: float


def rivalWeights(
    state: LeagueState,
    xp: dict[int, float],
    var: dict[int, float],
    my_multipliers: dict[int, int],
    objective: str = "rank",
) -> list[RivalWeight]:
    """Marginal utility of a point, and of a unit of variance, against each rival.

    Parameters
    ----------
    state : LeagueState
    xp, var : dict[int, float]
        Each player's projected points and score variance for the planned gameweek.
    my_multipliers : dict[int, int]
        My baseline multipliers for the week (the planned XI and captain).
    objective : str
        'rank' (expected finishing position) or 'win' (chance of first place).

    Returns
    -------
    list[RivalWeight]
    """
    if objective not in OBJECTIVES:
        raise ValueError(f"objective must be one of {OBJECTIVES}")
    rows = []
    for rival in state.rivals:
        codes = set(my_multipliers) | set(rival.multipliers)
        mean = state.gap(rival) + sum(
            (my_multipliers.get(c, 0) - rival.multipliers.get(c, 0)) * xp.get(c, 0.0)
            for c in codes
        )
        week_var = sum(
            (my_multipliers.get(c, 0) - rival.multipliers.get(c, 0)) ** 2
            * var.get(c, 0.0)
            for c in codes
        )
        sd_r = weeklyGapSd(state.me, rival, exclude_event=state.event)
        total_var = week_var + max(state.weeks_left - 1, 0) * sd_r**2
        sd = math.sqrt(max(total_var, 1e-9))
        z = mean / sd
        rows.append(
            RivalWeight(
                rival, mean, sd, _phi(z) / sd, -_phi(z) * z / (2 * sd * sd), _cdf(z)
            )
        )
    if objective == "win":
        for row in rows:
            others = math.prod(o.p_ahead for o in rows if o is not row)
            row.d_mean *= others
            row.d_var *= others
    return rows


@dataclass
class Adjustment:
    """Points-equivalent league value of a player beyond his projection."""

    start: float  # for starting him (first multiplier unit)
    captain: float  # for the captain's extra unit on top of starting
    league_eo: float  # rivals' average multiplier


def leagueAdjustments(
    state: LeagueState,
    xp: dict[int, float],
    var: dict[int, float],
    my_multipliers: dict[int, int],
    codes: list[int],
    objective: str = "rank",
) -> dict[int, Adjustment]:
    """Variance-aware adjustment to add to each player's projection.

    Starting player p adds `var_p x (1 - 2 m_rp)` to the gap variance against rival r
    (m_rp is the rival's multiplier on p); the captain's extra unit adds `var_p x (3 - 2
    m_rp)`. Each is weighted by the rival's dU/d(variance) and converted to points by
    dividing by the summed dU/d(mean), the value of one point of mine.

    Parameters
    ----------
    state : LeagueState
    xp, var : dict[int, float]
        Projected points and score variance for the gameweek.
    my_multipliers : dict[int, int]
        Baseline XI for the rivals' weights.
    codes : list[int]
        Players to score.
    objective : str
        'rank' or 'win'.

    Returns
    -------
    dict[int, Adjustment]
    """
    weights = rivalWeights(state, xp, var, my_multipliers, objective)
    # One notional rival level with you is added to the value of a point, so that points
    # keep their worth (overall rank, pride) when no real rival is within reach, instead
    # of the variance term blowing up against a vanishing denominator.
    typical_sd = (
        sum(w.gap_sd for w in weights) / max(len(weights), 1)
        if weights
        else PRIOR_GAP_SD
    )
    scale = sum(w.d_mean for w in weights) + _phi(0.0) / max(typical_sd, 1e-9)
    out = {}
    eo = state.effectiveOwnership()
    for code in codes:
        v = var.get(code, 0.0)
        start = sum(
            w.d_var * v * (1 - 2 * w.rival.multipliers.get(code, 0)) for w in weights
        )
        captain = sum(
            w.d_var * v * (3 - 2 * w.rival.multipliers.get(code, 0)) for w in weights
        )
        start, captain = start / scale, captain / scale
        out[code] = Adjustment(start, captain, eo.get(code, 0.0))
    return out


@dataclass
class Outcome:
    """Monte Carlo result for one alternative."""

    name: str
    week_points: float
    expected_rank: float
    p_first: float
    p_top3: float
    p_ahead: dict[str, float]  # rival name -> chance of finishing ahead of them


def simulateSeasonEnd(
    state: LeagueState,
    components: dict[int, Components],
    alternatives: dict[str, dict[int, int]],
    draws: int = 20000,
    seed: int = 0,
) -> list[Outcome]:
    """Season-end rank distribution for each alternative set of my multipliers.

    The same draws are used for every alternative, so differences between them are
    paired. This week's scores come from `projection_sim.drawScores` (players
    independent); later weeks are normal noise per rival at the historical gap sd.

    Parameters
    ----------
    state : LeagueState
    components : dict[int, Components]
        FPL Review projections for the planned gameweek.
    alternatives : dict[str, dict[int, int]]
        Name -> my multipliers (code -> 0/1/2/3).
    draws : int
    seed : int

    Returns
    -------
    list[Outcome]
    """
    rng = np.random.default_rng(seed)
    codes = sorted(
        {c for alt in alternatives.values() for c in alt}
        | {c for r in state.rivals for c in r.multipliers}
    )
    index = {c: i for i, c in enumerate(codes)}
    scores = drawScores(components, codes, state.next_event, draws, rng)
    future_weeks = max(state.weeks_left - 1, 0)
    rival_totals = []
    for rival in state.rivals:
        mult = np.zeros(len(codes))
        for code, m in rival.multipliers.items():
            mult[index[code]] = m
        noise = rng.normal(
            0.0,
            weeklyGapSd(state.me, rival, state.event) * math.sqrt(future_weeks),
            draws,
        )
        rival_totals.append(rival.total + mult @ scores + noise)
    rival_totals = np.array(rival_totals)  # rivals x draws
    out = []
    for name, mults in alternatives.items():
        mult = np.zeros(len(codes))
        for code, m in mults.items():
            mult[index[code]] = m
        mine = state.me.total + mult @ scores
        behind = (rival_totals > mine).sum(axis=0)
        ahead = rival_totals < mine
        out.append(
            Outcome(
                name=name,
                week_points=float((mult @ scores).mean()),
                expected_rank=float(1 + behind.mean()),
                p_first=float((behind == 0).mean()),
                p_top3=float((behind <= 2).mean()),
                p_ahead={
                    r.name: float(ahead[i].mean()) for i, r in enumerate(state.rivals)
                },
            )
        )
    return out


def captainAlternatives(
    lineup: list[int], captain: int, xp: dict[int, float], top: int = 4
) -> dict[str, dict[int, int]]:
    """The planned XI with each of the `top` projected starters as captain."""
    ranked = sorted(lineup, key=lambda c: -xp.get(c, 0.0))
    picks = list(dict.fromkeys([captain] + ranked[:top]))
    return {str(c): {**{p: 1 for p in lineup}, c: 2} for c in picks}


def componentsFor(
    components: dict[int, Components], codes: list[int], gw: int, draws: int = 4000
) -> tuple[dict[int, float], dict[int, float]]:
    """Projected points and score variance for a gameweek, for the given players."""
    xp = {c: components[c].pts(gw) for c in codes if c in components}
    var = scoreVariance(components, [c for c in codes if c in components], gw, draws)
    return xp, var
