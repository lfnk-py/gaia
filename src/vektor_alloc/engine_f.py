"""Engine F: Vorhaltevolumen allocation, recalculation and stress tests (Germany, KHVVG/KHAG).

Allocation follows InEK's "Konzept gemäß § 37 Absatz 1 Satz 5 KHG" of 28.09.2026 (target year 2027)
and § 37 KHG as amended by the KHAG (in force since 15.04.2026):

  Steps 1+2     The pot for a Land and a Leistungsgruppe (LG) is the sum of the effective Vorhalte-BR
                of the Land's 2024 cases in that LG (2024 data for every target year 2026-2029).
                It is an input here (`pots`); a pot is shared out in full, so it is zero-sum.
  Step 3        Every site the Land assigned the LG to gets
                    share = Fallzahl x Vorhalte-CMI / sum over all assigned sites
                in one of three constellations:
                    1  no Planfallzahl, cases in the basis year -> basis cases  x own VCMI
                    2  Planfallzahl, cases in the basis year    -> Planfallzahl x own VCMI
                    3  Planfallzahl, no cases in the basis year -> Planfallzahl x case-weighted Land/LG VCMI
                Sites without an assignment get nothing, although their 2024 cases fed the pot.
                Leistungsverlagerungen (§ 135f Abs. 1 Satz 2 SGB V) move case numbers between sites.
  Recalculation Shares are set in the first year, again two years later, then every three years.
                At a recalculation a site keeps its previous case number unless the newest one deviates
                by more than 20 %; then the full newest number applies (§ 37 Abs. 2 Satz 6-7 KHG).
  Convergence   budget(t) = target + c_t x (baseline 2027 - target) with c_2028 = 0.66,
                c_2029 = 0.33 and 0 from 2030 (§ 6b KHEntgG). 2026 and 2027 are budget-neutral.
  Euros         Vorhaltevolumen x Landesbasisfallwert.

Mindestvorhaltezahlen are not applied: none had been issued for 2027 when the concept was written.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd

KEYS = ["land", "service_group_code"]
SITE_KEYS = KEYS + ["site_id"]
MARKET_COLUMNS = ["land", "service_group_code", "site_id", "is_client", "assigned", "cases_prev", "vbr_prev", "plan_cases"]
RECALCULATION_TOLERANCE = 0.20
CONVERGENCE_FACTORS = {2028: 0.66, 2029: 0.33}


def prepare_market(market: pd.DataFrame) -> pd.DataFrame:
    missing = [c for c in MARKET_COLUMNS if c not in market.columns]
    if missing:
        raise ValueError(f"market lacks columns {missing}")
    df = market.reset_index(drop=True).copy()
    df["is_client"] = df["is_client"].astype(bool)
    df["assigned"] = df["assigned"].astype(bool)
    for column in ("cases_prev", "vbr_prev", "plan_cases"):
        df[column] = pd.to_numeric(df[column], errors="coerce").astype(float)
    df["case_shift"] = pd.to_numeric(df.get("case_shift", 0.0), errors="coerce")
    df["case_shift"] = df["case_shift"].fillna(0.0).astype(float)
    duplicated = df.duplicated(SITE_KEYS)
    if duplicated.any():
        raise ValueError(f"duplicate market rows: {df.loc[duplicated, SITE_KEYS].head(3).to_dict('records')}")
    return df


def _vcmi_parts(df: pd.DataFrame) -> tuple[np.ndarray, np.ndarray]:
    """Own Vorhalte-CMI of rows with basis-year cases, and the case-weighted Land/LG average of assigned rows."""
    cases = df["cases_prev"].fillna(0.0).to_numpy()
    has_basis = cases >= 1.0
    basis = df[df["assigned"].to_numpy() & has_basis].groupby(KEYS)[["vbr_prev", "cases_prev"]].sum()
    if basis.empty:
        average = np.full(len(df), np.nan)
    else:
        mean = basis["vbr_prev"] / basis["cases_prev"]
        average = mean.reindex(pd.MultiIndex.from_frame(df[KEYS])).to_numpy(dtype=float)
    with np.errstate(divide="ignore", invalid="ignore"):
        own = np.where(has_basis, df["vbr_prev"].to_numpy() / np.where(has_basis, cases, 1.0), np.nan)
    return own, average


def allocate(market: pd.DataFrame, pots: pd.DataFrame, lbfw: dict | float) -> pd.DataFrame:
    """Shares, Vorhaltevolumen and budget for every (Land, LG, site) row of the market."""
    df = prepare_market(market)
    if pots.duplicated(KEYS).any():
        raise ValueError("pots must hold one row per Land and LG")
    vcmi_own, vcmi_land_avg = _vcmi_parts(df)
    df = df.merge(pots[KEYS + ["pot_vbr"]], on=KEYS, how="left")  # a left merge keeps the row order

    cases = df["cases_prev"].fillna(0.0).to_numpy()
    has_basis = cases >= 1.0
    has_plan = df["plan_cases"].notna().to_numpy()
    fallzahl = np.where(has_plan, df["plan_cases"].to_numpy(), cases) + df["case_shift"].to_numpy()
    vcmi = np.where(has_basis, vcmi_own, vcmi_land_avg)
    active = df["assigned"].to_numpy() & (fallzahl > 0) & ~np.isnan(vcmi)

    df["vcmi_own"] = vcmi_own
    df["vcmi_land_avg"] = vcmi_land_avg
    df["fallzahl"] = fallzahl
    df["vcmi"] = vcmi
    df["constellation"] = np.select([~active, has_plan & has_basis, ~has_basis], [0, 2, 3], default=1)
    df["vorhalte_cm"] = np.where(active, fallzahl * np.nan_to_num(vcmi), 0.0)
    total = df.groupby(KEYS)["vorhalte_cm"].transform("sum").to_numpy()
    df["share"] = np.where(total > 0, df["vorhalte_cm"].to_numpy() / np.where(total > 0, total, 1.0), 0.0)
    df["pot_vbr"] = df["pot_vbr"].fillna(0.0)
    df["vorhaltevolumen"] = df["share"] * df["pot_vbr"]
    if isinstance(lbfw, dict):
        missing = sorted(set(df["land"]) - set(lbfw))
        if missing:
            raise ValueError(f"no Landesbasisfallwert for {missing}")
        df["lbfw_eur"] = df["land"].map(lbfw).astype(float)
    else:
        df["lbfw_eur"] = float(lbfw)
    df["vorhaltebudget_eur"] = df["vorhaltevolumen"] * df["lbfw_eur"]
    return df


# ---------------------------------------------------------------- scenario actions
@dataclass(frozen=True)
class SetPlanCases:
    land: str
    lg: str
    site_id: str
    plan_cases: float | None


@dataclass(frozen=True)
class SetAssignment:
    land: str
    lg: str
    site_id: str
    assigned: bool


@dataclass(frozen=True)
class AddSite:
    """A new provider with a Planfallzahl and no basis-year cases (constellation 3)."""
    land: str
    lg: str
    site_id: str
    plan_cases: float
    is_client: bool = False


@dataclass(frozen=True)
class ShiftCases:
    """Leistungsverlagerung: move part of one site's case number to another site."""
    land: str
    lg: str
    from_site: str
    to_site: str
    fraction: float = 1.0
    give_up_lg: bool = True  # the source site hands back the LG when everything moves


