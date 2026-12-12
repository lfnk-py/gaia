# Data Sources, Primary References & Commercial Licensing Registry

This document tracks every external regulatory, statistical, or market dataset referenced by
**Vektor-Alloc**, its verified primary source, and the legal conditions that apply before any
commercial deployment.

> **Repository Policy:** No copyrighted third-party InEK workbooks, InEK Report-Browser exports,
> G-BA XML archives, or real hospital § 21 files are committed to this repository. Synthetic demo
> modules (`synth.py`, `bw_market.py`, `stmgp_by.py`) use strictly fictional hospital and operator
> names (`99`-prefixed synthetic IDs) and carry an explicit synthetic-data banner on every output.

---

## 1. Verified Public Regulatory & Rate Sources

| Dataset / Parameter | Value(s) Used in Code | Primary Source & Verification Date | Licensing / Reuse Status |
| :--- | :--- | :--- | :--- |
| **Anlage 1 zu § 135e SGB V** (61 active *Leistungsgruppen*, specialist FTE minimums, on-site requirements, LG064 ICU tiers) | `src/vektor_alloc/data/anlage1_135e_sgbv.json` (`BGBl. 2026 I Nr. 228`) | `gesetze-im-internet.de` (official federal statute text) | **Official work (`§ 5 UrhG`)** — copyright-exempt statutory text. |
| **§ 21 KHEntgG Datensatzbeschreibung** (2026/2027) | `src/vektor_alloc/edge/s21_fall_2026_2027.json` | InEK GmbH (`v21-KHEntgG_A-2026_2027_Endfassung_20261127.pdf`, 27.11.2026) | Schema field names only; client supplies own § 21 files strictly on-premise. |
| **Vorhaltevolumen Concept** (§ 37 Abs. 1 Satz 5 KHG) | `src/vektor_alloc/engine_f.py` | InEK GmbH (*Konzept gemäß § 37 Absatz 1 Satz 5 KHG*, Stand 28.09.2026) | Public statutory calculation methodology; **unvalidated against live InEK per-site figures until after 28.02.2027** (validation hook in `engine_f.validate_against_publication()`). |
| **G-BA Stufenmodell Notfallstrukturen** | `EMERGENCY_CORE_LGS = ("LG001", "LG014", "LG064")`, `60.00 €/case` non-participation deduction | G-BA *Regelungen zu einem gestuften System von Notfallstrukturen in Krankenhäusern* (§ 136c Abs. 4 SGB V) | Public statutory framework; exact surcharge levels per tier vary by agreement and must be entered by the hospital group. |
| **2027 Veränderungswert (DRG)** | `3.42 %` (`federal.VERAENDERUNGSWERT_2027_STATUTORY`) | **§ 9 Abs. 1b KHEntgG** as amended by the *GKV-Beitragssatzstabilisierungsgesetz* (`GKV-BStabG` of 24.07.2026, `BGBl. 2026 I Nr. 228` of 29.07.2026): for 2027–2029 the *Veränderungswert* equals the BMG § 71 Abs. 3 SGB V *Veränderungsrate* (`3.42 %`, 04.09.2026). Per GKV-Spitzenverband, Destatis's *Orientierungswert* published 30.09.2026 (`3.55 %` incl. *Pflege* / `3.03 %` ex-*Pflege*) has no effect for 2027; the `min(Veränderungsrate, Orientierungswert)` cap starts in 2030 | Statutory rate; still verify state-level *Ausgleiche* before client billing forecasts. |
| **2027 Same-Day Split & 2028 Kurzzeitfallpauschalen** | Structural mechanism in `scenarios.py`; numerical discounts (`45 % / 25 % / 30 %`) flagged **hypothetical sensitivity parameters** | **§ 17b Abs. 2a KHG** inserted by `GKV-BStabG` (`BGBl. 2026 I Nr. 228` of 29.07.2026): InEK concept for *Kurzzeitfallpauschalen* (≤3 calendar days / ≤2 nights) due **31.03.2027**, calculation agreement due **30.04.2027**, first in 2028 catalog. Separately, the *Gesetz zur Reform der Notfallversorgung* (Bundestag 15.10.2026, Bundesrat 20.11.2026) introduces the 2027 same-day EBM / ≥1-night Hybrid-DRG split and repeals § 115f SGB V on 01.01.2028 | Enacted legal framework; exact DRG scope and tariff discounts remain hypothetical until InEK publishes the 2028 catalog. |
| **Baden-Württemberg LBFW 2026** | `4,575.05 €` (*ohne Ausgleiche*, ab 01.06.2026); `4,588.32 €` (*inkl. Tariferhöhungsrate*, ab 01.09.2026; *Zahlbetrag* `4,658.78 €`) | vdek *Landesbasisfallwerte 2026* (`LBFW_2026_Final_2026.05.28.pdf` & `LBFW_2026_inkl_Tarifrate_Stand_30092026.pdf`, `vdek.com`, verified 12.12.2026) | Confirm whether 2027 state negotiations start from the pre- or post-*Tarifrate* 2026 base (~0.3 % delta); code uses post-*Tarifrate* base for 2027 projection and documents the assumption. |
| **Bayern LBFW 2026** | `4,562.26 €` (*ohne Ausgleiche*); `4,575.46 €` (*inkl. Tariferhöhungsrate*; *Zahlbetrag* `4,615.06 €`) | vdek *Landesbasisfallwerte 2026* (`LBFW_2026_Final_2026.05.28.pdf` & `LBFW_2026_inkl_Tarifrate_Stand_30092026.pdf`, `vdek.com`, verified 12.12.2026) | Same *Tarifrate* base verification applies before live 2027 negotiation modeling. |

