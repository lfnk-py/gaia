"""Synthetic data for development, tests and the demo. Nothing here describes a real hospital.

* group_cases(): a § 21-shaped Datei Fall with the full header of the 27.11.2026 specification,
  patient fields filled with synthetic marker values (so tests can prove none reaches an output),
  plus the matching grouping export (IK;KH-internes-Kennzeichen;DRG).
* external_market(): competitor sites, LG assignments and Land pots for Engine F.
* procurement_lines(): invoice lines for Engine P.

Standortnummern and IKs start with 99, so they cannot collide with real ones (sites start with 77).
FIXTURE_CATALOG holds invented weights for tests that must run without the InEK workbooks.
"""

from __future__ import annotations

import csv
import hashlib
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

from vektor_alloc import anlage1
from vektor_alloc.engine_p import gtin_check_digit

FALL_HEADER = [
    "IK", "Entlassender-Standort", "Entgeltbereich", "KH-internes-Kennzeichen", "Versicherten-ID",
    "Vertragskennzeichen-64b-Modellvorhaben", "IK-der-Krankenkasse", "Geburtsjahr", "Geburtsmonat",
    "Geschlecht", "PLZ", "Wohnort", "Stadtteil", "Aufnahmedatum", "Aufnahmeanlass", "Aufnahmegrund",
    "Fallzusammenführung", "Fallzusammenführungsgrund", "Aufnahmegewicht", "Entlassungsdatum",
    "Entlassungsgrund", "Alter-in-Tagen-am-Aufnahmetag", "Alter-in-Jahren-am-Aufnahmetag",
    "Patientennummer", "Interkurrente-Dialysen", "Beatmungsstunden", "Behandlungsbeginn-vorstationär",
    "Behandlungstage-vorstationär", "Behandlungsende-nachstationär", "Behandlungstage-nachstationär",
    "IK-Verlegungs-KH", "Belegungstage-in-anderem-Entgeltbereich", "Beurlaubungstage-PSY",
    "Kennung-Besonderer-Fall-Modellvorhaben", "Verweildauer-Intensiv", "Leistungsgruppe",
]
GROUPING_HEADER = ["IK", "KH-internes-Kennzeichen", "DRG"]
# High-entropy patient fields whose values must never appear in any output.
PII_COLUMNS = ["KH-internes-Kennzeichen", "Versicherten-ID", "Patientennummer", "Wohnort", "IK-der-Krankenkasse"]

SYNTH_IK = "990000001"

# Illustrative mapping of Leistungsgruppen to base DRGs, used only to make synthetic case mixes
# plausible. Real cases carry the LG in Datei Fall, assigned by the hospital's grouper.
LG_DRG_PREFIXES = {
    "LG001": ["F62", "F67", "F71", "E77", "E65", "E79", "G67", "G72", "K60", "K62", "L63", "T60", "X62"],
    "LG004": ["G46", "G47", "H41", "G48"],
    "LG011": ["F24", "F49", "F52", "F56", "F58"],
    "LG014": ["G23", "H08", "G09", "G24", "G26", "J08"],
    "LG023": ["I47", "I08"],
    "LG024": ["I44", "I43"],
    "LG025": ["I46", "I47"],
    "LG026": ["I43", "I44"],
    "LG028": ["I09", "I10", "I53", "I54"],
    "LG030": ["K04", "K07"],
    "LG038": ["L64", "L20", "L06", "M02", "L17"],
    "LG039": ["N04", "N07", "N10", "N21", "N25", "N62"],
    "LG042": ["O60", "O01", "O65"],
    "LG053": ["B76", "B77", "B71", "B81", "B80"],
    "LG054": ["B70", "B39"],
    "LG056": ["B44", "F48", "I34", "E42"],
    "LG064": ["A07", "A09", "A11", "A13"],
}
HYBRID_ELIGIBLE_LGS = {"LG014", "LG024", "LG038"}


@dataclass(frozen=True)
class SiteProfile:
    site_id: str
    name: str
    lg_cases: dict


