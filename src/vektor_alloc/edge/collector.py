"""Vektor-Alloc zero-PHI edge collector (v0.1).

Runs inside the hospital network. Reads the § 21 KHEntgG case file (Datei Fall, specification
of 27.11.2026), an optional case-level grouping export (KH-internes-Kennzeichen -> aG-DRG 2027,
taken from the hospital's own grouper) and the cleaned InEK 2027 catalog. Writes aggregated,
k-anonymised tables and an audit manifest. Case-level rows exist only in this process's
in-memory database and are gone when it exits.

Checks enforced before anything is written (otherwise the run stops with PrivacyCheckError):
  * outputs contain only allow-listed columns and no value equal to any case key
  * at most MAX_SITES distinct sites, all 9-digit Standortnummern
  * every published cell covers at least k cases
  * secondary suppression: inside every group whose total can be derived, the suppressed cells
    add up to 0 or to at least k cases, so no small cell can be recovered by subtraction
  * the DRG detail reconciles exactly to the published Leistungsgruppe totals

Only the columns named in the mapping file are read. The manifest lists every other column of
the input file as present but not read.

The export folder holds the tables and manifest.json. The manifest carries no exact patient count
below k: counts of 1 to k-1 show as '<k' and all others are rounded to a multiple of 5, so counts
cannot be subtracted from each other to recover a small one. Exact counts, shares and grain
diagnostics go to local_audit.json in a separate folder that stays inside the hospital.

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

TOOL_VERSION = "0.1.0"
SCHEMA_VERSION = "vektor-alloc-edge-v0.1"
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
}

# Grains compared in the manifest, to show why the published grain is annual.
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


def _effective_weight_sql(part: str) -> str:
    """Effective weight per case (FPV 2027 day counting); mirrors vektor_alloc.catalog.effective_weights.

    Transferred cases get the transfer deduction (§ 3) instead of the short-stay deduction, except for
    Verlegungs-Fallpauschalen, which get the short-stay deduction (§ 1 Abs. 1 Satz 3, Abs. 3 Satz 2).
    """
    return f"""CASE WHEN k.drg_code IS NULL OR c.care_setting <> 'INPATIENT' THEN NULL ELSE
            k.{part}
            + CASE WHEN k.ogvd_first IS NOT NULL AND c.los >= k.ogvd_first
                   THEN (c.los - k.ogvd_first + 1) * k.ogvd_{part} ELSE 0 END
            - CASE WHEN c.is_transfer AND NOT k.is_transfer_drg THEN
                     CASE WHEN k.tr_{part} IS NOT NULL AND k.mvwd IS NOT NULL AND c.los < FLOOR(k.mvwd + 0.5)
                          THEN (FLOOR(k.mvwd + 0.5) - c.los) * k.tr_{part} ELSE 0 END
                   ELSE CASE WHEN k.ugvd_first IS NOT NULL AND c.los <= k.ugvd_first
                             THEN (k.ugvd_first - c.los + 1) * k.ugvd_{part} ELSE 0 END
              END
        END"""


def _stage_cases(con, mapping: dict, fall_csv: Path, grouping_csv: Path | None, catalog_csv: Path | None) -> dict:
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
        con.execute(f"""
            CREATE TEMP TABLE grouping_raw AS
            SELECT COALESCE({g_ik}, '') AS ik,
                   TRIM(g.{_ident(g_cols['case_key'])}) AS case_key,
                   UPPER(TRIM(g.{_ident(g_cols['drg_code'])})) AS drg_raw
            FROM {g_src} g
        """)
        con.execute("""
            CREATE TEMP TABLE grouping AS
            SELECT ik, case_key, drg_raw FROM grouping_raw
            QUALIFY ROW_NUMBER() OVER (PARTITION BY ik, case_key ORDER BY drg_raw) = 1
        """)
        use_ik = columns.get("ik") in present and g_cols.get("ik") in g_header
        join = "g.case_key = c.case_key" + (" AND g.ik = c.ik" if use_ik else "")
        drg_expr = (
            "CASE WHEN g.drg_raw IS NULL OR g.drg_raw = '' THEN '*UNGROUPED*' "
            f"WHEN regexp_full_match(g.drg_raw, '{DRG_PATTERN}') THEN g.drg_raw ELSE '*INVALID*' END"
        )
        source = f"cases_typed c LEFT JOIN grouping g ON {join}"
        raw_rows, dedup_rows = con.execute(
            "SELECT (SELECT COUNT(*) FROM grouping_raw), (SELECT COUNT(*) FROM grouping)"
        ).fetchone()
        grouping_info = {
            "rows_read": raw_rows,
            "duplicate_keys_dropped": raw_rows - dedup_rows,
            "columns_read": [g_cols[f] for f in ("ik", "case_key", "drg_code") if g_cols.get(f) in g_header],
            "joined_on": "IK + KH-internes-Kennzeichen" if use_ik else "KH-internes-Kennzeichen",
        }
    else:
        drg_expr = "'*UNGROUPED*'"
        source = "cases_typed c"

    con.execute(f"""
        CREATE TEMP TABLE case_drg AS
        SELECT c.*, {drg_expr} AS drg_code
        FROM {source}
        WHERE c.is_valid AND c.care_setting IS NOT NULL
    """)

    catalog_info = None
    if catalog_csv is not None:
        con.execute(f"CREATE TEMP TABLE catalog AS {_catalog_select(catalog_csv)}")
        con.execute(f"""
            CREATE TEMP TABLE case_weights AS
            SELECT c.site_id, c.dis_date, c.care_setting, c.service_group_code, c.drg_code, c.los,
                   c.icu_days, c.vent_hours,
                   (k.drg_code IS NOT NULL AND c.care_setting = 'INPATIENT') AS is_valued,
                   {_effective_weight_sql('vbr')} AS vbr_eff,
                   {_effective_weight_sql('rdrg')} AS rdrg_eff
            FROM case_drg c LEFT JOIN catalog k ON k.drg_code = c.drg_code
        """)
        catalog_info = {
            "file": catalog_csv.name,
            "sha256": sha256_file(catalog_csv),
            "drg_count": con.execute("SELECT COUNT(*) FROM catalog").fetchone()[0],
        }
    else:
        con.execute("""
            CREATE TEMP TABLE case_weights AS
            SELECT site_id, dis_date, care_setting, service_group_code, drg_code, los, icu_days, vent_hours,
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
    ungrouped, invalid_drg, valued = con.execute("""
        SELECT COUNT(*) FILTER (WHERE drg_code = '*UNGROUPED*'),
               COUNT(*) FILTER (WHERE drg_code = '*INVALID*'),
               COUNT(*) FILTER (WHERE is_valued)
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
            "lg_missing": lg_missing,
            "lg_invalid": lg_invalid,
            "lg_999_incomplete_coding": lg_999,
        },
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


def _privacy_checks(con, k: int) -> dict:
    problems = []
    for name, allowed in OUTPUT_COLUMNS.items():
        actual = _columns(con, f"out_{name}")
        if actual != allowed:
            problems.append(f"{name}: columns {actual} differ from the allow-list")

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
    for name, where in (("site_lg_year", "NOT is_suppressed"), ("site_lg_drg_year", "TRUE"),
                        ("site_quarter", "NOT is_suppressed")):
        value = con.execute(f"SELECT MIN(case_count) FROM out_{name} WHERE {where}").fetchone()[0]
        smallest[name] = value
        if value is not None and value < k:
            problems.append(f"{name}: a published cell has {value} cases, below k={k}")

    for table, group in (("lg_flagged", "site_id, data_year, care_setting"),
                         ("drg_flagged", "site_id, data_year, service_group_code, care_setting"),
                         ("q_flagged", "site_id, data_year, care_setting")):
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


def _write_outputs(con, out_dir: Path, audit_csv: bool) -> dict:
    written = {}
    for name, columns in OUTPUT_COLUMNS.items():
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
        )
        _aggregate(con, k, has_catalog=catalog_csv is not None)
        checks = _privacy_checks(con, k)
        diagnostics = _grain_diagnostics(con, k)
        suppressed_share = _suppressed_share(con)
        outputs = _write_outputs(con, out_dir, audit_csv)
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
    return CollectorRun(manifest, local_audit, out_dir, local_dir)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="vektor-edge",
        description="Zero-PHI edge collector: § 21 KHEntgG Datei Fall -> k-anonymised aggregates",
    )
    parser.add_argument("--fall", type=Path, required=True, help="§ 21 Datei Fall (semicolon-separated, UTF-8)")
    parser.add_argument("--grouping", type=Path, help="case-level grouper export: IK;KH-internes-Kennzeichen;DRG")
    parser.add_argument("--catalog", type=Path, help="cleaned InEK catalog CSV (vektor-catalog output)")
    parser.add_argument("--mapping", type=Path, help="column mapping JSON (default: § 21 spec of 27.11.2026)")
    parser.add_argument("--out", type=Path, default=Path("vektor_out"), help="output folder")
    parser.add_argument("--k", type=int, default=DEFAULT_K, help=f"minimum cases per published cell (default {DEFAULT_K})")
    parser.add_argument("--audit-csv", action="store_true", help="also write each output as CSV for review")
    parser.add_argument("--local-dir", type=Path, help="folder for local_audit.json (default: '<out>_local')")
    args = parser.parse_args(argv)

    run = run_collector(
        args.fall, args.out, args.grouping, args.catalog, args.mapping, args.k, args.audit_csv, args.local_dir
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