def _row_mask(df: pd.DataFrame, land: str, lg: str, site_id: str) -> pd.Series:
    return (df["land"] == land) & (df["service_group_code"] == lg) & (df["site_id"] == site_id)


def _locate(df: pd.DataFrame, land: str, lg: str, site_id: str) -> pd.Series:
    mask = _row_mask(df, land, lg, site_id)
    if not mask.any():
        raise KeyError(f"no market row for {land} / {lg} / {site_id}")
    return mask


def _new_row(land, lg, site_id, is_client, plan_cases=np.nan, case_shift=0.0) -> dict:
    return {"land": land, "service_group_code": lg, "site_id": site_id, "is_client": is_client,
            "assigned": True, "cases_prev": np.nan, "vbr_prev": np.nan,
            "plan_cases": plan_cases, "case_shift": case_shift}


def apply_actions(market: pd.DataFrame, actions: list) -> pd.DataFrame:
    df = prepare_market(market)
    for action in actions:
        if isinstance(action, SetPlanCases):
            value = np.nan if action.plan_cases is None else float(action.plan_cases)
            df.loc[_locate(df, action.land, action.lg, action.site_id), "plan_cases"] = value
        elif isinstance(action, SetAssignment):
            df.loc[_locate(df, action.land, action.lg, action.site_id), "assigned"] = action.assigned
        elif isinstance(action, AddSite):
            if _row_mask(df, action.land, action.lg, action.site_id).any():
                raise ValueError(f"{action.site_id} already serves {action.lg}")
            row = _new_row(action.land, action.lg, action.site_id, action.is_client, float(action.plan_cases))
            df = pd.concat([df, pd.DataFrame([row])], ignore_index=True)
        elif isinstance(action, ShiftCases):
            source = _locate(df, action.land, action.lg, action.from_site)
            row = df.loc[source].iloc[0]
            base = row["plan_cases"] if pd.notna(row["plan_cases"]) else (
                row["cases_prev"] if pd.notna(row["cases_prev"]) else 0.0)
            moved = action.fraction * (base + row["case_shift"])
            df.loc[source, "case_shift"] = row["case_shift"] - moved
            target = _row_mask(df, action.land, action.lg, action.to_site)
            if target.any():
                df.loc[target, "case_shift"] = df.loc[target, "case_shift"] + moved
                df.loc[target, "assigned"] = True
            else:
                new = _new_row(action.land, action.lg, action.to_site, bool(row["is_client"]), case_shift=moved)
                df = pd.concat([df, pd.DataFrame([new])], ignore_index=True)
            if action.give_up_lg and action.fraction >= 1.0:
                df.loc[_locate(df, action.land, action.lg, action.from_site), "assigned"] = False
        else:
            raise TypeError(f"unknown action {action!r}")
    return df


