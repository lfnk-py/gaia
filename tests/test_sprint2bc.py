"""Sprint 2B & 2C tests: Edge Collector v0.2 (stay_bucket, BA, LG structure, DPO memo),
G-BA XML parser, post-Feb-28 InEK publication harvester, DatenBrowser Land filter, and BW market demo."""

from __future__ import annotations

import csv
import duckdb
import openpyxl
import pandas as pd
import pytest

from vektor_alloc import bw_market, catalog, datenbrowser, gba_qb, inek_pub, synth, warehouse
from vektor_alloc.edge.collector import render_dpo_memo, run_collector


def _read_parquet(path):
    return duckdb.sql(f"SELECT * FROM read_parquet('{path.as_posix()}')").df()


def test_edge_v02_stay_bucket_suppression_and_parent_lock(edge_run):
    stay = _read_parquet(edge_run["out"] / "site_stay_bucket.parquet")
    lg = _read_parquet(edge_run["out"] / "site_lg_year.parquet")
    assert set(stay["stay_bucket"]) <= {"0_nights", "1_2_nights", "3plus_nights"}
    # Every published stay_bucket cell covers at least k = 5 cases.
    assert (stay.loc[~stay["is_suppressed"], "case_count"] >= 5).all()
    assert stay.loc[stay["is_suppressed"], ["case_count", "sum_vorhalte_br", "sum_rdrg_br"]].isna().all().all()
    # Parent LG suppression must propagate to stay_bucket.
    merged = stay.merge(
        lg[["site_id", "data_year", "service_group_code", "care_setting", "is_suppressed"]],
        on=["site_id", "data_year", "service_group_code", "care_setting"],
        suffixes=("_stay", "_lg"),
    )
    assert not (merged["is_suppressed_lg"] & ~merged["is_suppressed_stay"]).any()
    assert edge_run["manifest"]["privacy_checks"]["stay_bucket_parent_lock"] == "passed"


def test_edge_v02_belegabteilung_routing_and_lg_structure_and_dpo_memo(tmp_path, fixture_catalog_csv):
    # Build a Belegabteilung catalog with 0.5x weights so BA routing is unmistakably detectable.
    ha_rows = list(synth.FIXTURE_CATALOG.values())
    ba_rows = [{**r, "vorhalte_br": round(r["vorhalte_br"] * 0.5, 4), "rdrg_br": round(r["rdrg_br"] * 0.5, 4)}
               for r in ha_rows]
    ba_csv = tmp_path / "ba_catalog.csv"
    catalog.write_catalog_csv(ba_rows, ba_csv)

    # Write 10 identical DRG cases at site 990000101 in LG001 with Abteilungsart = BA (inlier stay 6 nights).
    fall_csv = tmp_path / "Fall.csv"
    grouping_csv = tmp_path / "grouping.csv"
    lg_struct_csv = tmp_path / "Krankenhausstruktur_Leistungsgruppen.csv"

    with fall_csv.open("w", encoding="utf-8", newline="") as f:
        w = csv.writer(f, delimiter=";")
        w.writerow(synth.FALL_HEADER)
        for i in range(10):
            row = [""] * len(synth.FALL_HEADER)
            row[synth.FALL_HEADER.index("IK")] = "990000001"
            row[synth.FALL_HEADER.index("Entlassender-Standort")] = "990000101"
            row[synth.FALL_HEADER.index("Entgeltbereich")] = "DRG"
            row[synth.FALL_HEADER.index("KH-internes-Kennzeichen")] = f"CASE-BA-{i:03d}"
            row[synth.FALL_HEADER.index("Aufnahmedatum")] = "202503010900"
            row[synth.FALL_HEADER.index("Entlassungsdatum")] = "202503071000"
            row[synth.FALL_HEADER.index("Leistungsgruppe")] = "LG001"
            w.writerow(row)

    with grouping_csv.open("w", encoding="utf-8", newline="") as f:
        w = csv.writer(f, delimiter=";")
        w.writerow(["IK", "KH-internes-Kennzeichen", "DRG", "Abteilungsart"])
        for i in range(10):
            w.writerow(["990000001", f"CASE-BA-{i:03d}", "F62C", "BA"])

    with lg_struct_csv.open("w", encoding="utf-8", newline="") as f:
        w = csv.writer(f, delimiter=";")
        w.writerow(["IK", "Erfassungszeitraum", "Standortnummer", "Leistungsgruppe", "LG-Bezug", "Zugewiesen"])
        w.writerow(["990000001", "2025GJ", "990000101", "LG001", "1", "1"])

    out_dir = tmp_path / "out"
    run = run_collector(
        fall_csv, out_dir, grouping_csv, fixture_catalog_csv,
        beleg_catalog_csv=ba_csv, lg_structure_csv=lg_struct_csv, write_dpo_memo=True,
    )
    lg = _read_parquet(out_dir / "site_lg_year.parquet")
    expected_vbr = 10 * round(synth.FIXTURE_CATALOG["F62C"]["vorhalte_br"] * 0.5, 4)
    assert lg.loc[0, "sum_vorhalte_br"] == pytest.approx(expected_vbr, abs=1e-3)
    struct = _read_parquet(out_dir / "site_lg_structure.parquet")
    assert struct["service_group_code"].tolist() == ["LG001"]
    memo = (out_dir / "dpo_anonymization_memo.md").read_text(encoding="utf-8")
    assert "§ 393 SGB V" in memo and "CASE-BA-000" not in memo
    assert run.local_audit["coverage"]["belegabteilung_cases"] == 10


