import numpy as np
import pandas as pd
import pytest

from vektor_alloc import engine_f
from vektor_alloc.consolidation import Settings, budget_cuts, closure_frontier, default_scenarios, optimise

LAND = "L"
LBFW = 1000.0  # EUR per Bewertungsrelation, so a pot of 1,000 BR is worth 1,000,000 EUR
ONE_SCENARIO = {"base": []}
SETTINGS = Settings(cost_per_specialist_fte=100_000.0, transition_cost_eur=0.0, retention=0.9)


def setup(lgs=("LG023",), cases_b=100.0, fixed_b=100_000.0, capacity_a=10_000.0, with_a=True):
    """Client sites A (1,000 cases) and B (small) and one rival X, all with Vorhalte-CMI 0.5."""
    rows, economics = [], []
    for lg in lgs:
        sites = [("A", True, 1000.0)] if with_a else []
        sites += [("B", True, cases_b), ("X", False, 1000.0)]
        for site, client, cases in sites:
            rows.append({"land": LAND, "service_group_code": lg, "site_id": site, "is_client": client,
                         "assigned": True, "cases_prev": cases, "vbr_prev": 0.5 * cases, "plan_cases": np.nan})
            if client:
                economics.append({"site_id": site, "service_group_code": lg, "rdrg_per_case": 1.0, "los_days": 5.0,
                                  "var_cost_per_case": 600.0,
                                  "other_fixed_eur": fixed_b if site == "B" else 100_000.0})
    pots = pd.DataFrame([{"land": LAND, "service_group_code": lg, "pot_vbr": 1000.0} for lg in lgs])
    rules = pd.DataFrame([{"service_group_code": lg, "min_specialist_fte": 2.0, "cases_per_specialist_fte": 250.0}
                          for lg in lgs])
    capacity = pd.DataFrame([
        {"site_id": "A", "bed_days": capacity_a, "emergency_tier": "none"},
        {"site_id": "B", "bed_days": 1000.0, "emergency_tier": "none"},
    ])
    return pd.DataFrame(rows), pots, pd.DataFrame(economics), rules, capacity


def test_small_unit_moves_to_the_larger_site_with_exact_scores():
    market, pots, economics, rules, capacity = setup()
    result = optimise(market, pots, LBFW, economics, rules, capacity, SETTINGS, ONE_SCENARIO)
    assert result.status == "Optimal"
    units = result.units.set_index("site_id")
    assert units.loc["A", "keep"] and not units.loc["B", "keep"]
    flows = result.flows.set_index(["from_site", "to_site"])
    assert flows.loc[("B", "A"), "cases_moved"] == pytest.approx(100)
    # Status quo: Vorhalte 1e6 x 550/1050, rDRG 1,100 cases, variable cost, 4 + 2 specialists, two fixed blocks.
    assert result.worst_case("Status quo") == pytest.approx(1e6 * 550 / 1050 + 1_100_000 - 660_000 - 600_000 - 200_000)
    # Plan: 90 of B's cases arrive at A, 10 go to rival X (Vorhalte 1e6 x 545/1050), A needs 4.36 specialists.
    assert result.worst_case("Plan") == pytest.approx(1e6 * 545 / 1050 + 1_090_000 - 654_000 - 436_000 - 100_000)
    # With leakage to rivals the Vorhalte budget is linear in the group's case mix, so the MILP is exact.
    assert result.objective_milp_eur == pytest.approx(result.worst_case("Plan"), rel=1e-9)


def test_full_exit_is_worth_zero_in_the_milp_too():
    market, pots, economics, rules, capacity = setup(fixed_b=500_000.0, with_a=False)
    settings = Settings(cost_per_specialist_fte=100_000.0, transition_cost_eur=0.0, retention=0.9, keep_every_lg=False)
    exited = optimise(market, pots, LBFW, economics, rules, capacity, settings, ONE_SCENARIO)
    assert not exited.units["keep"].any()
    assert exited.objective_milp_eur == pytest.approx(0.0, abs=1e-6)


def test_leaked_patients_are_valued_alike_when_rivals_have_planfallzahlen():
    market, pots, economics, rules, capacity = setup()
    uplift = {name: actions for name, actions in default_scenarios(market).items() if "+" in name}
    result = optimise(market, pots, LBFW, economics, rules, capacity, SETTINGS, uplift)
    assert not result.units.set_index("site_id").loc["B", "keep"]
    assert result.objective_milp_eur == pytest.approx(result.worst_case("Plan"), rel=1e-9)


