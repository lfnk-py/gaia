# Vektor-Alloc v0.1

Vorhalte portfolio simulator (Engine F) and intra-group price-dispersion scanner (Engine P) for German
multi-site hospital groups, with a zero-PHI edge collector that runs inside the hospital network.

v0.1 runs end to end on synthetic hospitals. It values the cases with InEK's real aG-DRG 2027 Vorhalte/rDRG
split catalog when the workbooks are in `../hospitaldata`.

## Quickstart (PowerShell)

The virtual environment lives outside OneDrive so that sync does not churn through thousands of files.

```powershell
python -m venv $env:USERPROFILE\.venvs\vektor-alloc
& $env:USERPROFILE\.venvs\vektor-alloc\Scripts\python.exe -m pip install -e ".[dev]"
& $env:USERPROFILE\.venvs\vektor-alloc\Scripts\python.exe -m pytest
& $env:USERPROFILE\.venvs\vektor-alloc\Scripts\python.exe -m vektor_alloc.demo
```

The demo writes `data/demo/report.md`; the warehouse is `data/demo/warehouse.duckdb`. `edge_out/` holds what would leave a hospital; `edge_out_local/` holds the exact audit that stays inside.

Single steps:

```powershell
vektor-catalog --full "..\hospitaldata\Fallpauschalenkatalog 2027_2026-09-25.xlsx" --split "..\hospitaldata\Zerlegter Fallpauschalenkatalog 2027 in Vorhalte- und rDRG-Bewertungsrelationen.xlsx" --out data\catalog\aG-DRG_2027_HA.csv
vektor-edge --fall Fall.csv --grouping grouping.csv --catalog data\catalog\aG-DRG_2027_HA.csv --out edge_out --audit-csv
```

## Layout

| Path | What it does |
|---|---|
| `src/vektor_alloc/catalog.py` | Joins the two InEK 2027 workbooks into one table. Implements the effective weight per case: short stay, long stay, transfer. |
| `src/vektor_alloc/edge/collector.py` | Zero-PHI edge collector: § 21 Datei Fall plus grouper export in, k-anonymised Parquet/CSV plus manifest out. Needs only `duckdb`. |
| `src/vektor_alloc/edge/s21_fall_2026_2027.json` | Column mapping, taken from the § 21 specification of 27.11.2026. |
| `src/vektor_alloc/engine_f.py` | InEK three-step allocation, scenario actions, the 20 % recalculation rule, convergence, stress tests, Monte Carlo. |
| `src/vektor_alloc/anlage1.py` | Parser for Anlage 1 zu § 135e SGB V: per LG, the on-site and cooperation requirements, specialist minimums, and the remaining criteria as text. Also checks a portfolio for unmet on-site requirements. |
| `src/vektor_alloc/data/anlage1_135e_sgbv.json` | Parsed snapshot of Anlage 1 (Fundstelle: BGBl. 2026 I Nr. 228, retrieved 11.12.2026). |
| `src/vektor_alloc/consolidation.py` | Consolidation optimiser: a robust MILP (PuLP 4 + HiGHS) that decides per site × LG whether to keep, close or move. Every plan is re-scored exactly with Engine F; also produces the closure frontier. |
| `src/vektor_alloc/engine_p.py` | Price dispersion. The P10 benchmark is an actual price paid within the group, after unit and rebate normalisation. Credit notes, free samples and broken master data are left out and counted. GTINs and PZNs are taken only next to a label. |
| `src/vektor_alloc/sql/schema.sql` | Canonical DuckDB schema: core tables plus the German cartridge (`ref_*`). |
| `src/vektor_alloc/warehouse.py` | Loaders and the queries that feed the engines. |
| `src/vektor_alloc/synth.py` | Synthetic § 21 files, competitors and invoices. Site and IK numbers start with 99. |
| `src/vektor_alloc/datenbrowser.py` | Reads InEK DatenBrowser exports: DRG frequencies, mean and SD of the stay, and the shares of short and long stays. The demo uses the national full-year export to calibrate its synthetic case mix. |
| `tests/` | 67 tests: InEK's worked example, a check of the real catalog, optimiser cases computed by hand, Anlage 1 values checked against the statute text, and the export manifest's protection of patient counts. |

