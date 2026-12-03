"""Unit tests for the league, market and strategy edges (pure functions, no network)."""

import math
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.league_edge import (  # noqa: E402
    LeagueState,
    Manager,
    chipsRemaining,
    leagueAdjustments,
    reconstructFreeTransfers,
    rivalWeights,
)
from app.market import (  # noqa: E402
    crowdTakes,
    devig,
    impliedProbability,
    matchPlayer,
    poissonRatesFromMatchOdds,
    teamCode,
)
from app.optimizer import Player, Settings, Squad, solve  # noqa: E402
from app.projection_sim import Components, drawScores  # noqa: E402
from app.strategy import (  # noqa: E402
    chipAdvice,
    fixtureCalendar,
    priceWatch,
    rollingPlan,
)


def history(transfers: list[tuple[int, int]]) -> list[dict]:
    return [
        {
            "event": gw,
            "event_transfers": n,
            "event_transfers_cost": cost,
            "total_points": 50 * gw,
        }
        for gw, (n, cost) in enumerate(transfers, start=1)
    ]


def test_free_transfers_match_hand_counts_from_gw12_plan():
    # Josh: WC in GW7, FH in GW10; 1 FT for GW12.
    josh = history(
        [
            (0, 0),
            (0, 0),
            (0, 0),
            (2, 0),
            (2, 0),
            (0, 0),
            (0, 0),
            (2, 0),
            (1, 0),
            (0, 0),
            (1, 0),
        ]
    )
    assert (
        reconstructFreeTransfers(
            josh, {7: "wildcard", 10: "freehit", 3: "3xc", 8: "bboost"}, 1
        )
        == 1
    )
    # Matt: WC in GW4, rolled to the cap.
    matt = history(
        [
            (0, 0),
            (0, 0),
            (0, 0),
            (0, 0),
            (2, 0),
            (0, 0),
            (0, 0),
            (2, 0),
            (0, 0),
            (0, 0),
            (1, 0),
        ]
    )
    assert reconstructFreeTransfers(matt, {4: "wildcard"}, 1) == 5
    # Jacob: a -4 hit in GW10 uses only the free ones.
    jacob = history(
        [
            (0, 0),
            (0, 0),
            (2, 0),
            (1, 0),
            (0, 0),
            (0, 0),
            (0, 0),
            (2, 0),
            (1, 0),
            (3, 4),
            (1, 0),
        ]
    )
    assert reconstructFreeTransfers(jacob, {5: "wildcard"}, 1) == 1


def test_free_transfers_cap_and_late_start():
    rolled = history([(0, 0)] * 8)
    assert reconstructFreeTransfers(rolled, {}, 1) == 5
    late = history([(0, 0)] * 5)
    assert reconstructFreeTransfers(late, {}, 4) == 2  # GW4 first, +1 after GW5


def test_chips_remaining_respects_windows():
    definitions = [
        {"name": "wildcard", "start_event": 2, "stop_event": 19},
        {"name": "wildcard", "start_event": 20, "stop_event": 38},
        {"name": "bboost", "start_event": 1, "stop_event": 19},
    ]
    used = [{"name": "wildcard", "event": 7}]
    assert chipsRemaining(used, definitions, 14) == [
        "wildcard (GW20-38)",
        "bboost (GW1-19)",
    ]
    assert chipsRemaining(used, definitions, 20) == ["wildcard (GW20-38)"]


def _state(gap: int, rival_mults: dict[int, int], weeks_left: int = 10) -> LeagueState:
    me = Manager(
        1,
        "Me",
        "",
        500,
        {1: 1, 2: 1, 3: 2},
        captain=3,
        net_points={g: 50 for g in range(1, 10)},
    )
    rival = Manager(
        2, "Rival", "", 500 - gap, rival_mults, net_points={g: 50 for g in range(1, 10)}
    )
    return LeagueState(1, "L", 9, 10, weeks_left, me, [rival])


