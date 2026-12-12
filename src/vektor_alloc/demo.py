"""End-to-end demo on synthetic data: hospital side -> edge collector -> warehouse -> Engines F and P.

Weights are InEK's real aG-DRG 2027 Vorhalte/rDRG split when the two workbooks are found
(default folder: ../hospitaldata next to the project); otherwise invented fixture weights.
Hospitals, cases, competitors, pots, the base rate and invoices are all synthetic.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd

from vektor_alloc import anlage1, consolidation, datenbrowser, engine_f, engine_p, synth, warehouse
from vektor_alloc.catalog import build_catalog, find_inek_workbooks, load_catalog_csv, write_catalog_csv
from vektor_alloc.edge.collector import run_collector

PROJECT_ROOT = Path(__file__).resolve().parents[2]
LAND = "DE-SYN"          # synthetic Land: these numbers must never be read as a real state
TARGET_YEAR = 2027
BASIS_YEAR = 2025
LBFW_ILLUSTRATIVE = 4570.64  # EUR (2027 Bundesbasisfallwert); replace with actual Landesbasisfallwert
MAX_GROWTH_ILLUSTRATIVE = 0.5  # a department may grow by at most 50 % (OR, wards, staff)


def _eur(value: float) -> str:
    return f"{value:,.0f} €"


def _pct(value: float) -> str:
    return f"{value:+.1%}" if pd.notna(value) else "n/a"


def _table(frame: pd.DataFrame, columns: dict[str, str], formats: dict | None = None) -> str:
    formats = formats or {}
    lines = ["| " + " | ".join(columns.values()) + " |", "|" + "---|" * len(columns)]
    for row in frame.itertuples(index=False):
        cells = []
        for key in columns:
            value = getattr(row, key)
            cells.append(formats[key](value) if key in formats else str(value))
        lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines)


def _prepare_catalog(folder: Path, workdir: Path) -> tuple[Path, str]:
    target = workdir / "catalog" / "aG-DRG_2027_HA.csv"
    full, split = find_inek_workbooks(folder) if folder.exists() else (None, None)
    if full and split:
        rows, report = build_catalog(full, split)
        write_catalog_csv(rows, target)
        return target, f"InEK aG-DRG 2027, real weights ({report['drgs_joined']} DRGs, Hauptabteilungen)"
    write_catalog_csv(list(synth.FIXTURE_CATALOG.values()), target)
    return target, "synthetic fixture weights (InEK workbooks not found)"


def run(workdir: Path, inek_dir: Path | None = None, force: bool = False) -> dict:
    db_path = workdir / "warehouse.duckdb"
    if db_path.exists() and not force:
        raise FileExistsError(
            f"Warehouse already exists at {db_path}. Pass force=True (--force) to overwrite or use a fresh workdir."
        )
    workdir.mkdir(parents=True, exist_ok=True)
    inek_folder = inek_dir or PROJECT_ROOT.parent / "hospitaldata"
    catalog_csv, catalog_source = _prepare_catalog(inek_folder, workdir)
    catalog = load_catalog_csv(catalog_csv)

    # 1. Hospital side: a § 21 Datei Fall and a grouper export for five synthetic sites. With InEK's
    #    national DatenBrowser export for the basis year, the DRG mix and lengths of stay follow it.
    export = datenbrowser.find_full_year_export(inek_folder, BASIS_YEAR) if inek_folder.exists() else None
    drg_stats = export.drg if export is not None else None
    hospital = workdir / "hospital_side"
    fall_rows, grouping_rows, truth = synth.group_cases(catalog, synth.DEMO_GROUP, year=BASIS_YEAR,
                                                        drg_stats=drg_stats)
    calibration = {"export": export, "profile": synth.stay_profile(truth, catalog, drg_stats)}
    synth.write_rows(hospital / "Fall.csv", synth.FALL_HEADER, fall_rows)
    synth.write_rows(hospital / "grouping.csv", synth.GROUPING_HEADER, grouping_rows)

    # 2. Edge collector: only edge_out/ would leave the hospital; edge_out_local/ stays inside.
    edge_out = workdir / "edge_out"
    collector_run = run_collector(hospital / "Fall.csv", edge_out, hospital / "grouping.csv", catalog_csv,
                                  audit_csv=True)

    # 3. Warehouse.
    db_path = workdir / "warehouse.duckdb"
    for leftover in (db_path, db_path.with_name(db_path.name + ".wal")):
        if leftover.exists():
            leftover.unlink()
    con = warehouse.connect(db_path)
    warehouse.load_service_groups(con)
    warehouse.load_drg_catalog(con, catalog_csv, "aG-DRG 2027 HA")
    warehouse.load_edge_outputs(con, edge_out)

    client_basis = con.execute("""
        SELECT site_id, service_group_code, CAST(valued_case_count AS DOUBLE) AS cases, sum_vorhalte_br AS sum_vbr
        FROM fact_site_service_year
        WHERE data_year = ? AND care_setting = 'INPATIENT' AND NOT is_suppressed AND valued_case_count > 0
    """, [BASIS_YEAR]).df()
    market_rows, pot_rows = synth.external_market(client_basis, LAND)
    externals = sorted(set(market_rows.loc[~market_rows["is_client"], "site_id"]))
    sites = pd.DataFrame(
        [{"site_id": s.site_id, "site_name": s.name, "group_id": "SYNTH-GROUP", "is_client": True}
         for s in synth.DEMO_GROUP]
        + [{"site_id": s, "site_name": f"Synth-Wettbewerber {s[-2:]}", "group_id": f"SYNTH-EXT-{s[-2:]}",
            "is_client": False} for s in externals]
    ).assign(region_code=LAND, data_source="SYNTHETIC", valid_from=date(TARGET_YEAR, 1, 1))
    warehouse.load_frame(con, "dim_site", sites)
    warehouse.load_frame(con, "ref_lg_assignment", market_rows.assign(target_year=TARGET_YEAR, source="SYNTHETIC")[
        ["land", "target_year", "site_id", "service_group_code", "assigned", "plan_cases", "source"]])
    ext = market_rows[~market_rows["is_client"]]
    warehouse.load_frame(con, "ref_site_lg_basis", pd.DataFrame({
        "land": LAND, "data_year": BASIS_YEAR, "site_id": ext["site_id"],
        "service_group_code": ext["service_group_code"], "case_count": ext["cases_prev"],
        "sum_vorhalte_br": ext["vbr_prev"], "source": "SYNTHETIC"}))
    warehouse.load_frame(con, "ref_land_lg_volume", pot_rows.rename(columns={"pot_vbr": "vorhaltevolumen_br"}).assign(
        target_year=TARGET_YEAR, basis_data_year=2024, source="SYNTHETIC"))
    warehouse.load_frame(con, "ref_land_base_rate", pd.DataFrame(
        [{"land": LAND, "year": TARGET_YEAR, "lbfw_eur": LBFW_ILLUSTRATIVE, "source": "ILLUSTRATIVE"}]))
    warehouse.load_frame(con, "fact_procurement_lines",
                         synth.procurement_lines([s.site_id for s in synth.DEMO_GROUP]))

    # 4. Engine F.
    market = warehouse.market(con, LAND, TARGET_YEAR, BASIS_YEAR)
    pots = warehouse.pots(con, LAND, TARGET_YEAR)
    lbfw = warehouse.base_rate(con, LAND, TARGET_YEAR)
    alloc = engine_f.allocate(market, pots, lbfw)
    client = alloc[alloc["is_client"]]
    per_site = client.groupby("site_id", as_index=False).agg(
        lgs=("service_group_code", "nunique"), vorhaltevolumen=("vorhaltevolumen", "sum"),
        budget_eur=("vorhaltebudget_eur", "sum"))
    target_eur = float(client["vorhaltebudget_eur"].sum())
    baseline_eur = float(client["vbr_prev"].sum() * lbfw)  # proxy for the agreed 2027 Vorhalte-BR
    assigned_cm = alloc.groupby("service_group_code").agg(pot=("pot_vbr", "first"), cm=("vorhalte_cm", "sum"))
    concentration = (assigned_cm["pot"] / assigned_cm["cm"]).rename("pot_over_assigned_cm").reset_index()
    path = engine_f.convergence_path(target_eur, baseline_eur)
    stress = engine_f.stress_test(market, pots, lbfw)
    mc_by_lg, mc_total = engine_f.monte_carlo(market, pots, lbfw)
    consolidation_whatif = engine_f.client_delta(alloc, engine_f.allocate(engine_f.apply_actions(market, [
        engine_f.ShiftCases(LAND, "LG023", "990000104", "990000105")]), pots, lbfw))

    # 5. Engine F, part 2: Anlage 1 check of today's portfolio, then the consolidation optimiser.
    portfolio = market.loc[market["is_client"] & market["assigned"], ["site_id", "service_group_code"]]
    economics, lg_rules, site_table, retention = synth.consolidation_inputs(
        warehouse.client_units(con, BASIS_YEAR), lbfw)
    site_icu_tiers = dict(zip(site_table["site_id"], site_table["icu_tier"]))
    site_table["emergency_tier"] = site_table["icu_tier"].map(
        lambda t: "none" if pd.isna(t) or not t else ("Erweitert" if t == "Hochkomplex" else "Basis")
    )
    gaps = anlage1.site_requirement_gaps(portfolio, site_icu_tiers=site_icu_tiers)
    settings = consolidation.Settings(
        cost_per_specialist_fte=synth.COST_PER_SPECIALIST_FTE_ILLUSTRATIVE, retention=retention,
        transition_cost_eur=synth.TRANSITION_COST_ILLUSTRATIVE, max_growth=MAX_GROWTH_ILLUSTRATIVE,
        allow_site_closure=True)
    plan = consolidation.optimise(market, pots, lbfw, economics, lg_rules, site_table, settings)
    frontier = consolidation.closure_frontier(market, pots, lbfw, economics, lg_rules, site_table, settings)

    # 6. Engine P.
    site_tbl, product_tbl, excluded = engine_p.price_dispersion(warehouse.procurement(con), annualise_months=12)
    p_summary = engine_p.summary(site_tbl, product_tbl, excluded)
    con.close()

    results = {
        "catalog_source": catalog_source,
        "calibration": calibration,
        "manifest": collector_run.manifest,
        "local_audit": collector_run.local_audit,
        "per_site": per_site,
        "target_eur": target_eur,
        "baseline_eur": baseline_eur,
        "concentration": concentration,
        "path": path,
        "stress": stress,
        "mc_by_lg": mc_by_lg,
        "mc_total": mc_total,
        "consolidation": consolidation_whatif,
        "plan": plan,
        "frontier": frontier,
        "gaps": gaps,
        "p_summary": p_summary,
        "p_top": site_tbl.head(10),
        "p_flagged": product_tbl[product_tbl["uom_suspect"]],
    }
    (workdir / "report.md").write_text(render_report(results), encoding="utf-8")
    return results


def _calibration_section(calibration: dict) -> list[str]:
    export, profile = calibration["export"], calibration["profile"]
    if export is None:
        return [f"Not calibrated: no InEK DatenBrowser export for {BASIS_YEAR} next to the catalogs, so the "
                "DRG mix follows a Zipf curve and stays scatter around the catalog's mean length of stay.", ""]
    delivery = "; ".join(s.split(": ", 1)[-1] for s in export.selection)
    shares = export.stay_classes
    rows = pd.DataFrame([
        {"measure": "Mean length of stay (days)", "national": f"{export.mean_los:.2f}",
         "synthetic": f"{profile['mean_los']:.2f}"},
        *[{"measure": f"{label} ({name})", "national": f"{shares.get(name, float('nan')):.1%}",
           "synthetic": f"{profile[name]:.1%}"}
          for label, name in (("Short stays", "Kurzlieger"), ("Normal stays", "Normallieger"),
                              ("Long stays", "Langlieger"))],
    ])
    return [
        f"Calibrated to the InEK DatenBrowser export `{export.path.name}` ({delivery}; {export.cases:,.0f} cases "
        "in Germany). Within each Leistungsgruppe the DRG mix follows the national case numbers. Each DRG's "
        "length of stay is drawn from a gamma distribution with the national mean and standard deviation.",
        "",
        _table(rows, {"measure": "", "national": "All German cases", "synthetic": "Synthetic group"}),
        "",
        "The national column covers every DRG; the synthetic one covers the group's mix only. At that mix the "
        f"national mean length of stay is {profile['national_mean_los_same_mix']:.2f} days, against "
        f"{profile['mean_los']:.2f} in the synthetic data. National figures exist for the DRGs of "
        f"{profile['cases_with_national_figures']:.1%} of the synthetic cases.",
        "",
    ]


def _plan_section(plan: consolidation.Result, frontier: pd.DataFrame, gaps: pd.DataFrame) -> list[str]:
    fundstelle = anlage1.load_snapshot()["fundstelle"]
    lines = ["## 3. Engine F: consolidation optimiser", "",
             f"Check of today's portfolio against the on-site requirements of Anlage 1 zu § 135e SGB V "
             f"(Fundstelle: {fundstelle}):", ""]
    if gaps.empty:
        lines += ["Every client unit meets its on-site requirements.", ""]
    else:
        lines += [_table(gaps, {"site_id": "Site", "service_group_code": "LG",
                                "missing_on_site": "Required on site, missing"}), "",
                  "The optimiser keeps these units feasible (an exception or cooperation is assumed) and lists "
                  "them under Notes. The Land may refuse such assignments.", ""]
    if plan.scenarios.empty:
        return lines + [f"No plan: solver status {plan.status}.", ""]
    table = plan.scenarios
    status_quo = table[table["plan"] == "Status quo"].set_index("scenario")
    proposed = table[table["plan"] == "Plan"].set_index("scenario").reindex(status_quo.index)
    comparison = pd.DataFrame({
        "scenario": status_quo.index,
        "revenue": status_quo["revenue_eur"].to_numpy(),
        "status_quo": [f"{_eur(e)} ({m:.1%})" for e, m in zip(status_quo["ebitda_eur"], status_quo["ebitda_margin"])],
        "plan": [f"{_eur(e)} ({m:.1%})" for e, m in zip(proposed["ebitda_eur"], proposed["ebitda_margin"])],
        "delta": (proposed["ebitda_eur"] - status_quo["ebitda_eur"]).to_numpy(),
    })
    overhead_sq = float(status_quo["site_overhead_eur"].iloc[0])
    overhead_plan = float(proposed["site_overhead_eur"].iloc[0])
    site_close_cost = float(proposed["site_closure_cost_eur"].iloc[0]) if "site_closure_cost_eur" in proposed else 0.0
    closed_sites = [row.site_id for row in plan.capacity.itertuples(index=False) if not row.site_open_after]
    if closed_sites:
        overhead_note = (
            f"EBITDA includes {_eur(overhead_sq)} of status-quo site overhead, falling to {_eur(overhead_plan)} "
            f"after closing site(s) {', '.join(closed_sites)} (net of {_eur(site_close_cost)} annualised site "
            "wind-down cost)."
        )
    else:
        overhead_note = (
            f"EBITDA includes {_eur(overhead_sq)} of site overhead (administration, infrastructure, "
            "non-specialist staff), set so that sites start at a 1 to 5 % margin. No site closes completely."
        )
    changed = plan.units[~plan.units["keep"] | plan.units["action"].str.startswith("keep, receives")]
    lines += [
        "Robust MILP (HiGHS): it maximises the group's worst-case EBITDA over three rival scenarios, in the "
        "steady state after the next recalculation. Each unit is a site x LG; the model keeps it, or closes "
        "it and moves its patients. Specialist minimums, ICU tiers and LGs required on site come from Anlage 1 "
        "zu § 135e SGB V. Productivity, fixed and variable costs, bed/OR capacities, patient retention and a "
        f"growth cap of {MAX_GROWTH_ILLUSTRATIVE:.0%} per unit are illustrative (synth.LG_ECONOMICS_ILLUSTRATIVE). "
        "The plan follows from them, so read it as a demonstration of the mechanics.",
        "",
        _table(comparison, {"scenario": "Rival scenario", "revenue": "Revenue status quo",
                            "status_quo": "EBITDA status quo (margin)", "plan": "EBITDA with plan (margin)",
                            "delta": "Change"},
               {"revenue": _eur, "delta": _eur}),
        "",
        f"Revenue is Vorhalte budget plus rDRG revenue (care budgets for nursing and supplementary fees are "
        f"outside the model). {overhead_note}",
        "",
        f"Solver status {plan.status}. The MILP estimated its worst case at {_eur(plan.objective_milp_eur)}; "
        f"the exact scoring with the Engine F allocator gives {_eur(plan.worst_case('Plan'))}.",
        "",
        "Units the plan changes (contribution = Vorhalte + rDRG revenue - variable, specialist and fixed "
        "costs, in the first scenario):",
        "",
        _table(changed, {"site_id": "Site", "service_group_code": "LG", "action": "Action",
                         "cases_now": "Cases now", "cases_after": "Cases after",
                         "contribution_now_eur": "Contribution now", "contribution_after_eur": "Contribution after"},
               {"cases_now": lambda v: f"{v:,.0f}", "cases_after": lambda v: f"{v:,.0f}",
                "contribution_now_eur": _eur, "contribution_after_eur": _eur}),
        "",
        "Share of bed-day capacity used after the plan (capacity = 90 % occupancy): " + ", ".join(
            f"{row.site_id} {row.utilisation_after:.0%}" + ("" if row.site_open_after else " (closed)")
            for row in plan.capacity.itertuples(index=False)) + ".",
        *(
            ["Share of OR-minute capacity used after the plan: " + ", ".join(
                f"{row.site_id} {row.or_utilisation_after:.0%}" + ("" if row.site_open_after else " (closed)")
                for row in plan.capacity.itertuples(index=False) if pd.notna(row.or_utilisation_after)) + "."]
            if "or_utilisation_after" in plan.capacity.columns and plan.capacity["or_utilisation_after"].notna().any()
            else []
        ),
        "",
        "Gain by number of closures (best plan for each cap; closures forced by required LGs count):",
        "",
        _table(frontier, {"max_closures": "Max closures", "closures": "Closures", "gain_eur": "Worst-case gain",
                          "units_closed": "Units closed"}, {"gain_eur": _eur}),
        "",
    ]
    notes = [w for w in plan.warnings if "on site, which the site does not offer" not in w]  # shown above
    if notes:
        lines += ["Notes: " + " ".join(f"{w}." for w in notes), ""]
    return lines


def render_report(r: dict) -> str:
    m, local = r["manifest"], r["local_audit"]
    acc, checks, grains = local["row_accounting"], m["privacy_checks"], local["grain_diagnostics"]
    exported = m["data_quality"]["rows"]
    grain_rows = pd.DataFrame([{"grain": g, **v} for g, v in grains.items()])
    worst = r["stress"].sort_values("delta_eur").head(8)
    shift = r["consolidation"]
    shift_net = shift["delta_eur"].sum()
    p = r["p_summary"]
    mc = r["mc_total"]
    out = [
        "# Vektor-Alloc v0.1 demo report (synthetic data)",
        "",
        f"Weights: {r['catalog_source']}. Hospitals, cases, competitors, Land pots, the base rate "
        f"({_eur(LBFW_ILLUSTRATIVE)}) and invoices are synthetic. Land code `{LAND}` is not a real state.",
        "",
        *_calibration_section(r["calibration"]),
        "## 1. Edge collector",
        "",
        f"Read {acc['rows_read']:,} case rows; aggregated {acc['rows_aggregated']:,}; rejected "
        f"{acc['rows_invalid']} invalid and {acc['rows_out_of_scope_billing_area']} out-of-scope rows. "
        f"Columns present but never read: {len(m['inputs']['fall']['columns_present_not_read'])} "
        f"(including Versicherten-ID, Geburtsjahr, PLZ, Wohnort).",
        "",
        f"Privacy checks passed: k = {checks['k_threshold']}, smallest published cells "
        f"{checks['smallest_published_cell']}, secondary suppression and DRG reconciliation passed. "
        f"{local['share_of_cases_in_suppressed_lg_cells']:.2%} of cases sit in suppressed LG cells "
        "(local audit only).",
        "",
        "Exact counts stay in edge_out_local/local_audit.json. The exported manifest protects them: it shows "
        f"rows read as {exported['rows_read']}, invalid rows as {exported['rows_invalid']!r} and out-of-scope rows "
        f"as {exported['rows_out_of_scope_billing_area']!r} (1 to 4 become '<5', the rest round to multiples of 5).",
        "",
        "Why the published grain is annual (share of cells and of cases that k = 5 would suppress):",
        "",
        _table(grain_rows, {"grain": "Grain", "cells": "Cells", "cells_below_k": "Cells below k",
                            "cases_in_cells_below_k": "Cases in those cells"},
               {"cells": lambda v: f"{v:,}", "cells_below_k": lambda v: f"{v:.1%}",
                "cases_in_cells_below_k": lambda v: f"{v:.1%}"}),
        "",
        "## 2. Engine F: Vorhaltevolumen 2027 for the client group",
        "",
        _table(r["per_site"], {"site_id": "Site", "lgs": "LGs", "vorhaltevolumen": "Vorhaltevolumen (BR)",
                               "budget_eur": "Budget"},
               {"vorhaltevolumen": lambda v: f"{v:,.1f}", "budget_eur": _eur}),
        "",
        f"Group target {_eur(r['target_eur'])} against a 2027 baseline of {_eur(r['baseline_eur'])} "
        "(proxy: the group's own effective Vorhalte-BR x base rate). The gap comes from the synthetic "
        "market: competitors that lose an LG keep their 2024 cases in the pot, which the assigned sites "
        "share. Pot divided by assigned Vorhalte case mix, by LG: "
        + ", ".join(f"{row.service_group_code} {row.pot_over_assigned_cm:.2f}"
                    for row in r["concentration"].itertuples(index=False))
        + ". Convergence (§ 6b KHEntgG):",
        "",
        _table(r["path"], {"year": "Year", "factor": "Factor on (baseline - target)", "budget_eur": "Budget"},
               {"factor": lambda v: f"{v:.2f}", "budget_eur": _eur}),
        "",
        "Largest losses in the deterministic stress tests:",
        "",
        _table(worst, {"service_group_code": "LG", "scenario": "Scenario", "delta_eur": "Change",
                       "delta_pct": "Change %"}, {"delta_eur": _eur, "delta_pct": _pct}),
        "",
        f"Monte Carlo of competitor case numbers at the next recalculation (sigma 12 %, 20 % rule, "
        f"5,000 runs), change of the group total: P5 {_eur(float(np.quantile(mc, 0.05)))}, "
        f"median {_eur(float(np.median(mc)))}, P95 {_eur(float(np.quantile(mc, 0.95)))}.",
        "",
        f"Vorhalte-only what-if: move all LG023 Endoprothetik Hüfte cases from 990000104 to 990000105 "
        f"(Leistungsverlagerung). Net change of the group's Vorhalte budget: {_eur(shift_net)}. Whether a "
        "move pays depends on costs, which the optimiser in section 3 weighs.",
        "",
        *_plan_section(r["plan"], r["frontier"], r["gaps"]),
        "## 4. Engine P: price dispersion",
        "",
        f"{p['products_benchmarked']} of {p['products']} products benchmarked "
        f"({p['products_single_site']} single-site, {p['products_flagged_uom']} flagged as unit errors). "
        f"Recoverable at the internal P10 price (an actual price paid within the group): "
        f"{_eur(p['recoverable_eur'])} a year, {p['recoverable_pct_of_benchmarked']:.1%} of benchmarked spend "
        f"{_eur(p['spend_benchmarked_eur'])}. Lines left out of the prices: "
        + ", ".join(f"{reason.replace('_', ' ')} {count}" for reason, count in p["lines_excluded"].items() if count)
        + ".",
        "",
        _table(r["p_top"], {"std_product_code": "Product", "site_id": "Site", "inek_cost_group": "KoArtGr",
                            "avg_price": "Avg price", "p_bench": "P10", "leakage_eur": "Recoverable"},
               {"avg_price": lambda v: f"{v:,.2f}", "p_bench": lambda v: f"{v:,.2f}", "leakage_eur": _eur}),
        "",
        "Flagged for review (max/min site price above 5x, excluded from the total): "
        + ", ".join(r["p_flagged"]["std_product_code"]) if len(r["p_flagged"]) else "No products flagged.",
        "",
    ]
    return "\n".join(out)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="vektor-demo", description=__doc__.splitlines()[0])
    parser.add_argument("--workdir", type=Path, default=PROJECT_ROOT / "data" / "demo")
    parser.add_argument("--inek-dir", type=Path, help="folder with the two InEK 2027 catalog workbooks")
    parser.add_argument("--force", action="store_true", help="overwrite an existing warehouse in workdir")
    args = parser.parse_args(argv)
    sys.stdout.reconfigure(encoding="utf-8")
    run(args.workdir, args.inek_dir, force=args.force)
    print((args.workdir / "report.md").read_text(encoding="utf-8"))
    print(json.dumps({"report": str(args.workdir / "report.md")}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
