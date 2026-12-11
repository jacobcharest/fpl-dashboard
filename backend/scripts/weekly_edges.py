#!/usr/bin/env python3
"""The weekly edges report: mini-league game theory, market takes and strategy, in one
file.

    backend/.venv/bin/python backend/scripts/weekly_edges.py --entry 3935569 --league
    830675 \\
        --csv data/fplreview-latest.csv --out fpl/edges-gw14 \\
        --plan roll=plan_roll.json --plan "Palmer→Barnes=plan_barnes.json" \\
        --odds api            # or --odds csv --odds-csv odds.csv; default none

Writes `<out>.md` (for the weekly plan) and `<out>.json`. Each `--plan` is a
plan_transfers.py `--json` output; the first is the baseline and the others are compared
with it on expected mini-league finish, plus the baseline XI with each of its best four
projected starters as captain. Without a plan, the current picks are the baseline.
"""

import argparse
import json
import sys
from dataclasses import asdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.league_edge import (  # noqa: E402
    OBJECTIVES,
    LeagueState,
    captainAlternatives,
    componentsFor,
    fetchLeagueState,
    leagueAdjustments,
    rivalWeights,
    simulateSeasonEnd,
    weeklyGapSd,
)
from app.market import (  # noqa: E402
    MarketReport,
    marketReport,
    oddsFromApi,
    oddsFromCsv,
)
from app.my_team import API_BASE, _get_json, fetch_bootstrap  # noqa: E402
from app.projection_sim import Components, loadComponents  # noqa: E402
from app.strategy import (  # noqa: E402
    chipAdvice,
    fixtureCalendar,
    priceWatch,
    rollingPlan,
)


def planMultipliers(plan: dict) -> tuple[dict[int, int], list[int], int, list[int]]:
    """(multipliers, lineup, captain, squad) for the first week of a planner JSON."""
    week = plan["weeks"][0]
    lineup = [p["code"] for p in week["lineup"]]
    captain = week["captain"]["code"]
    squad = lineup + [p["code"] for p in week["bench"]]
    return {**{c: 1 for c in lineup}, captain: 2}, lineup, captain, squad


def pct(x: float) -> str:
    return f"{100 * x:.0f}%"


