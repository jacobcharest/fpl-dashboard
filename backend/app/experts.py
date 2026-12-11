"""Expert signals layered on top of the FPL Review projections.

Three sources, each optional and each failing soft (a warning, never a lost plan):

- **Solio Analytics**, a second projection model built on betting-market odds. Its
  public page (``fpl.solioanalytics.com/api/data/latest``, refreshed every 4 hours)
  lists next gameweek's projected points for roughly the top 60-100 players across its
  tables. Where both models cover a player, the planner blends them; the gap between
  them is also used to test whether a transfer still wins under either model alone.
- **FPL Bench** (``fplbench.com``), an independent per-gameweek accuracy benchmark of
  projection providers. Its RMSE scores set the blend weights.
- **LiveFPL's elite list** (the 1000 best managers of all time by multi-season rank),
  read for entry ids; their squads come from the official FPL API. Their net buys and
  sales over the last gameweek are a "smart money" check on the plan.

A fourth check needs no outside site: FPL's own availability flags against the minutes
FPL Review assumed, for news that arrived after the projections were pulled.
"""

import json
import re
import statistics
import sys
import unicodedata
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path

from app.optimizer import Player

SOLIO_URL = "https://fpl.solioanalytics.com/api/data/latest"
BENCH_URL = "https://www.fplbench.com/"
ELITE_URL = "https://plan.livefpl.net/elite"
FPL_API = "https://fantasy.premierleague.com/api"
USER_AGENT = "Mozilla/5.0 (compatible; fpl-dashboard)"

PRIMARY_SLUG = "fpl-review-free"
SOLIO_SLUG = "solio-analytics"
WEIGHT_BOUNDS = (0.3, 0.7)


def _fetch(url: str, timeout: int = 30) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="replace")


def _norm(name: str) -> str:
    """Accent- and case-folded name, so Solio's 'Vuskovic' meets FPL's 'Vušković'."""
    ascii_name = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
    return ascii_name.lower().strip()


def warn(msg: str) -> None:
    print(f"warning: {msg}", file=sys.stderr)


# --------------------------------------------------------------------------- Solio


class _TableParser(HTMLParser):
    """Every <table> on a page as a list of rows of cell text."""

    def __init__(self):
        super().__init__()
        self.tables: list[list[list[str]]] = []
        self._row: list[str] | None = None
        self._cell: str | None = None

    def handle_starttag(self, tag, attrs):
        if tag == "table":
            self.tables.append([])
        elif tag == "tr":
            self._row = []
        elif tag in ("td", "th"):
            self._cell = ""

    def handle_endtag(self, tag):
        if tag in ("td", "th") and self._row is not None and self._cell is not None:
            self._row.append(" ".join(self._cell.split()))
            self._cell = None
        elif tag == "tr" and self._row is not None and self.tables:
            self.tables[-1].append(self._row)
            self._row = None

    def handle_data(self, data):
        if self._cell is not None:
            self._cell += data


@dataclass
class SolioSnapshot:
    gameweek: int
    generated: str
    xp: dict[tuple[str, str], float]  # (normalised name, team short name) -> points


def parse_solio(page: str) -> SolioSnapshot:
    """Next gameweek's projected points from Solio's public page.

    Parameters
    ----------
    page : str
        HTML of ``SOLIO_URL``.

    Returns
    -------
    SolioSnapshot
        Projected points for every player in any table with a 'Proj. Points' column.
    """
    m = re.search(r"Gameweek (\d+)", page)
    if not m:
        raise ValueError("Solio page has no gameweek in it")
    gen = re.search(r"Generated at ([0-9T:.\-]+Z)", page)
    parser = _TableParser()
    parser.feed(page)
    xp = {}
    for table in parser.tables:
        if not table or "Player" not in table[0] or "Proj. Points" not in table[0]:
            continue
        header = table[0]
        for row in table[1:]:
            rec = dict(zip(header, row))
            try:
                xp[(_norm(rec["Player"]), rec["Team"])] = float(rec["Proj. Points"])
            except (KeyError, ValueError):
                continue
    if not xp:
        raise ValueError("Solio page has no projection tables (layout changed?)")
    return SolioSnapshot(
        gameweek=int(m.group(1)), generated=gen.group(1) if gen else "", xp=xp
    )


