# Vektor-Alloc v0.1 demo report (synthetic data)

Weights: InEK aG-DRG 2027, real weights (1228 DRGs, Hauptabteilungen). Hospitals, cases, competitors, Land pots, the base rate (4,500 €) and invoices are synthetic. Land code `DE-SYN` is not a real state.

## 1. Edge collector

Read 50,630 case rows; aggregated 50,620; rejected 2 invalid and 8 out-of-scope rows. Columns present but never read: 25 (including Versicherten-ID, Geburtsjahr, PLZ, Wohnort).

Privacy checks passed: k = 5, smallest published cells {'site_lg_year': 5, 'site_lg_drg_year': 5, 'site_quarter': 5}, secondary suppression and DRG reconciliation passed. 0.06% of cases sit in suppressed LG cells (local audit only).

Exact counts stay in edge_out_local/local_audit.json. The exported manifest protects them: it shows rows read as 50630, invalid rows as '<5' and out-of-scope rows as 10 (1 to 4 become '<5', the rest round to multiples of 5).

Why the published grain is annual (share of cells and of cases that k = 5 would suppress):

| Grain | Cells | Cells below k | Cases in those cells |
|---|---|---|---|
| month x LG x DRG | 7,021 | 60.8% | 17.8% |
| year x LG x DRG | 841 | 21.9% | 0.7% |
| year x LG | 66 | 6.1% | 0.0% |

## 2. Engine F: Vorhaltevolumen 2027 for the client group

| Site | LGs | Vorhaltevolumen (BR) | Budget |
|---|---|---|---|
| 990000101 | 13 | 12,556.4 | 56,503,741 € |
| 990000102 | 11 | 6,415.7 | 28,870,445 € |
| 990000103 | 8 | 3,402.4 | 15,310,915 € |
| 990000104 | 6 | 2,235.7 | 10,060,577 € |
| 990000105 | 3 | 1,177.9 | 5,300,500 € |

