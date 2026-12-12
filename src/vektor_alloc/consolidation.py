"""Engine F, part 2: consolidation optimiser for a multi-site hospital group (robust MILP).

For every Leistungsgruppe (LG) a client site offers today, the model produces a restructuring
proposal (subject to Land Leistungsgruppen assignment approval under KHAG) deciding whether the
site keeps it and, if not, where its patients go: to another client site that keeps the LG, or
out of the group. It maximises the group's worst-case EBITDA across rival scenarios (max-min),
in the steady state after the next InEK recalculation.

Economics of a unit (site x LG):
  Vorhalte budget   pot x LBFW x C / (C + R) per Land and LG, where C is the client group's Vorhalte
                    case mix and R the rivals'. Patients leaving the group go to rivals (leak_to_rivals),
                    so C + R stays conserved and the budget is linear; without leakage the MILP uses
                    tangent cuts. Every plan and status quo is re-scored exactly with engine_f.allocate.
  rDRG revenue      treated cases x effective rDRG-BR per case x LBFW
  Variable cost     treated cases x cost per case; moved cases keep the cost of their case mix
  Specialists       FTE >= the § 135e minimum while open, FTE >= cases / cases per FTE
  Fixed & site cost per open unit; REQUIRED explicit annualised transition_cost_eur per closure;
                    site overhead released only when allow_site_closure=True and every LG at an
                    eligible site closes (net of explicit site_closure_cost_eur)
  Emergency tiers   G-BA Notfallstufen (§ 136c Abs. 4 SGB V): closing core emergency LGs
                    (LG001, LG014, LG064) at an open site with an active emergency tier is either
                    blocked (`emergency_tier_policy='lock_core'`, default) or charged the statutory
                    60 EUR/case non-participation deduction (`'deduction_60'`).

Every consolidation result is a **proposal requiring Land approval** under KHAG; hospitals cannot
unilaterally reassign Leistungsgruppen without the Land's Feststellungsbescheid.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace

import numpy as np
import pandas as pd
import pulp

from vektor_alloc import anlage1, engine_f

OUT = "out of group"
ECONOMICS_COLUMNS = [
    "site_id", "service_group_code", "rdrg_per_case", "los_days", "var_cost_per_case", "other_fixed_eur",
]
RULE_COLUMNS = ["service_group_code", "min_specialist_fte", "cases_per_specialist_fte"]

# G-BA gestuftes System von Notfallstrukturen (§ 136c Abs. 4 SGB V)
EMERGENCY_CORE_LGS = ("LG001", "LG014", "LG064")
EMERGENCY_TIERS_ACTIVE = frozenset({"basis", "erweitert", "umfassend"})
EMERGENCY_TIERS_NONE = frozenset({"none", "keine", "nicht", "nicht teilnehmend"})
EMERGENCY_TIERS_VALID = EMERGENCY_TIERS_ACTIVE | EMERGENCY_TIERS_NONE
EMERGENCY_NON_PARTICIPATION_DEDUCTION_EUR = 60.0


@dataclass
class Settings:
    cost_per_specialist_fte: float
    # REQUIRED: annualised one-off transition cost per closed unit (severance, conversion, write-downs).
    # Pass 0.0 explicitly only for theoretical unit tests so closures are never silently free.
    transition_cost_eur: float | None = None
    retention: float | pd.DataFrame = 0.85
    keep_every_lg: bool = True
    max_closures: int | None = None
    max_growth: float | None = None
    locked_open: tuple = ()
    locked_closed: tuple = ()
    leak_to_rivals: bool = True
    objective: str = "worst_case"
    breakpoints: int = 40
    time_limit_s: float = 60.0
    allow_site_closure: bool = False
    closable_sites: tuple[str, ...] | None = None
    max_fte_hire_unit: float | None = None
    max_fte_hire_site: float | None = None
    staff_transfer_rate: float = 0.0
    enforce_icu_tier_on_existing: bool = True
    emergency_tier_policy: str = "lock_core"  # 'lock_core' | 'deduction_60' | 'ignore'


@dataclass
class Result:
    status: str
    objective_milp_eur: float | None
    scenarios: pd.DataFrame
    units: pd.DataFrame
    flows: pd.DataFrame
    capacity: pd.DataFrame
    warnings: list = field(default_factory=list)
    gap_rel: float | None = None
    land_approval_required: bool = True

    def worst_case(self, plan: str) -> float:
        return float(self.scenarios.loc[self.scenarios["plan"] == plan, "ebitda_eur"].min())


def budget_cuts(pot_eur: float, rival_cm: float, c_max: float, n: int) -> list[tuple[float, float]]:
    """(intercept, slope) of tangents to B(c) = pot x c / (c + rival) at n + 1 points on [0, c_max]."""
    if rival_cm <= 0 or c_max <= 0:
        return []
    cuts = []
    for m in range(n + 1):
        c = c_max * m / n
        slope = pot_eur * rival_cm / (c + rival_cm) ** 2
        cuts.append((pot_eur * c / (c + rival_cm) - slope * c, slope))
    return cuts


def default_scenarios(market: pd.DataFrame, plan_uplift: float = 0.20) -> dict[str, list]:
    """Market as today, every rival's case number up by plan_uplift, and one new rival per LG."""
    df = engine_f.prepare_market(market)
    rivals = df[~df["is_client"] & df["assigned"]].copy()
    rivals["fz"] = rivals["plan_cases"].fillna(rivals["cases_prev"]).fillna(0.0) + rivals["case_shift"]
    rivals = rivals[rivals["fz"] > 0]
    client_keys = set(map(tuple, df.loc[df["is_client"] & df["assigned"], engine_f.KEYS].to_numpy()))
    uplift = [engine_f.SetPlanCases(r.land, r.service_group_code, r.site_id, r.fz * (1 + plan_uplift))
              for r in rivals.itertuples()]
    entrants = [engine_f.AddSite(land, lg, f"NEU-{lg}", float(group["fz"].median()))
                for (land, lg), group in rivals.groupby(engine_f.KEYS) if (land, lg) in client_keys]
    return {
        "Markt wie heute": [],
        f"Wettbewerber-Fallzahlen +{plan_uplift:.0%}": uplift,
        "Neuer Wettbewerber je LG": entrants,
    }


