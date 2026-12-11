#!/usr/bin/env python3
"""Plan the next few gameweeks' transfers, XI, captain and chips with the MIP in app/optimizer.py.

    backend/.venv/bin/python backend/scripts/plan_transfers.py --entry 3935569 --free-transfers 1
    ... --csv data/fplreview-latest.csv        # projections (default: the last fetched file)
    ... --upside data/upside.csv --lambda 1    # add haul upside from scripts/simulate_upside.py
    ... --bench-boost auto --triple-captain 12 # chips: a gameweek, "auto", or omit
    ... --ft-value 2,1.25,0.75,0.25            # carry value of the 2nd..5th banked transfer
    ... --ft-value 0                           # plain "maximise projections" solve
    ... --money-value 1.5 / --no-price-moves   # what £1m of team value is worth; or ignore prices
    ... --max-transfers 9=0                    # test rolling in GW9
    ... --force-in 9=12345 --force-out 9=678   # pin moves by player code
    ... --json plan.json                       # machine-readable output as well
    ... --league-id 830675 --league-objective rank  # mini-league game theory in the objective
    ... --no-experts                           # FPL Review alone (no Solio, elite, flags)

Expert signals (app/experts.py) are on by default and each fails soft: Solio's next-week
projections blended in at FPL Bench's accuracy weights, FPL's injury flags checked against
FPL Review's minutes, LiveFPL's elite managers' buys and sales, and a check that this
week's move beats rolling under FPL Review and Solio separately, not just under the blend.

The squad comes from the live FPL API (`--entry`), which serves the picks of the gameweek in
play: transfers already made for the coming week aren't public yet, so pass `--squad` with a
JSON file ({"codes": [...], "purchase": {"code": tenths}, "bank": tenths}) if you've moved
early. Free transfers aren't public either, hence `--free-transfers`.
"""
import argparse
import csv
import json
import re
import sys
from dataclasses import dataclass, field, replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.db import DB_PATH, get_connection
from app.my_team import fetch_bootstrap, fetch_entry, fetch_picks, latest_available_event, purchase_prices
from app import experts
from app.league_edge import OBJECTIVES, fetchLeagueState, leagueAdjustments
from app.optimizer import (
    AUTO, Plan, Player, Settings, Squad, expected_change, plan_points, solve,
)
from app.projection_sim import loadComponents, scoreVariance

PTS_COL = re.compile(r"^(\d{1,2})_Pts$")
MINS_COL = re.compile(r"^(\d{1,2})_xMins$")


def load_projections(path: Path) -> list[Player]:
    """Players with per-gameweek projections from an FPL Review export (scripts/fplreview_export.js)."""
    players = []
    with open(path, newline="") as f:
        for row in csv.DictReader(f):
            if not row.get("code"):
                continue
            xp, xmins = {}, {}
            for col, val in row.items():
                if val in (None, ""):
                    continue
                m = PTS_COL.match(col or "")
                if m:
                    xp[int(m.group(1))] = float(val)
                m = MINS_COL.match(col or "")
                if m:
                    xmins[int(m.group(1))] = float(val)
            progress = row.get("price_progress")
            progress = float(progress) if progress not in (None, "") else None
            players.append(
                Player(
                    code=int(float(row["code"])),
                    name=row["name"],
                    team=row["team"],
                    pos=row["pos"],
                    price=int(round(float(row["price"]) * 10)),
                    xp=xp,
                    xmins=xmins,
                    expected_change=expected_change(progress),
                    price_progress=progress,
                )
            )
    return players


def load_upside(path: Path, players: list[Player]) -> None:
    by_code = {p.code: p for p in players}
    with open(path, newline="") as f:
        for row in csv.DictReader(f):
            p = by_code.get(int(float(row["code"])))
            if p is not None and row.get("up") not in (None, ""):
                p.upside[int(row["gw"])] = float(row["up"])


