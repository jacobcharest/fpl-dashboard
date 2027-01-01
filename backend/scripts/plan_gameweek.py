#!/usr/bin/env python3
"""Solve the transfer plan for the synced team and write it to data/plans/.

    backend/.venv/bin/python backend/scripts/plan_gameweek.py             # solve now
    backend/.venv/bin/python backend/scripts/plan_gameweek.py --if-fresh  # what the timer runs
    backend/.venv/bin/python backend/scripts/plan_gameweek.py --ban Tzolis Madueke --keep Haaland

Runs ``transfer_solver.py`` (joint transfers + lineup + captain over the projection horizon)
with the inputs this repo already keeps current: FPL Review projections in
data/fplreview-latest.csv (fpl-projections.timer), prices from FPL's API, and the team's public
picks and transfers. The report lands in data/plans/latest.md and a dated copy in
data/plans/gwNN/; its header says exactly which inputs it was built from.

With ``--if-fresh`` it first compares those inputs against the ones the last plan used (kept in
data/plans/latest.json) and exits quietly if nothing changed - so fpl-plan.timer can tick every
half hour and only solve when the projections, prices or the squad actually moved.
"""
import argparse
import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))  # backend/, for app.*
sys.path.insert(0, str(HERE))  # scripts/, for transfer_solver

from app.db import DB_PATH, get_connection, init_db  # noqa: E402
from app.fplreview import CSV_PATH, SOURCE, last_import_time  # noqa: E402
from app.my_team import fetch_bootstrap, live_season_id  # noqa: E402
from transfer_plan import API_BASE, fetchJson  # noqa: E402
from transfer_solver import buildParser, run  # noqa: E402

PLANS_DIR = DB_PATH.parent / "plans"


def utcnow():
    return datetime.now(timezone.utc)


def latest_snapshot(conn, season_id):
    """player_code -> (fplreview_progress, net transfers this gameweek) from the newest price
    day, plus that day. The 23:30 UK reading is the one tonight's change is decided on.

    The 02:30 UK capture sometimes lands without an FPL Review refresh (the scrape is rate
    limited to one every three hours), which would leave the whole day's progress empty until
    23:30 and the price watch saying nobody is close. So a player whose newest row has no
    progress reading falls back to his most recent one from the last three days; the net
    transfer count still comes from the newest row."""
    day = conn.execute(
        "SELECT MAX(price_day) FROM player_price_snapshots WHERE season_id = ?", (season_id,)
    ).fetchone()[0]
    rows = conn.execute(
        "SELECT player_code, fplreview_progress, transfers_in_event, transfers_out_event "
        "FROM player_price_snapshots WHERE season_id = ? AND price_day = ?",
        (season_id, day),
    ).fetchall()
    snap = {r[0]: (r[1], (r[2] or 0) - (r[3] or 0)) for r in rows}
    missing = [code for code, (prog, _) in snap.items() if prog is None]
    if missing and day:
        fallback = conn.execute(
            "SELECT player_code, fplreview_progress FROM player_price_snapshots "
            "WHERE season_id = ? AND price_day < ? AND price_day >= date(?, '-3 days') "
            "AND fplreview_progress IS NOT NULL ORDER BY price_day",
            (season_id, day, day),
        ).fetchall()
        latest = {code: prog for code, prog in fallback}  # later days overwrite earlier ones
        for code in missing:
            if code in latest:
                snap[code] = (latest[code], snap[code][1])
    return day, snap


def fingerprint(bootstrap, entry_id, csv_path, snapshot):
    """What the plan depends on, hashed: projections file, prices/flags, the latest price
    snapshot, the team's transfers, and which gameweek is next. Any change means the last plan
    may be stale."""
    day, snap = snapshot
    snap_hash = hashlib.sha1(
        "".join(f"{c}:{v[0]}:{v[1]};" for c, v in sorted(snap.items())).encode()
    ).hexdigest()
    prices = hashlib.sha1()
    for e in sorted(bootstrap["elements"], key=lambda e: e["id"]):
        prices.update(f"{e['id']}:{e['now_cost']}:{e['status']}:{e['chance_of_playing_next_round']};".encode())
    transfers = fetchJson(f"{API_BASE}/entry/{entry_id}/transfers/")
    last_transfer = max((t["time"] for t in transfers), default="")
    nxt = next((e["id"] for e in bootstrap["events"] if e["is_next"]), None)
    return {
        "projections_mtime": datetime.fromtimestamp(csv_path.stat().st_mtime, timezone.utc).isoformat(timespec="seconds"),
        "prices_sha1": prices.hexdigest(),
        "snapshot": f"{day}:{snap_hash}",
        "transfers": f"{len(transfers)}@{last_transfer}",
        "next_gw": nxt,
    }