Group target 116,046,178 € against a 2027 baseline of 107,164,638 € (proxy: the group's own effective Vorhalte-BR x base rate). The gap comes from the synthetic market: competitors that lose an LG keep their 2024 cases in the pot, which the assigned sites share. Pot divided by assigned Vorhalte case mix, by LG: LG001 1.00, LG004 1.44, LG011 1.13, LG014 1.00, LG023 1.08, LG024 1.09, LG038 1.06, LG039 0.98, LG042 1.52, LG053 1.23, LG054 1.11, LG056 1.10, LG064 1.13. Convergence (§ 6b KHEntgG):

| Year | Factor on (baseline - target) | Budget |
|---|---|---|
| 2027 | 1.00 | 107,164,638 € |
| 2028 | 0.66 | 110,184,362 € |
| 2029 | 0.33 | 113,115,270 € |
| 2030 | 0.00 | 116,046,178 € |

Largest losses in the deterministic stress tests:

| LG | Scenario | Change | Change % |
|---|---|---|---|
| LG001 | Neuer Wettbewerber in Mediangröße | -3,677,752 € | -9.6% |
| LG001 | Neuberechnung: Wettbewerber +25% (außerhalb 20 %) | -3,148,680 € | -8.2% |
| LG004 | Eigener kleinster Standort verliert die LG | -2,839,403 € | -100.0% |
| LG001 | Planfallzahlen der Wettbewerber +20% | -2,560,882 € | -6.7% |
| LG001 | Eigener kleinster Standort verliert die LG | -2,173,312 € | -5.7% |
| LG011 | Eigener kleinster Standort verliert die LG | -1,808,389 € | -26.5% |
| LG064 | Neuberechnung: Wettbewerber +25% (außerhalb 20 %) | -1,806,973 € | -12.6% |
| LG014 | Neuberechnung: Wettbewerber +25% (außerhalb 20 %) | -1,591,106 € | -13.9% |

Monte Carlo of competitor case numbers at the next recalculation (sigma 12 %, 20 % rule, 5,000 runs), change of the group total: P5 -1,879,483 €, median -290,783 €, P95 1,041,397 €.

Vorhalte-only what-if: move all LG023 Endoprothetik Hüfte cases from 990000104 to 990000105 (Leistungsverlagerung). Net change of the group's Vorhalte budget: 1,219 €. Whether a move pays depends on costs, which the optimiser in section 3 weighs.

## 3. Engine F: consolidation optimiser

Check of today's portfolio against the on-site requirements of Anlage 1 zu § 135e SGB V (Fundstelle: BGBl. 2026 I Nr. 228, S. 47 - 94):

| Site | LG | Required on site, missing |
|---|---|---|
| 990000105 | LG014 | LG064 |
| 990000105 | LG023 | LG064 |
| 990000105 | LG023 | LG001 |
| 990000105 | LG024 | LG064 |
| 990000105 | LG024 | LG001 |

The optimiser keeps these units feasible (an exception or cooperation is assumed) and lists them under Notes. The Land may refuse such assignments.

Robust MILP (HiGHS): it maximises the group's worst-case EBITDA over three rival scenarios, in the steady state after the next recalculation. Each unit is a site x LG; the model keeps it, or closes it and moves its patients. Specialist minimums and LGs required on site come from Anlage 1 zu § 135e SGB V. Productivity, fixed and variable costs, bed capacity, patient retention and a growth cap of 50% per unit are illustrative (synth.LG_ECONOMICS_ILLUSTRATIVE). The plan follows from them, so read it as a demonstration of the mechanics.

| Rival scenario | Revenue status quo | EBITDA status quo (margin) | EBITDA with plan (margin) | Change |
|---|---|---|---|---|
| Markt wie heute | 380,287,438 € | 22,576,658 € (5.9%) | 29,442,920 € (7.9%) | 6,866,262 € |
| Wettbewerber-Fallzahlen +20% | 369,241,073 € | 11,530,294 € (3.1%) | 18,799,772 € (5.2%) | 7,269,479 € |
| Neuer Wettbewerber je LG | 367,359,058 € | 9,648,278 € (2.6%) | 16,958,207 € (4.7%) | 7,309,928 € |

Revenue is Vorhalte budget plus rDRG revenue (care budgets for nursing and supplementary fees are outside the model). EBITDA includes 121,487,276 € of site overhead (administration, infrastructure, non-specialist staff), set so that sites start at a 1 to 5 % margin. It does not change with the plan.

Solver status Optimal. The MILP estimated its worst case at 16,959,617 €; the exact scoring with the Engine F allocator gives 16,958,207 €.

Units the plan changes (contribution = Vorhalte + rDRG revenue - variable, specialist and fixed costs, in the first scenario):

| Site | LG | Action | Cases now | Cases after | Contribution now | Contribution after |
|---|---|---|---|---|---|---|
| 990000101 | LG011 | keep, receives 693 cases | 1,795 | 2,488 | 5,033,129 € | 7,472,531 € |
| 990000102 | LG011 | close: 894 to 990000101 | 894 | 0 | 1,085,101 € | 0 € |
| 990000101 | LG014 | keep, receives 507 cases | 2,388 | 2,895 | 3,850,350 € | 4,871,290 € |
| 990000102 | LG014 | keep, receives 788 cases | 1,577 | 2,366 | 2,185,221 € | 3,830,802 € |
| 990000103 | LG014 | close: 751 to 990000101, 267 to 990000102 | 1,018 | 0 | 1,046,729 € | 0 € |
| 990000104 | LG014 | close: 741 to 990000102, 86 to 990000105 | 827 | 0 | 633,585 € | 0 € |
| 990000105 | LG014 | keep, receives 68 cases | 137 | 206 | -1,230,371 € | -1,046,192 € |
| 990000101 | LG023 | keep, receives 57 cases | 693 | 750 | 1,488,454 € | 1,706,757 € |
| 990000102 | LG023 | keep, receives 222 cases | 443 | 664 | 608,614 € | 1,462,986 € |
| 990000103 | LG023 | close: 84 to 990000101, 175 to 990000102 | 259 | 0 | -198,060 € | 0 € |
| 990000104 | LG023 | close: 106 to 990000102, 13 to 990000105 | 119 | 0 | -725,445 € | 0 € |
| 990000105 | LG023 | keep, receives 11 cases | 888 | 899 | 2,238,159 € | 2,270,098 € |
| 990000101 | LG024 | keep, receives 98 cases | 555 | 653 | 1,751,555 € | 2,250,210 € |
| 990000102 | LG024 | keep, receives 172 cases | 345 | 518 | 637,297 € | 1,539,033 € |
| 990000103 | LG024 | close: 145 to 990000101, 73 to 990000102 | 218 | 0 | -27,652 € | 0 € |
| 990000104 | LG024 | close: 147 to 990000102 | 147 | 0 | -362,121 € | 0 € |
| 990000101 | LG038 | keep, receives 499 cases | 1,304 | 1,803 | 2,241,775 € | 3,244,109 € |
| 990000102 | LG038 | close: 644 to 990000101 | 644 | 0 | 473,635 € | 0 € |
| 990000102 | LG039 | keep, receives 278 cases | 597 | 875 | 303,154 € | 936,854 € |
| 990000103 | LG039 | close: 348 to 990000102 | 348 | 0 | -297,875 € | 0 € |
| 990000102 | LG042 | keep, receives 360 cases | 896 | 1,256 | 1,967,976 € | 3,305,561 € |
| 990000103 | LG042 | close: 450 to 990000102 | 450 | 0 | 251,195 € | 0 € |
| 990000101 | LG053 | keep, receives 618 cases | 1,492 | 2,110 | 3,100,372 € | 4,646,788 € |
| 990000102 | LG053 | close: 798 to 990000101 | 798 | 0 | 1,313,242 € | 0 € |
| 990000101 | LG054 | keep, receives 387 cases | 1,090 | 1,477 | 2,691,570 € | 3,950,255 € |
| 990000102 | LG054 | close: 499 to 990000101 | 499 | 0 | 616,677 € | 0 € |
| 990000103 | LG056 | keep, receives 279 cases | 598 | 877 | 2,095,136 € | 3,585,094 € |
| 990000104 | LG056 | close: 399 to 990000103 | 399 | 0 | 1,138,512 € | 0 € |

Share of bed-day capacity used after the plan (capacity = 90 % occupancy): 990000101 99%, 990000102 85%, 990000103 78%, 990000104 65%, 990000105 94%.

Gain by number of closures (best plan for each cap; closures forced by required LGs count):

| Max closures | Closures | Worst-case gain | Units closed |
|---|---|---|---|
| 0 | 0 | 0 € |  |
| 1 | 1 | 1,193,626 € | 990000102/LG011 |
| 2 | 2 | 2,053,864 € | 990000102/LG011, 990000103/LG042 |
| 3 | 3 | 2,899,761 € | 990000102/LG011, 990000104/LG023, 990000103/LG042 |
| 4 | 4 | 3,635,014 € | 990000102/LG011, 990000104/LG023, 990000104/LG024, 990000103/LG042 |
| 5 | 5 | 4,352,594 € | 990000102/LG011, 990000103/LG023, 990000104/LG023, 990000104/LG024, 990000103/LG042 |
| 6 | 6 | 5,046,300 € | 990000102/LG011, 990000103/LG023, 990000104/LG023, 990000104/LG024, 990000103/LG039, 990000103/LG042 |
| 7 | 7 | 5,659,452 € | 990000102/LG011, 990000103/LG023, 990000104/LG023, 990000103/LG024, 990000104/LG024, 990000103/LG039, 990000103/LG042 |
| 8 | 8 | 6,257,049 € | 990000102/LG011, 990000104/LG014, 990000103/LG023, 990000104/LG023, 990000103/LG024, 990000104/LG024, 990000103/LG039, 990000103/LG042 |
| 9 | 9 | 6,708,568 € | 990000102/LG011, 990000104/LG014, 990000103/LG023, 990000104/LG023, 990000103/LG024, 990000104/LG024, 990000103/LG039, 990000103/LG042, 990000102/LG054 |
| 10 | 10 | 7,012,062 € | 990000102/LG011, 990000104/LG014, 990000103/LG023, 990000104/LG023, 990000103/LG024, 990000104/LG024, 990000102/LG038, 990000103/LG039, 990000103/LG042, 990000102/LG054 |
| 11 | 11 | 7,163,581 € | 990000102/LG011, 990000104/LG014, 990000103/LG023, 990000104/LG023, 990000103/LG024, 990000104/LG024, 990000102/LG038, 990000103/LG039, 990000103/LG042, 990000102/LG054, 990000104/LG056 |
| 12 | 12 | 7,282,122 € | 990000102/LG011, 990000103/LG014, 990000104/LG014, 990000103/LG023, 990000104/LG023, 990000103/LG024, 990000104/LG024, 990000102/LG038, 990000103/LG039, 990000103/LG042, 990000102/LG054, 990000104/LG056 |
| 13 | 13 | 7,309,928 € | 990000102/LG011, 990000103/LG014, 990000104/LG014, 990000103/LG023, 990000104/LG023, 990000103/LG024, 990000104/LG024, 990000102/LG038, 990000103/LG039, 990000103/LG042, 990000102/LG053, 990000102/LG054, 990000104/LG056 |

## 4. Engine P: price dispersion

113 of 120 products benchmarked (6 single-site, 1 flagged as unit errors). Recoverable at the internal P10 price (an actual price paid within the group): 9,266,079 € a year, 8.9% of benchmarked spend 103,751,308 €. Lines left out of the prices: quantity not positive 24, price not positive 11.

| Product | Site | KoArtGr | Avg price | P10 | Recoverable |
|---|---|---|---|---|---|
| GTIN:2000000001166 | 990000105 | 5 | 3,361.58 | 2,561.16 | 1,433,542 € |
| GTIN:2000000000022 | 990000103 | 5 | 3,076.22 | 2,596.45 | 643,376 € |
| GTIN:2000000001166 | 990000101 | 5 | 3,179.31 | 2,561.16 | 550,147 € |
| GTIN:2000000000862 | 990000101 | 5 | 2,026.45 | 1,818.74 | 351,853 € |
| GTIN:2000000000442 | 990000104 | 5 | 1,945.64 | 1,714.75 | 332,470 € |
| GTIN:2000000000329 | 990000103 | 5 | 1,285.89 | 969.55 | 327,412 € |
| GTIN:2000000000626 | 990000104 | 5 | 1,300.69 | 1,065.98 | 290,573 € |
| GTIN:2000000000022 | 990000102 | 5 | 2,905.86 | 2,596.45 | 275,682 € |
| GTIN:2000000000503 | 990000104 | 5 | 854.68 | 595.33 | 267,130 € |
| GTIN:2000000000688 | 990000105 | 5 | 1,025.30 | 813.03 | 265,549 € |

Flagged for review (max/min site price above 5x, excluded from the total): GTIN:2000000000039