## What the source documents changed against the first draft

Checked against the InEK files in `../hospitaldata`: the § 37 concept of 28.09.2026, the § 21 specification of 27.11.2026, and both 2027 catalogs. The legal points come from a web fact-check of the consolidated KHG, KHEntgG and SGB V texts on 11.12.2026; verify them before any CFO sees them.

| First draft said | What holds | What the code does |
|---|---|---|
| Vorhalte share 60 % of DRG revenue | The 60 % applies to a cost base without variable material costs, net of nursing. In the split catalog the Vorhalte-BR is a median 35 % of each DRG weight (P10–P90: 23–42 %). | Uses the catalog's Vorhalte-BR per DRG. No 60 % factor. |
| A ±20 % corridor re-slices budgets every year | Shares are recalculated in the first year, two years later, then every three years. At a recalculation a case number that moved more than 20 % resets to the full new number (§ 37 Abs. 2 KHG). | `recalculated_cases()` / `recalculate()`; stress tests at +15 % (no effect) and +25 % (cliff). |
| Site share = case count × VCMI | Only sites the Land assigned the LG to get a share. Fallzahl = Planfallzahl if the Land set one, otherwise basis-year cases (2025 for 2027). New providers get the case-weighted Land VCMI. The pot uses 2024 cases for 2026–2029, including sites that later lose the LG. | `allocate()`; InEK's worked example is a test. |
| Convergence 0.66 / 0.33 | Confirmed (§ 6b KHEntgG). 2026–27 budget-neutral; money moves from 2028; first binding notice by 10.12.2027. | `convergence_path()` |
| Quarterly 5 % trigger | Only on request, from 2028. A surcharge applies if Q1–Q3 Vorhalte revenue is expected to trail ¼ of the budget by 5 % or more; the annual settlement evens out in full. A liquidity issue, not a P&L one. | Not modelled. `fact_site_quarter` holds the data for it. |
| FALL has `DRG`, `Behandlungsart`; ICU = `Beatmungsstunden` | FALL has no DRG column (the billed DRG is in Datei Entgelte, § 301 key). The care setting is `Entgeltbereich` (DRG/HYB/BW*/BG*/PSY/PIA/AOP). ICU is `Verweildauer-Intensiv` in days with a decimal comma. `Leistungsgruppe` is per case (LG001–LG065, LG999). | Real field names; DRG from the hospital's own 2027 grouper export. InEK regroups the basis year with aG-DRG 2027, so this is the right source. |
| Monthly site × LG × DRG cube with k = 5 | On 50,620 synthetic cases with the national DRG mix, 57 % of cells and 12 % of cases would be suppressed at that grain. At year × LG it is 0.02 % of cases. | Annual LG cube, annual DRG detail with an `*OTHER*` roll-up, quarterly site totals. Secondary suppression throughout. |
| 61 LGs | Confirmed: LG001–LG065, with LG003, LG016, LG047 and LG065 "nicht belegt". | `data/lg_catalog_2026_2027.csv` |
| Staffing minimums and co-location rules | Per Anlage 1 zu § 135e SGB V (BGBl. 2026 I Nr. 228), almost every LG needs Intensivmedizin on site. Most need three specialists; the range is 3 to 9. Four LGs defer to G-BA directives instead. | `anlage1.py` parses the table; the optimiser enforces the on-site requirements. |

## Edge collector guarantees

These are enforced in code; the run stops before writing if one fails.

