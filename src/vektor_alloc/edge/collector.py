"""Vektor-Alloc zero-PHI edge collector (v0.3).

Runs strictly inside the hospital network. Reads the § 21 KHEntgG case file (Datei Fall,
specification of 27.11.2026), an optional case-level grouping export (KH-internes-Kennzeichen ->
aG-DRG 2027), optional cleaned InEK 2027 HA and BA catalogs, and an optional non-patient
Krankenhausstruktur_Leistungsgruppen.csv file. Writes aggregated, k-anonymised tables and an
audit manifest. Case-level rows live only in an ephemeral in-memory DuckDB instance whose spill
temp_directory is confined to a protected local subfolder and deleted when the run finishes.

Checks enforced before anything is written (otherwise the run stops with PrivacyCheckError):
  * k >= 5 hard floor (MIN_K = 5)
  * local_dir and out_dir must neither coincide nor nest inside each other (Path.is_relative_to)
  * fixed non-overlapping export-period check against local_dir/release_history.json (blocks
    overlapping YTD exports such as Jan-May followed by Jan-Jun that allow subtraction attacks)
  * outputs contain only allow-listed columns and no value equal to any case key
  * at most MAX_SITES distinct sites, all 9-digit Standortnummern
  * every published cell covers at least k cases (including stay_bucket sub-cubes)
  * secondary suppression: inside every additive partition, suppressed cells sum to 0 or >= k
  * stay_bucket inherits parent LG suppression (optional --no-stay-buckets disables it entirely)
  * DRG detail reconciles exactly to published Leistungsgruppe totals

DPO / legal memo generation lives outside `edge/` in `vektor_alloc.dpo_memo` so hospital IT only
audits the minimal code that runs inside the hospital network.

Usage:
  vektor-edge --fall Fall.csv --grouping grouping.csv --catalog aG-DRG_2027_HA.csv --out vektor_out --audit-csv
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import os
import shutil
from dataclasses import dataclass
from datetime import datetime, timezone
from importlib import resources
from pathlib import Path

import duckdb

TOOL_VERSION = "0.3.2"
SCHEMA_VERSION = "vektor-alloc-edge-v0.3"
MIN_K = 5
DEFAULT_K = 5
MAX_SITES = 200
SITE_PATTERN = "^[0-9]{9}$"
DRG_PATTERN = "^[A-Z0-9][0-9]{2}[A-Z]$"
EXPORT_PERIOD_POLICY = "fixed_non_overlapping"
DOMINANCE_MAX_SHARE = 0.80  # (1, 80%) single-case dominance cap on continuous ICU/ventilation sums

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

_ALLOWED_OUTPUT_NAMES = frozenset(OUTPUT_COLUMNS) | frozenset(OPTIONAL_OUTPUT_COLUMNS)
_ALLOWED_WEIGHT_PARTS = frozenset({"vbr", "rdrg"})
_ALLOWED_CATALOG_ALIASES = frozenset({"k", "kb"})
_ALLOWED_SUPPRESSION_TABLES = frozenset({"agg_lg", "agg_drg", "agg_q", "agg_stay"})
_ALLOWED_SQL_COLS = frozenset({
    "site_id", "data_year", "care_setting", "service_group_code", "drg_code",
    "period_quarter", "stay_bucket",
})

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


def _fetch_one(con: duckdb.DuckDBPyConnection, sql: str, params=None):
    """Execute on `con` (sees TEMP tables) and drain all rows via fetchall() (DuckDB 2.0 safe)."""
    rows = con.execute(sql, params).fetchall() if params is not None else con.execute(sql).fetchall()
    return rows[0] if rows else None


def _fetch_all(con: duckdb.DuckDBPyConnection, sql: str, params=None) -> list:
    return con.execute(sql, params).fetchall() if params is not None else con.execute(sql).fetchall()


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
    con.execute(f"SELECT * FROM {relation} LIMIT 0")
    desc = con.description
    con.fetchall()
    return [d[0] for d in desc]


def _suppression(table: str, group_cols: list[str], order_cols: list[str], k: int) -> str:
    """Primary suppression (n < k) plus secondary suppression of the next-smallest cell."""
    if table not in _ALLOWED_SUPPRESSION_TABLES:
        raise ValueError(f"Unsupported suppression table {table!r}")
    if not set(group_cols) <= _ALLOWED_SQL_COLS or not set(order_cols) <= _ALLOWED_SQL_COLS:
        raise ValueError("Unsupported suppression column name")
    k_int = int(k)
    if k_int < MIN_K:
        raise ValueError(f"k must be at least {MIN_K}")
    group = ", ".join(group_cols)
    order = ", ".join(order_cols)
    return f"""
        SELECT *, (n < {k_int}) OR (p_sum > 0 AND p_sum < {k_int} AND rn = p_cnt + 1) AS suppressed
        FROM (
            SELECT *,
                ROW_NUMBER() OVER (PARTITION BY {group} ORDER BY n, {order}) AS rn,
                SUM(CASE WHEN n < {k_int} THEN 1 ELSE 0 END) OVER (PARTITION BY {group}) AS p_cnt,
                SUM(CASE WHEN n < {k_int} THEN n ELSE 0 END) OVER (PARTITION BY {group}) AS p_sum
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
    """Effective weight per case (FPV 2027 day counting); mirrors vektor_alloc.catalog.effective_weights."""
    if part not in _ALLOWED_WEIGHT_PARTS:
        raise ValueError(f"part must be one of {sorted(_ALLOWED_WEIGHT_PARTS)}, got {part!r}")
    if alias not in _ALLOWED_CATALOG_ALIASES:
        raise ValueError(f"alias must be one of {sorted(_ALLOWED_CATALOG_ALIASES)}, got {alias!r}")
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


def default_history_path() -> Path:
    """Installation-level release-history path independent of out_dir and local_dir.

    Honours VEKTOR_EDGE_HISTORY when set; otherwise uses a fixed per-user/installation state
    directory so consecutive exports into new dated folders (e.g. export_2026_06 after
    export_2026_05) always share the same release history.
    """
    env = os.environ.get("VEKTOR_EDGE_HISTORY")
    if env:
        return Path(env)
    if os.name == "nt":
        root = Path(os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA") or (Path.home() / ".config"))
    else:
        root = Path(os.environ.get("XDG_STATE_HOME") or (Path.home() / ".local" / "state"))
    return root / "vektor-alloc" / "release_history.json"


def _validate_directories(out_dir: Path, local_dir: Path, history_path: Path | None = None) -> None:
    """Ensure out_dir, local_dir, and history_path never collide or nest inside out_dir."""
    out_res = out_dir.resolve()
    loc_res = local_dir.resolve()
    if loc_res == out_res:
        raise ValueError("local_dir must differ from out_dir: the local audit must not be exported")
    if loc_res.is_relative_to(out_res):
        raise ValueError("local_dir must not be inside out_dir: exact local audit counts would ship with the export")
    if out_res.is_relative_to(loc_res):
        raise ValueError("out_dir must not be inside local_dir: keep export and local audit folders separate")
    if history_path is not None:
        hist_res = history_path.resolve()
        if hist_res == out_res or hist_res.is_relative_to(out_res):
            raise ValueError("history_path must not be inside out_dir: release history must stay on-premise")


def _output_fingerprint(con, include_stay_buckets: bool = True, has_lg_structure: bool = False) -> str:
    """Deterministic SHA-256 fingerprint of all staged aggregate output rows before files are written."""
    tables = [name for name in sorted(OUTPUT_COLUMNS) if include_stay_buckets or name != "site_stay_bucket"]
    if has_lg_structure:
        tables.extend(sorted(OPTIONAL_OUTPUT_COLUMNS))
    digest = hashlib.sha256()
    for name in tables:
        if name not in _ALLOWED_OUTPUT_NAMES:
            raise PrivacyCheckError(f"Unrecognised output table {name!r}")
        digest.update(f"TABLE:{name}\n".encode("utf-8"))
        for row in _fetch_all(con, f"SELECT * FROM out_{name}"):
            digest.update(json.dumps(list(row), default=str, ensure_ascii=False).encode("utf-8"))
            digest.update(b"\n")
    return digest.hexdigest()


def _check_and_record_release_history(
    history_path: Path,
    sites: list[str],
    first_month: str | None,
    last_month: str | None,
    output_fingerprint: str,
    allow_overlap: bool = False,
    allow_changed_reexport: bool = False,
) -> dict:
    """Enforce fixed non-overlapping export periods and refuse changed re-exports (fail closed)."""
    if not first_month or not last_month or not sites:
        raise PrivacyCheckError(
            "Export period window cannot be determined (missing or unparseable discharge dates or zero valid sites); "
            "refusing export to prevent unchecked differencing"
        )
    history_path = Path(history_path)
    history = json.loads(history_path.read_text(encoding="utf-8")) if history_path.exists() else []
    site_set = set(sites)
    status = "bypassed" if allow_overlap else "passed"

    same_window_entries = []
    for prev in history:
        prev_sites = set(prev.get("sites", []))
        if not (site_set & prev_sites):
            continue
        p_first, p_last = prev.get("first_month"), prev.get("last_month")
        if not p_first or not p_last:
            continue
        same_window = (p_first == first_month and p_last == last_month and prev_sites == site_set)
        overlaps = not (last_month < p_first or first_month > p_last)
        if same_window:
            same_window_entries.append(prev)
        elif overlaps and not allow_overlap:
            raise PrivacyCheckError(
                f"Overlapping export window ({first_month}..{last_month}) conflicts with prior release "
                f"({p_first}..{p_last}) recorded in {history_path}; export only fixed, non-overlapping periods "
                "(full quarters or years) to prevent differencing attacks"
            )

    if same_window_entries:
        prior_hashes = {e.get("output_fingerprint") for e in same_window_entries if e.get("output_fingerprint")}
        if output_fingerprint in prior_hashes:
            status = "reexport_identical"
        elif not allow_changed_reexport:
            raise PrivacyCheckError(
                f"Changed re-export of already-released window ({first_month}..{last_month}) blocked: "
                "subtracting the new release from the prior release would expose late-coded or corrected cases. "
                "Obtain DPO approval and pass --allow-changed-reexport for an audited correction release."
            )
        else:
            status = "dpo_approved_correction"

    entry = {
        "recorded_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "sites": sorted(site_set),
        "first_month": first_month,
        "last_month": last_month,
        "output_fingerprint": output_fingerprint,
        "policy": EXPORT_PERIOD_POLICY,
        "correction_release": status == "dpo_approved_correction",
    }
    if status != "reexport_identical":
        history_path.parent.mkdir(parents=True, exist_ok=True)
        history.append(entry)
        history_path.write_text(json.dumps(history, indent=2, ensure_ascii=False), encoding="utf-8")

    return {
        "policy": EXPORT_PERIOD_POLICY,
        "history_file": str(history_path),
        "window": f"{first_month}..{last_month}",
        "output_fingerprint": output_fingerprint,
        "history_entries": len(history),
        "overlap_check": status,
    }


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
        g_dept = f"UPPER(TRIM(g.{_ident(dept_col)}))" if dept_col in g_header else "'HA'"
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
        raw_rows, dedup_rows = _fetch_one(
            con, "SELECT (SELECT COUNT(*) FROM grouping_raw), (SELECT COUNT(*) FROM grouping)"
        )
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
                "drg_count": _fetch_one(con, "SELECT COUNT(*) FROM catalog_ha")[0],
                "beleg_file": beleg_catalog_csv.name,
                "beleg_sha256": sha256_file(beleg_catalog_csv),
                "beleg_drg_count": _fetch_one(con, "SELECT COUNT(*) FROM catalog_ba")[0],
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
                "drg_count": _fetch_one(con, "SELECT COUNT(*) FROM catalog_ha")[0],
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
    rows_read, invalid, out_of_scope, aggregated = _fetch_one(con, """
        SELECT COUNT(*),
               COUNT(*) FILTER (WHERE NOT is_valid),
               COUNT(*) FILTER (WHERE is_valid AND care_setting IS NULL),
               COUNT(*) FILTER (WHERE is_valid AND care_setting IS NOT NULL)
        FROM cases_typed
    """)
    ungrouped, invalid_drg, valued, ba_cases = _fetch_one(con, """
        SELECT COUNT(*) FILTER (WHERE drg_code = '*UNGROUPED*'),
               COUNT(*) FILTER (WHERE drg_code = '*INVALID*'),
               COUNT(*) FILTER (WHERE is_valued),
               COUNT(*) FILTER (WHERE dept_type = 'BA')
        FROM case_weights
    """)
    lg_missing, lg_invalid, lg_999 = _fetch_one(con, """
        SELECT COUNT(*) FILTER (WHERE service_group_code = '*MISSING*'),
               COUNT(*) FILTER (WHERE service_group_code = '*INVALID*'),
               COUNT(*) FILTER (WHERE service_group_code = 'LG999')
        FROM case_weights
    """)
    first, last = _fetch_one(con, "SELECT MIN(dis_date), MAX(dis_date) FROM case_weights")
    by_setting = dict(_fetch_all(con, "SELECT care_setting, COUNT(*) FROM case_weights GROUP BY 1 ORDER BY 1"))
    distinct_sites = [r[0] for r in _fetch_all(con, "SELECT DISTINCT site_id FROM case_weights ORDER BY 1")]

    return {
        "fall": {
            "file": fall_csv.name,
            "columns_read": read_cols,
            "columns_present_not_read": [c for c in header if c not in set(read_cols)],
        },
        "grouping": grouping_info,
        "catalog": catalog_info,
        "sites": distinct_sites,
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
    rows_total = _fetch_one(con, f"SELECT COUNT(*) FROM {src}")[0]
    rows_valid = _fetch_one(con, "SELECT COUNT(*) FROM out_site_lg_structure")[0]
    return {
        "file": lg_structure_csv.name,
        "sha256": sha256_file(lg_structure_csv),
        "rows_read": rows_total,
        "rows_valid": rows_valid,
    }


def _aggregate(con, k: int, has_catalog: bool, include_stay_buckets: bool = True) -> None:
    k_int = int(k)
    dom = float(DOMINANCE_MAX_SHARE)
    valued = "COUNT(*) FILTER (WHERE is_valued)" if has_catalog else "CAST(NULL AS BIGINT)"
    con.execute(f"""
        CREATE TEMP TABLE agg_lg AS
        SELECT site_id, CAST(YEAR(dis_date) AS INTEGER) AS data_year, service_group_code, care_setting,
               COUNT(*) AS n, {valued} AS n_valued,
               SUM(vbr_eff) AS sum_vbr, SUM(rdrg_eff) AS sum_rdrg,
               CAST(SUM(los) AS BIGINT) AS sum_los,
               SUM(icu_days) AS sum_icu,
               COUNT(*) FILTER (WHERE icu_days > 0) AS n_icu_pos,
               MAX(icu_days) AS max_icu,
               CAST(SUM(vent_hours) AS BIGINT) AS sum_vent,
               COUNT(*) FILTER (WHERE vent_hours > 0) AS n_vent_pos,
               MAX(vent_hours) AS max_vent
        FROM case_weights GROUP BY ALL
    """)
    con.execute(
        "CREATE TEMP TABLE lg_flagged AS "
        + _suppression("agg_lg", ["site_id", "data_year", "care_setting"], ["service_group_code"], k_int)
    )
    con.execute(f"""
        CREATE TEMP TABLE out_site_lg_year AS
        SELECT site_id, data_year, service_group_code, care_setting,
            CASE WHEN suppressed THEN NULL ELSE n END AS case_count,
            CASE WHEN suppressed THEN NULL ELSE n_valued END AS valued_case_count,
            CASE WHEN suppressed THEN NULL ELSE ROUND(sum_vbr, 4) END AS sum_vorhalte_br,
            CASE WHEN suppressed THEN NULL ELSE ROUND(sum_rdrg, 4) END AS sum_rdrg_br,
            CASE WHEN suppressed THEN NULL ELSE sum_los END AS sum_los_days,
            CASE WHEN suppressed
                   OR (sum_icu > 0 AND (n_icu_pos < {k_int} OR max_icu > {dom} * sum_icu))
                 THEN NULL ELSE ROUND(sum_icu, 2) END AS sum_icu_days,
            CASE WHEN suppressed
                   OR (sum_vent > 0 AND (n_vent_pos < {k_int} OR max_vent > {dom} * sum_vent))
                 THEN NULL ELSE sum_vent END AS sum_ventilation_hours,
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

    if include_stay_buckets:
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


def _privacy_checks(
    con,
    k: int,
    has_lg_structure: bool = False,
    include_stay_buckets: bool = True,
) -> dict:
    problems = []
    active_tables = {
        name: cols for name, cols in OUTPUT_COLUMNS.items()
        if include_stay_buckets or name != "site_stay_bucket"
    }
    for name, allowed in active_tables.items():
        if name not in _ALLOWED_OUTPUT_NAMES:
            raise PrivacyCheckError(f"Unrecognised output table {name!r}")
        actual = _columns(con, f"out_{name}")
        if actual != allowed:
            problems.append(f"{name}: columns {actual} differ from the allow-list")
    if has_lg_structure:
        actual = _columns(con, "out_site_lg_structure")
        if actual != OPTIONAL_OUTPUT_COLUMNS["site_lg_structure"]:
            problems.append(f"site_lg_structure: columns {actual} differ from the allow-list")

    sites, bad_sites = _fetch_one(con, f"""
        SELECT COUNT(DISTINCT site_id),
               COUNT(*) FILTER (WHERE NOT regexp_full_match(site_id, '{SITE_PATTERN}'))
        FROM out_site_lg_year
    """)
    if sites > MAX_SITES:
        problems.append(f"{sites} distinct sites exceed the limit of {MAX_SITES}; check the site column mapping")
    if bad_sites:
        problems.append(f"{bad_sites} rows have a site id that is not a 9-digit Standortnummer")

    cell_checks = [
        ("site_lg_year", "NOT is_suppressed"),
        ("site_lg_drg_year", "TRUE"),
        ("site_quarter", "NOT is_suppressed"),
    ]
    if include_stay_buckets:
        cell_checks.append(("site_stay_bucket", "NOT is_suppressed"))

    smallest = {}
    for name, where in cell_checks:
        value = _fetch_one(con, f"SELECT MIN(case_count) FROM out_{name} WHERE {where}")[0]
        smallest[name] = value
        if value is not None and value < k:
            problems.append(f"{name}: a published cell has {value} cases, below k={k}")

    part_checks = [
        ("lg_flagged", "site_id, data_year, care_setting"),
        ("drg_flagged", "site_id, data_year, service_group_code, care_setting"),
        ("q_flagged", "site_id, data_year, care_setting"),
    ]
    if include_stay_buckets:
        part_checks.append(("stay_flagged", "site_id, data_year, service_group_code, care_setting"))

    k_int = int(k)
    for table, group in part_checks:
        exposed = _fetch_one(con, f"""
            SELECT COUNT(*) FROM (
                SELECT {group}, SUM(CASE WHEN suppressed THEN n ELSE 0 END) AS s, SUM(n) AS total
                FROM {table} GROUP BY ALL
            ) WHERE s > 0 AND s < ? AND total >= ?
        """, [k_int, k_int])[0]
        if exposed:
            problems.append(f"{table}: {exposed} groups would expose suppressed cells by subtraction")

    unreconciled = _fetch_one(con, """
        SELECT COUNT(*) FROM out_site_lg_year l
        LEFT JOIN (
            SELECT site_id, data_year, service_group_code, care_setting, SUM(case_count) AS n
            FROM out_site_lg_drg_year GROUP BY ALL
        ) d USING (site_id, data_year, service_group_code, care_setting)
        WHERE NOT l.is_suppressed AND (d.n IS NULL OR d.n <> l.case_count)
    """)[0]
    if unreconciled:
        problems.append(f"{unreconciled} published LG cells do not reconcile with their DRG detail")

    if include_stay_buckets:
        stay_parent_leak = _fetch_one(con, """
            SELECT COUNT(*) FROM out_site_stay_bucket s
            JOIN out_site_lg_year l USING (site_id, data_year, service_group_code, care_setting)
            WHERE l.is_suppressed AND NOT s.is_suppressed
        """)[0]
        if stay_parent_leak:
            problems.append(f"{stay_parent_leak} stay_bucket rows published for a suppressed parent LG")

    dom_violations = _fetch_one(con, """
        SELECT COUNT(*) FROM out_site_lg_year o
        JOIN lg_flagged l USING (site_id, data_year, service_group_code, care_setting)
        WHERE NOT o.is_suppressed AND (
            (o.sum_icu_days IS NOT NULL AND l.sum_icu > 0 AND (l.n_icu_pos < ? OR l.max_icu > ? * l.sum_icu))
            OR (o.sum_ventilation_hours IS NOT NULL AND l.sum_vent > 0 AND (l.n_vent_pos < ? OR l.max_vent > ? * l.sum_vent))
        )
    """, [k_int, float(DOMINANCE_MAX_SHARE), k_int, float(DOMINANCE_MAX_SHARE)])[0]
    if dom_violations:
        problems.append(
            f"{dom_violations} published LG rows violate the (1, {int(DOMINANCE_MAX_SHARE * 100)}%) "
            "or >=k positive-case dominance rule on ICU/ventilation sums"
        )

    leaked = _fetch_one(con, """
        SELECT COUNT(*) FROM (SELECT DISTINCT case_key FROM cases_typed) c
        WHERE c.case_key IN (
            SELECT site_id FROM out_site_lg_year
            UNION SELECT service_group_code FROM out_site_lg_year
            UNION SELECT drg_code FROM out_site_lg_drg_year
        )
    """)[0]
    if leaked:
        problems.append(f"{leaked} case keys appear as values in the output")

    if problems:
        raise PrivacyCheckError("; ".join(problems))

    return {
        "k_threshold": k_int,
        "k_floor_enforced": MIN_K,
        "distinct_sites": sites,
        "max_sites_allowed": MAX_SITES,
        "smallest_published_cell": smallest,
        "secondary_suppression": "passed",
        "metric_dominance_rule": f"passed ((1, {int(DOMINANCE_MAX_SHARE * 100)}%) + >=k positive cases on sum_icu_days & sum_ventilation_hours)",
        "stay_bucket_parent_lock": "passed" if include_stay_buckets else "disabled_by_dpo_option",
        "drg_detail_reconciles_to_lg_totals": "passed",
        "case_keys_in_output": 0,
        "export_period_policy": EXPORT_PERIOD_POLICY,
    }


def _suppressed_share(con) -> float | None:
    suppressed_cases, total_cases = _fetch_one(
        con, "SELECT SUM(n) FILTER (WHERE suppressed), SUM(n) FROM lg_flagged"
    )
    return round((suppressed_cases or 0) / total_cases, 4) if total_cases else None


def protect_count(count, k: int):
    """A patient count fit for export: 0 stays 0, 1..k-1 becomes '<k', larger counts round to base 5."""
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
    k_int = int(k)
    for label, keys in DIAGNOSTIC_GRAINS.items():
        cells, small, cases, small_cases = _fetch_one(con, f"""
            SELECT COUNT(*), COUNT(*) FILTER (WHERE n < ?), SUM(n), SUM(n) FILTER (WHERE n < ?)
            FROM (SELECT COUNT(*) AS n FROM case_weights GROUP BY {keys})
        """, [k_int, k_int])
        result[label] = {
            "cells": cells,
            "cells_below_k": round(small / cells, 4) if cells else None,
            "cases_in_cells_below_k": round((small_cases or 0) / cases, 4) if cases else None,
        }
    return result


def _write_outputs(
    con,
    out_dir: Path,
    audit_csv: bool,
    has_lg_structure: bool = False,
    include_stay_buckets: bool = True,
) -> dict:
    tables = {
        name: cols for name, cols in OUTPUT_COLUMNS.items()
        if include_stay_buckets or name != "site_stay_bucket"
    }
    if has_lg_structure:
        tables.update(OPTIONAL_OUTPUT_COLUMNS)
    written = {}
    for name, columns in tables.items():
        if name not in _ALLOWED_OUTPUT_NAMES:
            raise PrivacyCheckError(f"Unrecognised output table {name!r}")
        parquet = out_dir / f"{name}.parquet"
        con.execute(f"COPY out_{name} TO {_q(parquet.as_posix())} (FORMAT PARQUET)")
        entry = {
            "file": parquet.name,
            "rows": _fetch_one(con, f"SELECT COUNT(*) FROM out_{name}")[0],
            "sha256": sha256_file(parquet),
        }
        if "is_suppressed" in columns:
            entry["suppressed_rows"] = _fetch_one(
                con, f"SELECT COUNT(*) FROM out_{name} WHERE is_suppressed"
            )[0]
        if audit_csv:
            csv_path = out_dir / f"{name}.csv"
            con.execute(f"COPY out_{name} TO {_q(csv_path.as_posix())} (HEADER, DELIMITER ';')")
            entry["audit_csv"] = csv_path.name
            entry["audit_csv_sha256"] = sha256_file(csv_path)
        written[name] = entry
    return written


@dataclass
class CollectorRun:
    manifest: dict
    local_audit: dict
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
    include_stay_buckets: bool = True,
    allow_overlapping_period: bool = False,
    history_path: Path | None = None,
    allow_changed_reexport: bool = False,
) -> CollectorRun:
    """Aggregate one § 21 case file into k-anonymised tables strictly inside the hospital network."""
    if int(k) < MIN_K:
        raise ValueError(f"k must be at least {MIN_K} (got {k}); lower thresholds risk patient re-identification")
    k = int(k)
    mapping = load_mapping(mapping_path)
    out_dir = Path(out_dir)
    local_dir = Path(local_dir) if local_dir else out_dir.with_name(out_dir.name + "_local")
    resolved_history = Path(history_path) if history_path is not None else default_history_path()
    _validate_directories(out_dir, local_dir, resolved_history)
    out_dir.mkdir(parents=True, exist_ok=True)
    local_dir.mkdir(parents=True, exist_ok=True)

    spill_dir = local_dir / ".duckdb_tmp"
    if spill_dir.exists():
        shutil.rmtree(spill_dir, ignore_errors=True)
    spill_dir.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        os.chmod(spill_dir, 0o700)

    con = duckdb.connect(":memory:", config={"temp_directory": str(spill_dir)})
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
        _aggregate(con, k, has_catalog=catalog_csv is not None, include_stay_buckets=include_stay_buckets)
        checks = _privacy_checks(
            con, k, has_lg_structure=lg_struct_info is not None, include_stay_buckets=include_stay_buckets
        )
        out_fp = _output_fingerprint(
            con, include_stay_buckets=include_stay_buckets, has_lg_structure=lg_struct_info is not None
        )
        period_check = _check_and_record_release_history(
            resolved_history,
            inputs["sites"],
            inputs["row_accounting"]["discharge_month_first"],
            inputs["row_accounting"]["discharge_month_last"],
            output_fingerprint=out_fp,
            allow_overlap=allow_overlapping_period,
            allow_changed_reexport=allow_changed_reexport,
        )
        checks["release_period_check"] = period_check["overlap_check"]
        checks["output_fingerprint"] = out_fp
        diagnostics = _grain_diagnostics(con, k)
        suppressed_share = _suppressed_share(con)
        outputs = _write_outputs(
            con, out_dir, audit_csv, has_lg_structure=lg_struct_info is not None,
            include_stay_buckets=include_stay_buckets,
        )
    finally:
        con.close()
        shutil.rmtree(spill_dir, ignore_errors=True)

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
        "release_period": period_check,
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
    parser.add_argument("--catalog", type=Path, help="cleaned InEK HA catalog CSV (vektor-catalog output)")
    parser.add_argument("--beleg-catalog", type=Path, help="optional cleaned InEK BA catalog CSV")
    parser.add_argument("--lg-structure", type=Path, help="optional § 21 Krankenhausstruktur_Leistungsgruppen.csv")
    parser.add_argument("--mapping", type=Path, help="column mapping JSON (default: § 21 spec of 27.11.2026)")
    parser.add_argument("--out", type=Path, default=Path("vektor_out"), help="output folder")
    parser.add_argument("--k", type=int, default=DEFAULT_K, help=f"minimum cases per published cell (min {MIN_K})")
    parser.add_argument("--audit-csv", action="store_true", help="also write each output as CSV for review")
    parser.add_argument("--no-stay-buckets", action="store_true", help="omit site_stay_bucket output (DPO option)")
    parser.add_argument("--local-dir", type=Path, help="folder for local_audit.json (default: '<out>_local')")
    parser.add_argument(
        "--history", type=Path, default=None,
        help="installation-level release_history.json path (default: OS state folder, independent of --out)",
    )
    parser.add_argument(
        "--allow-changed-reexport", action="store_true",
        help="DPO-approved correction release for an already-released period window",
    )
    args = parser.parse_args(argv)

    run = run_collector(
        args.fall, args.out, args.grouping, args.catalog, args.mapping, args.k, args.audit_csv, args.local_dir,
        beleg_catalog_csv=args.beleg_catalog, lg_structure_csv=args.lg_structure,
        include_stay_buckets=not args.no_stay_buckets,
        history_path=args.history,
        allow_changed_reexport=args.allow_changed_reexport,
    )
    acc = run.local_audit["row_accounting"]
    print(f"read {acc['rows_read']} rows, aggregated {acc['rows_aggregated']}, invalid {acc['rows_invalid']}")
    for entry in run.manifest["outputs"].values():
        print(f"  {entry['file']}: {entry['rows']} rows  sha256 {entry['sha256'][:16]}...")
    print(f"export folder (may leave the hospital): {run.out_dir}")
    print(f"local audit (stays inside): {run.local_dir / 'local_audit.json'}")
    print("To render a DPO review memo from manifest.json outside edge/, run: vektor-dpo-memo --manifest <out>/manifest.json")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