def fetch_solio() -> SolioSnapshot:
    return parse_solio(_fetch(SOLIO_URL))


# --------------------------------------------------------------------------- FPL Bench


def parse_bench(page: str) -> dict[str, dict[str, float]]:
    """Season-to-date mean of each FPL Bench metric, per provider.

    Parameters
    ----------
    page : str
        HTML of ``BENCH_URL``; the per-gameweek metrics are embedded in its page data.

    Returns
    -------
    dict[str, dict[str, float]]
        provider slug -> metric name (``rmse``, ``mae``, ...) -> mean over gameweeks,
        plus ``n`` (gameweeks scored).
    """
    text = page.replace('\\"', '"')
    start = text.find('"metrics":[')
    if start < 0:
        raise ValueError("FPL Bench page has no metrics (layout changed?)")
    i = start + len('"metrics":')
    depth = 0
    for j in range(i, len(text)):
        if text[j] == "[":
            depth += 1
        elif text[j] == "]":
            depth -= 1
            if depth == 0:
                break
    rows = json.loads(text[i : j + 1])
    latest = max(r["season"] for r in rows)
    acc: dict[str, dict[str, list[float]]] = {}
    for r in rows:
        if r["season"] == latest:
            acc.setdefault(r["provider_slug"], {}).setdefault(r["name"], []).append(
                r["value"]
            )
    out = {}
    for slug, metrics in acc.items():
        out[slug] = {k: statistics.fmean(v) for k, v in metrics.items()}
        out[slug]["n"] = float(len(metrics.get("rmse", [])))
    return out


def blend_weight(bench: dict[str, dict[str, float]] | None) -> tuple[float, str]:
    """Weight on Solio in the blend, from inverse mean squared error.

    Returns
    -------
    tuple[float, str]
        The weight (clamped to ``WEIGHT_BOUNDS``) and a line saying where it came from.
    """
    try:
        r_fplr = bench[PRIMARY_SLUG]["rmse"]
        r_solio = bench[SOLIO_SLUG]["rmse"]
    except (TypeError, KeyError):
        return 0.5, "FPL Bench unavailable, equal weights"
    w = (1 / r_solio**2) / (1 / r_solio**2 + 1 / r_fplr**2)
    w = min(max(w, WEIGHT_BOUNDS[0]), WEIGHT_BOUNDS[1])
    n = int(bench[SOLIO_SLUG].get("n", 0))
    return w, (
        f"FPL Bench RMSE over {n} GWs: FPL Review free {r_fplr:.3f}, "
        f"Solio {r_solio:.3f}"
    )


def fetch_bench() -> dict[str, dict[str, float]]:
    return parse_bench(_fetch(BENCH_URL))


# --------------------------------------------------------------------------- blend


@dataclass
class Disagreement:
    player: Player
    fplr: float
    solio: float
    blended: float


@dataclass
class BlendResult:
    gameweek: int
    weight: float
    weight_source: str
    offset: float  # mean Solio minus FPL Review on the matched players, removed
    matched: int
    unmatched: list[str]
    rows: list[Disagreement]
    # Per-player projections for the robustness check: code -> points for the week.
    fplr_xp: dict[int, float] = field(default_factory=dict)
    solio_xp: dict[int, float] = field(default_factory=dict)