- **Columns read:** only the columns named in the mapping. The manifest lists the other 25 (Versicherten-ID, Geburtsjahr, PLZ, …) as present but not read.
- **Output columns:** on an allow-list. No output value may equal a case key. A site column that is mapped by mistake is refused: more than 200 "sites" stops the run.
- **Minimum cell size:** every published cell has at least k = 5 cases. Within any group whose total can be derived, the suppressed cells sum to 0 or to at least k, so subtraction recovers nothing.
- **Reconciliation:** DRG detail reconciles exactly to the published LG totals.
- **Manifest (exported):** holds SHA-256 hashes of every output, the columns read and not read, the check results, and data-quality counts. Those counts are protected: 0 stays 0, 1–4 shows as "<5", and everything else is rounded to a multiple of 5. That stops subtracting one count from another to recover a small one.
- **Local audit (stays inside):** `<out>_local/local_audit.json` holds the exact counts, the share of cases in suppressed cells, and the grain diagnostic. It is written to a separate folder so that it cannot be shipped by accident.
- **Known gaps:**
  - No dominance rule yet for magnitude sums (ICU days, ventilation hours).
  - Staff tables are not exported. Staff counts per LG can identify individual physicians and need the same treatment.
  - Length of stay follows the FPV count of Belegungstage, so same-day and one-night stays both count as one day. Analysing Hybrid-DRG or short-stay rules needs a stay-length breakdown, which in turn needs its own suppression (sub-counts within a cell).

## Engine F in brief

`allocate(market, pots, lbfw)` implements step 3 of the InEK concept on top of given Land × LG pots. Euros are Vorhaltevolumen × Landesbasisfallwert. Scenario actions:

- `SetPlanCases`
- `SetAssignment`
- `AddSite`: a new provider
- `ShiftCases`: a Leistungsverlagerung under § 135f SGB V

`stress_test()` runs the standard what-ifs per LG; `monte_carlo()` draws competitor case numbers at the next recalculation.

`recalculate(market, newest, plans=...)` applies the 20 % rule. Its `plans` argument decides what happens to Planfallzahlen:
- `"clear"` (default): they lapse, and the counted number replaces them. The number compared with the newest one is the Planfallzahl itself.
- `"keep"`: the Land keeps them, so those rows stay unchanged.

`monte_carlo()` holds rivals with a Planfallzahl fixed.

Assumptions to revisit:
- **Recalculation:** Vorhalte-CMI stays fixed at a recalculation; only the case number moves.
- **Transfers (checked against the FPV 2027 of 24.11.2026):**
  - A transfer-in after more than 24 hours (Aufnahmeanlass V) or a transfer-out (Entlassungsgrund 06x) gets the transfer deduction (§ 3) instead of the short-stay deduction. § 1 Abs. 3 Satz 1 limits the short-stay deduction to patients who were not transferred.
  - Verlegungs-Fallpauschalen get no transfer deduction but do get the short-stay deduction (§ 1 Abs. 1 Satz 3, Abs. 3 Satz 2). 104 of the catalog's 119 Verlegungs-Fallpauschalen have a short-stay threshold.
  - A transfer-in after at most 24 hours (A) counts as not transferred, so the short-stay rule applies (§ 3 Abs. 2 Satz 2).
  - Not covered: the exemption for transfers to certified weaning units (§ 3 Abs. 6), and leave days, which § 1 Abs. 7 excludes from the length of stay.
- **2027 baseline:** proxied by the group's own effective Vorhalte-BR × base rate.
- **Weights:** Belegabteilung weights are not imported (Hauptabteilung weights are used for every case).
- **Exclusions:** Hybrid-DRG candidates are not excluded from the basis year.
- **Mindestvorhaltezahlen:** not applied. The regulation was due by 12.12.2026, with effect 1–3 years later.

## Consolidation optimiser

`consolidation.optimise(market, pots, lbfw, economics, lg_rules, sites, Settings(...))` decides, for every unit (client site × LG), whether to keep it. A closed unit's patients go to other client sites that keep the LG, or out of the group. `sites` holds `site_id`, optional `bed_days` and optional `overhead_eur`.

