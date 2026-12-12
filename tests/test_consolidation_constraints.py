"""Consolidation constraints & honest defaults: transition costs, Notfallstufen, site closure,
OR minutes, non-fungible specialist hiring caps, staff transfers, and ICU tiers."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from vektor_alloc.consolidation import EMERGENCY_NON_PARTICIPATION_DEDUCTION_EUR, Settings, optimise

LAND = "L"
LBFW = 1000.0
ONE_SCENARIO = {"base": []}


def _two_site_setup(
    lgs=("LG023",),
    cases_a=1000.0,
    cases_b=100.0,
    fixed_b=100_000.0,
    bed_cap_a=20_000.0,
    or_min_per_case=0.0,
    or_cap_a=None,
    overhead_a=0.0,
    overhead_b=0.0,
    site_closure_cost_b=0.0,
    include_closure_cost_col=True,
    icu_tier_a=None,
    icu_tier_b=None,
    required_icu_tier=None,
    emergency_tier_a=None,
    emergency_tier_b=None,
):
    rows, economics = [], []
    for lg in lgs:
        for site, client, cases in (("A", True, cases_a), ("B", True, cases_b), ("X", False, 1000.0)):
            rows.append({
                "land": LAND, "service_group_code": lg, "site_id": site, "is_client": client,
                "assigned": True, "cases_prev": cases, "vbr_prev": 0.5 * cases, "plan_cases": np.nan,
            })
            if client:
                economics.append({
                    "site_id": site, "service_group_code": lg, "rdrg_per_case": 1.0, "los_days": 5.0,
                    "var_cost_per_case": 600.0,
                    "other_fixed_eur": fixed_b if site == "B" else 100_000.0,
                    "or_minutes_per_case": or_min_per_case,
                })
    pots = pd.DataFrame([{"land": LAND, "service_group_code": lg, "pot_vbr": 1000.0} for lg in lgs])
    rules = pd.DataFrame([{
        "service_group_code": lg,
        "min_specialist_fte": 2.0,
        "cases_per_specialist_fte": 250.0,
        "required_icu_tier": required_icu_tier,
    } for lg in lgs])
    site_rows = [
        {"site_id": "A", "bed_days": bed_cap_a, "overhead_eur": overhead_a},
        {"site_id": "B", "bed_days": 5000.0, "overhead_eur": overhead_b},
    ]
    if include_closure_cost_col:
        site_rows[0]["site_closure_cost_eur"] = 0.0
        site_rows[1]["site_closure_cost_eur"] = site_closure_cost_b
    if or_cap_a is not None:
        site_rows[0]["or_minutes"] = or_cap_a
        site_rows[1]["or_minutes"] = 50_000.0
    if icu_tier_a is not None or icu_tier_b is not None:
        site_rows[0]["icu_tier"] = icu_tier_a
        site_rows[1]["icu_tier"] = icu_tier_b
    site_rows[0]["emergency_tier"] = "none" if emergency_tier_a is None else emergency_tier_a
    site_rows[1]["emergency_tier"] = "none" if emergency_tier_b is None else emergency_tier_b
    return pd.DataFrame(rows), pots, pd.DataFrame(economics), rules, pd.DataFrame(site_rows)


def test_transition_cost_eur_is_required_and_zero_emits_warning():
    market, pots, econ, rules, sites = _two_site_setup()
    with pytest.raises(ValueError, match="transition_cost_eur is required"):
        optimise(market, pots, LBFW, econ, rules, sites, Settings(cost_per_specialist_fte=100_000.0), ONE_SCENARIO)
    res = optimise(
        market, pots, LBFW, econ, rules, sites,
        Settings(cost_per_specialist_fte=100_000.0, transition_cost_eur=0.0), ONE_SCENARIO,
    )
    assert res.land_approval_required is True
    assert any("transition_cost_eur is 0" in w for w in res.warnings)
    assert any("max_growth is None" in w for w in res.warnings)
    assert any("unbounded specialist hiring" in w for w in res.warnings)


def test_site_closure_releases_overhead_net_of_closure_cost_and_respects_closable_sites():
    market, pots, econ, rules, sites = _two_site_setup(
        overhead_a=50_000.0, overhead_b=200_000.0, site_closure_cost_b=40_000.0
    )
    # Missing site_closure_cost_eur raises when overhead > 0
    _, _, _, _, sites_no_cost = _two_site_setup(
        overhead_a=50_000.0, overhead_b=200_000.0, include_closure_cost_col=False
    )
    with pytest.raises(ValueError, match="site_closure_cost_eur"):
        optimise(
            market, pots, LBFW, econ, rules, sites_no_cost,
            Settings(cost_per_specialist_fte=100_000.0, transition_cost_eur=0.0, allow_site_closure=True),
            ONE_SCENARIO,
        )

    settings = Settings(cost_per_specialist_fte=100_000.0, transition_cost_eur=0.0, retention=0.9, allow_site_closure=True)
    result = optimise(market, pots, LBFW, econ, rules, sites, settings, ONE_SCENARIO)
    assert result.status == "Optimal"
    cap = result.capacity.set_index("site_id")
    assert cap.loc["A", "site_open_after"] and not cap.loc["B", "site_open_after"]
    plan_row = result.scenarios[result.scenarios["plan"] == "Plan"].iloc[0]
    assert plan_row["site_overhead_eur"] == pytest.approx(50_000.0)
    assert plan_row["released_overhead_eur"] == pytest.approx(200_000.0)
    assert plan_row["site_closure_cost_eur"] == pytest.approx(40_000.0)
    assert result.objective_milp_eur == pytest.approx(result.worst_case("Plan"), rel=1e-9)

    # Restricting closable_sites to ("A",) prevents B from releasing its site overhead
    locked_sites = Settings(
        cost_per_specialist_fte=100_000.0, transition_cost_eur=0.0, retention=0.9,
        allow_site_closure=True, closable_sites=("A",), locked_open=(("A", "LG023"),),
    )
    res_locked = optimise(market, pots, LBFW, econ, rules, sites, locked_sites, ONE_SCENARIO)
    assert res_locked.capacity.set_index("site_id").loc["B", "site_open_after"]
    assert res_locked.scenarios[res_locked.scenarios["plan"] == "Plan"].iloc[0]["released_overhead_eur"] == pytest.approx(0.0)


def test_emergency_tier_lock_core_and_deduction_60():
    # Site B has active emergency_tier="Basis" with LG001 (small, expensive fixed cost) + LG023 (stays open).
    market, pots, econ, rules, sites = _two_site_setup(
        lgs=("LG001", "LG023"), cases_b=100.0, fixed_b=500_000.0,
        emergency_tier_a="Erweitert", emergency_tier_b="Basis",
    )
    # Lock B/LG023 open so B stays open; under lock_core, B/LG001 must remain open too!
    lock_cfg = Settings(
        cost_per_specialist_fte=100_000.0, transition_cost_eur=0.0, retention=0.9,
        locked_open=(("B", "LG023"),), emergency_tier_policy="lock_core",
    )
    res_lock = optimise(market, pots, LBFW, econ, rules, sites, lock_cfg, ONE_SCENARIO)
    assert res_lock.units.set_index(["site_id", "service_group_code"]).loc[("B", "LG001"), "keep"]

    # Under deduction_60, B/LG001 closes (saving 500k fixed), and B pays 60 EUR/case on its remaining 100 LG023 cases.
    ded_cfg = Settings(
        cost_per_specialist_fte=100_000.0, transition_cost_eur=0.0, retention=0.9,
        locked_open=(("A", "LG023"), ("B", "LG023")), emergency_tier_policy="deduction_60",
    )
    res_ded = optimise(market, pots, LBFW, econ, rules, sites, ded_cfg, ONE_SCENARIO)
    assert not res_ded.units.set_index(["site_id", "service_group_code"]).loc[("B", "LG001"), "keep"]
    plan_row = res_ded.scenarios[res_ded.scenarios["plan"] == "Plan"].iloc[0]
    assert plan_row["emergency_deduction_eur"] == pytest.approx(100.0 * EMERGENCY_NON_PARTICIPATION_DEDUCTION_EUR)
    assert res_ded.objective_milp_eur == pytest.approx(res_ded.worst_case("Plan"), rel=1e-9)


def test_or_minutes_blocks_hub_overload_before_beds():
    market, pots, econ, rules, sites = _two_site_setup(
        bed_cap_a=50_000.0, or_min_per_case=60.0, or_cap_a=62_700.0
    )
    settings = Settings(cost_per_specialist_fte=100_000.0, transition_cost_eur=0.0, retention=0.9)
    result = optimise(market, pots, LBFW, econ, rules, sites, settings, ONE_SCENARIO)
    flows = result.flows.set_index(["from_site", "to_site"])
    assert flows.loc[("B", "A"), "cases_moved"] == pytest.approx(50.0)
    cap = result.capacity.set_index("site_id")
    assert cap.loc["A", "utilisation_after"] < 0.20
    assert cap.loc["A", "or_utilisation_after"] == pytest.approx(1.0)


def test_hiring_cap_is_non_fungible_and_staff_transfer_offsets_within_same_lg():
    market, pots, econ, rules, sites = _two_site_setup(lgs=("LG023", "LG024"), cases_b=500.0, fixed_b=400_000.0)
    market.loc[(market["site_id"] == "A") & (market["service_group_code"] == "LG024"), ["cases_prev", "vbr_prev"]] = [100.0, 50.0]
    settings = Settings(
        cost_per_specialist_fte=100_000.0, transition_cost_eur=0.0, retention=0.9,
        locked_closed=(("A", "LG024"), ("B", "LG023")), max_fte_hire_site=0.5, staff_transfer_rate=0.0,
    )
    result = optimise(market, pots, LBFW, econ, rules, sites, settings, ONE_SCENARIO)
    a_lg023 = result.units.set_index(["site_id", "service_group_code"]).loc[("A", "LG023")]
    assert a_lg023["fte_after"] == pytest.approx(4.5)
    assert a_lg023["cases_after"] == pytest.approx(1125.0)

    # Same-LG staff transfer (50% of B's 2.0 FTE = 1.0 FTE) + 0.5 hire -> 5.5 FTE -> 1,375 cases
    m2, p2, e2, r2, s2 = _two_site_setup(cases_b=500.0, fixed_b=400_000.0)
    transfer_cfg = Settings(
        cost_per_specialist_fte=100_000.0, transition_cost_eur=0.0, retention=0.9,
        locked_closed=(("B", "LG023"),), max_fte_hire_unit=0.5, staff_transfer_rate=0.5,
    )
    res_t = optimise(m2, p2, LBFW, e2, r2, s2, transfer_cfg, ONE_SCENARIO)
    assert res_t.units.set_index("site_id").loc["A", "fte_after"] == pytest.approx(5.5)


def test_icu_tier_enforced_by_default_and_soft_mode_warns():
    market, pots, econ, rules, sites = _two_site_setup(
        lgs=("LG011",), fixed_b=500_000.0, icu_tier_a="Basis", icu_tier_b="Komplex", required_icu_tier="Komplex"
    )
    # Default enforce_icu_tier_on_existing=True closes A
    default_res = optimise(
        market, pots, LBFW, econ, rules, sites,
        Settings(cost_per_specialist_fte=100_000.0, transition_cost_eur=0.0, retention=0.9, keep_every_lg=False),
        ONE_SCENARIO,
    )
    assert not default_res.units.set_index("site_id").loc["A", "keep"]
    assert any("forced closed" in w for w in default_res.warnings)

    # Opting out blocks inbound transfers and warns about Land Ausnahmegenehmigung
    soft_res = optimise(
        market, pots, LBFW, econ, rules, sites,
        Settings(
            cost_per_specialist_fte=100_000.0, transition_cost_eur=0.0, retention=0.9,
            keep_every_lg=False, enforce_icu_tier_on_existing=False,
        ),
        ONE_SCENARIO,
    )
    assert soft_res.units.set_index("site_id").loc["A", "keep"]
    assert not (soft_res.flows["to_site"] == "A").any()
    assert any("Ausnahmegenehmigung" in w for w in soft_res.warnings)


def test_lock_core_and_deduction_60_fail_closed_without_emergency_tier():
    market, pots, econ, rules, sites = _two_site_setup()
    sites_no_col = sites.drop(columns=["emergency_tier"])
    with pytest.raises(ValueError, match="explicit 'emergency_tier' column"):
        optimise(
            market, pots, LBFW, econ, rules, sites_no_col,
            Settings(cost_per_specialist_fte=100_000.0, transition_cost_eur=0.0, emergency_tier_policy="lock_core"),
            ONE_SCENARIO,
        )
    sites_blank = sites.copy()
    sites_blank.loc[sites_blank["site_id"] == "B", "emergency_tier"] = None
    with pytest.raises(ValueError, match="Invalid or missing emergency_tier"):
        optimise(
            market, pots, LBFW, econ, rules, sites_blank,
            Settings(cost_per_specialist_fte=100_000.0, transition_cost_eur=0.0, emergency_tier_policy="lock_core"),
            ONE_SCENARIO,
        )
    # Explicit emergency_tier_policy='ignore' still runs when column is absent, with a warning
    res_ign = optimise(
        market, pots, LBFW, econ, rules, sites_no_col,
        Settings(cost_per_specialist_fte=100_000.0, transition_cost_eur=0.0, emergency_tier_policy="ignore"),
        ONE_SCENARIO,
    )
    assert res_ign.status == "Optimal"
