"""Shared German federal regulatory parameters and unified state-agnostic demo/pilot pipeline."""

from __future__ import annotations

import csv
import json
from dataclasses import dataclass
from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd

from vektor_alloc import (
    anlage1,
    brief,
    consolidation,
    cost_matrix,
    datenbrowser,
    dpo_memo,
    engine_f,
    engine_p,
    gba_qb,
    inek_pub,
    scenarios,
    synth,
    warehouse,
)
from vektor_alloc.catalog import build_catalog, find_inek_workbooks, load_catalog_csv, write_catalog_csv
from vektor_alloc.edge.collector import run_collector

PROJECT_ROOT = Path(__file__).resolve().parents[2]
TARGET_YEAR = 2027
BASIS_YEAR = 2025

# Statutory 2027 Veränderungswert DRG under § 9 Abs. 1b KHEntgG as amended by the
# GKV-Beitragssatzstabilisierungsgesetz (GKV-BStabG of 24.07.2026, BGBl. 2026 I Nr. 228 of
# 29.07.2026): for 2027-2029 the Veränderungswert equals the BMG § 71 Abs. 3 SGB V
# Veränderungsrate (3.42 % for 2027, published 04.09.2026). Per GKV-Spitzenverband, Destatis's
# Orientierungswert published 30.09.2026 (3.55 % incl. Pflege / 3.03 % ex-Pflege) has no effect
# for 2027; the min(Veränderungsrate, Orientierungswert) cap takes effect from 2030.
VERAENDERUNGSWERT_2027_STATUTORY = 0.0342
DESTATIS_ORIENTIERUNGSWERT_2026_TOTAL = 0.0355
DESTATIS_ORIENTIERUNGSWERT_2026_EX_PFLEGE = 0.0303

# Illustrative synthetic demo assumption for KAG 4-6 medical supply spend as share of DRG revenue.
DEMO_SUPPLY_SPEND_SHARE_ILLUSTRATIVE = 0.17

# Escalation from InEK 2024 calculation costs to 2026/2027 price level (illustrative ~2 yrs).
INEK_2024_TO_2027_INFLATION_ILLUSTRATIVE = 1.06
INEK_REPORT_BROWSER_COST_YEAR = 2024


@dataclass(frozen=True)
class SiteProfileSpec:
    site_id: str
    name: str
    city: str
    plz: str
    lat: float
    lon: float
    icu_tier: str | None
    emergency_tier: str
    lg_cases: dict[str, int]


@dataclass(frozen=True)
class StateConfig:
    land: str
    land_name: str
    cluster_name: str
    group_id: str
    sites_spec: tuple[SiteProfileSpec, ...]
    lbfw_eur: float
    lbfw_label: str
    file_prefix: str
    transition_note: str
    geography_note: str
    max_road_km: float = 120.0
    seed: int = 19
    extra_market_note: str = ""
    emergency_tier_policy: str = "lock_core"


def _write_lg_structure_csv(
    path: Path, sites: tuple[SiteProfileSpec, ...] | list[SiteProfileSpec], period: str = "2025GJ"
) -> Path:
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