**Objective.** The worst-case EBITDA over the rival scenarios (`objective="expected"` takes the mean). The scenarios are: market as today, rivals' case numbers +20 %, and one new rival per LG. The model takes the steady-state view after the next InEK recalculation, so case numbers follow the patients.

**Economics per unit:**
- **Vorhalte budget:** with leakage on (the default), the budget is linear in the group's case mix and the MILP is exact.
  - Patients who leave the group go to rivals in the same Land and take their case mix with them. The group's case mix plus the rivals' therefore stays at its status-quo value, so pot × C / (C + R) becomes pot × C / (c0 + R).
  - Without leakage the budget is concave, and the MILP uses tangent cuts.
  - Moves between Länder shift case mix between pots, and are approximated to first order.
- **rDRG revenue.**
- **Variable cost per case.**
- **Specialist FTE:** at least the § 135e minimum while the unit is open, otherwise scaling with cases.
- **Other fixed cost** per open unit.
- **Transition cost** per closure, annualised.
- **Site overhead:** a constant per site. It sets the EBITDA level, not the decisions.
- **Leakage valuation:** in the exact scoring, leaked patients raise each rival's counted case number by their case mix. This applies whether or not the rival has a Planfallzahl, so all scenarios value them the same way.

**Constraints:**
- Retention by site pair. A single number allows moves within a Land only; a retention table allows exactly the pairs it lists, across Länder too.
- Bed-day capacity per site.
- LGs required on site.
- Growth cap per unit (`max_growth`).
- Units locked open or closed.
- Cap on closures (`max_closures`).
- Every LG kept at one site at least (`keep_every_lg`).
- Optional Mindestvorhaltezahlen (`min_cases` in `lg_rules`).

**Exact scoring.** Every plan, and the status quo, is re-scored with `engine_f.allocate`; the reported figures are those. The MILP's estimate matches them exactly, except in two cases:
- scenarios with a new rival valued at the Land-average case mix, which shifts when the group's own mix changes;
- moves between Länder.

In the demo the gap is under 0.01 %.

**Closure frontier.** `closure_frontier()` re-solves for each cap on closures, so the largest gains show first. In the demo, 3 of 15 closures capture about a third of the value and 7 capture about two thirds.

**Why the growth cap matters.** Fixed costs here do not rise with volume. Without `max_growth`, a hub would absorb any number of cases that fits its beds. The demo uses 50 %.

**Not modelled:**
- Hybrid-DRG shifts: billing follows the § 115f catalog, not the hospital's choice.
- OR minutes and hiring limits.
- The 20 % rule delaying small changes.
- The 2028–2029 phase-in: apply `engine_f.convergence_path` to the result.

In the demo, specialist minimums and on-site requirements come from Anlage 1. Productivity, costs, distances, the growth cap and the site overhead are illustrative (`synth.LG_ECONOMICS_ILLUSTRATIVE`). The overhead is set so that sites start at a 1–5 % EBITDA margin, as German hospital groups do.

Since the calibration, revenue per case is realistic, so small units carry their fixed costs (0.3–1.5 M€ a unit) at a clear loss. The plan's gain is therefore large: about +9.5 M€, or 4.5 percentage points of margin, which is probably on the high side. Real fixed costs come from the group's cost accounting. The plan demonstrates the mechanics; it is not advice.

## Demo calibration

If `../hospitaldata` holds an InEK DatenBrowser export of the basis year's regular delivery (`Daten_*.xlsx`, "Datenlieferung DRG 2025 …"), the demo uses it:
- **DRG mix:** within each Leistungsgruppe, synthetic cases follow the national case numbers per DRG.
- **Length of stay:** drawn per DRG from a gamma distribution with the national mean and standard deviation.