def leagueSection(
    state: LeagueState,
    components: dict[int, Components],
    baseline: dict[int, int],
    alternatives: dict[str, dict[int, int]],
    objective: str,
    draws: int,
    candidates: list[int],
) -> tuple[list[str], dict]:
    gw = state.next_event
    codes = sorted(
        set(baseline)
        | {c for a in alternatives.values() for c in a}
        | {c for r in state.rivals for c in r.multipliers}
        | set(candidates)
    )
    xp, var = componentsFor(components, codes, gw)
    weights = rivalWeights(state, xp, var, baseline, objective)
    adjustments = leagueAdjustments(state, xp, var, baseline, codes, objective)
    outcomes = simulateSeasonEnd(state, components, alternatives, draws)
    name = lambda c: components[c].name if c in components else str(c)  # noqa: E731

    lines = [
        (
            f"## League: {state.name} (GW{gw}, {state.weeks_left} weeks left, "
            f"objective: {objective})"
        ),
        "",
    ]
    lines.append(
        f"You are {state.rankNow()} of {len(state.rivals) + 1} on {state.me.total} "
        f"with "
        f"{state.me.free_transfers} FT, bank £{state.me.bank / 10:.1f}m, chips: "
        f"{', '.join(state.me.chips_left) or 'none'}."
    )
    lines += [
        "",
        (
            f"| Rival | Total | Gap | FT | Chips left | Captain (GW{state.event}) | "
            "Weekly sd | P(you finish ahead) | Weight |"
        ),
        "|---|---|---|---|---|---|---|---|---|",
    ]
    scale = sum(w.d_mean for w in weights) or 1.0
    for w in sorted(weights, key=lambda w: -w.rival.total):
        r = w.rival
        chips = (
            ", ".join(
                c.split(" ")[0] + ("*" if c.endswith("-19)") else "")
                for c in r.chips_left
            )
            or "none"
        )
        lines.append(
            f"| {r.name} | {r.total} | {state.gap(r):+d} | {r.free_transfers} | "
            f"{chips} | {name(r.captain) if r.captain else '?'} | "
            f"{weeklyGapSd(state.me, r, state.event):.1f} | "
            f"{pct(w.p_ahead)} | {pct(w.d_mean / scale)} |"
        )
    lines += [
        "",
        (
            "Weight is each rival's share of the value of one extra point to you. "
            "Chips marked * expire at GW19."
        ),
        "",
    ]

    lines += [
        f"### Captain and plan alternatives (Monte Carlo, {draws:,} draws)",
        "",
        "| Alternative | xP this week | Expected finish | P(1st) | P(top 3) | "
        + " | ".join(f"ahead of {r.name.split()[0]}" for r in state.rivals)
        + " |",
        "|---|---|---|---|---|" + "---|" * len(state.rivals),
    ]
    for o in outcomes:
        lines.append(
            f"| {o.name} | {o.week_points:.1f} | {o.expected_rank:.3f} | "
            f"{pct(o.p_first)} | "
            f"{pct(o.p_top3)} | "
            + " | ".join(pct(o.p_ahead[r.name]) for r in state.rivals)
            + " |"
        )
    lines.append("")

    eo = state.effectiveOwnership()
    held = {c for c, m in baseline.items()}
    rows = sorted(codes, key=lambda c: -adjustments[c].start)
    lines += [
        "### Differentials and cover (league adjustment to this week's xP, in points)",
        "",
        "| Player | xP | League EO | Held by | Start adj | Captain adj |",
        "|---|---|---|---|---|---|",
    ]
    shown = [c for c in rows if abs(adjustments[c].start) >= 0.03][:8]
    shown += [
        c
        for c in reversed(rows)
        if abs(adjustments[c].start) >= 0.03 and c not in shown
    ][:6]
    for c in shown:
        a = adjustments[c]
        holders = ", ".join(h.split()[0] for h in state.holders(c)) or "nobody"
        mark = " (you)" if c in held else ""
        lines.append(
            f"| {name(c)}{mark} | {xp.get(c, 0):.1f} | {eo.get(c, 0):.2f} | "
            f"{holders} | "
            f"{a.start:+.2f} | {a.start + a.captain:+.2f} |"
        )
    lines += [
        "",
        (
            "Positive: starting him widens the gap's spread where you want it "
            "(differential when "
            "chasing, cover when leading). The optimiser adds these with `--league-id`."
        ),
        "",
    ]
    data = {
        "gw": gw,
        "weeks_left": state.weeks_left,
        "rank": state.rankNow(),
        "objective": objective,
        "me": {
            "total": state.me.total,
            "free_transfers": state.me.free_transfers,
            "bank": state.me.bank,
            "chips_left": state.me.chips_left,
        },
        "rivals": [
            {
                "name": w.rival.name,
                "total": w.rival.total,
                "gap": state.gap(w.rival),
                "free_transfers": w.rival.free_transfers,
                "chips_left": w.rival.chips_left,
                "captain": name(w.rival.captain) if w.rival.captain else None,
                "p_ahead": w.p_ahead,
                "weight": w.d_mean / scale,
            }
            for w in weights
        ],
        "alternatives": [asdict(o) for o in outcomes],
        "adjustments": {
            name(c): {
                "xp": xp.get(c, 0),
                "league_eo": eo.get(c, 0),
                "start": adjustments[c].start,
                "captain": adjustments[c].captain,
            }
            for c in shown
        },
    }
    return lines, data


