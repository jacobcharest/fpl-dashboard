"""Per-player score draws from an FPL Review export, shared by the planner's edges.

`simulate` is the Monte Carlo behind scripts/simulate_upside.py (moved here so the
league model can reuse it). `loadComponents` reads the per-gameweek projection parts out
of the export, and `drawScores` turns them into a (players x draws) matrix for one
gameweek, shifted so each player's mean matches FPL Review's own Pts (the formula has no
bonus beyond a crude one, and runs hot by a few points per XI otherwise).
"""

import csv
import re
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

GW_COL = re.compile(r"^(\d{1,2})_(Pts|xMins|xG|xA|xCS|xDC|opp)$")
GOAL_PTS = {"GK": 6, "DEF": 6, "MID": 5, "FWD": 4}
CS_PTS = {"GK": 4, "DEF": 4, "MID": 1, "FWD": 0}


@dataclass
class Components:
    """One player's projection parts, keyed by gameweek."""

    code: int
    name: str
    team: str
    pos: str
    price: float
    ownership: float
    price_progress: float | None
    weeks: dict[int, dict[str, float]] = field(default_factory=dict)
    opponents: dict[int, str] = field(default_factory=dict)

    def pts(self, gw: int) -> float:
        return self.weeks.get(gw, {}).get("Pts", 0.0)


def simulate(
    pos: str,
    xmins: float,
    xg: float,
    xa: float,
    xcs: float,
    xdc: float,
    draws: int,
    rng: np.random.Generator,
) -> np.ndarray:
    """One array of `draws` possible scores for a player-gameweek.

    Parameters
    ----------
    pos : str
        GK, DEF, MID or FWD.
    xmins, xg, xa, xcs, xdc : float
        FPL Review's expected minutes, goals, assists, clean-sheet and defensive-
        contribution probabilities for the gameweek (summed over a double).
    draws : int
        Number of draws.
    rng : numpy.random.Generator
        Source of randomness.

    Returns
    -------
    numpy.ndarray
        Scores, one per draw.
    """
    p_app = min(1.0, xmins / 70) if xmins > 0 else 0.0
    if p_app == 0:
        return np.zeros(draws)
    p_60 = min(1.0, xmins / 88)
    played = rng.random(draws) < p_app
    full = played & (rng.random(draws) < p_60 / p_app)
    # xG / xA already average over the appearance chance; condition them on playing.
    goals = rng.poisson(xg / p_app, draws) * played
    assists = rng.poisson(xa / p_app, draws) * played
    cs = full & (rng.random(draws) < min(1.0, xcs / max(p_60, 1e-9)))
    dc = played & (rng.random(draws) < min(1.0, xdc / p_app))
    bonus = np.minimum(3, 2 * goals + assists + (cs if pos in ("GK", "DEF") else 0))
    return (
        played * 1
        + full * 1
        + goals * GOAL_PTS[pos]
        + assists * 3
        + cs * CS_PTS[pos]
        + dc * 2
        + bonus
    ).astype(float)


def loadComponents(path: Path) -> dict[int, Components]:
    """Read an FPL Review export into per-player projection components.

    Parameters
    ----------
    path : pathlib.Path
        CSV written by scripts/fplreview_export.js.

    Returns
    -------
    dict[int, Components]
        Keyed by FPL player code.
    """
    out: dict[int, Components] = {}
    with open(path, newline="") as handle:
        for row in csv.DictReader(handle):
            if not row.get("code"):
                continue
            progress = row.get("price_progress")
            comp = Components(
                code=int(float(row["code"])),
                name=row["name"],
                team=row["team"],
                pos=row["pos"],
                price=float(row["price"] or 0),
                ownership=float(row.get("ownership") or 0),
                price_progress=float(progress) if progress not in (None, "") else None,
            )
            for col, val in row.items():
                match = GW_COL.match(col or "")
                if not match or val in (None, ""):
                    continue
                gw, part = int(match.group(1)), match.group(2)
                if part == "opp":
                    comp.opponents[gw] = val
                else:
                    comp.weeks.setdefault(gw, {})[part] = float(val)
            out[comp.code] = comp
    return out


def drawScores(
    components: dict[int, Components],
    codes: list[int],
    gw: int,
    draws: int,
    rng: np.random.Generator,
    match_mean: bool = True,
) -> np.ndarray:
    """Score draws for a set of players in one gameweek.

    Parameters
    ----------
    components : dict[int, Components]
        From `loadComponents`.
    codes : list[int]
        Players to draw, in row order of the result.
    gw : int
        Gameweek.
    draws : int
        Draws per player.
    rng : numpy.random.Generator
        Source of randomness.
    match_mean : bool
        Shift each player's draws so their mean equals FPL Review's Pts.

    Returns
    -------
    numpy.ndarray
        Shape (len(codes), draws). Players without a projection draw zeros.
    """
    out = np.zeros((len(codes), draws))
    for i, code in enumerate(codes):
        comp = components.get(code)
        parts = comp.weeks.get(gw) if comp else None
        if not parts or parts.get("Pts", 0) <= 0 or parts.get("xMins", 0) <= 0:
            continue
        scores = simulate(
            comp.pos,
            parts.get("xMins", 0),
            parts.get("xG", 0),
            parts.get("xA", 0),
            parts.get("xCS", 0),
            parts.get("xDC", 0),
            draws,
            rng,
        )
        if match_mean:
            played = scores > 0
            if played.any():
                shift = (parts["Pts"] - scores.mean()) / played.mean()
                scores = np.where(played, np.maximum(0.0, scores + shift), 0.0)
        out[i] = scores
    return out


def scoreVariance(
    components: dict[int, Components],
    codes: list[int],
    gw: int,
    draws: int = 4000,
    seed: int = 0,
) -> dict[int, float]:
    """Variance of each player's score in a gameweek, from `drawScores`."""
    rng = np.random.default_rng(seed)
    matrix = drawScores(components, codes, gw, draws, rng)
    return {code: float(matrix[i].var()) for i, code in enumerate(codes)}