def _retention_rule(retention):
    if isinstance(retention, pd.DataFrame):
        table: dict[tuple[str, str], float] = {}
        for row in retention.itertuples(index=False):
            table[(row.from_site, row.to_site)] = float(row.retention)
            table.setdefault((row.to_site, row.from_site), float(row.retention))
        return lambda origin, target, same_land: table.get((origin, target))
    value = float(retention)
    return lambda origin, target, same_land: value if same_land else None


def _prepare_units(market: pd.DataFrame, economics: pd.DataFrame, lg_rules: pd.DataFrame, warnings: list) -> pd.DataFrame:
    client = market[market["is_client"] & market["assigned"]]
    no_basis = client["cases_prev"].fillna(0.0) < 1.0
    for row in client[no_basis].itertuples():
        warnings.append(f"{row.site_id} {row.service_group_code}: no basis-year cases, left out of the optimisation")
    for name, frame, columns in (("economics", economics, ECONOMICS_COLUMNS), ("lg_rules", lg_rules, RULE_COLUMNS)):
        missing = [c for c in columns if c not in frame.columns]
        if missing:
            raise ValueError(f"{name} lacks columns {missing}")
    econ_cols = ECONOMICS_COLUMNS + (["or_minutes_per_case"] if "or_minutes_per_case" in economics.columns else [])
    units = client.loc[~no_basis, ["land", "service_group_code", "site_id", "cases_prev", "vbr_prev"]].merge(
        economics[econ_cols], on=["site_id", "service_group_code"], how="left", validate="1:1")
    lacking = units[units[ECONOMICS_COLUMNS[2:]].isna().any(axis=1)]
    if len(lacking):
        raise ValueError("economics missing for " + ", ".join(
            f"{r.site_id}/{r.service_group_code}" for r in lacking.itertuples()))
    units["or_minutes_per_case"] = (
        pd.to_numeric(units["or_minutes_per_case"], errors="coerce").fillna(0.0)
        if "or_minutes_per_case" in units.columns else 0.0
    )
    rules = lg_rules.set_index("service_group_code")
    unknown = sorted(set(units["service_group_code"]) - set(rules.index))
    if unknown:
        raise ValueError(f"lg_rules lack {unknown}")
    units["vcmi"] = units["vbr_prev"] / units["cases_prev"]
    units["min_fte"] = units["service_group_code"].map(rules["min_specialist_fte"]).astype(float)
    units["cases_per_fte"] = units["service_group_code"].map(rules["cases_per_specialist_fte"]).astype(float)
    min_cases = rules["min_cases"] if "min_cases" in rules else pd.Series(dtype=float)
    units["min_cases"] = units["service_group_code"].map(min_cases).fillna(0.0).astype(float)
    req_tier = rules["required_icu_tier"] if "required_icu_tier" in rules else pd.Series(dtype=object)
    units["required_icu_tier"] = units["service_group_code"].map(req_tier)
    for column, label in (("min_fte", "min_specialist_fte"), ("cases_per_fte", "cases_per_specialist_fte")):
        lacking = sorted(units.loc[units[column].isna(), "service_group_code"].unique())
        if lacking:
            raise ValueError(f"lg_rules has no {label} for {lacking}. Anlage 1 zu § 135e SGB V delegates some LGs "
                             "to G-BA directives; set the value explicitly.")
    return units.reset_index(drop=True)


def _requirements(lg_rules: pd.DataFrame) -> dict[str, list[dict]]:
    if "requires" not in lg_rules.columns:
        return {}
    result = {}
    for row in lg_rules.itertuples(index=False):
        needs = row.requires
        if isinstance(needs, str):
            needs = [n.strip() for n in needs.split(",") if n.strip()]
        groups = []
        for item in needs if isinstance(needs, (list, tuple)) else []:
            if isinstance(item, str):
                groups.append({"min": 1, "any_of": [item]})
            elif isinstance(item, dict):
                groups.append({"min": int(item.get("min", 1)), "any_of": list(item["any_of"])})
        result[row.service_group_code] = groups
    return result