def run_state_demo(
    config: StateConfig,
    workdir: Path,
    inek_dir: Path | None = None,
    cost_matrix_path: Path | None = None,
    inek_pub_path: Path | None = None,
    gba_dir: Path | None = None,
    force: bool = False,
) -> dict:
    """Unified federal A + B + C pipeline shared by all Bundesland demos."""
    workdir = Path(workdir)
    db_path = workdir / f"warehouse_{config.file_prefix}.duckdb"
    if db_path.exists() and not force:
        raise FileExistsError(
            f"Warehouse already exists at {db_path}. Pass force=True (--force) to overwrite or use a fresh workdir."
        )
    workdir.mkdir(parents=True, exist_ok=True)
    inek_folder = Path(inek_dir) if inek_dir else PROJECT_ROOT.parent / "hospitaldata"

    ha_csv, ba_csv, catalog_source = _prepare_catalogs(inek_folder, workdir)
    catalog = load_catalog_csv(ha_csv)

    export = None
    calibration_source = "Synthetic Zipf mix (no InEK DatenBrowser export found)"
    if inek_folder.exists():
        state_export = datenbrowser.find_full_year_export(inek_folder, BASIS_YEAR, land=config.land_name)
        if state_export is not None:
            export = state_export
            calibration_source = (
                f"InEK DatenBrowser {config.land} {BASIS_YEAR} ({state_export.path.name}, {state_export.cases:,.0f} cases)"
            )
        else:
            nat_export = datenbrowser.find_full_year_export(inek_folder, BASIS_YEAR)
            if nat_export is not None:
                export = nat_export
                calibration_source = (
                    f"InEK DatenBrowser DE {BASIS_YEAR} ({nat_export.path.name}, {nat_export.cases:,.0f} cases)"
                )
    drg_stats = export.drg if export is not None else None

    profiles = [synth.SiteProfile(s.site_id, s.name, s.lg_cases) for s in config.sites_spec]
    hospital_dir = workdir / "hospital_side"
    fall_rows, grouping_rows, _ = synth.group_cases(
        catalog, profiles, year=BASIS_YEAR, seed=config.seed, drg_stats=drg_stats
    )
    synth.write_rows(hospital_dir / "Fall.csv", synth.FALL_HEADER, fall_rows)
    synth.write_rows(hospital_dir / "grouping.csv", synth.GROUPING_HEADER, grouping_rows)
    lg_struct_csv = _write_lg_structure_csv(hospital_dir / "Krankenhausstruktur_Leistungsgruppen.csv", config.sites_spec)

    edge_out = workdir / "edge_out"
    demo_history = workdir / "_demo_release_history.json"
    if force and demo_history.exists():
        demo_history.unlink()
    collector_run = run_collector(
        hospital_dir / "Fall.csv",
        edge_out,
        grouping_csv=hospital_dir / "grouping.csv",
        catalog_csv=ha_csv,
        beleg_catalog_csv=ba_csv,
        lg_structure_csv=lg_struct_csv,
        audit_csv=True,
        history_path=demo_history,
    )
    dpo_memo_path = edge_out / "dpo_anonymization_memo.md"
    dpo_memo_path.write_text(
        dpo_memo.render_dpo_memo(collector_run.manifest, organization=config.cluster_name),
        encoding="utf-8",
    )

    for leftover in (db_path, db_path.with_name(db_path.name + ".wal")):
        if leftover.exists():
            leftover.unlink()
    con = warehouse.connect(db_path)
    try:
        warehouse.load_service_groups(con)
        warehouse.load_drg_catalog(con, ha_csv, "aG-DRG 2027 HA")
        warehouse.load_edge_outputs(con, edge_out)
        lg_structure_rows = warehouse.load_lg_structure(con, edge_out, config.land, TARGET_YEAR)

        client_ids = {s.site_id for s in config.sites_spec}
        client_basis = warehouse._query_df(
            con,
            """
            SELECT site_id, service_group_code, CAST(valued_case_count AS DOUBLE) AS cases, sum_vorhalte_br AS sum_vbr
            FROM fact_site_service_year
            WHERE data_year = ? AND care_setting = 'INPATIENT' AND NOT is_suppressed AND valued_case_count > 0
            """,
            [BASIS_YEAR],
        )

        tag = config.file_prefix.upper()
        if inek_pub_path is not None and Path(inek_pub_path).exists():
            pub = inek_pub.read_inek_publication(
                Path(inek_pub_path),
                target_year=TARGET_YEAR,
                basis_data_year=BASIS_YEAR,
                default_land=config.land,
                land_filter=config.land,
                client_site_ids=client_ids,
            )
            warehouse.load_frame(con, "dim_site", pub.sites)
            warehouse.load_inek_publication(con, pub.assignments, pub.site_basis, pub.land_volumes)
            market_source = f"INEK_PUBLICATION ({Path(inek_pub_path).name})"
        else:
            market_rows, pot_rows = synth.external_market(client_basis, config.land, seed=config.seed + 10, pool_size=28)
            externals = sorted(set(market_rows.loc[~market_rows["is_client"], "site_id"]))
            dim_rows = [
                {
                    "site_id": s.site_id, "site_name": s.name, "group_id": config.group_id,
                    "is_client": True, "region_code": config.land, "emergency_tier": s.emergency_tier,
                    "icu_tier": s.icu_tier, "data_source": "EDGE_S21", "valid_from": date(TARGET_YEAR, 1, 1),
                }
                for s in config.sites_spec
            ] + [
                {
                    "site_id": ext_id, "site_name": f"{tag}-Wettbewerber {ext_id[-2:]}",
                    "group_id": f"{tag}-EXT-{ext_id[-2:]}", "is_client": False, "region_code": config.land,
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
                "land": config.land, "data_year": BASIS_YEAR, "site_id": ext["site_id"],
                "service_group_code": ext["service_group_code"], "case_count": ext["cases_prev"],
                "sum_vorhalte_br": ext["vbr_prev"], "source": f"SYNTHETIC_{tag}_PROXY",
            }))
            warehouse.load_frame(con, "ref_land_lg_volume", pot_rows.rename(columns={"pot_vbr": "vorhaltevolumen_br"}).assign(
                target_year=TARGET_YEAR, basis_data_year=2024, source=f"SYNTHETIC_{tag}_PROXY"
            ))
            market_source = f"SYNTHETIC_{tag}_PROXY (ready for InEK publication via --inek-pub)"

        if config.extra_market_note:
            market_source += f" | {config.extra_market_note}"

        if gba_dir is not None and Path(gba_dir).exists():
            gba_sites = gba_qb.load_qb_directory(Path(gba_dir), region_code=config.land)
            if len(gba_sites):
                market_source += f" + G-BA XML ({len(gba_sites)} {tag} sites)"

        warehouse.load_frame(con, "ref_land_base_rate", pd.DataFrame(
            [{"land": config.land, "year": TARGET_YEAR, "lbfw_eur": config.lbfw_eur, "source": config.lbfw_label}]
        ))
        est_cluster_rev = float(
            warehouse._fetch_one(
                con,
                """
                SELECT COALESCE(SUM(sum_vorhalte_br + sum_rdrg_br), 0.0)
                FROM fact_site_service_year
                WHERE data_year = ? AND care_setting = 'INPATIENT' AND NOT is_suppressed
                """,
                [BASIS_YEAR],
            )[0]
        ) * config.lbfw_eur
        target_supply_spend = max(5_000_000.0, DEMO_SUPPLY_SPEND_SHARE_ILLUSTRATIVE * est_cluster_rev)
        warehouse.load_frame(
            con,
            "fact_procurement_lines",
            synth.procurement_lines(
                [s.site_id for s in config.sites_spec],
                seed=config.seed - 2,
                target_spend_eur=target_supply_spend,
            ),
        )

        market = warehouse.market(con, config.land, TARGET_YEAR, BASIS_YEAR)
        pots = warehouse.pots(con, config.land, TARGET_YEAR)
        lbfw = warehouse.base_rate(con, config.land, TARGET_YEAR)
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
        ss_detail, ss_totals = scenarios.short_stay_shock(stay_df, lbfw)

        units_df = warehouse.client_units(con, BASIS_YEAR)
        economics, lg_rules, site_table, _ = synth.consolidation_inputs(units_df, lbfw, seed=config.seed)

        # Do NOT auto-load InEK Report-Browser files into prospect-facing demo briefs until InEK
        # commercial usage terms are cleared by counsel (DATA_LICENSES.md). Require explicit --cost-matrix.
        resolved_cm = (
            Path(cost_matrix_path)
            if cost_matrix_path is not None and Path(cost_matrix_path).exists()
            else None
        )
        cost_source = "Illustrative synthetic LG cost ratios (pass --cost-matrix explicitly after InEK terms clearance)"
        if resolved_cm is not None:
            cm = cost_matrix.read_cost_matrix(
                resolved_cm,
                inflation_factor=INEK_2024_TO_2027_INFLATION_ILLUSTRATIVE,
                cost_year=INEK_REPORT_BROWSER_COST_YEAR,
            )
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

            u_eval = units_df.merge(
                economics[["site_id", "service_group_code", "var_cost_per_case", "other_fixed_eur", "or_minutes_per_case"]],
                on=["site_id", "service_group_code"], how="left",
            )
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
            site_table["site_closure_cost_eur"] = (
                site_table["overhead_eur"] * synth.SITE_CLOSURE_COST_SHARE_ILLUSTRATIVE
            ).round(2)
            cost_source = (
                f"Tier-2 InEK norm-cost estimate ({resolved_cm.name}, cost year {INEK_REPORT_BROWSER_COST_YEAR}, "
                f"x{INEK_2024_TO_2027_INFLATION_ILLUSTRATIVE:.2f} indexed, ex-Pflege; no Tier-1 actuals)"
            )

        coord_df = pd.DataFrame([
            {"site_id": s.site_id, "lat": s.lat, "lon": s.lon, "icu_tier": s.icu_tier, "emergency_tier": s.emergency_tier}
            for s in config.sites_spec
        ])
        retention = gba_qb.retention_from_coordinates(coord_df, max_road_km=config.max_road_km)
        site_table["icu_tier"] = site_table["site_id"].map(dict(zip(coord_df["site_id"], coord_df["icu_tier"])))
        site_table["emergency_tier"] = site_table["site_id"].map(dict(zip(coord_df["site_id"], coord_df["emergency_tier"])))

        portfolio = market.loc[market["is_client"] & market["assigned"], ["site_id", "service_group_code"]]
        gaps = anlage1.site_requirement_gaps(portfolio, site_icu_tiers=dict(zip(coord_df["site_id"], coord_df["icu_tier"])))

        settings = consolidation.Settings(
            cost_per_specialist_fte=synth.COST_PER_SPECIALIST_FTE_ILLUSTRATIVE,
            transition_cost_eur=synth.TRANSITION_COST_ILLUSTRATIVE,
            retention=retention[["from_site", "to_site", "retention"]],
            max_growth=0.50,
            allow_site_closure=True,
            max_fte_hire_unit=3.0,
            max_fte_hire_site=4.0,
            staff_transfer_rate=0.50,
            enforce_icu_tier_on_existing=True,
            emergency_tier_policy=config.emergency_tier_policy,
        )
        plan = consolidation.optimise(market, pots, lbfw, economics, lg_rules, site_table, settings)
        frontier = consolidation.closure_frontier(market, pots, lbfw, economics, lg_rules, site_table, settings)

        site_tbl, product_tbl, excluded = engine_p.price_dispersion(warehouse.procurement(con), annualise_months=12)
        p_summary = engine_p.summary(site_tbl, product_tbl, excluded)
    finally:
        con.close()

    site_cities = {s.site_id: s.city for s in config.sites_spec}
    lg_names = brief.lg_names_map()
    is_synthetic_demo = inek_pub_path is None

    results = {
        "is_synthetic_demo": is_synthetic_demo,
        "land": config.land,
        "land_name": config.land_name,
        "sites_spec": list(config.sites_spec),
        "transition_note": config.transition_note,
        "geography_note": config.geography_note,
        "cluster_name": config.cluster_name,
        "site_names": {s.site_id: s.name for s in config.sites_spec},
        "site_cities": site_cities,
        "lg_names": lg_names,
        "catalog_source": catalog_source,
        "calibration_source": calibration_source,
        "cost_source": cost_source,
        "lbfw_eur": lbfw,
        "lbfw_label": config.lbfw_label,
        "market_source": market_source,
        "transition_cost_eur": settings.transition_cost_eur,
        "emergency_tier_policy": settings.emergency_tier_policy,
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

    payload = brief.build_dashboard_payload(results)
    results["dashboard_payload"] = payload
    (workdir / f"{config.file_prefix}_cfo_brief.md").write_text(brief.render_cfo_brief(results), encoding="utf-8")
    (workdir / f"{config.file_prefix}_report.md").write_text(brief.render_technical_report(results), encoding="utf-8")
    (workdir / f"{config.file_prefix}_dashboard_data.json").write_text(
        json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    (workdir / f"{config.file_prefix}_executive_brief.html").write_text(
        brief.render_executive_html(payload), encoding="utf-8"
    )
    return results
