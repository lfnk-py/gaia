"""Baden-Württemberg (DE-BW) federal market engine, short-stay shock simulator, and synthetic demo.

Combines all three Sprint 2 workstreams for Baden-Württemberg:
  * A — Two-tier unit economics / InEK Report-Browser Kostenmatrix (ex-Pflegebudget), full-site
        overhead release, OR-minute ceilings, non-fungible specialist hiring caps, and Anlage 1
        LG064 ICU tiers.
  * B — DE-BW market parameters (vdek 2026 LBFW 4,575.05 EUR ohne Ausgleiche / 4,588.32 EUR inkl.
        Tariferhöhungsrate; fictional 4-site Schwarzwald-Bodensee model cluster with regional
        WGS84 grid coordinates for road-distance retention via gba_qb; hooks for BW-filtered InEK
        DatenBrowser exports, G-BA XML files, and InEK per-Träger publications via inek_pub).
  * C — Edge Collector v0.2 (stay_bucket sub-cube, optional Belegabteilung catalog valuation,
        Krankenhausstruktur_Leistungsgruppen pass-through, and DPO legal-review memo).

Synthetic demo policy:
  All demo sites use strictly fictional names and 99-prefixed synthetic Standortnummern. Real
  hospital names may appear only when sourced from live client § 21 files or official public
  InEK / G-BA publications. See DATA_LICENSES.md for primary sources and licensing terms.

Usage:
  vektor-demo-bw
  vektor-demo-bw --inek-dir ../hospitaldata --lbfw-mode 2026_tarif
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
from dataclasses import dataclass
from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd

from vektor_alloc import (
    anlage1,
    consolidation,
    cost_matrix,
    datenbrowser,
    engine_f,
    engine_p,
    gba_qb,
    inek_pub,
    synth,
    warehouse,
)
from vektor_alloc.catalog import build_catalog, find_inek_workbooks, load_catalog_csv, write_catalog_csv
from vektor_alloc.edge.collector import render_dpo_memo, run_collector

PROJECT_ROOT = Path(__file__).resolve().parents[2]
LAND_BW = "DE-BW"
TARGET_YEAR = 2027
BASIS_YEAR = 2025

# Verified Baden-Württemberg Landesbasisfallwerte 2026 (vdek.com, verified 12.12.2026):
#   * LBFW_2026_Final_2026.05.28.pdf: 4,575.05 EUR ohne Ausgleiche (ab 01.06.2026)
#   * LBFW_2026_inkl_Tarifrate_Stand_30092026.pdf: 4,588.32 EUR ohne Ausgleiche (ab 01.09.2026)
LBFW_BW_2026_VDEK = 4575.05
LBFW_BW_2026_TARIF_VDEK = 4588.32
# Illustrative 2027 projection using the 3.42% Veränderungswert DRG 2026/2027
# (BMG Grundlohnrate 04.09.2026 / AOK Gesundheitspartner; verified 12.12.2026).
VERAENDERUNGSWERT_2027_ILLUSTRATIVE = 0.0342
LBFW_BW_2027_PROJECTED = round(LBFW_BW_2026_VDEK * (1.0 + VERAENDERUNGSWERT_2027_ILLUSTRATIVE), 2)

SYNTHETIC_DEMO_DISCLAIMER = (
    "SYNTHETIC MODEL DEMONSTRATION: All hospital names, case counts, financials, and consolidation "
    "scenarios below are fictional model outputs generated for methodology review only. They do not "
    "describe any real hospital operator or facility."
)


# Fictional 4-site regional model cluster for Baden-Württemberg (Schwarzwald-Bodensee topology).
# Standortnummern carry the 99-prefix reserved for synthetic sites (real InEK IDs start with 77).
# Regional WGS84 grid points reflect realistic rural ridge distances (>120 km road across the
# Black Forest blocks transfers between Site A and Sites B/D).
@dataclass(frozen=True)
class BwSiteProfile:
    site_id: str
    name: str
    city: str
    plz: str
    lat: float
    lon: float
    icu_tier: str | None
    emergency_tier: str
    lg_cases: dict[str, int]


BW_DEMO_CLUSTER = [
    BwSiteProfile(
        site_id="990801101",
        name="Modellklinik Bodensee (Standort A)",
        city="Bodensee-Nord (Modell A)",
        plz="88662",
        lat=47.7689,
        lon=9.1605,
        icu_tier="Komplex",
        emergency_tier="Erweitert",
        lg_cases={
            "LG001": 3400, "LG011": 780, "LG014": 1450, "LG023": 380, "LG024": 340,
            "LG038": 420, "LG039": 460, "LG042": 620, "LG064": 240,
        },
    ),
    BwSiteProfile(
        site_id="990801102",
        name="Modellklinik Markgräflerland (Standort B)",
        city="Markgräflerland (Modell B)",
        plz="79379",
        lat=47.8075,
        lon=7.6308,
        icu_tier="Komplex",
        emergency_tier="Basis",
        lg_cases={
            "LG001": 2950, "LG014": 1280, "LG023": 420, "LG024": 460,
            "LG038": 390, "LG039": 410, "LG042": 510, "LG056": 520, "LG064": 150,
        },
    ),
    BwSiteProfile(
        site_id="990801103",
        name="Modellklinik Hochschwarzwald (Standort C)",
        city="Hochschwarzwald (Modell C)",
        plz="79822",
        lat=47.9083,
        lon=8.2151,
        icu_tier="Basis",
        emergency_tier="Basis",
        lg_cases={
            "LG001": 2400, "LG014": 920, "LG023": 240, "LG024": 210,
            "LG039": 280, "LG042": 360, "LG064": 110,
        },
    ),
    BwSiteProfile(
        site_id="990801104",
        name="Modellklinik Oberrhein (Standort D)",
        city="Oberrhein-Süd (Modell D)",
        plz="79206",
        lat=48.0289,
        lon=7.5811,
        icu_tier="Basis",
        emergency_tier="Basis",
        lg_cases={
            "LG001": 2150, "LG014": 780, "LG023": 140, "LG024": 130, "LG056": 340, "LG064": 85,
        },
    ),
]

# LGs heavily exposed to 2028 Kurzzeitfallpauschalen (1-2 night short-stay carve-out under Notfallreform)
KURZZEIT_EXPOSED_LGS = {"LG004", "LG014", "LG038", "LG039", "LG001"}


def short_stay_shock(
    stay_buckets: pd.DataFrame,
    lbfw_eur: float,
    same_day_ebm_discount: float = 0.45,
    kurzzeit_carveout_share: float = 0.25,
    kurzzeit_margin_discount: float = 0.30,
    exposed_lgs: set[str] | None = None,
) -> tuple[pd.DataFrame, dict]:
    """Quantify 2027 same-day Hybrid-DRG EBM downgrade + 2028 Kurzzeitfallpauschalen revenue shock.

    Uses the k-anonymised `fact_site_stay_bucket` cube (`0_nights`, `1_2_nights`, `3plus_nights`)
    with illustrative sensitivity parameters (replace with contract/statutory rates as published):
      1. 2027 Same-Day Hybrid-DRG / EBM Sensitivity: 0-night HYBRID_DRG (and 0-night inpatient cases
         in Hybrid-eligible LGs) incur `same_day_ebm_discount` relative to DRG-equivalent revenue.
      2. 2028 Kurzzeitfallpauschalen Sensitivity: `kurzzeit_carveout_share` of 1-2 night INPATIENT
         cases in exposed LGs migrate out of standard inpatient DRGs at `kurzzeit_margin_discount`
         (and lose their Vorhalte-BR weight at the next recalculation).
    """
    exposed = KURZZEIT_EXPOSED_LGS if exposed_lgs is None else exposed_lgs
    if stay_buckets.empty:
        empty = pd.DataFrame(columns=[
            "site_id", "service_group_code", "cases_0_nights", "cases_1_2_nights",
            "shock_2027_sameday_eur", "shock_2028_kurzzeit_eur", "vorhalte_br_at_risk_2028",
        ])
        return empty, {"shock_2027_sameday_eur": 0.0, "shock_2028_kurzzeit_eur": 0.0, "vorhalte_br_at_risk_2028": 0.0}

    df = stay_buckets[~stay_buckets["is_suppressed"]].copy()
    df["total_br"] = df["sum_vorhalte_br"].fillna(0.0) + df["sum_rdrg_br"].fillna(0.0)
    # Approximate revenue for HYBRID_DRG rows that have NULL catalog weights (~0.45 BR proxy)
    df["est_rev_eur"] = np.where(
        df["total_br"] > 0, df["total_br"] * lbfw_eur, df["case_count"].astype(float) * 0.45 * lbfw_eur
    )

    rows = []
    for (site_id, lg), grp in df.groupby(["site_id", "service_group_code"], sort=True):
        zero = grp[grp["stay_bucket"] == "0_nights"]
        short_in = grp[(grp["stay_bucket"] == "1_2_nights") & (grp["care_setting"] == "INPATIENT")]
        cases_0 = float(zero["case_count"].sum())
        cases_12 = float(short_in["case_count"].sum())

        # 2027 same-day EBM downgrade hits 0-night HYBRID_DRG + 0-night inpatient in hybrid-eligible LGs
        zero_hit = zero[(zero["care_setting"] == "HYBRID_DRG") | (zero["service_group_code"].isin(synth.HYBRID_ELIGIBLE_LGS))]
        shock_2027 = float(zero_hit["est_rev_eur"].sum()) * same_day_ebm_discount

        # 2028 Kurzzeitfallpauschalen carve-out hits 1-2 night inpatient cases in exposed LGs
        if lg in exposed and cases_12 > 0:
            shock_2028 = float(short_in["est_rev_eur"].sum()) * kurzzeit_carveout_share * kurzzeit_margin_discount
            vbr_risk = float(short_in["sum_vorhalte_br"].fillna(0.0).sum()) * kurzzeit_carveout_share
        else:
            shock_2028 = 0.0
            vbr_risk = 0.0

        rows.append({
            "site_id": site_id,
            "service_group_code": lg,
            "cases_0_nights": cases_0,
            "cases_1_2_nights": cases_12,
            "shock_2027_sameday_eur": round(shock_2027, 2),
            "shock_2028_kurzzeit_eur": round(shock_2028, 2),
            "vorhalte_br_at_risk_2028": round(vbr_risk, 4),
        })

    detail = pd.DataFrame(rows)
    totals = {
        "shock_2027_sameday_eur": float(detail["shock_2027_sameday_eur"].sum()),
        "shock_2028_kurzzeit_eur": float(detail["shock_2028_kurzzeit_eur"].sum()),
        "vorhalte_br_at_risk_2028": float(detail["vorhalte_br_at_risk_2028"].sum()),
        "total_short_stay_exposure_eur": float(detail["shock_2027_sameday_eur"].sum() + detail["shock_2028_kurzzeit_eur"].sum()),
    }
    return detail.sort_values("shock_2028_kurzzeit_eur", ascending=False, ignore_index=True), totals


def _write_lg_structure_csv(path: Path, sites: list[BwSiteProfile], period: str = "2025GJ") -> Path:
    """Write synthetic § 21 Krankenhausstruktur_Leistungsgruppen.csv for the BW cluster."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle, delimiter=";")
        writer.writerow(["IK", "Erfassungszeitraum", "Standortnummer", "Leistungsgruppe", "LG-Bezug", "Zugewiesen"])
        for site in sites:
            for lg in sorted(site.lg_cases):
                writer.writerow([synth.SYNTH_IK, period, site.site_id, lg, "1", "1"])
    return path


