"""DuckDB warehouse: schema, loaders, and the queries that feed the engines."""

from __future__ import annotations

import csv
import io
from importlib import resources
from pathlib import Path

import duckdb
import pandas as pd

EDGE_TABLES = {
    "site_lg_year": "fact_site_service_year",
    "site_lg_drg_year": "fact_site_service_drg_year",
    "site_quarter": "fact_site_quarter",
    "site_stay_bucket": "fact_site_stay_bucket",
}

ALLOWED_TABLES = frozenset({
    "dim_site",
    "fact_site_service_year",
    "fact_site_service_drg_year",
    "fact_site_quarter",
    "fact_site_stay_bucket",
    "fact_site_resources",
    "fact_procurement_lines",
    "ref_service_group",
    "ref_drg_weight",
    "ref_drg_cost_norm",
    "ref_lg_assignment",
    "ref_site_lg_basis",
    "ref_land_lg_volume",
    "ref_land_base_rate",
})


def _validate_table(table: str) -> str:
    if table not in ALLOWED_TABLES:
        raise ValueError(f"Unsupported warehouse table {table!r}")
    return table


def _fetch_one(con: duckdb.DuckDBPyConnection, sql: str, params=None):
    """Execute a query on a dedicated cursor and drain all rows (DuckDB 2.0 safe)."""
    cur = con.cursor()
    try:
        rows = cur.execute(sql, params).fetchall() if params is not None else cur.execute(sql).fetchall()
        return rows[0] if rows else None
    finally:
        cur.close()


def _query_df(con: duckdb.DuckDBPyConnection, sql: str, params=None) -> pd.DataFrame:
    cur = con.cursor()
    try:
        return cur.execute(sql, params).df() if params is not None else cur.execute(sql).df()
    finally:
        cur.close()


def connect(path: Path | str = ":memory:") -> duckdb.DuckDBPyConnection:
    con = duckdb.connect(str(path))
    con.execute(resources.files("vektor_alloc").joinpath("sql/schema.sql").read_text(encoding="utf-8"))
    return con


def load_frame(con: duckdb.DuckDBPyConnection, table: str, frame: pd.DataFrame) -> int:
    """Insert or replace rows on an isolated cursor; columns are matched by name."""
    target = _validate_table(table)
    cur = con.cursor()
    try:
        cur.register("_incoming", frame)
        try:
            cur.execute(f"INSERT OR REPLACE INTO {target} BY NAME SELECT * FROM _incoming")
        finally:
            cur.unregister("_incoming")
    finally:
        cur.close()
    return len(frame)


def load_service_groups(con: duckdb.DuckDBPyConnection) -> int:
    text = resources.files("vektor_alloc").joinpath("data/lg_catalog_2026_2027.csv").read_text(encoding="utf-8")
    rows = pd.DataFrame(list(csv.DictReader(io.StringIO(text))))
    rows["is_active"] = rows["is_active"] == "true"
    return load_frame(con, "ref_service_group", rows)


def load_drg_catalog(con: duckdb.DuckDBPyConnection, catalog_csv: Path, version: str) -> int:
    cur = con.cursor()
    try:
        cur.execute(
            """
            INSERT OR REPLACE INTO ref_drg_weight BY NAME
            SELECT ? AS catalog_version, *
            FROM read_csv(?, header=true)
            """,
            [version, Path(catalog_csv).as_posix()],
        )
    finally:
        cur.close()
    return int(_fetch_one(con, "SELECT COUNT(*) FROM ref_drg_weight WHERE catalog_version = ?", [version])[0])


def load_edge_outputs(con: duckdb.DuckDBPyConnection, edge_dir: Path, source: str = "EDGE_S21") -> dict:
    counts = {}
    for name, table in EDGE_TABLES.items():
        target = _validate_table(table)
        path = Path(edge_dir) / f"{name}.parquet"
        if not path.exists():
            continue
        posix = path.as_posix()
        cur = con.cursor()
        try:
            cur.execute(
                f"INSERT OR REPLACE INTO {target} BY NAME SELECT *, ? AS source FROM read_parquet(?)",
                [source, posix],
            )
        finally:
            cur.close()
        counts[target] = int(_fetch_one(con, "SELECT COUNT(*) FROM read_parquet(?)", [posix])[0])
    return counts


def market(con: duckdb.DuckDBPyConnection, land: str, target_year: int, basis_year: int) -> pd.DataFrame:
    """Engine F input: every assignment row for the Land, joined with its basis-year cases."""
    return _query_df(con, """
        WITH basis AS (
            SELECT site_id, service_group_code,
                   CAST(valued_case_count AS DOUBLE) AS cases_prev, sum_vorhalte_br AS vbr_prev
            FROM fact_site_service_year
            WHERE data_year = $basis_year AND care_setting = 'INPATIENT' AND NOT is_suppressed
            UNION ALL
            SELECT site_id, service_group_code, case_count, sum_vorhalte_br
            FROM ref_site_lg_basis
            WHERE data_year = $basis_year AND land = $land
        )
        SELECT a.land, a.service_group_code, a.site_id, s.is_client, a.assigned,
               b.cases_prev, b.vbr_prev, a.plan_cases
        FROM ref_lg_assignment a
        JOIN dim_site s USING (site_id)
        LEFT JOIN basis b USING (site_id, service_group_code)
        WHERE a.land = $land AND a.target_year = $target_year
        ORDER BY a.service_group_code, a.site_id
    """, {"land": land, "target_year": target_year, "basis_year": basis_year})


