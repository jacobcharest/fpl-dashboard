"""Multi-week transfer planner: a mixed-integer program over the projection horizon.

Given a squad, its purchase prices and the bank, plus per-gameweek projections, the solver picks
for every week of the horizon which players to hold, which to buy and sell, the starting XI, the
captain and (optionally) which week to play a chip, maximising discounted projected points.

Decisions it understands, and the rules behind them:

- **Transfers.** Each week starts with a number of free transfers; unused ones roll over, capped
  at `ft_cap` (5 under the 2024/25+ rules). Every transfer beyond the free ones costs `hit_cost`.
- **Carry value.** A banked transfer is worth something in itself: next week's projections will
  have moved, and a spare move covers an injury without a hit. `ft_values` gives the marginal
  value of the 2nd, 3rd, ... banked transfer, so a move must beat *rolling* by that margin rather
  than by any fraction of a point. Set it to zeros for the plain "maximise projections" solve.
- **Discount.** Week w is weighted `discount ** w`, both for how much later projections drift
  and because the plan is re-solved every week, so later weeks matter mainly through this week's
  move.
- **Bench.** Bench players count at `bench_weight` of their projection (an auto-sub chance),
  fully in a Bench Boost week.
- **Chips.** Bench Boost and Triple Captain can be pinned to a week or left to the solver;
  Wildcard makes a week's transfers free and keeps the bank of free transfers intact. Free Hit is
  not modelled (its squad reverts, which needs a second squad track).
- **Upside.** An optional per-player-week "points above a haul" term, weighted by
  `upside_weight`, so the plan can favour ceilings as well as averages (see
  scripts/simulate_upside.py).
- **League.** An optional per-player-week adjustment for how a start (and the captaincy)
  changes the variance of the gap to each mini-league rival, in points, weighted by
  `league_weight` (see app/league_edge.py). Differentials score when chasing, template cover
  when leading.
- **Budget and prices.** Selling an existing player raises FPL's selling price (half of any
  rise, see prices.selling_price). Each player carries an expected price change (from FPL
  Review's price progress, see `expected_change`), applied once, after this week's transfers:
  so this week's moves are at today's prices, later ones at the moved prices, and selling prices
  follow. A player bought inside the horizon is assumed to sell at the moved price (the
  half-rise rule is skipped for him, a 0.05 error at most).
- **Team value.** The bank plus the squad's selling prices at the end of the horizon count at
  `money_value` points per £1m (discounted like the last week). Without it money in the bank is
  worth nothing, so a sale before a fall or a buy before a rise would never be preferred; with it
  £0.1m is worth about 0.1-0.2 pts, a tiebreak rather than a reason to move.

The pool is trimmed to the squad plus the best projected players per position, which keeps the
model small enough for CBC/HiGHS to solve in seconds.
"""

from dataclasses import dataclass, field

import pulp

POSITIONS = ("GK", "DEF", "MID", "FWD")
SQUAD_SIZE = {"GK": 2, "DEF": 5, "MID": 5, "FWD": 3}
LINEUP_MIN = {"GK": 1, "DEF": 3, "MID": 2, "FWD": 1}
LINEUP_MAX = {"GK": 1, "DEF": 5, "MID": 5, "FWD": 3}
MAX_PER_TEAM = 3
SQUAD_SIZE_TOTAL = 15  # most transfers (and so hits) possible in a week
AUTO = "auto"  # chip setting: let the solver choose the week


@dataclass
class Player:
    code: int
    name: str
    team: str
    pos: str
    price: int  # tenths of a million, as the FPL API stores it
    xp: dict[int, float] = field(default_factory=dict)  # gameweek -> projected points
    upside: dict[int, float] = field(default_factory=dict)  # gameweek -> points above a haul
    xmins: dict[int, float] = field(default_factory=dict)  # gameweek -> expected minutes
    # Expected price change before next week, in tenths (so -1.0 = a certain £0.1m fall).
    expected_change: float = 0.0
    price_progress: float | None = None  # FPL Review's -1000..1000, for the timing note
    # League adjustments (app/league_edge.py): points-equivalent of the variance a start or
    # the captain's extra unit adds against the rivals who matter, per gameweek.
    league_start: dict[int, float] = field(default_factory=dict)
    league_captain: dict[int, float] = field(default_factory=dict)