def test_moves_stay_within_a_land_unless_the_retention_table_lists_them():
    market, pots, economics, rules, capacity = setup(fixed_b=500_000.0)
    market.loc[market["site_id"] == "B", "land"] = "M"
    market = pd.concat([market, pd.DataFrame([{
        "land": "M", "service_group_code": "LG023", "site_id": "Y", "is_client": False, "assigned": True,
        "cases_prev": 1000.0, "vbr_prev": 500.0, "plan_cases": np.nan}])], ignore_index=True)
    pots = pd.concat([pots, pots.assign(land="M")], ignore_index=True)
    within = optimise(market, pots, LBFW, economics, rules, capacity, SETTINGS, ONE_SCENARIO)
    assert not (within.flows["to_site"] == "A").any()
    listed = Settings(cost_per_specialist_fte=100_000.0, transition_cost_eur=0.0,
                      retention=pd.DataFrame([{"from_site": "B", "to_site": "A", "retention": 0.9}]))
    across = optimise(market, pots, LBFW, economics, rules, capacity, listed, ONE_SCENARIO)
    assert across.flows.set_index(["from_site", "to_site"]).loc[("B", "A"), "cases_moved"] == pytest.approx(100)
    assert any("across Länder" in w for w in across.warnings)


def test_site_overhead_moves_ebitda_but_not_the_decisions():
    market, pots, economics, rules, capacity = setup()
    plain = optimise(market, pots, LBFW, economics, rules, capacity, SETTINGS, ONE_SCENARIO)
    loaded = optimise(market, pots, LBFW, economics, rules, capacity.assign(overhead_eur=50_000.0), SETTINGS,
                      ONE_SCENARIO)
    assert loaded.units["keep"].tolist() == plain.units["keep"].tolist()
    assert loaded.worst_case("Plan") == pytest.approx(plain.worst_case("Plan") - 100_000.0)
    assert loaded.worst_case("Status quo") == pytest.approx(plain.worst_case("Status quo") - 100_000.0)


def test_bed_capacity_limits_what_the_hub_can_take():
    market, pots, economics, rules, capacity = setup(capacity_a=5_000 + 200)
    result = optimise(market, pots, LBFW, economics, rules, capacity, SETTINGS, ONE_SCENARIO)
    flows = result.flows.set_index(["from_site", "to_site"])
    assert flows.loc[("B", "A"), "cases_moved"] == pytest.approx(200 / (0.9 * 5))
    assert flows["cases_moved"].sum() == pytest.approx(100)
    assert (result.capacity["after"] <= result.capacity["capacity"] + 1e-6).all()


def test_growth_cap_limits_what_a_unit_can_absorb():
    market, pots, economics, rules, capacity = setup()
    settings = Settings(cost_per_specialist_fte=100_000.0, transition_cost_eur=0.0, retention=0.9, max_growth=0.05)
    result = optimise(market, pots, LBFW, economics, rules, capacity, settings, ONE_SCENARIO)
    flows = result.flows.set_index(["from_site", "to_site"])
    assert flows.loc[("B", "A"), "cases_moved"] == pytest.approx(50 / 0.9)
    assert result.units.set_index("site_id").loc["A", "cases_after"] == pytest.approx(1050)
    # Vorhalte 1e6 x 525/1050 (50 cases leave for rival X), 1,050 cases, 4.2 specialists at A.
    assert result.worst_case("Plan") == pytest.approx(500_000 + 1_050_000 - 630_000 - 420_000 - 100_000)


def test_locked_unit_stays_open():
    market, pots, economics, rules, capacity = setup()
    settings = Settings(cost_per_specialist_fte=100_000.0, transition_cost_eur=0.0, retention=0.9, locked_open=(("B", "LG023"),))
    result = optimise(market, pots, LBFW, economics, rules, capacity, settings, ONE_SCENARIO)
    assert result.units["keep"].all() and result.flows.empty
    assert result.worst_case("Plan") == pytest.approx(result.worst_case("Status quo"))


def test_group_keeps_every_lg_unless_told_otherwise():
    market, pots, economics, rules, capacity = setup(fixed_b=500_000.0, with_a=False)
    kept = optimise(market, pots, LBFW, economics, rules, capacity, SETTINGS, ONE_SCENARIO)
    assert kept.units["keep"].all()
    settings = Settings(cost_per_specialist_fte=100_000.0, transition_cost_eur=0.0, retention=0.9, keep_every_lg=False)
    exited = optimise(market, pots, LBFW, economics, rules, capacity, settings, ONE_SCENARIO)
    assert not exited.units["keep"].any()
    assert exited.worst_case("Plan") == pytest.approx(0.0)
    assert exited.flows["to_site"].tolist() == ["out of group"]