def loadLeagueAdjustments(players: list[Player], csv_path: Path, entry_id: int, league_id: int,
                          gameweeks: list[int], objective: str) -> str:
    """Fill each player's league adjustments for every gameweek of the horizon.

    The rivals' squads are their latest public picks, held fixed over the horizon; the
    baseline XI for the rivals' weights is the user's own latest picks.

    Parameters
    ----------
    players : list[Player]
        Planner players; `league_start` and `league_captain` are filled in place.
    csv_path : pathlib.Path
        FPL Review export, for the score variances.
    entry_id, league_id : int
    gameweeks : list[int]
        The horizon.
    objective : str
        'rank' or 'win'.

    Returns
    -------
    str
        A one-line description for the plan header.
    """
    state = fetchLeagueState(entry_id, league_id)
    components = loadComponents(csv_path)
    codes = [p.code for p in players if p.code in components]
    by_code = {p.code: p for p in players}
    for gw in gameweeks:
        xp = {c: components[c].pts(gw) for c in codes}
        var = scoreVariance(components, codes, gw)
        adjustments = leagueAdjustments(state, xp, var, state.me.multipliers, codes, objective)
        for code, adj in adjustments.items():
            by_code[code].league_start[gw] = adj.start
            by_code[code].league_captain[gw] = adj.captain
    biggest = max(adjustments.values(), key=lambda a: abs(a.start)) if adjustments else None
    scale = f", largest {biggest.start:+.2f}" if biggest else ""
    return (f"League {state.name}: rank {state.rankNow()} of {len(state.rivals) + 1}, "
            f"{state.weeks_left} weeks left, objective {objective}{scale}")


def squad_from_api(
    entry_id: int, free_transfers: int, bank_override: int | None, bootstrap: dict | None = None
) -> tuple[Squad, int]:
    """The squad of the gameweek in play, with purchase prices where the transfer history allows."""
    bootstrap = bootstrap or fetch_bootstrap()
    event = latest_available_event(bootstrap)
    if event is None:
        raise SystemExit("The season hasn't started: picks aren't public yet, use --squad.")
    payload = fetch_picks(entry_id, event)
    if payload is None:
        raise SystemExit(f"Picks for GW{event} aren't public for entry {entry_id}.")
    picks = payload["picks"]
    code_by_element = {e["id"]: e["code"] for e in bootstrap["elements"]}
    paid = {}
    try:
        conn = get_connection() if DB_PATH.exists() else None
        entry = fetch_entry(entry_id)
        from app.my_team import live_season_id

        paid = purchase_prices(conn, live_season_id(bootstrap), entry_id, entry, picks, bootstrap)
    except Exception as e:  # purchase prices are a refinement; current prices still give a plan
        print(f"warning: purchase prices unavailable ({e}); selling at current price", file=sys.stderr)
    squad = Squad(
        codes=[code_by_element[p["element"]] for p in picks],
        purchase={
            code_by_element[el]: price for el, (price, _) in paid.items() if price is not None
        },
        bank=bank_override if bank_override is not None else int((payload.get("entry_history") or {}).get("bank") or 0),
        free_transfers=free_transfers,
    )
    return squad, event


def squad_from_json(path: Path, free_transfers: int, bank_override: int | None) -> Squad:
    data = json.loads(path.read_text())
    return Squad(
        codes=[int(c) for c in data["codes"]],
        purchase={int(k): int(v) for k, v in (data.get("purchase") or {}).items()},
        bank=bank_override if bank_override is not None else int(data.get("bank") or 0),
        free_transfers=int(data.get("free_transfers") or free_transfers),
    )


def parse_gw_map(items: list[str], many: bool) -> dict:
    out = {}
    for item in items or []:
        gw, _, val = item.partition("=")
        codes = [int(v) for v in val.split(",") if v]
        out[int(gw)] = codes if many else codes[0]
    return out


def chip_arg(val: str | None):
    if val is None:
        return None
    return AUTO if val.lower() == AUTO else int(val)