---

## 2. Third-Party Datasets & Competition-Law Boundaries (Legal Review Required Before Commercial SaaS)

| Dataset / Feature | Code Module | Owner / Legal Rule | Commercial Risk & Required Mitigation |
| :--- | :--- | :--- | :--- |
| **aG-DRG Fallpauschalenkatalog 2027 & Zerlegter Katalog 2027** | `catalog.py` | InEK GmbH (`g-drg.de`, `© InEK GmbH`) | Workbooks are **not** bundled in this repo. Confirm InEK download terms or use Bring-Your-Own-Export (`--inek-dir`) per client. |
| **InEK DatenBrowser & aG-DRG-Report-Browser 2026** (`RepBrDrg_*_Kosten.csv`) | `datenbrowser.py`, `cost_matrix.py` | InEK GmbH (`datenbrowser.inek.org`, `© InEK GmbH`) | **Unreviewed for commercial SaaS redistribution.** `federal.run_state_demo()` no longer auto-loads Report-Browser files into demo briefs; requires explicit `--cost-matrix` opt-in. Legal counsel must check InEK *Nutzungsbedingungen* before any derived norm-cost figures reach prospects or paying clients. |
| **G-BA Qualitätsberichte der Krankenhäuser (XML)** | `gba_qb.py` | Gemeinsamer Bundesausschuss (`qb-datenportal.g-ba.de/anb`) | Free of charge (`§ 3 ANB`), but subject to **`§ 9 ANB` contractual penalties**: **(1)** Execute the *Auftragsformular* declaring redistribution (`§ 2 ANB`); **(2)** Include mandatory attribution (`§ 136b Abs. 1 S. 1 Nr. 3 SGB V / Qb-R`) and partial-excerpt disclaimer pointing to `www.g-ba.de/qualitaetsberichte` (`§ 4 & § 5 ANB`); **(3)** Flow down `§ 5 ANB` terms to recipients. |
| **Engine P Procurement Price Benchmarking** | `engine_p.py` | **§ 1 GWB / Art. 101 TFEU** (German & EU antitrust law) | **Strictly single-group internal use only.** `engine_p.price_dispersion()` rejects inputs containing multiple `group_id` values. Pooling purchase prices across independent competing hospital groups would exchange competitively sensitive information and requires formal antitrust counsel review before ever being built. |
| **Post-28.02.2027 InEK Vorhaltevolumen Publication** | `inek_pub.py`, `engine_f.py` | InEK GmbH (§ 37 KHG) | Verify schema, terms of use, and compute exact Engine F validation error (`engine_f.validate_against_publication()`) immediately upon release. |

---

## 3. Hard Repository Guardrails (Enforced by `tests/test_governance.py`)

1. **Zero Real Operator Names on Synthetic Data:** CI fails if real hospital group or facility names appear in synthetic demo code or generated synthetic HTML.
2. **Explicit Synthetic Watermark:** Every synthetic demo output marks euro figures and headers clearly as fictional model demonstrations.
3. **Zero Patient Data & Zero DuckDB `.fetchone()`:** CI verifies that no `.fetchone()` calls remain in `src/` and that `edge/` contains strictly on-premise collector code (no report/memo generators).
