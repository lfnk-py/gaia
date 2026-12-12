"""Vektor-Alloc zero-PHI edge collector (v0.2).

Runs inside the hospital network. Reads the § 21 KHEntgG case file (Datei Fall, specification
of 27.11.2026), an optional case-level grouping export (KH-internes-Kennzeichen -> aG-DRG 2027,
taken from the hospital's own grouper), optional cleaned InEK 2027 HA and BA catalogs, and an
optional non-patient Krankenhausstruktur_Leistungsgruppen.csv file. Writes aggregated,
k-anonymised tables, an audit manifest, and an optional DPO legal-review memo. Case-level rows
exist only in this process's in-memory database and are gone when it exits.

Checks enforced before anything is written (otherwise the run stops with PrivacyCheckError):
  * outputs contain only allow-listed columns and no value equal to any case key
  * at most MAX_SITES distinct sites, all 9-digit Standortnummern
  * every published cell covers at least k cases (including stay_bucket sub-cubes)
  * secondary suppression: inside every group whose total can be derived, the suppressed cells
    add up to 0 or to at least k cases, so no small cell can be recovered by subtraction
  * stay_bucket inherits parent LG suppression so no small LG can be reconstructed via stay buckets
  * the DRG detail reconciles exactly to the published Leistungsgruppe totals

Only the columns named in the mapping file are read. The manifest lists every other column of
the input file as present but not read.

Usage:
  vektor-edge --fall Fall.csv --grouping grouping.csv --catalog aG-DRG_2027_HA.csv --out vektor_out --audit-csv
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from importlib import resources
from pathlib import Path

import duckdb

TOOL_VERSION = "0.2.4"
SCHEMA_VERSION = "vektor-alloc-edge-v0.2"
DEFAULT_K = 5
MAX_SITES = 200
SITE_PATTERN = "^[0-9]{9}$"
DRG_PATTERN = "^[A-Z0-9][0-9]{2}[A-Z]$"

OUTPUT_COLUMNS = {
    "site_lg_year": [
        "site_id", "data_year", "service_group_code", "care_setting", "case_count",
        "valued_case_count", "sum_vorhalte_br", "sum_rdrg_br", "sum_los_days", "sum_icu_days",
        "sum_ventilation_hours", "is_suppressed",
    ],
    "site_lg_drg_year": [
        "site_id", "data_year", "service_group_code", "care_setting", "drg_code", "case_count",
        "valued_case_count", "sum_vorhalte_br", "sum_rdrg_br", "sum_los_days",
    ],
    "site_quarter": [
        "site_id", "data_year", "period_quarter", "care_setting", "case_count",
        "sum_vorhalte_br", "sum_rdrg_br", "is_suppressed",
    ],
    "site_stay_bucket": [
        "site_id", "data_year", "service_group_code", "care_setting", "stay_bucket",
        "case_count", "sum_vorhalte_br", "sum_rdrg_br", "is_suppressed",
    ],
}

OPTIONAL_OUTPUT_COLUMNS = {
    "site_lg_structure": [
        "site_id", "reporting_period", "service_group_code", "lg_reference", "assigned", "plan_cases",
    ],
}

# Grains compared in the local audit, to show why the published grain is annual.
DIAGNOSTIC_GRAINS = {
    "month x LG x DRG": "site_id, DATE_TRUNC('month', dis_date), service_group_code, drg_code, care_setting",
    "year x LG x DRG": "site_id, YEAR(dis_date), service_group_code, drg_code, care_setting",
    "year x LG": "site_id, YEAR(dis_date), service_group_code, care_setting",
}


class PrivacyCheckError(RuntimeError):
    """An output would break a zero-PHI guarantee. Nothing has been written."""


def _q(text) -> str:
    """SQL string literal."""
    return "'" + str(text).replace("'", "''") + "'"


def _ident(name: str) -> str:
    """SQL identifier."""
    return '"' + name.replace('"', '""') + '"'


def load_mapping(path: Path | None = None) -> dict:
    if path is None:
        text = resources.files(__package__).joinpath("s21_fall_2026_2027.json").read_text(encoding="utf-8")
    else:
        text = Path(path).read_text(encoding="utf-8")
    return json.loads(text)


def service_group_codes() -> list[str]:
    """LG001..LG065 as listed in the § 21 specification (inactive codes included)."""
    text = resources.files("vektor_alloc").joinpath("data/lg_catalog_2026_2027.csv").read_text(encoding="utf-8")
    return [row["service_group_code"] for row in csv.DictReader(io.StringIO(text))]


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 16), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _csv_source(path: Path, options: dict) -> str:
    return (
        f"read_csv({_q(Path(path).as_posix())}, delim={_q(options['delimiter'])}, header=true, "
        f"all_varchar=true, encoding={_q(options['encoding'])})"
    )


def _columns(con, relation: str) -> list[str]:
    return [d[0] for d in con.execute(f"SELECT * FROM {relation} LIMIT 0").description]


def _suppression(table: str, group_cols: list[str], order_cols: list[str], k: int) -> str:
    """Primary suppression (n < k) plus secondary suppression of the next-smallest cell.

    Cells are ranked by size inside each group. Primary cells are always the smallest, so if
    their sum is between 1 and k-1 the next cell up (which has n >= k) is suppressed as well.
    """
    group = ", ".join(group_cols)
    order = ", ".join(order_cols)
    return f"""
        SELECT *, (n < {k}) OR (p_sum > 0 AND p_sum < {k} AND rn = p_cnt + 1) AS suppressed
        FROM (
            SELECT *,
                ROW_NUMBER() OVER (PARTITION BY {group} ORDER BY n, {order}) AS rn,
                SUM(CASE WHEN n < {k} THEN 1 ELSE 0 END) OVER (PARTITION BY {group}) AS p_cnt,
                SUM(CASE WHEN n < {k} THEN n ELSE 0 END) OVER (PARTITION BY {group}) AS p_sum
            FROM {table}
        )"""


def _catalog_select(catalog_csv: Path) -> str:
    """The cleaned InEK catalog as the typed table the weight SQL expects (alias k)."""
    return f"""
        SELECT drg_code,
            CAST(vorhalte_br AS DOUBLE) AS vbr,
            CAST(rdrg_br AS DOUBLE) AS rdrg,
            TRY_CAST(mvwd AS DOUBLE) AS mvwd,
            TRY_CAST(ugvd_first_day AS INTEGER) AS ugvd_first,
            COALESCE(TRY_CAST(ugvd_vorhalte_br_day AS DOUBLE), 0) AS ugvd_vbr,
            COALESCE(TRY_CAST(ugvd_rdrg_br_day AS DOUBLE), 0) AS ugvd_rdrg,
            TRY_CAST(ogvd_first_day AS INTEGER) AS ogvd_first,
            COALESCE(TRY_CAST(ogvd_vorhalte_br_day AS DOUBLE), 0) AS ogvd_vbr,
            COALESCE(TRY_CAST(ogvd_rdrg_br_day AS DOUBLE), 0) AS ogvd_rdrg,
            TRY_CAST(transfer_vorhalte_br_day AS DOUBLE) AS tr_vbr,
            TRY_CAST(transfer_rdrg_br_day AS DOUBLE) AS tr_rdrg,
            COALESCE(LOWER(is_transfer_drg) = 'true', FALSE) AS is_transfer_drg
        FROM read_csv({_q(Path(catalog_csv).as_posix())}, delim=',', header=true, all_varchar=true)
        WHERE vorhalte_br IS NOT NULL AND vorhalte_br <> ''"""


def _effective_weight_sql(part: str, alias: str = "k") -> str:
    """Effective weight per case (FPV 2027 day counting); mirrors vektor_alloc.catalog.effective_weights.

    Transferred cases get the transfer deduction (§ 3) instead of the short-stay deduction, except for
    Verlegungs-Fallpauschalen, which get the short-stay deduction (§ 1 Abs. 1 Satz 3, Abs. 3 Satz 2).
    """
    return f"""CASE WHEN {alias}.drg_code IS NULL OR c.care_setting <> 'INPATIENT' THEN NULL ELSE
            {alias}.{part}
            + CASE WHEN {alias}.ogvd_first IS NOT NULL AND c.los >= {alias}.ogvd_first
                   THEN (c.los - {alias}.ogvd_first + 1) * {alias}.ogvd_{part} ELSE 0 END
            - CASE WHEN c.is_transfer AND NOT {alias}.is_transfer_drg THEN
                     CASE WHEN {alias}.tr_{part} IS NOT NULL AND {alias}.mvwd IS NOT NULL AND c.los < FLOOR({alias}.mvwd + 0.5)
                          THEN (FLOOR({alias}.mvwd + 0.5) - c.los) * {alias}.tr_{part} ELSE 0 END
                   ELSE CASE WHEN {alias}.ugvd_first IS NOT NULL AND c.los <= {alias}.ugvd_first
                             THEN ({alias}.ugvd_first - c.los + 1) * {alias}.ugvd_{part} ELSE 0 END
              END
        END"""


def _stage_cases(
    con,
    mapping: dict,
    fall_csv: Path,
    grouping_csv: Path | None,
    catalog_csv: Path | None,
    beleg_catalog_csv: Path | None = None,
) -> dict:
    options = mapping["csv"]
    fall_src = _csv_source(fall_csv, options)
    header = _columns(con, fall_src)
    present = set(header)
    columns = mapping["fall_columns"]
    missing = [columns[f] for f in mapping["required_fall_fields"] if columns[f] not in present]
    if missing:
        raise ValueError(
            f"{fall_csv.name} lacks required columns {missing}. Check that the file follows the "
            f"specification named in the mapping: {mapping['spec']}"
        )

    def fcol(field: str) -> str:
        name = columns.get(field)
        return f"TRIM(f.{_ident(name)})" if name in present else "NULL"

    con.execute(f"""
        CREATE TEMP TABLE cases AS
        SELECT
            COALESCE({fcol('ik')}, '') AS ik,
            {fcol('site_id')} AS site_id,
            UPPER({fcol('billing_area')}) AS billing_area,
            {fcol('case_key')} AS case_key,
            CAST(TRY_STRPTIME(SUBSTR({fcol('admission_ts')}, 1, 8), '%Y%m%d') AS DATE) AS adm_date,
            CAST(TRY_STRPTIME(SUBSTR({fcol('discharge_ts')}, 1, 8), '%Y%m%d') AS DATE) AS dis_date,
            UPPER(COALESCE({fcol('admission_reason')}, '')) AS adm_reason,
            COALESCE({fcol('discharge_reason')}, '') AS dis_reason,
            COALESCE(TRY_CAST({fcol('ventilation_hours')} AS BIGINT), 0) AS vent_hours,
            COALESCE(TRY_CAST(REPLACE({fcol('icu_days')}, ',', '.') AS DOUBLE), 0.0) AS icu_days,
            UPPER(COALESCE({fcol('service_group')}, '')) AS lg_raw
        FROM {fall_src} f
    """)

    care_case = "CASE billing_area " + " ".join(
        f"WHEN {_q(area)} THEN {_q(setting)}" for area, setting in mapping["care_setting_by_billing_area"].items()
    ) + " END"
    transfer_in = ", ".join(_q(v) for v in mapping["transfer_in_admission_reasons"]) or "''"
    transfer_out = " OR ".join(
        f"starts_with(dis_reason, {_q(p)})" for p in mapping["transfer_out_discharge_reason_prefixes"]
    ) or "FALSE"
    lg_codes = ", ".join(_q(c) for c in service_group_codes() + ["LG999"])
    con.execute(f"""
        CREATE TEMP TABLE cases_typed AS
        SELECT *,
            {care_case} AS care_setting,
            DATE_DIFF('day', adm_date, dis_date) AS nights,
            CASE WHEN DATE_DIFF('day', adm_date, dis_date) <= 0 THEN '0_nights'
                 WHEN DATE_DIFF('day', adm_date, dis_date) <= 2 THEN '1_2_nights'
                 ELSE '3plus_nights' END AS stay_bucket,
            GREATEST(DATE_DIFF('day', adm_date, dis_date), 1) AS los,
            (adm_reason IN ({transfer_in}) OR {transfer_out}) AS is_transfer,
            CASE WHEN lg_raw IN ({lg_codes}) THEN lg_raw
                 WHEN lg_raw = '' THEN '*MISSING*'
                 ELSE '*INVALID*' END AS service_group_code,
            (site_id IS NOT NULL AND regexp_full_match(site_id, '{SITE_PATTERN}')
             AND case_key IS NOT NULL AND case_key <> ''
             AND adm_date IS NOT NULL AND dis_date IS NOT NULL AND dis_date >= adm_date) AS is_valid
        FROM cases
    """)

    grouping_info = None
    if grouping_csv is not None:
        g_src = _csv_source(grouping_csv, options)
        g_header = _columns(con, g_src)
        g_cols = mapping["grouping_columns"]
        for field in ("case_key", "drg_code"):
            if g_cols[field] not in g_header:
                raise ValueError(f"{grouping_csv.name} lacks column {g_cols[field]!r}")
        g_ik = f"TRIM(g.{_ident(g_cols['ik'])})" if g_cols.get("ik") in g_header else "''"
        dept_col = g_cols.get("department_type", "Abteilungsart")
        g_dept = (
            f"UPPER(TRIM(g.{_ident(dept_col)}))" if dept_col in g_header else "'HA'"
        )
        con.execute(f"""
            CREATE TEMP TABLE grouping_raw AS
            SELECT COALESCE({g_ik}, '') AS ik,
                   TRIM(g.{_ident(g_cols['case_key'])}) AS case_key,
                   UPPER(TRIM(g.{_ident(g_cols['drg_code'])})) AS drg_raw,
                   CASE WHEN {g_dept} IN ('BA', 'BELEG', 'BELEGABTEILUNG') THEN 'BA' ELSE 'HA' END AS dept_type
            FROM {g_src} g
        """)
        con.execute("""
            CREATE TEMP TABLE grouping AS
            SELECT ik, case_key, drg_raw, dept_type FROM grouping_raw
            QUALIFY ROW_NUMBER() OVER (PARTITION BY ik, case_key ORDER BY drg_raw) = 1
        """)
        use_ik = columns.get("ik") in present and g_cols.get("ik") in g_header
        join = "g.case_key = c.case_key" + (" AND g.ik = c.ik" if use_ik else "")
        drg_expr = (
            "CASE WHEN g.drg_raw IS NULL OR g.drg_raw = '' THEN '*UNGROUPED*' "
            f"WHEN regexp_full_match(g.drg_raw, '{DRG_PATTERN}') THEN g.drg_raw ELSE '*INVALID*' END"
        )
        dept_expr = "COALESCE(g.dept_type, 'HA')"
        source = f"cases_typed c LEFT JOIN grouping g ON {join}"
        raw_rows, dedup_rows = con.execute(
            "SELECT (SELECT COUNT(*) FROM grouping_raw), (SELECT COUNT(*) FROM grouping)"
        ).fetchone()
        read_g_cols = [g_cols[f] for f in ("ik", "case_key", "drg_code") if g_cols.get(f) in g_header]
        if dept_col in g_header:
            read_g_cols.append(dept_col)
        grouping_info = {
            "rows_read": raw_rows,
            "duplicate_keys_dropped": raw_rows - dedup_rows,
            "columns_read": read_g_cols,
            "joined_on": "IK + KH-internes-Kennzeichen" if use_ik else "KH-internes-Kennzeichen",
        }
    else:
        drg_expr = "'*UNGROUPED*'"
        dept_expr = "'HA'"
        source = "cases_typed c"

    con.execute(f"""
        CREATE TEMP TABLE case_drg AS
        SELECT c.*, {drg_expr} AS drg_code, {dept_expr} AS dept_type
        FROM {source}
        WHERE c.is_valid AND c.care_setting IS NOT NULL
    """)

    catalog_info = None
    if catalog_csv is not None:
        con.execute(f"CREATE TEMP TABLE catalog_ha AS {_catalog_select(catalog_csv)}")
        if beleg_catalog_csv is not None:
            con.execute(f"CREATE TEMP TABLE catalog_ba AS {_catalog_select(beleg_catalog_csv)}")
            con.execute(f"""
                CREATE TEMP TABLE case_weights AS
                SELECT c.site_id, c.dis_date, c.care_setting, c.service_group_code, c.drg_code,
                       c.stay_bucket, c.los, c.icu_days, c.vent_hours, c.dept_type,
                       ((CASE WHEN c.dept_type = 'BA' AND kb.drg_code IS NOT NULL THEN TRUE
                              ELSE k.drg_code IS NOT NULL END) AND c.care_setting = 'INPATIENT') AS is_valued,
                       CASE WHEN c.dept_type = 'BA' AND kb.drg_code IS NOT NULL
                            THEN {_effective_weight_sql('vbr', 'kb')}
                            ELSE {_effective_weight_sql('vbr', 'k')} END AS vbr_eff,
                       CASE WHEN c.dept_type = 'BA' AND kb.drg_code IS NOT NULL
                            THEN {_effective_weight_sql('rdrg', 'kb')}
                            ELSE {_effective_weight_sql('rdrg', 'k')} END AS rdrg_eff
                FROM case_drg c
                LEFT JOIN catalog_ha k ON k.drg_code = c.drg_code
                LEFT JOIN catalog_ba kb ON kb.drg_code = c.drg_code
            """)
            catalog_info = {
                "file": catalog_csv.name,
                "sha256": sha256_file(catalog_csv),
                "drg_count": con.execute("SELECT COUNT(*) FROM catalog_ha").fetchone()[0],
                "beleg_file": beleg_catalog_csv.name,
                "beleg_sha256": sha256_file(beleg_catalog_csv),
                "beleg_drg_count": con.execute("SELECT COUNT(*) FROM catalog_ba").fetchone()[0],
            }
        else:
            con.execute(f"""
                CREATE TEMP TABLE case_weights AS
                SELECT c.site_id, c.dis_date, c.care_setting, c.service_group_code, c.drg_code,
                       c.stay_bucket, c.los, c.icu_days, c.vent_hours, c.dept_type,
                       (k.drg_code IS NOT NULL AND c.care_setting = 'INPATIENT') AS is_valued,
                       {_effective_weight_sql('vbr', 'k')} AS vbr_eff,
                       {_effective_weight_sql('rdrg', 'k')} AS rdrg_eff
                FROM case_drg c LEFT JOIN catalog_ha k ON k.drg_code = c.drg_code
            """)
            catalog_info = {
                "file": catalog_csv.name,
                "sha256": sha256_file(catalog_csv),
                "drg_count": con.execute("SELECT COUNT(*) FROM catalog_ha").fetchone()[0],
            }
    else:
        con.execute("""
            CREATE TEMP TABLE case_weights AS
            SELECT site_id, dis_date, care_setting, service_group_code, drg_code, stay_bucket, los,
                   icu_days, vent_hours, dept_type,
                   CAST(NULL AS BOOLEAN) AS is_valued,
                   CAST(NULL AS DOUBLE) AS vbr_eff, CAST(NULL AS DOUBLE) AS rdrg_eff
            FROM case_drg
        """)

    read_cols = sorted(columns[f] for f in columns if columns[f] in present)
    rows_read, invalid, out_of_scope, aggregated = con.execute("""
        SELECT COUNT(*),
               COUNT(*) FILTER (WHERE NOT is_valid),
               COUNT(*) FILTER (WHERE is_valid AND care_setting IS NULL),
               COUNT(*) FILTER (WHERE is_valid AND care_setting IS NOT NULL)
        FROM cases_typed
    """).fetchone()
    ungrouped, invalid_drg, valued, ba_cases = con.execute("""
        SELECT COUNT(*) FILTER (WHERE drg_code = '*UNGROUPED*'),
               COUNT(*) FILTER (WHERE drg_code = '*INVALID*'),
               COUNT(*) FILTER (WHERE is_valued),
               COUNT(*) FILTER (WHERE dept_type = 'BA')
        FROM case_weights
    """).fetchone()
    lg_missing, lg_invalid, lg_999 = con.execute("""
        SELECT COUNT(*) FILTER (WHERE service_group_code = '*MISSING*'),
               COUNT(*) FILTER (WHERE service_group_code = '*INVALID*'),
               COUNT(*) FILTER (WHERE service_group_code = 'LG999')
        FROM case_weights
    """).fetchone()
    first, last = con.execute("SELECT MIN(dis_date), MAX(dis_date) FROM case_weights").fetchone()
    by_setting = dict(con.execute("SELECT care_setting, COUNT(*) FROM case_weights GROUP BY 1 ORDER BY 1").fetchall())

    return {
        "fall": {
            "file": fall_csv.name,
            "columns_read": read_cols,
            "columns_present_not_read": [c for c in header if c not in set(read_cols)],
        },
        "grouping": grouping_info,
        "catalog": catalog_info,
        "row_accounting": {
            "rows_read": rows_read,
            "rows_invalid": invalid,
            "rows_out_of_scope_billing_area": out_of_scope,
            "rows_aggregated": aggregated,
            "rows_by_care_setting": by_setting,
            "discharge_month_first": first.strftime("%Y-%m") if first else None,
            "discharge_month_last": last.strftime("%Y-%m") if last else None,
        },
        "coverage": {
            "drg_ungrouped": ungrouped,
            "drg_invalid": invalid_drg,
            "inpatient_valued_by_catalog": valued if catalog_csv is not None else None,
            "belegabteilung_cases": ba_cases,
            "lg_missing": lg_missing,
            "lg_invalid": lg_invalid,
            "lg_999_incomplete_coding": lg_999,
        },
    }


def _stage_lg_structure(con, lg_structure_csv: Path, options: dict) -> dict:
    """Validate and stage non-patient § 21 Krankenhausstruktur_Leistungsgruppen.csv."""
    src = _csv_source(lg_structure_csv, options)
    header = _columns(con, src)
    present = set(header)
    for req in ("Standortnummer", "Leistungsgruppe"):
        if req not in present:
            raise ValueError(f"{lg_structure_csv.name} lacks required column {req!r}")
    period_col = _ident("Erfassungszeitraum") if "Erfassungszeitraum" in present else "''"
    ref_col = _ident("LG-Bezug") if "LG-Bezug" in present else "'1'"
    assigned_col = (
        f"LOWER(TRIM({_ident('Zugewiesen')})) IN ('1', 'true', 'ja', 'j', 'y')"
        if "Zugewiesen" in present else "TRUE"
    )
    plan_col = (
        f"TRY_CAST(REPLACE(TRIM({_ident('Planfallzahl')}), ',', '.') AS DOUBLE)"
        if "Planfallzahl" in present else "CAST(NULL AS DOUBLE)"
    )
    lg_codes = ", ".join(_q(c) for c in service_group_codes())
    con.execute(f"""
        CREATE TEMP TABLE out_site_lg_structure AS
        SELECT DISTINCT
            TRIM({_ident('Standortnummer')}) AS site_id,
            TRIM(COALESCE({period_col}, '')) AS reporting_period,
            UPPER(TRIM({_ident('Leistungsgruppe')})) AS service_group_code,
            TRIM(COALESCE({ref_col}, '1')) AS lg_reference,
            {assigned_col} AS assigned,
            {plan_col} AS plan_cases
        FROM {src}
        WHERE regexp_full_match(TRIM({_ident('Standortnummer')}), '{SITE_PATTERN}')
          AND UPPER(TRIM({_ident('Leistungsgruppe')})) IN ({lg_codes})
        ORDER BY site_id, reporting_period, service_group_code
    """)
    rows_total = con.execute(f"SELECT COUNT(*) FROM {src}").fetchone()[0]
    rows_valid = con.execute("SELECT COUNT(*) FROM out_site_lg_structure").fetchone()[0]
    return {
        "file": lg_structure_csv.name,
        "sha256": sha256_file(lg_structure_csv),
        "rows_read": rows_total,
        "rows_valid": rows_valid,
    }


def _aggregate(con, k: int, has_catalog: bool) -> None:
    valued = "COUNT(*) FILTER (WHERE is_valued)" if has_catalog else "CAST(NULL AS BIGINT)"
    con.execute(f"""
        CREATE TEMP TABLE agg_lg AS
        SELECT site_id, CAST(YEAR(dis_date) AS INTEGER) AS data_year, service_group_code, care_setting,
               COUNT(*) AS n, {valued} AS n_valued,
               SUM(vbr_eff) AS sum_vbr, SUM(rdrg_eff) AS sum_rdrg,
               CAST(SUM(los) AS BIGINT) AS sum_los, SUM(icu_days) AS sum_icu,
               CAST(SUM(vent_hours) AS BIGINT) AS sum_vent
        FROM case_weights GROUP BY ALL
    """)
    con.execute(
        "CREATE TEMP TABLE lg_flagged AS "
        + _suppression("agg_lg", ["site_id", "data_year", "care_setting"], ["service_group_code"], k)
    )
    con.execute("""
        CREATE TEMP TABLE out_site_lg_year AS
        SELECT site_id, data_year, service_group_code, care_setting,
            CASE WHEN suppressed THEN NULL ELSE n END AS case_count,
            CASE WHEN suppressed THEN NULL ELSE n_valued END AS valued_case_count,
            CASE WHEN suppressed THEN NULL ELSE ROUND(sum_vbr, 4) END AS sum_vorhalte_br,
            CASE WHEN suppressed THEN NULL ELSE ROUND(sum_rdrg, 4) END AS sum_rdrg_br,
            CASE WHEN suppressed THEN NULL ELSE sum_los END AS sum_los_days,
            CASE WHEN suppressed THEN NULL ELSE ROUND(sum_icu, 2) END AS sum_icu_days,
            CASE WHEN suppressed THEN NULL ELSE sum_vent END AS sum_ventilation_hours,
            suppressed AS is_suppressed
        FROM lg_flagged
        ORDER BY site_id, data_year, service_group_code, care_setting
    """)

    con.execute(f"""
        CREATE TEMP TABLE agg_drg AS
        SELECT site_id, CAST(YEAR(dis_date) AS INTEGER) AS data_year, service_group_code, care_setting, drg_code,
               COUNT(*) AS n, {valued} AS n_valued, SUM(vbr_eff) AS sum_vbr, SUM(rdrg_eff) AS sum_rdrg,
               CAST(SUM(los) AS BIGINT) AS sum_los
        FROM case_weights GROUP BY ALL
    """)
    con.execute(
        "CREATE TEMP TABLE drg_flagged AS "
        + _suppression(
            "agg_drg", ["site_id", "data_year", "service_group_code", "care_setting"], ["drg_code"], k
        )
    )
    con.execute("""
        CREATE TEMP TABLE out_site_lg_drg_year AS
        WITH rolled AS (
            SELECT site_id, data_year, service_group_code, care_setting,
                   CASE WHEN suppressed THEN '*OTHER*' ELSE drg_code END AS drg_code,
                   CAST(SUM(n) AS BIGINT) AS n, CAST(SUM(n_valued) AS BIGINT) AS n_valued,
                   SUM(sum_vbr) AS sum_vbr, SUM(sum_rdrg) AS sum_rdrg, CAST(SUM(sum_los) AS BIGINT) AS sum_los
            FROM drg_flagged GROUP BY ALL
        )
        SELECT r.site_id, r.data_year, r.service_group_code, r.care_setting, r.drg_code,
               r.n AS case_count, r.n_valued AS valued_case_count,
               ROUND(r.sum_vbr, 4) AS sum_vorhalte_br, ROUND(r.sum_rdrg, 4) AS sum_rdrg_br,
               r.sum_los AS sum_los_days
        FROM rolled r
        JOIN lg_flagged l USING (site_id, data_year, service_group_code, care_setting)
        WHERE NOT l.suppressed
        ORDER BY r.site_id, r.data_year, r.service_group_code, r.care_setting, r.drg_code
    """)

    con.execute("""
        CREATE TEMP TABLE agg_q AS
        SELECT site_id, CAST(YEAR(dis_date) AS INTEGER) AS data_year,
               CAST(DATE_TRUNC('quarter', dis_date) AS DATE) AS period_quarter, care_setting,
               COUNT(*) AS n, SUM(vbr_eff) AS sum_vbr, SUM(rdrg_eff) AS sum_rdrg
        FROM case_weights GROUP BY ALL
    """)
    con.execute(
        "CREATE TEMP TABLE q_flagged AS "
        + _suppression("agg_q", ["site_id", "data_year", "care_setting"], ["period_quarter"], k)
    )
    con.execute("""
        CREATE TEMP TABLE out_site_quarter AS
        SELECT site_id, data_year, period_quarter, care_setting,
            CASE WHEN suppressed THEN NULL ELSE n END AS case_count,
            CASE WHEN suppressed THEN NULL ELSE ROUND(sum_vbr, 4) END AS sum_vorhalte_br,
            CASE WHEN suppressed THEN NULL ELSE ROUND(sum_rdrg, 4) END AS sum_rdrg_br,
            suppressed AS is_suppressed
        FROM q_flagged
        ORDER BY site_id, period_quarter, care_setting
    """)

    # Stay-bucket sub-cube (0_nights / 1_2_nights / 3plus_nights) for 2027 same-day Hybrid-DRG
    # EBM downgrade and 2028 Kurzzeitfallpauschalen analysis. Inherits parent LG suppression.
    con.execute("""
        CREATE TEMP TABLE agg_stay AS
        SELECT site_id, CAST(YEAR(dis_date) AS INTEGER) AS data_year, service_group_code, care_setting,
               stay_bucket, COUNT(*) AS n, SUM(vbr_eff) AS sum_vbr, SUM(rdrg_eff) AS sum_rdrg
        FROM case_weights GROUP BY ALL
    """)
    con.execute(
        "CREATE TEMP TABLE stay_inner AS "
        + _suppression(
            "agg_stay", ["site_id", "data_year", "service_group_code", "care_setting"], ["stay_bucket"], k
        )
    )
    con.execute("""
        CREATE TEMP TABLE stay_flagged AS
        SELECT s.site_id, s.data_year, s.service_group_code, s.care_setting, s.stay_bucket,
               s.n, s.sum_vbr, s.sum_rdrg,
               (s.suppressed OR l.suppressed) AS suppressed
        FROM stay_inner s
        JOIN lg_flagged l USING (site_id, data_year, service_group_code, care_setting)
    """)
    con.execute("""
        CREATE TEMP TABLE out_site_stay_bucket AS
        SELECT site_id, data_year, service_group_code, care_setting, stay_bucket,
            CASE WHEN suppressed THEN NULL ELSE n END AS case_count,
            CASE WHEN suppressed THEN NULL ELSE ROUND(sum_vbr, 4) END AS sum_vorhalte_br,
            CASE WHEN suppressed THEN NULL ELSE ROUND(sum_rdrg, 4) END AS sum_rdrg_br,
            suppressed AS is_suppressed
        FROM stay_flagged
        ORDER BY site_id, data_year, service_group_code, care_setting, stay_bucket
    """)


def _privacy_checks(con, k: int, has_lg_structure: bool = False) -> dict:
    problems = []
    for name, allowed in OUTPUT_COLUMNS.items():
        actual = _columns(con, f"out_{name}")
        if actual != allowed:
            problems.append(f"{name}: columns {actual} differ from the allow-list")
    if has_lg_structure:
        actual = _columns(con, "out_site_lg_structure")
        if actual != OPTIONAL_OUTPUT_COLUMNS["site_lg_structure"]:
            problems.append(f"site_lg_structure: columns {actual} differ from the allow-list")

    sites, bad_sites = con.execute(f"""
        SELECT COUNT(DISTINCT site_id),
               COUNT(*) FILTER (WHERE NOT regexp_full_match(site_id, '{SITE_PATTERN}'))
        FROM out_site_lg_year
    """).fetchone()
    if sites > MAX_SITES:
        problems.append(f"{sites} distinct sites exceed the limit of {MAX_SITES}; check the site column mapping")
    if bad_sites:
        problems.append(f"{bad_sites} rows have a site id that is not a 9-digit Standortnummer")

    smallest = {}
    for name, where in (
        ("site_lg_year", "NOT is_suppressed"),
        ("site_lg_drg_year", "TRUE"),
        ("site_quarter", "NOT is_suppressed"),
        ("site_stay_bucket", "NOT is_suppressed"),
    ):
        value = con.execute(f"SELECT MIN(case_count) FROM out_{name} WHERE {where}").fetchone()[0]
        smallest[name] = value
        if value is not None and value < k:
            problems.append(f"{name}: a published cell has {value} cases, below k={k}")

    for table, group in (
        ("lg_flagged", "site_id, data_year, care_setting"),
        ("drg_flagged", "site_id, data_year, service_group_code, care_setting"),
        ("q_flagged", "site_id, data_year, care_setting"),
        ("stay_flagged", "site_id, data_year, service_group_code, care_setting"),
    ):
        exposed = con.execute(f"""
            SELECT COUNT(*) FROM (
                SELECT {group}, SUM(CASE WHEN suppressed THEN n ELSE 0 END) AS s, SUM(n) AS total
                FROM {table} GROUP BY ALL
            ) WHERE s > 0 AND s < {k} AND total >= {k}
        """).fetchone()[0]
        if exposed:
            problems.append(f"{table}: {exposed} groups would expose suppressed cells by subtraction")

    unreconciled = con.execute("""
        SELECT COUNT(*) FROM out_site_lg_year l
        LEFT JOIN (
            SELECT site_id, data_year, service_group_code, care_setting, SUM(case_count) AS n
            FROM out_site_lg_drg_year GROUP BY ALL
        ) d USING (site_id, data_year, service_group_code, care_setting)
        WHERE NOT l.is_suppressed AND (d.n IS NULL OR d.n <> l.case_count)
    """).fetchone()[0]
    if unreconciled:
        problems.append(f"{unreconciled} published LG cells do not reconcile with their DRG detail")

    stay_parent_leak = con.execute("""
        SELECT COUNT(*) FROM out_site_stay_bucket s
        JOIN out_site_lg_year l USING (site_id, data_year, service_group_code, care_setting)
        WHERE l.is_suppressed AND NOT s.is_suppressed
    """).fetchone()[0]
    if stay_parent_leak:
        problems.append(f"{stay_parent_leak} stay_bucket rows published for a suppressed parent LG")

    leaked = con.execute("""
        SELECT COUNT(*) FROM (SELECT DISTINCT case_key FROM cases_typed) c
        WHERE c.case_key IN (
            SELECT site_id FROM out_site_lg_year
            UNION SELECT service_group_code FROM out_site_lg_year
            UNION SELECT drg_code FROM out_site_lg_drg_year
        )
    """).fetchone()[0]
    if leaked:
        problems.append(f"{leaked} case keys appear as values in the output")

    if problems:
        raise PrivacyCheckError("; ".join(problems))

    return {
        "k_threshold": k,
        "distinct_sites": sites,
        "max_sites_allowed": MAX_SITES,
        "smallest_published_cell": smallest,
        "secondary_suppression": "passed",
        "stay_bucket_parent_lock": "passed",
        "drg_detail_reconciles_to_lg_totals": "passed",
        "case_keys_in_output": 0,
    }


def _suppressed_share(con) -> float | None:
    suppressed_cases, total_cases = con.execute(
        "SELECT SUM(n) FILTER (WHERE suppressed), SUM(n) FROM lg_flagged"
    ).fetchone()
    return round((suppressed_cases or 0) / total_cases, 4) if total_cases else None


def protect_count(count, k: int):
    """A patient count fit for export: 0 stays 0, 1..k-1 becomes '<k', larger counts round to base 5.

    Rounding every exported count stops exact differencing between them (rows read minus rows
    aggregated, for instance), so a suppressed small count cannot be recovered from the manifest.
    """
    if count is None:
        return None
    if isinstance(count, dict):
        return {key: protect_count(value, k) for key, value in count.items()}
    if not isinstance(count, (int, float)) or isinstance(count, bool):
        return count
    if count == 0:
        return 0
    if count < k:
        return f"<{k}"
    return int(5 * round(count / 5))


def _grain_diagnostics(con, k: int) -> dict:
    result = {}
    for label, keys in DIAGNOSTIC_GRAINS.items():
        cells, small, cases, small_cases = con.execute(f"""
            SELECT COUNT(*), COUNT(*) FILTER (WHERE n < {k}), SUM(n), SUM(n) FILTER (WHERE n < {k})
            FROM (SELECT COUNT(*) AS n FROM case_weights GROUP BY {keys})
        """).fetchone()
        result[label] = {
            "cells": cells,
            "cells_below_k": round(small / cells, 4) if cells else None,
            "cases_in_cells_below_k": round((small_cases or 0) / cases, 4) if cases else None,
        }
    return result


def _write_outputs(con, out_dir: Path, audit_csv: bool, has_lg_structure: bool = False) -> dict:
    tables = dict(OUTPUT_COLUMNS)
    if has_lg_structure:
        tables.update(OPTIONAL_OUTPUT_COLUMNS)
    written = {}
    for name, columns in tables.items():
        parquet = out_dir / f"{name}.parquet"
        con.execute(f"COPY out_{name} TO {_q(parquet.as_posix())} (FORMAT PARQUET)")
        entry = {
            "file": parquet.name,
            "rows": con.execute(f"SELECT COUNT(*) FROM out_{name}").fetchone()[0],
            "sha256": sha256_file(parquet),
        }
        if "is_suppressed" in columns:
            entry["suppressed_rows"] = con.execute(
                f"SELECT COUNT(*) FROM out_{name} WHERE is_suppressed"
            ).fetchone()[0]
        if audit_csv:
            csv_path = out_dir / f"{name}.csv"
            con.execute(f"COPY out_{name} TO {_q(csv_path.as_posix())} (HEADER, DELIMITER ';')")
            entry["audit_csv"] = csv_path.name
            entry["audit_csv_sha256"] = sha256_file(csv_path)
        written[name] = entry
    return written


def render_dpo_memo(manifest: dict, organization: str = "Pilot Hospital Group") -> str:
    """Generate a 2-page technical-legal anonymisation memo for DPO / § 393 SGB V review.

    Built strictly from the exported manifest (zero patient counts below k, zero PHI).
    """
    checks = manifest["privacy_checks"]
    fall = manifest["inputs"]["fall"]
    unread = fall["columns_present_not_read"]
    read = fall["columns_read"]
    k = checks["k_threshold"]
    out_rows = "\n".join(
        f"| `{entry['file']}` | {entry['rows']} | {entry.get('suppressed_rows', 0)} | `{entry['sha256'][:16]}...` |"
        for entry in manifest["outputs"].values()
    )
    return f"""# Technical Anonymisation Specification (DPO & Legal Review)