def _vorhalte_params(market, pots, lbfw, scenarios, keys) -> dict:
    params = {}
    for name, actions in scenarios.items():
        alloc = engine_f.allocate(engine_f.apply_actions(market, actions), pots, lbfw)
        for land, lg in keys:
            rows = alloc[(alloc["land"] == land) & (alloc["service_group_code"] == lg)]
            rival_cm = float(rows.loc[~rows["is_client"], "vorhalte_cm"].sum())
            params[(land, lg, name)] = (float(rows["pot_vbr"].iloc[0] * rows["lbfw_eur"].iloc[0]), rival_cm)
    return params


class _Model:
    """Index structures shared by the MILP and the exact scoring."""

    def __init__(self, units: pd.DataFrame, retention_rule):
        self.units = units
        self.U = list(units.index)
        self.site = units["site_id"].tolist()
        self.land = units["land"].tolist()
        self.lg = units["service_group_code"].tolist()
        for column in ("cases_prev", "vbr_prev", "vcmi", "rdrg_per_case", "los_days", "var_cost_per_case",
                       "other_fixed_eur", "min_fte", "cases_per_fte", "min_cases", "or_minutes_per_case"):
            setattr(self, column, [float(v) for v in units[column]])
        self.required_icu_tier = units["required_icu_tier"].tolist()
        self.fte_now = [max(self.min_fte[u], self.cases_prev[u] / self.cases_per_fte[u]) for u in self.U]
        self.sites_unique = sorted(set(self.site))
        self.by_site = {s: [u for u in self.U if self.site[u] == s] for s in self.sites_unique}
        self.keys = sorted(set(zip(self.land, self.lg)))
        self.by_key = {k: [u for u in self.U if (self.land[u], self.lg[u]) == k] for k in self.keys}
        self.by_lg: dict[str, list[int]] = {}
        for u in self.U:
            self.by_lg.setdefault(self.lg[u], []).append(u)
        self.rho: dict[tuple[int, int], float] = {}
        for u in self.U:
            for v in self.by_lg[self.lg[u]]:
                if self.site[v] != self.site[u]:
                    share = retention_rule(self.site[u], self.site[v], self.land[u] == self.land[v])
                    if share is not None:
                        self.rho[(u, v)] = share
        self.dests = {u: [v for v in self.by_lg[self.lg[u]] if (u, v) in self.rho] for u in self.U}
        self.cross_land = sorted({(self.site[u], self.site[v]) for (u, v) in self.rho if self.land[u] != self.land[v]})
        self.inflow: dict[int, list[tuple[int, float]]] = {v: [] for v in self.U}
        for (u, v), r in self.rho.items():
            self.inflow[v].append((u, r))
        self.unit_at = {(self.site[u], self.land[u], self.lg[u]): u for u in self.U}
        self.c0 = {k: sum(self.vbr_prev[u] for u in self.by_key[k]) for k in self.keys}
        self.c_max = {k: sum(self.vbr_prev[u] for u in self.by_lg[k[1]]) for k in self.keys}


def _site_params(sites: pd.DataFrame, site_ids: list[str]) -> tuple[dict, dict, dict, dict, dict, dict, float, bool]:
    idx = sites.set_index("site_id") if len(sites) else pd.DataFrame()

    def _num_map(col: str, default: float) -> dict[str, float]:
        if col not in idx.columns:
            return {s: default for s in site_ids}
        ser = pd.to_numeric(idx[col], errors="coerce")
        return {s: float(ser.loc[s]) if (s in ser.index and pd.notna(ser.loc[s])) else default for s in site_ids}

    def _str_map(col: str) -> dict[str, str | None]:
        if col not in idx.columns:
            return {}
        return {
            s: (None if (s not in idx.index or pd.isna(idx.at[s, col])) else str(idx.at[s, col]))
            for s in site_ids
        }

    bed_limits = _num_map("bed_days", np.inf)
    or_limits = _num_map("or_minutes", np.inf)
    overheads = _num_map("overhead_eur", 0.0)
    has_closure_cost_col = "site_closure_cost_eur" in idx.columns
    closure_costs = _num_map("site_closure_cost_eur", 0.0)
    icu_tiers = _str_map("icu_tier")
    emergency_tiers = _str_map("emergency_tier")

    unmatched = 0.0
    if "overhead_eur" in idx.columns:
        extra = [s for s in idx.index if s not in set(site_ids)]
        if extra:
            unmatched = float(pd.to_numeric(idx.loc[extra, "overhead_eur"], errors="coerce").fillna(0.0).sum())
    return (
        bed_limits, or_limits, overheads, closure_costs, icu_tiers, emergency_tiers, unmatched, has_closure_cost_col
    )


