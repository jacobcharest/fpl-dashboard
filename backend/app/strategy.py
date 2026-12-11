"""Strategy: chip timing around blanks and doubles, price moves, and how many transfers
to roll.

The optimiser already prices a banked transfer and a chip played inside its six-week
horizon. What it can't see is the calendar beyond that horizon, and that is where chips
are won or lost: the second-half chips (Wildcard, Free Hit, Bench Boost, Triple Captain
from GW20) are worth most in the double gameweeks that cup postponements create, usually
from GW28 on, and a Free Hit is worth most in the blank that precedes them. So this
module reads the fixture list for blanks (teams with no fixture) and doubles (two),
values each chip this week against what a double would offer, and says hold or play.

Prices come from two signals that are printed side by side: FPL's own
`price_change_percent` and three-night `price_change_projections` (new in the 2026/27
API) and FPL Review's `price_progress`. Transfer rolling is a trajectory: the free
transfers each week of the plan given the moves it makes, with the weeks where rolling
would waste one (at the cap) flagged.
"""

from dataclasses import dataclass, field
from datetime import datetime

from app.projection_sim import Components

FT_CAP = 5
BENCH_BOOST_PLAY = (
    14.0  # bench xP in a single gameweek that makes a Bench Boost worth playing
)
TRIPLE_CAPTAIN_PLAY = 8.0  # captain xP that makes a Triple Captain worth playing now
DOUBLE_MULTIPLIER = (
    1.8  # what a double gameweek typically does to a player's single-week xP
)
TYPICAL_FIRST_DOUBLE = 28  # cup postponements usually create doubles from here on


@dataclass
class FixtureCalendar:
    """Fixtures per team per gameweek; unscheduled fixtures are counted apart."""

    counts: dict[int, dict[str, int]]
    unscheduled: int
    teams: list[str]

    def blanks(self, event: int) -> list[str]:
        week = self.counts.get(event, {})
        return [t for t in self.teams if week.get(t, 0) == 0]

    def doubles(self, event: int) -> list[str]:
        week = self.counts.get(event, {})
        return [t for t in self.teams if week.get(t, 0) >= 2]

    def specials(self, from_event: int) -> list[tuple[int, str, list[str]]]:
        """(gameweek, kind, teams) for every blank or double from `from_event` on."""
        out = []
        for event in sorted(e for e in self.counts if e >= from_event):
            blanks, doubles = self.blanks(event), self.doubles(event)
            if blanks:
                out.append((event, "blank", blanks))
            if doubles:
                out.append((event, "double", doubles))
        return out


def fixtureCalendar(fixtures: list[dict], bootstrap: dict) -> FixtureCalendar:
    """Count each team's fixtures per gameweek.

    Parameters
    ----------
    fixtures : list[dict]
        The full `/api/fixtures/` list.
    bootstrap : dict
        `bootstrap-static`, for team names and the list of gameweeks.

    Returns
    -------
    FixtureCalendar
    """
    short = {t["id"]: t["short_name"] for t in bootstrap["teams"]}
    counts = {e["id"]: {} for e in bootstrap["events"]}
    unscheduled = 0
    for fixture in fixtures:
        event = fixture.get("event")
        if event is None:
            unscheduled += 1
            continue
        for side in ("team_h", "team_a"):
            team = short[fixture[side]]
            counts[event][team] = counts[event].get(team, 0) + 1
    return FixtureCalendar(counts, unscheduled, sorted(short.values()))


@dataclass
class ChipAdvice:
    chip: str
    window: str
    verdict: str  # 'play', 'hold', 'unavailable', 'expiring'
    value_now: float | None
    reason: str


def _chipName(label: str) -> tuple[str, int, int]:
    """'bboost (GW20-38)' -> ('bboost', 20, 38)."""
    name, _, window = label.partition(" (GW")
    start, _, stop = window.rstrip(")").partition("-")
    return name, int(start), int(stop)