def client_units(con: duckdb.DuckDBPyConnection, basis_year: int) -> pd.DataFrame:
    """Per client site and LG: valued inpatient cases, case mix, rDRG weight and LOS per case."""
    return _query_df(con, """
        SELECT site_id, service_group_code,
               CAST(valued_case_count AS DOUBLE) AS cases,
               sum_vorhalte_br, sum_rdrg_br,
               sum_rdrg_br / valued_case_count AS rdrg_per_case,
               CAST(sum_los_days AS DOUBLE) / case_count AS los_days
        FROM fact_site_service_year
        WHERE data_year = ? AND care_setting = 'INPATIENT' AND NOT is_suppressed AND valued_case_count > 0
        ORDER BY site_id, service_group_code
    """, [basis_year])


def pots(con: duckdb.DuckDBPyConnection, land: str, target_year: int) -> pd.DataFrame:
    return _query_df(con, """
        SELECT land, service_group_code, vorhaltevolumen_br AS pot_vbr
        FROM ref_land_lg_volume WHERE land = $land AND target_year = $target_year
    """, {"land": land, "target_year": target_year})


def base_rate(con: duckdb.DuckDBPyConnection, land: str, year: int) -> float:
    row = _fetch_one(con, "SELECT lbfw_eur FROM ref_land_base_rate WHERE land = ? AND year = ?", [land, year])
    if row is None:
        raise LookupError(f"no Landesbasisfallwert for {land} {year}")
    return float(row[0])


def procurement(con: duckdb.DuckDBPyConnection) -> pd.DataFrame:
    return _query_df(con, "SELECT * FROM fact_procurement_lines")


def load_drg_cost_norm(con: duckdb.DuckDBPyConnection, frame: pd.DataFrame, matrix_version: str) -> int:
    """Load an InEK aG-DRG-Report-Browser norm cost matrix into ref_drg_cost_norm."""
    tagged = frame.assign(matrix_version=matrix_version)
    return load_frame(con, "ref_drg_cost_norm", tagged)


def drg_cost_norm(con: duckdb.DuckDBPyConnection, matrix_version: str) -> pd.DataFrame:
    return _query_df(
        con,
        "SELECT * EXCLUDE (matrix_version) FROM ref_drg_cost_norm WHERE matrix_version = ? ORDER BY drg_code",
        [matrix_version],
    )


def service_lg_year(con: duckdb.DuckDBPyConnection, basis_year: int) -> pd.DataFrame:
    return _query_df(
        con,
        "SELECT * FROM fact_site_service_year WHERE data_year = ? ORDER BY site_id, service_group_code",
        [basis_year],
    )


def service_drg_year(con: duckdb.DuckDBPyConnection, basis_year: int) -> pd.DataFrame:
    return _query_df(
        con,
        "SELECT * FROM fact_site_service_drg_year WHERE data_year = ? ORDER BY site_id, service_group_code, drg_code",
        [basis_year],
    )


def site_resources(con: duckdb.DuckDBPyConnection, basis_year: int) -> pd.DataFrame:
    return _query_df(
        con,
        "SELECT * FROM fact_site_resources WHERE data_year = ? ORDER BY site_id, service_group_code",
        [basis_year],
    )


def stay_buckets(con: duckdb.DuckDBPyConnection, basis_year: int) -> pd.DataFrame:
    return _query_df(
        con,
        """
        SELECT * FROM fact_site_stay_bucket
        WHERE data_year = ? AND NOT is_suppressed
        ORDER BY site_id, service_group_code, care_setting, stay_bucket
        """,
        [basis_year],
    )


def load_lg_structure(
    con: duckdb.DuckDBPyConnection,
    edge_dir: Path,
    land: str,
    target_year: int,
    source: str = "EDGE_LG_STRUCTURE",
) -> int:
    """Load optional site_lg_structure.parquet from edge collector into ref_lg_assignment."""
    path = Path(edge_dir) / "site_lg_structure.parquet"
    if not path.exists():
        return 0
    posix = path.as_posix()
    cur = con.cursor()
    try:
        cur.execute(
            """
            INSERT OR REPLACE INTO ref_lg_assignment BY NAME
            SELECT ? AS land, ? AS target_year,
                   site_id, service_group_code, assigned, plan_cases, ? AS source
            FROM read_parquet(?)
            """,
            [land, int(target_year), source, posix],
        )
    finally:
        cur.close()
    return int(_fetch_one(con, "SELECT COUNT(*) FROM read_parquet(?)", [posix])[0])


def load_inek_publication(
    con: duckdb.DuckDBPyConnection,
    assignments: pd.DataFrame,
    site_basis: pd.DataFrame,
    land_volumes: pd.DataFrame,
) -> dict[str, int]:
    """Load post-Feb-28 InEK per-Träger publication frames into the German cartridge tables."""
    return {
        "ref_lg_assignment": load_frame(con, "ref_lg_assignment", assignments) if len(assignments) else 0,
        "ref_site_lg_basis": load_frame(con, "ref_site_lg_basis", site_basis) if len(site_basis) else 0,
        "ref_land_lg_volume": load_frame(con, "ref_land_lg_volume", land_volumes) if len(land_volumes) else 0,
    }