# ---------------------------------------------------------------- recalculation and convergence
def recalculated_cases(previous, newest, tolerance: float = RECALCULATION_TOLERANCE) -> np.ndarray:
    """§ 37 Abs. 2 KHG: keep the previous number unless the newest deviates by more than the tolerance."""
    previous = np.asarray(previous, dtype=float)
    newest = np.asarray(newest, dtype=float)
    return np.where(np.abs(newest - previous) > tolerance * previous, newest, previous)


def recalculate(market: pd.DataFrame, newest_cases, tolerance: float = RECALCULATION_TOLERANCE,
                plans: str = "clear") -> pd.DataFrame:
    """Market at a recalculation. newest_cases is aligned with the market rows (NaN: no new number).

    The number counted so far is the Planfallzahl where the Land set one, otherwise the basis-year
    cases, plus any Leistungsverlagerung. It stays unless the newest number deviates by more than the
    tolerance. Planfallzahlen are set by the Land each year, so say what happens to them:
      plans="clear"  they lapse; the counted number replaces them
      plans="keep"   the Land keeps them; rows with a Planfallzahl stay as they are
    Each site keeps its Vorhalte-CMI (its own, or the Land average if it has no basis-year cases);
    the law applies the 20 % rule to case numbers.
    """
    if plans not in ("clear", "keep"):
        raise ValueError("plans must be 'clear' or 'keep'")
    df = prepare_market(market)
    own, average = _vcmi_parts(df)
    vcmi = np.where(np.isnan(own), average, own)
    planned = df["plan_cases"].notna().to_numpy()
    previous = np.where(planned, df["plan_cases"].to_numpy(), df["cases_prev"].fillna(0.0).to_numpy())
    previous = previous + df["case_shift"].to_numpy()
    newest = np.asarray(newest_cases, dtype=float)
    counted = np.where(np.isnan(newest), previous, recalculated_cases(previous, newest, tolerance))
    update = ~planned if plans == "keep" else np.ones(len(df), dtype=bool)
    df.loc[update, "cases_prev"] = counted[update]
    df.loc[update, "vbr_prev"] = counted[update] * vcmi[update]
    df.loc[update, "case_shift"] = 0.0
    if plans == "clear":
        df["plan_cases"] = np.nan
    return df


def convergence_factor(year: int) -> float:
    if year <= 2027:
        return 1.0  # budget-neutral years: the baseline applies
    return CONVERGENCE_FACTORS.get(year, 0.0)