DEMO_GROUP = [
    SiteProfile("990000101", "Synth-Klinikum Nord (Maximalversorgung)", {
        "LG001": 9000, "LG004": 900, "LG011": 1800, "LG014": 2600, "LG023": 700, "LG024": 600,
        "LG038": 1400, "LG039": 900, "LG042": 1600, "LG053": 1500, "LG054": 1100, "LG056": 900, "LG064": 700}),
    SiteProfile("990000102", "Synth-Klinikum Mitte (Schwerpunkt)", {
        "LG001": 6000, "LG011": 900, "LG014": 1700, "LG023": 450, "LG024": 380, "LG038": 700,
        "LG039": 600, "LG042": 900, "LG053": 800, "LG054": 500, "LG064": 300}),
    SiteProfile("990000103", "Synth-Krankenhaus West (Grundversorgung)", {
        "LG001": 3800, "LG014": 1100, "LG023": 260, "LG024": 240, "LG039": 350, "LG042": 450, "LG056": 600,
        "LG064": 120}),
    SiteProfile("990000104", "Synth-Krankenhaus Ost (Grundversorgung)", {
        "LG001": 3200, "LG014": 900, "LG023": 120, "LG024": 160, "LG056": 400, "LG064": 90}),
    SiteProfile("990000105", "Synth-Fachklinik Orthopädie", {"LG023": 900, "LG024": 850, "LG014": 150}),
]

TEST_GROUP = [
    SiteProfile("990000101", "Test Nord", {"LG001": 900, "LG011": 160, "LG014": 260, "LG023": 70, "LG054": 40}),
    SiteProfile("990000102", "Test Süd", {"LG001": 600, "LG014": 140, "LG023": 30, "LG064": 25}),
]


def _fixture_entry(code, br, vorhalte_share, mvwd, ugvd, ugvd_day, ogvd, ogvd_day, transfer_day, transfer_drg=False):
    def split(value):
        if value is None:
            return None, None
        vorhalte = round(value * vorhalte_share, 4)
        return vorhalte, round(value - vorhalte, 4)

    vbr, rdrg = split(br)
    u_v, u_r = split(ugvd_day)
    o_v, o_r = split(ogvd_day)
    t_v, t_r = split(transfer_day)
    return {
        "drg_code": code, "mdc": "SYNTHETIC", "partition": "M", "label": f"synthetic fixture {code}",
        "br_ha": br, "vorhalte_br": vbr, "rdrg_br": rdrg, "mvwd": mvwd,
        "ugvd_first_day": ugvd, "ugvd_br_day": ugvd_day, "ugvd_vorhalte_br_day": u_v, "ugvd_rdrg_br_day": u_r,
        "ogvd_first_day": ogvd, "ogvd_br_day": ogvd_day, "ogvd_vorhalte_br_day": o_v, "ogvd_rdrg_br_day": o_r,
        "transfer_br_day": transfer_day, "transfer_vorhalte_br_day": t_v, "transfer_rdrg_br_day": t_r,
        "is_transfer_drg": transfer_drg,
    }


# Invented weights in real DRG-code format. For tests only; not InEK values.
FIXTURE_CATALOG = {e["drg_code"]: e for e in [
    _fixture_entry("F62C", 0.900, 0.36, 7.5, 2, 0.250, 16, 0.060, 0.080),
    _fixture_entry("F62D", 0.650, 0.38, 5.4, 1, 0.200, 12, 0.050, 0.070),
    _fixture_entry("E77C", 0.820, 0.35, 6.8, 2, 0.230, 15, 0.055, 0.075),
    _fixture_entry("G67C", 0.420, 0.40, 3.1, None, None, 8, 0.045, 0.060),
    _fixture_entry("T60E", 1.150, 0.33, 9.2, 2, 0.300, 20, 0.065, 0.090),
    _fixture_entry("F52B", 1.300, 0.30, 4.0, 1, 0.400, 10, 0.070, 0.110),
    _fixture_entry("F58B", 0.950, 0.31, 2.9, None, None, 7, 0.065, 0.100),
    _fixture_entry("G23C", 0.780, 0.37, 3.2, None, None, 8, 0.060, 0.090),
    _fixture_entry("H08B", 0.700, 0.36, 3.0, None, None, 8, 0.058, 0.085),
    _fixture_entry("G24C", 0.600, 0.39, 2.2, None, None, 6, 0.052, 0.080),
    _fixture_entry("I47C", 1.900, 0.28, 8.1, 3, 0.350, 17, 0.060, 0.090),
    _fixture_entry("I44C", 1.750, 0.29, 7.4, 2, 0.330, 15, 0.058, 0.085),
    _fixture_entry("B70F", 0.980, 0.42, 6.3, 2, 0.260, 14, 0.062, 0.090),
    _fixture_entry("B70I", 0.420, 0.45, 2.4, 1, 0.120, 6, 0.050, 0.090, transfer_drg=True),
    _fixture_entry("A13H", 4.200, 0.30, 15.5, 4, 0.500, 30, 0.110, 0.150),
]}


