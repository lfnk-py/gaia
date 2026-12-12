"""Executive CFO Brief, technical report, dashboard JSON, and offline HTML renderer.

All presentation artefacts are rendered from the same run result / dashboard payload so the HTML
Executive Brief can never drift from the underlying engine calculations.
"""

from __future__ import annotations

import csv
import io
import json
from importlib import resources

import numpy as np
import pandas as pd

from vektor_alloc import engine_p

SYNTHETIC_DEMO_DISCLAIMER = (
    "SYNTHETIC MODEL DEMONSTRATION: All hospital names, case counts, financials, and consolidation "
    "scenarios below are fictional model outputs generated for methodology review only. They do not "
    "describe any real hospital operator or facility."
)


def _eur(v: float) -> str:
    return f"{v:,.0f} €"


def _eur2(v: float) -> str:
    return f"{v:,.2f} €"


def lg_names_map() -> dict[str, str]:
    text = resources.files("vektor_alloc").joinpath("data/lg_catalog_2026_2027.csv").read_text(encoding="utf-8")
    return {r["service_group_code"]: r["lg_name"] for r in csv.DictReader(io.StringIO(text))}


def human_unit_label(code_pair: str, site_cities: dict[str, str], lg_names: dict[str, str]) -> str:
    if "/" not in code_pair:
        return code_pair
    site_id, lg = code_pair.split("/", 1)
    return f"{site_cities.get(site_id, site_id)} — {lg_names.get(lg, lg)}"


def _md_table(frame: pd.DataFrame, columns: dict[str, str], formats: dict | None = None) -> str:
    formats = formats or {}
    lines = ["| " + " | ".join(columns.values()) + " |", "|" + "---|" * len(columns)]
    for row in frame.itertuples(index=False):
        cells = [formats[k](getattr(row, k)) if k in formats else str(getattr(row, k)) for k in columns]
        lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines)


