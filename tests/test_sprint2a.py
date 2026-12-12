"""Sprint 2A tests: site closure overhead release, OR capacity, hiring caps, ICU tiers, cost matrix."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from vektor_alloc import anlage1, cost_matrix, warehouse
from vektor_alloc.consolidation import Settings, optimise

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
    icu_tier_a=None,
    icu_tier_b=None,
    required_icu_tier=None,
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
        {"site_id": "A", "bed_days": bed_cap_a, "overhead_eur": overhead_a, "site_closure_cost_eur": 0.0},
        {"site_id": "B", "bed_days": 5000.0, "overhead_eur": overhead_b, "site_closure_cost_eur": site_closure_cost_b},
    ]
    if or_cap_a is not None:
        site_rows[0]["or_minutes"] = or_cap_a
        site_rows[1]["or_minutes"] = 50_000.0
    if icu_tier_a is not None or icu_tier_b is not None:
        site_rows[0]["icu_tier"] = icu_tier_a
        site_rows[1]["icu_tier"] = icu_tier_b
    return pd.DataFrame(rows), pots, pd.DataFrame(economics), rules, pd.DataFrame(site_rows)


def test_site_closure_releases_overhead_net_of_closure_cost():
    market, pots, econ, rules, sites = _two_site_setup(
        overhead_a=50_000.0, overhead_b=200_000.0, site_closure_cost_b=40_000.0
    )
    settings = Settings(cost_per_specialist_fte=100_000.0, retention=0.9, allow_site_closure=True)
    result = optimise(market, pots, LBFW, econ, rules, sites, settings, ONE_SCENARIO)
    assert result.status == "Optimal"
    cap = result.capacity.set_index("site_id")
    assert cap.loc["A", "site_open_after"] and not cap.loc["B", "site_open_after"]
    # Status quo incurs 250k overhead; Plan incurs 50k overhead + 40k site closure cost.
    sq_row = result.scenarios[result.scenarios["plan"] == "Status quo"].iloc[0]
    plan_row = result.scenarios[result.scenarios["plan"] == "Plan"].iloc[0]
    assert sq_row["site_overhead_eur"] == pytest.approx(250_000.0)
    assert plan_row["site_overhead_eur"] == pytest.approx(50_000.0)
    assert plan_row["site_closure_cost_eur"] == pytest.approx(40_000.0)
    expected_plan = 1e6 * 545 / 1050 + 1_090_000 - 654_000 - 436_000 - 100_000 - 50_000 - 40_000
    assert result.worst_case("Plan") == pytest.approx(expected_plan)
    assert result.objective_milp_eur == pytest.approx(result.worst_case("Plan"), rel=1e-9)


def test_or_minutes_blocks_hub_overload_before_beds():
    # A uses 1,000 * 60 = 60,000 OR mins; cap at 62,700 allows at most 45 arriving cases (50 moved at 0.9 retention).
    market, pots, econ, rules, sites = _two_site_setup(
        bed_cap_a=50_000.0, or_min_per_case=60.0, or_cap_a=62_700.0
    )
    settings = Settings(cost_per_specialist_fte=100_000.0, retention=0.9)
    result = optimise(market, pots, LBFW, econ, rules, sites, settings, ONE_SCENARIO)
    flows = result.flows.set_index(["from_site", "to_site"])
    assert flows.loc[("B", "A"), "cases_moved"] == pytest.approx(50.0)
    cap = result.capacity.set_index("site_id")
    assert cap.loc["A", "utilisation_after"] < 0.20
    assert cap.loc["A", "or_utilisation_after"] == pytest.approx(1.0)


def test_hiring_cap_is_non_fungible_across_lgs():
    # Site A runs LG023 (1000 cases -> 4 FTE) and LG024 (100 cases -> 2 FTE min).
    # Locking A/LG024 closed frees 2 FTE in LG024, which must NOT offset hiring in LG023 when A absorbs B/LG023.
    market, pots, econ, rules, sites = _two_site_setup(lgs=("LG023", "LG024"), cases_b=500.0, fixed_b=400_000.0)
    # Give A 1,000 cases in LG023 (4 FTE) and 100 cases in LG024 (2 FTE)
    market.loc[(market["site_id"] == "A") & (market["service_group_code"] == "LG024"), ["cases_prev", "vbr_prev"]] = [100.0, 50.0]
    # B has 500 cases in LG023 (at 0.9 retention -> 450 arriving -> needs +1.8 FTE at A).
    # Cap site-wide hiring at 0.5 FTE -> A/LG023 can only absorb 125 arriving cases (4.5 FTE total).
    settings = Settings(
        cost_per_specialist_fte=100_000.0,
        retention=0.9,
        locked_closed=(("A", "LG024"), ("B", "LG023")),
        max_fte_hire_site=0.5,
        staff_transfer_rate=0.0,
    )
    result = optimise(market, pots, LBFW, econ, rules, sites, settings, ONE_SCENARIO)
    a_lg023 = result.units.set_index(["site_id", "service_group_code"]).loc[("A", "LG023")]
    assert a_lg023["fte_after"] == pytest.approx(4.5)
    assert a_lg023["cases_after"] == pytest.approx(1125.0)


def test_staff_transfer_offsets_hiring_cap_within_same_lg():
    # B/LG023 has 500 cases -> 2.0 FTE. With staff_transfer_rate=0.5, 1.0 FTE can follow to A/LG023.
    # Plus max_fte_hire_unit=0.5 gives A/LG023 headroom for +1.5 FTE -> 5.5 FTE -> 1,375 cases.
    market, pots, econ, rules, sites = _two_site_setup(cases_b=500.0, fixed_b=400_000.0)
    settings = Settings(
        cost_per_specialist_fte=100_000.0,
        retention=0.9,
        locked_closed=(("B", "LG023"),),
        max_fte_hire_unit=0.5,
        staff_transfer_rate=0.5,
    )
    result = optimise(market, pots, LBFW, econ, rules, sites, settings, ONE_SCENARIO)
    a_unit = result.units.set_index("site_id").loc["A"]
    assert a_unit["fte_after"] == pytest.approx(5.5)
    assert a_unit["cases_after"] == pytest.approx(1375.0)


def test_icu_tier_blocks_inbound_and_optionally_forces_closure():
    # A has Basis ICU, LG011 requires Komplex. B closes, but A cannot receive B's patients.
    market, pots, econ, rules, sites = _two_site_setup(
        lgs=("LG011",), fixed_b=500_000.0, icu_tier_a="Basis", icu_tier_b="Komplex", required_icu_tier="Komplex"
    )
    soft = Settings(cost_per_specialist_fte=100_000.0, retention=0.9, keep_every_lg=False)
    res_soft = optimise(market, pots, LBFW, econ, rules, sites, soft, ONE_SCENARIO)
    units_soft = res_soft.units.set_index("site_id")
    assert units_soft.loc["A", "keep"] and not units_soft.loc["B", "keep"]
    assert not (res_soft.flows["to_site"] == "A").any()
    assert any("inbound transfers blocked" in w for w in res_soft.warnings)

    strict = Settings(
        cost_per_specialist_fte=100_000.0, retention=0.9, keep_every_lg=False, enforce_icu_tier_on_existing=True
    )
    res_strict = optimise(market, pots, LBFW, econ, rules, sites, strict, ONE_SCENARIO)
    assert not res_strict.units.set_index("site_id").loc["A", "keep"]
    assert any("forced closed" in w for w in res_strict.warnings)


def test_anlage1_icu_tier_gap_detection():
    # S1 has LG011 + LG064 at Basis (fails Komplex); S2 has LG011 + LG064 at Komplex (passes);
    # S3 has LG011 without LG064 (already flagged as missing LG064, not double-flagged for tier).
    portfolio = pd.DataFrame([
        {"site_id": "S1", "service_group_code": "LG011"},
        {"site_id": "S1", "service_group_code": "LG064"},
        {"site_id": "S1", "service_group_code": "LG001"},
        {"site_id": "S2", "service_group_code": "LG011"},
        {"site_id": "S2", "service_group_code": "LG064"},
        {"site_id": "S2", "service_group_code": "LG001"},
        {"site_id": "S3", "service_group_code": "LG011"},
        {"site_id": "S3", "service_group_code": "LG001"},
    ])
    gaps = anlage1.site_requirement_gaps(portfolio, site_icu_tiers={"S1": "Basis", "S2": "Komplex", "S3": None})
    s1_gaps = gaps[gaps["site_id"] == "S1"]["missing_on_site"].tolist()
    s2_gaps = gaps[gaps["site_id"] == "S2"]["missing_on_site"].tolist()
    s3_lg011_gaps = gaps[(gaps["site_id"] == "S3") & (gaps["service_group_code"] == "LG011")]["missing_on_site"].tolist()
    assert s1_gaps == ["LG064 tier Komplex (site has Basis)"]
    assert s2_gaps == []
    assert s3_lg011_gaps == ["LG064"]


def test_cost_matrix_tier1_tier2_fallback_and_cei(tmp_path):
    csv_path = tmp_path / "inek_report_browser.csv"
    csv_path.write_text(
        "DRG;KAG 1;KAG 2;KAG 3;KAG 4a;KAG 4b;KAG 5;KAG 6a;KAG 6b;KAG 6c;KAG 7;KAG 8;KSt 4 OP-Bereich\n"
        "I47C;800,00;1.500,00;400,00;100,00;0,00;1.200,00;300,00;0,00;200,00;500,00;700,00;1.400,00\n",
        encoding="utf-8",
    )
    matrix = cost_matrix.read_cost_matrix(csv_path)
    # KAG 2 (1,500) must be excluded; var_material = 100+1200+300+200 = 1800; norm_var = 1800 + 0.5*400 = 2000
    assert matrix.loc[0, "var_material_eur"] == pytest.approx(1800.0)
    assert matrix.loc[0, "norm_ex_pflege_eur"] == pytest.approx(800 + 400 + 1800 + 1200)

    lg_year = pd.DataFrame([
        {"site_id": "S1", "data_year": 2025, "service_group_code": "LG023", "care_setting": "INPATIENT",
         "case_count": 100, "valued_case_count": 100, "sum_vorhalte_br": 50.0, "sum_rdrg_br": 100.0,
         "sum_los_days": 600, "is_suppressed": False},
        {"site_id": "S2", "data_year": 2025, "service_group_code": "LG023", "care_setting": "INPATIENT",
         "case_count": 50, "valued_case_count": 50, "sum_vorhalte_br": 25.0, "sum_rdrg_br": 50.0,
         "sum_los_days": 300, "is_suppressed": False},
    ])
    drg_year = pd.DataFrame([
        {"site_id": "S1", "data_year": 2025, "service_group_code": "LG023", "care_setting": "INPATIENT",
         "drg_code": "I47C", "case_count": 100},
        {"site_id": "S2", "data_year": 2025, "service_group_code": "LG023", "care_setting": "INPATIENT",
         "drg_code": "I47C", "case_count": 50},
    ])
    # S1 has Tier-1 client actuals 15% above norm (2,300 EUR/case); S2 falls back to Tier-2 InEK norm (2,000 EUR/case).
    resources = pd.DataFrame([
        {"site_id": "S1", "data_year": 2025, "service_group_code": "LG023",
         "cost_pharma_eur": 20_000.0, "cost_implants_eur": 150_000.0,
         "cost_med_supplies_eur": 40_000.0, "cost_ext_services_eur": 20_000.0,
         "cost_infra_eur": 100_000.0, "or_minutes_used": 9_500},
    ])
    econ, cei = cost_matrix.build_unit_economics(lg_year, drg_year, matrix, resources)
    by_site = econ.set_index("site_id")
    assert by_site.loc["S1", "cost_source"] == "TIER1_CLIENT_ACTUAL"
    assert by_site.loc["S1", "var_cost_per_case"] == pytest.approx(2300.0)
    assert by_site.loc["S1", "or_minutes_per_case"] == pytest.approx(95.0)
    assert by_site.loc["S2", "cost_source"] == "TIER2_INEK_NORM"
    assert by_site.loc["S2", "var_cost_per_case"] == pytest.approx(2000.0)
    assert by_site.loc["S2", "or_minutes_per_case"] == pytest.approx(1400.0 / cost_matrix.DEFAULT_EUR_PER_OR_MINUTE)
    assert len(cei) == 1
    assert cei.loc[0, "var_cost_efficiency_index"] == pytest.approx(1.15)
    assert cei.loc[0, "var_cost_gap_eur"] == pytest.approx(30_000.0)


def test_warehouse_drg_cost_norm_roundtrip(tmp_path):
    csv_path = tmp_path / "matrix.csv"
    csv_path.write_text(
        "DRG;KAG 1;KAG 3;KAG 4a;KAG 5;KAG 6a;KAG 7;KAG 8;KSt 4 OP-Bereich\n"
        "F62C;500;200;100;0;150;300;400;0\n",
        encoding="utf-8",
    )
    matrix = cost_matrix.read_cost_matrix(csv_path)
    con = warehouse.connect(":memory:")
    try:
        n = warehouse.load_drg_cost_norm(con, matrix, "Report-Browser-2026")
        loaded = warehouse.drg_cost_norm(con, "Report-Browser-2026")
    finally:
        con.close()
    assert n == 1
    assert loaded.loc[0, "drg_code"] == "F62C"
    assert loaded.loc[0, "var_material_eur"] == pytest.approx(250.0)
