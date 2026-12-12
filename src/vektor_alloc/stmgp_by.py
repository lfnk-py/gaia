"""Bayern (DE-BY) lightweight StMGP assignment parser and synthetic urban federal runner.

Zero duplicated solver/warehouse code: delegates execution to `bw_market.run_state_demo()` while
providing Bayern-specific regulatory inputs:
  * Verified Bayern 2026 Landesbasisfallwerte (vdek.com, verified 12.12.2026):
      - 4,562.26 EUR ohne Ausgleiche (LBFW_2026_Final_2026.05.28.pdf)
      - 4,575.46 EUR inkl. Tariferhöhungsrate (LBFW_2026_inkl_Tarifrate_Stand_30092026.pdf)
  * Parser for Bavarian StMGP Leistungsgruppen assignment tables (.csv/.xlsx), resolving German
    LG names to canonical LGxxx codes and tagging selective elective LGs (LG023, LG024, LG025,
    LG026, LG028, LG030).
  * Fictional 4-campus urban contrast cluster (`BY_DEMO_CLUSTER`, Modellverbund Oberbayern) using
    99-prefixed synthetic IDs and urban grid coordinates (5–13 km road distances -> 88–92%
    patient retention) to demonstrate asymmetric selective-LG splits without naming any real site.

Usage:
  vektor-demo-by
  vektor-demo-by --stmgp-file ../hospitaldata/stmgp_bayern.csv
  vektor-demo-by --lbfw-mode 2026_tarif
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import re
import sys
from importlib import resources
from pathlib import Path

import numpy as np
import pandas as pd

from vektor_alloc import bw_market

PROJECT_ROOT = Path(__file__).resolve().parents[2]
LAND_BY = "DE-BY"

# Verified Bayern Landesbasisfallwerte 2026 (vdek.com, verified 12.12.2026):
LBFW_BY_2026_VDEK = 4562.26            # ohne Ausgleiche (LBFW_2026_Final_2026.05.28.pdf)
LBFW_BY_2026_TARIF_VDEK = 4575.46      # inkl. Tariferhöhungsrate (Stand 30.09.2026; Zahlbetrag 4,615.06 EUR)
LBFW_BY_2027_PROJECTED = round(LBFW_BY_2026_VDEK * (1.0 + bw_market.VERAENDERUNGSWERT_2027_ILLUSTRATIVE), 2)

# Six elective Leistungsgruppen commonly subject to selective regional concentration
BY_SELECTIVE_LGS = ("LG023", "LG024", "LG025", "LG026", "LG028", "LG030")

# Fictional 4-campus urban model cluster in Oberbayern (99-prefixed synthetic Standortnummern).
# Illustrates an asymmetric selective-LG assignment across campuses (6 / 4 / 0 / 0 selective LGs)
# over dense intra-city road distances (5–13 km).
BY_DEMO_CLUSTER = [
    bw_market.BwSiteProfile(
        site_id="990901101",
        name="Modellcampus Oberbayern-Nordost (Campus A)",
        city="Oberbayern-Nordost (Campus A)",
        plz="81925",
        lat=48.1536,
        lon=11.6223,
        icu_tier="Hochkomplex",
        emergency_tier="Umfassend",
        lg_cases={
            "LG001": 6200, "LG004": 820, "LG011": 1650, "LG014": 2400,
            "LG023": 460, "LG024": 410, "LG025": 110, "LG026": 95, "LG028": 520, "LG030": 180,
            "LG038": 920, "LG053": 1150, "LG054": 860, "LG064": 540,
        },
    ),
    bw_market.BwSiteProfile(
        site_id="990901102",
        name="Modellcampus Oberbayern-Süd (Campus B)",
        city="Oberbayern-Süd (Campus B)",
        plz="81545",
        lat=48.0894,
        lon=11.5567,
        icu_tier="Komplex",
        emergency_tier="Erweitert",
        lg_cases={
            "LG001": 4800, "LG011": 940, "LG014": 1850,
            "LG023": 390, "LG024": 360, "LG025": 85, "LG028": 340,
            "LG039": 620, "LG042": 1450, "LG053": 780, "LG054": 560, "LG064": 310,
        },
    ),
    bw_market.BwSiteProfile(
        site_id="990901103",
        name="Modellcampus Oberbayern-Südost (Campus C)",
        city="Oberbayern-Südost (Campus C)",
        plz="81737",
        lat=48.0972,
        lon=11.6531,
        icu_tier="Komplex",
        emergency_tier="Erweitert",
        lg_cases={
            "LG001": 4300, "LG004": 680, "LG011": 720, "LG014": 1720,
            "LG039": 440, "LG042": 740, "LG056": 590, "LG064": 240,
        },
    ),
    bw_market.BwSiteProfile(
        site_id="990901104",
        name="Modellcampus Oberbayern-Nord (Campus D)",
        city="Oberbayern-Nord (Campus D)",
        plz="80804",
        lat=48.1726,
        lon=11.5777,
        icu_tier="Komplex",
        emergency_tier="Erweitert",
        lg_cases={
            "LG001": 4600, "LG014": 1540,
            "LG039": 580, "LG042": 1320, "LG056": 420, "LG064": 260,
        },
    ),
]

_STMGP_COL_PATTERNS = {
    "region": re.compile(r"^(regierungsbezirk|region)$", re.IGNORECASE),
    "county": re.compile(r"^(landkreis|kreis|kreisfreie\s+stadt|ort)$", re.IGNORECASE),
    "site_id": re.compile(r"^(standortnummer|standort[-_\s]*id|site_id)$", re.IGNORECASE),
    "site_name": re.compile(r"^(krankenhaus|krankenhausname|standort|standortname|klinik|site_name)$", re.IGNORECASE),
    "lg": re.compile(r"^(leistungsgruppe|lg|lg[-_\s]*name|service_group_code)$", re.IGNORECASE),
    "assigned": re.compile(r"^(zugewiesen|zuweisung|status|bescheid|assigned)$", re.IGNORECASE),
    "plan_cases": re.compile(r"^(planfallzahl|plan[-_\s]*fälle|plan_cases)$", re.IGNORECASE),
}


def _norm_key(text: str) -> str:
    s = str(text or "").strip().lower()
    s = s.replace("ä", "ae").replace("ö", "oe").replace("ü", "ue").replace("ß", "ss")
    return re.sub(r"[^a-z0-9]+", "", s)


def _lg_lookup() -> dict[str, str]:
    text = resources.files("vektor_alloc").joinpath("data/lg_catalog_2026_2027.csv").read_text(encoding="utf-8")
    table: dict[str, str] = {}
    for row in csv.DictReader(io.StringIO(text)):
        code = row["service_group_code"].strip().upper()
        table[_norm_key(code)] = code
        table[_norm_key(row["lg_name"])] = code
    return table


def resolve_lg_code(raw: str | None, lookup: dict[str, str] | None = None) -> str | None:
    """Resolve an StMGP Leistungsgruppe cell ('LG 23 - Endoprothetik Hüfte', 'Wirbelsäuleneingriffe', 'LG023') to LGxxx."""
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    m_code = re.match(r"^(?:LG\s*)?0*(\d{1,2})(?:\s*[-–.:]\s*.*)?$", text, re.IGNORECASE)
    if m_code:
        num = int(m_code.group(1))
        if 1 <= num <= 65:
            return f"LG{num:03d}"
    table = _lg_lookup() if lookup is None else lookup
    key = _norm_key(text)
    if key in table:
        return table[key]
    # Substring fallback for minor StMGP wording variations
    for name_key, code in table.items():
        if len(name_key) >= 8 and (name_key in key or key in name_key):
            return code
    return None


def _read_rows(path: Path, sheet: str | int = 0) -> list[tuple]:
    path = Path(path)
    if path.suffix.lower() in {".xlsx", ".xlsm"}:
        from openpyxl import load_workbook

        wb = load_workbook(str(path), read_only=True, data_only=True)
        try:
            ws = wb[sheet] if isinstance(sheet, str) else wb.worksheets[sheet]
            return list(ws.iter_rows(values_only=True))
        finally:
            wb.close()
    raw = pd.read_csv(path, sep=None, engine="python", header=None, dtype=str, encoding="utf-8-sig")
    return [tuple(r) for r in raw.itertuples(index=False, name=None)]


def _detect_stmgp_cols(rows: list[tuple]) -> tuple[int, dict[str, int]]:
    for idx, row in enumerate(rows[:20]):
        found: dict[str, int] = {}
        for i, cell in enumerate(row):
            label = " ".join(str(cell or "").split())
            for key, pat in _STMGP_COL_PATTERNS.items():
                if key not in found and pat.search(label):
                    found[key] = i
        if "lg" in found and ("site_name" in found or "site_id" in found):
            return idx, found
    raise ValueError("Could not locate StMGP Bayern columns (need Krankenhaus/Standortnummer and Leistungsgruppe)")


def read_stmgp_assignments(
    path: Path,
    target_year: int = 2027,
    site_id_map: dict[str, str] | None = None,
    sheet: str | int = 0,
    source: str = "STMGP_BY",
) -> pd.DataFrame:
    """Parse StMGP Bayern site-by-site Leistungsgruppen assignment table (.csv/.tsv/.xlsx).

    Returns a canonical DataFrame compatible with `ref_lg_assignment` plus `site_name`, `region`,
    `county`, and `is_selective_lg` (flagging the 6 competitive StMGP LGs).
    """
    rows = _read_rows(Path(path), sheet=sheet)
    header_idx, col = _detect_stmgp_cols(rows)
    lookup = _lg_lookup()
    norm_site_map = {_norm_key(k): str(v) for k, v in (site_id_map or {}).items()}
    selective_set = set(BY_SELECTIVE_LGS)

    parsed = []
    for row in rows[header_idx + 1:]:
        def _val(key: str) -> str:
            idx = col.get(key)
            if idx is None or idx >= len(row) or row[idx] is None:
                return ""
            return str(row[idx]).strip()

        lg = resolve_lg_code(_val("lg"), lookup)
        if not lg:
            continue
        site_name = _val("site_name")
        site_id = _val("site_id")
        if not site_id and site_name:
            site_id = norm_site_map.get(_norm_key(site_name), "")
        if not site_id and not site_name:
            continue
        if not site_id:
            # Deterministic 9-digit 98-prefixed proxy ID when StMGP table omits Standortnummer
            import hashlib

            digest = int(hashlib.sha256(_norm_key(site_name).encode("utf-8")).hexdigest()[:7], 16) % 9_000_000
            site_id = f"98{digest:07d}"
        assigned_raw = _val("assigned").lower()
        assigned = assigned_raw not in {"0", "false", "nein", "abgelehnt", "versagt", "nicht zugewiesen"}
        plan_raw = _val("plan_cases").replace(".", "").replace(",", ".")
        try:
            plan_cases = float(plan_raw) if plan_raw else np.nan
        except ValueError:
            plan_cases = np.nan

        parsed.append({
            "land": LAND_BY,
            "target_year": target_year,
            "site_id": site_id,
            "site_name": site_name or f"Standort {site_id}",
            "region": _val("region"),
            "county": _val("county"),
            "service_group_code": lg,
            "assigned": assigned,
            "plan_cases": plan_cases,
            "is_selective_lg": lg in selective_set,
            "source": source,
        })

    if not parsed:
        raise ValueError(f"No valid Bayern Leistungsgruppen rows parsed from {Path(path).name}")
    return pd.DataFrame(parsed).drop_duplicates(["site_id", "service_group_code"], keep="last").reset_index(drop=True)


def summarize_stmgp_assignments(df: pd.DataFrame) -> dict:
    """Summary metrics for an ingested StMGP Bayern assignment table."""
    assigned = df[df["assigned"]]
    return {
        "total_rows": int(len(df)),
        "assigned_rows": int(len(assigned)),
        "distinct_sites": int(assigned["site_id"].nunique()),
        "distinct_lgs": int(assigned["service_group_code"].nunique()),
        "selective_lg_assignments": int(assigned["is_selective_lg"].sum()),
    }


def run_by_demo(
    workdir: Path,
    inek_dir: Path | None = None,
    lbfw_mode: str = "2026_vdek",
    cost_matrix_path: Path | None = None,
    inek_pub_path: Path | None = None,
    gba_dir: Path | None = None,
    stmgp_file: Path | None = None,
) -> dict:
    """Run the complete federal A + B + C synthetic urban model pipeline for Bayern (DE-BY)."""
    if lbfw_mode == "2026_tarif":
        lbfw_eur = LBFW_BY_2026_TARIF_VDEK
        lbfw_label = "2026 Bayern LBFW inkl. Tarifrate (vdek Stand 30.09.2026)"
    elif lbfw_mode == "2027_projected":
        lbfw_eur = LBFW_BY_2027_PROJECTED
        lbfw_label = "2027 illustrative (+3.42% Veränderungswert DRG)"
    else:
        lbfw_eur = LBFW_BY_2026_VDEK
        lbfw_label = "2026 Bayern LBFW ohne Ausgleiche (vdek 28.05.2026)"

    extra_note = "Synthetic asymmetric selective-LG profile (6 / 4 / 0 / 0 across Campuses A–D)"
    stmgp_summary = None
    if stmgp_file is not None and Path(stmgp_file).exists():
        stmgp_df = read_stmgp_assignments(Path(stmgp_file))
        stmgp_summary = summarize_stmgp_assignments(stmgp_df)
        extra_note = (
            f"StMGP table loaded ({stmgp_summary['assigned_rows']} Zuweisungen, "
            f"{stmgp_summary['distinct_sites']} sites, {stmgp_summary['selective_lg_assignments']} selective LGs)"
        )

    res = bw_market.run_state_demo(
        workdir=workdir,
        land=LAND_BY,
        land_name="Bayern",
        cluster_name="Modellverbund Oberbayern (Synthetisches BY-Stadtmodell)",
        group_id="SYNTH-BY-MODEL",
        sites_spec=BY_DEMO_CLUSTER,
        lbfw_eur=lbfw_eur,
        lbfw_label=lbfw_label,
        file_prefix="by",
        transition_note="Transition planning horizon (2027–2030)",
        geography_note="across dense urban grid distances (5–13 km road -> 88–92% patient retention across all 4 model campuses)",
        inek_dir=inek_dir,
        cost_matrix_path=cost_matrix_path,
        inek_pub_path=inek_pub_path,
        gba_dir=gba_dir,
        extra_market_note=extra_note,
        max_road_km=60.0,
        seed=23,
    )
    if stmgp_summary is not None:
        res["stmgp_summary"] = stmgp_summary
    return res


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="vektor-demo-by", description=__doc__.splitlines()[0])
    parser.add_argument("--workdir", type=Path, default=PROJECT_ROOT / "data" / "demo_by")
    parser.add_argument("--inek-dir", type=Path, help="folder with InEK 2027 catalogs, Kostenmatrix and DatenBrowser exports")
    parser.add_argument(
        "--lbfw-mode",
        choices=["2026_vdek", "2026_tarif", "2027_projected"],
        default="2026_vdek",
    )
    parser.add_argument("--cost-matrix", type=Path, help="optional InEK Report-Browser cost matrix (.xlsx/.csv)")
    parser.add_argument("--inek-pub", type=Path, help="optional InEK per-Träger Vorhaltevolumen publication file")
    parser.add_argument("--gba-dir", type=Path, help="optional folder of G-BA Qualitätsbericht XML files")
    parser.add_argument("--stmgp-file", type=Path, help="optional StMGP Bayern Leistungsgruppen export (.csv/.xlsx)")
    args = parser.parse_args(argv)
    sys.stdout.reconfigure(encoding="utf-8")
    run_by_demo(args.workdir, args.inek_dir, args.lbfw_mode, args.cost_matrix, args.inek_pub, args.gba_dir, args.stmgp_file)
    print((args.workdir / "by_cfo_brief.md").read_text(encoding="utf-8"))
    print(json.dumps({
        "cfo_brief": str(args.workdir / "by_cfo_brief.md"),
        "technical_report": str(args.workdir / "by_report.md"),
        "dpo_memo": str(args.workdir / "edge_out" / "dpo_anonymization_memo.md"),
        "dashboard_json": str(args.workdir / "by_dashboard_data.json"),
    }))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