def _lg_pools(catalog: dict, lgs: list[str], rng: np.random.Generator) -> dict[str, list[str]]:
    pools = {}
    for lg in lgs:
        prefixes = set(LG_DRG_PREFIXES.get(lg, []))
        codes = sorted(c for c in catalog if c[:3] in prefixes)
        if not codes:
            codes = sorted(catalog)[:12]
        pools[lg] = [codes[i] for i in rng.permutation(len(codes))]
    return pools


def _pool_weights(codes: list[str], stats: pd.DataFrame | None) -> np.ndarray:
    """DRG frequencies within an LG pool: national case numbers if given, else a Zipf curve."""
    if stats is not None:
        counts = np.array([float(stats["cases"].get(code, 0.0)) for code in codes])
        if counts.sum() > 0:
            return counts / counts.sum()
    zipf = 1.0 / np.arange(1, len(codes) + 1) ** 1.1
    return zipf / zipf.sum()


def _draw_los(rng: np.random.Generator, entry: dict, stats: pd.DataFrame | None, drg: str) -> int:
    """Length of stay: a gamma fitted to the national mean and SD of the DRG, else around the catalog mean."""
    if stats is not None and drg in stats.index:
        mean, sd = stats.at[drg, "mean_los"], stats.at[drg, "sd_los"]
        if pd.notna(mean) and mean > 0:
            if pd.isna(sd) or sd <= 0:
                return max(1, int(round(mean)))
            return max(1, int(round(rng.gamma((mean / sd) ** 2, sd * sd / mean))))
    mvwd = entry.get("mvwd") or 4.0
    return max(1, int(round(rng.gamma(2.0, mvwd / 2.0))))