def chipAdvice(
    chips_left: list[str],
    calendar: FixtureCalendar,
    components: dict[int, Components],
    squad: list[int],
    lineup: list[int],
    captain: int | None,
    next_event: int,
    last_event: int = 38,
) -> list[ChipAdvice]:
    """Hold or play, for every chip still in hand.

    Parameters
    ----------
    chips_left : list[str]
        From `league_edge.chipsRemaining`, e.g. 'bboost (GW20-38)'.
    calendar : FixtureCalendar
    components : dict[int, Components]
        Projections for `next_event`.
    squad, lineup : list[int]
        The 15 and the planned XI (codes).
    captain : int, optional
        Planned captain.
    next_event : int
        Gameweek being planned.
    last_event : int
        Final gameweek of the season.

    Returns
    -------
    list[ChipAdvice]
    """
    bench = [c for c in squad if c not in lineup]
    bench_xp = sum(components[c].pts(next_event) for c in bench if c in components)
    cap_xp = components[captain].pts(next_event) if captain in components else 0.0
    best_xi = max(
        (components[c].pts(next_event) for c in lineup if c in components), default=0.0
    )
    specials = calendar.specials(next_event)
    doubles = [(e, teams) for e, kind, teams in specials if kind == "double"]
    blanks = [(e, teams) for e, kind, teams in specials if kind == "blank"]
    out = []
    for label in chips_left:
        name, start, stop = _chipName(label)
        window = f"GW{start}-{stop}"
        weeks_left_in_window = max(
            0, min(stop, last_event) - max(next_event, start) + 1
        )
        if next_event < start:
            out.append(
                ChipAdvice(name, window, "unavailable", None, f"opens at GW{start}")
            )
            continue
        if name == "bboost":
            value = bench_xp
            if doubles:
                event, teams = max(doubles, key=lambda d: len(d[1]))
                reason = (
                    f"bench projects {value:.1f} this week; the double in GW{event} "
                    f"({len(teams)} teams twice) is the target, with a Wildcard the "
                    f"week before "
                    f"to fill the bench with doublers"
                )
                verdict = (
                    "play"
                    if value >= BENCH_BOOST_PLAY and event != next_event
                    else "hold"
                )
            else:
                reason = (
                    f"bench projects {value:.1f} this week; play from "
                    f"{BENCH_BOOST_PLAY:.0f}. No double on the calendar yet "
                    f"({calendar.unscheduled} fixtures unscheduled); "
                    f"they usually appear from GW{TYPICAL_FIRST_DOUBLE}"
                )
                verdict = "play" if value >= BENCH_BOOST_PLAY else "hold"
        elif name == "3xc":
            value = cap_xp or best_xi
            double_value = value * DOUBLE_MULTIPLIER
            if doubles:
                event, teams = doubles[0]
                reason = (
                    f"captain projects {value:.1f} this week (a premium doubling in "
                    f"GW{event} would be about {double_value:.1f}); play from "
                    f"{TRIPLE_CAPTAIN_PLAY:.0f}"
                )
            else:
                reason = (
                    f"captain projects {value:.1f} this week; play from "
                    f"{TRIPLE_CAPTAIN_PLAY:.0f} "
                    f"in a single week, or hold for a double (about {double_value:.1f})"
                )
            verdict = "play" if value >= TRIPLE_CAPTAIN_PLAY else "hold"
        elif name == "freehit":
            value = None
            if blanks:
                event, teams = max(blanks, key=lambda b: len(b[1]))
                reason = (
                    f"blank in GW{event}: {len(teams)} teams without a fixture "
                    f"({', '.join(teams)})"
                )
                verdict = "play" if event == next_event else "hold"
            elif doubles:
                event, teams = max(doubles, key=lambda d: len(d[1]))
                reason = (
                    f"no blank scheduled; the GW{event} double is the fallback target"
                )
                verdict = "hold"
            else:
                reason = (
                    "no blank or double scheduled yet; hold for the first blank, or an "
                    "injury pile-up"
                )
                verdict = "hold"
        else:  # wildcard
            value = None
            flagged = [
                components[c].name
                for c in squad
                if c in components
                and components[c].weeks.get(next_event, {}).get("xMins", 0) < 45
            ]
            if doubles:
                event, _ = doubles[0]
                reason = (
                    f"aim for GW{event - 1}, the week before the first double, to set "
                    f"up the Bench Boost; {len(flagged)} of the 15 project under 45 "
                    f"minutes now"
                )
            else:
                reason = (
                    f"hold until the doubles are scheduled unless the squad breaks: "
                    f"{len(flagged)} of the 15 project under 45 minutes now"
                    + (f" ({', '.join(flagged)})" if flagged else "")
                )
            verdict = "play" if len(flagged) >= 4 else "hold"
        if verdict == "hold" and weeks_left_in_window <= 3:
            verdict = "expiring"
            reason += f"; only {weeks_left_in_window} deadline(s) left to use it"
        out.append(ChipAdvice(name, window, verdict, value, reason))
    return out


@dataclass
class PriceAlert:
    code: int
    name: str
    team: str
    price: float
    direction: str  # 'rise' or 'fall'
    when: str  # 'tonight' or 'within 3 nights'
    fpl_percent: float
    fpl_likelihood: int
    fplr_progress: float | None
    held: bool
    target: bool
    action: str


def _projectedMove(element: dict) -> tuple[str, str, float, int] | None:
    """(direction, when, percent, likelihood) from FPL's three-night projection."""
    projections = element.get("price_change_projections") or []
    for night in projections:
        pct = float(night.get("projected_percent") or 0)
        likelihood = int(night.get("likelihood") or 0)
        if pct >= 100 or likelihood >= 4:
            return (
                "rise",
                "tonight" if night["offset"] == 0 else "within 3 nights",
                pct,
                likelihood,
            )
        if pct <= -100 or likelihood <= -4:
            return (
                "fall",
                "tonight" if night["offset"] == 0 else "within 3 nights",
                pct,
                likelihood,
            )
    return None


