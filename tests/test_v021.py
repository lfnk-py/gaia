"""v0.2.1 regression tests: real-layout BA catalog headers, realistic Engine P scaling, plain BW CFO brief + JSON."""

from __future__ import annotations

import json
import openpyxl
import pytest

from vektor_alloc import bw_market, catalog, engine_p, synth


def test_real_inek_belegabteilung_header_layout_parses_cleanly(tmp_path):
    """Mirror the exact 2027 InEK Belegabteilungen sheet layout (4 BA inlier variants -> shifted columns)."""
    full_xlsx = tmp_path / "Fallpauschalenkatalog 2027.xlsx"
    split_xlsx = tmp_path / "Zerlegter Fallpauschalenkatalog 2027.xlsx"

    wb_f = openpyxl.Workbook()
    ws_ba = wb_f.active
    ws_ba.title = "Belegabteilungen"
    ws_ba.append(["aG-DRG-Version 2027"])
    ws_ba.append([
        "DRG", "Parti-\ntion", "Bezeichnung 6)",
        "Bewertungsrelation bei\nBelegoperateur",
        "Bewertungsrelation bei\nBelegoperateur und\nBeleganästhesist",
        "Bewertungsrelation bei\nBelegoperateur und\nBeleghebamme",
        "Bewertungsrelation bei\nBelegoperateur,\nBeleganästhesist und\nBeleghebamme",
        "Mittlere\nVerweil-\ndauer 1)",
        "Untere Grenz-verweildauer: Erster Tag mit\nAbschlag 2), 5)",
        "Untere Grenz-verweildauer: Bewertungs-\nrelation pro Tag",
        "Obere Grenz-verweildauer: Erster Tag mit\nZuschlag",
        "Obere Grenz-verweildauer: Bewertungs-\nrelation pro Tag",
        "Verlegungs-\nabschlag pro Tag",
        "Ausnahme von\nVerlegung",
    ])
    ws_ba.append(["A13H", "O", "Beatmung BA", 2.529, 2.519, "-", "-", 11.1, 3, 0.300, 22, 0.100, 0.120, ""])
    wb_f.save(full_xlsx)

    wb_s = openpyxl.Workbook()
    ws_sba = wb_s.active
    ws_sba.title = "Belegabteilungen"
    ws_sba.append(["aG-DRG-Version 2027"])
    ws_sba.append([
        "MDC", "DRG", "Parti-\ntion", "Bezeichnung",
        "Vorhalte-bewertungsrelation bei Belegoperateur",
        "rDRG-Bewertungsrelation bei Belegoperateur",
        "Vorhalte-bewertungsrelation bei Belegoperateur und Beleganästhesist",
        "rDRG-Bewertungsrelation bei Belegoperateur und Beleganästhesist",
        "Vorhalte-bewertungsrelation bei Belegoperateur und Beleghebamme",
        "rDRG-Bewertungsrelation bei Belegoperateur und Beleghebamme",
        "Vorhalte-bewertungsrelation bei Belegoperateur, Beleganästhesist und Beleghebamme",
        "rDRG-Bewertungsrelation bei Belegoperateur, Beleganästhesist und Beleghebamme",
        "Untere Grenzverweildauer: Vorhalte-BR pro Tag",
        "Untere Grenzverweildauer: rDRG-BR pro Tag",
        "Obere Grenzverweildauer: Vorhalte-BR pro Tag",
        "Obere Grenzverweildauer: rDRG-BR pro Tag",
        "Verlegungsabschlag: Vorhalte-BR pro Tag",
        "Verlegungsabschlag: rDRG-BR pro Tag",
    ])
    ws_sba.append([
        "Prä-MDC", "A13H", "O", "Beatmung BA",
        0.4596, 2.0694, 0.4541, 2.0649, "-", "-", "-", "-",
        0.0600, 0.2400, 0.0200, 0.0800, 0.0240, 0.0960,
    ])
    wb_s.save(split_xlsx)

    rows, report = catalog.build_catalog(full_xlsx, split_xlsx, department="BA")
    assert len(rows) == 1
    assert not report["split_violations"]
    r = rows[0]
    assert r["mvwd"] == pytest.approx(11.1)
    assert r["ugvd_first_day"] == 3
    assert r["ugvd_vorhalte_br_day"] == pytest.approx(0.0600)
    assert r["ogvd_rdrg_br_day"] == pytest.approx(0.0800)
    assert r["transfer_vorhalte_br_day"] == pytest.approx(0.0240)


def test_procurement_target_spend_scales_realistically():
    sites = ["990801101", "990801102", "990801103", "990801104"]
    lines = synth.procurement_lines(sites, seed=17, target_spend_eur=18_000_000.0)
    site_tbl, prod_tbl, excluded = engine_p.price_dispersion(lines, annualise_months=12)
    summ = engine_p.summary(site_tbl, prod_tbl, excluded)
    assert 12_000_000.0 <= summ["spend_benchmarked_eur"] <= 22_000_000.0
    assert 500_000.0 <= summ["recoverable_eur"] <= 3_000_000.0


def test_bw_demo_cfo_brief_human_labels_and_dashboard_json(tmp_path):
    res = bw_market.run_bw_demo(tmp_path / "demo_bw", inek_dir=tmp_path / "no_inek")
    brief = (tmp_path / "demo_bw" / "bw_cfo_brief.md").read_text(encoding="utf-8")
    # No raw synthetic site/LG slash codes in the CFO brief
    assert "99080110" not in brief
    assert "4,575.05 €" in brief
    assert "SYNTHETIC MODEL DEMONSTRATION" in brief
    # Realistic supply spend (< 35M EUR for 4-site cluster, not 160M+ EUR)
    assert res["p_summary"]["spend_benchmarked_eur"] < 35_000_000.0
    # Valid dashboard JSON exported alongside brief
    dash = json.loads((tmp_path / "demo_bw" / "bw_dashboard_data.json").read_text(encoding="utf-8"))
    assert dash["schema"] == "vektor-bw-dashboard-v0.2"
    assert dash["is_synthetic_demo"] is True
    assert len(dash["sites"]) == 4
    assert len(dash["frontier"]) >= 2