def marketSection(report: MarketReport) -> list[str]:
    lines = [f"## Market: model v bookmakers and crowd (GW{report.gw})", ""]
    if report.odds_source:
        lines.append(f"Odds: {report.odds_source}.")
        lines += [
            "",
            "| Player | Fixture | Model P(goal) | Market | Gap | Leads |",
            "|---|---|---|---|---|---|",
        ]
        for t in report.scorer_takes:
            lines.append(
                f"| {t.name} ({t.team}) | {t.detail} | {pct(t.model)} | "
                f"{pct(t.market)} | "
                f"{100 * t.gap:+.0f} | {t.lead} |"
            )
        lines += [
            "",
            "| Team | Model P(clean sheet) | Market | Gap | Note |",
            "|---|---|---|---|---|",
        ]
        for t in report.clean_sheet_takes:
            lines.append(
                f"| {t.team} | {pct(t.model)} | {pct(t.market)} | {100 * t.gap:+.0f} | "
                f"{t.detail} |"
            )
        lines.append("")
    for note in report.notes:
        lines.append(f"- {note}")
    lines += [
        "",
        "### Crowd: the model against ownership at the same price",
        "",
        "| | Player | Detail | Leads |",
        "|---|---|---|---|",
    ]
    for t in report.crowd_takes:
        tag = "model likes" if t.score > 0 else "model fades"
        lines.append(f"| {tag} | {t.name} ({t.team}) | {t.detail} | {t.lead} |")
    lines.append("")
    return lines


def strategySection(chips, prices, rolling) -> list[str]:
    lines = [
        "## Strategy",
        "",
        "### Chips",
        "",
        "| Chip | Window | Verdict | Value now | Reason |",
        "|---|---|---|---|---|",
    ]
    for a in chips:
        value = f"{a.value_now:.1f}" if a.value_now is not None else ""
        lines.append(f"| {a.chip} | {a.window} | {a.verdict} | {value} | {a.reason} |")
    lines += [
        "",
        "### Prices (FPL's own projection, FPL Review's progress alongside)",
        "",
        (
            "| Player | Price | Move | When | FPL % (likelihood) | FPLR progress | "
            "Action |"
        ),
        "|---|---|---|---|---|---|---|",
    ]
    for a in prices:
        who = "squad" if a.held else "target"
        fplr = f"{a.fplr_progress / 10:+.0f}%" if a.fplr_progress is not None else ""
        lines.append(
            f"| {a.name} ({who}) | £{a.price:.1f}m | {a.direction} | {a.when} | "
            f"{a.fpl_percent:+.0f}% ({a.fpl_likelihood:+d}) | {fplr} | {a.action} |"
        )
    if not prices:
        lines.append("| none | | | | | | |")
    lines += [
        "",
        "### Free transfers under the plan",
        "",
        "| GW | FT at start | Moves | Hits | FT after | Note |",
        "|---|---|---|---|---|---|",
    ]
    for s in rolling.steps:
        note = (
            "wasted roll (at cap)"
            if s.wasted
            else ("midweek deadline" if s.midweek else "")
        )
        if s.chip:
            note = (note + ", " if note else "") + s.chip
        lines.append(
            f"| {s.gameweek} | {s.free_at_start} | {s.planned} | {s.hits} | "
            f"{s.free_after} | {note} |"
        )
    lines.append("")
    for note in rolling.notes:
        lines.append(f"- {note}")
    lines.append("")
    return lines


