"""InEK aG-DRG-Report-Browser cost matrix loader and two-tier unit economics builder.

Stays strictly on the aG-DRG cost base (ex-Pflegebudget): bedside nursing (KAG 2 on general and
ICU wards) is funded separately at actual cost under § 17b Abs. 4 KHG and is already stripped from
aG-DRG weights. Variable material costs cover InEK Kostenartengruppen 4a, 4b, 5, 6a, 6b and 6c.

Resolution order per (site_id, service_group_code):
  Tier 1  Client cost accounting (fact_site_resources) when populated for the unit.
  Tier 2  Case-mix-weighted InEK DRG norm costs using fact_site_service_drg_year.
When both exist, build_unit_economics() also computes a Cost Efficiency Index (actual / norm).
"""

from __future__ import annotations

import re
from pathlib import Path

import numpy as np
import pandas as pd

DRG_RE = re.compile(r"^[A-Z0-9][0-9]{2}[A-Z]$")

# Standard InEK KAG codes on the aG-DRG cost base (KAG 2 bedside nursing excluded by design).
VAR_MATERIAL_KAGS = ("4a", "4b", "5", "6a", "6b", "6c")
DEFAULT_EUR_PER_OR_MINUTE = 14.0  # InEK Cost Center 4 (OP-Bereich) proxy when actual OR mins missing

# Flexible header matching for InEK DatenBrowser / Report-Browser Excel & CSV exports.
_COL_PATTERNS = {
    "drg_code": re.compile(r"^(drg|a?g-?drg)$", re.IGNORECASE),
    "kag_1": re.compile(r"^(kag[\s_-]*1|1\b.*ärzt|ärztlicher\s+dienst)", re.IGNORECASE),
    "kag_3": re.compile(r"^(kag[\s_-]*3|3\b.*med.*techn|funktionsdienst)", re.IGNORECASE),
    "kag_4a": re.compile(r"^(kag[\s_-]*4a|4a\b|arzneimittel\s*\(4a\))", re.IGNORECASE),
    "kag_4b": re.compile(r"^(kag[\s_-]*4b|4b\b|arzneimittel\s*\(4b\))", re.IGNORECASE),
    "kag_5": re.compile(r"^(kag[\s_-]*5|5\b.*implantat)", re.IGNORECASE),
    "kag_6a": re.compile(r"^(kag[\s_-]*6a|6a\b)", re.IGNORECASE),
    "kag_6b": re.compile(r"^(kag[\s_-]*6b|6b\b)", re.IGNORECASE),
    "kag_6c": re.compile(r"^(kag[\s_-]*6c|6c\b|fremdleistung)", re.IGNORECASE),
    "kag_7": re.compile(r"^(kag[\s_-]*7|7\b.*med.*infra)", re.IGNORECASE),
    "kag_8": re.compile(r"^(kag[\s_-]*8|8\b.*nicht.*med.*infra)", re.IGNORECASE),
    "kst_op_eur": re.compile(r"^(kst[\s_-]*4|op[\s_-]*bereich|4\s+op)", re.IGNORECASE),
}

NORM_COLUMNS = [
    "drg_code", "kag_1", "kag_3", "kag_4a", "kag_4b", "kag_5", "kag_6a", "kag_6b", "kag_6c",
    "kag_7", "kag_8", "kst_op_eur", "var_material_eur", "infra_eur", "norm_ex_pflege_eur",
]

CEI_COLUMNS = [
    "site_id", "service_group_code", "cases", "act_var_per_case", "norm_var_per_case",
    "var_cost_efficiency_index", "var_cost_gap_eur", "norm_coverage",
]


def _num(value) -> float:
    if value is None or (isinstance(value, float) and np.isnan(value)):
        return 0.0
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip().replace("\xa0", "").replace(" ", "").replace("€", "")
    if text in {"", "-", "–", "k.A."}:
        return 0.0
    if "," in text:
        text = text.replace(".", "").replace(",", ".")
    return float(text)


def _detect_header_row(rows: list[tuple]) -> tuple[int, dict[str, int]]:
    for idx, row in enumerate(rows[:30]):
        found: dict[str, int] = {}
        for col_i, cell in enumerate(row):
            label = " ".join(str(cell or "").split())
            for key, pattern in _COL_PATTERNS.items():
                if key not in found and pattern.search(label):
                    found[key] = col_i
        if "drg_code" in found and any(k in found for k in ("kag_4a", "kag_5", "kag_6a")):
            return idx, found
    raise ValueError("Could not locate DRG and InEK KAG columns in the first 30 rows of the export")


