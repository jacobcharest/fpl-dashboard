#!/usr/bin/env python3
"""Screen the player pool for gaps between FPL position and actual role, and report changes.

FPL scores a player by his listed position, but what he does on the pitch decides the points:
a defender used as a winger lives on assists and clean sheets and never sees the defensive-
contribution bonus; a midfielder used as a striker gets five a goal and the clean-sheet point.
This script rates every regular on this season's per-90 numbers (from the FPL API) and FPL
Review's inputs for the next gameweek (xG, xA, xCS, xDC, xMins), sorts them into the four
patterns that matter, keeps a weekly snapshot in SQLite (role_snapshots) and writes
data/experts/roles.md with the current lists and, above them, what changed since the last
snapshot: players entering or leaving a pattern, and anyone whose projected minutes moved by
more than 20 in a week with no FPL flag to explain it (the Hill/Ødegaard case).

    backend/.venv/bin/python backend/scripts/role_watch.py
"""
from __future__ import annotations

import csv
import json
import sqlite3
import sys
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DB = ROOT / "data" / "fpl.db"
CSV = ROOT / "data" / "fplreview-latest.csv"
OUT = ROOT / "data" / "experts" / "roles.md"
API = "https://fantasy.premierleague.com/api"
MIN_MINUTES = 540
POS = {1: "GK", 2: "DEF", 3: "MID", 4: "FWD"}

# Pattern thresholds, per 90 minutes over the season.
ATTACKING_DEF_XGI = 0.20   # defenders creating/scoring like midfielders
ATTACKING_DEF_DC = 8.0     # ...and too few defensive actions for the 10-action bonus
DEFENSIVE_MID_DC = 11.0    # midfielders near the 12-action bonus threshold
DEFENSIVE_MID_XGI = 0.20
STRIKER_MID_XG = 0.30      # midfielders with a striker's shot volume
WEAK_FWD_XG = 0.38         # forwards without one


def fetch(url):
    with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"}), timeout=30) as r:
        return json.loads(r.read())


def fnum(x, default=0.0):
    try:
        return float(x)
    except (TypeError, ValueError):
        return default