def priceWatch(
    bootstrap: dict,
    components: dict[int, Components],
    squad: list[int],
    targets: list[int],
    purchase: dict[int, int] | None = None,
) -> list[PriceAlert]:
    """Players in the squad or on the shortlist with a price change in the next three
    nights.

    Parameters
    ----------
    bootstrap : dict
    components : dict[int, Components]
        For FPL Review's `price_progress`, shown beside FPL's own signal.
    squad : list[int]
        Held codes.
    targets : list[int]
        Codes the plan buys, this week or later.
    purchase : dict[int, int], optional
        Code -> price paid in tenths, to say what a fall costs in selling value.

    Returns
    -------
    list[PriceAlert]
    """
    purchase = purchase or {}
    watch = set(squad) | set(targets)
    out = []
    for element in bootstrap["elements"]:
        code = element["code"]
        if code not in watch:
            continue
        move = _projectedMove(element)
        if move is None:
            continue
        direction, when, pct, likelihood = move
        comp = components.get(code)
        held, target = code in squad, code in targets
        now = element["now_cost"]
        if held and direction == "fall":
            paid = purchase.get(code, now)
            cost = (
                "£0.1m of selling value"
                if now <= paid
                else "£0.05m of selling value (half the fall)"
            )
            action = (
                "sell before the change only if the move is settled anyway; staying "
                f"costs {cost}"
            )
        elif held:
            action = "good news: team value up; nothing to do"
        elif target and direction == "rise":
            action = (
                "buy before the change if the move is settled; otherwise wait for news"
            )
        else:
            action = "wait: cheaper after the fall"
        out.append(
            PriceAlert(
                code=code,
                name=element["web_name"],
                team=comp.team if comp else "",
                price=now / 10,
                direction=direction,
                when=when,
                fpl_percent=pct,
                fpl_likelihood=likelihood,
                fplr_progress=comp.price_progress if comp else None,
                held=held,
                target=target,
                action=action,
            )
        )
    out.sort(key=lambda a: (a.when != "tonight", not a.held, -abs(a.fpl_percent)))
    return out


@dataclass
class RollStep:
    gameweek: int
    free_at_start: int
    planned: int
    hits: int
    free_after: int
    chip: str | None
    wasted: bool  # rolling at the cap: the +1 is lost
    midweek: bool  # deadline on a weekday: little team news since the last round


@dataclass
class RollPlan:
    steps: list[RollStep]
    notes: list[str] = field(default_factory=list)


def rollingPlan(
    free_now: int,
    plan_weeks: list[dict],
    events: list[dict],
    calendar: FixtureCalendar,
    cap: int = FT_CAP,
) -> RollPlan:
    """Free transfers week by week under the plan, with the reasons to hold or spend
    them.

    Parameters
    ----------
    free_now : int
        Free transfers for the first week of the plan.
    plan_weeks : list[dict]
        `weeks` from plan_transfers' JSON: gameweek, in, hits, chip.
    events : list[dict]
        `events` from bootstrap, for deadline spacing.
    calendar : FixtureCalendar
        For blanks and doubles inside and just beyond the horizon.
    cap : int
        Maximum banked transfers.

    Returns
    -------
    RollPlan
    """
    deadlines = {
        e["id"]: datetime.fromisoformat(e["deadline_time"].replace("Z", "+00:00"))
        for e in events
    }
    steps, notes = [], []
    ft = free_now
    for week in plan_weeks:
        gw = week["gameweek"]
        planned = len(week.get("in", []))
        hits = int(week.get("hits") or 0)
        chip = week.get("chip")
        if chip == "wildcard":
            after = ft
        else:
            after = min(cap, max(ft - (planned - hits), 0) + 1)
        wasted = planned == 0 and ft >= cap and chip != "wildcard"
        midweek = gw in deadlines and deadlines[gw].weekday() in (0, 1, 2, 3)
        steps.append(RollStep(gw, ft, planned, hits, after, chip, wasted, midweek))
        ft = after
    if any(s.wasted for s in steps):
        notes.append(
            "rolling at the cap of 5 loses the week's free transfer: use at least one"
        )
    if any(s.hits for s in steps):
        notes.append(
            "the plan takes a hit; each is 4 points, so it should buy more than that "
            "over the horizon"
        )
    for step in steps:
        if step.midweek and step.planned:
            notes.append(
                f"GW{step.gameweek} has a midweek deadline: little team news since the "
                f"last round, "
                f"so make the move only if it can't wait for the weekend"
            )
    horizon_end = steps[-1].gameweek if steps else 0
    for event, kind, teams in calendar.specials(horizon_end + 1)[:3]:
        notes.append(
            f"GW{event} {kind} for {len(teams)} teams: arrive with at least two free "
            f"transfers"
        )
    if steps and steps[-1].free_after <= 1 and not calendar.specials(horizon_end + 1):
        notes.append(
            "the plan ends on one free transfer; a week of injury cover is worth "
            "keeping in hand"
        )
    return RollPlan(steps, notes)