def read_cost_matrix(path: Path, sheet: str | int = 0, inflation_factor: float = 1.0) -> pd.DataFrame:
    """Read a DRG-level InEK cost matrix (.xlsx or .csv) into canonical norm-cost columns.

    inflation_factor: scales 2024 Report-Browser Euros to target-year Euros (e.g. 2027).
    """
    path = Path(path)
    if path.suffix.lower() in {".xlsx", ".xlsm"}:
        from openpyxl import load_workbook

        wb = load_workbook(str(path), read_only=True, data_only=True)
        try:
            ws = wb[sheet] if isinstance(sheet, str) else wb.worksheets[sheet]
            raw_rows = list(ws.iter_rows(values_only=True))
        finally:
            wb.close()
    else:
        raw_df = pd.read_csv(path, sep=None, engine="python", header=None, dtype=str)
        raw_rows = [tuple(r) for r in raw_df.itertuples(index=False, name=None)]

    header_idx, col_map = _detect_header_row(raw_rows)
    records = []
    for row in raw_rows[header_idx + 1:]:
        drg = str(row[col_map["drg_code"]] or "").strip().upper()
        if not DRG_RE.match(drg):
            continue
        rec = {"drg_code": drg}
        for key in ("kag_1", "kag_3", "kag_4a", "kag_4b", "kag_5", "kag_6a", "kag_6b", "kag_6c",
                    "kag_7", "kag_8", "kst_op_eur"):
            val = _num(row[col_map[key]]) if key in col_map and col_map[key] < len(row) else 0.0
            rec[key] = val * inflation_factor
        rec["var_material_eur"] = sum(rec[f"kag_{k}"] for k in VAR_MATERIAL_KAGS)
        rec["infra_eur"] = rec["kag_7"] + rec["kag_8"]
        rec["norm_ex_pflege_eur"] = rec["kag_1"] + rec["kag_3"] + rec["var_material_eur"] + rec["infra_eur"]
        records.append(rec)

    if not records:
        raise ValueError(f"No valid DRG rows found in {path.name}")
    return pd.DataFrame(records, columns=NORM_COLUMNS).drop_duplicates("drg_code", keep="first").reset_index(drop=True)


def kag_inflation_index(older: pd.DataFrame, newer: pd.DataFrame) -> dict[str, float]:
    """1-year empirical cost inflation ratios between two consecutive Report-Browser matrices."""
    joined = older.merge(newer, on="drg_code", suffixes=("_old", "_new"))
    ratios = {}
    for col in ("kag_1", "kag_3", "var_material_eur", "infra_eur", "norm_ex_pflege_eur"):
        old_sum = float(joined[f"{col}_old"].sum())
        new_sum = float(joined[f"{col}_new"].sum())
        ratios[col] = round(new_sum / old_sum, 4) if old_sum > 0 else 1.0
    return ratios


