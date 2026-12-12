"""Baden-Württemberg (DE-BW) state parameters, fictional demo cluster, and thin CLI wrapper.

All shared federal logic lives in `vektor_alloc.federal`, policy scenarios in
`vektor_alloc.scenarios`, and report/HTML rendering in `vektor_alloc.brief`.

Usage:
  vektor-demo-bw --force
  vektor-demo-bw --inek-dir ../hospitaldata --lbfw-mode 2026_tarif --force
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from vektor_alloc import brief, federal, scenarios

PROJECT_ROOT = federal.PROJECT_ROOT
LAND_BW = "DE-BW"

# Verified Baden-Württemberg Landesbasisfallwerte 2026 (vdek.com, verified 12.12.2026):
#   * LBFW_2026_Final_2026.05.28.pdf: 4,575.05 EUR ohne Ausgleiche (ab 01.06.2026)
#   * LBFW_2026_inkl_Tarifrate_Stand_30092026.pdf: 4,588.32 EUR ohne Ausgleiche (ab 01.09.2026)
LBFW_BW_2026_VDEK = 4575.05
LBFW_BW_2026_TARIF_VDEK = 4588.32
# 2027 projection escalates from the post-Tarifrate 2026 base by the statutory 3.42 %
# Veränderungswert DRG (§ 9 Abs. 1b KHEntgG). Confirm negotiation base before live billing use.
LBFW_BW_2027_PROJECTED = round(
    LBFW_BW_2026_TARIF_VDEK * (1.0 + federal.VERAENDERUNGSWERT_2027_STATUTORY), 2
)

# Re-exports for callers importing from bw_market directly
BwSiteProfile = federal.SiteProfileSpec
SYNTHETIC_DEMO_DISCLAIMER = brief.SYNTHETIC_DEMO_DISCLAIMER
short_stay_shock = scenarios.short_stay_shock

BW_DEMO_CLUSTER: tuple[federal.SiteProfileSpec, ...] = (
    federal.SiteProfileSpec(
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
    federal.SiteProfileSpec(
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
    federal.SiteProfileSpec(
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
    federal.SiteProfileSpec(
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
)


def bw_config(lbfw_mode: str = "2026_vdek", emergency_tier_policy: str = "lock_core") -> federal.StateConfig:
    if lbfw_mode == "2026_tarif":
        lbfw_eur = LBFW_BW_2026_TARIF_VDEK
        lbfw_label = "2026 BW LBFW inkl. Tarifrate (vdek Stand 30.09.2026)"
    elif lbfw_mode == "2027_projected":
        lbfw_eur = LBFW_BW_2027_PROJECTED
        lbfw_label = "2027 illustrative (2026 post-Tarifrate base x 1.0342 under § 9 Abs. 1b KHEntgG)"
    else:
        lbfw_eur = LBFW_BW_2026_VDEK
        lbfw_label = "2026 BW LBFW ohne Ausgleiche (vdek 28.05.2026)"
    return federal.StateConfig(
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
        max_road_km=120.0,
        seed=19,
        emergency_tier_policy=emergency_tier_policy,
    )


def run_bw_demo(
    workdir: Path,
    inek_dir: Path | None = None,
    lbfw_mode: str = "2026_vdek",
    cost_matrix_path: Path | None = None,
    inek_pub_path: Path | None = None,
    gba_dir: Path | None = None,
    force: bool = False,
    emergency_tier_policy: str = "lock_core",
) -> dict:
    """Run the Baden-Württemberg synthetic model pipeline via `federal.run_state_demo()`."""
    return federal.run_state_demo(
        bw_config(lbfw_mode=lbfw_mode, emergency_tier_policy=emergency_tier_policy),
        workdir=workdir,
        inek_dir=inek_dir,
        cost_matrix_path=cost_matrix_path,
        inek_pub_path=inek_pub_path,
        gba_dir=gba_dir,
        force=force,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="vektor-demo-bw", description=__doc__.splitlines()[0])
    parser.add_argument("--workdir", type=Path, default=PROJECT_ROOT / "data" / "demo_bw")
    parser.add_argument("--inek-dir", type=Path, help="folder with InEK 2027 catalogs, Kostenmatrix and DatenBrowser exports")
    parser.add_argument("--lbfw-mode", choices=["2026_vdek", "2026_tarif", "2027_projected"], default="2026_vdek")
    parser.add_argument("--emergency-policy", choices=["lock_core", "deduction_60", "ignore"], default="lock_core")
    parser.add_argument("--cost-matrix", type=Path, help="optional InEK Report-Browser cost matrix (.xlsx/.csv)")
    parser.add_argument("--inek-pub", type=Path, help="optional InEK per-Träger Vorhaltevolumen publication file")
    parser.add_argument("--gba-dir", type=Path, help="optional folder of G-BA Qualitätsbericht XML files")
    parser.add_argument("--force", action="store_true", help="overwrite an existing warehouse in workdir")
    args = parser.parse_args(argv)
    sys.stdout.reconfigure(encoding="utf-8")
    run_bw_demo(
        args.workdir, args.inek_dir, args.lbfw_mode, args.cost_matrix, args.inek_pub, args.gba_dir,
        force=args.force, emergency_tier_policy=args.emergency_policy,
    )
    print((args.workdir / "bw_cfo_brief.md").read_text(encoding="utf-8"))
    print(json.dumps({
        "cfo_brief": str(args.workdir / "bw_cfo_brief.md"),
        "technical_report": str(args.workdir / "bw_report.md"),
        "dpo_memo": str(args.workdir / "edge_out" / "dpo_anonymization_memo.md"),
        "dashboard_json": str(args.workdir / "bw_dashboard_data.json"),
        "executive_html": str(args.workdir / "bw_executive_brief.html"),
    }))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