def money(tenths: int) -> str:
    return f"£{tenths / 10:.1f}m"


def timing_note(wk) -> str:
    """When to make this week's transfers: before tonight's price change, or wait for team news.

    A sale of a player about to fall, or a buy of one about to rise, is worth doing tonight;
    anything else can wait for the deadline and the news that comes before it.
    """
    now = [f"{p.name} {p.price_progress / 10:+.0f}%" for p in wk.transfers_out if (p.price_progress or 0) <= -500]
    now += [f"{p.name} {p.price_progress / 10:+.0f}%" for p in wk.transfers_in if (p.price_progress or 0) >= 500]
    if now:
        return f"   Price timing: do tonight, before the change ({', '.join(now)})"
    wait = [f"{p.name} {p.price_progress / 10:+.0f}%" for p in wk.transfers_in if (p.price_progress or 0) <= -500]
    if wait:
        return f"   Price timing: wait, buy after the fall ({', '.join(wait)})"
    return "   Price timing: no move pending, wait for team news"


@dataclass
class ExpertState:
    blend: "experts.BlendResult | None" = None
    flags: list = field(default_factory=list)
    elite: "experts.EliteSignal | None" = None
    robust: dict | None = None
    notes: list[str] = field(default_factory=list)


def gather_experts(args, players: list[Player], bootstrap: dict, gameweek: int) -> ExpertState:
    """Apply the expert adjustments to ``players`` (in place) and collect what they found.

    Order matters: availability first, so the FPL Review side of the blend already carries
    the latest flags; then the Solio blend; the elite read changes no projection.
    """
    state = ExpertState()
    if not args.no_availability:
        state.flags = experts.apply_availability(players, bootstrap, gameweek)
    if not args.no_solio:
        try:
            solio = experts.fetch_solio()
            if solio.gameweek != gameweek:
                state.notes.append(
                    f"Solio covers GW{solio.gameweek}, the plan starts GW{gameweek}: not blended"
                )
            else:
                if args.solio_weight is not None:
                    weight, source = args.solio_weight, "set by --solio-weight"
                else:
                    try:
                        bench = experts.fetch_bench()
                    except Exception as e:
                        experts.warn(f"FPL Bench unavailable ({e})")
                        bench = None
                    weight, source = experts.blend_weight(bench)
                state.blend = experts.apply_blend(players, solio, weight, source)
        except Exception as e:
            experts.warn(f"Solio unavailable ({e}); FPL Review alone")
    if args.elite:
        try:
            event = latest_available_event(bootstrap)
            entries = experts.fetch_elite_entries(args.elite)
            state.elite = experts.elite_signal(
                entries, bootstrap, event, players, cache_dir=DB_PATH.parent / "elite"
            )
        except Exception as e:
            experts.warn(f"elite picks unavailable ({e})")
    return state


def elite_candidates(elite, held: set[int], buy_share: float, own_share: float) -> list[int]:
    """Players the elite bought or hold heavily that the planner should at least consider."""
    if elite is None:
        return []
    return [
        code for code, st in elite.stats.items()
        if code not in held and (st.net >= buy_share or st.owned >= own_share)
    ]