def group_cases(
    catalog: dict,
    sites: list[SiteProfile],
    year: int = 2025,
    seed: int = 7,
    inject_invalid: bool = True,
    drg_stats: pd.DataFrame | None = None,
) -> tuple[list[list[str]], list[list[str]], pd.DataFrame]:
    """Return (fall rows, grouping rows, truth table) for the client group's sites.

    drg_stats (drg_code, cases, mean_los, sd_los), e.g. from an InEK DatenBrowser export, sets the
    DRG mix within each LG and the length of stay per DRG. Without it, a Zipf curve and the catalog's
    mean length of stay are used.
    """
    rng = np.random.default_rng(seed)
    stats = None if drg_stats is None else drg_stats.drop_duplicates("drg_code").set_index("drg_code")
    pools = _lg_pools(catalog, sorted({lg for s in sites for lg in s.lg_cases}), rng)
    start = date(year, 1, 1)
    days_in_year = (date(year + 1, 1, 1) - start).days
    fall_rows: list[list[str]] = []
    grouping_rows: list[list[str]] = []
    truth: list[dict] = []
    seq = 0

    for s_idx, site in enumerate(sites, start=1):
        for lg, n in site.lg_cases.items():
            codes = pools[lg]
            drg_idx = rng.choice(len(codes), size=n, p=_pool_weights(codes, stats))
            area = np.full(n, "DRG", dtype=object)
            if lg in HYBRID_ELIGIBLE_LGS:
                area[rng.random(n) < 0.06] = "HYB"
            if lg in {"LG014", "LG023", "LG024"}:
                area[(rng.random(n) < 0.01) & (area == "DRG")] = "BGD"
            transfer_in = rng.random(n) < 0.03
            transfer_out = (rng.random(n) < 0.04) & ~transfer_in
            dis_offsets = rng.integers(0, days_in_year, size=n)
            ages = rng.integers(18, 43, size=n) if lg == "LG042" else rng.integers(18, 96, size=n)

            for i in range(n):
                seq += 1
                drg = codes[drg_idx[i]]
                los = 1 if area[i] == "HYB" else _draw_los(rng, catalog[drg], stats, drg)
                dis = start + timedelta(days=int(dis_offsets[i]))
                same_day = los == 1 and rng.random() < 0.3
                adm = dis if same_day else dis - timedelta(days=los)
                if lg == "LG064":
                    icu = min(float(los), round(rng.gamma(1.6, 1.8) * 4) / 4 + 0.25)
                    vent = int(rng.gamma(2.0, 30.0)) if rng.random() < 0.6 else 0
                elif rng.random() < 0.04:
                    icu = min(float(los), round(rng.gamma(1.2, 1.0) * 4) / 4 + 0.25)
                    vent = 0
                else:
                    icu, vent = 0.0, 0
                case_key = f"F{s_idx}{seq:09d}"
                adm_reason = "V" if transfer_in[i] else str(rng.choice(["E", "N"], p=[0.55, 0.45]))
                dis_reason = "069" if transfer_out[i] else str(
                    rng.choice(["019", "079", "099", "109"], p=[0.9, 0.02, 0.05, 0.03]))
                row = {
                    "IK": SYNTH_IK,
                    "Entlassender-Standort": site.site_id,
                    "Entgeltbereich": area[i],
                    "KH-internes-Kennzeichen": case_key,
                    "Versicherten-ID": f"X{(seq * 7919 + 13) % 10**9:09d}",
                    "IK-der-Krankenkasse": f"10999{int(rng.integers(0, 10000)):04d}",
                    "Geburtsjahr": str(year - int(ages[i])),
                    "Geschlecht": str(rng.choice(["w", "m", "d"], p=[0.51, 0.485, 0.005])),
                    "PLZ": f"{int(rng.integers(1067, 99999)):05d}",
                    "Wohnort": f"Synthstadt-{int(rng.integers(1, 400))}",
                    "Aufnahmedatum": f"{adm:%Y%m%d}{int(rng.integers(0, 24)):02d}{int(rng.integers(0, 60)):02d}",
                    "Aufnahmeanlass": adm_reason,
                    "Aufnahmegrund": "0101",
                    "Fallzusammenführung": "N",
                    "Entlassungsdatum": f"{dis:%Y%m%d}{int(rng.integers(0, 24)):02d}{int(rng.integers(0, 60)):02d}",
                    "Entlassungsgrund": dis_reason,
                    "Alter-in-Jahren-am-Aufnahmetag": str(int(ages[i])),
                    "Patientennummer": f"P{seq:010d}",
                    "Interkurrente-Dialysen": "0",
                    "Beatmungsstunden": str(vent),
                    "IK-Verlegungs-KH": "990009999" if transfer_in[i] else "",
                    "Belegungstage-in-anderem-Entgeltbereich": "0",
                    "Kennung-Besonderer-Fall-Modellvorhaben": "0",
                    "Verweildauer-Intensiv": f"{icu:.2f}".replace(".", ","),
                    "Leistungsgruppe": lg,
                }
                fall_rows.append([row.get(column, "") for column in FALL_HEADER])
                grouped = rng.random() >= 0.005
                if grouped:
                    grouping_rows.append([SYNTH_IK, case_key, drg])
                truth.append({
                    "site_id": site.site_id, "case_key": case_key, "billing_area": area[i],
                    "service_group_code": lg, "drg_code": drg if grouped else None, "los": los,
                    "is_transfer": bool(transfer_in[i] or transfer_out[i]), "discharge_date": dis,
                    "valid": True,
                })

    # A few out-of-scope psychiatry cases (no LG) and, optionally, two broken rows.
    for j in range(8):
        seq += 1
        site = sites[j % len(sites)]
        dis = start + timedelta(days=40 + j)
        row = {"IK": SYNTH_IK, "Entlassender-Standort": site.site_id, "Entgeltbereich": "PSY",
               "KH-internes-Kennzeichen": f"Y9{seq:09d}", "Versicherten-ID": f"X{(seq * 7919 + 13) % 10**9:09d}",
               "Patientennummer": f"P{seq:010d}", "Wohnort": "Synthstadt-psy",
               "Aufnahmedatum": f"{dis - timedelta(days=20):%Y%m%d}0800", "Entlassungsdatum": f"{dis:%Y%m%d}1200",
               "Aufnahmeanlass": "E", "Entlassungsgrund": "019", "Verweildauer-Intensiv": "0", "Leistungsgruppe": ""}
        fall_rows.append([row.get(column, "") for column in FALL_HEADER])
    if inject_invalid:
        broken = [
            {"Entlassender-Standort": sites[0].site_id, "Aufnahmedatum": "2025XX010000"},
            {"Entlassender-Standort": "12345", "Aufnahmedatum": f"{year}03010800"},
        ]
        for j, override in enumerate(broken):
            seq += 1
            row = {"IK": SYNTH_IK, "Entgeltbereich": "DRG", "KH-internes-Kennzeichen": f"Z9{seq:09d}",
                   "Versicherten-ID": f"X{(seq * 7919 + 13) % 10**9:09d}", "Patientennummer": f"P{seq:010d}",
                   "Wohnort": "Synthstadt-broken", "Entlassungsdatum": f"{year}03050900",
                   "Verweildauer-Intensiv": "0", "Leistungsgruppe": "LG001", **override}
            fall_rows.append([row.get(column, "") for column in FALL_HEADER])

    return fall_rows, grouping_rows, pd.DataFrame(truth)