def expected_change(price_progress: float | None) -> float:
    """Expected move in tenths from FPL Review's progress towards the next change.

    Progress is read as a probability: a player 44% of the way to a rise is given a 44% chance of
    rising £0.1m before next week, one past 100% a certain move. Crude, and biased low for
    players who keep trending, but the signal is only ever worth a tiebreak.
    """
    if price_progress is None:
        return 0.0
    return max(-1.0, min(1.0, price_progress / 1000))


@dataclass
class Squad:
    codes: list[int]
    purchase: dict[int, int]  # code -> price paid, tenths; missing = current price
    bank: int  # tenths
    free_transfers: int = 1


@dataclass
class Settings:
    gameweeks: list[int]
    discount: float = 0.9
    bench_weight: float = 0.1
    hit_cost: float = 4.0
    ft_cap: int = 5
    # Marginal value of holding a 2nd, 3rd, 4th, 5th free transfer into next week.
    ft_values: tuple[float, ...] = (2.0, 1.25, 0.75, 0.25)
    upside_weight: float = 0.0
    league_weight: float = 1.0  # weight of Player.league_start / league_captain
    money_value: float = 1.5  # points per £1m of team value at the end of the horizon
    price_moves: bool = True  # apply each player's expected_change from week 2 on
    bench_boost: int | str | None = None  # gameweek, AUTO, or None (not in window)
    triple_captain: int | str | None = None
    wildcard: int | None = None
    max_transfers: dict[int, int] = field(default_factory=dict)  # gameweek -> cap
    force_in: dict[int, list[int]] = field(default_factory=dict)  # gameweek -> codes held from then on
    force_out: dict[int, list[int]] = field(default_factory=dict)  # gameweek -> codes gone from then on
    banned: list[int] = field(default_factory=list)
    include: list[int] = field(default_factory=list)  # codes added to the pool, not forced
    pool_per_position: int = 40
    time_limit: int = 120  # seconds


@dataclass
class WeekPlan:
    gameweek: int
    transfers_in: list[Player]
    transfers_out: list[Player]
    hits: int
    free_transfers_after: int
    lineup: list[Player]
    bench: list[Player]
    captain: Player
    chip: str | None
    bank: int
    projected: float  # expected points this week, chips and hits applied
    team_value: int  # bank + selling prices of the 15, tenths, at that week's prices


@dataclass
class Plan:
    weeks: list[WeekPlan]
    objective: float
    team_value_points: float  # the part of the objective that is end-of-horizon team value
    status: str


def build_pool(players: list[Player], squad: Squad, settings: Settings) -> list[Player]:
    """The squad, plus the top `pool_per_position` by horizon projection in each position."""
    held = set(squad.codes)
    out = [p for p in players if p.code in held]
    for pos in POSITIONS:
        ranked = sorted(
            (p for p in players if p.pos == pos and p.code not in held and p.code not in settings.banned),
            key=lambda p: -sum(p.xp.get(gw, 0.0) for gw in settings.gameweeks),
        )
        out.extend(ranked[: settings.pool_per_position])
    forced = {c for codes in settings.force_in.values() for c in codes}
    forced |= {c for c in settings.include if c not in settings.banned}
    have = {p.code for p in out}
    out.extend(p for p in players if p.code in forced and p.code not in have)
    return out


def _vars(name: str, keys, **kw) -> dict:
    """{key: LpVariable} over a key list, without LpVariable.dicts (dropped in PuLP 4)."""
    return {k: pulp.LpVariable(f"{name}_{k}", **kw) for k in keys}


def _vars2(name: str, outer, inner, **kw) -> dict:
    return {a: {b: pulp.LpVariable(f"{name}_{a}_{b}", **kw) for b in inner} for a in outer}


def _chip_weeks(setting, gameweeks: list[int]) -> list[int]:
    if setting == AUTO:
        return list(gameweeks)
    return [setting] if setting in gameweeks else []