def apply_blend(
    players: list[Player], solio: SolioSnapshot, weight: float, weight_source: str = ""
) -> BlendResult:
    """Blend Solio into the FPL Review projection for the gameweek Solio covers.

    Solio's public page lists only its top players, so the set is chosen on Solio's own
    numbers and reads high against FPL Review (a selection effect, plus any difference
    in scale). The mean gap over the matched players is removed before blending, so
    covered players aren't lifted over uncovered ones just for being listed.

    Parameters
    ----------
    players : list[Player]
        Modified in place: ``xp[gw]`` becomes the blend for matched players.
    solio : SolioSnapshot
        Parsed Solio page.
    weight : float
        Weight on Solio, 0..1.
    weight_source : str
        Where the weight came from, carried into the result for the report.

    Returns
    -------
    BlendResult
        What was blended, with each matched player's two projections.
    """
    gw = solio.gameweek
    index = {(_norm(p.name), p.team): p for p in players}
    pairs = []
    unmatched = []
    for key, val in solio.xp.items():
        p = index.get(key)
        if p is None or gw not in p.xp:
            unmatched.append(f"{key[0]} ({key[1]})")
            continue
        pairs.append((p, p.xp[gw], val))
    offset = statistics.fmean(s - f for _, f, s in pairs) if pairs else 0.0
    rows = []
    result = BlendResult(
        gameweek=gw,
        weight=weight,
        weight_source=weight_source,
        offset=offset,
        matched=len(pairs),
        unmatched=unmatched,
        rows=rows,
    )
    for p, fplr, sol in pairs:
        adj = max(0.0, sol - offset)
        p.xp[gw] = (1 - weight) * fplr + weight * adj
        rows.append(Disagreement(p, fplr, adj, p.xp[gw]))
        result.fplr_xp[p.code] = fplr
        result.solio_xp[p.code] = adj
    rows.sort(key=lambda d: -abs(d.solio - d.fplr))
    return result


# ------------------------------------------------------------------------ availability


@dataclass
class AvailabilityFlag:
    player: Player
    chance: int  # FPL's chance of playing next round, percent
    news: str
    assumed: float  # share of a full game FPL Review's xMins implies
    before: float
    after: float


def apply_availability(
    players: list[Player], bootstrap: dict, gameweek: int, slack: float = 0.15
) -> list[AvailabilityFlag]:
    """Scale next week's projection where FPL's flag is worse than FPL Review assumed.

    FPL Review folds availability into its expected minutes, but only as of its last
    pull. When FPL's ``chance_of_playing_next_round`` is more than ``slack`` below the
    share of a full game implied by ``xMins`` (taken as ``xMins / 85``), the projection
    is scaled by the ratio. A flag that FPL Review already priced in changes nothing.

    Parameters
    ----------
    players : list[Player]
        Modified in place for ``gameweek``.
    bootstrap : dict
        FPL ``bootstrap-static`` payload.
    gameweek : int
        The week the flags refer to (the next deadline).
    slack : float
        How far below FPL Review's assumption a flag must be before it counts.

    Returns
    -------
    list[AvailabilityFlag]
        Every flagged player held in the projections, adjusted or not.
    """
    by_code = {p.code: p for p in players}
    flags = []
    for e in bootstrap["elements"]:
        chance = e.get("chance_of_playing_next_round")
        p = by_code.get(e["code"])
        if chance is None or chance >= 100 or p is None or gameweek not in p.xp:
            continue
        xmins = p.xmins.get(gameweek)
        assumed = min(1.0, xmins / 85) if xmins is not None else 1.0
        before = p.xp[gameweek]
        c = chance / 100
        if c < assumed - slack and assumed > 0:
            p.xp[gameweek] = before * c / assumed
            if gameweek in p.upside:
                p.upside[gameweek] *= c / assumed
        flags.append(
            AvailabilityFlag(
                p, chance, e.get("news") or "", assumed, before, p.xp[gameweek]
            )
        )
    flags.sort(key=lambda f: f.after - f.before)
    return flags


# --------------------------------------------------------------------------- elite