def stay_profile(truth: pd.DataFrame, catalog: dict, drg_stats: pd.DataFrame | None = None) -> dict:
    """Length-of-stay profile of the synthetic inpatient cases, to compare with InEK's figures.

    Short stays (InEK: Kurzlieger) reach at most the catalog's first day with deduction; long stays
    (Langlieger) at least the first day with supplement. With drg_stats, the national mean length of
    stay of the same DRGs, weighted by the synthetic mix, is added for comparison.
    """
    rows = truth[(truth["billing_area"] == "DRG") & truth["drg_code"].isin(list(catalog))]
    first_deduction = pd.to_numeric(rows["drg_code"].map(lambda c: catalog[c]["ugvd_first_day"]))
    first_supplement = pd.to_numeric(rows["drg_code"].map(lambda c: catalog[c]["ogvd_first_day"]))
    short = first_deduction.notna() & (rows["los"] <= first_deduction.fillna(-1))
    long = ~short & first_supplement.notna() & (rows["los"] >= first_supplement.fillna(np.inf))
    profile = {
        "cases": int(len(rows)),
        "mean_los": float(rows["los"].mean()),
        "Kurzlieger": float(short.mean()),
        "Normallieger": float(1.0 - short.mean() - long.mean()),
        "Langlieger": float(long.mean()),
    }
    if drg_stats is not None:
        national = drg_stats.drop_duplicates("drg_code").set_index("drg_code")["mean_los"].dropna()
        mix = rows["drg_code"].value_counts()
        known = mix.index.intersection(national.index)
        profile["national_mean_los_same_mix"] = (
            float((national[known] * mix[known]).sum() / mix[known].sum()) if len(known) else None)
        profile["cases_with_national_figures"] = float(mix[known].sum() / mix.sum()) if len(mix) else None
    return profile


def write_rows(path: Path, header: list[str], rows: list[list]) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle, delimiter=";", lineterminator="\n")
        writer.writerow(header)
        writer.writerows(rows)
    return path


# Probability that a competitor keeps an LG in the synthetic 2027 assignment. Basic LGs stay almost
# everywhere; specialised ones are concentrated.
ASSIGNMENT_RATE = {"LG001": 0.98, "LG014": 0.97, "LG064": 0.95, "LG042": 0.9}
DEFAULT_ASSIGNMENT_RATE = 0.8