def optimise(market: pd.DataFrame, pots: pd.DataFrame, lbfw, economics: pd.DataFrame, lg_rules: pd.DataFrame,
             sites: pd.DataFrame, settings: Settings, scenarios: dict | None = None) -> Result:
    """Find the consolidation proposal with the best worst-case (or expected) EBITDA."""
    if settings.transition_cost_eur is None:
        raise ValueError(
            "Settings.transition_cost_eur is required so closures are never silently priced at 0 EUR. "
            "Pass a sourced annualised closure cost (e.g. severance/conversion/write-downs), or 0.0 "
            "explicitly for theoretical unit tests."
        )
    if settings.transition_cost_eur < 0:
        raise ValueError(f"transition_cost_eur must be non-negative, got {settings.transition_cost_eur}")
    if settings.emergency_tier_policy not in {"lock_core", "deduction_60", "ignore"}:
        raise ValueError(
            f"emergency_tier_policy must be 'lock_core', 'deduction_60', or 'ignore'; got {settings.emergency_tier_policy!r}"
        )

    warnings: list[str] = []
    if settings.transition_cost_eur == 0.0:
        warnings.append("transition_cost_eur is 0 EUR; gains exclude severance, conversion and write-down costs")
    if settings.max_growth is None:
        warnings.append("max_growth is None: hubs may absorb unbounded patient volume")
    if settings.max_fte_hire_unit is None and settings.max_fte_hire_site is None:
        warnings.append("max_fte_hire_unit and max_fte_hire_site are None: unbounded specialist hiring assumed")

    base = engine_f.prepare_market(market)
    scenarios = default_scenarios(base) if scenarios is None else scenarios
    units = _prepare_units(base, economics, lg_rules, warnings)
    if units.empty:
        raise ValueError("no client units with basis-year cases to optimise")
    model = _Model(units, _retention_rule(settings.retention))
    m = model
    if m.cross_land:
        warnings.append(f"moves across Länder allowed for {len(m.cross_land)} site pairs; the MILP approximates "
                        "their Vorhalte effect to first order, the reported figures are exact")
    (
        bed_limits, or_limits, site_overhead, site_closure_cost, site_icu_tiers,
        site_emergency_tiers, unmatched_overhead, has_closure_cost_col,
    ) = _site_params(sites, m.sites_unique)

    closable_set = (
        set(m.sites_unique) if settings.closable_sites is None else (set(settings.closable_sites) & set(m.sites_unique))
    )
    if settings.allow_site_closure and not has_closure_cost_col:
        if any(site_overhead[s] > 0 for s in closable_set):
            raise ValueError(
                "sites must provide explicit site_closure_cost_eur when allow_site_closure=True and "
                "overhead_eur > 0 so full-site overhead release is never paired with zero wind-down cost"
            )

    requires = _requirements(lg_rules)
    lbfw_of = (lambda land: float(lbfw[land])) if isinstance(lbfw, dict) else (lambda land: float(lbfw))
    params = _vorhalte_params(base, pots, lbfw, scenarios, m.keys)
    names = list(scenarios)

    prob = pulp.LpProblem("vektor_consolidation", pulp.LpMaximize)
    z = {u: prob.add_variable(f"z_{u}", cat="Binary") for u in m.U}
    y = {s: prob.add_variable(f"y_{i}", cat="Binary") for i, s in enumerate(m.sites_unique)}
    x = {(u, v): prob.add_variable(f"x_{u}_{v}", lowBound=0) for (u, v) in m.rho}
    out = {u: prob.add_variable(f"out_{u}", lowBound=0) for u in m.U}
    fte = {u: prob.add_variable(f"fte_{u}", lowBound=0) for u in m.U}
    hire = {u: prob.add_variable(f"hire_{u}", lowBound=0) for u in m.U}
    s_flow = (
        {(u, v): prob.add_variable(f"sf_{u}_{v}", lowBound=0) for (u, v) in m.rho}
        if settings.staff_transfer_rate > 0 else {}
    )
    cm = {k: prob.add_variable(f"cm_{i}", lowBound=0) for i, k in enumerate(m.keys)}
    budget = {(k, s): prob.add_variable(f"b_{i}_{j}") for i, k in enumerate(m.keys) for j, s in enumerate(names)}
    eta = prob.add_variable("eta")

    for s in m.sites_unique:
        at = m.by_site[s]
        if settings.allow_site_closure and s in closable_set:
            for u in at:
                prob += z[u] <= y[s]
            prob += y[s] <= pulp.lpSum(z[u] for u in at)
        else:
            prob += y[s] == 1

    treated = {v: m.cases_prev[v] * z[v] + pulp.lpSum(r * x[(u, v)] for u, r in m.inflow[v]) for v in m.U}
    for u in m.U:
        prob += pulp.lpSum(x[(u, v)] for v in m.dests[u]) + out[u] == m.cases_prev[u] - m.cases_prev[u] * z[u]
        for v in m.dests[u]:
            prob += x[(u, v)] <= m.cases_prev[u] * z[v]
        prob += fte[u] >= m.min_fte[u] * z[u]
        prob += fte[u] >= (1.0 / m.cases_per_fte[u]) * treated[u]
        if m.min_cases[u] > 0:
            prob += treated[u] >= m.min_cases[u] * z[u]
        if settings.max_growth is not None:
            prob += treated[u] <= (1.0 + settings.max_growth) * m.cases_prev[u] * z[u]

    # G-BA Notfallstufen protection (§ 136c Abs. 4 SGB V) — fail closed under lock_core / deduction_60
    if settings.emergency_tier_policy in {"lock_core", "deduction_60"}:
        if not site_emergency_tiers:
            raise ValueError(
                f"sites must include an explicit 'emergency_tier' column when emergency_tier_policy="
                f"{settings.emergency_tier_policy!r} (use 'none' for sites without a G-BA emergency tier, "
                "or set emergency_tier_policy='ignore' explicitly)"
            )
        missing_or_bad = []
        for s in m.sites_unique:
            raw_tier = site_emergency_tiers.get(s)
            norm = "" if raw_tier is None else raw_tier.strip().lower()
            if norm not in EMERGENCY_TIERS_VALID:
                missing_or_bad.append(f"{s}={raw_tier!r}")
        if missing_or_bad:
            raise ValueError(
                "Invalid or missing emergency_tier for client site(s) "
                f"{', '.join(missing_or_bad)}; expected one of {sorted(EMERGENCY_TIERS_VALID)}"
            )

    em_sites: dict[str, list[int]] = {}
    if site_emergency_tiers:
        for s in m.sites_unique:
            tier = site_emergency_tiers.get(s)
            if tier and tier.strip().lower() in EMERGENCY_TIERS_ACTIVE:
                core_units = [u for u in m.by_site[s] if m.lg[u] in EMERGENCY_CORE_LGS]
                if core_units:
                    em_sites[s] = core_units

    em_pen: dict[str, pulp.LpVariable] = {}
    if em_sites:
        if settings.emergency_tier_policy == "lock_core":
            for s, core_units in em_sites.items():
                for u in core_units:
                    prob += z[u] >= y[s]
        elif settings.emergency_tier_policy == "deduction_60":
            for i, (s, core_units) in enumerate(em_sites.items()):
                em_ok = prob.add_variable(f"em_ok_{i}", cat="Binary")
                pen = prob.add_variable(f"em_pen_{i}", lowBound=0)
                em_pen[s] = pen
                prob += em_ok <= y[s]
                for u in core_units:
                    prob += em_ok <= z[u]
                site_cases = pulp.lpSum(treated[u] for u in m.by_site[s])
                max_cases_s = sum(
                    m.cases_prev[u] + sum(r * m.cases_prev[o] for o, r in m.inflow[u]) for u in m.by_site[s]
                )
                big_m = EMERGENCY_NON_PARTICIPATION_DEDUCTION_EUR * max(max_cases_s, 1.0)
                prob += pen >= EMERGENCY_NON_PARTICIPATION_DEDUCTION_EUR * site_cases - big_m * em_ok
            warnings.append(
                f"G-BA Notfallstufen modelled via {EMERGENCY_NON_PARTICIPATION_DEDUCTION_EUR:.0f} EUR/case "
                "non-participation deduction (tier surcharges are outside the model)"
            )
        else:
            warnings.append(
                "emergency_tier_policy='ignore': G-BA Notfallstufen surcharges and 60 EUR/case deductions ignored"
            )

    if s_flow:
        for u in m.U:
            cap_u = settings.staff_transfer_rate * m.fte_now[u]
            prob += pulp.lpSum(s_flow[(u, v)] for v in m.dests[u]) <= cap_u * (1 - z[u])
            for v in m.dests[u]:
                prob += s_flow[(u, v)] <= cap_u * z[v]
    for v in m.U:
        transferred_in = pulp.lpSum(s_flow[(u, v)] for u, _ in m.inflow[v]) if s_flow else 0.0
        prob += hire[v] >= fte[v] - m.fte_now[v] - transferred_in
        if settings.max_fte_hire_unit is not None:
            prob += hire[v] <= settings.max_fte_hire_unit
    if settings.max_fte_hire_site is not None:
        for s in m.sites_unique:
            prob += pulp.lpSum(hire[v] for v in m.by_site[s]) <= settings.max_fte_hire_site

    for u in m.U:
        for group in requires.get(m.lg[u], []):
            present = [w for code in group["any_of"]
                       if (w := m.unit_at.get((m.site[u], m.land[u], code))) is not None]
            if len(present) >= group["min"]:
                prob += group["min"] * z[u] <= pulp.lpSum(z[w] for w in present)
            else:
                needed = " or ".join(group["any_of"])
                if group["min"] > 1:
                    needed = f"{group['min']} of {needed}"
                warnings.append(f"{m.site[u]}: {m.lg[u]} needs {needed} on site, which the site does not offer "
                                "today; not enforced (Land exception or cooperation required)")

    if site_icu_tiers:
        for v in m.U:
            req_tier = m.required_icu_tier[v]
            if req_tier is None or pd.isna(req_tier):
                continue
            has_tier = site_icu_tiers.get(m.site[v])
            if anlage1.icu_tier_rank(has_tier) < anlage1.icu_tier_rank(req_tier):
                warnings.append(
                    f"{m.site[v]}/{m.lg[v]}: requires LG064 tier {req_tier} (site has {has_tier or 'None'}); "
                    + (
                        "forced closed (Anlage 1 enforced)"
                        if settings.enforce_icu_tier_on_existing
                        else "inbound transfers blocked (existing unit requires Land Ausnahmegenehmigung)"
                    )
                )
                for u, _ in m.inflow[v]:
                    prob += x[(u, v)] == 0
                    if (u, v) in s_flow:
                        prob += s_flow[(u, v)] == 0
                if settings.enforce_icu_tier_on_existing:
                    prob += z[v] == 0

    for s in m.sites_unique:
        at = m.by_site[s]
        for label, per_case, lim_map in (
            ("bed-day", m.los_days, bed_limits),
            ("OR-minute", m.or_minutes_per_case, or_limits),
        ):
            limit = lim_map[s]
            if not np.isfinite(limit):
                continue
            used = sum(m.cases_prev[v] * per_case[v] for v in at)
            if limit < used:
                warnings.append(f"{s}: {label} capacity {limit:,.0f} is below today's use {used:,.0f}; raised to today's use")
                limit = used
                lim_map[s] = limit
            prob += pulp.lpSum(
                m.cases_prev[v] * per_case[v] * z[v]
                + pulp.lpSum(r * per_case[u] * x[(u, v)] for u, r in m.inflow[v])
                for v in at
            ) <= limit

    if settings.keep_every_lg:
        for members in m.by_lg.values():
            prob += pulp.lpSum(z[u] for u in members) >= 1
    for pairs, value in ((settings.locked_open, 1), (settings.locked_closed, 0)):
        for site, lg in pairs:
            hits = [u for u in m.U if m.site[u] == site and m.lg[u] == lg]
            if not hits:
                warnings.append(f"lock on {site}/{lg} ignored: no such unit")
            for u in hits:
                prob += z[u] == value
    if settings.max_closures is not None:
        prob += len(m.U) - pulp.lpSum(z.values()) <= settings.max_closures

    for k in m.keys:
        prob += cm[k] == pulp.lpSum(
            m.vbr_prev[v] * z[v] + pulp.lpSum(r * m.vcmi[u] * x[(u, v)] for u, r in m.inflow[v])
            for v in m.by_key[k])

    site_cost_expr = (
        pulp.lpSum(site_overhead[s] * y[s] + site_closure_cost[s] * (1 - y[s]) for s in m.sites_unique)
        + unmatched_overhead
    )
    em_pen_expr = pulp.lpSum(em_pen.values()) if em_pen else 0.0
    linear = pulp.lpSum(
        (lbfw_of(m.land[v]) * m.rdrg_per_case[v] - m.var_cost_per_case[v]) * m.cases_prev[v] * z[v]
        + pulp.lpSum(r * (lbfw_of(m.land[v]) * m.rdrg_per_case[u] - m.var_cost_per_case[u]) * x[(u, v)]
                     for u, r in m.inflow[v])
        - settings.cost_per_specialist_fte * fte[v]
        - m.other_fixed_eur[v] * z[v]
        - float(settings.transition_cost_eur) * (1 - z[v])
        for v in m.U) - site_cost_expr - em_pen_expr

    totals = {}
    for s in names:
        parts = []
        for k in m.keys:
            pot_eur, rival_cm = params[(k[0], k[1], s)]
            open_units = pulp.lpSum(z[u] for u in m.by_key[k])
            if rival_cm <= 0:
                prob += budget[(k, s)] <= pot_eur
                prob += budget[(k, s)] <= pot_eur * open_units
            elif settings.leak_to_rivals:
                prob += budget[(k, s)] == (pot_eur / (m.c0[k] + rival_cm)) * cm[k]
            else:
                for intercept, slope in budget_cuts(pot_eur, rival_cm, m.c_max[k], settings.breakpoints):
                    prob += budget[(k, s)] <= intercept + slope * cm[k]
                prob += budget[(k, s)] <= pot_eur * open_units
            parts.append(budget[(k, s)])
        totals[s] = linear + pulp.lpSum(parts)

    if settings.objective == "worst_case":
        for s in names:
            prob += eta <= totals[s]
        prob.setObjective(eta)
    elif settings.objective == "expected":
        prob.setObjective((1.0 / len(names)) * pulp.lpSum(totals.values()))
    else:
        raise ValueError("objective must be 'worst_case' or 'expected'")

    stats = prob.solve(pulp.HiGHS(msg=False, timeLimit=settings.time_limit_s))
    status = stats.status.name
    if not stats.has_solution:
        empty = pd.DataFrame()
        return Result(status, None, empty, empty, empty, empty, warnings)
    if status != "Optimal":
        warnings.append(f"solver stopped with status {status}; the plan may not be optimal")

    keep = {u: z[u].value() > 0.5 for u in m.U}
    moved = {(u, v): x[(u, v)].value() for (u, v) in x if x[(u, v)].value() > 1e-6}
    sent_out = {u: out[u].value() for u in m.U if out[u].value() > 1e-6}

    status_quo = _score(
        m, base, pots, lbfw, settings, scenarios, {u: True for u in m.U}, {}, {}, lbfw_of,
        site_overhead, site_closure_cost, unmatched_overhead, closable_set, em_sites,
    )
    plan = _score(
        m, base, pots, lbfw, settings, scenarios, keep, moved, sent_out, lbfw_of,
        site_overhead, site_closure_cost, unmatched_overhead, closable_set, em_sites,
    )
    scenario_table = pd.concat([status_quo["scenarios"].assign(plan="Status quo"),
                                plan["scenarios"].assign(plan="Plan")], ignore_index=True)

    units_table = units[["site_id", "service_group_code"]].copy()
    units_table["keep"] = [keep[u] for u in m.U]
    units_table["cases_now"] = m.cases_prev
    units_table["cases_after"] = plan["treated"]
    units_table["fte_now"] = status_quo["fte"]
    units_table["fte_after"] = plan["fte"]
    units_table["vorhalte_now_eur"] = status_quo["vorhalte_first"]
    units_table["vorhalte_after_eur"] = plan["vorhalte_first"]
    units_table["contribution_now_eur"] = status_quo["contribution"]
    units_table["contribution_after_eur"] = plan["contribution"]
    units_table["action"] = [_describe(u, m, keep, moved, sent_out) for u in m.U]

    flows = pd.DataFrame(
        [{"from_site": m.site[u], "to_site": m.site[v], "service_group_code": m.lg[u], "cases_moved": cases,
          "cases_arriving": cases * m.rho[(u, v)], "retention": m.rho[(u, v)]} for (u, v), cases in moved.items()]
        + [{"from_site": m.site[u], "to_site": OUT, "service_group_code": m.lg[u], "cases_moved": cases,
            "cases_arriving": 0.0, "retention": 0.0} for u, cases in sent_out.items()],
        columns=["from_site", "to_site", "service_group_code", "cases_moved", "cases_arriving", "retention"])

    cap = pd.DataFrame({
        "site_id": m.site,
        "now": [m.cases_prev[u] * m.los_days[u] for u in m.U],
        "after": plan["bed_days"],
        "or_now": [m.cases_prev[u] * m.or_minutes_per_case[u] for u in m.U],
        "or_after": plan["or_minutes"],
    }).groupby("site_id", as_index=False).sum()
    cap["site_open_after"] = [
        (any(keep[u] for u in m.by_site[s]) if (settings.allow_site_closure and s in closable_set) else True)
        for s in cap["site_id"]
    ]
    cap["capacity"] = [bed_limits[s] if np.isfinite(bed_limits[s]) else np.nan for s in cap["site_id"]]
    cap["utilisation_after"] = cap["after"] / cap["capacity"]
    cap["or_capacity"] = [or_limits[s] if np.isfinite(or_limits[s]) else np.nan for s in cap["site_id"]]
    cap["or_utilisation_after"] = cap["or_after"] / cap["or_capacity"]

    return Result(status, float(stats.objective), scenario_table, units_table, flows, cap, warnings,
                  getattr(stats, "gap_rel", None), land_approval_required=True)


