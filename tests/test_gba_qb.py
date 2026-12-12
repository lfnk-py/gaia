"""Tests for G-BA Qualitätsberichte XML parser, PLZ/Land mapping, road retention, and ANB notices."""

from __future__ import annotations

import pandas as pd

from vektor_alloc import bw_market, gba_qb


def test_gba_xml_parser_plz_mapping_and_bw_by_filtering(tmp_path):
    assert gba_qb.plz_to_land("79379") == "DE-BW"
    assert gba_qb.plz_to_land("81925") == "DE-BY"
    assert gba_qb.plz_to_land("90402") == "DE-BY"

    (tmp_path / "bw_site.xml").write_text(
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
    (tmp_path / "by_site.xml").write_text(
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
    bw_only = gba_qb.load_qb_directory(tmp_path, region_code="DE-BW")
    by_only = gba_qb.load_qb_directory(tmp_path, region_code="DE-BY")
    assert bw_only["site_id"].tolist() == ["771234567"]
    assert by_only["site_id"].tolist() == ["770912345"]
    assert by_only.loc[0, "emergency_tier"] == "Umfassend"


def test_road_distance_retention_blocks_far_pairs():
    coords = pd.DataFrame([{"site_id": s.site_id, "lat": s.lat, "lon": s.lon} for s in bw_market.BW_DEMO_CLUSTER])
    ret = gba_qb.retention_from_coordinates(coords, max_road_km=120.0)
    pairs = {tuple(sorted((r.from_site, r.to_site))) for r in ret.itertuples(index=False)}
    assert ("990801102", "990801104") in pairs
    assert ("990801101", "990801102") not in pairs


def test_gba_notice_checklist_cites_anb_sections():
    steps = " ".join(gba_qb.gba_notice_checklist(report_year=2024, redistributes_excerpts=True))
    for token in ("§ 2", "§ 3", "§ 4", "§ 5", "§ 9", "www.g-ba.de/qualitaetsberichte"):
        assert token in steps