def header(meta, out):
    squad, gws = out["squad"], out["gws"]
    events = {e["id"]: e for e in out["bootstrap"]["events"]}
    deadline = datetime.fromisoformat(events[gws[0]]["deadline_time"].replace("Z", "+00:00"))
    hours = (deadline - utcnow()).total_seconds() / 3600
    lines = [
        f"_Generated {meta['generated']} UTC. Projections: FPL Review imported {meta['projections_imported']} UTC "
        f"(file {meta['projections_mtime']}). Prices as of {meta['price_day']}. "
        f"GW{gws[0]} deadline {deadline.strftime('%a %d %b %H:%M')} UTC, in {hours:.1f}h._",
        "",
    ]
    if squad.get("applied"):
        lines.append("_Transfers already made for the coming deadline are applied below; the free-transfer count is what remains._")
        lines.append("")
    return "\n".join(lines)


RISE, FALL = 60.0, -60.0  # FPL Review progress (percent) worth acting on


def priceWatch(out, snapshot):
    """Who in the squad or the plan is close to tonight's price change, and whether any planned
    move stops being affordable if the rises and falls land before it's made."""
    players = {p["id"]: p for p in out["bootstrap"]["elements"]}
    day, snap = snapshot
    squad, weeks = out["squad"], out["result"]["weeks"]
    roles = {}
    for pid in squad["ids"]:
        roles.setdefault(pid, []).append("in squad")
    for w in weeks:
        for pid in w["in"]:
            roles.setdefault(pid, []).append(f"planned IN GW{w['gw']}")
        for pid in w["out"]:
            roles.setdefault(pid, []).append(f"planned OUT GW{w['gw']}")

    rows = []
    for pid, role in roles.items():
        prog, net = snap.get(players[pid]["code"], (None, 0))
        if prog is None or FALL < prog < RISE:
            continue
        rows.append((prog, pid, role, net))
    lines = [
        "## Tonight's price watch",
        "",
        f"_FPL reprices at about 01:30 UK (17:30 PST / 20:30 ET). FPL Review progress from the "
        f"{day} snapshot: +100 about to rise, -100 about to fall; shown when beyond ±{RISE:.0f}._",
        "",
    ]
    if not rows:
        lines.append("- Nobody in the squad or the plan is close to a change.")
    for prog, pid, role, net in sorted(rows, key=lambda r: -abs(r[0])):
        p = players[pid]
        arrow = "rise" if prog > 0 else "fall"
        lines.append(
            f"- {p['web_name']} £{p['now_cost'] / 10:.1f} likely to {arrow} ({prog:+.0f}%, net transfers "
            f"{net:+,}): {', '.join(role)}"
        )

    # Does the plan survive the night? Walk the planned weeks with tonight's likely changes
    # applied: rises on incoming players cost 0.1 each, falls on outgoing players cut the sale
    # by 0.1 each (you wear the whole fall; a held player's rise is only half-banked on sale,
    # so it doesn't help a purchase). The bank carries from week to week like the solver's.
    def prog(pid):
        return snap.get(players[pid]["code"], (None, 0))[0] or 0

    bank = squad["bank"]
    short = []
    for w in weeks:
        if not w["in"]:
            continue
        for pid in w["out"]:
            bank += squad["sell"].get(pid, players[pid]["now_cost"]) - (1 if prog(pid) <= FALL else 0)
        for pid in w["in"]:
            bank -= players[pid]["now_cost"] + (1 if prog(pid) >= RISE else 0)
        if bank < 0:
            short.append((w["gw"], bank))
            bank = 0  # later weeks assumed this move happened; carry on from a clean slate
    planned = [w for w in weeks if w["in"]]
    if planned:
        lines.append("")
        if short:
            gw, b = short[0]
            lines.append(
                f"**Tonight's likely changes break the plan at GW{gw}** (bank would be {b / 10:+.1f}m). "
                "Either make that move before ~01:30 UK, or expect the next re-solve to pick a cheaper target."
            )
        else:
            span = f"GW{planned[0]['gw']}" + (f"-GW{planned[-1]['gw']}" if len(planned) > 1 else "")
            lines.append(
                f"Every planned move ({span}) stays affordable after tonight's likely changes "
                f"(bank {bank / 10:+.1f}m at the end), so there's no need to move before the deadline's team news."
            )
    lines.append("")
    return "\n".join(lines)


