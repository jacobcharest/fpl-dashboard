# FPL Dashboard

Local dashboard for visualizing Fantasy Premier League player and team data. See
[DESIGN.md](DESIGN.md) for the full design and current build status.

## Setup

```bash
# Backend
cd backend
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt

# Frontend
cd ../frontend
npm install
```

## Load data

First-time setup needs at least one season backfilled:

```bash
# One season:
backend/.venv/bin/python backend/scripts/backfill_history.py 2025-26

# Every known season (2016/17 - 2025/26):
backend/.venv/bin/python backend/scripts/backfill_history.py --all
```

After that, use the **"Fetch New Data"** button in the app (next to the season dropdown) to
pull the latest gameweek results for whichever season is selected — that's the weekly refresh,
no need to re-run the script by hand. It hits `POST /api/refresh/{season_id}`, which is safe to
call repeatedly (it re-ingests the season from scratch rather than trying to append).

The season currently being played is read straight from the official FPL API (one request per
player, under a minute in total), so it is up to date the moment a gameweek's results are in.
Finished seasons come from the [vaastav](https://github.com/vaastav/Fantasy-Premier-League)
community archive, the only place their per-gameweek history still lives.

### Not-yet-started seasons

A season that hasn't kicked off yet won't exist in the source archive, but FPL usually reveals
prices ahead of time. To populate one as a placeholder (previous season's results + current
season's prices, clearly flagged in the UI), run:

```bash
backend/.venv/bin/python backend/scripts/create_placeholder_season.py 2025-26 2026-27
```

No action needed once the season actually starts — the normal "Fetch New Data" button
automatically replaces the placeholder with real data and clears the flag the first time it
succeeds.

## Plan transfers

The six-week transfer planner (see DESIGN.md, "Round 16") needs an FPL Review projections file
(`data/fplreview-latest.csv` is written by "Fetch New Data" or `scripts/fetch_fplreview.py`):

```bash
# Haul upside per player-gameweek (optional, feeds --lambda)
backend/.venv/bin/python backend/scripts/simulate_upside.py data/fplreview-latest.csv data/upside.csv

# The plan: transfers, XI, captain and chips for the next six gameweeks
backend/.venv/bin/python backend/scripts/plan_transfers.py --entry 1234567 --free-transfers 1 \
    --upside data/upside.csv --lambda 1 --bench-boost auto
```

`--ft-value` sets what a banked free transfer is worth (default `2,1.25,0.75,0.25` for the 2nd
to 5th; `0` to plainly maximise projections), `--max-transfers 9=0` tests rolling,
`--force-in`/`--force-out` pin moves, `--money-value` is what £1m of team value is worth in
points (default 1.5, with FPL Review's expected price moves applied; `--no-price-moves` to
ignore them). `--help` lists the rest.

**Expert signals** are on by default (`--no-experts` turns them all off). Each one fails
soft with a warning, so a site being down never costs you the plan:

- **Solio blend.** Solio Analytics' public projections for next gameweek (about 60-100
  players) are blended into FPL Review's, weighted by each model's season-to-date error on
  [FPL Bench](https://www.fplbench.com/). `--no-solio` skips it, `--solio-weight 0.4` fixes
  the weight.
- **Robustness check.** If the plan makes a move this week, it is re-scored under FPL Review
  alone and Solio alone against a forced roll. The verdict says whether the move wins under
  both. If the plan rolls, it reports what each model alone would do.
- **Availability.** FPL's injury flags are compared with the minutes FPL Review assumed. A
  flag worse than FPL Review priced in scales next week's projection (`--no-availability`).
- **Elite moves.** The top `--elite 300` managers on LiveFPL's all-time list are read from
  the FPL API (picks cached in `data/elite/`). Their net buys and sales over the last
  gameweek are reported, and any player they bought heavily (`--elite-buy`, 5%) or hold
  widely (`--elite-own`, 30%) joins the candidate pool. `--elite 0` skips it.

### Edges beyond the projections

Three more inputs sit on top of the planner (DESIGN.md, "Round 17"): the mini-league, the
market and the calendar. `weekly_edges.py` writes them up as one Markdown report for the weekly
plan, with a JSON twin:

```bash
# Plans to compare: the planner's own answer, plus any moves you want weighed against it
backend/.venv/bin/python backend/scripts/plan_transfers.py --entry 1234567 --free-transfers 1 \
    --json plan_roll.json
backend/.venv/bin/python backend/scripts/plan_transfers.py --entry 1234567 --free-transfers 1 \
    --force-in 14=201666 --force-out 14=112520 --json plan_barnes.json

backend/.venv/bin/python backend/scripts/weekly_edges.py --entry 1234567 --league 830675 \
    --csv data/fplreview-latest.csv --out fpl/edges-gw14 \
    --plan roll=plan_roll.json --plan "Palmer→Barnes=plan_barnes.json"
```

- **League (game theory).** Every rival's gap, free transfers (reconstructed from their
  transfer history), chips left, captain and week-to-week volatility against you. Each plan,
  and the baseline XI with each of its top four captains, is simulated to the end of the
  season for expected finishing position and chance of first. A table of differentials and
  cover gives, per player, the points-equivalent of the variance he adds against the rivals who
  matter: positive when chasing a rival who doesn't own him, or leading one who does.
  `plan_transfers.py --league-id 830675` adds those numbers to the optimiser's objective
  (`--league-objective win` aims at first place rather than expected rank, `--league-weight`
  scales them).
- **Market (player takes).** Where FPL Review's projections disagree with the crowd (ownership
  and FPL's own `ep_next` at the same price) and, with odds, with the bookmakers: anytime
  goalscorer per player and clean sheet per team, de-vigged, next to the model's
  `1 - exp(-xG)` and `xCS`. Each disagreement lists the leads to check: minutes, fitness
  news, penalties and set pieces, transfer traffic. `--odds api` reads The Odds API
  (`ODDS_API_KEY` in the environment; about 12 credits a week from the free 500); `--odds csv
  --odds-csv odds.csv` takes prices typed in from any odds site (`market,name,price[,price_no]`
  with `anytime` or `clean_sheet`).
- **Strategy.** Blanks and doubles from the fixture list, with hold/play advice for each chip
  still in hand (and which chips the rivals must burn before GW19); price changes due tonight
  and within three nights for the squad and the plan's targets, from FPL's own
  `price_change_projections` with FPL Review's progress beside it; and the free-transfer
  trajectory under the plan, flagging rolls that would be wasted at the cap and midweek
  deadlines.

## Highlight your own team

Enter your FPL team id in the **"My team id"** box in the toolbar and press **"Sync My Team"** to
mark your 15 players on the player table (captain and vice-captain get a `C`/`V` badge; bench
players are dimmed). Your team id is the number in your team's URL, e.g.
`fantasy.premierleague.com/entry/1234567/event/1`.

This only ever reads FPL's public API - it never asks for, stores, or sends your FPL login. That
has one consequence worth knowing: **a squad only becomes readable once its gameweek kicks off.**
Syncing before then saves and validates your team id and tells you when picks unlock; press the
same button again after kickoff to pull the squad. Re-sync whenever you make transfers.

## Projections

The dashboard can show forward-looking expected points beside the historical stats. Import a
projections CSV and the player table gains **xP** and **xMins** columns, summed over the
gameweeks you tick in the Projections panel:

```bash
backend/.venv/bin/python backend/scripts/import_projections.py 2026-27 ~/Downloads/fplreview.csv
```

Pass `--source <name>` to hold more than one model at once. The dashboard shows the first source
loaded for the season; the others stay in the database for comparison via the API.

The parser sniffs the layout rather than requiring a fixed one - long format (a `gw` column plus
`xp`) and wide format (`1_Pts`, `2_Pts`, ... or `gw1`, `gw2`, ...) both work, with optional
`1_xMins`-style columns. Players are matched by `code` when the file has one, otherwise by name
plus team against the live FPL API. **Anything it can't match is reported, never silently
dropped** - a name that's ambiguous across two players (there are several every season) is listed
rather than guessed at.

**FPL Review is fetched for you.** For the live season, "Fetch New Data" also opens FPL Review's
free planner in a headless browser, reads its projections (six gameweeks ahead) and imports them -
at most once every three hours, and only once you've synced a team id, which FPL Review asks
for. The result shows beside the refresh message; if it fails, the stats refresh still succeeds.
To force it by hand:

```bash
backend/.venv/bin/python backend/scripts/fetch_fplreview.py
```

**FPL Review only shows upcoming gameweeks**, so a gameweek's projections have to be captured
before its deadline - afterwards they can't be had, and the League page's projected scores for
that week stay blank. Install the timer and it's automatic: it checks every half hour and fetches
about 24 hours and again about 2 hours before each deadline (read from FPL's calendar, so moving
deadlines are handled), retrying if a fetch fails:

```bash
ln -s "$PWD"/systemd/fpl-projections.{service,timer} ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now fpl-projections.timer
```

It needs Chrome or Chromium and a matching `chromedriver` on the machine running the backend. If
FPL Review changes its page and this breaks, the manual route still works: run
`backend/scripts/fplreview_export.js` in the browser console (instructions at the top of that
file) and import the download with the command above. Premium members can import their own CSV
download the same way, which reaches 14 gameweeks ahead.

Projections are stored per gameweek, so changing the window re-sums them without re-importing.
With no projections loaded the columns are absent entirely rather than showing empty cells.

A **Projections** view (in the **View** dropdown) totals each player's projections over a
gameweek window - **xP**, **xG** and **xA** summed, **xMins** averaged, and **xCS** / **xDC**
(per-match clean-sheet and defensive-contribution probabilities) summed so they read as expected
counts over the window - sortable and filterable like the main tables. Beside the price sit two
rates for comparing players across window lengths: **xP/GW** (xP over the gameweeks the source
projected inside the window) and **xP/£/GW** (that rate per £m of current price). Which of these a source
fills depends on the file: FPL Review's export carries all of them, a points-only file just xP.
The Players table's **adjPts** goes one step past xPts: the same expected points, re-valued as
if every match had been against an average side (team attack/defence ratings fitted from the
season's xG). Above xPts means a hard run so far, below a kind one. Backtested over four seasons
it predicts the next six gameweeks much better than actual points and marginally better than
xPts - `backend/scripts/backtest_adjusted_points.py` reproduces the numbers.

(The Players table has an **SoS** column too, looking backwards: the average difficulty of the
matches a player's stats came from, following whatever gameweek ranges and filters are set.)
**SoS** is the strength of schedule over the ticked weeks - the average of FPL's fixture
difficulty ratings, 1 easy to 5 hard, so lower is kinder; hover a value to see the fixtures.
Its controls sit in a bar above it: a **Weeks** row with one tick box per gameweek the source
covers (which also drives the Players board's xP column, so the two never disagree; any set works, so you
can skip a blank or a bad fixture) and a **Position** filter independent of the board's own. The
next six unplayed gameweeks start ticked and **All** / **None** reset the row; already-played
weeks are dimmed. When the imported file doesn't cover every ticked week the panel says so and
totals only the gameweeks it has.

## Prices

Switch **View** to **Prices** for every player's price, how it has moved, and the transfer
traffic behind it - plus, once you've synced your team, what your squad is really worth.

FPL changes prices once a night on net transfers, and you only keep **half of any rise** (rounded
down to £0.1m) while wearing all of any fall. So the page shows two numbers for your squad:
**Team value** (FPL's own figure - market prices plus bank) and **Sale value** (what you could
actually spend). What you paid for each player is rebuilt from your public transfer history
whenever you press "Sync My Team" - still no login involved.

**Pressure** is net transfers since a player's price last changed, as a share of the managers
who own them: sort by it to see who the market is piling into or out of. It's a ranking signal,
not a prediction - FPL doesn't publish its thresholds.

**FPLR Δ%** is FPL Review's own estimate of how close each player is to a change (+100% about to
rise, −100% about to fall), read whenever projections are fetched. It's their model, shown
beside Pressure for comparison; neither is a guarantee.

FPL's API keeps no price history, so the dashboard records its own, one snapshot per day. Opening
the page or pressing "Fetch New Data" takes one; to avoid missing days when you don't open it,
install the timer (02:30 and 23:30 UK, either side of the nightly change):

```bash
ln -s "$PWD"/systemd/fpl-prices-snapshot.{service,timer} ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now fpl-prices-snapshot.timer
```

Or take one by hand: `backend/.venv/bin/python backend/scripts/snapshot_prices.py`. The
**Δ Day** / **Δ Week** columns fill in once there's an earlier snapshot to compare against.

## League

Switch **View** to **League** to follow your private mini-league. It's read from your synced
team, so "Sync My Team" is the only setup. Pick a gameweek to see the table as it stood that
week - rank and movement, gameweek points, projected points, chip played, transfers and hits,
chips used so far, season total - and below it every team's lineup as they picked it, with each
player's projected and actual points, captain and vice, and the bench.

A gameweek in play shows live points (before automatic subs and bonus). Projected points come
from whichever projections file was loaded when that gameweek's lineups were first fetched, and
are kept from then on - so import your projections **before** the deadline, and gameweeks from
before your first import stay blank. Importing a new file only replaces the gameweeks it covers.

To size up the week once the deadline has passed and everyone's picks are public, run the
comparison script against a projections file saved before the deadline:

```bash
backend/.venv/bin/python backend/scripts/compare_league.py --entry 1234567 --csv data/fplreview-latest.csv
```

It prints a table of every squad's projected points as picked (chip and captain included), its
90th and 95th percentile ceiling, the chance it outscores yours this week and the chance it sits
above you afterwards, your odds of each finishing rank, and for each rival the players that
separate the two of you. The odds come from simulating the whole gameweek once, jointly, with
`scripts/simulate_upside.py`: teammates share their side's goals and clean sheets, opponents
pull against each other, and a player you both own cancels out exactly. Captaincy falls to the
vice and the bench comes on for non-appearing starters as FPL does. `--league` picks a league
other than your smallest, `--gw` a finished gameweek (useful with an older snapshot to see how a
week was expected to go), `--independent` the old no-correlation model for comparison.

## Run

```bash
./run.sh
```

Starts both servers (backend on :8000, frontend on :5173) and stops both on Ctrl+C. Or run them
separately:

```bash
# Backend (from backend/)
.venv/bin/uvicorn app.main:app --reload --port 8000

# Frontend (from frontend/)
npm run dev
```

## Or start nothing, and just open the bookmark

`systemd/` holds a socket unit and a service, the same shape as the fantasy-football draft
dashboard. systemd owns `:8767` and starts the backend on the first connection, so the page works
from cold with nothing running. The backend serves the built frontend same-origin, so that one
port is the whole app:

```bash
(cd frontend && npm run build)
ln -s "$PWD"/systemd/fpl-dashboard.{socket,service} ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now fpl-dashboard.socket
```

Then, from any device on the tailnet:

- <http://fantasy-laptop:8767/> (MagicDNS), or
- <http://100.72.210.79:8767/>

(Not from this laptop itself: its tailscaled runs in userspace-networking mode, so it cannot dial
its own Tailscale address or resolve MagicDNS names. Use <http://localhost:8767/> here.)

It stops itself after `FPL_IDLE_TIMEOUT` seconds (900 in the unit) with no HTTP request and
respawns on the next visit. Nothing is lost: all state is in `data/fpl.db`.

`:8767` for the bookmark, `:8000`/`:5173` for `./run.sh`, deliberately separate, so a running
dev session and the always-on instance never fight over a port. `./run.sh` is unchanged: Vite
proxies `/api` to `:8000` (see `frontend/vite.config.ts`), which is why the API client uses
relative URLs.

**After changing the frontend**, rebuild so the systemd instance picks it up (the backend picks up
its own changes on the next idle respawn, or `systemctl --user restart fpl-dashboard.service`):

```bash
(cd frontend && npm run build)
```