def convergence_path(target_eur: float, baseline_eur: float, years=(2027, 2028, 2029, 2030)) -> pd.DataFrame:
    rows = []
    for year in years:
        factor = convergence_factor(year)
        rows.append({"year": year, "factor": factor,
                     "budget_eur": target_eur + factor * (baseline_eur - target_eur)})
    return pd.DataFrame(rows)


# ---------------------------------------------------------------- comparisons and stress tests
def client_delta(base: pd.DataFrame, scenario: pd.DataFrame) -> pd.DataFrame:
    """Per client row: share, volume and budget before and after a scenario."""
    columns = SITE_KEYS + ["is_client", "share", "vorhaltevolumen", "vorhaltebudget_eur"]
    merged = base[columns].merge(scenario[columns], on=SITE_KEYS, how="outer", suffixes=("_base", "_scen"))
    is_client = np.where(merged["is_client_base"].isna(), merged["is_client_scen"], merged["is_client_base"])
    merged = merged.drop(columns=["is_client_base", "is_client_scen"]).assign(is_client=is_client.astype(bool))
    for column in ("share", "vorhaltevolumen", "vorhaltebudget_eur"):
        for suffix in ("_base", "_scen"):
            merged[column + suffix] = merged[column + suffix].fillna(0.0)
    merged["delta_eur"] = merged["vorhaltebudget_eur_scen"] - merged["vorhaltebudget_eur_base"]
    return merged[merged["is_client"]].reset_index(drop=True)


def _client_budget(alloc: pd.DataFrame, land: str, lg: str) -> float:
    mask = alloc["is_client"] & (alloc["land"] == land) & (alloc["service_group_code"] == lg)
    return float(alloc.loc[mask, "vorhaltebudget_eur"].sum())


def stress_test(market: pd.DataFrame, pots: pd.DataFrame, lbfw, plan_uplift: float = 0.20,
                inside: float = 0.15, outside: float = 0.25) -> pd.DataFrame:
    """Deterministic what-ifs per LG in which the client group holds an assignment."""
    base_market = prepare_market(market)
    base = allocate(base_market, pots, lbfw)
    rows = []
    client_lgs = base.loc[base["is_client"] & (base["constellation"] > 0), KEYS].drop_duplicates()
    for land, lg in client_lgs.itertuples(index=False):
        sub = base[(base["land"] == land) & (base["service_group_code"] == lg)]
        rivals = sub[~sub["is_client"] & (sub["constellation"] > 0)]
        own = sub[sub["is_client"] & (sub["constellation"] > 0)]
        scenarios: dict[str, tuple[str, object]] = {}
        if len(rivals):
            scenarios[f"Planfallzahlen der Wettbewerber +{plan_uplift:.0%}"] = ("actions", [
                SetPlanCases(land, lg, r.site_id, r.fallzahl * (1 + plan_uplift)) for r in rivals.itertuples()])
            scenarios["Neuer Wettbewerber in Mediangröße"] = ("actions", [
                AddSite(land, lg, f"NEU-{lg}", float(rivals["fallzahl"].median()))])
            smallest_rival = rivals.nsmallest(1, "fallzahl")["site_id"].iloc[0]
            scenarios["Kleinster Wettbewerber verliert die LG"] = ("actions", [
                SetAssignment(land, lg, smallest_rival, False)])
            rival_rows = ((base_market["land"] == land) & (base_market["service_group_code"] == lg)
                          & ~base_market["is_client"] & base_market["assigned"]).to_numpy()
            for growth, label in ((inside, "innerhalb"), (outside, "außerhalb")):
                factor = np.where(rival_rows, 1.0 + growth, 1.0)
                scenarios[f"Neuberechnung: Wettbewerber +{growth:.0%} ({label} 20 %)"] = ("recalc", factor)
        smallest_own = own.nsmallest(1, "fallzahl")["site_id"].iloc[0]
        scenarios["Eigener kleinster Standort verliert die LG"] = ("actions", [
            SetAssignment(land, lg, smallest_own, False)])

        before = _client_budget(base, land, lg)
        for name, (kind, payload) in scenarios.items():
            if kind == "actions":
                scenario_market = apply_actions(base_market, payload)
            else:
                scenario_market = recalculate(base_market, base_market["cases_prev"].to_numpy() * payload)
            after = _client_budget(allocate(scenario_market, pots, lbfw), land, lg)
            rows.append({"land": land, "service_group_code": lg, "scenario": name,
                         "client_budget_base_eur": before, "client_budget_scenario_eur": after,
                         "delta_eur": after - before, "delta_pct": (after - before) / before if before else np.nan})
    return pd.DataFrame(rows)