def closure_frontier(market: pd.DataFrame, pots: pd.DataFrame, lbfw, economics: pd.DataFrame,
                     lg_rules: pd.DataFrame, sites: pd.DataFrame, settings: Settings,
                     scenarios: dict | None = None, max_steps: int | None = None) -> pd.DataFrame:
    """Best proposal for each cap on the number of closures (subject to Land LG approval)."""
    unrestricted = optimise(market, pots, lbfw, economics, lg_rules, sites, settings, scenarios)
    steps = int((~unrestricted.units["keep"]).sum())
    if max_steps is not None:
        steps = min(steps, max_steps)
    rows = []
    for cap in range(steps + 1):
        result = (unrestricted if cap == steps and max_steps is None else
                  optimise(market, pots, lbfw, economics, lg_rules, sites, replace(settings, max_closures=cap),
                           scenarios))
        closed = result.units.loc[~result.units["keep"]]
        rows.append({
            "max_closures": cap,
            "closures": len(closed),
            "worst_case_ebitda_eur": result.worst_case("Plan"),
            "gain_eur": result.worst_case("Plan") - result.worst_case("Status quo"),
            "units_closed": ", ".join(f"{r.site_id}/{r.service_group_code}" for r in closed.itertuples()),
        })
    return pd.DataFrame(rows)