def _prepare_catalogs(folder: Path, workdir: Path) -> tuple[Path, Path | None, str]:
    ha_csv = workdir / "catalog" / "aG-DRG_2027_HA.csv"
    ba_csv = workdir / "catalog" / "aG-DRG_2027_BA.csv"
    full, split = find_inek_workbooks(folder) if folder.exists() else (None, None)
    if full and split:
        rows_ha, rep_ha = build_catalog(full, split, department="HA")
        write_catalog_csv(rows_ha, ha_csv)
        ba_out = None
        ba_note = ""
        try:
            rows_ba, rep_ba = build_catalog(full, split, department="BA")
            if rows_ba:
                write_catalog_csv(rows_ba, ba_csv)
                ba_out = ba_csv
                ba_note = f" + {rep_ba['drgs_joined']} BA"
        except (KeyError, ValueError):
            pass
        return ha_csv, ba_out, f"InEK aG-DRG 2027, real weights ({rep_ha['drgs_joined']} HA{ba_note} DRGs)"
    write_catalog_csv(list(synth.FIXTURE_CATALOG.values()), ha_csv)
    return ha_csv, None, "synthetic fixture weights (InEK workbooks not found)"


def _eur(v: float) -> str:
    return f"{v:,.0f} €"


def _eur2(v: float) -> str:
    return f"{v:,.2f} €"


