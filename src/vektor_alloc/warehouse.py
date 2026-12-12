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


def _q(text) -> str:
    return "'" + str(text).replace("'", "''") + "'"


def connect(path: Path | str = ":memory:") -> duckdb.DuckDBPyConnection:
    con = duckdb.connect(str(path))
    con.execute(resources.files("vektor_alloc").joinpath("sql/schema.sql").read_text(encoding="utf-8"))
    return con


def load_frame(con, table: str, frame: pd.DataFrame) -> int:
    """Insert or replace rows; columns are matched by name.

    Runs on its own cursor: DuckDB 2.0 refuses register() while the connection holds an unread
    result (fetchone() leaves one open), so a caller's pending query cannot block the load.
    """
    cursor = con.cursor()
    try:
        cursor.register("_incoming", frame)
        cursor.execute(f"INSERT OR REPLACE INTO {table} BY NAME SELECT * FROM _incoming").fetchall()
    finally:
        cursor.close()
    return len(frame)


def load_service_groups(con) -> int:
    text = resources.files("vektor_alloc").joinpath("data/lg_catalog_2026_2027.csv").read_text(encoding="utf-8")
    rows = pd.DataFrame(list(csv.DictReader(io.StringIO(text))))
    rows["is_active"] = rows["is_active"] == "true"
    return load_frame(con, "ref_service_group", rows)


def load_drg_catalog(con, catalog_csv: Path, version: str) -> int:
    con.execute(f"""
        INSERT OR REPLACE INTO ref_drg_weight BY NAME
        SELECT {_q(version)} AS catalog_version, *
        FROM read_csv({_q(Path(catalog_csv).as_posix())}, header=true)
    """)
    return con.execute("SELECT COUNT(*) FROM ref_drg_weight WHERE catalog_version = ?", [version]).fetchone()[0]


def load_edge_outputs(con, edge_dir: Path, source: str = "EDGE_S21") -> dict:
    counts = {}
    for name, table in EDGE_TABLES.items():
        path = Path(edge_dir) / f"{name}.parquet"
        if not path.exists():
            continue
        con.execute(f"""
            INSERT OR REPLACE INTO {table} BY NAME
            SELECT *, {_q(source)} AS source FROM read_parquet({_q(path.as_posix())})
        """)
        counts[table] = con.execute(f"SELECT COUNT(*) FROM read_parquet({_q(path.as_posix())})").fetchone()[0]
    return counts


def market(con, land: str, target_year: int, basis_year: int) -> pd.DataFrame:
    """Engine F input: every assignment row for the Land, joined with its basis-year cases.

    Client sites take Fallzahl (valued inpatient cases) and Vorhalte case mix from the edge cube;
    other sites from ref_site_lg_basis. Suppressed client cells count as having no basis.
    """
    return con.execute("""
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
    """, {"land": land, "target_year": target_year, "basis_year": basis_year}).df()


def client_units(con, basis_year: int) -> pd.DataFrame:
    """Per client site and LG: valued inpatient cases, case mix, rDRG weight and LOS per case."""
    return con.execute("""
        SELECT site_id, service_group_code,
               CAST(valued_case_count AS DOUBLE) AS cases,
               sum_vorhalte_br, sum_rdrg_br,
               sum_rdrg_br / valued_case_count AS rdrg_per_case,
               CAST(sum_los_days AS DOUBLE) / case_count AS los_days
        FROM fact_site_service_year
        WHERE data_year = ? AND care_setting = 'INPATIENT' AND NOT is_suppressed AND valued_case_count > 0
        ORDER BY site_id, service_group_code
    """, [basis_year]).df()


def pots(con, land: str, target_year: int) -> pd.DataFrame:
    return con.execute("""
        SELECT land, service_group_code, vorhaltevolumen_br AS pot_vbr
        FROM ref_land_lg_volume WHERE land = $land AND target_year = $target_year
    """, {"land": land, "target_year": target_year}).df()


def base_rate(con, land: str, year: int) -> float:
    row = con.execute("SELECT lbfw_eur FROM ref_land_base_rate WHERE land = ? AND year = ?", [land, year]).fetchone()
    if row is None:
        raise LookupError(f"no Landesbasisfallwert for {land} {year}")
    return float(row[0])


def procurement(con) -> pd.DataFrame:
    return con.execute("SELECT * FROM fact_procurement_lines").df()


def load_drg_cost_norm(con, frame: pd.DataFrame, matrix_version: str) -> int:
    """Load an InEK aG-DRG-Report-Browser norm cost matrix into ref_drg_cost_norm."""
    tagged = frame.assign(matrix_version=matrix_version)
    return load_frame(con, "ref_drg_cost_norm", tagged)


def drg_cost_norm(con, matrix_version: str) -> pd.DataFrame:
    return con.execute(
        "SELECT * EXCLUDE (matrix_version) FROM ref_drg_cost_norm WHERE matrix_version = ? ORDER BY drg_code",
        [matrix_version],
    ).df()


def service_lg_year(con, basis_year: int) -> pd.DataFrame:
    return con.execute(
        "SELECT * FROM fact_site_service_year WHERE data_year = ? ORDER BY site_id, service_group_code",
        [basis_year],
    ).df()


def service_drg_year(con, basis_year: int) -> pd.DataFrame:
    return con.execute(
        "SELECT * FROM fact_site_service_drg_year WHERE data_year = ? ORDER BY site_id, service_group_code, drg_code",
        [basis_year],
    ).df()


def site_resources(con, basis_year: int) -> pd.DataFrame:
    return con.execute(
        "SELECT * FROM fact_site_resources WHERE data_year = ? ORDER BY site_id, service_group_code",
        [basis_year],
    ).df()


def stay_buckets(con, basis_year: int) -> pd.DataFrame:
    return con.execute(
        """
        SELECT * FROM fact_site_stay_bucket
        WHERE data_year = ? AND NOT is_suppressed
        ORDER BY site_id, service_group_code, care_setting, stay_bucket
        """,
        [basis_year],
    ).df()


def load_lg_structure(con, edge_dir: Path, land: str, target_year: int, source: str = "EDGE_LG_STRUCTURE") -> int:
    """Load optional site_lg_structure.parquet from edge collector into ref_lg_assignment."""
    path = Path(edge_dir) / "site_lg_structure.parquet"
    if not path.exists():
        return 0
    con.execute(f"""
        INSERT OR REPLACE INTO ref_lg_assignment BY NAME
        SELECT {_q(land)} AS land, {int(target_year)} AS target_year,
               site_id, service_group_code, assigned, plan_cases, {_q(source)} AS source
        FROM read_parquet({_q(path.as_posix())})
    """)
    return con.execute(f"SELECT COUNT(*) FROM read_parquet({_q(path.as_posix())})").fetchone()[0]


def load_inek_publication(
    con,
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