def parse_elite(page: str) -> list[tuple[int, str, float]]:
    """(entry id, name, all-time score) for LiveFPL's elite managers, best first."""
    rows = re.findall(
        r'entry/(\d+)/history"[^>]*>([^<]*)</a></td>\s*<td>([\d.]+)</td>', page
    )
    if not rows:
        raise ValueError("LiveFPL elite page has no managers (layout changed?)")
    return [(int(i), n.strip(), float(s)) for i, n, s in rows]


@dataclass
class EliteStat:
    player: Player | None
    element: int
    owned: float  # share of the elite holding him this gameweek
    owned_before: float  # ... and the gameweek before
    captained: float
    overall: float  # FPL's selected_by_percent, as a share

    @property
    def net(self) -> float:
        return self.owned - self.owned_before


@dataclass
class EliteSignal:
    gameweek: int
    managers: int  # counted (Free Hit squads and missing entries left out)
    stats: dict[int, EliteStat]  # code -> stat


def _picks(entry: int, event: int) -> dict | None:
    try:
        return json.loads(_fetch(f"{FPL_API}/entry/{entry}/event/{event}/picks/", 20))
    except Exception:
        return None


def elite_signal(
    entries: list[int],
    bootstrap: dict,
    event: int,
    players: list[Player],
    cache_dir: Path | None = None,
    workers: int = 8,
) -> EliteSignal:
    """Elite ownership, captaincy and net transfers from their public picks.

    Picks become public at each deadline, so this reads the gameweek in play (``event``)
    against the one before: what the elite did *last* week, not this. A manager on a
    Free Hit in either week is left out, since that squad reverts.

    Parameters
    ----------
    entries : list[int]
        FPL entry ids, e.g. from ``parse_elite``.
    bootstrap : dict
        FPL ``bootstrap-static`` payload.
    event : int
        The gameweek in play.
    players : list[Player]
        For attaching projections to the stats.
    cache_dir : Path, optional
        Picks are cached here per entry and gameweek; a finished week's picks never
        change.
    workers : int
        Concurrent requests to the FPL API.

    Returns
    -------
    EliteSignal
    """

    def load(entry: int, ev: int) -> dict | None:
        path = cache_dir / f"{ev}-{entry}.json" if cache_dir else None
        if path and path.exists():
            return json.loads(path.read_text())
        data = _picks(entry, ev)
        if data is not None and path:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                json.dumps(
                    {"active_chip": data.get("active_chip"), "picks": data["picks"]}
                )
            )
        return data

    jobs = [(e, ev) for e in entries for ev in (event, event - 1)]
    with ThreadPoolExecutor(workers) as pool:
        got = dict(zip(jobs, pool.map(lambda j: load(*j), jobs)))

    now: dict[int, int] = {}
    before: dict[int, int] = {}
    cap: dict[int, int] = {}
    n = 0
    for e in entries:
        a, b = got[(e, event)], got[(e, event - 1)]
        if not a or not b or "freehit" in (a.get("active_chip"), b.get("active_chip")):
            continue
        n += 1
        for pk in a["picks"]:
            now[pk["element"]] = now.get(pk["element"], 0) + 1
            if pk.get("is_captain"):
                cap[pk["element"]] = cap.get(pk["element"], 0) + 1
        for pk in b["picks"]:
            before[pk["element"]] = before.get(pk["element"], 0) + 1
    if n == 0:
        raise RuntimeError("no elite picks could be read")
    by_code = {p.code: p for p in players}
    stats = {}
    for el in bootstrap["elements"]:
        i = el["id"]
        if i not in now and i not in before:
            continue
        stats[el["code"]] = EliteStat(
            player=by_code.get(el["code"]),
            element=i,
            owned=now.get(i, 0) / n,
            owned_before=before.get(i, 0) / n,
            captained=cap.get(i, 0) / n,
            overall=float(el.get("selected_by_percent") or 0) / 100,
        )
    return EliteSignal(gameweek=event, managers=n, stats=stats)


def fetch_elite_entries(limit: int) -> list[int]:
    return [e for e, _, _ in parse_elite(_fetch(ELITE_URL, 60))[:limit]]