def _lg_names() -> dict[str, str]:
    from importlib import resources
    import io

    text = resources.files("vektor_alloc").joinpath("data/lg_catalog_2026_2027.csv").read_text(encoding="utf-8")
    return {r["service_group_code"]: r["lg_name"] for r in csv.DictReader(io.StringIO(text))}


def _human_unit_label(code_pair: str, site_cities: dict[str, str], lg_names: dict[str, str]) -> str:
    if "/" not in code_pair:
        return code_pair
    site_id, lg = code_pair.split("/", 1)
    city = site_cities.get(site_id, site_id)
    lg_name = lg_names.get(lg, lg)
    return f"{city} — {lg_name}"


def _md_table(frame: pd.DataFrame, columns: dict[str, str], formats: dict | None = None) -> str:
    formats = formats or {}
    lines = ["| " + " | ".join(columns.values()) + " |", "|" + "---|" * len(columns)]
    for row in frame.itertuples(index=False):
        cells = [formats[k](getattr(row, k)) if k in formats else str(getattr(row, k)) for k in columns]
        lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines)


def render_cfo_brief(r: dict) -> str:
    """Clean, jargon-free 1-page Executive Brief for a Baden-Württemberg hospital CFO."""
    plan = r["plan"]
    sq = plan.scenarios[plan.scenarios["plan"] == "Status quo"].set_index("scenario")
    pr = plan.scenarios[plan.scenarios["plan"] == "Plan"].set_index("scenario")
    worst_sq = float(sq["ebitda_eur"].min())
    worst_pr = float(pr["ebitda_eur"].min())
    ebitda_lift = worst_pr - worst_sq
    top3 = r["frontier"].iloc[min(3, len(r["frontier"]) - 1)]
    p = r["p_summary"]
    ss = r["short_stay_totals"]
    mc = r["mc_total"]
    p05_mc = float(np.quantile(mc, 0.05))
    closed_sites = [row.site_id for row in plan.capacity.itertuples(index=False) if not row.site_open_after]
    site_names = r["site_names"]
    site_cities = r["site_cities"]
    lg_names = _lg_names()

    top_moves = r["frontier"].iloc[1:4]
    move_bullets = []
    seen: set[str] = set()
    for row in top_moves.itertuples(index=False):
        units = [u.strip() for u in row.units_closed.split(",") if u.strip()]
        added = [u for u in units if u not in seen]
        seen.update(units)
        human = [_human_unit_label(u, site_cities, lg_names) for u in (added if added else units)]
        move_bullets.append(f"* **Move {row.closures} — {', '.join(human)}:** Cumulative worst-case EBITDA gain **+{_eur(row.gain_eur)}/yr**")

    land_code = r.get("land", LAND_BW)
    land_name = r.get("land_name", "Baden-Württemberg")
    transition_note = r.get("transition_note", "Decisions due before **30.06.2027** transition end")
    geo_note = r.get(
        "geography_note",
        "across rural Schwarzwald-Bodensee driving-distance retention limits (Standort A stays insulated across the >120 km ridge)",
    )
    is_synth = r.get("is_synthetic_demo", True)
    banner = f"> **{SYNTHETIC_DEMO_DISCLAIMER}**\n\n" if is_synth else ""
    return f"""# Executive Brief — {land_name} Hospital Reform (2027–2030)

{banner}**Model Portfolio:** {r['cluster_name']} (`{land_code}`, {len(r['site_names'])} sites)
**Base Rate Used:** `{_eur2(r['lbfw_eur'])}` ({r['lbfw_label']}) | **Cost Base:** `{r['cost_source']}`
**Case-Mix Calibration:** `{r['calibration_source']}` | **Market Source:** `{r['market_source']}`

---

## The Three Numbers That Matter

| Lever | Impact / Exposure | Timing |
|---|---:|---|
| **1. Portfolio Restructuring Upside** | **+{_eur(ebitda_lift)} / year** (worst-case EBITDA) | {transition_note} |
| **2. Immediate Procurement Payback** | **+{_eur(p['recoverable_eur'])} / year** ({p['recoverable_pct_of_benchmarked']:.1%} of spend) | **90-day cash recovery** (funds reform work in 2027) |
| **3. Unhedged Downside Risks** | **{_eur(p05_mc)}** competitor shock + **-{_eur(ss['total_short_stay_exposure_eur'])}** short-stay carve-out | 2027 same-day EBM + 2028 *Kurzzeitfallpauschalen* & *Vorhalte* convergence |

---

## Top 3 Portfolio Moves (First {int(top3['closures'])} Moves Capture {_eur(top3['gain_eur'])}/yr)

{chr(10).join(move_bullets) if move_bullets else "* No profitable closures under current constraints."}

* **Full optimal plan** moves worst-case EBITDA from **{_eur(worst_sq)}** to **{_eur(worst_pr)}** {geo_note}.
* **Full-site impact:** {", ".join(site_names.get(s, s) for s in closed_sites) if closed_sites else f"All {len(r['site_names'])} sites remain open with specialized profiles."}

## Why Zero-IT-Friction Deployment Works Today

* **Zero patient data leaves your hospital:** Our local edge collector strips all patient identifiers inside your network and ships only `k >= 5` anonymised aggregates (outside § 393 SGB V / BSI C5 and outside EU MDR).
* **InEK Publication Ready:** Once InEK publishes {land_name}'s per-Träger 2027 *Vorhaltevolumen* (§ 37 KHG), our ingestion hook swaps proxy competitor shares for published market shares via `--inek-pub`.
"""