MIN_CASES_SHOWN = 5


def _describe(u: int, m: _Model, keep: dict, moved: dict, sent_out: dict) -> str:
    if keep[u]:
        arriving = sum(cases * m.rho[(o, v)] for (o, v), cases in moved.items() if v == u)
        return f"keep, receives {arriving:,.0f} cases" if arriving >= MIN_CASES_SHOWN else "keep"
    parts = [f"{cases:,.0f} to {m.site[v]}" for (o, v), cases in moved.items() if o == u and cases >= MIN_CASES_SHOWN]
    if sent_out.get(u, 0.0) >= MIN_CASES_SHOWN:
        parts.append(f"{sent_out[u]:,.0f} {OUT}")
    return "close: " + (", ".join(parts) if parts else "cases move in small numbers")


def _score(m: _Model, base: pd.DataFrame, pots, lbfw, settings: Settings, scenarios: dict,
           keep: dict, moved: dict, sent_out: dict, lbfw_of,
           site_overhead: dict[str, float], site_closure_cost: dict[str, float],
           unmatched_overhead: float, closable_set: set[str], em_sites: dict[str, list[int]]) -> dict:
    treated, case_mix, revenue, variable, bed_days, or_minutes = [], [], [], [], [], []
    for v in m.U:
        own = m.cases_prev[v] if keep[v] else 0.0
        arrivals = [(u, cases * m.rho[(u, v)]) for (u, w), cases in moved.items() if w == v]
        treated.append(own + sum(c for _, c in arrivals))
        case_mix.append(own * m.vcmi[v] + sum(c * m.vcmi[u] for u, c in arrivals))
        revenue.append(lbfw_of(m.land[v]) * (own * m.rdrg_per_case[v] + sum(c * m.rdrg_per_case[u] for u, c in arrivals)))
        variable.append(own * m.var_cost_per_case[v] + sum(c * m.var_cost_per_case[u] for u, c in arrivals))
        bed_days.append(own * m.los_days[v] + sum(c * m.los_days[u] for u, c in arrivals))
        or_minutes.append(own * m.or_minutes_per_case[v] + sum(c * m.or_minutes_per_case[u] for u, c in arrivals))
    fte = [max(m.min_fte[v] if keep[v] else 0.0, treated[v] / m.cases_per_fte[v]) for v in m.U]
    staff = [settings.cost_per_specialist_fte * f for f in fte]
    fixed = [m.other_fixed_eur[v] if keep[v] else 0.0 for v in m.U]
    transition = [0.0 if keep[v] else float(settings.transition_cost_eur) for v in m.U]

    site_open = {
        s: (any(keep[u] for u in m.by_site[s]) if (settings.allow_site_closure and s in closable_set) else True)
        for s in m.sites_unique
    }
    overhead_incurred = sum(site_overhead[s] for s, op in site_open.items() if op) + unmatched_overhead
    released_overhead = sum(site_overhead[s] for s, op in site_open.items() if not op)
    site_transition_incurred = sum(site_closure_cost[s] for s, op in site_open.items() if not op)

    em_deduction = 0.0
    if settings.emergency_tier_policy == "deduction_60" and em_sites:
        for s, core_units in em_sites.items():
            if site_open[s] and not all(keep[u] for u in core_units):
                em_deduction += EMERGENCY_NON_PARTICIPATION_DEDUCTION_EUR * sum(treated[u] for u in m.by_site[s])

    leaked: dict[tuple, list[float]] = {}
    for u in m.U:
        lost = sent_out.get(u, 0.0) + sum(cases * (1 - m.rho[(o, v)]) for (o, v), cases in moved.items() if o == u)
        if lost > 0:
            entry = leaked.setdefault((m.land[u], m.lg[u]), [0.0, 0.0])
            entry[0] += lost
            entry[1] += lost * m.vcmi[u]

    rows, vorhalte_first = [], None
    for index, (name, actions) in enumerate(scenarios.items()):
        market = engine_f.apply_actions(base, actions)
        position = {key: i for i, key in enumerate(zip(market["land"], market["service_group_code"], market["site_id"]))}
        for v in m.U:
            i = position[(m.land[v], m.lg[v], m.site[v])]
            market.loc[i, ["assigned", "cases_prev", "vbr_prev", "plan_cases", "case_shift"]] = [
                bool(keep[v]), treated[v], case_mix[v], np.nan, 0.0]
        if settings.leak_to_rivals and leaked:
            before = engine_f.allocate(market, pots, lbfw)
            for (land, lg), (_, cm_lost) in leaked.items():
                rivals = ((before["land"] == land) & (before["service_group_code"] == lg)
                          & ~before["is_client"] & (before["vorhalte_cm"] > 0)).to_numpy()
                total = float(before.loc[rivals, "vorhalte_cm"].sum())
                for i in np.flatnonzero(rivals):
                    gained = cm_lost * before.at[i, "vorhalte_cm"] / total
                    market.at[i, "case_shift"] += gained / before.at[i, "vcmi"]
        alloc = engine_f.allocate(market, pots, lbfw)
        per_unit = alloc.set_index(["land", "service_group_code", "site_id"])["vorhaltebudget_eur"]
        if index == 0:
            vorhalte_first = [float(per_unit.get((m.land[v], m.lg[v], m.site[v]), 0.0)) for v in m.U]
        vorhalte = float(alloc.loc[alloc["is_client"], "vorhaltebudget_eur"].sum())
        row = {"scenario": name, "vorhalte_eur": vorhalte, "rdrg_eur": sum(revenue),
               "variable_cost_eur": sum(variable), "specialist_cost_eur": sum(staff),
               "fixed_cost_eur": sum(fixed), "transition_cost_eur": sum(transition),
               "site_closure_cost_eur": site_transition_incurred,
               "released_overhead_eur": released_overhead,
               "emergency_deduction_eur": em_deduction,
               "site_overhead_eur": overhead_incurred}
        row["revenue_eur"] = row["vorhalte_eur"] + row["rdrg_eur"]
        row["ebitda_eur"] = (row["revenue_eur"] - row["variable_cost_eur"] - row["specialist_cost_eur"]
                             - row["fixed_cost_eur"] - row["transition_cost_eur"]
                             - row["site_closure_cost_eur"] - row["emergency_deduction_eur"]
                             - overhead_incurred)
        row["ebitda_margin"] = row["ebitda_eur"] / row["revenue_eur"] if row["revenue_eur"] else float("nan")
        rows.append(row)

    contribution = [vorhalte_first[v] + revenue[v] - variable[v] - staff[v] - fixed[v] for v in m.U]
    return {"scenarios": pd.DataFrame(rows), "treated": treated, "fte": fte, "bed_days": bed_days,
            "or_minutes": or_minutes, "vorhalte_first": vorhalte_first, "contribution": contribution}
