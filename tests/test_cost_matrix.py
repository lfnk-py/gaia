"""InEK Report-Browser cost matrix tests: required inflation_factor, relational CSV, Tier 1/2, CEI."""

from __future__ import annotations

from pathlib import Path

import pandas as pd
import pytest

from vektor_alloc import cost_matrix, datenbrowser

INEK_DIR = Path(__file__).resolve().parents[2] / "hospitaldata"


def test_inflation_factor_is_required(tmp_path):
    csv_path = tmp_path / "matrix.csv"
    csv_path.write_text("DRG;KAG 1;KAG 3;KAG 4a;KAG 5;KAG 6a;KAG 7;KAG 8\nF62C;500;200;100;0;150;300;400\n", encoding="utf-8")
    with pytest.raises(ValueError, match="inflation_factor is required"):
        cost_matrix.read_cost_matrix(csv_path)
    with pytest.raises(ValueError, match="must be positive"):
        cost_matrix.read_cost_matrix(csv_path, inflation_factor=0.0)


def test_flat_csv_tier1_tier2_fallback_and_cei(tmp_path):
    csv_path = tmp_path / "inek_report_browser.csv"
    csv_path.write_text(
        "DRG;KAG 1;KAG 2;KAG 3;KAG 4a;KAG 4b;KAG 5;KAG 6a;KAG 6b;KAG 6c;KAG 7;KAG 8;KSt 4 OP-Bereich\n"
        "I47C;800,00;1.500,00;400,00;100,00;0,00;1.200,00;300,00;0,00;200,00;500,00;700,00;1.400,00\n",
        encoding="utf-8",
    )
    matrix = cost_matrix.read_cost_matrix(csv_path, inflation_factor=1.0, cost_year=2024)
    assert matrix.attrs["cost_year"] == 2024
    assert matrix.loc[0, "var_material_eur"] == pytest.approx(1800.0)
    assert matrix.loc[0, "norm_ex_pflege_eur"] == pytest.approx(4200.0)

    lg_year = pd.DataFrame([
        {"site_id": "S1", "data_year": 2025, "service_group_code": "LG023", "care_setting": "INPATIENT",
         "case_count": 100, "valued_case_count": 100, "sum_vorhalte_br": 50.0, "sum_rdrg_br": 100.0,
         "sum_los_days": 600, "is_suppressed": False},
        {"site_id": "S2", "data_year": 2025, "service_group_code": "LG023", "care_setting": "INPATIENT",
         "case_count": 50, "valued_case_count": 50, "sum_vorhalte_br": 25.0, "sum_rdrg_br": 50.0,
         "sum_los_days": 300, "is_suppressed": False},
    ])
    drg_year = pd.DataFrame([
        {"site_id": "S1", "data_year": 2025, "service_group_code": "LG023", "care_setting": "INPATIENT", "drg_code": "I47C", "case_count": 100},
        {"site_id": "S2", "data_year": 2025, "service_group_code": "LG023", "care_setting": "INPATIENT", "drg_code": "I47C", "case_count": 50},
    ])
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
    assert by_site.loc["S2", "cost_source"] == "TIER2_INEK_NORM_ESTIMATE"
    assert by_site.loc["S2", "var_cost_per_case"] == pytest.approx(2000.0)
    assert cei.loc[0, "var_cost_efficiency_index"] == pytest.approx(1.15)
    assert cei.loc[0, "var_cost_gap_eur"] == pytest.approx(30_000.0)


def test_relational_inek_report_browser_csv_and_finder(tmp_path):
    sub = tmp_path / "Datenlieferung_Drg_Kosten_2024_gruppiert_nach_2026"
    sub.mkdir()
    (sub / "RepBrDrg_HA_25_Kosten.csv").write_text("IO_DRG;IO_BereichNr\n", encoding="utf-8")
    csv_path = sub / "RepBrDrg_HA_26_Kosten.csv"
    csv_path.write_text(
        "\ufeffIO_DRG;IO_BereichNr;IO_KArt1;IO_KArt2;IO_KArt3;IO_KArt4a;IO_KArt4b;IO_KArt5;IO_KArt6a;IO_KArt6b;IO_KArt6c;IO_KArt7;IO_KArt8;IO_Summe\n"
        "801A;1;1530,59;0,00;338,75;280,43;211,35;0,00;245,73;17,34;40,31;822,75;1949,84;5437,09\n"
        "801A;4;438,93;0,00;418,58;16,34;14,26;280,24;178,33;166,57;43,30;204,50;288,34;2049,39\n",
        encoding="utf-8",
    )
    assert cost_matrix.find_report_browser_cost_file(tmp_path, "HA").name == "RepBrDrg_HA_26_Kosten.csv"
    df = cost_matrix.read_cost_matrix(csv_path, inflation_factor=1.06, cost_year=2024)
    assert df.loc[0, "kst_op_eur"] == pytest.approx(2049.39 * 1.06)
    assert df.attrs["cost_year"] == 2024


@pytest.mark.skipif(
    cost_matrix.find_report_browser_cost_file(INEK_DIR, "HA") is None,
    reason="Real InEK Report-Browser Kosten CSV not present in ../hospitaldata",
)
def test_real_inek_report_browser_and_bw_export_in_hospitaldata():
    ha_path = cost_matrix.find_report_browser_cost_file(INEK_DIR, "HA")
    df = cost_matrix.read_cost_matrix(ha_path, inflation_factor=1.0, cost_year=2024)
    assert len(df) > 1000
    assert df.set_index("drg_code").loc["801A", "kst_op_eur"] == pytest.approx(2049.39)
    bw = datenbrowser.find_full_year_export(INEK_DIR, 2025, land="Baden-Württemberg")
    if bw is not None:
        assert bw.cases > 1_500_000