def test_required_lg_on_site_forces_closure():
    market, pots, economics, rules, capacity = setup(lgs=("LG053", "LG054"), cases_b=1000.0, fixed_b=0.0,
                                                     capacity_a=50_000.0)
    rules["requires"] = [[], ["LG053"]]
    free = optimise(market, pots, LBFW, economics, rules, capacity, SETTINGS, ONE_SCENARIO)
    assert free.units.set_index(["site_id", "service_group_code"]).loc[("B", "LG054"), "keep"]
    settings = Settings(cost_per_specialist_fte=100_000.0, transition_cost_eur=0.0, retention=0.9, locked_closed=(("B", "LG053"),))
    forced = optimise(market, pots, LBFW, economics, rules, capacity, settings, ONE_SCENARIO)
    assert not forced.units.set_index(["site_id", "service_group_code"]).loc[("B", "LG054"), "keep"]


def test_alternative_on_site_requirement():
    market, pots, economics, rules, capacity = setup(lgs=("LG023", "LG053", "LG054"), cases_b=1000.0, fixed_b=0.0,
                                                     capacity_a=50_000.0)
    rules["requires"] = [[], [], [{"min": 1, "any_of": ["LG053", "LG023"]}]]
    one_gone = Settings(cost_per_specialist_fte=100_000.0, transition_cost_eur=0.0, retention=0.9, locked_closed=(("B", "LG053"),))
    kept = optimise(market, pots, LBFW, economics, rules, capacity, one_gone, ONE_SCENARIO)
    assert kept.units.set_index(["site_id", "service_group_code"]).loc[("B", "LG054"), "keep"]
    both_gone = Settings(cost_per_specialist_fte=100_000.0, transition_cost_eur=0.0, retention=0.9,
                         locked_closed=(("B", "LG053"), ("B", "LG023")))
    closed = optimise(market, pots, LBFW, economics, rules, capacity, both_gone, ONE_SCENARIO)
    assert not closed.units.set_index(["site_id", "service_group_code"]).loc[("B", "LG054"), "keep"]


def test_missing_specialist_minimum_is_an_error():
    market, pots, economics, rules, capacity = setup()
    rules["min_specialist_fte"] = np.nan
    with pytest.raises(ValueError, match="min_specialist_fte"):
        optimise(market, pots, LBFW, economics, rules, capacity, SETTINGS, ONE_SCENARIO)


def test_closure_frontier_starts_at_the_status_quo_and_never_falls():
    market, pots, economics, rules, capacity = setup(lgs=("LG023", "LG024"), capacity_a=20_000.0)
    frontier = closure_frontier(market, pots, LBFW, economics, rules, capacity, SETTINGS, ONE_SCENARIO)
    assert frontier.loc[0, "closures"] == 0 and frontier.loc[0, "gain_eur"] == pytest.approx(0.0, abs=1e-6)
    assert (frontier["closures"] <= frontier["max_closures"]).all()
    assert frontier["gain_eur"].is_monotonic_increasing
    assert frontier["closures"].iloc[-1] == 2  # B closes in both LGs


def test_tangent_cuts_bound_the_budget_tightly_from_above():
    pot, rival, c_max = 1e6, 500.0, 550.0
    cuts = budget_cuts(pot, rival, c_max, 40)
    for c in np.linspace(0, c_max, 97):
        exact = pot * c / (c + rival)
        approx = min(a + s * c for a, s in cuts)
        assert exact - 1e-6 <= approx <= exact + 0.002 * pot


def test_default_scenarios_raise_rival_case_mix():
    market, pots, *_ = setup()
    scenarios = default_scenarios(market)
    rival_cm = {}
    for name, actions in scenarios.items():
        alloc = engine_f.allocate(engine_f.apply_actions(market, actions), pots, LBFW)
        rival_cm[name] = alloc.loc[~alloc["is_client"], "vorhalte_cm"].sum()
    base, uplift, entrant = rival_cm.values()
    assert uplift == pytest.approx(1.2 * base)
    assert entrant > base


def test_robust_and_expected_objectives_solve_with_default_scenarios():
    market, pots, economics, rules, capacity = setup()
    robust = optimise(market, pots, LBFW, economics, rules, capacity, SETTINGS)
    assert robust.status == "Optimal" and len(robust.scenarios) == 6
    expected = optimise(market, pots, LBFW, economics, rules, capacity,
                        Settings(cost_per_specialist_fte=100_000.0, transition_cost_eur=0.0, retention=0.9, objective="expected"))
    assert expected.status == "Optimal"
    assert robust.worst_case("Plan") >= robust.worst_case("Status quo")