def external_market(client_basis: pd.DataFrame, land: str, seed: int = 11, pool_size: int = 24):
    """Competitor sites, 2027 LG assignments and Land pots around the client group's own basis.

    client_basis columns: site_id, service_group_code, cases, sum_vbr (client sites, prior year).
    Returns (market, pots). Competitors that lose an LG keep their 2024 cases in the Land pot,
    as in InEK's concept, so the assigned sites share a larger pot.
    """
    rng = np.random.default_rng(seed)
    pool = [f"9900002{j:02d}" for j in range(1, pool_size + 1)]
    market_rows, pot_rows = [], []
    for lg, sub in client_basis.groupby("service_group_code", sort=True):
        vcmi_client = sub["sum_vbr"].sum() / sub["cases"].sum()
        median_cases = float(sub["cases"].median())
        rows = [
            {"site_id": r.site_id, "is_client": True, "assigned": True,
             "cases_prev": float(r.cases), "vbr_prev": float(r.sum_vbr)}
            for r in sub.itertuples(index=False)
        ]
        for site in rng.choice(pool, size=int(rng.integers(3, 9)), replace=False):
            cases = max(5.0, float(np.round(rng.lognormal(np.log(median_cases), 0.6))))
            vcmi = vcmi_client * float(rng.normal(1.0, 0.07))
            keeps = rng.random() < ASSIGNMENT_RATE.get(lg, DEFAULT_ASSIGNMENT_RATE)
            rows.append({"site_id": str(site), "is_client": False, "assigned": bool(keeps),
                         "cases_prev": cases, "vbr_prev": cases * vcmi})
        pot = sum(r["vbr_prev"] * float(rng.uniform(0.93, 1.07)) for r in rows)
        market_rows += [{"land": land, "service_group_code": lg, "plan_cases": np.nan, **r} for r in rows]
        pot_rows.append({"land": land, "service_group_code": lg, "pot_vbr": pot})
    return pd.DataFrame(market_rows), pd.DataFrame(pot_rows)


# Illustrative productivity and cost figures for the consolidation demo. Specialist minimums and
# on-site requirements come from Anlage 1 zu § 135e SGB V instead (vektor_alloc.anlage1).
# Replace these with the group's own cost accounting before using any result.
# LG: (cases per specialist FTE, other fixed EUR a year)
LG_ECONOMICS_ILLUSTRATIVE = {
    "LG001": (700, 800_000),
    "LG004": (400, 600_000),
    "LG011": (350, 1_500_000),
    "LG014": (400, 900_000),
    "LG023": (250, 500_000),
    "LG024": (250, 450_000),
    "LG025": (180, 550_000),
    "LG026": (180, 500_000),
    "LG028": (220, 650_000),
    "LG030": (250, 400_000),
    "LG038": (400, 500_000),
    "LG039": (400, 400_000),
    "LG042": (350, 900_000),
    "LG053": (450, 400_000),
    "LG054": (300, 700_000),
    "LG056": (300, 300_000),
    "LG064": (150, 1_200_000),
}
# Illustrative OR minutes per inpatient case by LG (0 for non-surgical/medical LGs).
LG_OR_MINUTES_ILLUSTRATIVE = {
    "LG001": 0.0,
    "LG004": 15.0,
    "LG011": 45.0,
    "LG014": 70.0,
    "LG023": 105.0,
    "LG024": 100.0,
    "LG025": 145.0,
    "LG026": 140.0,
    "LG028": 120.0,
    "LG030": 95.0,
    "LG038": 60.0,
    "LG039": 55.0,
    "LG042": 35.0,
    "LG053": 0.0,
    "LG054": 10.0,
    "LG056": 0.0,
    "LG064": 25.0,
}
DEMO_SITE_ICU_TIER = {
    "990000101": "Hochkomplex",
    "990000102": "Komplex",
    "990000103": "Basis",
    "990000104": "Basis",
    "990000105": None,
}
COST_PER_SPECIALIST_FTE_ILLUSTRATIVE = 230_000.0
TRANSITION_COST_ILLUSTRATIVE = 250_000.0  # per closed unit, annualised
SITE_CLOSURE_COST_SHARE_ILLUSTRATIVE = 0.25  # annualised wind-down cost as share of site overhead
DEMO_SITE_DISTANCE_KM = {
    ("990000101", "990000102"): 35, ("990000101", "990000103"): 55, ("990000101", "990000104"): 60,
    ("990000101", "990000105"): 40, ("990000102", "990000103"): 30, ("990000102", "990000104"): 35,
    ("990000102", "990000105"): 8, ("990000103", "990000104"): 50, ("990000103", "990000105"): 32,
    ("990000104", "990000105"): 30,
}


