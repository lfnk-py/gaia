"""v0.2.3 tests: lightweight Bayern (DE-BY) StMGP assignment parser, PLZ filter, urban retention, and runner."""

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
    assert stmgp_by.resolve_lg_code("Komplexe Gastroenterologie") == "LG004"


def test_read_stmgp_assignments_csv_and_xlsx(tmp_path):
    csv_path = tmp_path / "stmgp_by_20261208.csv"
    csv_path.write_text(
        "Region;Landkreis;Krankenhaus;Leistungsgruppe;Status\n"
        "Oberbayern;München;Modellklinik Oberbayern A;Endoprothetik Hüfte;Zugewiesen\n"
        "Oberbayern;München;Modellklinik Oberbayern A;Wirbelsäuleneingriffe;Zugewiesen\n"
        "Oberbayern;München;Modellklinik Oberbayern A;Allgemeine Innere Medizin;Zugewiesen\n"
        "Oberbayern;München;Modellklinik Oberbayern C;Endoprothetik Hüfte;Abgelehnt\n",
        encoding="utf-8",
    )
    site_map = {
        "Modellklinik Oberbayern A": "770900101",
        "Modellklinik Oberbayern C": "770900103",
    }
    df = stmgp_by.read_stmgp_assignments(csv_path, site_id_map=site_map)
    assert len(df) == 4
    assert df.loc[df["service_group_code"] == "LG023", "is_selective_lg"].all()
    assert not df.loc[df["service_group_code"] == "LG001", "is_selective_lg"].any()
    summ = stmgp_by.summarize_stmgp_assignments(df)
    assert summ == {
        "total_rows": 4,
        "assigned_rows": 3,
        "distinct_sites": 1,
        "distinct_lgs": 3,
        "selective_lg_assignments": 2,
    }

    # Excel roundtrip with deterministic fallback site_id when Standortnummer absent
    xlsx_path = tmp_path / "stmgp.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["Regierungsbezirk", "Landkreis", "Krankenhaus", "Leistungsgruppe"])
    ws.append(["Schwaben", "Augsburg", "Modellklinik Schwaben Nord", "Bariatrische Chirurgie"])
    wb.save(xlsx_path)
    df_x = stmgp_by.read_stmgp_assignments(xlsx_path)
    assert df_x.loc[0, "service_group_code"] == "LG030"
    assert df_x.loc[0, "is_selective_lg"]
    assert df_x.loc[0, "site_id"].startswith("98") and len(df_x.loc[0, "site_id"]) == 9


def test_gba_plz_and_xml_support_bayern(tmp_path):
    assert gba_qb.plz_to_land("81925") == "DE-BY"  # Oberbayern grid
    assert gba_qb.plz_to_land("90402") == "DE-BY"  # Nürnberg
    assert gba_qb.plz_to_land("97070") == "DE-BY"  # Würzburg
    assert gba_qb.plz_to_land("79379") == "DE-BW"  # Müllheim

    xml_by = tmp_path / "by.xml"
    xml_by.write_text(
        """<?xml version="1.0" encoding="UTF-8"?>
        <Qualitaetsbericht>
          <Krankenhaus>
            <Standortnummer>770912345</Standortnummer>
            <Name>Modellklinik Oberbayern A</Name>
            <Postleitzahl>81925</Postleitzahl>
            <Anzahl_Betten>950</Anzahl_Betten>
            <Umfassende_Notfallversorgung/>
          </Krankenhaus>
        </Qualitaetsbericht>""",
        encoding="utf-8",
    )
    loaded = gba_qb.load_qb_directory(tmp_path, region_code="DE-BY")
    assert len(loaded) == 1
    assert loaded.loc[0, "site_id"] == "770912345"
    assert loaded.loc[0, "emergency_tier"] == "Umfassend"


def test_munich_urban_retention_and_selective_lg_split():
    # Verify synthetic asymmetric selective-LG split across model campuses A-D
    sel = set(stmgp_by.BY_SELECTIVE_LGS)
    counts = {s.city: len(set(s.lg_cases) & sel) for s in stmgp_by.BY_DEMO_CLUSTER}
    assert counts["Oberbayern-Nordost (Campus A)"] == 6
    assert counts["Oberbayern-Süd (Campus B)"] == 4
    assert counts["Oberbayern-Südost (Campus C)"] == 0
    assert counts["Oberbayern-Nord (Campus D)"] == 0

    coords = pd.DataFrame([{"site_id": s.site_id, "lat": s.lat, "lon": s.lon} for s in stmgp_by.BY_DEMO_CLUSTER])
    ret = gba_qb.retention_from_coordinates(coords, max_road_km=60.0)
    # All 6 campus pairs inside Munich are within 20 km road -> high urban retention (> 85%)
    assert len(ret) == 6
    assert (ret["road_km"] < 20.0).all()
    assert (ret["retention"] > 0.85).all()


def test_by_demo_end_to_end_reuses_federal_pipeline(tmp_path):
    res = stmgp_by.run_by_demo(tmp_path / "demo_by", inek_dir=tmp_path / "no_inek")
    assert res["plan"].status == "Optimal"
    assert res["land"] == "DE-BY"
    assert res["lbfw_eur"] == pytest.approx(stmgp_by.LBFW_BY_2026_VDEK)
    brief = (tmp_path / "demo_by" / "by_cfo_brief.md").read_text(encoding="utf-8")
    assert "Bayern Hospital Reform" in brief
    assert "4,562.26 €" in brief
    assert "SYNTHETIC MODEL DEMONSTRATION" in brief
    assert "99090110" not in brief
    assert (tmp_path / "demo_by" / "by_report.md").exists()
    assert (tmp_path / "demo_by" / "edge_out" / "dpo_anonymization_memo.md").exists()
    dash = json.loads((tmp_path / "demo_by" / "by_dashboard_data.json").read_text(encoding="utf-8"))
    assert dash["land"] == "DE-BY"
    assert dash["land_name"] == "Bayern"
    assert len(dash["sites"]) == 4