def robustness(players, squad, settings, plan: Plan, blend) -> dict | None:
    """Does this week's call hold under each model on its own, not just under the blend?

    If the blend makes a move: solve again with this week's transfers capped at zero, then
    re-read both plans' points with FPL Review's and with Solio's numbers for the week Solio
    covers. Every other term of the objective (hits, carry value, team value) is the same
    under either model, so the gap moves only by the points. The move stands only if it
    beats rolling under both.

    If the blend rolls: solve under each model alone and report this week's call from each,
    so a move that one model likes is visible rather than averaged away.
    """
    first = plan.weeks[0]
    if blend is None or blend.gameweek != first.gameweek:
        return None

    def reader(alt: dict[int, float]):
        def xp_of(p: Player, w: int) -> float:
            if w == blend.gameweek and p.code in alt:
                return alt[p.code]
            return p.xp.get(w, 0.0)
        return xp_of

    def describe(wk) -> str:
        return ", ".join(
            f"{o.name} → {i.name}" for o, i in zip(wk.transfers_out, wk.transfers_in)
        ) or "roll"

    models = (("FPL Review", blend.fplr_xp), ("Solio", blend.solio_xp))
    if not first.transfers_in:
        calls = {}
        for label, alt in models:
            alone = [
                replace(p, xp={**p.xp, blend.gameweek: alt[p.code]}) if p.code in alt else p
                for p in players
            ]
            calls[label] = describe(solve(alone, squad, settings).weeks[0])
        return {"moves": "roll", "calls": calls, "robust": True}

    roll_settings = replace(
        settings, max_transfers={**settings.max_transfers, first.gameweek: 0}
    )
    roll = solve(players, squad, roll_settings)
    blended = reader({})
    base_gap = plan.objective - roll.objective
    gaps = {"blend": base_gap}
    for label, alt in models:
        xp_of = reader(alt)
        gaps[label] = base_gap + (
            plan_points(plan, settings, xp_of) - plan_points(plan, settings, blended)
        ) - (plan_points(roll, settings, xp_of) - plan_points(roll, settings, blended))
    return {"moves": describe(first), "gaps": gaps, "robust": min(gaps.values()) > 0}


def print_experts(state: ExpertState, plan: Plan, squad: Squad, top: int = 8) -> None:
    if not (state.notes or state.blend or state.flags or state.elite or state.robust):
        return
    print("Expert signals")
    for note in state.notes:
        print(f"   {note}")
    first = plan.weeks[0]
    mine = {p.code for p in first.lineup + first.bench + first.transfers_out}
    b = state.blend
    if b:
        print(f"   Solio blend GW{b.gameweek}: {b.matched} players, Solio weight {b.weight:.2f} "
              f"({b.weight_source}). Solio read {b.offset:+.2f} on its listed players, removed.")
        rows = [d for d in b.rows if d.player.code in mine][:top]
        if rows:
            print("   Your squad and this week's moves, FPL Review vs Solio (blend):")
            for d in rows:
                print(f"      {d.player.name:16s} {d.fplr:4.1f} vs {d.solio:4.1f} ({d.blended:.1f})")
        others = [d for d in b.rows if d.player.code not in mine][:top]
        if others:
            print("   Biggest disagreements elsewhere: " + ", ".join(
                f"{d.player.name} {d.fplr:.1f}/{d.solio:.1f}" for d in others))
    flagged = [f for f in state.flags if f.player.code in mine or f.after < f.before]
    if flagged:
        print("   Availability (FPL flag vs FPL Review's minutes):")
        for f in flagged[:top]:
            change = (f"scaled {f.before:.1f} → {f.after:.1f}" if f.after < f.before
                      else "already priced in")
            print(f"      {f.player.name:16s} {f.chance:3d}% vs {f.assumed:.0%} assumed, "
                  f"{change}. {f.news}")
    e = state.elite
    if e:
        print(f"   Elite (LiveFPL all-time top, {e.managers} squads, GW{e.gameweek} vs "
              f"GW{e.gameweek - 1}):")
        stats = list(e.stats.values())

        def tag(st):
            return " (yours)" if st.player and st.player.code in mine else ""

        buys = sorted((st for st in stats if st.net > 0), key=lambda st: -st.net)[:top]
        sells = sorted((st for st in stats if st.net < 0), key=lambda st: st.net)[:top]
        caps = sorted(stats, key=lambda st: -st.captained)[:3]

        def name(st):
            return st.player.name if st.player else f"#{st.element}"

        print("      Bought: " + ", ".join(
            f"{name(st)}{tag(st)} {st.net:+.0%}" for st in buys))
        print("      Sold:   " + ", ".join(
            f"{name(st)}{tag(st)} {st.net:+.0%}" for st in sells))
        print("      Captained: " + ", ".join(
            f"{name(st)} {st.captained:.0%}" for st in caps))
        gaps = sorted(
            (st for st in stats if st.player and st.player.code not in mine and st.owned >= 0.3),
            key=lambda st: -st.owned,
        )[:top]
        if gaps:
            print("      Elite-owned, not in your plan: " + ", ".join(
                f"{name(st)} {st.owned:.0%} (overall {st.overall:.0%})" for st in gaps))
        held_sold = [st for st in sells if tag(st) and st.net <= -0.05]
        for st in held_sold:
            print(f"      Watch: the elite are selling {name(st)} ({st.net:+.0%}) and you hold him")
    r = state.robust
    if r and "gaps" in r:
        g = r["gaps"]
        verdict = ("holds under both models" if r["robust"]
                   else "roll: the move doesn't win under both models")
        print(f"   Move vs roll ({r['moves']}): blend {g['blend']:+.2f}, FPL Review "
              f"{g['FPL Review']:+.2f}, Solio {g['Solio']:+.2f}. Verdict: {verdict}.")
    elif r:
        print("   This week under each model alone: " + "; ".join(
            f"{k}: {v}" for k, v in r["calls"].items()) + ". Blend: roll.")
    print()