def consolidation_inputs(units: pd.DataFrame, lbfw: float, seed: int = 13):
    """Economics, rules, bed capacity and retention for the consolidation demo.

    units columns: site_id, service_group_code, cases, sum_vorhalte_br, sum_rdrg_br, rdrg_per_case, los_days.
    Specialist minimums and on-site requirements: Anlage 1 zu § 135e SGB V. Illustrative: productivity
    and fixed costs per LG; variable cost of 45 % of DRG revenue per case (x a site factor); beds at
    82 % today and 90 % at most; a share of patients following a moved service that falls with distance.
    """
    rng = np.random.default_rng(seed)
    factor = {s: float(rng.uniform(0.95, 1.05)) for s in sorted(units["site_id"].unique())}
    revenue_per_case = (units["sum_vorhalte_br"] + units["sum_rdrg_br"]) / units["cases"] * lbfw
    economics = units[["site_id", "service_group_code", "rdrg_per_case", "los_days"]].assign(
        var_cost_per_case=0.45 * revenue_per_case * units["site_id"].map(factor),
        other_fixed_eur=units["service_group_code"].map(lambda lg: LG_ECONOMICS_ILLUSTRATIVE.get(lg, (300, 600_000))[1]),
        or_minutes_per_case=units["service_group_code"].map(lambda lg: LG_OR_MINUTES_ILLUSTRATIVE.get(lg, 0.0)),
    )
    statute = anlage1.rules_frame().set_index("service_group_code")
    rules = pd.DataFrame([
        {"service_group_code": lg,
         "min_specialist_fte": statute.loc[lg, "min_specialist_fte"],
         "cases_per_specialist_fte": LG_ECONOMICS_ILLUSTRATIVE.get(lg, (300, 600_000))[0],
         "requires": statute.loc[lg, "site_requirements"] if statute.loc[lg, "site_requirements_enforceable"] else [],
         "required_icu_tier": statute.loc[lg, "required_icu_tier"]}
        for lg in sorted(set(units["service_group_code"]))
    ])
    bed_days = (units["cases"] * units["los_days"]).groupby(units["site_id"]).sum()
    or_used = (units["cases"] * economics["or_minutes_per_case"]).groupby(units["site_id"]).sum()
    sites = (bed_days / 0.82 * 0.90).rename("bed_days").reset_index()
    sites["or_minutes"] = sites["site_id"].map(or_used / 0.82 * 0.90)
    sites["icu_tier"] = sites["site_id"].map(DEMO_SITE_ICU_TIER)

    # Site overhead: administration, infrastructure (InEK Kostenartengruppen 7 and 8) and staff other
    # than the specialists modelled per LG. It is set so that each site starts at an EBITDA margin of
    # 1 to 5 % (larger sites higher), in line with German hospital groups. It does not change with the
    # plan, so it moves the EBITDA level, not the decisions.
    by_lg = rules.set_index("service_group_code")
    revenue = (units["sum_vorhalte_br"] + units["sum_rdrg_br"]) * lbfw
    specialists = np.maximum(units["service_group_code"].map(by_lg["min_specialist_fte"]).astype(float),
                             units["cases"] / units["service_group_code"].map(by_lg["cases_per_specialist_fte"]))
    contribution = (revenue - economics["var_cost_per_case"] * units["cases"]
                    - specialists * COST_PER_SPECIALIST_FTE_ILLUSTRATIVE - economics["other_fixed_eur"])
    per_site = pd.DataFrame({"site_id": units["site_id"], "revenue": revenue, "contribution": contribution}
                            ).groupby("site_id").sum()
    target_margin = 0.01 + 0.04 * per_site["revenue"] / per_site["revenue"].max()
    overhead = (per_site["contribution"] - target_margin * per_site["revenue"]).clip(lower=0.0)
    sites["overhead_eur"] = sites["site_id"].map(overhead).fillna(0.0)
    sites["site_closure_cost_eur"] = (sites["overhead_eur"] * SITE_CLOSURE_COST_SHARE_ILLUSTRATIVE).round(2)

    retention = pd.DataFrame([
        {"from_site": a, "to_site": b, "retention": float(np.clip(0.95 - 0.005 * km, 0.5, 0.95))}
        for (a, b), km in DEMO_SITE_DISTANCE_KM.items()
    ])
    return economics, rules, sites, retention


COST_GROUPS = {  # median price per base unit (EUR), log-sd across products
    "4a": ("Arzneimittel", 2.0, 1.2),
    "4b": ("Arzneimittel Einzelkosten", 150.0, 1.0),
    "5": ("Implantat", 900.0, 0.8),
    "6a": ("Medizinischer Sachbedarf", 4.0, 1.0),
    "6b": ("Medizinischer Sachbedarf Einzelkosten", 60.0, 0.9),
    "6c": ("Bezogene Leistung", 40.0, 0.7),
}