def test_adjustment_signs_follow_the_gap():
    xp = {1: 5.0, 2: 5.0, 3: 6.0, 4: 5.0}
    var = {c: 20.0 for c in xp}
    # Chasing: a player the rival doesn't own adds variance, which I want.
    behind = leagueAdjustments(
        _state(-30, {1: 1, 2: 1}), xp, var, {1: 1, 2: 1, 3: 2}, [3, 4]
    )
    assert behind[4].start > 0
    # Chasing: a player the rival starts reduces variance; starting him is a cost.
    assert (
        leagueAdjustments(_state(-30, {4: 1}), xp, var, {1: 1, 2: 1, 3: 2}, [4])[
            4
        ].start
        < 0
    )
    # Leading: the same player is cover, and worth something.
    ahead = leagueAdjustments(_state(30, {4: 1}), xp, var, {1: 1, 2: 1, 3: 2}, [4])
    assert ahead[4].start > 0
    # Far-away rivals barely matter.
    far = leagueAdjustments(_state(400, {4: 1}), xp, var, {1: 1, 2: 1, 3: 2}, [4])
    assert abs(far[4].start) < 0.01


def test_rival_weights_sum_to_a_probability_scale():
    state = _state(0, {1: 1, 2: 1, 3: 2})
    weights = rivalWeights(
        state, {1: 5.0, 2: 5.0, 3: 6.0}, {1: 20.0, 2: 20.0, 3: 20.0}, {1: 1, 2: 1, 3: 2}
    )
    assert len(weights) == 1
    assert 0.4 < weights[0].p_ahead < 0.7
    assert weights[0].d_mean > 0


def test_devig_and_implied_probability():
    probs = devig([2.0, 3.5, 4.0])
    assert math.isclose(sum(probs), 1.0)
    assert probs[0] > probs[1] > probs[2]
    assert math.isclose(impliedProbability(1.5, 2.8), (1 / 1.5) / (1 / 1.5 + 1 / 2.8))
    assert impliedProbability(2.0) < 0.5  # a single price is shaded for the margin


def test_poisson_rates_recover_a_known_match():
    from app.market import _matchProbabilities

    ph, pd, pa, po = _matchProbabilities(1.8, 0.9)
    lam_h, lam_a = poissonRatesFromMatchOdds(ph, pd, pa, po)
    assert abs(lam_h - 1.8) <= 0.05 and abs(lam_a - 0.9) <= 0.05


BOOTSTRAP = {
    "teams": [
        {"id": 1, "name": "Man City", "short_name": "MCI"},
        {"id": 2, "name": "Brentford", "short_name": "BRE"},
    ],
    "elements": [
        {
            "id": 10,
            "code": 100,
            "first_name": "Erling",
            "second_name": "Haaland",
            "web_name": "Haaland",
            "team": 1,
            "status": "a",
            "selected_by_percent": "70.0",
            "ep_next": "6.0",
            "transfers_in_event": 10,
            "transfers_out_event": 2,
            "now_cost": 157,
            "price_change_projections": [
                {"offset": 0, "projected_percent": "120.0", "likelihood": 5}
            ],
        },
        {
            "id": 11,
            "code": 101,
            "first_name": "Igor",
            "second_name": "Thiago",
            "web_name": "Thiago",
            "team": 2,
            "status": "a",
            "selected_by_percent": "5.0",
            "ep_next": "4.0",
            "transfers_in_event": 1,
            "transfers_out_event": 5,
            "now_cost": 77,
            "price_change_projections": [
                {"offset": 1, "projected_percent": "-110.0", "likelihood": -4}
            ],
        },
    ],
    "events": [
        {"id": g, "deadline_time": f"2026-12-{5 + 7 * (g - 14):02d}T11:00:00Z"}
        for g in range(14, 18)
    ],
}