With the national 2025 export (16.5 million cases), the synthetic mean stay matches the national mean at the same DRG mix: 6.29 against 6.25 days. Revenue per case is about 4,470 €, close to a case-mix index of 1.0; before the calibration it was about 7,600 €.

Short and long stays come out at 19 % and 9 %, against 17.5 % and 6 % across all German cases. The gap is partly the group's narrower DRG mix and partly the gamma distribution's tail. The report prints this comparison every run.

`datenbrowser.read_export()` also reads filtered exports (by Land, for example). That is the starting point for sizing a real market.

## Anlage 1 zu § 135e SGB V

`anlage1.rules_frame()` returns one row per LG from the packaged snapshot:
- the specialist minimum (`min_specialist_fte`);
- whether specialists must be available at all times;
- the on-site requirements as groups, each "at least n of these LGs";
- the Intensivmedizin tier required (Komplex or Hochkomplex);
- the cooperation requirements.

`anlage1.site_requirement_gaps(portfolio)` lists the units of a portfolio that miss an on-site requirement today. In the demo, the orthopaedic clinic lacks Intensivmedizin and Allgemeine Innere Medizin for Endoprothetik Hüfte and Knie.

Refresh the snapshot when the law changes:

```powershell
& $env:USERPROFILE\.venvs\vektor-alloc\Scripts\python.exe -m vektor_alloc.anlage1 --out src\vektor_alloc\data\anlage1_135e_sgbv.json
```

What is used, and what is only stored:
- **Used:** only the Mindestvoraussetzungen bind. The optimiser enforces the on-site groups and the specialist minimums, counted as FTE.
- **Stored, not modelled:**
  - the Auswahlkriterien;
  - equipment and qualification texts;
  - the Intensivmedizin tier;
  - cooperation requirements, which a partner is assumed to cover.
- **Not enforced:** Nierentransplantation (LG062) has a nested rule ("two of …, or one of …"), so it is flagged and left out.
- **No minimum:** LG022 and LG043–LG045 defer to G-BA directives and carry no specialist minimum. The optimiser asks for an explicit value.
- **Units that fail today:** they stay feasible in the optimiser, which assumes an exception or cooperation. They are listed so that you can judge them.

## Legal and data notes

- **Market data:** InEK sends each hospital its 2027 Vorhaltevolumen per LG by 28.02.2027, then publishes the figures per Träger on its website. That only covers Länder that report their LG assignments by 31.12.2026.
  - This is free, exact competitor data, better than estimating from G-BA reports.
  - It also means a CFO gets the current state for free; the value of the product lies in scenarios.
- **InEK LG definitions handbook:** its terms bar commercial use and redistribution. Rely on the hospital's certified grouper, as the collector does, or license one.
- **G-BA Qualitätsberichte (XML):** free via the Qb-Datenportal, and commercial use is allowed if declared on the order form.
  - Cite the source and reporting year.
  - The G-BA must be told about outputs that name individual hospitals; this applies to any dossier about a named group.
- **§ 393 SGB V:** covers personal data only. Pseudonymised § 21 extracts in a cloud fall under it; truly anonymous aggregates do not. Get a DPO or legal opinion on the edge output before the first pilot.

## Next steps

1. **Real optimiser inputs:**
   - costs from the group's cost accounting (`fact_site_resources`);
   - OR minutes and hiring limits as further constraints;
   - the Intensivmedizin tier of each site, checked against the tiers Anlage 1 requires.
2. **InEK publication harvester:** a loader for the per-Träger Vorhaltevolumen InEK publishes after 28.02.2027, feeding `ref_site_lg_basis` and `ref_land_lg_volume`.
3. **More collector inputs:** pass the § 21 file `Krankenhausstruktur_Leistungsgruppen` through to `ref_lg_assignment`; add Belegabteilung weights and the Hybrid-DRG exclusion.
4. **LLM product normaliser:** for invoice lines without a GTIN or PZN.