**Scope:** `{organization}` — Vektor-Alloc Edge Collector `v{manifest['tool_version']}` (`{manifest['schema_version']}`)
**Generated (UTC):** `{manifest['generated_at_utc']}`
**Input Specification:** {manifest['input_specification']}

> **Legal Notice:** This document is a technical specification prepared to support review by the hospital's Data Protection Officer (*Datenschutzbeauftragter*) and legal counsel regarding DSGVO Art. 4 Nr. 1 / Recital 26 and § 393 SGB V. It does not constitute legal advice.

---

## 1. Architectural Boundary (Zero-PHI Egress)

All case-level processing executes strictly **inside the hospital's local network** inside an ephemeral in-memory DuckDB process (`:memory:`). No temporary database files are written to disk, and no network connections are opened during execution. Only k-anonymised aggregate tables (`out_dir/`) leave hospital premises; exact data-quality counts and suppression shares are written to a physically separate local directory (`<out_dir>_local/local_audit.json`) that stays inside the hospital.

## 2. Data Minimisation (Unread PII Columns)

* **Columns read ({len(read)}):** `{', '.join(read)}` (`KH-internes-Kennzeichen` is used solely for in-memory join to the hospital's own 2027 grouper export and is verified absent from all outputs).
* **Columns present in `Fall.csv` but never read ({len(unread)}):** `{', '.join(unread[:15])}`{" ..." if len(unread) > 15 else ""}.

## 3. Formal Anonymisation & Fail-Closed Controls

Before a single byte is written to `out_dir/`, `collector.py` runs six hard assertions. Any violation raises `PrivacyCheckError` and aborts with **zero files written**:

1. **Strict Column Allow-List:** Only predefined aggregate columns are permitted in each output table.
2. **Site-ID Sanity Guard:** Distinct sites `{checks['distinct_sites']}` (cap `{checks['max_sites_allowed']}`); every `site_id` matches the 9-digit InEK *Standortnummer* pattern.
3. **Primary k-Anonymity (`k = {k}`):** Every published cell covers at least `{k}` cases (`smallest_published_cell = {checks['smallest_published_cell']}`). Suppressed rows carry `NULL` for all numeric measures.
4. **Secondary Suppression (Anti-Differencing):** Inside every additive partition (`site_lg_year`, `site_lg_drg_year`, `site_quarter`, `site_stay_bucket`), suppressed cells sum either to `0` or to `>= {k}` (`secondary_suppression = {checks['secondary_suppression']}`), preventing recovery of any small cell by subtracting published cells from a total.
5. **Cross-Table Parent Lock & Reconciliation:** `stay_bucket` inherits parent LG suppression (`stay_bucket_parent_lock = {checks['stay_bucket_parent_lock']}`), and DRG detail rolls small cells into `*OTHER*` reconciling exactly to published LG totals (`drg_detail_reconciles_to_lg_totals = {checks['drg_detail_reconciles_to_lg_totals']}`).
6. **Manifest Count Protection & Key Leak Check:** `case_keys_in_output = {checks['case_keys_in_output']}`. In `manifest.json`, patient-derived counts `1..{k - 1}` are masked as `<{k}` and counts `>= {k}` are rounded to multiples of 5 to block differencing across metadata fields.

## 4. Exported Artifacts & Chain of Custody

| Artifact | Rows | Suppressed Rows | SHA-256 (prefix) |
|---|---:|---:|---|
{out_rows}

## 5. Counsel & DPO Sign-Off Questions (Pre-Pilot Gate)

Before running on live hospital § 21 data, DPO and external counsel should confirm in writing:

1. **§ 393 SGB V (BSI C5) & DSGVO AVV Boundary:** Does local on-premise execution exporting only `out_dir/` (`k >= {k}`, primary + secondary suppression) produce anonymised data under DSGVO Art. 4 Nr. 1 / Recital 26, placing downstream analytics outside § 393 SGB V and Art. 28 DSGVO?
2. **Threshold & Dominance Rules:** Is `k = {k}` sufficient under DSGVO and applicable state hospital law (*Landeskrankenhausgesetz*), or should pilots default to `--k 10` and/or add a `(p, q)` / `(n, k)` dominance rule on continuous sums (`sum_icu_days`, `sum_ventilation_hours`, `sum_vorhalte_br`)?
3. **EU MDR Non-Qualification:** Confirm that financial/capacity modeling without patient-level or clinical decision support falls outside EU MDR (Regulation 2017/745).
4. **Excluded Staffing Tables:** `Arztpersonal` / `Arztqualifikation_Leistungsgruppen` are intentionally not exported by v0.2 to avoid specialist re-identification.

*Audit reference:* Full review brief in `docs/PRIVACY_LEGAL_REVIEW_BRIEF.md`; source code in `src/vektor_alloc/edge/collector.py` and `src/vektor_alloc/edge/s21_fall_2026_2027.json`.
"""


@dataclass
class CollectorRun:
    manifest: dict      # exported with the tables; patient counts protected (see protect_count)
    local_audit: dict   # exact counts and diagnostics; stays inside the hospital
    out_dir: Path
    local_dir: Path


def run_collector(
    fall_csv: Path,
    out_dir: Path,
    grouping_csv: Path | None = None,
    catalog_csv: Path | None = None,
    mapping_path: Path | None = None,
    k: int = DEFAULT_K,
    audit_csv: bool = False,
    local_dir: Path | None = None,
    beleg_catalog_csv: Path | None = None,
    lg_structure_csv: Path | None = None,
    write_dpo_memo: bool = False,
) -> CollectorRun:
    """Aggregate one § 21 case file into k-anonymised tables.

    out_dir receives what may leave the hospital: the tables and manifest.json. Exact counts and
    diagnostics go to local_audit.json in local_dir (default: a sibling folder '<out_dir>_local').
    """
    if k < 2:
        raise ValueError("k must be at least 2")
    mapping = load_mapping(mapping_path)
    out_dir = Path(out_dir)
    local_dir = Path(local_dir) if local_dir else out_dir.with_name(out_dir.name + "_local")
    if local_dir.resolve() == out_dir.resolve():
        raise ValueError("local_dir must differ from out_dir: the local audit must not be exported")
    out_dir.mkdir(parents=True, exist_ok=True)
    local_dir.mkdir(parents=True, exist_ok=True)
    con = duckdb.connect(":memory:")
    try:
        inputs = _stage_cases(
            con, mapping, Path(fall_csv),
            Path(grouping_csv) if grouping_csv else None,
            Path(catalog_csv) if catalog_csv else None,
            Path(beleg_catalog_csv) if beleg_catalog_csv else None,
        )
        lg_struct_info = (
            _stage_lg_structure(con, Path(lg_structure_csv), mapping["csv"])
            if lg_structure_csv is not None else None
        )
        _aggregate(con, k, has_catalog=catalog_csv is not None)
        checks = _privacy_checks(con, k, has_lg_structure=lg_struct_info is not None)
        diagnostics = _grain_diagnostics(con, k)
        suppressed_share = _suppressed_share(con)
        outputs = _write_outputs(con, out_dir, audit_csv, has_lg_structure=lg_struct_info is not None)
    finally:
        con.close()

    generated = datetime.now(timezone.utc).isoformat(timespec="seconds")
    grouping = inputs["grouping"] or {}
    manifest = {
        "tool": "vektor-alloc edge collector",
        "tool_version": TOOL_VERSION,
        "schema_version": SCHEMA_VERSION,
        "generated_at_utc": generated,
        "input_specification": mapping["spec"],
        "inputs": {
            "fall": inputs["fall"],
            "grouping": {key: grouping[key] for key in ("columns_read", "joined_on") if key in grouping} or None,
            "catalog": inputs["catalog"],
            "lg_structure": lg_struct_info,
        },
        "data_quality": {
            "note": f"patient counts: 0 exact, 1 to {k - 1} shown as '<{k}', others rounded to a multiple of 5",
            "discharge_month_first": inputs["row_accounting"]["discharge_month_first"],
            "discharge_month_last": inputs["row_accounting"]["discharge_month_last"],
            "rows": protect_count({key: value for key, value in inputs["row_accounting"].items()
                                   if not key.startswith("discharge_month")}, k),
            "coverage": protect_count(inputs["coverage"], k),
            "grouping": protect_count({key: grouping[key] for key in ("rows_read", "duplicate_keys_dropped")
                                       if key in grouping}, k) or None,
        },
        "privacy_checks": checks,
        "outputs": outputs,
    }
    local_audit = {
        "warning": "Exact counts. Keep this file inside the hospital; it is not part of the export.",
        "generated_at_utc": generated,
        "row_accounting": inputs["row_accounting"],
        "coverage": inputs["coverage"],
        "grouping": inputs["grouping"],
        "share_of_cases_in_suppressed_lg_cells": suppressed_share,
        "grain_diagnostics": diagnostics,
    }
    (out_dir / "manifest.json").write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")
    (local_dir / "local_audit.json").write_text(json.dumps(local_audit, indent=2, ensure_ascii=False),
                                                encoding="utf-8")
    if write_dpo_memo:
        (out_dir / "dpo_anonymization_memo.md").write_text(render_dpo_memo(manifest), encoding="utf-8")
    return CollectorRun(manifest, local_audit, out_dir, local_dir)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="vektor-edge",
        description="Zero-PHI edge collector: § 21 KHEntgG Datei Fall -> k-anonymised aggregates",
    )
    parser.add_argument("--fall", type=Path, required=True, help="§ 21 Datei Fall (semicolon-separated, UTF-8)")
    parser.add_argument("--grouping", type=Path, help="case-level grouper export: IK;KH-internes-Kennzeichen;DRG")
    parser.add_argument("--catalog", type=Path, help="cleaned InEK HA catalog CSV (vektor-catalog output)")
    parser.add_argument("--beleg-catalog", type=Path, help="optional cleaned InEK BA catalog CSV")
    parser.add_argument("--lg-structure", type=Path, help="optional § 21 Krankenhausstruktur_Leistungsgruppen.csv")
    parser.add_argument("--mapping", type=Path, help="column mapping JSON (default: § 21 spec of 27.11.2026)")
    parser.add_argument("--out", type=Path, default=Path("vektor_out"), help="output folder")
    parser.add_argument("--k", type=int, default=DEFAULT_K, help=f"minimum cases per published cell (default {DEFAULT_K})")
    parser.add_argument("--audit-csv", action="store_true", help="also write each output as CSV for review")
    parser.add_argument("--dpo-memo", action="store_true", help="write dpo_anonymization_memo.md into out folder")
    parser.add_argument("--local-dir", type=Path, help="folder for local_audit.json (default: '<out>_local')")
    args = parser.parse_args(argv)

    run = run_collector(
        args.fall, args.out, args.grouping, args.catalog, args.mapping, args.k, args.audit_csv, args.local_dir,
        beleg_catalog_csv=args.beleg_catalog, lg_structure_csv=args.lg_structure, write_dpo_memo=args.dpo_memo,
    )
    acc = run.local_audit["row_accounting"]
    print(f"read {acc['rows_read']} rows, aggregated {acc['rows_aggregated']}, invalid {acc['rows_invalid']}")
    for entry in run.manifest["outputs"].values():
        print(f"  {entry['file']}: {entry['rows']} rows  sha256 {entry['sha256'][:16]}...")
    print(f"export folder (may leave the hospital): {run.out_dir}")
    print(f"local audit (stays inside): {run.local_dir / 'local_audit.json'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