def solve(players: list[Player], squad: Squad, settings: Settings) -> Plan:
    """Solve the plan.

    Parameters
    ----------
    players : list[Player]
        Every player with projections, at current prices.
    squad : Squad
        The squad going into the first gameweek of the horizon.
    settings : Settings
        Horizon and objective weights.

    Returns
    -------
    Plan
        Per-week transfers, XI, captain and chip, plus the objective value.
    """
    gws = settings.gameweeks
    pool = build_pool(players, squad, settings)
    by_code = {p.code: p for p in pool}
    missing = [c for c in squad.codes if c not in by_code]
    if missing:
        raise ValueError(f"No projections for squad players {missing}")
    codes = list(by_code)
    held = set(squad.codes)

    def price_at(p: Player, i: int) -> float:
        return p.price + (p.expected_change if settings.price_moves and i > 0 else 0.0)

    def sell_value(p: Player, i: int) -> float:
        now = price_at(p, i)
        if p.code not in squad.purchase:
            return now
        paid = squad.purchase[p.code]
        return paid + (now - paid) / 2 if now >= paid else now

    m = pulp.LpProblem("transfer_plan", pulp.LpMaximize)
    B = pulp.LpBinary
    sq = _vars2("squad", codes, gws, cat=B)
    st = _vars2("start", codes, gws, cat=B)
    cap = _vars2("captain", codes, gws, cat=B)
    buy = _vars2("buy", codes, gws, cat=B)
    sell = _vars2("sell", codes, gws, cat=B)
    hits = _vars("hits", gws, lowBound=0, cat=pulp.LpInteger)
    paying = _vars("paying", gws, cat=pulp.LpBinary)  # 1 when transfers exceed the free ones
    # Free transfers available at the start of each week, and after the week's transfers.
    ft = _vars("ft", gws, lowBound=1, upBound=settings.ft_cap, cat=pulp.LpInteger)
    ft_after = _vars("ft_after", gws, lowBound=0, cat=pulp.LpInteger)
    ft_next = _vars("ft_next", gws, lowBound=1, upBound=settings.ft_cap, cat=pulp.LpInteger)
    bank = _vars("bank", gws, lowBound=0)
    # Carry value: z[k][w] fills the k-th slot of next week's bank beyond the first transfer.
    # Values decrease with k, so the LP fills them in order without needing binaries.
    slots = list(range(len(settings.ft_values)))
    z = _vars2("carry", slots, gws, lowBound=0, upBound=1)

    bb_weeks = _chip_weeks(settings.bench_boost, gws)
    tc_weeks = _chip_weeks(settings.triple_captain, gws)
    bb = _vars("bboost", gws, cat=B)
    tc = _vars("tcap", gws, cat=B)
    bb_pts = _vars2("bb_pts", codes, gws, lowBound=0, upBound=1)
    tc_pts = _vars2("tc_pts", codes, gws, lowBound=0, upBound=1)
    for w in gws:
        if w not in bb_weeks:
            m += bb[w] == 0
        if w not in tc_weeks:
            m += tc[w] == 0
    if settings.bench_boost == AUTO:
        m += pulp.lpSum(bb[w] for w in gws) <= 1
    elif bb_weeks:
        m += bb[bb_weeks[0]] == 1
    if settings.triple_captain == AUTO:
        m += pulp.lpSum(tc[w] for w in gws) <= 1
    elif tc_weeks:
        m += tc[tc_weeks[0]] == 1

    objective = []
    prev_sq = {c: (1 if c in held else 0) for c in codes}
    prev_bank = squad.bank
    for i, w in enumerate(gws):
        weight = settings.discount**i
        # Squad evolution.
        for c in codes:
            m += sq[c][w] == prev_sq[c] + buy[c][w] - sell[c][w]
            m += buy[c][w] + sell[c][w] <= 1
            m += sell[c][w] <= prev_sq[c]
            m += buy[c][w] <= 1 - prev_sq[c]
            m += st[c][w] <= sq[c][w]
            m += cap[c][w] <= st[c][w]
            m += bb_pts[c][w] <= bb[w]
            m += bb_pts[c][w] <= sq[c][w] - st[c][w]
            m += tc_pts[c][w] <= tc[w]
            m += tc_pts[c][w] <= cap[c][w]
        for c in settings.banned:
            if c in by_code:
                m += sq[c][w] == 0
        for gw, forced in settings.force_in.items():
            if w >= gw:
                for c in forced:
                    m += sq[c][w] == 1
        for gw, forced in settings.force_out.items():
            if w >= gw:
                for c in forced:
                    if c in by_code:
                        m += sq[c][w] == 0
        # Squad shape.
        m += pulp.lpSum(sq[c][w] for c in codes) == 15
        m += pulp.lpSum(st[c][w] for c in codes) == 11
        m += pulp.lpSum(cap[c][w] for c in codes) == 1
        for pos in POSITIONS:
            in_pos = [c for c in codes if by_code[c].pos == pos]
            m += pulp.lpSum(sq[c][w] for c in in_pos) == SQUAD_SIZE[pos]
            m += pulp.lpSum(st[c][w] for c in in_pos) >= LINEUP_MIN[pos]
            m += pulp.lpSum(st[c][w] for c in in_pos) <= LINEUP_MAX[pos]
        for team in {by_code[c].team for c in codes}:
            m += pulp.lpSum(sq[c][w] for c in codes if by_code[c].team == team) <= MAX_PER_TEAM
        # Transfers, hits and the rolling bank of free transfers.
        n_transfers = pulp.lpSum(buy[c][w] for c in codes)
        if w in settings.max_transfers:
            m += n_transfers <= settings.max_transfers[w]
        if i == 0:
            m += ft[w] == min(max(squad.free_transfers, 1), settings.ft_cap)
        else:
            m += ft[w] == ft_next[gws[i - 1]]
        if w == settings.wildcard:
            m += hits[w] == 0
            m += ft_after[w] == ft[w]
        else:
            # hits == max(0, transfers - ft): without the upper bounds the solver could pay a
            # hit it doesn't owe to keep a free transfer banked for its carry value.
            m += hits[w] >= n_transfers - ft[w]
            m += hits[w] <= n_transfers - ft[w] + settings.ft_cap * (1 - paying[w])
            m += hits[w] <= 15 * paying[w]
            m += ft_after[w] == ft[w] - n_transfers + hits[w]
            # Free transfers are used before any hit, so a week either pays no hit or ends
            # with none left. Without this the carry value could buy a banked transfer with
            # a hit, which FPL doesn't allow.
            no_hit = pulp.LpVariable(f"no_hit_{w}", cat=B)
            m += hits[w] <= SQUAD_SIZE_TOTAL * (1 - no_hit)
            m += ft_after[w] <= settings.ft_cap * no_hit
        m += ft_next[w] <= ft_after[w] + 1
        m += pulp.lpSum(z[k][w] for k in slots) <= ft_next[w] - 1
        # Money.
        m += bank[w] == prev_bank + pulp.lpSum(
            sell_value(by_code[c], i) * sell[c][w] - price_at(by_code[c], i) * buy[c][w] for c in codes
        )
        # Points.
        week_pts = []
        for c in codes:
            p = by_code[c]
            xp = p.xp.get(w, 0.0)
            up = settings.upside_weight * p.upside.get(w, 0.0)
            lg_start = settings.league_weight * p.league_start.get(w, 0.0)
            lg_cap = settings.league_weight * p.league_captain.get(w, 0.0)
            week_pts.append(
                (xp + up + lg_start) * st[c][w]
                + (xp + up + lg_cap) * cap[c][w]
                + xp * tc_pts[c][w]
                + settings.bench_weight * xp * (sq[c][w] - st[c][w])
                + (1 - settings.bench_weight) * xp * bb_pts[c][w]
            )
        objective.append(
            weight * (pulp.lpSum(week_pts) - settings.hit_cost * hits[w]
                      + pulp.lpSum(settings.ft_values[k] * z[k][w] for k in slots))
        )
        prev_sq = {c: sq[c][w] for c in codes}
        prev_bank = bank[w]

    last, last_i = gws[-1], len(gws) - 1
    team_value_end = bank[last] + pulp.lpSum(sell_value(by_code[c], last_i) * sq[c][last] for c in codes)
    objective.append(settings.discount**last_i * settings.money_value / 10 * team_value_end)
    m += pulp.lpSum(objective)
    solver = _solver(settings.time_limit)
    m.solve(solver)
    status = pulp.LpStatus[m.status]
    if status not in ("Optimal", "Not Solved"):
        raise RuntimeError(f"Solver finished with status {status}")

    def on(var) -> bool:
        return var.value() is not None and var.value() > 0.5

    weeks = []
    for i, w in enumerate(gws):
        lineup = [by_code[c] for c in codes if on(st[c][w])]
        bench = [by_code[c] for c in codes if on(sq[c][w]) and not on(st[c][w])]
        captain = next(by_code[c] for c in codes if on(cap[c][w]))
        chip = "wildcard" if w == settings.wildcard else "bboost" if on(bb[w]) else "3xc" if on(tc[w]) else None
        n_hits = int(round(hits[w].value() or 0))
        pts = sum(p.xp.get(w, 0.0) for p in lineup) + captain.xp.get(w, 0.0)
        if chip == "3xc":
            pts += captain.xp.get(w, 0.0)
        if chip == "bboost":
            pts += sum(p.xp.get(w, 0.0) for p in bench)
        weeks.append(
            WeekPlan(
                gameweek=w,
                transfers_in=[by_code[c] for c in codes if on(buy[c][w])],
                transfers_out=[by_code[c] for c in codes if on(sell[c][w])],
                hits=n_hits,
                free_transfers_after=int(round(ft_next[w].value())),
                lineup=sorted(lineup, key=lambda p: (POSITIONS.index(p.pos), -p.xp.get(w, 0.0))),
                bench=sorted(bench, key=lambda p: (p.pos != "GK", -p.xp.get(w, 0.0))),
                captain=captain,
                chip=chip,
                bank=int(round(bank[w].value())),
                projected=pts - settings.hit_cost * n_hits,
                team_value=int(round(bank[w].value() + sum(sell_value(p, i) for p in lineup + bench))),
            )
        )
    tv_points = settings.discount**last_i * settings.money_value / 10 * pulp.value(team_value_end)
    return Plan(weeks=weeks, objective=pulp.value(m.objective), team_value_points=tv_points, status=status)