def experts_to_dict(state: ExpertState) -> dict:
    out: dict = {"notes": state.notes}
    if state.blend:
        b = state.blend
        out["blend"] = {
            "gameweek": b.gameweek, "weight": b.weight, "source": b.weight_source,
            "offset": b.offset, "matched": b.matched, "unmatched": b.unmatched,
            "players": [{"code": d.player.code, "name": d.player.name, "fplr": d.fplr,
                         "solio": d.solio, "blended": d.blended} for d in b.rows],
        }
    out["availability"] = [
        {"code": f.player.code, "name": f.player.name, "chance": f.chance, "news": f.news,
         "assumed": f.assumed, "before": f.before, "after": f.after} for f in state.flags
    ]
    if state.elite:
        e = state.elite
        out["elite"] = {
            "gameweek": e.gameweek, "managers": e.managers,
            "players": [{"code": c, "name": st.player.name if st.player else None,
                         "owned": st.owned, "owned_before": st.owned_before,
                         "captained": st.captained, "overall": st.overall}
                        for c, st in e.stats.items()],
        }
    if state.robust:
        out["robustness"] = state.robust
    return out


def print_plan(plan: Plan, settings: Settings) -> None:
    print(f"Objective {plan.objective:.1f} = points {plan.objective - plan.team_value_points:.1f} "
          f"+ team value {plan.team_value_points:.1f} ({plan.status}), discount {settings.discount}, "
          f"hit {settings.hit_cost:g}, carry values {list(settings.ft_values)}, "
          f"upside weight {settings.upside_weight:g}, team value {settings.money_value:g} pts/£1m"
          f"{'' if settings.price_moves else ', price moves off'}\n")
    for n, wk in enumerate(plan.weeks):
        moves = ", ".join(
            f"{o.name} → {i.name} ({i.team} {money(i.price)})"
            for o, i in zip(wk.transfers_out, wk.transfers_in)
        ) or "roll"
        chip = f", {wk.chip}" if wk.chip else ""
        hit = f", hit −{wk.hits * settings.hit_cost:g}" if wk.hits else ""
        print(f"GW{wk.gameweek}: {moves}{hit}{chip}. FTs after: {wk.free_transfers_after}, "
              f"bank {money(wk.bank)}, team value {money(wk.team_value)}, projected {wk.projected:.1f}")
        if n == 0 and (wk.transfers_in or wk.transfers_out):
            print(timing_note(wk))
        xi = ", ".join(f"{p.name}{' (C)' if p is wk.captain else ''}" for p in wk.lineup)
        league = sum(p.league_start.get(wk.gameweek, 0.0) for p in wk.lineup)
        league += wk.captain.league_captain.get(wk.gameweek, 0.0)
        tag = f" (league {league:+.2f})" if league else ""
        print(f"   XI{tag}: {xi}")
        print(f"   Bench: {', '.join(p.name for p in wk.bench)}\n")