def test_team_and_player_matching():
    assert teamCode("Manchester City FC", BOOTSTRAP) == "MCI"
    assert teamCode("Brentford", BOOTSTRAP) == "BRE"
    assert matchPlayer("Erling Haaland", ["MCI", "BRE"], BOOTSTRAP) == 100
    assert matchPlayer("E. Haaland", ["MCI"], BOOTSTRAP) == 100  # last-name fallback
    assert matchPlayer("Erling Haaland", ["BRE"], BOOTSTRAP) is None


def _components() -> dict[int, Components]:
    out = {}
    for code, name, team, pos, price, pts in [
        (100, "Haaland", "MCI", "FWD", 15.7, 7.0),
        (101, "Thiago", "BRE", "FWD", 7.7, 3.0),
        (102, "A", "BRE", "FWD", 7.5, 5.5),
        (103, "B", "BRE", "FWD", 7.0, 5.0),
        (104, "C", "MCI", "FWD", 8.0, 4.0),
        (105, "D", "MCI", "FWD", 7.2, 4.5),
        (106, "E", "MCI", "FWD", 7.9, 4.2),
    ]:
        comp = Components(code, name, team, pos, price, 10.0, 500.0)
        comp.weeks[14] = {
            "Pts": pts,
            "xMins": 85,
            "xG": 0.4,
            "xA": 0.1,
            "xCS": 0.3,
            "xDC": 0.1,
        }
        out[code] = comp
    return out


def test_draw_scores_match_projection_mean():
    comps = _components()
    scores = drawScores(comps, [100, 999], 14, 20000, np.random.default_rng(1))
    assert abs(scores[0].mean() - 7.0) < 0.1
    assert scores[1].sum() == 0


def test_crowd_takes_fade_needs_ownership():
    comps = _components()
    boot = {"elements": [dict(e) for e in BOOTSTRAP["elements"]]}
    for code in range(102, 107):
        boot["elements"].append(
            {
                "code": code,
                "status": "a",
                "selected_by_percent": "1.0",
                "ep_next": "3.0",
                "transfers_in_event": 0,
                "transfers_out_event": 0,
            }
        )
    takes = crowdTakes(comps, boot, 14, [14])
    names = {t.name: t.score for t in takes}
    assert "Thiago" not in names  # 5% owned: too small a fade to list
    assert all(t.score != 0 for t in takes)


def test_price_watch_reads_fpl_projection():
    comps = _components()
    alerts = priceWatch(BOOTSTRAP, comps, squad=[100], targets=[101])
    by_name = {a.name: a for a in alerts}
    assert (
        by_name["Haaland"].direction == "rise"
        and by_name["Haaland"].when == "tonight"
        and by_name["Haaland"].held
    )
    assert (
        by_name["Thiago"].direction == "fall"
        and by_name["Thiago"].when == "within 3 nights"
    )
    assert "wait" in by_name["Thiago"].action


def test_fixture_calendar_finds_blanks_and_doubles():
    fixtures = [
        {"event": 14, "team_h": 1, "team_a": 2},
        {"event": 15, "team_h": 1, "team_a": 2},
        {"event": 15, "team_h": 2, "team_a": 1},
        {"event": None, "team_h": 1, "team_a": 2},
    ]
    cal = fixtureCalendar(fixtures, BOOTSTRAP)
    assert cal.unscheduled == 1
    assert cal.doubles(15) == ["BRE", "MCI"]
    assert cal.blanks(16) == ["BRE", "MCI"]
    kinds = [(e, k) for e, k, _ in cal.specials(14)]
    assert (15, "double") in kinds and (16, "blank") in kinds


def test_chip_advice_holds_before_window_and_targets_doubles():
    fixtures = [
        {"event": 14, "team_h": 1, "team_a": 2},
        {"event": 30, "team_h": 1, "team_a": 2},
        {"event": 30, "team_h": 2, "team_a": 1},
    ]
    boot = dict(
        BOOTSTRAP,
        events=[
            {"id": g, "deadline_time": "2026-12-05T11:00:00Z"} for g in range(14, 39)
        ],
    )
    cal = fixtureCalendar(fixtures, boot)
    comps = _components()
    advice = chipAdvice(
        ["bboost (GW20-38)", "3xc (GW1-19)"],
        cal,
        comps,
        [100, 101, 102],
        [100, 101],
        100,
        14,
    )
    by_chip = {a.chip: a for a in advice}
    assert by_chip["bboost"].verdict == "unavailable"
    assert by_chip["3xc"].verdict == "hold" and "GW30" in by_chip["3xc"].reason


