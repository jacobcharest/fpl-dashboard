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

## Transfer plan

The optimiser keeps a current plan for the synced team in `data/plans/latest.md` (dated copies
under `data/plans/gwNN/`): the next six gameweeks of transfers, lineup and captain solved
together as one mixed-integer programme (`backend/scripts/transfer_solver.py`, PuLP + CBC, a
few seconds), against a no-transfers baseline. It respects selling prices, the bank, three per
club, free transfers rolling up to five (a wildcard or free-hit week neither spends nor earns
one) and four-point hits; chips themselves aren't modelled.

The squad it plans from is your most recent public picks **plus any transfers already confirmed
for the coming deadline** (transfers are public the moment they're made), so running it after
you've moved shows what's left to do and how many free transfers remain. The plan's first line
says when it was generated and which projections, prices and deadline it used.

```bash
backend/.venv/bin/python backend/scripts/plan_gameweek.py                       # solve now
backend/.venv/bin/python backend/scripts/plan_gameweek.py --ban Tzolis --keep Haaland
backend/.venv/bin/python backend/scripts/plan_gameweek.py --free-transfers 2   # if the estimate is off
```

To have it re-solved automatically whenever the projections, prices or your squad change,
install the timer (it ticks every half hour, offset from the projections timer, and only
solves when an input moved):

```bash
ln -s "$PWD"/systemd/fpl-plan.{service,timer} ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now fpl-plan.timer
```

Projections come from `data/fplreview-latest.csv`, which `fpl-projections.timer` captures 24h
and 2h before each deadline (and the price snapshot refreshes twice daily); force one with
`backend/scripts/fetch_fplreview.py`. `transfer_solver.py` can also be run directly with
`--entry` and `--projections` for any team, and `transfer_plan.py` is an older greedy
week-by-week planner with a built-in fallback model for when no projections file exists.

## Expert digest

`backend/scripts/fetch_experts.py` collects the week's FPL analyst content into one file so the
advice can be read next to the plan instead of hunted for on a dozen sites. It pulls each
source's feed (Fantasy Football Scout and Rotowire RSS, The False 9, AllAboutFPL, the Fantasy
Football Fix blog index, the Fantasy Football Hub's two standing guides as change-tracked page
snapshots, the LetsTalkFPL, FPL Harry and Planet FPL YouTube uploads, and the Planet FPL, Who Got
The Assist?, FPL BlackBox, Always Cheating and FPL Pod podcast feeds), keeps the last seven days,
tags each item with the gameweek it names, saves written articles as plain text under
`data/experts/articles/` and writes `data/experts/latest.md` grouped by tier and source. Items are
stored in the `expert_items` table so each is fetched once. It summarises nothing: the digest is
the reading list, the article text is the advice.

The digest opens with the week's reading list for the coming deadline, grouped into buys/sells/holds,
teams of the week and reveals, captaincy, team news, prices, and fixtures/chips, so those articles
are one scan before a deadline.

`backend/scripts/role_watch.py` runs after each pull: it screens every regular for a gap between FPL
position and actual role (attacking defenders without the defensive-contribution bonus, defensive
midfielders who live on it, midfielders with a striker's shot volume, forwards without one) from
the season's per-90 figures and FPL Review's next-week inputs, snapshots the result in the
`role_snapshots` table and writes `data/experts/roles.md` with what changed since the last snapshot:
players entering or leaving a pattern, projected minutes moving 20+ with no FPL flag, and flag changes.

`fpl-experts.timer` runs both at 08:30 and 16:30 UK daily; install it like the other units
(`ln -s "$PWD"/systemd/fpl-experts.{service,timer} ~/.config/systemd/user/ && systemctl --user
daemon-reload && systemctl --user enable --now fpl-experts.timer`). Run it by hand with
`--days N` to look further back or `--no-text` to skip article bodies. Add a source by appending
to `SOURCES` in the script: `kind` is `rss`, `youtube` (channel id), `html` (index page plus a
link regex) or `page` (fixed URLs tracked by content hash).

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
