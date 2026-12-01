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


def fingerprint(bootstrap, entry_id, csv_path):
    """What the plan depends on, hashed: projections file, prices/flags, the team's transfers,
    and which gameweek is next. Any change means the last plan may be stale."""
    prices = hashlib.sha1()
    for e in sorted(bootstrap["elements"], key=lambda e: e["id"]):
        prices.update(f"{e['id']}:{e['now_cost']}:{e['status']}:{e['chance_of_playing_next_round']};".encode())
    transfers = fetchJson(f"{API_BASE}/entry/{entry_id}/transfers/")
    last_transfer = max((t["time"] for t in transfers), default="")
    nxt = next((e["id"] for e in bootstrap["events"] if e["is_next"]), None)
    return {
        "projections_mtime": datetime.fromtimestamp(csv_path.stat().st_mtime, timezone.utc).isoformat(timespec="seconds"),
        "prices_sha1": prices.hexdigest(),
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
    fp = fingerprint(bootstrap, entry_id, CSV_PATH)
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
    for flag in ("keep", "ban", "sell"):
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
    report = header(meta, out) + "\n" + out["report"] + "\n"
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
    moves = ", ".join(f"{players[o]['web_name']} -> {players[i]['web_name']}" for o, i in zip(first["out"], first["in"])) or "roll"
    print(f"GW{first['gw']}: {moves}; captain {players[first['captain']]['web_name']}; "
          f"{s['free_transfers']} FT, bank {s['bank'] / 10:.1f}m; solver {r['status']} in {r['seconds']:.0f}s -> {dated}")


if __name__ == "__main__":
    main()
