"""Engine F, part 2: consolidation optimiser for a multi-site hospital group (robust MILP).

For every Leistungsgruppe (LG) a client site offers today, the model decides whether the site keeps
it and, if not, where its patients go: to another client site that keeps the LG, or out of the
group. It maximises the group's worst-case EBITDA across rival scenarios (max-min), in the steady
state after the next InEK recalculation, when case numbers again reflect where patients are treated.

Economics of a unit (site x LG):
  Vorhalte budget   pot x LBFW x C / (C + R) per Land and LG, where C is the client group's Vorhalte
                    case mix and R the rivals'. Patients who leave the group go to rivals and take
                    their case mix with them (leak_to_rivals), so C + R stays at its status-quo value
                    c0 + R_s and the budget is exactly linear: pot x LBFW x C / (c0 + R_s). Without
                    leakage the budget is concave in C and the MILP uses tangent cuts. Moves between
                    Länder (only where the retention table lists them) shift case mix between pots;
                    there the linear form is a first-order approximation. Every plan, and the status
                    quo, is re-scored exactly with engine_f.allocate; reported figures are exact.
  rDRG revenue      treated cases x effective rDRG-BR per case x LBFW
  Variable cost     treated cases x cost per case; moved cases keep the cost of their case mix
  Specialists       FTE >= the § 135e minimum while the unit is open, FTE >= cases / cases per FTE
  Fixed cost        per open unit; a transition cost per closure (annualised); site overhead as a
                    constant (it does not change with the plan, but sets the EBITDA level)

Constraints: a closed unit sends all its cases elsewhere; only open units receive; of the patients
moved, a retention share arrives (the rest leave the group); moves stay within a Land unless the
retention table lists the pair; bed-day capacity per site; required related LGs at the same site;
optional Mindestvorhaltezahlen, locked units, a cap on closures, a cap on how far a unit may grow,
and at least one site per LG.

Fixed costs do not rise with volume in this model, so without a growth cap a hub can absorb any
number of cases that fits its beds. Set max_growth to reflect OR, ward and staffing limits.

Not modelled in v0.1: Hybrid-DRG shifts (billing follows the § 115f catalog, so the hospital does
not choose it), OR minutes, hiring limits, the 20 % rule delaying small changes, and the 2028-2029
phase-in (apply engine_f.convergence_path to the result).
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace

import numpy as np
import pandas as pd
import pulp

from vektor_alloc import engine_f

OUT = "out of group"
ECONOMICS_COLUMNS = ["site_id", "service_group_code", "rdrg_per_case", "los_days", "var_cost_per_case",
                     "other_fixed_eur"]
RULE_COLUMNS = ["service_group_code", "min_specialist_fte", "cases_per_specialist_fte"]


@dataclass
class Settings:
    cost_per_specialist_fte: float
    # Share of moved patients who arrive. A float allows moves between any two sites of the same Land;
    # a DataFrame (from_site, to_site, retention; either direction) allows only the pairs it lists.
    retention: float | pd.DataFrame = 0.85
    transition_cost_eur: float = 0.0         # annualised one-off cost per closed unit
    keep_every_lg: bool = True               # the group keeps each LG at one site at least
    max_closures: int | None = None
    max_growth: float | None = None          # a unit may grow by at most this share (OR, wards, staff)
    locked_open: tuple = ()                  # (site_id, LG) pairs that must stay open
    locked_closed: tuple = ()                # (site_id, LG) pairs that must close
    leak_to_rivals: bool = True              # patients leaving the group raise rivals' case numbers
    objective: str = "worst_case"            # or "expected" (mean over scenarios)
    breakpoints: int = 40                    # tangent cuts per Land x LG x scenario
    time_limit_s: float = 60.0


@dataclass
class Result:
    status: str
    objective_milp_eur: float | None          # the MILP's own estimate of its objective
    scenarios: pd.DataFrame                   # exact EBITDA per scenario, status quo vs plan
    units: pd.DataFrame
    flows: pd.DataFrame
    capacity: pd.DataFrame
    warnings: list = field(default_factory=list)
    gap_rel: float | None = None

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
    """Return retention(origin, target) -> share, or None where no move is allowed.

    A DataFrame allows exactly the pairs it lists (in either direction), across Länder too.
    A single number allows moves between sites of the same Land only.
    """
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
    units = client.loc[~no_basis, ["land", "service_group_code", "site_id", "cases_prev", "vbr_prev"]].merge(
        economics[ECONOMICS_COLUMNS], on=["site_id", "service_group_code"], how="left", validate="1:1")
    lacking = units[units[ECONOMICS_COLUMNS[2:]].isna().any(axis=1)]
    if len(lacking):
        raise ValueError("economics missing for " + ", ".join(
            f"{r.site_id}/{r.service_group_code}" for r in lacking.itertuples()))
    rules = lg_rules.set_index("service_group_code")
    unknown = sorted(set(units["service_group_code"]) - set(rules.index))
    if unknown:
        raise ValueError(f"lg_rules lack {unknown}")
    units["vcmi"] = units["vbr_prev"] / units["cases_prev"]
    units["min_fte"] = units["service_group_code"].map(rules["min_specialist_fte"]).astype(float)
    units["cases_per_fte"] = units["service_group_code"].map(rules["cases_per_specialist_fte"]).astype(float)
    min_cases = rules["min_cases"] if "min_cases" in rules else pd.Series(dtype=float)
    units["min_cases"] = units["service_group_code"].map(min_cases).fillna(0.0).astype(float)
    for column, label in (("min_fte", "min_specialist_fte"), ("cases_per_fte", "cases_per_specialist_fte")):
        lacking = sorted(units.loc[units[column].isna(), "service_group_code"].unique())
        if lacking:
            raise ValueError(f"lg_rules has no {label} for {lacking}. Anlage 1 zu § 135e SGB V delegates some LGs "
                             "to G-BA directives; set the value explicitly.")
    return units.reset_index(drop=True)


def _requirements(lg_rules: pd.DataFrame) -> dict[str, list[dict]]:
    """LGs required on the same site, as groups: at least `min` of `any_of`.

    `requires` may hold LG codes (each one required) or groups like Anlage 1 zu § 135e SGB V
    produces them ({"min": 1, "any_of": ["LG001", "LG014"]}).
    """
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
    """(pot in EUR, rival Vorhalte case mix) per Land, LG and scenario."""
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
                       "other_fixed_eur", "min_fte", "cases_per_fte", "min_cases"):
            setattr(self, column, [float(v) for v in units[column]])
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


def _site_overhead(sites: pd.DataFrame) -> float:
    if "overhead_eur" not in sites.columns:
        return 0.0
    return float(pd.to_numeric(sites["overhead_eur"], errors="coerce").fillna(0.0).sum())


def optimise(market: pd.DataFrame, pots: pd.DataFrame, lbfw, economics: pd.DataFrame, lg_rules: pd.DataFrame,
             sites: pd.DataFrame, settings: Settings, scenarios: dict | None = None) -> Result:
    """Find the consolidation plan with the best worst-case (or expected) EBITDA.

    economics: site_id, service_group_code, rdrg_per_case, los_days, var_cost_per_case, other_fixed_eur
    lg_rules:  service_group_code, min_specialist_fte, cases_per_specialist_fte, [min_cases], [requires]
    sites:     site_id, [bed_days] (missing: unconstrained), [overhead_eur] (constant site overhead)
    scenarios: name -> list of engine_f actions applied to rivals (default: default_scenarios)
    """
    warnings: list[str] = []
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
    overhead = _site_overhead(sites)
    requires = _requirements(lg_rules)
    lbfw_of = (lambda land: float(lbfw[land])) if isinstance(lbfw, dict) else (lambda land: float(lbfw))
    params = _vorhalte_params(base, pots, lbfw, scenarios, m.keys)
    names = list(scenarios)

    prob = pulp.LpProblem("vektor_consolidation", pulp.LpMaximize)
    z = {u: prob.add_variable(f"z_{u}", cat="Binary") for u in m.U}
    x = {(u, v): prob.add_variable(f"x_{u}_{v}", lowBound=0) for (u, v) in m.rho}
    out = {u: prob.add_variable(f"out_{u}", lowBound=0) for u in m.U}
    fte = {u: prob.add_variable(f"fte_{u}", lowBound=0) for u in m.U}
    cm = {k: prob.add_variable(f"cm_{i}", lowBound=0) for i, k in enumerate(m.keys)}
    budget = {(k, s): prob.add_variable(f"b_{i}_{j}") for i, k in enumerate(m.keys) for j, s in enumerate(names)}
    eta = prob.add_variable("eta")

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
                                "today; not enforced (exception or cooperation assumed)")

    if "bed_days" in sites.columns and len(sites):
        limits = pd.to_numeric(sites.set_index("site_id")["bed_days"], errors="coerce")
    else:
        limits = pd.Series(dtype=float)
    for site in sorted(set(m.site)):
        at = [v for v in m.U if m.site[v] == site]
        used = sum(m.cases_prev[v] * m.los_days[v] for v in at)
        limit = float(limits.get(site, np.inf))
        if not np.isfinite(limit):
            continue
        if limit < used:
            warnings.append(f"{site}: bed-day capacity {limit:,.0f} is below today's use {used:,.0f}; raised to today's use")
            limit = used
        prob += pulp.lpSum(
            m.cases_prev[v] * m.los_days[v] * z[v]
            + pulp.lpSum(r * m.los_days[u] * x[(u, v)] for u, r in m.inflow[v]) for v in at) <= limit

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

    linear = pulp.lpSum(
        (lbfw_of(m.land[v]) * m.rdrg_per_case[v] - m.var_cost_per_case[v]) * m.cases_prev[v] * z[v]
        + pulp.lpSum(r * (lbfw_of(m.land[v]) * m.rdrg_per_case[u] - m.var_cost_per_case[u]) * x[(u, v)]
                     for u, r in m.inflow[v])
        - settings.cost_per_specialist_fte * fte[v]
        - m.other_fixed_eur[v] * z[v]
        - settings.transition_cost_eur * (1 - z[v])
        for v in m.U) - overhead

    totals = {}
    for s in names:
        parts = []
        for k in m.keys:
            pot_eur, rival_cm = params[(k[0], k[1], s)]
            open_units = pulp.lpSum(z[u] for u in m.by_key[k])
            if rival_cm <= 0:  # no rival: any open unit takes the whole pot
                prob += budget[(k, s)] <= pot_eur
                prob += budget[(k, s)] <= pot_eur * open_units
            elif settings.leak_to_rivals:  # C + R is conserved, so the budget is linear in C
                prob += budget[(k, s)] == (pot_eur / (m.c0[k] + rival_cm)) * cm[k]
            else:  # lost patients vanish from the pot: concave in C, tangent cuts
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

    status_quo = _score(m, base, pots, lbfw, settings, scenarios, {u: True for u in m.U}, {}, {}, lbfw_of, overhead)
    plan = _score(m, base, pots, lbfw, settings, scenarios, keep, moved, sent_out, lbfw_of, overhead)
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

    beds = pd.DataFrame({"site_id": m.site, "now": [m.cases_prev[u] * m.los_days[u] for u in m.U],
                         "after": plan["bed_days"]}).groupby("site_id", as_index=False).sum()
    beds["capacity"] = beds["site_id"].map(limits).astype(float)
    beds["utilisation_after"] = beds["after"] / beds["capacity"]

    return Result(status, float(stats.objective), scenario_table, units_table, flows, beds, warnings,
                  getattr(stats, "gap_rel", None))


def closure_frontier(market: pd.DataFrame, pots: pd.DataFrame, lbfw, economics: pd.DataFrame,
                     lg_rules: pd.DataFrame, sites: pd.DataFrame, settings: Settings,
                     scenarios: dict | None = None, max_steps: int | None = None) -> pd.DataFrame:
    """Best plan for each cap on the number of closures, so the largest gains can be taken first.

    Plans for different caps need not be nested: the best two closures may differ from the best one
    plus another. Closures forced by required LGs count towards the cap.
    """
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


MIN_CASES_SHOWN = 5  # flows below this are kept in the flows table but left out of the action text


def _describe(u: int, m: _Model, keep: dict, moved: dict, sent_out: dict) -> str:
    if keep[u]:
        arriving = sum(cases * m.rho[(o, v)] for (o, v), cases in moved.items() if v == u)
        return f"keep, receives {arriving:,.0f} cases" if arriving >= MIN_CASES_SHOWN else "keep"
    parts = [f"{cases:,.0f} to {m.site[v]}" for (o, v), cases in moved.items() if o == u and cases >= MIN_CASES_SHOWN]
    if sent_out.get(u, 0.0) >= MIN_CASES_SHOWN:
        parts.append(f"{sent_out[u]:,.0f} {OUT}")
    return "close: " + (", ".join(parts) if parts else "cases move in small numbers")


def _score(m: _Model, base: pd.DataFrame, pots, lbfw, settings: Settings, scenarios: dict,
           keep: dict, moved: dict, sent_out: dict, lbfw_of, overhead: float = 0.0) -> dict:
    """Exact EBITDA of a plan: linear parts directly, Vorhalte via engine_f.allocate per scenario.

    Patients who leave the group go to the assigned rivals of their Land and LG, in proportion to the
    rivals' Vorhalte case mix, and take their own case mix with them. A rival's counted case number
    rises by that case mix divided by its Vorhalte-CMI, whether the number is a Planfallzahl or not,
    so every scenario values leaked patients the same way.
    """
    treated, case_mix, revenue, variable, bed_days = [], [], [], [], []
    for v in m.U:
        own = m.cases_prev[v] if keep[v] else 0.0
        arrivals = [(u, cases * m.rho[(u, v)]) for (u, w), cases in moved.items() if w == v]
        treated.append(own + sum(c for _, c in arrivals))
        case_mix.append(own * m.vcmi[v] + sum(c * m.vcmi[u] for u, c in arrivals))
        revenue.append(lbfw_of(m.land[v]) * (own * m.rdrg_per_case[v] + sum(c * m.rdrg_per_case[u] for u, c in arrivals)))
        variable.append(own * m.var_cost_per_case[v] + sum(c * m.var_cost_per_case[u] for u, c in arrivals))
        bed_days.append(own * m.los_days[v] + sum(c * m.los_days[u] for u, c in arrivals))
    fte = [max(m.min_fte[v] if keep[v] else 0.0, treated[v] / m.cases_per_fte[v]) for v in m.U]
    staff = [settings.cost_per_specialist_fte * f for f in fte]
    fixed = [m.other_fixed_eur[v] if keep[v] else 0.0 for v in m.U]
    transition = [0.0 if keep[v] else settings.transition_cost_eur for v in m.U]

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
            before = engine_f.allocate(market, pots, lbfw)  # same row order as market
            for (land, lg), (_, cm_lost) in leaked.items():
                rivals = ((before["land"] == land) & (before["service_group_code"] == lg)
                          & ~before["is_client"] & (before["vorhalte_cm"] > 0)).to_numpy()
                total = float(before.loc[rivals, "vorhalte_cm"].sum())
                for i in np.flatnonzero(rivals):  # no rival: the patients leave the Land's pot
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
               "site_overhead_eur": overhead}
        row["revenue_eur"] = row["vorhalte_eur"] + row["rdrg_eur"]
        row["ebitda_eur"] = (row["revenue_eur"] - row["variable_cost_eur"] - row["specialist_cost_eur"]
                             - row["fixed_cost_eur"] - row["transition_cost_eur"] - overhead)
        row["ebitda_margin"] = row["ebitda_eur"] / row["revenue_eur"] if row["revenue_eur"] else float("nan")
        rows.append(row)

    contribution = [vorhalte_first[v] + revenue[v] - variable[v] - staff[v] - fixed[v] for v in m.U]
    return {"scenarios": pd.DataFrame(rows), "treated": treated, "fte": fte, "bed_days": bed_days,
            "vorhalte_first": vorhalte_first, "contribution": contribution}