def plan_points(plan: Plan, settings: Settings, xp_of) -> float:
    """Discounted projected points of a fixed plan under another set of projections.

    The squad, XI, captain and chips stay as solved; only the points are re-read, so two
    plans can be compared under a model neither was solved with.

    Parameters
    ----------
    plan : Plan
        A solved plan.
    settings : Settings
        The settings it was solved with (discount, bench weight).
    xp_of : callable
        ``xp_of(player, gameweek) -> float``.

    Returns
    -------
    float
        Points only: hits, carry value, upside and team value are left out.
    """
    total = 0.0
    for i, wk in enumerate(plan.weeks):
        w = wk.gameweek
        pts = sum(xp_of(p, w) for p in wk.lineup) + xp_of(wk.captain, w)
        if wk.chip == "3xc":
            pts += xp_of(wk.captain, w)
        bench_w = 1.0 if wk.chip == "bboost" else settings.bench_weight
        pts += bench_w * sum(xp_of(p, w) for p in wk.bench)
        total += settings.discount**i * pts
    return total


def _solver(time_limit: int):
    """CBC ships with PuLP's wheels; HiGHS is the fallback when it doesn't (e.g. some ARM builds)."""
    cbc = pulp.PULP_CBC_CMD(msg=False, timeLimit=time_limit)
    if cbc.available():
        return cbc
    highs = pulp.HiGHS(msg=False, timeLimit=time_limit)
    if highs.available():
        return highs
    raise RuntimeError("No MIP solver found: reinstall PuLP (bundles CBC) or pip install highspy")