def build_unit_economics(
    service_lg_year: pd.DataFrame,
    service_drg_year: pd.DataFrame,
    cost_matrix: pd.DataFrame | None = None,
    site_resources: pd.DataFrame | None = None,
    kag3_variable_share: float = 0.50,
    lg_infra_avoidable_share: float = 0.35,
    eur_per_or_minute: float = DEFAULT_EUR_PER_OR_MINUTE,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Build consolidation.optimise() economics table + Cost Efficiency Index (CEI) audit table.

    service_lg_year:  fact_site_service_year rows (INPATIENT, unsuppressed)
    service_drg_year: fact_site_service_drg_year rows (INPATIENT)
    cost_matrix:      output of read_cost_matrix() (Tier 2 benchmark)
    site_resources:   fact_site_resources rows (Tier 1 client actuals)
    """
    lg = service_lg_year[
        (service_lg_year["care_setting"] == "INPATIENT")
        & ~service_lg_year["is_suppressed"]
        & (pd.to_numeric(service_lg_year["valued_case_count"], errors="coerce").fillna(0) > 0)
    ].copy()
    lg["cases"] = lg["case_count"].astype(float)
    lg["valued_cases"] = lg["valued_case_count"].astype(float)
    # Match warehouse.client_units() denominators exactly:
    # rDRG per case over valued cases, LOS per case over all inpatient cases.
    lg["rdrg_per_case"] = lg["sum_rdrg_br"].astype(float) / lg["valued_cases"]
    lg["los_days"] = lg["sum_los_days"].astype(float) / lg["cases"]

    norm_lg = pd.DataFrame(columns=[
        "site_id", "service_group_code", "norm_var_per_case", "norm_infra_eur",
        "norm_or_minutes_per_case", "norm_coverage",
    ])
    if cost_matrix is not None and len(service_drg_year):
        drg = service_drg_year[service_drg_year["care_setting"] == "INPATIENT"].merge(
            cost_matrix, on="drg_code", how="left"
        )
        matched = drg["norm_ex_pflege_eur"].notna()
        drg["matched_cases"] = np.where(matched, drg["case_count"].astype(float), 0.0)
        drg["var_case"] = drg["var_material_eur"] + kag3_variable_share * drg["kag_3"]
        drg["w_var"] = drg["matched_cases"] * drg["var_case"].fillna(0.0)
        drg["w_infra"] = drg["matched_cases"] * drg["infra_eur"].fillna(0.0)
        drg["w_op"] = drg["matched_cases"] * drg["kst_op_eur"].fillna(0.0)
        grp = drg.groupby(["site_id", "service_group_code"], as_index=False).agg(
            total_cases=("case_count", "sum"),
            matched_cases=("matched_cases", "sum"),
            w_var=("w_var", "sum"),
            w_infra=("w_infra", "sum"),
            w_op=("w_op", "sum"),
        )
        mc = grp["matched_cases"].replace(0.0, np.nan)
        grp["norm_var_per_case"] = grp["w_var"] / mc
        # Scale matched infra to all cases in the LG (handles *OTHER* rolled-up DRGs)
        grp["norm_infra_eur"] = (grp["w_infra"] / mc) * grp["total_cases"]
        grp["norm_or_minutes_per_case"] = (grp["w_op"] / mc) / eur_per_or_minute
        grp["norm_coverage"] = grp["matched_cases"] / grp["total_cases"].replace(0.0, np.nan)
        norm_lg = grp[[
            "site_id", "service_group_code", "norm_var_per_case", "norm_infra_eur",
            "norm_or_minutes_per_case", "norm_coverage",
        ]]

    merged = lg[["site_id", "service_group_code", "cases", "rdrg_per_case", "los_days"]].merge(
        norm_lg, on=["site_id", "service_group_code"], how="left"
    )

    if site_resources is not None and len(site_resources):
        res = site_resources[site_resources["service_group_code"] != "SITE_OVERHEAD"].copy()
        for col in ("cost_pharma_eur", "cost_implants_eur", "cost_med_supplies_eur",
                    "cost_ext_services_eur", "cost_infra_eur", "or_minutes_used"):
            if col not in res.columns:
                res[col] = np.nan
        res["act_var_total"] = (
            pd.to_numeric(res["cost_pharma_eur"], errors="coerce").fillna(0.0)
            + pd.to_numeric(res["cost_implants_eur"], errors="coerce").fillna(0.0)
            + pd.to_numeric(res["cost_med_supplies_eur"], errors="coerce").fillna(0.0)
            + pd.to_numeric(res["cost_ext_services_eur"], errors="coerce").fillna(0.0)
        )
        merged = merged.merge(
            res[["site_id", "service_group_code", "act_var_total", "cost_infra_eur", "or_minutes_used"]],
            on=["site_id", "service_group_code"],
            how="left",
        )
        merged["act_var_per_case"] = np.where(
            merged["act_var_total"].fillna(0.0) > 0, merged["act_var_total"] / merged["cases"], np.nan
        )
        merged["act_or_minutes_per_case"] = np.where(
            pd.to_numeric(merged["or_minutes_used"], errors="coerce").fillna(0.0) > 0,
            pd.to_numeric(merged["or_minutes_used"], errors="coerce") / merged["cases"],
            np.nan,
        )
    else:
        merged["act_var_per_case"] = np.nan
        merged["cost_infra_eur"] = np.nan
        merged["act_or_minutes_per_case"] = np.nan

    has_actual_var = merged["act_var_per_case"].notna()
    merged["cost_source"] = np.where(has_actual_var, "TIER1_CLIENT_ACTUAL", "TIER2_INEK_NORM")
    merged["var_cost_per_case"] = merged["act_var_per_case"].fillna(merged["norm_var_per_case"])
    merged["other_fixed_eur"] = (
        pd.to_numeric(merged["cost_infra_eur"], errors="coerce").fillna(merged["norm_infra_eur"]).fillna(0.0)
        * lg_infra_avoidable_share
    )
    merged["or_minutes_per_case"] = (
        merged["act_or_minutes_per_case"].fillna(merged["norm_or_minutes_per_case"]).fillna(0.0)
    )

    economics = merged[[
        "site_id", "service_group_code", "rdrg_per_case", "los_days",
        "var_cost_per_case", "other_fixed_eur", "or_minutes_per_case", "cost_source",
    ]].reset_index(drop=True)

    cei = merged[merged["act_var_per_case"].notna() & merged["norm_var_per_case"].notna()].copy()
    if len(cei):
        cei["var_cost_efficiency_index"] = cei["act_var_per_case"] / cei["norm_var_per_case"]
        cei["var_cost_gap_eur"] = (cei["act_var_per_case"] - cei["norm_var_per_case"]) * cei["cases"]
        cei = cei[CEI_COLUMNS].sort_values("var_cost_gap_eur", ascending=False, ignore_index=True)
    else:
        cei = pd.DataFrame(columns=CEI_COLUMNS)

    return economics, cei
