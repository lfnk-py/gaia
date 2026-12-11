import numpy as np
import pandas as pd
import pytest

from vektor_alloc import engine_f as F

POTS = pd.DataFrame([{"land": "L", "service_group_code": "LG011", "pot_vbr": 10_000.0}])


def market(rows):
    frame = pd.DataFrame(rows, columns=["site_id", "is_client", "assigned", "cases_prev", "vbr_prev", "plan_cases"])
    return frame.assign(land="L", service_group_code="LG011")


def test_inek_concept_worked_example():
    # Konzept § 37 Abs. 1 Satz 5 KHG, 28.09.2026, Tabelle 2 and the text around it.
    m = market([
        ("X", False, True, 15000, 6000, np.nan),   # constellation 1
        ("Y", True, True, 10000, 4000, 12000),     # constellation 2: Planfallzahl 12,000
        ("Z", False, True, np.nan, np.nan, 3000),  # constellation 3: new provider
    ])
    out = F.allocate(m, POTS, lbfw=1.0).set_index("site_id").loc[["X", "Y", "Z"]]
    assert out["constellation"].tolist() == [1, 2, 3]
    assert out["share"].tolist() == pytest.approx([0.5, 0.4, 0.1])
    assert out["vorhaltevolumen"].tolist() == pytest.approx([5000, 4000, 1000])


def test_new_provider_gets_the_case_weighted_land_average():
    m = market([
        ("X", False, True, 15000, 7500, np.nan),
        ("Y", False, True, 10000, 3000, np.nan),
        ("Z", True, True, np.nan, np.nan, 3000),
    ])
    out = F.allocate(m, POTS, 1.0).set_index("site_id")
    assert out.loc["Z", "vcmi"] == pytest.approx((7500 + 3000) / 25000)


def test_unassigned_site_gets_nothing_and_the_pot_is_shared_in_full():
    m = market([
        ("X", False, True, 15000, 6000, np.nan),
        ("Y", True, True, 10000, 4000, np.nan),
        ("W", False, False, 5000, 2000, np.nan),
    ])
    out = F.allocate(m, POTS, 4500.0).set_index("site_id")
    assert out.loc["W", "share"] == 0 and out.loc["W", "constellation"] == 0
    assert out["vorhaltevolumen"].sum() == pytest.approx(10_000)
    assert out["vorhaltebudget_eur"].sum() == pytest.approx(10_000 * 4500)


def test_competitor_losing_its_assignment_raises_the_client_budget():
    m = market([("X", False, True, 15000, 6000, np.nan), ("Y", True, True, 10000, 4000, np.nan)])
    base = F.allocate(m, POTS, 1.0)
    after = F.allocate(F.apply_actions(m, [F.SetAssignment("L", "LG011", "X", False)]), POTS, 1.0)
    assert F.client_delta(base, after)["delta_eur"].sum() == pytest.approx(10_000 - 4_000)


def test_shift_moves_the_case_number_and_hands_back_the_lg():
    m = market([
        ("A", True, True, 1000, 400, np.nan),
        ("B", True, True, 3000, 1200, np.nan),
        ("X", False, True, 4000, 1600, np.nan),
    ])
    out = F.allocate(F.apply_actions(m, [F.ShiftCases("L", "LG011", "A", "B")]), POTS, 1.0).set_index("site_id")
    assert not out.loc["A", "assigned"] and out.loc["A", "share"] == 0
    assert out.loc["B", "fallzahl"] == pytest.approx(4000)
    assert out.loc[["A", "B"], "share"].sum() == pytest.approx(0.5)  # equal VCMI: the group keeps its share


def test_new_entrant_and_planfallzahl_actions():
    m = market([("X", False, True, 10000, 4000, np.nan), ("Y", True, True, 10000, 4000, np.nan)])
    out = F.allocate(F.apply_actions(m, [F.AddSite("L", "LG011", "N", 5000)]), POTS, 1.0).set_index("site_id")
    assert out.loc["Y", "share"] == pytest.approx(0.4)
    with pytest.raises(KeyError):
        F.apply_actions(m, [F.SetPlanCases("L", "LG011", "missing", 1.0)])


def test_recalculation_keeps_numbers_inside_twenty_percent():
    assert F.recalculated_cases([100, 100, 100, 100], [119, 121, 81, 79]).tolist() == [100, 121, 100, 79]


def test_recalculation_cliff_for_the_client():
    m = market([("X", False, True, 10000, 4000, np.nan), ("Y", True, True, 10000, 4000, np.nan)])

    def client_volume(growth):
        newest = m["cases_prev"].to_numpy() * np.where(m["site_id"] == "X", 1 + growth, 1.0)
        out = F.allocate(F.recalculate(m, newest), POTS, 1.0)
        return out.loc[out["is_client"], "vorhaltevolumen"].sum()

    assert client_volume(0.19) == pytest.approx(5000)
    assert client_volume(0.25) == pytest.approx(10_000 / 2.25)


def test_recalculation_says_what_happens_to_planfallzahlen():
    m = market([("X", False, True, 10000, 4000, 12000), ("Y", True, True, 10000, 4000, np.nan)])
    newest = np.array([11000.0, 10000.0])  # X's newest 11,000 is within 20 % of its Planfallzahl 12,000
    cleared = F.recalculate(m, newest).set_index("site_id")
    assert np.isnan(cleared.loc["X", "plan_cases"]) and cleared.loc["X", "cases_prev"] == pytest.approx(12000)
    assert cleared.loc["X", "vbr_prev"] == pytest.approx(12000 * 0.4)
    kept = F.recalculate(m, np.array([20000.0, 10000.0]), plans="keep").set_index("site_id")
    assert kept.loc["X", "plan_cases"] == 12000 and kept.loc["X", "cases_prev"] == 10000
    with pytest.raises(ValueError):
        F.recalculate(m, newest, plans="maybe")


def test_convergence_path():
    path = F.convergence_path(target_eur=100.0, baseline_eur=130.0).set_index("year")["budget_eur"]
    assert path.to_dict() == pytest.approx({2027: 130.0, 2028: 119.8, 2029: 109.9, 2030: 100.0})


def test_stress_test_and_monte_carlo():
    m = market([
        ("X", False, True, 15000, 6000, np.nan),
        ("Y", True, True, 10000, 4000, np.nan),
        ("V", False, True, 8000, 3000, np.nan),
        ("W", True, True, 2000, 800, np.nan),
    ])
    stress = F.stress_test(m, POTS, 4500.0).set_index("scenario")["delta_eur"]
    inside = stress[stress.index.str.contains("innerhalb")]
    outside = stress[stress.index.str.contains("außerhalb")]
    assert len(inside) == 1 and abs(inside.iloc[0]) < 1e-6
    assert len(outside) == 1 and outside.iloc[0] < 0
    assert stress["Kleinster Wettbewerber verliert die LG"] > 0
    assert stress["Eigener kleinster Standort verliert die LG"] < 0
    by_lg, totals = F.monte_carlo(m, POTS, 4500.0, n_sims=500)
    assert len(totals) == 500
    assert by_lg.loc[0, "p05_delta_eur"] <= by_lg.loc[0, "median_delta_eur"] <= by_lg.loc[0, "p95_delta_eur"]
