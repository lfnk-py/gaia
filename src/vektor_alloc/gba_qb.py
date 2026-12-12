"""G-BA Qualitätsberichte der Krankenhäuser (XML, report years 2024/2025) parser.

Extracts hospital site metadata (9-digit Standortnummer, IK, operator/Träger, PLZ, Ort, bed
counts, inpatient case totals, G-BA Notfallstufe, optional coordinates, and department ICD/OPS
counts) directly from official G-BA XML files obtained via qb-datenportal.g-ba.de.

Also computes road-adjusted inter-site distances (Haversine x road detour factor) and distance-
decay patient retention matrices for consolidation.Settings.retention.

Licensing & redistribution reminder (G-BA Qb-Datenportal ANB, https://qb-datenportal.g-ba.de/anb):
  * § 2 & § 3 ANB: Free of charge, but requires a completed Auftragsformular declaring any redistribution.
  * § 4 & § 5 ANB: Redistribution requires prominent attribution (§ 136b Abs. 1 S. 1 Nr. 3 SGB V / Qb-R),
    a partial-excerpt disclaimer pointing to www.g-ba.de/qualitaetsberichte, and pass-through of § 5 ANB.
  * § 9 ANB: Violations of §§ 4 or 5 carry a contractual penalty (Vertragsstrafe).
"""

from __future__ import annotations

import math
import re
import xml.etree.ElementTree as ET
from pathlib import Path

import numpy as np
import pandas as pd

# Exact 2-digit PLZ prefix mapping for Baden-Württemberg (DE-BW) plus common German ranges.
# Note: Some border 2-digit prefixes (68/69/74/76/88/89/97) span state borders; when XML carries
# an explicit <Bundesland> tag, that takes precedence over PLZ heuristics.
_BW_PLZ_RANGES = [
    (68000, 69518),
    (70000, 79999),
    (88000, 89619),
    (97877, 97999),
]
_BY_PLZ_RANGES = [
    (63700, 63939),
    (80000, 87999),
    (90000, 97876),
]
_EMERGENCY_TAGS = {
    "Umfassende_Notfallversorgung": "Umfassend",
    "Erweiterte_Notfallversorgung": "Erweitert",
    "Basisnotfallversorgung": "Basis",
    "Nichtteilnahme": "Keine",
}
ROAD_DETOUR_FACTOR = 1.28  # empirical road-to-great-circle ratio in Germany (especially Schwarzwald/Alb)


