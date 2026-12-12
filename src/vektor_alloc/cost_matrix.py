"""InEK aG-DRG-Report-Browser cost matrix loader and two-tier unit economics builder.

Stays strictly on the aG-DRG cost base (ex-Pflegebudget): bedside nursing (KAG 2 on general and
ICU wards) is funded separately at actual cost under § 17b Abs. 4 KHG and is already stripped from
aG-DRG weights. Variable material costs cover InEK Kostenartengruppen 4a, 4b, 5, 6a, 6b and 6c.

Resolution order per (site_id, service_group_code):
  Tier 1  Client cost accounting (fact_site_resources) when populated for the unit.
  Tier 2  Case-mix-weighted InEK DRG norm-cost estimate (`TIER2_INEK_NORM_ESTIMATE`) using
          fact_site_service_drg_year. Without Tier 1, every site receives identical per-DRG norm
          costs, so cross-site differences reflect only case mix and assumed fixed costs.
When both exist, build_unit_economics() also computes a Cost Efficiency Index (actual / norm).

Licensing notice (see DATA_LICENSES.md):
  Commercial SaaS redistribution of derived InEK Report-Browser tables has not yet been cleared
  with InEK GmbH. Until legal review completes, client engagements must use Bring-Your-Own-Export
  (client supplies its own downloaded Report-Browser file via `--cost-matrix`).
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



# Relational InEK Report-Browser cost CSVs (RepBrDrg_HA_26_Kosten.csv / RepBrDrg_BA_26_Kosten.csv):
# IO_DRG;IO_BereichNr;IO_KArt1;IO_KArt2;IO_KArt3;IO_KArt4a;IO_KArt4b;IO_KArt5;IO_KArt6a;IO_KArt6b;IO_KArt6c;IO_KArt7;IO_KArt8;IO_Summe
_RELATIONAL_KAG_MAP = {
    "IO_KArt1": "kag_1",
    "IO_KArt3": "kag_3",
    "IO_KArt4a": "kag_4a",
    "IO_KArt4b": "kag_4b",
    "IO_KArt5": "kag_5",
    "IO_KArt6a": "kag_6a",
    "IO_KArt6b": "kag_6b",
    "IO_KArt6c": "kag_6c",
    "IO_KArt7": "kag_7",
    "IO_KArt8": "kag_8",
}
OP_BEREICH_NR = 4  # RepBrDrg_26_Kostenbereich.csv: 4 -> 04. OP-Bereich


def _read_relational_report_browser_csv(path: Path, inflation_factor: float = 1.0) -> pd.DataFrame:
    """Aggregate InEK relational RepBrDrg_*_Kosten.csv (DRG x Kostenbereich) to one row per DRG.

    In InEK's aG-DRG Report-Browser, bedside nursing (IO_KArt2 in Bereich 1 Normalstation &
    Bereich 2 Intensivstation) is already 0,00 because Pflegebudget is funded separately.
    We sum KAG 1, 3, 4a-6c, 7, 8 across all 13 Kostenbereiche and extract Bereich 4 (04. OP-Bereich)
    IO_Summe as `kst_op_eur`.
    """
    df = pd.read_csv(path, sep=";", encoding="utf-8-sig", dtype=str)
    df.columns = [c.strip() for c in df.columns]
    df["drg_code"] = df["IO_DRG"].astype(str).str.strip().str.upper()
    df = df[df["drg_code"].str.match(DRG_RE)].copy()
    if df.empty:
        raise ValueError(f"No valid DRG rows found in relational cost file {path.name}")

    df["bereich_nr"] = pd.to_numeric(df["IO_BereichNr"].astype(str).str.strip(), errors="coerce")
    for raw_col, canon_col in _RELATIONAL_KAG_MAP.items():
        if raw_col in df.columns:
            df[canon_col] = df[raw_col].map(_num) * inflation_factor
        else:
            df[canon_col] = 0.0

    sum_col = df["IO_Summe"].map(_num) * inflation_factor if "IO_Summe" in df.columns else 0.0
    df["kst_op_eur"] = np.where(df["bereich_nr"] == OP_BEREICH_NR, sum_col, 0.0)

    agg_cols = list(_RELATIONAL_KAG_MAP.values()) + ["kst_op_eur"]
    out = df.groupby("drg_code", as_index=False)[agg_cols].sum()
    out["var_material_eur"] = out[[f"kag_{k}" for k in VAR_MATERIAL_KAGS]].sum(axis=1)
    out["infra_eur"] = out["kag_7"] + out["kag_8"]
    out["norm_ex_pflege_eur"] = out["kag_1"] + out["kag_3"] + out["var_material_eur"] + out["infra_eur"]
    return out[NORM_COLUMNS].sort_values("drg_code", ignore_index=True)


def find_report_browser_cost_file(folder: Path, department: str = "HA") -> Path | None:
    """Locate the newest InEK relational RepBrDrg_<HA|BA>_<YY>_Kosten.csv under `folder`."""
    dept = department.upper()
    if dept not in {"HA", "BA"}:
        raise ValueError(f"department must be 'HA' or 'BA', got {department!r}")
    pattern = re.compile(rf"^RepBrDrg_{dept}_(\d{{2}})_Kosten\.csv$", re.IGNORECASE)
    found: list[tuple[int, Path]] = []
    for path in Path(folder).rglob("*.csv"):
        m = pattern.match(path.name)
        if m:
            found.append((int(m.group(1)), path))
    if not found:
        return None
    found.sort(key=lambda item: (item[0], item[1].as_posix()), reverse=True)
    return found[0][1]


def read_cost_matrix(
    path: Path,
    sheet: str | int = 0,
    inflation_factor: float | None = None,
    cost_year: int | None = None,
) -> pd.DataFrame:
    """Read an InEK cost matrix (relational RepBrDrg_*_Kosten.csv OR flat .xlsx/.csv) into norm columns.

    inflation_factor: REQUIRED positive float scaling calculation-year Euros to target-year Euros
        (pass 1.0 explicitly for unindexed matrix-year values, or derive via kag_inflation_index()).
    cost_year: optional calculation data year (e.g. 2024) stored in `df.attrs['cost_year']`.
    """
    if inflation_factor is None:
        raise ValueError(
            "inflation_factor is required on read_cost_matrix() so historical InEK calculation costs "
            "(e.g. 2024) are never silently mixed with 2027 revenue. Pass inflation_factor=1.0 explicitly "
            "for raw matrix-year euros, or derive an escalation factor via kag_inflation_index()."
        )
    inflation_factor = float(inflation_factor)
    if inflation_factor <= 0:
        raise ValueError(f"inflation_factor must be positive, got {inflation_factor}")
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
        first_line = path.read_text(encoding="utf-8-sig", errors="replace").splitlines()[0]
        if "IO_DRG" in first_line and "IO_BereichNr" in first_line:
            out = _read_relational_report_browser_csv(path, inflation_factor=inflation_factor)
            out.attrs["inflation_factor"] = inflation_factor
            out.attrs["cost_year"] = cost_year
            return out
        raw_df = pd.read_csv(path, sep=None, engine="python", header=None, dtype=str, encoding="utf-8-sig")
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
    out = pd.DataFrame(records, columns=NORM_COLUMNS).drop_duplicates("drg_code", keep="first").reset_index(drop=True)
    out.attrs["inflation_factor"] = inflation_factor
    out.attrs["cost_year"] = cost_year
    return out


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
    merged["cost_source"] = np.where(has_actual_var, "TIER1_CLIENT_ACTUAL", "TIER2_INEK_NORM_ESTIMATE")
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
