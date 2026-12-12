"""Tests for InEK post-28.02.2027 per-Träger harvester and Engine F validation error metrics."""

from __future__ import annotations

import pandas as pd
import pytest

from vektor_alloc import engine_f, inek_pub, warehouse


def test_inek_publication_harvester_and_warehouse_load(tmp_path):
    pub_csv = tmp_path / "inek_2027_bw.csv"
    pub_csv.write_text(
        "Bundesland;Standortnummer;Standortname;Träger;Leistungsgruppe;Zugewiesen;Fallzahl;Planfallzahl;Vorhaltevolumen\n"
        "Baden-Württemberg;990801101;Modellklinik Nord;Modelltraeger A;LG001;Ja;3400;;950,5\n"
        "Baden-Württemberg;770000201;Modellklinik See;Modelltraeger B;LG001;Ja;5200;;1420,0\n"
        "Bayern;770000999;Modellklinik Ost;Modelltraeger C;LG001;Ja;6000;;1800,0\n",
        encoding="utf-8",
    )
    frames = inek_pub.read_inek_publication(pub_csv, land_filter="DE-BW", client_site_ids={"990801101"})
    assert len(frames.assignments) == 2
    assert len(frames.site_basis) == 1
    assert frames.land_volumes.loc[0, "vorhaltevolumen_br"] == pytest.approx(2370.5)

    con = warehouse.connect(":memory:")
    try:
        warehouse.load_frame(con, "dim_site", frames.sites)
        counts = warehouse.load_inek_publication(con, frames.assignments, frames.site_basis, frames.land_volumes)
    finally:
        con.close()
    assert counts == {"ref_lg_assignment": 2, "ref_site_lg_basis": 1, "ref_land_lg_volume": 1}


def test_engine_f_validate_against_publication():
    computed = pd.DataFrame([
        {"land": "DE-BW", "service_group_code": "LG001", "site_id": "770000101", "vorhaltevolumen": 102.0},
        {"land": "DE-BW", "service_group_code": "LG001", "site_id": "770000102", "vorhaltevolumen": 196.0},
    ])
    published = pd.DataFrame([
        {"land": "DE-BW", "service_group_code": "LG001", "site_id": "770000101", "published_vorhaltevolumen_br": 100.0},
        {"land": "DE-BW", "service_group_code": "LG001", "site_id": "770000102", "published_vorhaltevolumen_br": 200.0},
    ])
    joined, summ = engine_f.validate_against_publication(computed, published)
    assert summ["rows_compared"] == 2
    assert summ["mae_br"] == pytest.approx(3.0)
    assert summ["max_abs_error_br"] == pytest.approx(4.0)
    assert summ["max_rel_error"] == pytest.approx(0.02)
    assert joined.loc[0, "site_id"] == "770000102"