def _strip_ns(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _find_text(elem: ET.Element, *candidate_tags: str) -> str | None:
    wanted = set(candidate_tags)
    for node in elem.iter():
        if _strip_ns(node.tag) in wanted and node.text and node.text.strip():
            return node.text.strip()
    return None


def _find_int(elem: ET.Element, *candidate_tags: str) -> int | None:
    val = _find_text(elem, *candidate_tags)
    if val is None:
        return None
    cleaned = re.sub(r"[^\d-]", "", val)
    return int(cleaned) if cleaned and cleaned != "-" else None


def _find_float(elem: ET.Element, *candidate_tags: str) -> float | None:
    val = _find_text(elem, *candidate_tags)
    if val is None:
        return None
    text = val.replace(",", ".").strip()
    try:
        return float(text)
    except ValueError:
        return None


def plz_to_land(plz: str | None) -> str | None:
    """Infer ISO 3166-2 Bundesland code from a 5-digit German PLZ (DE-BW and DE-BY)."""
    if not plz:
        return None
    digits = re.sub(r"\D", "", str(plz))
    if len(digits) != 5:
        return None
    code = int(digits)
    for lo, hi in _BW_PLZ_RANGES:
        if lo <= code <= hi:
            return "DE-BW"
    for lo, hi in _BY_PLZ_RANGES:
        if lo <= code <= hi:
            return "DE-BY"
    return None


def _extract_emergency_tier(root: ET.Element) -> str | None:
    explicit = _find_text(root, "Notfallstufe")
    if explicit:
        low = explicit.lower()
        if "umfass" in low or low == "3":
            return "Umfassend"
        if "erweiter" in low or low == "2":
            return "Erweitert"
        if "basis" in low or low == "1":
            return "Basis"
        return explicit
    for node in root.iter():
        tag = _strip_ns(node.tag)
        if tag in _EMERGENCY_TAGS:
            return _EMERGENCY_TAGS[tag]
    return None


def parse_qb_xml(path: Path) -> dict:
    """Parse one G-BA Qualitätsbericht XML file into a canonical hospital-site record."""
    tree = ET.parse(str(path))
    root = tree.getroot()

    site_id = _find_text(root, "Standortnummer", "Standort_ID")
    ik = _find_text(root, "IK_Krankenhaus", "IK", "Institutionskennzeichen")
    name = _find_text(root, "Name", "Krankenhausname", "Standortname") or path.stem
    operator = _find_text(root, "Krankenhaustraeger", "Traeger", "Name_Traeger") or "UNKNOWN"
    plz = _find_text(root, "Postleitzahl", "PLZ")
    city = _find_text(root, "Ort", "Stadt")
    land_raw = _find_text(root, "Bundesland", "Land")
    if land_raw and "baden" in land_raw.lower():
        region_code = "DE-BW"
    elif land_raw and "bayern" in land_raw.lower():
        region_code = "DE-BY"
    elif land_raw and land_raw.upper().startswith("DE-"):
        region_code = land_raw.upper()
    else:
        region_code = plz_to_land(plz) or (land_raw or "DE-UNK")

    beds_total = _find_int(root, "Anzahl_Betten", "Bettenzahl")
    beds_icu = _find_int(root, "Anzahl_Intensivbetten", "Intensivbetten")
    inpatient_cases = _find_int(root, "Vollstationaere_Fallzahl", "Fallzahl_Vollstationaer")
    outpatient_cases = _find_int(root, "Ambulante_Fallzahl", "Fallzahl_Ambulant")
    lat = _find_float(root, "Breitengrad", "Latitude", "Lat")
    lon = _find_float(root, "Laengengrad", "Longitude", "Lon")
    report_year = _find_int(root, "Berichtsjahr")

    # Optional department-level ICD / OPS volume extraction for proxy LG mapping
    icd_counts: dict[str, int] = {}
    ops_counts: dict[str, int] = {}
    for node in root.iter():
        tag = _strip_ns(node.tag)
        if tag in ("Hauptdiagnose", "ICD_Eintrag"):
            code = _find_text(node, "ICD_3_Steller", "ICD_Code", "ICD")
            cnt = _find_int(node, "Fallzahl", "Anzahl")
            if code and cnt:
                icd_counts[code.upper()] = icd_counts.get(code.upper(), 0) + cnt
        elif tag in ("Prozedur", "OPS_Eintrag"):
            code = _find_text(node, "OPS_301", "OPS_Code", "OPS")
            cnt = _find_int(node, "Anzahl", "Fallzahl")
            if code and cnt:
                ops_counts[code.upper()] = ops_counts.get(code.upper(), 0) + cnt

    return {
        "site_id": site_id,
        "ik": ik,
        "site_name": name,
        "group_id": operator,
        "region_code": region_code,
        "plz": plz,
        "city": city,
        "beds_general": beds_total,
        "beds_icu": beds_icu,
        "inpatient_cases": inpatient_cases,
        "outpatient_cases": outpatient_cases,
        "emergency_tier": _extract_emergency_tier(root),
        "lat": lat,
        "lon": lon,
        "report_year": report_year,
        "icd_counts": icd_counts,
        "ops_counts": ops_counts,
        "source_file": path.name,
    }


def load_qb_directory(folder: Path, region_code: str | None = None) -> pd.DataFrame:
    """Parse all G-BA XML files under `folder`, optionally filtered to one Bundesland (e.g. 'DE-BW')."""
    records = []
    for xml_path in sorted(Path(folder).rglob("*.xml")):
        try:
            rec = parse_qb_xml(xml_path)
        except ET.ParseError:
            continue
        if not rec["site_id"]:
            continue
        if region_code and rec["region_code"] != region_code:
            continue
        records.append({k: v for k, v in rec.items() if k not in ("icd_counts", "ops_counts")})
    cols = [
        "site_id", "ik", "site_name", "group_id", "region_code", "plz", "city",
        "beds_general", "beds_icu", "inpatient_cases", "outpatient_cases",
        "emergency_tier", "lat", "lon", "report_year", "source_file",
    ]
    return pd.DataFrame(records, columns=cols)


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in km between two WGS84 coordinates."""
    r = 6371.0088
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def retention_from_coordinates(
    sites: pd.DataFrame,
    detour_factor: float = ROAD_DETOUR_FACTOR,
    max_road_km: float = 120.0,
    base_retention: float = 0.94,
    decay_per_km: float = 0.0045,
    floor_retention: float = 0.40,
) -> pd.DataFrame:
    """Build a consolidation.Settings.retention DataFrame from real WGS84 site coordinates.

    Pairs farther than `max_road_km` apart are omitted (no patient transfer allowed).
    """
    valid = sites.dropna(subset=["lat", "lon"]).reset_index(drop=True)
    rows = []
    for i in range(len(valid)):
        for j in range(i + 1, len(valid)):
            a, b = valid.iloc[i], valid.iloc[j]
            road_km = haversine_km(float(a["lat"]), float(a["lon"]), float(b["lat"]), float(b["lon"])) * detour_factor
            if road_km <= max_road_km:
                ret = float(np.clip(base_retention - decay_per_km * road_km, floor_retention, base_retention))
                rows.append({
                    "from_site": str(a["site_id"]),
                    "to_site": str(b["site_id"]),
                    "road_km": round(road_km, 1),
                    "retention": round(ret, 4),
                })
    return pd.DataFrame(rows, columns=["from_site", "to_site", "road_km", "retention"])


def gba_notice_checklist(report_year: int = 2024, redistributes_excerpts: bool = True) -> list[str]:
    """Return mandatory G-BA Qualitätsbericht ANB compliance steps (https://qb-datenportal.g-ba.de/anb)."""
    steps = [
        f"Cite source (§ 4/§ 5 ANB): Gemeinsamer Bundesausschuss (G-BA), Qualitätsberichte der Krankenhäuser "
        f"nach § 136b Abs. 1 S. 1 Nr. 3 SGB V i.V.m. Qb-R, Berichtsjahr {report_year}.",
        "Confirm completed Auftragsformular declaring planned redistribution (§ 2 & § 3 ANB; free of charge).",
    ]
    if redistributes_excerpts:
        steps.append(
            "Include mandatory partial-excerpt disclaimer pointing to www.g-ba.de/qualitaetsberichte and flow "
            "down § 5 ANB duties to recipients (non-compliance subject to § 9 ANB Vertragsstrafe)."
        )
    return steps