def test_rolling_plan_flags_waste_and_midweek():
    cal = fixtureCalendar([], BOOTSTRAP)
    events = [
        {"id": 14, "deadline_time": "2026-12-05T11:00:00Z"},
        {"id": 15, "deadline_time": "2026-12-08T18:30:00Z"},
    ]
    weeks = [
        {"gameweek": 14, "in": [], "hits": 0, "chip": None},
        {"gameweek": 15, "in": [1], "hits": 0, "chip": None},
    ]
    plan = rollingPlan(5, weeks, events, cal)
    assert plan.steps[0].wasted and plan.steps[0].free_after == 5
    assert plan.steps[1].midweek and plan.steps[1].free_after == 5
    assert any("cap" in n for n in plan.notes) and any(
        "midweek" in n for n in plan.notes
    )


def test_optimizer_uses_league_adjustments():
    """Two equal forwards; the league adjustment decides who starts."""
    players = []
    for code, pos in (
        [(1, "GK"), (2, "GK")]
        + [(c, "DEF") for c in range(3, 8)]
        + [(c, "MID") for c in range(8, 13)]
    ):
        players.append(Player(code, str(code), f"T{code}", pos, 40, {20: 2.0}))
    players.append(
        Player(13, "fwd_a", "TA", "FWD", 60, {20: 5.0}, league_start={20: -0.5})
    )
    players.append(
        Player(14, "fwd_b", "TB", "FWD", 60, {20: 5.0}, league_start={20: 0.5})
    )
    players.append(Player(15, "fwd_c", "TC", "FWD", 45, {20: 1.0}))
    squad = Squad([p.code for p in players], {}, 0, 1)
    settings = Settings(gameweeks=[20], ft_values=(), money_value=0.0, time_limit=20)
    plan = solve(players, squad, settings)
    starters = {p.code for p in plan.weeks[0].lineup}
    assert 14 in starters
    # With the weight off the tie is arbitrary but both fit; with it, fwd_b is in and
    # not out.
    settings.league_weight = 0.0
    plan_off = solve(players, squad, settings)
    assert len(plan_off.weeks[0].lineup) == 11


def test_optimizer_never_pays_a_hit_it_does_not_owe():
    """One free transfer, one move: no hit, though a banked transfer has carry value."""
    players = []
    for code, pos in (
        [(1, "GK"), (2, "GK")]
        + [(c, "DEF") for c in range(3, 8)]
        + [(c, "MID") for c in range(8, 13)]
    ):
        players.append(
            Player(code, str(code), f"T{code}", pos, 40, {20: 2.0, 21: 2.0, 22: 2.0})
        )
    players += [
        Player(13, "fwd_a", "TA", "FWD", 60, {20: 5.0, 21: 5.0, 22: 5.0}),
        Player(14, "fwd_b", "TB", "FWD", 60, {20: 1.0, 21: 1.0, 22: 1.0}),
        Player(15, "fwd_c", "TC", "FWD", 45, {20: 1.0, 21: 1.0, 22: 1.0}),
        Player(16, "fwd_new", "TD", "FWD", 60, {20: 9.0, 21: 9.0, 22: 9.0}),
    ]
    squad = Squad([p.code for p in players if p.code != 16], {}, 0, 1)
    settings = Settings(gameweeks=[20, 21, 22], money_value=0.0, time_limit=20)
    plan = solve(players, squad, settings)
    first = plan.weeks[0]
    assert [p.code for p in first.transfers_in] == [16]
    assert first.hits == 0 and first.free_transfers_after == 1