def build_dashboard_payload(r: dict) -> dict:
    """Serialize a state run into the canonical JSON bundle consumed by render_executive_html()."""
    plan = r["plan"]
    sq = plan.scenarios[plan.scenarios["plan"] == "Status quo"].set_index("scenario")
    pr = plan.scenarios[plan.scenarios["plan"] == "Plan"].set_index("scenario").reindex(sq.index)
    site_cities = r["site_cities"]
    lg_names = r["lg_names"]
    mc = r["mc_total"]
    cap_by_site = plan.capacity.set_index("site_id")
    per_site_by_id = r["per_site"].set_index("site_id")
    cap_lo, cap_hi = engine_p.DEFAULT_CAPTURE_RANGE
    p_max = float(r["p_summary"]["recoverable_eur"])

    sites_out = []
    for s in r["sites_spec"]:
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
            "newly_closed_human": [human_unit_label(u, site_cities, lg_names) for u in added],
            "all_closed_human": [human_unit_label(u, site_cities, lg_names) for u in raw_units],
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

    released_oh = float(pr["released_overhead_eur"].iloc[0]) if "released_overhead_eur" in pr else 0.0
    site_close_cost = float(pr["site_closure_cost_eur"].iloc[0]) if "site_closure_cost_eur" in pr else 0.0
    em_ded = float(pr["emergency_deduction_eur"].iloc[0]) if "emergency_deduction_eur" in pr else 0.0

    return {
        "schema": "vektor-dashboard-v0.3",
        "is_synthetic_demo": bool(r.get("is_synthetic_demo", True)),
        "disclaimer": SYNTHETIC_DEMO_DISCLAIMER if r.get("is_synthetic_demo", True) else None,
        "land_approval_note": (
            "All consolidation moves are restructuring proposals requiring Land Leistungsgruppen "
            "assignment approval (Feststellungsbescheid under KHAG)."
        ),
        "cluster_name": r["cluster_name"],
        "land": r["land"],
        "land_name": r["land_name"],
        "lbfw_eur": float(r["lbfw_eur"]),
        "lbfw_label": r["lbfw_label"],
        "catalog_source": r["catalog_source"],
        "calibration_source": r["calibration_source"],
        "cost_source": r["cost_source"],
        "market_source": r["market_source"],
        "model_assumptions": {
            "transition_cost_per_closed_unit_eur": float(r["transition_cost_eur"]),
            "emergency_tier_policy": r["emergency_tier_policy"],
            "procurement_capture_range": [cap_lo, cap_hi],
            "engine_f_validation_status": "Unvalidated model output until checked against post-28.02.2027 InEK publication",
        },
        "headline": {
            "worst_case_ebitda_sq_eur": round(float(sq["ebitda_eur"].min()), 2),
            "worst_case_ebitda_plan_eur": round(float(pr["ebitda_eur"].min()), 2),
            "portfolio_upside_eur": round(float(pr["ebitda_eur"].min() - sq["ebitda_eur"].min()), 2),
            "released_overhead_eur": round(released_oh, 2),
            "site_closure_cost_eur": round(site_close_cost, 2),
            "net_released_overhead_eur": round(released_oh - site_close_cost, 2),
            "emergency_deduction_eur": round(em_ded, 2),
            "procurement_max_gap_p10_eur": round(p_max, 2),
            "procurement_realistic_low_eur": round(p_max * cap_lo, 2),
            "procurement_realistic_high_eur": round(p_max * cap_hi, 2),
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
                "released_overhead_eur": round(float(pr.loc[name, "released_overhead_eur"]), 2),
                "site_closure_cost_eur": round(float(pr.loc[name, "site_closure_cost_eur"]), 2),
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


def render_cfo_brief(r: dict) -> str:
    """Plain-language 1-page Executive Brief with explicit synthetic & Land-approval disclosures."""
    plan = r["plan"]
    sq = plan.scenarios[plan.scenarios["plan"] == "Status quo"].set_index("scenario")
    pr = plan.scenarios[plan.scenarios["plan"] == "Plan"].set_index("scenario")
    worst_sq = float(sq["ebitda_eur"].min())
    worst_pr = float(pr["ebitda_eur"].min())
    ebitda_lift = worst_pr - worst_sq
    top3 = r["frontier"].iloc[min(3, len(r["frontier"]) - 1)]
    p = r["p_summary"]
    cap_lo, cap_hi = engine_p.DEFAULT_CAPTURE_RANGE
    p_max = float(p["recoverable_eur"])
    ss = r["short_stay_totals"]
    mc = r["mc_total"]
    p05_mc = float(np.quantile(mc, 0.05))
    closed_sites = [row.site_id for row in plan.capacity.itertuples(index=False) if not row.site_open_after]
    released_oh = float(pr["released_overhead_eur"].iloc[0]) if "released_overhead_eur" in pr else 0.0
    site_close_cost = float(pr["site_closure_cost_eur"].iloc[0]) if "site_closure_cost_eur" in pr else 0.0
    site_names = r["site_names"]
    site_cities = r["site_cities"]
    lg_names = r["lg_names"]

    is_synth = r.get("is_synthetic_demo", True)
    tag = " *(synthetic model)*" if is_synth else ""
    banner = f"> **{SYNTHETIC_DEMO_DISCLAIMER}**\n\n" if is_synth else ""

    top_moves = r["frontier"].iloc[1:4]
    move_bullets = []
    seen: set[str] = set()
    for row in top_moves.itertuples(index=False):
        units = [u.strip() for u in row.units_closed.split(",") if u.strip()]
        added = [u for u in units if u not in seen]
        seen.update(units)
        human = [human_unit_label(u, site_cities, lg_names) for u in (added if added else units)]
        move_bullets.append(
            f"* **Proposal {row.closures} — {', '.join(human)}:** Cumulative worst-case EBITDA gain **+{_eur(row.gain_eur)}/yr**{tag}"
        )

    overhead_line = (
        f"Includes **{_eur(released_oh)}/yr** released site overhead net of **{_eur(site_close_cost)}/yr** "
        f"annualised site closure cost (net **{_eur(released_oh - site_close_cost)}/yr**)."
        if closed_sites else
        "No full-site closure proposed; all sites remain open with active G-BA emergency-tier core LGs protected."
    )

    return f"""# Executive Brief — {r['land_name']} Hospital Reform (2027–2030)

{banner}**Model Portfolio:** {r['cluster_name']} (`{r['land']}`, {len(r['site_names'])} sites)
**Base Rate Used:** `{_eur2(r['lbfw_eur'])}` ({r['lbfw_label']}) | **Cost Base:** `{r['cost_source']}`
**Case-Mix Calibration:** `{r['calibration_source']}` | **Market Source:** `{r['market_source']}`
**Model Guardrails:** Transition cost `{_eur(r['transition_cost_eur'])}/closed unit/yr` | Emergency-tier policy: `{r['emergency_tier_policy']}`

---

## The Three Numbers That Matter{tag}

| Lever | Modelled Impact / Exposure{tag} | Method & Regulatory Notes |
|---|---:|---|
| **1. Portfolio Restructuring Proposal** | **+{_eur(ebitda_lift)} / year** (worst-case EBITDA) | Proposals subject to **Land LG approval** under KHAG; {r['transition_note']} |
| **2. Maximum Gap to Internal P10 (Upper Bound)** | **{_eur(p_max)} / year** ({p['recoverable_pct_of_benchmarked']:.1%} of spend); realistic 40–60 % capture: **{_eur(p_max * cap_lo)}–{_eur(p_max * cap_hi)}/yr** | Strictly group-internal (§ 1 GWB); actual capture depends on contracts, volumes & product equivalence{"; synthetic supply spend sized at 17% of DRG revenue" if is_synth else ""} |
| **3. Unhedged Reform & Sensitivity Exposure** | **{_eur(p05_mc)}** competitor P5 shock + **-{_eur(ss['total_short_stay_exposure_eur'])}** short-stay sensitivity | Engine F unvalidated until post-28.02.2027 InEK release; short-stay discounts are hypothetical sensitivity assumptions (§ 17b Abs. 2a KHG) |

---

## Top 3 Restructuring Proposals (First {int(top3['closures'])} Proposals Capture +{_eur(top3['gain_eur'])}/yr{tag})

{chr(10).join(move_bullets) if move_bullets else "* No profitable closures under current constraints."}

* **Full optimal proposal** moves worst-case EBITDA from **{_eur(worst_sq)}** to **{_eur(worst_pr)}**{tag} {r['geography_note']}.
* **Full-site impact:** {", ".join(site_names.get(s, s) for s in closed_sites) if closed_sites else f"All {len(r['site_names'])} sites remain open."} {overhead_line}
* **Governance notice:** Under KHAG, hospitals cannot unilaterally move or drop assigned *Leistungsgruppen*; each move is an operational proposal requiring a Land *Feststellungsbescheid*.

## Privacy & Validation Gate

* **On-premise Edge Collector (`k >= 5`):** Processes § 21 files strictly inside the hospital network with hard `k >= 5` floor, disjoint local audit folder, protected spill temp directory, and fixed non-overlapping export periods. Written DPO / legal counsel sign-off (`docs/PRIVACY_LEGAL_REVIEW_BRIEF.md`) is required before running on live patient data.
* **Post-28.02.2027 Engine F Validation:** Once InEK publishes {r['land_name']}'s official per-*Träger* 2027 *Vorhaltevolumen*, `engine_f.validate_against_publication()` will verify and publish the exact model error.
"""


def render_technical_report(r: dict) -> str:
    """Full technical A + B + C report for medical controlling and DPO reviewers."""
    plan = r["plan"]
    sq = plan.scenarios[plan.scenarios["plan"] == "Status quo"].set_index("scenario")
    pr = plan.scenarios[plan.scenarios["plan"] == "Plan"].set_index("scenario").reindex(sq.index)
    comp = pd.DataFrame({
        "scenario": sq.index,
        "revenue": sq["revenue_eur"].to_numpy(),
        "sq": [f"{_eur(e)} ({m:.1%})" for e, m in zip(sq["ebitda_eur"], sq["ebitda_margin"])],
        "plan": [f"{_eur(e)} ({m:.1%})" for e, m in zip(pr["ebitda_eur"], pr["ebitda_margin"])],
        "released_oh": pr["released_overhead_eur"].to_numpy(),
        "site_close": pr["site_closure_cost_eur"].to_numpy(),
        "delta": (pr["ebitda_eur"] - sq["ebitda_eur"]).to_numpy(),
    })
    ss_tbl = r["short_stay_detail"].head(10)
    ss_tot = r["short_stay_totals"]
    p = r["p_summary"]
    cap_lo, cap_hi = engine_p.DEFAULT_CAPTURE_RANGE
    checks = r["manifest"]["privacy_checks"]
    ret_tbl = r["retention"]

    lines = [
        f"# Vektor-Alloc v0.3 — {r['land_name']} ({r['land']}) Technical Report",
        "",
        *([f"> **{SYNTHETIC_DEMO_DISCLAIMER}**", ""] if r.get("is_synthetic_demo", True) else []),
        f"**Cluster:** {r['cluster_name']} | **Catalog:** {r['catalog_source']} | "
        f"**LBFW:** {_eur2(r['lbfw_eur'])} ({r['lbfw_label']}) | **Cost Base:** {r['cost_source']} | "
        f"**Calibration:** {r['calibration_source']} | **Market Source:** {r['market_source']}",
        "",
        "## 1. Edge Collector v0.3 & Privacy Checks",
        "",
        f"k = {checks['k_threshold']} (hard floor {checks.get('k_floor_enforced', 5)}) | "
        f"smallest published cells: `{checks['smallest_published_cell']}` | "
        f"secondary suppression: `{checks['secondary_suppression']}` | "
        f"stay-bucket parent lock: `{checks['stay_bucket_parent_lock']}` | "
        f"export-period policy: `{checks.get('export_period_policy')}` ({checks.get('release_period_check')}) | "
        f"LG structure rows: `{r['lg_structure_rows']}`.",
        "",
        f"DPO review specification generated outside `edge/` at `{r['dpo_memo_path'].name}`.",
        "",
        f"## 2. {r['land_name']} Geographic Retention & Vorhalte 2027–2030 (Unvalidated Model Output)",
        "",
        "Road-adjusted inter-site distances (Haversine x 1.28):",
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
        "## 3. Short-Stay & Kurzzeitfallpauschalen Sensitivity (§ 17b Abs. 2a KHG — Hypothetical Parameters)",
        "",
        f"2027 same-day EBM sensitivity: **-{_eur(ss_tot['shock_2027_sameday_eur'])}** | "
        f"2028 *Kurzzeitfallpauschalen* sensitivity: **-{_eur(ss_tot['shock_2028_kurzzeit_eur'])}** | "
        f"Vorhalte-BR at risk: **{ss_tot['vorhalte_br_at_risk_2028']:,.1f} BR**.",
        "",
        _md_table(ss_tbl, {
            "site_id": "Site", "service_group_code": "LG",
            "cases_0_nights": "0-Night Cases", "cases_1_2_nights": "1–2 Night Cases",
            "shock_2027_sameday_eur": "2027 Same-Day", "shock_2028_kurzzeit_eur": "2028 Kurzzeit",
        }, {
            "cases_0_nights": lambda v: f"{v:,.0f}", "cases_1_2_nights": lambda v: f"{v:,.0f}",
            "shock_2027_sameday_eur": _eur, "shock_2028_kurzzeit_eur": _eur,
        }),
        "",
        "## 4. Consolidation Proposals (Requires Land Approval Under KHAG)",
        "",
        f"Transition cost: **{_eur(r['transition_cost_eur'])}/closed unit/yr** | "
        f"Emergency-tier policy: **`{r['emergency_tier_policy']}`** | "
        f"Cost base: **`{r['cost_source']}`**.",
        "",
        _md_table(comp, {
            "scenario": "Rival Scenario", "revenue": "Revenue SQ", "sq": "EBITDA SQ",
            "plan": "EBITDA Proposal", "released_oh": "Released Overhead",
            "site_close": "Site Closure Cost", "delta": "Net Change",
        }, {"revenue": _eur, "released_oh": _eur, "site_close": _eur, "delta": _eur}),
        "",
        f"Solver status: **{plan.status}** | MILP estimate: {_eur(plan.objective_milp_eur)} | "
        f"Exact Engine F score: {_eur(plan.worst_case('Plan'))}.",
        "",
        "Post-proposal site utilisation (beds, OR minutes, open status):",
        "",
        _md_table(plan.capacity, {
            "site_id": "Site", "site_open_after": "Open", "utilisation_after": "Bed Util.",
            "or_utilisation_after": "OR Util.",
        }, {
            "utilisation_after": lambda v: f"{v:.0%}" if pd.notna(v) else "n/a",
            "or_utilisation_after": lambda v: f"{v:.0%}" if pd.notna(v) else "n/a",
        }),
        "",
        "Closure frontier (proposals requiring Land approval):",
        "",
        _md_table(r["frontier"], {"max_closures": "Max Closures", "closures": "Closures",
                                  "gain_eur": "Worst-Case Gain", "units_closed": "Units Proposed"},
                  {"gain_eur": _eur}),
        "",
        "## 5. Engine P — Maximum Gap to Internal P10 (Strictly Single-Group Internal)",
        "",
        f"{p['products_benchmarked']} of {p['products']} products benchmarked. "
        f"Maximum gap to internal P10 (upper bound): **{_eur(p['recoverable_eur'])}/yr** "
        f"({p['recoverable_pct_of_benchmarked']:.1%} of {_eur(p['spend_benchmarked_eur'])}); "
        f"realistic {cap_lo:.0%}–{cap_hi:.0%} capture range: "
        f"**{_eur(p['recoverable_eur'] * cap_lo)}–{_eur(p['recoverable_eur'] * cap_hi)}/yr**.",
        "",
    ]
    if r["warnings"]:
        lines += ["## 6. Model & Compliance Notes", ""] + [f"* {w}" for w in r["warnings"]] + [""]
    return "\n".join(lines)


_HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="de">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>Vektor-Alloc — Executive CFO Brief (v0.3.1)</title>
<style>
  :root {
    --bg: #f6f7f9; --surface: #ffffff; --ink: #0f172a; --muted: #475569; --border: #e2e8f0;
    --accent: #0f4c81; --accent-soft: #e8f1fa; --pos: #0f766e; --pos-soft: #e6f6f4;
    --neg: #b91c1c; --neg-soft: #feecec; --warn: #92400e; --warn-bg: #fef3c7; --warn-border: #f59e0b;
    --radius: 10px; --shadow: 0 1px 2px rgba(15,23,42,0.05), 0 4px 12px rgba(15,23,42,0.03);
  }
  * { box-sizing: border-box; }
  body { margin: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Arial, sans-serif; background: var(--bg); color: var(--ink); line-height: 1.5; }
  .banner { background: var(--warn-bg); border-bottom: 2px solid var(--warn-border); color: var(--warn); padding: 10px 24px; font-size: 13px; font-weight: 600; text-align: center; }
  .banner.hidden { display: none; }
  header { background: var(--surface); border-bottom: 1px solid var(--border); position: sticky; top: 0; z-index: 20; }
  .header-inner { max-width: 1180px; margin: 0 auto; padding: 14px 24px; display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 12px; }
  .brand { display: flex; align-items: baseline; gap: 10px; }
  .brand h1 { margin: 0; font-size: 18px; letter-spacing: -0.02em; font-weight: 700; }
  .badge { font-size: 11px; font-weight: 600; padding: 2px 8px; border-radius: 999px; background: var(--accent-soft); color: var(--accent); text-transform: uppercase; letter-spacing: 0.04em; }
  .controls { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
  .segmented { display: inline-flex; background: var(--bg); border: 1px solid var(--border); border-radius: 8px; padding: 2px; }
  .segmented button { border: 0; background: transparent; padding: 6px 12px; font-size: 13px; font-weight: 600; color: var(--muted); border-radius: 6px; cursor: pointer; }
  .segmented button.active { background: var(--surface); color: var(--ink); box-shadow: 0 1px 2px rgba(15,23,42,0.08); }
  .btn { border: 1px solid var(--border); background: var(--surface); color: var(--ink); padding: 7px 12px; border-radius: 8px; font-size: 13px; font-weight: 600; cursor: pointer; }
  main { max-width: 1180px; margin: 0 auto; padding: 24px; }
  .meta-bar { display: flex; flex-wrap: wrap; gap: 8px 18px; font-size: 12.5px; color: var(--muted); margin-bottom: 16px; }
  .meta-bar strong { color: var(--ink); }
  .notice { background: var(--accent-soft); border: 1px solid #bfdbfe; color: #1e3a5f; border-radius: 8px; padding: 10px 14px; font-size: 12.5px; margin-bottom: 18px; }
  .grid-3 { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 16px; margin-bottom: 20px; }
  .grid-2 { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 16px; margin-bottom: 20px; }
  @media (max-width: 860px) { .grid-3, .grid-2 { grid-template-columns: 1fr; } }
  .card { background: var(--surface); border: 1px solid var(--border); border-radius: var(--radius); padding: 20px; box-shadow: var(--shadow); }
  .kpi-label { font-size: 12px; font-weight: 700; text-transform: uppercase; letter-spacing: 0.05em; color: var(--muted); }
  .kpi-value { font-size: 26px; font-weight: 800; letter-spacing: -0.02em; margin: 6px 0 4px; }
  .kpi-value.pos { color: var(--pos); }
  .kpi-value.neg { color: var(--neg); }
  .kpi-sub { font-size: 12.5px; color: var(--muted); }
  h2 { margin: 0 0 12px; font-size: 16px; font-weight: 700; }
  .subhead { font-size: 13px; color: var(--muted); margin: -6px 0 14px; }
  .stepper-row { display: flex; align-items: center; gap: 14px; margin-bottom: 14px; flex-wrap: wrap; }
  input[type="range"] { flex: 1; min-width: 180px; accent-color: var(--accent); }
  .pill { display: inline-block; padding: 3px 9px; border-radius: 999px; font-size: 12px; font-weight: 600; }
  .pill.pos { background: var(--pos-soft); color: var(--pos); }
  .pill.neg { background: var(--neg-soft); color: var(--neg); }
  .pill.neutral { background: var(--bg); color: var(--muted); border: 1px solid var(--border); }
  .move-list { list-style: none; padding: 0; margin: 12px 0 0; display: grid; gap: 8px; }
  .move-list li { padding: 9px 12px; border-radius: 8px; background: var(--bg); border: 1px solid var(--border); font-size: 13px; display: flex; justify-content: space-between; align-items: center; gap: 10px; }
  .bar-row { margin-bottom: 10px; }
  .bar-meta { display: flex; justify-content: space-between; font-size: 13px; margin-bottom: 4px; }
  .bar-track { height: 8px; background: var(--bg); border-radius: 999px; overflow: hidden; border: 1px solid var(--border); }
  .bar-fill { height: 100%; background: var(--accent); border-radius: 999px; }
  .bar-fill.pos { background: var(--pos); }
  .bar-fill.closed { background: var(--neg); }
  table { width: 100%; border-collapse: collapse; font-size: 13px; }
  th, td { padding: 8px 10px; border-bottom: 1px solid var(--border); text-align: left; }
  th { font-size: 11.5px; text-transform: uppercase; letter-spacing: 0.04em; color: var(--muted); background: #fafbfc; }
  td.num, th.num { text-align: right; font-variant-numeric: tabular-nums; }
  .map-wrap { width: 100%; height: 270px; background: #f8fafc; border: 1px solid var(--border); border-radius: 8px; }
  .hidden { display: none !important; }
  .audit-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr)); gap: 10px; }
  .audit-tile { background: var(--bg); border: 1px solid var(--border); border-radius: 8px; padding: 10px 12px; }
  .audit-tile .k { font-size: 11.5px; color: var(--muted); text-transform: uppercase; }
  .audit-tile .v { font-size: 14px; font-weight: 700; margin-top: 2px; color: var(--pos); }
  footer { max-width: 1180px; margin: 12px auto 32px; padding: 0 24px; font-size: 12px; color: var(--muted); display: flex; justify-content: space-between; flex-wrap: wrap; gap: 8px; }
</style>
</head>
<body>
<div id="synthBanner" class="banner"></div>
<header>
  <div class="header-inner">
    <div class="brand">
      <h1>Vektor-Alloc</h1>
      <span id="landBadge" class="badge">DE</span>
      <span class="badge" style="background:#f1f5f9;color:#334155;">v0.3.1</span>
    </div>
    <div class="controls">
      <div class="segmented" role="tablist">
        <button id="btnCfo" class="active" onclick="setMode('cfo')">Executive Brief</button>
        <button id="btnTech" onclick="setMode('tech')">Technical &amp; DPO Audit</button>
      </div>
      <label class="btn" style="cursor:pointer;">Load JSON<input id="jsonInput" type="file" accept=".json" style="display:none;" onchange="loadFile(event)" /></label>
    </div>
  </div>
</header>
<main>
  <div class="meta-bar" id="metaBar"></div>
  <div class="notice" id="approvalNotice"></div>
  <section class="grid-3">
    <div class="card">
      <div class="kpi-label">1. Portfolio Restructuring Proposal</div>
      <div id="kpiUpside" class="kpi-value pos">–</div>
      <div id="kpiUpsideSub" class="kpi-sub">–</div>
    </div>
    <div class="card">
      <div class="kpi-label">2. Max Gap to Internal P10 (Upper Bound)</div>
      <div id="kpiProc" class="kpi-value pos">–</div>
      <div id="kpiProcSub" class="kpi-sub">–</div>
    </div>
    <div class="card">
      <div class="kpi-label">3. Unhedged Reform &amp; Sensitivity Exposure</div>
      <div id="kpiRisk" class="kpi-value neg">–</div>
      <div id="kpiRiskSub" class="kpi-sub">–</div>
    </div>
  </section>
  <div id="cfoView">
    <section class="grid-2">
      <div class="card">
        <h2>Step-by-Step Restructuring Proposals</h2>
        <p class="subhead">Incremental service consolidations (subject to Land LG approval under KHAG).</p>
        <div class="stepper-row">
          <label for="stepSlider" style="font-size:13px;font-weight:600;">Max Closures:</label>
          <input id="stepSlider" type="range" min="0" max="1" value="0" oninput="renderStep(Number(this.value))" />
          <span id="stepBadge" class="pill pos">Step 0</span>
        </div>
        <div style="display:flex;gap:16px;flex-wrap:wrap;font-size:13.5px;margin-bottom:8px;">
          <div>Worst-case EBITDA: <strong id="stepEbitda">–</strong></div>
          <div>Cumulative Gain: <strong id="stepGain" style="color:var(--pos);">–</strong></div>
        </div>
        <ul id="stepList" class="move-list"></ul>
      </div>
      <div class="card">
        <h2>Regional Site Network &amp; Road Retention</h2>
        <p class="subhead">Plotted from WGS84 grid coordinates; road links show modelled patient retention shares.</p>
        <svg id="networkSvg" class="map-wrap" viewBox="0 0 520 270"></svg>
        <div id="siteCards" style="margin-top:12px;"></div>
      </div>
    </section>
    <section class="grid-2">
      <div class="card">
        <h2>Top Internal P10 Price Gaps (Single-Group Only)</h2>
        <p class="subhead">Upper-bound gap to internal P10 price (actual capture depends on contracts &amp; equivalence).</p>
        <div id="procBars"></div>
      </div>
      <div class="card">
        <h2>On-Premise Privacy Architecture (k &ge; 5)</h2>
        <p class="subhead">Fail-closed controls inside hospital network; written DPO legal sign-off required before live pilot.</p>
        <div id="cfoPrivacy" class="audit-grid"></div>
      </div>
    </section>
  </div>
  <div id="techView" class="hidden">
    <section class="card" style="margin-bottom:20px;">
      <h2>Rival Scenario Stress Matrix (Status Quo vs. Restructuring Proposal)</h2>
      <div style="overflow-x:auto;">
        <table>
          <thead><tr><th>Scenario</th><th class="num">Revenue SQ</th><th class="num">EBITDA SQ</th><th class="num">EBITDA Plan</th><th class="num">Released OH</th><th class="num">Closure Cost</th><th class="num">Net Delta</th></tr></thead>
          <tbody id="scenarioTable"></tbody>
        </table>
      </div>
    </section>
    <section class="grid-2">
      <div class="card">
        <h2>&sect; 6b Convergence Path (2027–2030)</h2>
        <table><thead><tr><th>Year</th><th class="num">Factor</th><th class="num">Vorhalte Budget</th></tr></thead><tbody id="convTable"></tbody></table>
      </div>
      <div class="card">
        <h2>Short-Stay Sensitivity (&sect; 17b Abs. 2a KHG — Hypothetical)</h2>
        <div style="overflow-x:auto;">
          <table><thead><tr><th>Site</th><th>LG</th><th class="num">0-Night</th><th class="num">1–2 Night</th><th class="num">2027 EBM</th><th class="num">2028 Kurzzeit</th></tr></thead><tbody id="shortStayTable"></tbody></table>
        </div>
      </div>
    </section>
    <section class="card" style="margin-bottom:20px;">
      <h2>Unit-Level Portfolio Ledger (Site &times; Leistungsgruppe)</h2>
      <div style="overflow-x:auto;">
        <table><thead><tr><th>Model Site</th><th>Leistungsgruppe</th><th>Status</th><th class="num">Cases Now</th><th class="num">Cases After</th><th class="num">Contrib. Now</th><th class="num">Contrib. After</th></tr></thead><tbody id="unitsTable"></tbody></table>
      </div>
    </section>
    <section class="card"><h2>Edge Collector v0.3 Privacy Verification Checks</h2><div id="techPrivacy" class="audit-grid"></div></section>
  </div>
</main>
<footer>
  <span>Vektor-Alloc v0.3.1 — Generated directly from dashboard JSON (zero drift)</span>
  <span>Governance: DATA_LICENSES.md &amp; docs/PRIVACY_LEGAL_REVIEW_BRIEF.md</span>
</footer>
<script id="vektor-payload" type="application/json">__PAYLOAD_JSON__</script>
<script>
let DATA = JSON.parse(document.getElementById("vektor-payload").textContent);
const esc = v => String(v ?? "").replace(/[&<>"']/g, ch => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", "\"": "&quot;", "'": "&#39;" }[ch]));
const eur = v => (v == null || isNaN(v)) ? "n/a" : new Intl.NumberFormat("de-DE", { style: "currency", currency: "EUR", maximumFractionDigits: 0 }).format(v);
const eurM = v => `${v > 0 ? "+" : ""}${(v / 1e6).toFixed(2).replace(".", ",")} Mio. €`;
const pct = v => (v == null || isNaN(v)) ? "n/a" : `${(v * 100).toFixed(1).replace(".", ",")} %`;
function setMode(mode) {
  document.getElementById("cfoView").classList.toggle("hidden", mode !== "cfo");
  document.getElementById("techView").classList.toggle("hidden", mode !== "tech");
  document.getElementById("btnCfo").classList.toggle("active", mode === "cfo");
  document.getElementById("btnTech").classList.toggle("active", mode === "tech");
}
function loadFile(evt) {
  const file = evt.target.files[0]; if (!file) return;
  const reader = new FileReader();
  reader.onload = e => { try { DATA = JSON.parse(e.target.result); renderAll(); } catch (err) { alert("Invalid JSON: " + err.message); } };
  reader.readAsText(file, "utf-8");
}
function renderStep(idx) {
  const f = DATA.frontier || []; if (!f.length) return;
  const step = f[Math.min(Math.max(idx, 0), f.length - 1)];
  document.getElementById("stepBadge").textContent = `${step.closures} Proposal(s)`;
  document.getElementById("stepEbitda").textContent = eur(step.worst_case_ebitda_eur);
  document.getElementById("stepGain").textContent = `+${eur(step.gain_eur)} / yr`;
  const ul = document.getElementById("stepList");
  const items = step.all_closed_human || [];
  ul.innerHTML = items.length ? items.map((l, i) => `<li><span>${i + 1}. ${esc(l)}</span><span class="pill neg">Propose Closure</span></li>`).join("")
    : `<li><span>Status quo — all units remain open.</span><span class="pill neutral">Baseline</span></li>`;
}
function renderMap() {
  const svg = document.getElementById("networkSvg"); const sites = DATA.sites || [];
  if (!sites.length) { svg.innerHTML = ""; return; }
  const lats = sites.map(s => Number(s.lat) || 0), lons = sites.map(s => Number(s.lon) || 0);
  const minLat = Math.min(...lats), maxLat = Math.max(...lats), minLon = Math.min(...lons), maxLon = Math.max(...lons);
  const padX = 75, padY = 42, W = 520, H = 270;
  const pos = {};
  sites.forEach(s => {
    pos[s.site_id] = {
      x: maxLon === minLon ? W / 2 : padX + (((Number(s.lon) || 0) - minLon) / (maxLon - minLon)) * (W - 2 * padX),
      y: maxLat === minLat ? H / 2 : H - padY - (((Number(s.lat) || 0) - minLat) / (maxLat - minLat)) * (H - 2 * padY)
    };
  });
  let lines = "";
  (DATA.retention || []).forEach(r => {
    const a = pos[r.from_site], b = pos[r.to_site]; if (!a || !b) return;
    const mx = (a.x + b.x) / 2, my = (a.y + b.y) / 2;
    lines += `<line x1="${a.x}" y1="${a.y}" x2="${b.x}" y2="${b.y}" stroke="#94a3b8" stroke-width="2" stroke-dasharray="4 3" />`;
    lines += `<rect x="${mx - 36}" y="${my - 10}" width="72" height="19" rx="4" fill="#ffffff" stroke="#e2e8f0" />`;
    lines += `<text x="${mx}" y="${my + 3}" text-anchor="middle" font-size="10.5" fill="#334155" font-weight="600">${esc(r.road_km)} km · ${Math.round((Number(r.retention) || 0) * 100)}%</text>`;
  });
  let nodes = "";
  sites.forEach(s => {
    const p = pos[s.site_id]; const fill = s.site_open_after ? "#0f4c81" : "#b91c1c";
    nodes += `<circle cx="${p.x}" cy="${p.y}" r="10" fill="${fill}" stroke="#ffffff" stroke-width="2.5" />`;
    nodes += `<text x="${p.x}" y="${p.y - 15}" text-anchor="middle" font-size="11.5" font-weight="700" fill="#0f172a">${esc(s.city)}</text>`;
    nodes += `<text x="${p.x}" y="${p.y + 23}" text-anchor="middle" font-size="10" fill="#64748b">${s.site_open_after ? "Open · ICU " + esc(s.icu_tier) + " · ER " + esc(s.emergency_tier) : "Full-site consolidation proposal"}</text>`;
  });
  svg.innerHTML = lines + nodes;
  document.getElementById("siteCards").innerHTML = sites.map(s => `<div class="bar-row"><div class="bar-meta"><span><strong>${esc(s.name)}</strong></span><span>${s.site_open_after ? `Beds ${esc(pct(s.bed_util_after))} · OR ${esc(pct(s.or_util_after))}` : "Proposed site closure"}</span></div><div class="bar-track"><div class="bar-fill ${s.site_open_after ? "" : "closed"}" style="width:${Math.round((Number(s.bed_util_after) || 0) * 100)}%"></div></div></div>`).join("");
}
function renderPrivacy(elId) {
  const p = DATA.privacy || {};
  const tiles = [
    ["k-Anonymity Floor", `k >= ${p.k_threshold ?? 5}`],
    ["Secondary Suppression", p.secondary_suppression || "passed"],
    ["Export-Period Policy", p.export_period_policy || "fixed_non_overlapping"],
    ["Release Check", p.release_period_check || "passed"],
    ["Stay-Bucket Lock", p.stay_bucket_parent_lock || "passed"],
    ["Case Keys Leaked", String(p.case_keys_in_output ?? 0)]
  ];
  document.getElementById(elId).innerHTML = tiles.map(([k, v]) => `<div class="audit-tile"><div class="k">${esc(k)}</div><div class="v">${esc(v)}</div></div>`).join("");
}
function renderAll() {
  const isSynth = DATA.is_synthetic_demo !== false;
  const banner = document.getElementById("synthBanner");
  banner.classList.toggle("hidden", !isSynth);
  banner.textContent = DATA.disclaimer || "SYNTHETIC MODEL DEMONSTRATION";
  document.getElementById("landBadge").textContent = DATA.land || "DE";
  document.getElementById("metaBar").innerHTML = `<span><strong>Portfolio:</strong> ${esc(DATA.cluster_name || "–")}</span><span><strong>LBFW:</strong> ${esc((Number(DATA.lbfw_eur) || 0).toLocaleString("de-DE", { minimumFractionDigits: 2 }))} € (${esc(DATA.lbfw_label || "")})</span><span><strong>Cost Base:</strong> ${esc(DATA.cost_source || "–")}</span><span><strong>Market:</strong> ${esc(DATA.market_source || "–")}</span>`;
  const ma = DATA.model_assumptions || {};
  document.getElementById("approvalNotice").textContent = `${DATA.land_approval_note || ""} | Emergency-tier policy: ${ma.emergency_tier_policy || "lock_core"} | Transition cost: ${eur(ma.transition_cost_per_closed_unit_eur)}/closed unit/yr.`;
  const h = DATA.headline || {};
  document.getElementById("kpiUpside").textContent = `${eurM(h.portfolio_upside_eur || 0)} / yr`;
  document.getElementById("kpiUpsideSub").textContent = `Worst-case EBITDA: ${eur(h.worst_case_ebitda_sq_eur)} → ${eur(h.worst_case_ebitda_plan_eur)} (net released OH: ${eur(h.net_released_overhead_eur || 0)})`;
  const pMax = h.procurement_max_gap_p10_eur ?? h.procurement_recoverable_eur ?? 0;
  document.getElementById("kpiProc").textContent = `${eurM(pMax)} / yr (max)`;
  document.getElementById("kpiProcSub").textContent = `Illustrative 40–60% capture: ${eur(h.procurement_realistic_low_eur ?? pMax * 0.4)}–${eur(h.procurement_realistic_high_eur ?? pMax * 0.6)}/yr (${pct(h.procurement_pct)} of ${eur(h.procurement_spend_eur)})`;
  const totalRisk = (h.mc_p05_eur || 0) - (h.short_stay_total_eur || 0);
  document.getElementById("kpiRisk").textContent = `${eurM(totalRisk)} / yr`;
  document.getElementById("kpiRiskSub").textContent = `P5 rival shock (${eur(h.mc_p05_eur)}) + hypothetical short-stay sensitivity (-${eur(h.short_stay_total_eur)})`;
  const slider = document.getElementById("stepSlider"); const f = DATA.frontier || [];
  slider.max = Math.max(0, f.length - 1); const initStep = Math.min(3, Math.max(0, f.length - 1));
  slider.value = initStep; renderStep(initStep); renderMap();
  const pTop = (DATA.procurement_top || []).slice(0, 5); const maxLeak = Math.max(...pTop.map(r => Number(r.leakage_eur) || 0), 1);
  document.getElementById("procBars").innerHTML = pTop.map(r => `<div class="bar-row"><div class="bar-meta"><span><strong>${esc(r.city)}</strong> · ${esc(r.product)} (KAG ${esc(r.cost_group)})</span><span style="color:var(--pos);font-weight:700;">+${esc(eur(r.leakage_eur))}</span></div><div class="bar-track"><div class="bar-fill pos" style="width:${Math.round(((Number(r.leakage_eur) || 0) / maxLeak) * 100)}%"></div></div></div>`).join("");
  renderPrivacy("cfoPrivacy"); renderPrivacy("techPrivacy");
  document.getElementById("scenarioTable").innerHTML = (DATA.scenarios || []).map(s => `<tr><td><strong>${esc(s.scenario)}</strong></td><td class="num">${esc(eur(s.revenue_sq_eur))}</td><td class="num">${esc(eur(s.ebitda_sq_eur))}</td><td class="num">${esc(eur(s.ebitda_plan_eur))}</td><td class="num">${esc(eur(s.released_overhead_eur || 0))}</td><td class="num">${esc(eur(s.site_closure_cost_eur || 0))}</td><td class="num" style="color:var(--pos);font-weight:700;">+${esc(eur(s.delta_eur))}</td></tr>`).join("");
  document.getElementById("convTable").innerHTML = (DATA.convergence || []).map(c => `<tr><td>${esc(c.year)}</td><td class="num">${esc(Number(c.factor).toFixed(2))}</td><td class="num">${esc(eur(c.budget_eur))}</td></tr>`).join("");
  const siteMap = Object.fromEntries((DATA.sites || []).map(s => [s.site_id, s.city]));
  document.getElementById("shortStayTable").innerHTML = (DATA.short_stay_top || []).slice(0, 8).map(r => `<tr><td>${esc(siteMap[r.site_id] || r.site_id)}</td><td>${esc(r.service_group_code)}</td><td class="num">${Math.round(Number(r.cases_0_nights) || 0)}</td><td class="num">${Math.round(Number(r.cases_1_2_nights) || 0)}</td><td class="num">${esc(eur(r.shock_2027_sameday_eur))}</td><td class="num">${esc(eur(r.shock_2028_kurzzeit_eur))}</td></tr>`).join("");
  document.getElementById("unitsTable").innerHTML = (DATA.units || []).map(u => `<tr><td>${esc(u.city)}</td><td>${esc(u.service_group_code)} — ${esc(u.lg_name)}</td><td><span class="pill ${u.keep ? "pos" : "neg"}">${u.keep ? "Keep" : "Propose Closure"}</span></td><td class="num">${Math.round(Number(u.cases_now) || 0)}</td><td class="num">${Math.round(Number(u.cases_after) || 0)}</td><td class="num">${esc(eur(u.contribution_now_eur))}</td><td class="num">${esc(eur(u.contribution_after_eur))}</td></tr>`).join("");
}
renderAll();
</script>
</body>
</html>
"""


def render_executive_html(payload: dict) -> str:
    """Render a self-contained offline Executive Brief HTML directly from `payload` (zero drift)."""
    safe_json = json.dumps(payload, ensure_ascii=False).replace("</", r"<\/")
    return _HTML_TEMPLATE.replace("__PAYLOAD_JSON__", safe_json)