def main():
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("--entry", type=int, required=True)
    ap.add_argument("--league", type=int, required=True, help="classic mini-league id")
    ap.add_argument("--csv", type=Path, required=True, help="FPL Review export")
    ap.add_argument(
        "--plan",
        action="append",
        default=[],
        metavar="LABEL=PATH",
        help="plan_transfers --json output; first is the baseline",
    )
    ap.add_argument("--objective", choices=OBJECTIVES, default="rank")
    ap.add_argument("--odds", choices=("none", "api", "csv"), default="none")
    ap.add_argument("--odds-csv", type=Path)
    ap.add_argument("--draws", type=int, default=20000)
    ap.add_argument("--out", required=True, help="output path without extension")
    args = ap.parse_args()

    bootstrap = fetch_bootstrap()
    fixtures = _get_json(f"{API_BASE}/fixtures/")
    components = loadComponents(args.csv)
    state = fetchLeagueState(args.entry, args.league, bootstrap)
    gw = state.next_event
    horizon = sorted({g for c in components.values() for g in c.weeks if g >= gw})[:6]

    plans = []
    for item in args.plan:
        label, _, path = item.partition("=")
        plans.append((label, json.loads(Path(path).read_text())))
    if plans:
        baseline, lineup, captain, squad = planMultipliers(plans[0][1])
        alternatives = {label: planMultipliers(plan)[0] for label, plan in plans}
        plan_weeks = plans[0][1]["weeks"]
    else:
        baseline = {c: m for c, m in state.me.multipliers.items() if m > 0}
        lineup, captain = list(baseline), state.me.captain
        squad = list(state.me.multipliers)
        alternatives = {"current picks": baseline}
        plan_weeks = [{"gameweek": gw, "in": [], "hits": 0, "chip": None}]
    xp_now = {c: components[c].pts(gw) for c in lineup if c in components}
    for key, mults in captainAlternatives(lineup, captain, xp_now).items():
        label = f"{plans[0][0] if plans else 'current'}, C {components[int(key)].name}"
        if mults != baseline:
            alternatives[label] = mults
    targets = sorted(
        {p["code"] for _, plan in plans for w in plan["weeks"] for p in w["in"]}
    )
    top = sorted(
        (c for c in components if components[c].pts(gw) > 0),
        key=lambda c: -components[c].pts(gw),
    )[:60]

    league_lines, league_data = leagueSection(
        state,
        components,
        baseline,
        alternatives,
        args.objective,
        args.draws,
        list(set(targets) | set(top)),
    )

    odds = None
    if args.odds == "api":
        week_fixtures = [f for f in fixtures if f.get("event") == gw]
        odds = oddsFromApi(bootstrap, week_fixtures, gw)
    elif args.odds == "csv":
        odds = oddsFromCsv(args.odds_csv, bootstrap)
    report = marketReport(
        components, bootstrap, gw, horizon, odds, watch=squad + targets
    )

    calendar = fixtureCalendar(fixtures, bootstrap)
    chips = chipAdvice(
        state.me.chips_left, calendar, components, squad, lineup, captain, gw
    )
    prices = priceWatch(bootstrap, components, squad, targets)
    rolling = rollingPlan(
        state.me.free_transfers, plan_weeks, bootstrap["events"], calendar
    )
    specials = calendar.specials(gw)

    irregular = "no blanks or doubles scheduled"
    if specials:
        irregular = "irregular weeks: " + ", ".join(
            f"GW{e} {k} ({len(t)} teams)" for e, k, t in specials
        )
    lines = [
        f"# Edges for GW{gw}",
        "",
        (
            f"Projections `{args.csv.name}`; league picks from GW{state.event}; "
            f"{irregular}."
        ),
        "",
    ]
    lines += (
        league_lines + marketSection(report) + strategySection(chips, prices, rolling)
    )
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.with_suffix(".md").write_text("\n".join(lines))
    data = {
        "gw": gw,
        "csv": args.csv.name,
        "league": league_data,
        "market": {
            "odds_source": report.odds_source,
            "notes": report.notes,
            "scorer": [asdict(t) for t in report.scorer_takes],
            "clean_sheet": [asdict(t) for t in report.clean_sheet_takes],
            "crowd": [asdict(t) for t in report.crowd_takes],
        },
        "strategy": {
            "specials": [{"gw": e, "kind": k, "teams": t} for e, k, t in specials],
            "chips": [asdict(a) for a in chips],
            "prices": [asdict(a) for a in prices],
            "rolling": {
                "steps": [asdict(s) for s in rolling.steps],
                "notes": rolling.notes,
            },
        },
    }
    out.with_suffix(".json").write_text(json.dumps(data, indent=1, ensure_ascii=False))
    print(f"Wrote {out.with_suffix('.md')} and {out.with_suffix('.json')}")


if __name__ == "__main__":
    main()