def test_gba_xml_parser_and_road_distance_retention(tmp_path):
    xml_bw = tmp_path / "bw_site.xml"
    xml_bw.write_text(
        """<?xml version="1.0" encoding="UTF-8"?>
        <Qualitaetsbericht>
          <Berichtsjahr>2024</Berichtsjahr>
          <Krankenhaus>
            <Standortnummer>771234567</Standortnummer>
            <IK_Krankenhaus>260800123</IK_Krankenhaus>
            <Name>Musterklinik Südwest</Name>
            <Krankenhaustraeger>Modellträger Südwest</Krankenhaustraeger>
            <Postleitzahl>79379</Postleitzahl>
            <Ort>Musterstadt</Ort>
            <Anzahl_Betten>150</Anzahl_Betten>
            <Vollstationaere_Fallzahl>7091</Vollstationaere_Fallzahl>
            <Basisnotfallversorgung/>
            <Breitengrad>47.8075</Breitengrad>
            <Laengengrad>7.6308</Laengengrad>
          </Krankenhaus>
        </Qualitaetsbericht>""",
        encoding="utf-8",
    )
    xml_by = tmp_path / "by_site.xml"
    xml_by.write_text(
        """<?xml version="1.0" encoding="UTF-8"?>
        <Qualitaetsbericht>
          <Krankenhaus>
            <Standortnummer>779999999</Standortnummer>
            <Name>Musterklinik Südost</Name>
            <Postleitzahl>80331</Postleitzahl>
            <Bundesland>Bayern</Bundesland>
            <Anzahl_Betten>400</Anzahl_Betten>
          </Krankenhaus>
        </Qualitaetsbericht>""",
        encoding="utf-8",
    )
    bw_only = gba_qb.load_qb_directory(tmp_path, region_code="DE-BW")
    assert len(bw_only) == 1
    assert bw_only.loc[0, "site_id"] == "771234567"
    assert bw_only.loc[0, "beds_general"] == 150
    assert bw_only.loc[0, "emergency_tier"] == "Basis"

    # Real Black Forest / Lake Constance distances: Standort B <-> Standort D allowed, Standort B <-> Standort A blocked (>120 km)
    coords = pd.DataFrame([
        {"site_id": s.site_id, "lat": s.lat, "lon": s.lon} for s in bw_market.BW_DEMO_CLUSTER
    ])
    ret = gba_qb.retention_from_coordinates(coords, max_road_km=120.0)
    pairs = {tuple(sorted((r.from_site, r.to_site))) for r in ret.itertuples(index=False)}
    assert ("990801102", "990801104") in pairs   # Standort B <-> Standort D (~32 km road)
    assert ("990801101", "990801102") not in pairs  # Standort A <-> Standort B (>145 km road -> blocked)