def render_bw_report(r: dict) -> str:
    """Full technical A + B + C Baden-Württemberg report."""
    plan = r["plan"]
    sq = plan.scenarios[plan.scenarios["plan"] == "Status quo"].set_index("scenario")
    pr = plan.scenarios[plan.scenarios["plan"] == "Plan"].set_index("scenario").reindex(sq.index)
    comp = pd.DataFrame({
        "scenario": sq.index,
        "revenue": sq["revenue_eur"].to_numpy(),
        "sq": [f"{_eur(e)} ({m:.1%})" for e, m in zip(sq["ebitda_eur"], sq["ebitda_margin"])],
        "plan": [f"{_eur(e)} ({m:.1%})" for e, m in zip(pr["ebitda_eur"], pr["ebitda_margin"])],
        "delta": (pr["ebitda_eur"] - sq["ebitda_eur"]).to_numpy(),
    })
    ss_tbl = r["short_stay_detail"].head(10)
    ss_tot = r["short_stay_totals"]
    p = r["p_summary"]
    checks = r["manifest"]["privacy_checks"]
    ret_tbl = r["retention"]

    lines = [
        f"# Vektor-Alloc v0.2 — {r.get('land_name', 'Baden-Württemberg')} ({r.get('land', LAND_BW)}) Full A/B/C Report",
        "",
        *([f"> **{SYNTHETIC_DEMO_DISCLAIMER}**", ""] if r.get("is_synthetic_demo", True) else []),
        f"**Cluster:** {r['cluster_name']} | **Catalog:** {r['catalog_source']} | "
        f"**LBFW:** {_eur2(r['lbfw_eur'])} ({r['lbfw_label']}) | **Cost Base:** {r['cost_source']} | "
        f"**Calibration:** {r['calibration_source']} | **Market Source:** {r['market_source']}",
        "",
        "## 1. Edge Collector v0.2 & Zero-PHI Audit (Workstream C)",
        "",
        f"k = {checks['k_threshold']} | smallest published cells: `{checks['smallest_published_cell']}` | "
        f"secondary suppression: `{checks['secondary_suppression']}` | "
        f"stay-bucket parent lock: `{checks['stay_bucket_parent_lock']}` | "
        f"LG structure pass-through rows: `{r['lg_structure_rows']}`.",
        "",
        f"DPO review specification written to `{r['dpo_memo_path'].name}`.",
        "",
        f"## 2. {r.get('land_name', 'Baden-Württemberg')} Geographic Retention & Vorhalte 2027–2030 (Workstream B)",
        "",
        "Road-adjusted inter-site distances (Haversine x 1.28; pairs >120 km blocked):",
        "",
        _md_table(ret_tbl, {"from_site": "From", "to_site": "To", "road_km": "Road km", "retention": "Retention"},
                  {"road_km": lambda v: f"{v:.1f}", "retention": lambda v: f"{v:.1%}"}),
        "",
        _md_table(r["per_site"], {"site_id": "Site", "lgs": "LGs", "vorhaltevolumen": "Vorhaltevolumen (BR)",
                                  "budget_eur": "Budget 2027 Target"},
                  {"vorhaltevolumen": lambda v: f"{v:,.1f}", "budget_eur": _eur}),
        "",
        "Convergence path (§ 6b KHEntgG, 2028 = 0.66 / 2029 = 0.33 / 2030 = 0.00):",
        "",
        _md_table(r["path"], {"year": "Year", "factor": "Factor", "budget_eur": "Group Vorhalte Budget"},
                  {"factor": lambda v: f"{v:.2f}", "budget_eur": _eur}),
        "",
        "## 3. Short-Stay & Kurzzeitfallpauschalen Shock (2027 EBM + 2028 Carve-Out)",
        "",
        f"Estimated 2027 same-day EBM downgrade: **-{_eur(ss_tot['shock_2027_sameday_eur'])}** | "
        f"2028 *Kurzzeitfallpauschalen* (25% of 1–2 night exposed cases): **-{_eur(ss_tot['shock_2028_kurzzeit_eur'])}** | "
        f"Vorhalte-BR at risk at next recalculation: **{ss_tot['vorhalte_br_at_risk_2028']:,.1f} BR**.",
        "",
        _md_table(ss_tbl, {
            "site_id": "Site", "service_group_code": "LG",
            "cases_0_nights": "0-Night Cases", "cases_1_2_nights": "1–2 Night Cases",
            "shock_2027_sameday_eur": "2027 Same-Day Shock", "shock_2028_kurzzeit_eur": "2028 Kurzzeit Shock",
        }, {
            "cases_0_nights": lambda v: f"{v:,.0f}", "cases_1_2_nights": lambda v: f"{v:,.0f}",
            "shock_2027_sameday_eur": _eur, "shock_2028_kurzzeit_eur": _eur,
        }),
        "",
        "## 4. Consolidation Optimiser — Real Constraints & Cost Base (Workstream A)",
        "",
        _md_table(comp, {"scenario": "Rival Scenario", "revenue": "Revenue SQ", "sq": "EBITDA SQ",
                         "plan": "EBITDA Plan", "delta": "Change"},
                  {"revenue": _eur, "delta": _eur}),
        "",
        f"Solver status: **{plan.status}** | MILP estimate: {_eur(plan.objective_milp_eur)} | "
        f"Exact Engine F score: {_eur(plan.worst_case('Plan'))}.",
        "",
        "Post-plan site utilisation (beds, OR minutes, open status):",
        "",
        _md_table(plan.capacity, {
            "site_id": "Site", "site_open_after": "Open", "utilisation_after": "Bed Util.",
            "or_utilisation_after": "OR Util.",
        }, {
            "utilisation_after": lambda v: f"{v:.0%}" if pd.notna(v) else "n/a",
            "or_utilisation_after": lambda v: f"{v:.0%}" if pd.notna(v) else "n/a",
        }),
        "",
        "Closure frontier:",
        "",
        _md_table(r["frontier"], {"max_closures": "Max Closures", "closures": "Closures",
                                  "gain_eur": "Worst-Case Gain", "units_closed": "Units Closed"},
                  {"gain_eur": _eur}),
        "",
        "## 5. Engine P — Intra-Group Procurement Dispersion",
        "",
        f"{p['products_benchmarked']} of {p['products']} products benchmarked. Recoverable at internal P10: "
        f"**{_eur(p['recoverable_eur'])}/yr** ({p['recoverable_pct_of_benchmarked']:.1%} of {_eur(p['spend_benchmarked_eur'])}).",
        "",
    ]
    if r["warnings"]:
        lines += ["## 6. Model & Compliance Notes", ""] + [f"* {w}" for w in r["warnings"]] + [""]
    return "\n".join(lines)



