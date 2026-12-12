"""Bayern (DE-BY) StMGP parser, urban retention, asymmetric split, and E2E demo."""

from __future__ import annotations

import json

import openpyxl
import pandas as pd
import pytest

from vektor_alloc import gba_qb, stmgp_by


def test_resolve_lg_code_handles_stmgp_formats():
    assert stmgp_by.resolve_lg_code("LG 1 - Allgemeine Innere Medizin") == "LG001"
    assert stmgp_by.resolve_lg_code("LG 14 - Allgemeine Chirurgie") == "LG014"
    assert stmgp_by.resolve_lg_code("Endoprothetik Hüfte") == "LG023"
    assert stmgp_by.resolve_lg_code("Revision Hüftendoprothese") == "LG025"
    assert stmgp_by.resolve_lg_code("Wirbelsäuleneingriffe") == "LG028"
    assert stmgp_by.resolve_lg_code("Bariatrische Chirurgie") == "LG030"


def test_read_stmgp_assignments_csv_and_xlsx(tmp_path):
    csv_path = tmp_path / "stmgp_by.csv"
    csv_path.write_text(
        "Region;Landkreis;Krankenhaus;Leistungsgruppe;Status\n"
        "Oberbayern;München;Modellklinik Oberbayern A;Endoprothetik Hüfte;Zugewiesen\n"
        "Oberbayern;München;Modellklinik Oberbayern A;Wirbelsäuleneingriffe;Zugewiesen\n"
        "Oberbayern;München;Modellklinik Oberbayern A;Allgemeine Innere Medizin;Zugewiesen\n"
        "Oberbayern;München;Modellklinik Oberbayern C;Endoprothetik Hüfte;Abgelehnt\n",
        encoding="utf-8",
    )
    site_map = {"Modellklinik Oberbayern A": "770900101", "Modellklinik Oberbayern C": "770900103"}
    df = stmgp_by.read_stmgp_assignments(csv_path, site_id_map=site_map)
    assert len(df) == 4
    assert stmgp_by.summarize_stmgp_assignments(df) == {
        "total_rows": 4, "assigned_rows": 3, "distinct_sites": 1, "distinct_lgs": 3, "selective_lg_assignments": 2,
    }

    xlsx_path = tmp_path / "stmgp.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["Regierungsbezirk", "Landkreis", "Krankenhaus", "Leistungsgruppe"])
    ws.append(["Schwaben", "Augsburg", "Modellklinik Schwaben Nord", "Bariatrische Chirurgie"])
    wb.save(xlsx_path)
    df_x = stmgp_by.read_stmgp_assignments(xlsx_path)
    assert df_x.loc[0, "service_group_code"] == "LG030" and df_x.loc[0, "is_selective_lg"]
    assert df_x.loc[0, "site_id"].startswith("98") and len(df_x.loc[0, "site_id"]) == 9


def test_urban_retention_and_selective_lg_split():
    sel = set(stmgp_by.BY_SELECTIVE_LGS)
    counts = {s.city: len(set(s.lg_cases) & sel) for s in stmgp_by.BY_DEMO_CLUSTER}
    assert counts["Oberbayern-Nordost (Campus A)"] == 6
    assert counts["Oberbayern-Süd (Campus B)"] == 4
    assert counts["Oberbayern-Südost (Campus C)"] == 0
    assert counts["Oberbayern-Nord (Campus D)"] == 0

    coords = pd.DataFrame([{"site_id": s.site_id, "lat": s.lat, "lon": s.lon} for s in stmgp_by.BY_DEMO_CLUSTER])
    ret = gba_qb.retention_from_coordinates(coords, max_road_km=60.0)
    assert len(ret) == 6 and (ret["road_km"] < 20.0).all() and (ret["retention"] > 0.85).all()


@pytest.mark.slow
def test_by_demo_end_to_end_via_federal_pipeline(tmp_path):
    out = tmp_path / "demo_by"
    res = stmgp_by.run_by_demo(out, inek_dir=tmp_path / "no_inek")
    assert res["plan"].status == "Optimal"
    assert res["land"] == "DE-BY"
    assert res["lbfw_eur"] == pytest.approx(stmgp_by.LBFW_BY_2026_VDEK)
    brief_md = (out / "by_cfo_brief.md").read_text(encoding="utf-8")
    assert "Bayern Hospital Reform" in brief_md and "4,562.26 €" in brief_md
    assert "SYNTHETIC MODEL DEMONSTRATION" in brief_md and "99090110" not in brief_md
    dash = json.loads((out / "by_dashboard_data.json").read_text(encoding="utf-8"))
    html = (out / "by_executive_brief.html").read_text(encoding="utf-8")
    assert dash["land"] == "DE-BY" and dash["cluster_name"] in html
