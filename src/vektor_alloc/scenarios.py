"""Policy-shock sensitivity models (2027 same-day EBM/Hybrid-DRG & 2028 Kurzzeitfallpauschalen).

Statutory basis:
  * Kurzzeitfallpauschalen (§ 17b Abs. 2a KHG, inserted by GKV-Beitragssatzstabilisierungsgesetz —
    GKV-BStabG of 24.07.2026, BGBl. 2026 I Nr. 228 of 29.07.2026): orders InEK to deliver a concept
    by 31.03.2027 for separately calculated DRG weights covering inpatient stays of up to 3 calendar
    days and at most 2 nights, with a federal calculation agreement due by 30.04.2027 (Schiedsstelle
    by 21.05.2027), first included in the 2028 DRG catalog.
  * 2027 same-day EBM vs. >=1-night Hybrid-DRG split and 01.01.2028 repeal of § 115f SGB V:
    enacted separately under the Gesetz zur Reform der Notfallversorgung (Bundestag 15.10.2026,
    Bundesrat 20.11.2026; verify final BGBl promulgation before live client use).
  * IMPORTANT: Because InEK's Kurzzeitfallpauschalen catalog is not yet published, all numeric
    discount and carve-out rates below (`same_day_ebm_discount`, `kurzzeit_carveout_share`,
    `kurzzeit_margin_discount`) are HYPOTHETICAL SENSITIVITY PARAMETERS.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from vektor_alloc import synth

KURZZEIT_EXPOSED_LGS = frozenset({"LG001", "LG004", "LG014", "LG038", "LG039"})


def short_stay_shock(
    stay_buckets: pd.DataFrame,
    lbfw_eur: float,
    same_day_ebm_discount: float = 0.45,
    kurzzeit_carveout_share: float = 0.25,
    kurzzeit_margin_discount: float = 0.30,
    exposed_lgs: set[str] | frozenset[str] | None = None,
) -> tuple[pd.DataFrame, dict]:
    """Hypothetical sensitivity analysis for 2027 same-day EBM + 2028 Kurzzeitfallpauschalen (§ 17b Abs. 2a KHG)."""
    exposed = KURZZEIT_EXPOSED_LGS if exposed_lgs is None else exposed_lgs
    if stay_buckets.empty:
        empty = pd.DataFrame(columns=[
            "site_id", "service_group_code", "cases_0_nights", "cases_1_2_nights",
            "shock_2027_sameday_eur", "shock_2028_kurzzeit_eur", "vorhalte_br_at_risk_2028",
        ])
        return empty, {
            "shock_2027_sameday_eur": 0.0,
            "shock_2028_kurzzeit_eur": 0.0,
            "vorhalte_br_at_risk_2028": 0.0,
            "total_short_stay_exposure_eur": 0.0,
            "is_hypothetical_sensitivity": True,
        }

    df = stay_buckets[~stay_buckets["is_suppressed"]].copy()
    df["total_br"] = df["sum_vorhalte_br"].fillna(0.0) + df["sum_rdrg_br"].fillna(0.0)
    df["est_rev_eur"] = np.where(
        df["total_br"] > 0, df["total_br"] * lbfw_eur, df["case_count"].astype(float) * 0.45 * lbfw_eur
    )

    rows = []
    for (site_id, lg), grp in df.groupby(["site_id", "service_group_code"], sort=True):
        zero = grp[grp["stay_bucket"] == "0_nights"]
        short_in = grp[(grp["stay_bucket"] == "1_2_nights") & (grp["care_setting"] == "INPATIENT")]
        cases_0 = float(zero["case_count"].sum())
        cases_12 = float(short_in["case_count"].sum())

        zero_hit = zero[(zero["care_setting"] == "HYBRID_DRG") | (zero["service_group_code"].isin(synth.HYBRID_ELIGIBLE_LGS))]
        shock_2027 = float(zero_hit["est_rev_eur"].sum()) * same_day_ebm_discount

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
        "total_short_stay_exposure_eur": float(
            detail["shock_2027_sameday_eur"].sum() + detail["shock_2028_kurzzeit_eur"].sum()
        ),
        "is_hypothetical_sensitivity": True,
    }
    return detail.sort_values("shock_2028_kurzzeit_eur", ascending=False, ignore_index=True), totals