def monte_carlo(market: pd.DataFrame, pots: pd.DataFrame, lbfw, sigma: float = 0.12, n_sims: int = 5000,
                seed: int = 0, tolerance: float = RECALCULATION_TOLERANCE) -> tuple[pd.DataFrame, np.ndarray]:
    """Competitor case numbers at the next recalculation.

    Each assigned competitor without a Planfallzahl draws newest = previous x lognormal(mean 1, sigma);
    the 20 % rule decides what counts. Client sites keep their numbers. Returns per-LG quantiles of
    the change in the client budget and the simulated change of the client total.
    """
    base = allocate(market, pots, lbfw)
    rng = np.random.default_rng(seed)
    totals = np.zeros(n_sims)
    rows = []
    for (land, lg), sub in base.groupby(KEYS, sort=True):
        own = sub["is_client"].to_numpy()
        active = sub["constellation"].to_numpy() > 0
        if not (own & active).any():
            continue
        rival = active & ~own & sub["plan_cases"].isna().to_numpy()
        previous = sub["fallzahl"].to_numpy()[rival]
        newest = previous * rng.lognormal(-sigma**2 / 2, sigma, size=(n_sims, int(rival.sum())))
        counted = np.where(np.abs(newest - previous) > tolerance * previous, newest, previous)
        rival_cm = (counted * sub["vcmi"].to_numpy()[rival]).sum(axis=1)
        cm = sub["vorhalte_cm"].to_numpy()
        pot_eur = float(sub["pot_vbr"].iloc[0] * sub["lbfw_eur"].iloc[0])
        budget = pot_eur * cm[own].sum() / (cm[~rival].sum() + rival_cm)
        before = float(sub.loc[sub["is_client"], "vorhaltebudget_eur"].sum())
        delta = budget - before
        totals += delta
        rows.append({"land": land, "service_group_code": lg, "client_budget_base_eur": before,
                     "p05_delta_eur": float(np.quantile(delta, 0.05)), "median_delta_eur": float(np.median(delta)),
                     "p95_delta_eur": float(np.quantile(delta, 0.95)),
                     "probability_of_loss": float((delta < -0.01).mean())})
    return pd.DataFrame(rows), totals


def validate_against_publication(computed: pd.DataFrame, published: pd.DataFrame) -> tuple[pd.DataFrame, dict]:
    """Compare Engine F computed Vorhaltevolumen against InEK's official post-28.02.2027 publication."""
    keys = ["land", "service_group_code", "site_id"]
    joined = computed[keys + ["vorhaltevolumen"]].merge(
        published[keys + ["published_vorhaltevolumen_br"]], on=keys, how="inner"
    )
    if joined.empty:
        raise ValueError("No overlapping (land, service_group_code, site_id) rows between computed and published frames")
    joined["abs_error_br"] = (joined["vorhaltevolumen"] - joined["published_vorhaltevolumen_br"]).abs()
    denom = joined["published_vorhaltevolumen_br"].abs().replace(0.0, np.nan)
    joined["rel_error"] = joined["abs_error_br"] / denom
    summary = {
        "rows_compared": int(len(joined)),
        "mae_br": float(joined["abs_error_br"].mean()),
        "rmse_br": float(np.sqrt((joined["abs_error_br"] ** 2).mean())),
        "max_abs_error_br": float(joined["abs_error_br"].max()),
        "max_rel_error": float(joined["rel_error"].max()) if joined["rel_error"].notna().any() else 0.0,
        "mean_rel_error": float(joined["rel_error"].mean()) if joined["rel_error"].notna().any() else 0.0,
    }
    return joined.sort_values("abs_error_br", ascending=False, ignore_index=True), summary
