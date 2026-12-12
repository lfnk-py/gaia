"""Unit tests for vektor_alloc.warehouse: schema, loaders, allow-list, DuckDB 2.0 cursor safety, queries."""

from __future__ import annotations

from datetime import date

import pandas as pd
import pytest

from vektor_alloc import cost_matrix, synth, warehouse


def test_warehouse_loaders_queries_and_duckdb2_cursor_safety(tmp_path, edge_run, fixture_catalog_csv):
    con = warehouse.connect(":memory:")
    try:
        # 1. Invalid table name is refused
        with pytest.raises(ValueError, match="Unsupported warehouse table"):
            warehouse.load_frame(con, "drop_me; --", pd.DataFrame({"a": [1]}))

        # 2. Service groups + DRG catalog + Edge outputs
        assert warehouse.load_service_groups(con) == 65
        assert warehouse.load_drg_catalog(con, fixture_catalog_csv, "FIXTURE") == len(synth.FIXTURE_CATALOG)
        counts = warehouse.load_edge_outputs(con, edge_run["out"])
        assert counts["fact_site_service_year"] > 0
        assert counts["fact_site_stay_bucket"] > 0

        # 3. Sequential query + load_frame must not raise DuckDB 2.0 ResourceInUseException
        units = warehouse.client_units(con, 2025)
        assert len(units) > 0
        sites = pd.DataFrame([
            {"site_id": s, "site_name": f"Site {s}", "group_id": "G1", "is_client": True,
             "region_code": "DE-BW", "data_source": "EDGE_S21", "valid_from": date(2027, 1, 1)}
            for s in units["site_id"].unique()
        ])
        assert warehouse.load_frame(con, "dim_site", sites) == len(sites)

        # 4. Base rate lookup + missing LookupError
        warehouse.load_frame(con, "ref_land_base_rate", pd.DataFrame([
            {"land": "DE-BW", "year": 2027, "lbfw_eur": 4575.05, "source": "TEST"}
        ]))
        assert warehouse.base_rate(con, "DE-BW", 2027) == pytest.approx(4575.05)
        with pytest.raises(LookupError):
            warehouse.base_rate(con, "DE-XX", 2027)

        # 5. Assignments, pots, market join, stay_buckets, service_lg/drg_year, site_resources, procurement
        assign = units[["site_id", "service_group_code"]].assign(
            land="DE-BW", target_year=2027, assigned=True, plan_cases=None, source="TEST"
        )
        warehouse.load_frame(con, "ref_lg_assignment", assign)
        pots_df = pd.DataFrame([
            {"land": "DE-BW", "target_year": 2027, "service_group_code": lg,
             "vorhaltevolumen_br": 100.0, "basis_data_year": 2024, "source": "TEST"}
            for lg in units["service_group_code"].unique()
        ])
        warehouse.load_frame(con, "ref_land_lg_volume", pots_df)
        mkt = warehouse.market(con, "DE-BW", 2027, 2025)
        assert len(mkt) == len(assign)
        assert len(warehouse.pots(con, "DE-BW", 2027)) == len(pots_df)
        assert len(warehouse.stay_buckets(con, 2025)) > 0
        assert len(warehouse.service_lg_year(con, 2025)) > 0
        assert len(warehouse.service_drg_year(con, 2025)) > 0
        assert warehouse.site_resources(con, 2025).empty
        assert warehouse.procurement(con).empty

        # 6. DRG norm cost matrix roundtrip
        csv_path = tmp_path / "matrix.csv"
        csv_path.write_text("DRG;KAG 1;KAG 3;KAG 4a;KAG 5;KAG 6a;KAG 7;KAG 8;KSt 4 OP-Bereich\nF62C;500;200;100;0;150;300;400;0\n", encoding="utf-8")
        matrix = cost_matrix.read_cost_matrix(csv_path, inflation_factor=1.0, cost_year=2024)
        assert warehouse.load_drg_cost_norm(con, matrix, "RB-2026") == 1
        loaded = warehouse.drg_cost_norm(con, "RB-2026")
        assert loaded.loc[0, "drg_code"] == "F62C" and loaded.loc[0, "var_material_eur"] == pytest.approx(250.0)
    finally:
        con.close()
