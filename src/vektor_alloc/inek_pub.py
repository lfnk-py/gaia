"""InEK post-Feb-28 per-Träger Vorhaltevolumen harvester and BW hospital directory loader.

After 28.02.2027, InEK publishes 2027 Vorhaltevolumen per Träger and Leistungsgruppe for every
Sprinter Bundesland (13 of 16 states including Baden-Württemberg that report LG assignments by
31.12.2026). This module converts that official workbook/CSV directly into the three German
cartridge tables (`ref_lg_assignment`, `ref_site_lg_basis`, `ref_land_lg_volume`), replacing
noisy G-BA proxies with exact statutory competitor market shares.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd

LG_RE = re.compile(r"^LG\d{3}$", re.IGNORECASE)
SITE_RE = re.compile(r"^\d{9}$")

_PUB_COL_PATTERNS = {
    "land": re.compile(r"^(land|bundesland)$", re.IGNORECASE),
    "site_id": re.compile(r"^(standortnummer|standort[-_\s]*id|site_id)$", re.IGNORECASE),
    "site_name": re.compile(r"^(standortname|krankenhaus|krankenhausname|site_name)$", re.IGNORECASE),
    "operator": re.compile(r"^(träger|traeger|krankenhausträger|group_id|operator)$", re.IGNORECASE),
    "service_group_code": re.compile(r"^(leistungsgruppe|lg|lg[-_\s]*code|service_group_code)$", re.IGNORECASE),
    "assigned": re.compile(r"^(zugewiesen|zuweisung|assigned)$", re.IGNORECASE),
    "case_count": re.compile(r"^(fallzahl|fälle|basis[-_\s]*fallzahl|case_count)$", re.IGNORECASE),
    "plan_cases": re.compile(r"^(planfallzahl|plan[-_\s]*fälle|plan_cases)$", re.IGNORECASE),
    "vorhaltevolumen_br": re.compile(r"^(vorhaltevolumen|vbr|vorhalte[-_\s]*br|sum_vorhalte_br)$", re.IGNORECASE),
}

LAND_NAME_TO_ISO = {
    "baden-württemberg": "DE-BW",
    "baden-wuerttemberg": "DE-BW",
    "bw": "DE-BW",
    "bayern": "DE-BY",
    "berlin": "DE-BE",
    "brandenburg": "DE-BB",
    "bremen": "DE-HB",
    "hamburg": "DE-HH",
    "hessen": "DE-HE",
    "mecklenburg-vorpommern": "DE-MV",
    "niedersachsen": "DE-NI",
    "nordrhein-westfalen": "DE-NW",
    "nrw": "DE-NW",
    "rheinland-pfalz": "DE-RP",
    "saarland": "DE-SL",
    "sachsen": "DE-SN",
    "sachsen-anhalt": "DE-ST",
    "schleswig-holstein": "DE-SH",
    "thüringen": "DE-TH",
    "thueringen": "DE-TH",
}


@dataclass
class InekPublicationFrames:
    sites: pd.DataFrame         # dim_site-compatible external/operator directory
    assignments: pd.DataFrame   # ref_lg_assignment
    site_basis: pd.DataFrame    # ref_site_lg_basis
    land_volumes: pd.DataFrame  # ref_land_lg_volume


def _norm_land(value: str | None, default_land: str) -> str:
    if not value:
        return default_land
    text = str(value).strip()
    if text.upper().startswith("DE-") and len(text) == 5:
        return text.upper()
    return LAND_NAME_TO_ISO.get(text.lower(), default_land)


def _norm_lg(value: str | None) -> str | None:
    if value is None:
        return None
    text = str(value).strip().upper()
    if LG_RE.match(text):
        return text
    digits = re.match(r"^(?:LG)?\s*(\d{1,3})", text)
    if digits:
        return f"LG{int(digits.group(1)):03d}"
    return None


def _num(value) -> float:
    if value is None or (isinstance(value, float) and np.isnan(value)):
        return np.nan
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip().replace("\xa0", "").replace(" ", "")
    if text in {"", "-", "–", "k.A."}:
        return np.nan
    if "," in text:
        text = text.replace(".", "").replace(",", ".")
    return float(text)


def _read_tabular(path: Path, sheet: str | int = 0) -> list[tuple]:
    path = Path(path)
    if path.suffix.lower() in {".xlsx", ".xlsm"}:
        from openpyxl import load_workbook

        wb = load_workbook(str(path), read_only=True, data_only=True)
        try:
            ws = wb[sheet] if isinstance(sheet, str) else wb.worksheets[sheet]
            return list(ws.iter_rows(values_only=True))
        finally:
            wb.close()
    raw = pd.read_csv(path, sep=None, engine="python", header=None, dtype=str)
    return [tuple(r) for r in raw.itertuples(index=False, name=None)]


def _detect_columns(rows: list[tuple]) -> tuple[int, dict[str, int]]:
    for idx, row in enumerate(rows[:25]):
        found: dict[str, int] = {}
        for col_i, cell in enumerate(row):
            label = " ".join(str(cell or "").split())
            for key, pattern in _PUB_COL_PATTERNS.items():
                if key not in found and pattern.search(label):
                    found[key] = col_i
        if "site_id" in found and "service_group_code" in found and (
            "vorhaltevolumen_br" in found or "case_count" in found
        ):
            return idx, found
    raise ValueError("Could not detect InEK publication headers (need Standortnummer, Leistungsgruppe, Vorhaltevolumen/Fallzahl)")


def read_inek_publication(
    path: Path,
    target_year: int = 2027,
    basis_data_year: int = 2025,
    pot_basis_year: int = 2024,
    default_land: str = "DE-BW",
    land_filter: str | None = None,
    client_site_ids: set[str] | None = None,
    sheet: str | int = 0,
    source: str = "INEK_PUBLICATION",
) -> InekPublicationFrames:
    """Parse an InEK post-Feb-28 per-Träger/site Vorhaltevolumen file into warehouse frames."""
    rows = _read_tabular(path, sheet=sheet)
    header_idx, col_map = _detect_columns(rows)
    client_ids = set(client_site_ids or ())

    parsed = []
    for row in rows[header_idx + 1:]:
        site_raw = str(row[col_map["site_id"]] or "").strip() if col_map["site_id"] < len(row) else ""
        if not SITE_RE.match(site_raw):
            continue
        lg = _norm_lg(row[col_map["service_group_code"]] if col_map["service_group_code"] < len(row) else None)
        if not lg:
            continue
        land = _norm_land(row[col_map["land"]] if "land" in col_map and col_map["land"] < len(row) else None, default_land)
        if land_filter and land != land_filter:
            continue
        assigned_raw = row[col_map["assigned"]] if "assigned" in col_map and col_map["assigned"] < len(row) else True
        assigned = (
            bool(assigned_raw)
            if isinstance(assigned_raw, bool)
            else str(assigned_raw).strip().lower() not in {"0", "false", "nein", "n", "no"}
        )
        vbr = _num(row[col_map["vorhaltevolumen_br"]]) if "vorhaltevolumen_br" in col_map and col_map["vorhaltevolumen_br"] < len(row) else np.nan
        cases = _num(row[col_map["case_count"]]) if "case_count" in col_map and col_map["case_count"] < len(row) else np.nan
        plan = _num(row[col_map["plan_cases"]]) if "plan_cases" in col_map and col_map["plan_cases"] < len(row) else np.nan
        name = str(row[col_map["site_name"]] or "").strip() if "site_name" in col_map and col_map["site_name"] < len(row) else f"Standort {site_raw}"
        op = str(row[col_map["operator"]] or "").strip() if "operator" in col_map and col_map["operator"] < len(row) else f"TRAEGER-{site_raw[-4:]}"
        parsed.append({
            "land": land,
            "site_id": site_raw,
            "site_name": name or f"Standort {site_raw}",
            "group_id": op or f"TRAEGER-{site_raw[-4:]}",
            "is_client": site_raw in client_ids,
            "service_group_code": lg,
            "assigned": assigned,
            "case_count": cases,
            "plan_cases": plan,
            "sum_vorhalte_br": vbr,
        })

    if not parsed:
        raise ValueError(f"No valid site x LG rows parsed from {path.name}")
    df = pd.DataFrame(parsed).drop_duplicates(["land", "site_id", "service_group_code"], keep="last")

    sites = (
        df[["site_id", "site_name", "group_id", "is_client", "land"]]
        .drop_duplicates("site_id")
        .rename(columns={"land": "region_code"})
        .assign(data_source=source, valid_from=pd.Timestamp(year=target_year, month=1, day=1).date())
        .reset_index(drop=True)
    )
    assignments = df[["land", "site_id", "service_group_code", "assigned", "plan_cases"]].assign(
        target_year=target_year, source=source
    )[["land", "target_year", "site_id", "service_group_code", "assigned", "plan_cases", "source"]].reset_index(drop=True)

    # External sites go into ref_site_lg_basis (client sites stay sourced from Edge § 21 cubes)
    ext = df[~df["is_client"]]
    site_basis = ext[["land", "site_id", "service_group_code", "case_count", "sum_vorhalte_br"]].assign(
        data_year=basis_data_year, source=source
    )[["land", "data_year", "site_id", "service_group_code", "case_count", "sum_vorhalte_br", "source"]].reset_index(drop=True)

    # Sum of published site Vorhaltevolumen per Land x LG equals the Land x LG pot (step 3 is zero-sum)
    pots = (
        df[df["assigned"] & df["sum_vorhalte_br"].notna()]
        .groupby(["land", "service_group_code"], as_index=False)["sum_vorhalte_br"]
        .sum()
        .rename(columns={"sum_vorhalte_br": "vorhaltevolumen_br"})
        .assign(target_year=target_year, basis_data_year=pot_basis_year, source=source)
    )[["land", "target_year", "service_group_code", "vorhaltevolumen_br", "basis_data_year", "source"]]

    return InekPublicationFrames(sites=sites, assignments=assignments, site_basis=site_basis, land_volumes=pots)
