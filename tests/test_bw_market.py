"""Baden-Württemberg market, short-stay sensitivity, Engine P antitrust & scaling, and E2E demo."""

from __future__ import annotations

import json

import pandas as pd
import pytest

from vektor_alloc import bw_market, engine_p, scenarios, synth


def test_short_stay_shock_math_and_hypothetical_flag():
    sample_stay = pd.DataFrame([
        {"site_id": "990801102", "data_year": 2025, "service_group_code": "LG014", "care_setting": "HYBRID_DRG",
         "stay_bucket": "0_nights", "case_count": 100, "sum_vorhalte_br": None, "sum_rdrg_br": None, "is_suppressed": False},
        {"site_id": "990801102", "data_year": 2025, "service_group_code": "LG014", "care_setting": "INPATIENT",
         "stay_bucket": "1_2_nights", "case_count": 200, "sum_vorhalte_br": 60.0, "sum_rdrg_br": 140.0, "is_suppressed": False},
    ])
    _, totals = scenarios.short_stay_shock(sample_stay, lbfw_eur=4000.0)
    assert totals["shock_2027_sameday_eur"] == pytest.approx(81_000.0)
    assert totals["shock_2028_kurzzeit_eur"] == pytest.approx(60_000.0)
    assert totals["vorhalte_br_at_risk_2028"] == pytest.approx(15.0)
    assert totals["is_hypothetical_sensitivity"] is True


def test_procurement_target_spend_scaling_and_single_group_antitrust_guard():
    sites = ["990801101", "990801102", "990801103", "990801104"]
    lines = synth.procurement_lines(sites, seed=17, target_spend_eur=18_000_000.0)
    site_tbl, prod_tbl, excluded = engine_p.price_dispersion(lines, annualise_months=12)
    summ = engine_p.summary(site_tbl, prod_tbl, excluded)
    assert 12_000_000.0 <= summ["spend_benchmarked_eur"] <= 22_000_000.0
    assert 500_000.0 <= summ["recoverable_eur"] <= 3_000_000.0

    # Pooling multiple independent operator groups must be refused (§ 1 GWB / Art. 101 TFEU)
    cross_group = lines.copy()
    cross_group["group_id"] = ["GROUP_A" if s in sites[:2] else "GROUP_B" for s in cross_group["site_id"]]
    with pytest.raises(ValueError, match="§ 1 GWB"):
        engine_p.price_dispersion(cross_group)


@pytest.mark.slow
def test_bw_demo_end_to_end_generates_brief_html_and_enforces_force_flag(tmp_path):
    out = tmp_path / "demo_bw"
    res = bw_market.run_bw_demo(out, inek_dir=tmp_path / "no_inek")
    assert res["plan"].status == "Optimal"
    assert res["lbfw_eur"] == pytest.approx(bw_market.LBFW_BW_2026_VDEK)
    brief_md = (out / "bw_cfo_brief.md").read_text(encoding="utf-8")
    assert "99080110" not in brief_md
    assert "4,575.05 €" in brief_md
    assert "SYNTHETIC MODEL DEMONSTRATION" in brief_md
    assert "Maximum Gap to Internal P10" in brief_md
    assert "Land LG approval" in brief_md

    dash = json.loads((out / "bw_dashboard_data.json").read_text(encoding="utf-8"))
    html = (out / "bw_executive_brief.html").read_text(encoding="utf-8")
    assert dash["schema"] == "vektor-dashboard-v0.3"
    assert dash["is_synthetic_demo"] is True
    assert dash["cluster_name"] in html

    # Second run without force=True must refuse to overwrite warehouse_bw.duckdb
    with pytest.raises(FileExistsError, match="--force"):
        bw_market.run_bw_demo(out, inek_dir=tmp_path / "no_inek")