def describeMoves(outs, ins, players):
    """'Solanke -> Barry, Affengruber -> Hill': pair each sale with the purchase in the same
    position, so the summary never mislabels a defender-for-forward swap. Falls back to a
    plain OUT/IN listing when the positions don't line up."""
    if not ins:
        return "roll"
    left = list(ins)
    pairs = []
    for o in outs:
        match = next((i for i in left if players[i]["element_type"] == players[o]["element_type"]), None)
        if match is None:
            names = lambda ids: ", ".join(players[x]["web_name"] for x in ids)
            return f"OUT {names(outs)}; IN {names(ins)}"
        left.remove(match)
        pairs.append(f"{players[o]['web_name']} -> {players[match]['web_name']}")
    return ", ".join(pairs)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--if-fresh", action="store_true", help="only solve when the inputs changed since the last plan")
    ap.add_argument("--entry", type=int, help="FPL team id (default: the synced team)")
    ap.add_argument("--weeks", type=int, default=6, help="horizon in gameweeks (default 6)")
    ap.add_argument("--time-limit", type=int, default=120, help="solver seconds (default 120)")
    ap.add_argument("--free-transfers", type=int, help="override the free-transfer estimate")
    ap.add_argument("--max-hits", type=int, default=1, help="max hits per week (default 1)")
    ap.add_argument("--keep", nargs="*", help="web names to hold all horizon")
    ap.add_argument("--ban", nargs="*", help="web names never to buy")
    ap.add_argument("--sell", nargs="*", help="web names out from the first gameweek")
    ap.add_argument("--assume", nargs="*", metavar="OUT>IN",
                    help='transfers made this week that FPL has not published yet, e.g. "Palmer>Wirtz"')
    args = ap.parse_args()

    init_db()
    conn = get_connection()
    bootstrap = fetch_bootstrap()
    season_id = live_season_id(bootstrap)
    entry_id = args.entry
    if entry_id is None:
        row = conn.execute("SELECT entry_id FROM manager_entry WHERE season_id = ?", (season_id,)).fetchone()
        if row is None:
            sys.exit('No synced team - press "Sync My Team" in the dashboard or pass --entry.')
        entry_id = row["entry_id"]
    if not CSV_PATH.exists():
        sys.exit(f"{CSV_PATH} missing - run backend/scripts/fetch_fplreview.py first.")

    PLANS_DIR.mkdir(parents=True, exist_ok=True)
    latest_json = PLANS_DIR / "latest.json"
    snapshot = latest_snapshot(conn, season_id)
    fp = fingerprint(bootstrap, entry_id, CSV_PATH, snapshot)
    if args.if_fresh and latest_json.exists():
        prev = json.loads(latest_json.read_text())
        if prev.get("fingerprint") == fp and prev.get("entry") == entry_id:
            return  # silent: nothing the plan depends on has changed
    imported = last_import_time(conn, season_id)
    price_day = conn.execute(
        "SELECT MAX(price_day) FROM player_price_snapshots WHERE season_id = ?", (season_id,)
    ).fetchone()[0]
    conn.close()

    argv = ["--entry", str(entry_id), "--projections", str(CSV_PATH), "--weeks", str(args.weeks),
            "--time-limit", str(args.time_limit), "--max-hits", str(args.max_hits)]
    if args.free_transfers is not None:
        argv += ["--free-transfers", str(args.free_transfers)]
    # Transfers made this week that FPL has not published yet (its log shows a gameweek's moves only
    # after the deadline): one OUT>IN per line in data/assumed_transfers.txt, plus any --assume given.
    # Lines FPL has since published are skipped by the solver, so the file can be left until tidied.
    assumed = list(args.assume or [])
    assumed_file = DB_PATH.parent / "assumed_transfers.txt"
    if assumed_file.exists():
        assumed += [ln.strip() for ln in assumed_file.read_text().splitlines() if ln.strip() and not ln.startswith("#")]
    args.assume = assumed or None
    for flag in ("keep", "ban", "sell", "assume"):
        names = getattr(args, flag)
        if names:
            argv += [f"--{flag}", *names]
    out = run(buildParser().parse_args(argv))

    now = utcnow()
    meta = {
        "generated": now.strftime("%Y-%m-%d %H:%M"),
        "projections_imported": imported.strftime("%Y-%m-%d %H:%M") if imported else "never",
        "projections_mtime": fp["projections_mtime"],
        "price_day": price_day or "n/a",
    }
    report = header(meta, out) + "\n" + priceWatch(out, snapshot) + "\n" + out["report"] + "\n"
    gw_dir = PLANS_DIR / f"gw{out['gws'][0]:02d}"
    gw_dir.mkdir(exist_ok=True)
    dated = gw_dir / f"{now.strftime('%Y%m%dT%H%MZ')}.md"
    dated.write_text(report)
    (PLANS_DIR / "latest.md").write_text(report)
    latest_json.write_text(json.dumps({"entry": entry_id, "fingerprint": fp, "generated": now.isoformat(timespec="seconds"),
                                       "path": str(dated), "gws": out["gws"], "options": argv}, indent=1))

    r, s = out["result"], out["squad"]
    first = r["weeks"][0]
    players = {p["id"]: p for p in out["bootstrap"]["elements"]}
    moves = describeMoves(first["out"], first["in"], players)
    print(f"GW{first['gw']}: {moves}; captain {players[first['captain']]['web_name']}; "
          f"{s['free_transfers']} FT, bank {s['bank'] / 10:.1f}m; solver {r['status']} in {r['seconds']:.0f}s -> {dated}")


if __name__ == "__main__":
    main()