def test_inek_publication_harvester_and_warehouse_load(tmp_path):
    pub_csv = tmp_path / "inek_2027_bw.csv"
    pub_csv.write_text(
        "Bundesland;Standortnummer;Standortname;Träger;Leistungsgruppe;Zugewiesen;Fallzahl;Planfallzahl;Vorhaltevolumen\n"
        "Baden-Württemberg;990801101;Modellklinik Nord;Modelltraeger A;LG001;Ja;3400;;950,5\n"
        "Baden-Württemberg;770000201;Modellklinik See;Modelltraeger B;LG001;Ja;5200;;1420,0\n"
        "Bayern;770000999;Modellklinik Ost;Modelltraeger C;LG001;Ja;6000;;1800,0\n",
        encoding="utf-8",
    )
    frames = inek_pub.read_inek_publication(
        pub_csv, land_filter="DE-BW", client_site_ids={"990801101"}
    )
    assert len(frames.assignments) == 2
    assert len(frames.site_basis) == 1  # only external rival goes to ref_site_lg_basis
    assert frames.land_volumes.loc[0, "vorhaltevolumen_br"] == pytest.approx(2370.5)

    con = warehouse.connect(":memory:")
    try:
        warehouse.load_frame(con, "dim_site", frames.sites)
        counts = warehouse.load_inek_publication(con, frames.assignments, frames.site_basis, frames.land_volumes)
    finally:
        con.close()
    assert counts == {"ref_lg_assignment": 2, "ref_site_lg_basis": 1, "ref_land_lg_volume": 1}


def test_datenbrowser_filters_by_land(tmp_path):
    def _mk(name, delivery, land_line=None):
        wb = openpyxl.Workbook()
        wb.active.title = "Hinweis"
        info = wb.create_sheet("Info")
        info.append(["Header"])
        info.append(["Datenlieferung"])
        info.append([delivery])
        if land_line:
            info.append(["Bundesland"])
            info.append([land_line])
        info.append(["Anzahl Fälle"])
        info.append(["Fallzahl", 1000.0])
        drg = wb.create_sheet("DRG-Verteilung")
        drg.append(["DRG", "Bezeichnung", "Fälle", "Prozent", "Mitt.VWD", "Stdabw.VWD"])
        drg.append(["F62C", "Test", 1000.0, 1.0, 6.0, 3.0])
        wb.save(tmp_path / name)

    _mk("nat.xlsx", "Datenlieferung DRG 2025 gruppiert nach 2026")
    _mk("bw.xlsx", "Datenlieferung DRG 2025 gruppiert nach 2026", "Baden-Württemberg")
    assert datenbrowser.find_full_year_export(tmp_path, 2025).path.name == "nat.xlsx"
    assert datenbrowser.find_full_year_export(tmp_path, 2025, land="Baden-Württemberg").path.name == "bw.xlsx"
    assert datenbrowser.find_full_year_export(tmp_path, 2025, land="Bayern") is None


def test_short_stay_shock_and_full_bw_demo_end_to_end(tmp_path):
    # Direct math check on short_stay_shock
    sample_stay = pd.DataFrame([
        {"site_id": "990801102", "data_year": 2025, "service_group_code": "LG014", "care_setting": "HYBRID_DRG",
         "stay_bucket": "0_nights", "case_count": 100, "sum_vorhalte_br": None, "sum_rdrg_br": None, "is_suppressed": False},
        {"site_id": "990801102", "data_year": 2025, "service_group_code": "LG014", "care_setting": "INPATIENT",
         "stay_bucket": "1_2_nights", "case_count": 200, "sum_vorhalte_br": 60.0, "sum_rdrg_br": 140.0, "is_suppressed": False},
    ])
    _, totals = bw_market.short_stay_shock(sample_stay, lbfw_eur=4000.0)
    # 2027: 100 * 0.45 * 4000 * 0.45 = 81,000 EUR; 2028: (60+140)*4000 * 0.25 * 0.30 = 60,000 EUR; VBR risk = 15.0
    assert totals["shock_2027_sameday_eur"] == pytest.approx(81_000.0)
    assert totals["shock_2028_kurzzeit_eur"] == pytest.approx(60_000.0)
    assert totals["vorhalte_br_at_risk_2028"] == pytest.approx(15.0)

    # Full end-to-end A + B + C Baden-Württemberg demo run (using fixture catalog in isolated tmp_path)
    res = bw_market.run_bw_demo(tmp_path / "demo_bw", inek_dir=tmp_path / "no_inek")
    assert res["plan"].status == "Optimal"
    assert res["lbfw_eur"] == pytest.approx(bw_market.LBFW_BW_2026_VDEK)
    assert res["lg_structure_rows"] > 0
    assert (tmp_path / "demo_bw" / "bw_cfo_brief.md").exists()
    assert (tmp_path / "demo_bw" / "bw_report.md").exists()
    assert (tmp_path / "demo_bw" / "edge_out" / "dpo_anonymization_memo.md").exists()
    assert (tmp_path / "demo_bw" / "edge_out" / "site_stay_bucket.parquet").exists()