def build_dashboard_payload(r: dict) -> dict:
    """Serialize the BW run into a clean JSON bundle for the Executive CFO Dashboard v0.2."""
    plan = r["plan"]
    sq = plan.scenarios[plan.scenarios["plan"] == "Status quo"].set_index("scenario")
    pr = plan.scenarios[plan.scenarios["plan"] == "Plan"].set_index("scenario").reindex(sq.index)
    site_cities = r["site_cities"]
    site_names = r["site_names"]
    lg_names = r["lg_names"]
    mc = r["mc_total"]
    cap_by_site = plan.capacity.set_index("site_id")
    per_site_by_id = r["per_site"].set_index("site_id")

    sites_out = []
    for s in r.get("sites_spec", BW_DEMO_CLUSTER):
        cap = cap_by_site.loc[s.site_id] if s.site_id in cap_by_site.index else None
        ps = per_site_by_id.loc[s.site_id] if s.site_id in per_site_by_id.index else None
        sites_out.append({
            "site_id": s.site_id,
            "name": s.name,
            "city": s.city,
            "plz": s.plz,
            "lat": s.lat,
            "lon": s.lon,
            "icu_tier": s.icu_tier or "None",
            "emergency_tier": s.emergency_tier,
            "lgs": int(ps["lgs"]) if ps is not None else 0,
            "vorhaltevolumen_br": round(float(ps["vorhaltevolumen"]), 2) if ps is not None else 0.0,
            "vorhalte_budget_eur": round(float(ps["budget_eur"]), 2) if ps is not None else 0.0,
            "site_open_after": bool(cap["site_open_after"]) if cap is not None else True,
            "bed_util_after": round(float(cap["utilisation_after"]), 4) if cap is not None and pd.notna(cap["utilisation_after"]) else None,
            "or_util_after": round(float(cap["or_utilisation_after"]), 4) if cap is not None and pd.notna(cap["or_utilisation_after"]) else None,
        })

    frontier_out = []
    seen: set[str] = set()
    for row in r["frontier"].itertuples(index=False):
        raw_units = [u.strip() for u in row.units_closed.split(",") if u.strip()]
        added = [u for u in raw_units if u not in seen]
        seen.update(raw_units)
        frontier_out.append({
            "max_closures": int(row.max_closures),
            "closures": int(row.closures),
            "worst_case_ebitda_eur": round(float(row.worst_case_ebitda_eur), 2),
            "gain_eur": round(float(row.gain_eur), 2),
            "units_closed": raw_units,
            "newly_closed_human": [_human_unit_label(u, site_cities, lg_names) for u in added],
            "all_closed_human": [_human_unit_label(u, site_cities, lg_names) for u in raw_units],
        })

    units_out = []
    for row in plan.units.itertuples(index=False):
        units_out.append({
            "site_id": row.site_id,
            "city": site_cities.get(row.site_id, row.site_id),
            "service_group_code": row.service_group_code,
            "lg_name": lg_names.get(row.service_group_code, row.service_group_code),
            "keep": bool(row.keep),
            "cases_now": round(float(row.cases_now), 1),
            "cases_after": round(float(row.cases_after), 1),
            "contribution_now_eur": round(float(row.contribution_now_eur), 2),
            "contribution_after_eur": round(float(row.contribution_after_eur), 2),
            "action": row.action,
        })

    return {
        "schema": "vektor-bw-dashboard-v0.2",
        "is_synthetic_demo": bool(r.get("is_synthetic_demo", True)),
        "disclaimer": SYNTHETIC_DEMO_DISCLAIMER if r.get("is_synthetic_demo", True) else None,
        "cluster_name": r["cluster_name"],
        "land": r.get("land", LAND_BW),
        "land_name": r.get("land_name", "Baden-Württemberg"),
        "lbfw_eur": float(r["lbfw_eur"]),
        "lbfw_label": r["lbfw_label"],
        "catalog_source": r["catalog_source"],
        "calibration_source": r["calibration_source"],
        "cost_source": r["cost_source"],
        "market_source": r["market_source"],
        "headline": {
            "worst_case_ebitda_sq_eur": round(float(sq["ebitda_eur"].min()), 2),
            "worst_case_ebitda_plan_eur": round(float(pr["ebitda_eur"].min()), 2),
            "portfolio_upside_eur": round(float(pr["ebitda_eur"].min() - sq["ebitda_eur"].min()), 2),
            "procurement_recoverable_eur": round(float(r["p_summary"]["recoverable_eur"]), 2),
            "procurement_spend_eur": round(float(r["p_summary"]["spend_benchmarked_eur"]), 2),
            "procurement_pct": round(float(r["p_summary"]["recoverable_pct_of_benchmarked"]), 4),
            "mc_p05_eur": round(float(np.quantile(mc, 0.05)), 2),
            "mc_median_eur": round(float(np.median(mc)), 2),
            "mc_p95_eur": round(float(np.quantile(mc, 0.95)), 2),
            "short_stay_2027_eur": round(float(r["short_stay_totals"]["shock_2027_sameday_eur"]), 2),
            "short_stay_2028_eur": round(float(r["short_stay_totals"]["shock_2028_kurzzeit_eur"]), 2),
            "short_stay_total_eur": round(float(r["short_stay_totals"]["total_short_stay_exposure_eur"]), 2),
            "vorhalte_br_at_risk_2028": round(float(r["short_stay_totals"]["vorhalte_br_at_risk_2028"]), 2),
        },
        "sites": sites_out,
        "retention": r["retention"].to_dict(orient="records"),
        "convergence": r["path"].to_dict(orient="records"),
        "scenarios": [
            {
                "scenario": name,
                "revenue_sq_eur": round(float(sq.loc[name, "revenue_eur"]), 2),
                "ebitda_sq_eur": round(float(sq.loc[name, "ebitda_eur"]), 2),
                "margin_sq": round(float(sq.loc[name, "ebitda_margin"]), 4),
                "ebitda_plan_eur": round(float(pr.loc[name, "ebitda_eur"]), 2),
                "margin_plan": round(float(pr.loc[name, "ebitda_margin"]), 4),
                "delta_eur": round(float(pr.loc[name, "ebitda_eur"] - sq.loc[name, "ebitda_eur"]), 2),
            }
            for name in sq.index
        ],
        "frontier": frontier_out,
        "units": units_out,
        "short_stay_top": r["short_stay_detail"].head(12).to_dict(orient="records"),
        "procurement_top": [
            {
                "product": row.std_product_code,
                "site_id": row.site_id,
                "city": site_cities.get(row.site_id, row.site_id),
                "cost_group": row.inek_cost_group,
                "avg_price": round(float(row.avg_price), 2),
                "p10_price": round(float(row.p_bench), 2),
                "leakage_eur": round(float(row.leakage_eur), 2),
            }
            for row in r["p_top"].itertuples(index=False)
        ],
        "privacy": r["manifest"]["privacy_checks"],
        "warnings": r["warnings"],
    }