def plan_to_dict(plan: Plan) -> dict:
    def pl(p: Player, gw: int) -> dict:
        return {"code": p.code, "name": p.name, "team": p.team, "pos": p.pos, "price": p.price, "xp": p.xp.get(gw)}

    return {
        "objective": plan.objective,
        "team_value_points": plan.team_value_points,
        "status": plan.status,
        "weeks": [
            {
                "gameweek": w.gameweek,
                "in": [pl(p, w.gameweek) for p in w.transfers_in],
                "out": [pl(p, w.gameweek) for p in w.transfers_out],
                "hits": w.hits,
                "free_transfers_after": w.free_transfers_after,
                "lineup": [pl(p, w.gameweek) for p in w.lineup],
                "bench": [pl(p, w.gameweek) for p in w.bench],
                "captain": pl(w.captain, w.gameweek),
                "chip": w.chip,
                "bank": w.bank,
                "team_value": w.team_value,
                "projected": w.projected,
            }
            for w in plan.weeks
        ],
    }


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--entry", type=int, help="FPL team id; squad read from the live API")
    src.add_argument("--squad", type=Path, help="JSON squad file (see module docstring)")
    ap.add_argument("--csv", type=Path, default=DB_PATH.parent / "fplreview-latest.csv",
                    help="FPL Review projections CSV (default: data/fplreview-latest.csv)")
    ap.add_argument("--upside", type=Path, help="upside CSV from scripts/simulate_upside.py")
    ap.add_argument("--lambda", dest="upside_weight", type=float, default=0.0,
                    help="weight of the upside term (default 0)")
    ap.add_argument("--league-id", type=int, help="mini-league id: add game-theory adjustments")
    ap.add_argument("--league-objective", choices=OBJECTIVES, default="rank",
                    help="what the league adjustments aim at (default rank)")
    ap.add_argument("--league-weight", type=float, default=1.0,
                    help="weight of the league adjustments (default 1)")
    ap.add_argument("--money-value", type=float, default=1.5,
                    help="points per £1m of team value at the end of the horizon (default 1.5)")
    ap.add_argument("--no-price-moves", action="store_true",
                    help="ignore FPL Review's price progress (prices stay put)")
    ap.add_argument("--free-transfers", type=int, default=1)
    ap.add_argument("--bank", type=float, help="override the bank, in £m")
    ap.add_argument("--horizon", type=int, default=6, help="gameweeks to plan (default 6)")
    ap.add_argument("--from-gw", type=int, help="first gameweek to plan (default: first in the CSV)")
    ap.add_argument("--discount", type=float, default=0.9)
    ap.add_argument("--bench-weight", type=float, default=0.1)
    ap.add_argument("--hit-cost", type=float, default=4.0)
    ap.add_argument("--ft-cap", type=int, default=5)
    ap.add_argument("--ft-value", default="2,1.25,0.75,0.25",
                    help="marginal value of the 2nd,3rd,... banked transfer; '0' disables")
    ap.add_argument("--bench-boost", help="gameweek or 'auto'")
    ap.add_argument("--triple-captain", help="gameweek or 'auto'")
    ap.add_argument("--wildcard", type=int, help="gameweek")
    ap.add_argument("--max-transfers", action="append", metavar="GW=N")
    ap.add_argument("--force-in", action="append", metavar="GW=CODE,CODE")
    ap.add_argument("--force-out", action="append", metavar="GW=CODE,CODE")
    ap.add_argument("--ban", default="", help="player codes never to hold, comma-separated")
    ap.add_argument("--pool", type=int, default=40, help="candidates per position (default 40)")
    ap.add_argument("--time-limit", type=int, default=120, help="solver seconds")
    ap.add_argument("--json", type=Path, help="also write the plan as JSON")
    ex = ap.add_argument_group("expert signals (app/experts.py)")
    ex.add_argument("--no-experts", action="store_true",
                    help="FPL Review alone: no Solio, availability or elite")
    ex.add_argument("--no-solio", action="store_true", help="skip the Solio blend")
    ex.add_argument("--solio-weight", type=float,
                    help="weight on Solio, 0..1 (default: from FPL Bench accuracy)")
    ex.add_argument("--no-availability", action="store_true",
                    help="don't scale projections by FPL's injury flags")
    ex.add_argument("--elite", type=int, default=300,
                    help="LiveFPL elite managers to read (default 300, 0 to skip)")
    ex.add_argument("--elite-buy", type=float, default=0.05,
                    help="add to the pool anyone this share of the elite bought (0.05)")
    ex.add_argument("--elite-own", type=float, default=0.3,
                    help="... or this share of the elite holds (0.3)")
    args = ap.parse_args()

    players = load_projections(args.csv)
    if args.upside:
        load_upside(args.upside, players)
    available = sorted({gw for p in players for gw in p.xp})
    start = args.from_gw or available[0]
    gameweeks = [gw for gw in available if gw >= start][: args.horizon]
    if not gameweeks:
        raise SystemExit(f"No projections from GW{start} in {args.csv} (has {available})")

    if args.no_experts:
        args.no_solio = args.no_availability = True
        args.elite = 0
    bank = None if args.bank is None else int(round(args.bank * 10))
    bootstrap = fetch_bootstrap()
    if args.entry:
        squad, event = squad_from_api(args.entry, args.free_transfers, bank, bootstrap)
        print(f"Squad from GW{event} picks of entry {args.entry}; planning GW{gameweeks[0]}-{gameweeks[-1]}")
    else:
        squad = squad_from_json(args.squad, args.free_transfers, bank)

    if args.league_id:
        if not args.entry:
            raise SystemExit("--league-id needs --entry")
        print(loadLeagueAdjustments(players, args.csv, args.entry, args.league_id, gameweeks,
                                    args.league_objective))

    ft_values = tuple(float(v) for v in args.ft_value.split(",") if v)
    if ft_values == (0.0,):
        ft_values = ()
    if any(v >= args.hit_cost for v in ft_values):
        raise SystemExit("--ft-value entries must be below --hit-cost")
    settings = Settings(
        gameweeks=gameweeks,
        discount=args.discount,
        bench_weight=args.bench_weight,
        hit_cost=args.hit_cost,
        ft_cap=args.ft_cap,
        ft_values=ft_values,
        upside_weight=args.upside_weight,
        league_weight=args.league_weight,
        money_value=args.money_value,
        price_moves=not args.no_price_moves,
        bench_boost=chip_arg(args.bench_boost),
        triple_captain=chip_arg(args.triple_captain),
        wildcard=args.wildcard,
        max_transfers=parse_gw_map(args.max_transfers, many=False),
        force_in=parse_gw_map(args.force_in, many=True),
        force_out=parse_gw_map(args.force_out, many=True),
        banned=[int(c) for c in args.ban.split(",") if c],
        pool_per_position=args.pool,
        time_limit=args.time_limit,
    )
    state = gather_experts(args, players, bootstrap, gameweeks[0])
    settings.include = elite_candidates(state.elite, set(squad.codes), args.elite_buy, args.elite_own)
    plan = solve(players, squad, settings)
    if not args.no_solio:
        state.robust = robustness(players, squad, settings, plan, state.blend)
    print_plan(plan, settings)
    print_experts(state, plan, squad)
    if args.json:
        out = plan_to_dict(plan)
        out["experts"] = experts_to_dict(state)
        args.json.write_text(json.dumps(out, indent=2))
        print(f"Wrote {args.json}")


if __name__ == "__main__":
    main()