def main() -> int:
    boot = fetch(f"{API}/bootstrap-static/")
    teams = {t["id"]: t["short_name"] for t in boot["teams"]}
    nxt = next((e for e in boot["events"] if e["is_next"]), None)
    gw = nxt["id"] if nxt else 0
    proj = {}
    if CSV.exists():
        for r in csv.DictReader(open(CSV)):
            if r["code"].strip().isdigit() and f"{gw}_Pts" in r:
                proj[int(r["code"])] = r
    rows = []
    for e in boot["elements"]:
        if e["minutes"] < MIN_MINUTES or e["element_type"] == 1:
            continue
        p = proj.get(e["code"], {})
        rows.append(dict(
            id=e["id"], name=e["web_name"], team=teams[e["team"]], pos=POS[e["element_type"]], price=e["now_cost"] / 10,
            own=fnum(e["selected_by_percent"]), xgi90=fnum(e.get("expected_goal_involvements_per_90")),
            xg90=fnum(e.get("expected_goals_per_90")), xa90=fnum(e.get("expected_assists_per_90")),
            dc90=fnum(e.get("defensive_contribution_per_90")), status=e["status"], news=e["news"] or "",
            xmins=fnum(p.get(f"{gw}_xMins"), None) if p else None, xp=fnum(p.get(f"{gw}_Pts"), None) if p else None,
            xa=fnum(p.get(f"{gw}_xA"), None) if p else None, xdc=fnum(p.get(f"{gw}_xDC"), None) if p else None,
        ))
    patterns = {
        "attacking_def": [r for r in rows if r["pos"] == "DEF" and r["xgi90"] >= ATTACKING_DEF_XGI and r["dc90"] < ATTACKING_DEF_DC],
        "defensive_mid": [r for r in rows if r["pos"] == "MID" and r["dc90"] >= DEFENSIVE_MID_DC and r["xgi90"] < DEFENSIVE_MID_XGI],
        "striker_mid": [r for r in rows if r["pos"] == "MID" and r["xg90"] >= STRIKER_MID_XG],
        "weak_fwd": [r for r in rows if r["pos"] == "FWD" and r["xg90"] < WEAK_FWD_XG],
    }
    titles = {
        "attacking_def": "Defenders playing as attackers (assists and clean sheets, no defensive-contribution bonus)",
        "defensive_mid": "Midfielders playing as defenders (bonus most weeks, few goals)",
        "striker_mid": "Midfielders with a striker's shot volume (five a goal plus the clean-sheet point)",
        "weak_fwd": "Forwards without a striker's output (four a goal and not many of them)",
    }

    conn = sqlite3.connect(DB)
    conn.execute("""CREATE TABLE IF NOT EXISTS role_snapshots (
        taken_at TEXT NOT NULL, gameweek INTEGER, player_id INTEGER NOT NULL, name TEXT, team TEXT, pos TEXT,
        pattern TEXT, xgi90 REAL, dc90 REAL, xg90 REAL, xmins REAL, xp REAL, status TEXT,
        PRIMARY KEY (taken_at, player_id))""")
    last_taken = conn.execute("SELECT MAX(taken_at) FROM role_snapshots").fetchone()[0]
    previous = {}
    if last_taken:
        for pid, pattern, xmins, status in conn.execute(
                "SELECT player_id, pattern, xmins, status FROM role_snapshots WHERE taken_at = ?", (last_taken,)):
            previous[pid] = (pattern, xmins, status)
    now = datetime.now(timezone.utc).isoformat()
    pattern_of = {}
    for key, lst in patterns.items():
        for r in lst:
            pattern_of.setdefault(r["id"], key)
    for r in rows:
        conn.execute("INSERT OR REPLACE INTO role_snapshots VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                     (now, gw, r["id"], r["name"], r["team"], r["pos"], pattern_of.get(r["id"]), r["xgi90"], r["dc90"],
                      r["xg90"], r["xmins"], r["xp"], r["status"]))
    conn.commit()

    changes = []
    if previous:
        for r in rows:
            prev = previous.get(r["id"])
            cur_pat = pattern_of.get(r["id"])
            if prev is None:
                continue
            prev_pat, prev_xmins, prev_status = prev
            if cur_pat != prev_pat:
                changes.append(f"- {r['name']} ({r['team']}, {r['pos']} {r['price']:.1f}): "
                               f"{'now ' + titles[cur_pat].split(' (')[0].lower() if cur_pat else 'no longer ' + titles[prev_pat].split(' (')[0].lower()}")
            if r["xmins"] is not None and prev_xmins is not None and abs(r["xmins"] - prev_xmins) >= 20 and r["status"] == "a":
                changes.append(f"- {r['name']} ({r['team']}): projected minutes {prev_xmins:.0f} -> {r['xmins']:.0f} with no FPL flag; check the press conference")
            if r["status"] != prev_status:
                changes.append(f"- {r['name']} ({r['team']}): FPL status {prev_status} -> {r['status']}{(': ' + r['news'][:60]) if r['news'] else ''}")

    lines = [f"_Role watch for GW{gw}, {now[:16].replace('T', ' ')} UTC. Season per-90 figures from the FPL API; next-week inputs from FPL Review. "
             f"Compared with the snapshot of {last_taken[:10] if last_taken else 'none (first run)'}._", ""]
    lines += ["## Changes since last snapshot", ""] + (changes or ["- Nothing has changed pattern, minutes or flag."]) + [""]
    for key in ("attacking_def", "defensive_mid", "striker_mid", "weak_fwd"):
        lst = patterns[key]
        sort_key = {"attacking_def": lambda r: -r["xgi90"], "defensive_mid": lambda r: -r["dc90"],
                    "striker_mid": lambda r: -r["xg90"], "weak_fwd": lambda r: r["xg90"]}[key]
        lines += [f"## {titles[key]}", ""]
        for r in sorted(lst, key=sort_key)[:12]:
            nxt_bits = f" | GW{gw}: xP {r['xp']:.1f}, {r['xmins']:.0f} min, xA {r['xa']:.2f}, DC bonus {r['xdc'] * 100:.0f}%" if r["xp"] is not None else ""
            lines.append(f"- {r['name']} ({r['team']}, {r['price']:.1f}m, {r['own']:.1f}% owned): xGI/90 {r['xgi90']:.2f}, xG/90 {r['xg90']:.2f}, "
                         f"defensive actions/90 {r['dc90']:.1f}{nxt_bits}{' | ' + r['news'] if r['news'] else ''}")
        lines.append("")
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text("\n".join(lines))
    print(f"roles: {sum(len(v) for v in patterns.values())} players in patterns, {len(changes)} change(s) -> {OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