def run_state_demo(
    *,
    workdir: Path,
    land: str,
    land_name: str,
    cluster_name: str,
    group_id: str,
    sites_spec: list[BwSiteProfile],
    lbfw_eur: float,
    lbfw_label: str,
    file_prefix: str,
    transition_note: str,
    geography_note: str,
    inek_dir: Path | None = None,
    cost_matrix_path: Path | None = None,
    inek_pub_path: Path | None = None,
    gba_dir: Path | None = None,
    extra_market_note: str = "",
    max_road_km: float = 120.0,
    seed: int = 19,
) -> dict:
    """Federal state-agnostic A + B + C pipeline shared by Baden-Württemberg (DE-BW), Bayern (DE-BY), etc."""
    workdir = Path(workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    inek_folder = Path(inek_dir) if inek_dir else PROJECT_ROOT.parent / "hospitaldata"

    ha_csv, ba_csv, catalog_source = _prepare_catalogs(inek_folder, workdir)
    catalog = load_catalog_csv(ha_csv)

    # Prefer state-filtered InEK DatenBrowser 2025 export, fallback to national 2025 export
    export = None
    calibration_source = "Synthetic Zipf mix (no InEK DatenBrowser export found)"
    if inek_folder.exists():
        state_export = datenbrowser.find_full_year_export(inek_folder, BASIS_YEAR, land=land_name)
        if state_export is not None:
            export = state_export
            calibration_source = f"InEK DatenBrowser {land} {BASIS_YEAR} ({state_export.path.name}, {state_export.cases:,.0f} {land} cases)"
        else:
            nat_export = datenbrowser.find_full_year_export(inek_folder, BASIS_YEAR)
            if nat_export is not None:
                export = nat_export
                calibration_source = f"InEK DatenBrowser DE {BASIS_YEAR} ({nat_export.path.name}, {nat_export.cases:,.0f} cases)"
    drg_stats = export.drg if export is not None else None

    # 1. Hospital side (synthetic cluster cases + § 21 Krankenhausstruktur_Leistungsgruppen)
    profiles = [synth.SiteProfile(s.site_id, s.name, s.lg_cases) for s in sites_spec]
    hospital_dir = workdir / "hospital_side"
    fall_rows, grouping_rows, _ = synth.group_cases(catalog, profiles, year=BASIS_YEAR, seed=seed, drg_stats=drg_stats)
    synth.write_rows(hospital_dir / "Fall.csv", synth.FALL_HEADER, fall_rows)
    synth.write_rows(hospital_dir / "grouping.csv", synth.GROUPING_HEADER, grouping_rows)
    lg_struct_csv = _write_lg_structure_csv(hospital_dir / "Krankenhausstruktur_Leistungsgruppen.csv", sites_spec)

    # 2. Edge Collector v0.2
    edge_out = workdir / "edge_out"
    collector_run = run_collector(
        hospital_dir / "Fall.csv",
        edge_out,
        grouping_csv=hospital_dir / "grouping.csv",
        catalog_csv=ha_csv,
        beleg_catalog_csv=ba_csv,
        lg_structure_csv=lg_struct_csv,
        audit_csv=True,
        write_dpo_memo=True,
    )
    dpo_memo_path = edge_out / "dpo_anonymization_memo.md"
    dpo_memo_path.write_text(
        render_dpo_memo(collector_run.manifest, organization=cluster_name),
        encoding="utf-8",
    )

    # 3. Warehouse
    db_path = workdir / f"warehouse_{file_prefix}.duckdb"
    for leftover in (db_path, db_path.with_name(db_path.name + ".wal")):
        if leftover.exists():
            leftover.unlink()
    con = warehouse.connect(db_path)
    warehouse.load_service_groups(con)
    warehouse.load_drg_catalog(con, ha_csv, "aG-DRG 2027 HA")
    warehouse.load_edge_outputs(con, edge_out)
    lg_structure_rows = warehouse.load_lg_structure(con, edge_out, land, TARGET_YEAR)

    client_ids = {s.site_id for s in sites_spec}
    client_basis = con.execute(
        """
        SELECT site_id, service_group_code, CAST(valued_case_count AS DOUBLE) AS cases, sum_vorhalte_br AS sum_vbr
        FROM fact_site_service_year
        WHERE data_year = ? AND care_setting = 'INPATIENT' AND NOT is_suppressed AND valued_case_count > 0
        """,
        [BASIS_YEAR],
    ).df()

    tag = file_prefix.upper()
    if inek_pub_path is not None and Path(inek_pub_path).exists():
        pub = inek_pub.read_inek_publication(
            Path(inek_pub_path),
            target_year=TARGET_YEAR,
            basis_data_year=BASIS_YEAR,
            default_land=land,
            land_filter=land,
            client_site_ids=client_ids,
        )
        warehouse.load_frame(con, "dim_site", pub.sites)
        warehouse.load_inek_publication(con, pub.assignments, pub.site_basis, pub.land_volumes)
        market_source = f"INEK_PUBLICATION ({Path(inek_pub_path).name})"
    else:
        market_rows, pot_rows = synth.external_market(client_basis, land, seed=seed + 10, pool_size=28)
        externals = sorted(set(market_rows.loc[~market_rows["is_client"], "site_id"]))
        dim_rows = [
            {
                "site_id": s.site_id, "site_name": s.name, "group_id": group_id,
                "is_client": True, "region_code": land, "emergency_tier": s.emergency_tier,
                "icu_tier": s.icu_tier, "data_source": "EDGE_S21", "valid_from": date(TARGET_YEAR, 1, 1),
            }
            for s in sites_spec
        ] + [
            {
                "site_id": ext_id, "site_name": f"{tag}-Wettbewerber {ext_id[-2:]}",
                "group_id": f"{tag}-EXT-{ext_id[-2:]}", "is_client": False, "region_code": land,
                "data_source": f"SYNTHETIC_{tag}_PROXY", "valid_from": date(TARGET_YEAR, 1, 1),
            }
            for ext_id in externals
        ]
        warehouse.load_frame(con, "dim_site", pd.DataFrame(dim_rows))
        warehouse.load_frame(
            con, "ref_lg_assignment",
            market_rows.assign(target_year=TARGET_YEAR, source=f"SYNTHETIC_{tag}_PROXY")[
                ["land", "target_year", "site_id", "service_group_code", "assigned", "plan_cases", "source"]
            ],
        )
        ext = market_rows[~market_rows["is_client"]]
        warehouse.load_frame(con, "ref_site_lg_basis", pd.DataFrame({
            "land": land, "data_year": BASIS_YEAR, "site_id": ext["site_id"],
            "service_group_code": ext["service_group_code"], "case_count": ext["cases_prev"],
            "sum_vorhalte_br": ext["vbr_prev"], "source": f"SYNTHETIC_{tag}_PROXY",
        }))
        warehouse.load_frame(con, "ref_land_lg_volume", pot_rows.rename(columns={"pot_vbr": "vorhaltevolumen_br"}).assign(
            target_year=TARGET_YEAR, basis_data_year=2024, source=f"SYNTHETIC_{tag}_PROXY"
        ))
        market_source = f"SYNTHETIC_{tag}_PROXY (ready for Feb-28 InEK drop via --inek-pub)"

    if extra_market_note:
        market_source += f" | {extra_market_note}"

    if gba_dir is not None and Path(gba_dir).exists():
        gba_sites = gba_qb.load_qb_directory(Path(gba_dir), region_code=land)
        if len(gba_sites):
            market_source += f" + G-BA XML ({len(gba_sites)} {tag} sites)"

    warehouse.load_frame(con, "ref_land_base_rate", pd.DataFrame(
        [{"land": land, "year": TARGET_YEAR, "lbfw_eur": lbfw_eur, "source": lbfw_label}]
    ))
    est_cluster_rev = float(
        con.execute(
            """
            SELECT COALESCE(SUM(sum_vorhalte_br + sum_rdrg_br), 0.0)
            FROM fact_site_service_year
            WHERE data_year = ? AND care_setting = 'INPATIENT' AND NOT is_suppressed
            """,
            [BASIS_YEAR],
        ).fetchall()[0][0]
    ) * lbfw_eur
    target_supply_spend = max(5_000_000.0, 0.17 * est_cluster_rev)
    warehouse.load_frame(
        con,
        "fact_procurement_lines",
        synth.procurement_lines([s.site_id for s in sites_spec], seed=seed - 2, target_spend_eur=target_supply_spend),
    )

    # 4. Engine F + Short-Stay Shock
    market = warehouse.market(con, land, TARGET_YEAR, BASIS_YEAR)
    pots = warehouse.pots(con, land, TARGET_YEAR)
    lbfw = warehouse.base_rate(con, land, TARGET_YEAR)
    alloc = engine_f.allocate(market, pots, lbfw)
    client = alloc[alloc["is_client"]]
    per_site = client.groupby("site_id", as_index=False).agg(
        lgs=("service_group_code", "nunique"), vorhaltevolumen=("vorhaltevolumen", "sum"),
        budget_eur=("vorhaltebudget_eur", "sum"),
    )
    target_eur = float(client["vorhaltebudget_eur"].sum())
    baseline_eur = float(client["vbr_prev"].sum() * lbfw)
    path = engine_f.convergence_path(target_eur, baseline_eur)
    stress = engine_f.stress_test(market, pots, lbfw)
    mc_by_lg, mc_total = engine_f.monte_carlo(market, pots, lbfw)
    stay_df = warehouse.stay_buckets(con, BASIS_YEAR)
    ss_detail, ss_totals = short_stay_shock(stay_df, lbfw)

    # 5. Consolidation Optimiser (Real coordinates retention + Sprint 2A constraints + InEK Cost Matrix)
    units_df = warehouse.client_units(con, BASIS_YEAR)
    economics, lg_rules, site_table, _ = synth.consolidation_inputs(units_df, lbfw, seed=seed)

    resolved_cm = (
        Path(cost_matrix_path)
        if cost_matrix_path is not None and Path(cost_matrix_path).exists()
        else (cost_matrix.find_report_browser_cost_file(inek_folder, department="HA") if inek_folder.exists() else None)
    )
    cost_source = "Illustrative LG cost ratios (no InEK Report-Browser cost file found)"
    if resolved_cm is not None:
        cm = cost_matrix.read_cost_matrix(resolved_cm, inflation_factor=1.06)
        warehouse.load_drg_cost_norm(con, cm, resolved_cm.stem)
        econ_norm, _ = cost_matrix.build_unit_economics(
            warehouse.service_lg_year(con, BASIS_YEAR),
            warehouse.service_drg_year(con, BASIS_YEAR),
            cost_matrix=cm,
        )
        merged_e = economics.merge(
            econ_norm[["site_id", "service_group_code", "var_cost_per_case", "other_fixed_eur", "or_minutes_per_case"]],
            on=["site_id", "service_group_code"],
            how="left",
            suffixes=("_fallback", "_norm"),
        )
        for col in ("var_cost_per_case", "other_fixed_eur", "or_minutes_per_case"):
            merged_e[col] = merged_e[f"{col}_norm"].fillna(merged_e[f"{col}_fallback"])
        economics = merged_e[
            ["site_id", "service_group_code", "rdrg_per_case", "los_days",
             "var_cost_per_case", "other_fixed_eur", "or_minutes_per_case"]
        ].copy()

        u_eval = units_df.merge(economics[["site_id", "service_group_code", "var_cost_per_case",
                                           "other_fixed_eur", "or_minutes_per_case"]],
                                on=["site_id", "service_group_code"], how="left")
        or_used = (u_eval["cases"] * u_eval["or_minutes_per_case"]).groupby(u_eval["site_id"]).sum()
        site_table["or_minutes"] = site_table["site_id"].map(or_used / 0.82 * 0.90)

        by_lg = lg_rules.set_index("service_group_code")
        rev = (u_eval["sum_vorhalte_br"] + u_eval["sum_rdrg_br"]) * lbfw
        specs = np.maximum(
            u_eval["service_group_code"].map(by_lg["min_specialist_fte"]).astype(float),
            u_eval["cases"] / u_eval["service_group_code"].map(by_lg["cases_per_specialist_fte"]),
        )
        contrib = (
            rev - u_eval["var_cost_per_case"] * u_eval["cases"]
            - specs * synth.COST_PER_SPECIALIST_FTE_ILLUSTRATIVE
            - u_eval["other_fixed_eur"]
        )
        per_s = pd.DataFrame({"site_id": u_eval["site_id"], "revenue": rev, "contribution": contrib}).groupby("site_id").sum()
        target_margin = 0.01 + 0.04 * per_s["revenue"] / per_s["revenue"].max()
        recal_oh = (per_s["contribution"] - target_margin * per_s["revenue"]).clip(lower=0.0)
        site_table["overhead_eur"] = site_table["site_id"].map(recal_oh).fillna(0.0)
        site_table["site_closure_cost_eur"] = (site_table["overhead_eur"] * synth.SITE_CLOSURE_COST_SHARE_ILLUSTRATIVE).round(2)
        cost_source = f"InEK Report-Browser 2024->2026 ex-Pflege ({resolved_cm.name}, x1.06 indexed)"

    coord_df = pd.DataFrame([{"site_id": s.site_id, "lat": s.lat, "lon": s.lon, "icu_tier": s.icu_tier} for s in sites_spec])
    retention = gba_qb.retention_from_coordinates(coord_df, max_road_km=max_road_km)
    site_table["icu_tier"] = site_table["site_id"].map(dict(zip(coord_df["site_id"], coord_df["icu_tier"])))

    portfolio = market.loc[market["is_client"] & market["assigned"], ["site_id", "service_group_code"]]
    gaps = anlage1.site_requirement_gaps(portfolio, site_icu_tiers=dict(zip(coord_df["site_id"], coord_df["icu_tier"])))

    settings = consolidation.Settings(
        cost_per_specialist_fte=synth.COST_PER_SPECIALIST_FTE_ILLUSTRATIVE,
        retention=retention[["from_site", "to_site", "retention"]],
        transition_cost_eur=synth.TRANSITION_COST_ILLUSTRATIVE,
        max_growth=0.50,
        allow_site_closure=True,
        max_fte_hire_site=4.0,
        staff_transfer_rate=0.50,
    )
    plan = consolidation.optimise(market, pots, lbfw, economics, lg_rules, site_table, settings)
    frontier = consolidation.closure_frontier(market, pots, lbfw, economics, lg_rules, site_table, settings)

    # 6. Engine P
    site_tbl, product_tbl, excluded = engine_p.price_dispersion(warehouse.procurement(con), annualise_months=12)
    p_summary = engine_p.summary(site_tbl, product_tbl, excluded)
    con.close()

    site_cities = {s.site_id: s.city for s in sites_spec}
    lg_names = _lg_names()

    is_synthetic_demo = inek_pub_path is None
    results = {
        "is_synthetic_demo": is_synthetic_demo,
        "land": land,
        "land_name": land_name,
        "sites_spec": sites_spec,
        "transition_note": transition_note,
        "geography_note": geography_note,
        "cluster_name": cluster_name,
        "site_names": {s.site_id: s.name for s in sites_spec},
        "site_cities": site_cities,
        "lg_names": lg_names,
        "catalog_source": catalog_source,
        "calibration_source": calibration_source,
        "cost_source": cost_source,
        "lbfw_eur": lbfw,
        "lbfw_label": lbfw_label,
        "market_source": market_source,
        "manifest": collector_run.manifest,
        "local_audit": collector_run.local_audit,
        "lg_structure_rows": lg_structure_rows,
        "dpo_memo_path": dpo_memo_path,
        "retention": retention,
        "per_site": per_site,
        "path": path,
        "stress": stress,
        "mc_by_lg": mc_by_lg,
        "mc_total": mc_total,
        "short_stay_detail": ss_detail,
        "short_stay_totals": ss_totals,
        "gaps": gaps,
        "plan": plan,
        "frontier": frontier,
        "p_summary": p_summary,
        "p_top": site_tbl.head(10),
        "p_flagged": product_tbl[product_tbl["uom_suspect"]],
        "warnings": list(plan.warnings),
    }

    dashboard_payload = build_dashboard_payload(results)
    (workdir / f"{file_prefix}_cfo_brief.md").write_text(render_cfo_brief(results), encoding="utf-8")
    (workdir / f"{file_prefix}_report.md").write_text(render_bw_report(results), encoding="utf-8")
    (workdir / f"{file_prefix}_dashboard_data.json").write_text(
        json.dumps(dashboard_payload, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    return results


def run_bw_demo(
    workdir: Path,
    inek_dir: Path | None = None,
    lbfw_mode: str = "2026_vdek",
    cost_matrix_path: Path | None = None,
    inek_pub_path: Path | None = None,
    gba_dir: Path | None = None,
) -> dict:
    """Run the complete A + B + C Baden-Württemberg synthetic model pipeline end-to-end."""
    if lbfw_mode == "2026_tarif":
        lbfw_eur = LBFW_BW_2026_TARIF_VDEK
        lbfw_label = "2026 BW LBFW inkl. Tarifrate (vdek Stand 30.09.2026)"
    elif lbfw_mode == "2027_projected":
        lbfw_eur = LBFW_BW_2027_PROJECTED
        lbfw_label = "2027 illustrative (+3.42% Veränderungswert DRG)"
    else:
        lbfw_eur = LBFW_BW_2026_VDEK
        lbfw_label = "2026 BW LBFW ohne Ausgleiche (vdek 28.05.2026)"
    return run_state_demo(
        workdir=workdir,
        land=LAND_BW,
        land_name="Baden-Württemberg",
        cluster_name="Modellverbund Schwarzwald-Bodensee (Synthetisches BW-Modell)",
        group_id="SYNTH-BW-MODEL",
        sites_spec=BW_DEMO_CLUSTER,
        lbfw_eur=lbfw_eur,
        lbfw_label=lbfw_label,
        file_prefix="bw",
        transition_note="Transition planning horizon (2027–2030)",
        geography_note="across rural Schwarzwald-Bodensee driving-distance retention limits (Standort A stays insulated across the >120 km ridge)",
        inek_dir=inek_dir,
        cost_matrix_path=cost_matrix_path,
        inek_pub_path=inek_pub_path,
        gba_dir=gba_dir,
        max_road_km=120.0,
        seed=19,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="vektor-demo-bw", description=__doc__.splitlines()[0])
    parser.add_argument("--workdir", type=Path, default=PROJECT_ROOT / "data" / "demo_bw")
    parser.add_argument("--inek-dir", type=Path, help="folder with InEK 2027 catalogs and DatenBrowser exports")
    parser.add_argument(
        "--lbfw-mode",
        choices=["2026_vdek", "2026_tarif", "2027_projected"],
        default="2026_vdek",
    )
    parser.add_argument("--cost-matrix", type=Path, help="optional InEK Report-Browser cost matrix (.xlsx/.csv)")
    parser.add_argument("--inek-pub", type=Path, help="optional InEK per-Träger Vorhaltevolumen publication file")
    parser.add_argument("--gba-dir", type=Path, help="optional folder of G-BA Qualitätsbericht XML files")
    args = parser.parse_args(argv)
    sys.stdout.reconfigure(encoding="utf-8")
    run_bw_demo(args.workdir, args.inek_dir, args.lbfw_mode, args.cost_matrix, args.inek_pub, args.gba_dir)
    print((args.workdir / "bw_cfo_brief.md").read_text(encoding="utf-8"))
    print(json.dumps({
        "cfo_brief": str(args.workdir / "bw_cfo_brief.md"),
        "technical_report": str(args.workdir / "bw_report.md"),
        "dpo_memo": str(args.workdir / "edge_out" / "dpo_anonymization_memo.md"),
        "dashboard_json": str(args.workdir / "bw_dashboard_data.json"),
    }))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