def procurement_lines(
    site_ids: list[str],
    seed: int = 5,
    n_products: int = 120,
    year: int = 2025,
    target_spend_eur: float | None = None,
) -> pd.DataFrame:
    """Invoice lines with realistic noise: box vs. piece units, rebates, one booking error, credit
    notes and free samples."""
    rng = np.random.default_rng(seed)
    vendors = [hashlib.sha256(f"synthetic-vendor-{i}".encode()).hexdigest()[:12] for i in range(14)]
    site_factor = {s: float(rng.lognormal(0.0, 0.04)) for s in site_ids}
    groups = list(COST_GROUPS)
    rows = []
    for j in range(n_products):
        group = groups[j % len(groups)]
        label, median, sd = COST_GROUPS[group]
        base_price = float(rng.lognormal(np.log(median), sd))
        body = f"200{j:09d}"
        gtin = body + str(gtin_check_digit(body))
        buyers = [site_ids[0]] if j % 20 == 0 else list(
            rng.choice(site_ids, size=int(rng.integers(2, len(site_ids) + 1)), replace=False))
        for site in buyers:
            price = base_price * site_factor[site] * float(rng.lognormal(0.0, 0.09))
            vendor = vendors[int(rng.integers(0, len(vendors)))]
            units = 10.0 if rng.random() < 0.2 else 1.0
            rebate = float(rng.choice([0.0, 2.0, 3.0, 5.0], p=[0.85, 0.05, 0.05, 0.05]))
            for _ in range(int(rng.integers(3, 10))):
                quantity = float(rng.integers(1, 40) if units > 1 else rng.integers(5, 400))
                desc = f"{label} {j:03d}" + (f" GTIN {gtin}" if j % 5 else "")
                rows.append({
                    "tx_id": f"TX{len(rows) + 1:07d}",
                    "site_id": str(site),
                    "invoice_date": date(year, 1, 1) + timedelta(days=int(rng.integers(0, 365))),
                    "vendor_id_hash": vendor,
                    "raw_sku_desc": desc,
                    "std_product_code": None if j % 25 == 7 else f"GTIN:{gtin}",
                    "inek_cost_group": group,
                    "unit_of_measure": "PCK" if units > 1 else "ST",
                    "units_per_uom": units,
                    "quantity": quantity,
                    "net_unit_price_eur": round(price * units * float(rng.normal(1.0, 0.01)), 4),
                    "contract_rebate_pct": rebate or None,
                })
    lines = pd.DataFrame(rows)
    # Booking error: a box price recorded as a piece price at one site of a multi-site product.
    error_code = "GTIN:" + "200000000003" + str(gtin_check_digit("200000000003"))
    mask = (lines["std_product_code"] == error_code) & (lines["site_id"] == lines.loc[
        lines["std_product_code"] == error_code, "site_id"].iloc[0])
    lines.loc[mask, "net_unit_price_eur"] *= 10
    lines.loc[mask, "units_per_uom"] = 1.0
    lines.loc[mask, "unit_of_measure"] = "ST"
    # Lines every ERP export contains and a price comparison must skip.
    lines.loc[lines.index[::97], "quantity"] *= -1                 # credit notes (Gutschriften)
    lines.loc[lines.index[5::211], "net_unit_price_eur"] = 0.0     # free samples and consignment
    if target_spend_eur is not None and target_spend_eur > 0:
        # Scale quantities proportionally so total positive KAG 4-6 spend matches target_spend_eur
        # (typically ~16-18% of hospital group revenue), without altering unit prices or dispersion.
        valid_mask = (lines["quantity"] > 0) & (lines["net_unit_price_eur"] > 0) & (lines["std_product_code"] != error_code)
        rebate = lines.loc[valid_mask, "contract_rebate_pct"].fillna(0.0) / 100.0
        raw_spend = float((lines.loc[valid_mask, "quantity"] * lines.loc[valid_mask, "net_unit_price_eur"] * (1.0 - rebate)).sum())
        if raw_spend > 0:
            scale = target_spend_eur / raw_spend
            lines["quantity"] = np.where(
                lines["quantity"] > 0,
                np.maximum(1.0, np.round(lines["quantity"] * scale)),
                -np.maximum(1.0, np.round(np.abs(lines["quantity"]) * scale)),
            )
    return lines
