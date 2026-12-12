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
| **Anlage 1 zu § 135e SGB V** (61 active *Leistungsgruppen*, specialist FTE minimums, on-site requirements, LG064 ICU tiers) | `src/vektor_alloc/data/anlage1_135e_sgbv.json` (BGBl. 2026 I Nr. 228) | `gesetze-im-internet.de` (official federal statute text) | **Official work (`§ 5 UrhG`)** — copyright-exempt statutory text. |
| **§ 21 KHEntgG Datensatzbeschreibung** (2026/2027) | `src/vektor_alloc/edge/s21_fall_2026_2027.json` | InEK GmbH (`v21-KHEntgG_A-2026_2027_Endfassung_20261127.pdf`, 27.11.2026) | Schema field names only; client supplies own § 21 files strictly on-premise. |
| **Vorhaltevolumen Concept** (§ 37 Abs. 1 Satz 5 KHG) | `src/vektor_alloc/engine_f.py` | InEK GmbH (*Konzept gemäß § 37 Absatz 1 Satz 5 KHG*, Stand 28.09.2026) | Public statutory calculation methodology implemented from scratch. |
| **Baden-Württemberg LBFW 2026** | `4,575.05 €` (*ohne Ausgleiche*, ab 01.06.2026); `4,588.32 €` (*inkl. Tariferhöhungsrate*, ab 01.09.2026; *Zahlbetrag* `4,658.78 €`) | vdek *Landesbasisfallwerte 2026* (`LBFW_2026_Final_2026.05.28.pdf` & `LBFW_2026_inkl_Tarifrate_Stand_30092026.pdf`, `vdek.com`, verified 12.12.2026) | Public tariff rates; always verify current year/addenda before client billing analysis. |
| **Bayern LBFW 2026** | `4,562.26 €` (*ohne Ausgleiche*); `4,575.46 €` (*inkl. Tariferhöhungsrate*; *Zahlbetrag* `4,615.06 €`) | vdek *Landesbasisfallwerte 2026* (`LBFW_2026_Final_2026.05.28.pdf` & `LBFW_2026_inkl_Tarifrate_Stand_30092026.pdf`, `vdek.com`, verified 12.12.2026) | Public tariff rates; always verify current year/addenda before client billing analysis. |
| **2027 LBFW Projection Rate** (illustrative) | `+3.42 %` (*Veränderungswert DRG 2026/2027*) | BMG *Grundlohnrate* 2027 (`3.42 %`, Bekanntmachung 04.09.2026) & Destatis *Orientierungswert* 2026 (`3.55 %` total / `3.03 %` ex-*Pflege*, 30.09.2026); AOK Gesundheitspartner (`aok.de`, verified 12.12.2026) | Labeled explicitly as **illustrative projection** until 2027 state LBFW agreements are published. |

---

## 2. Third-Party Datasets Requiring Legal / Terms-of-Use Review Before Commercial SaaS Redistribution

| Dataset | Code Module | Owner & Terms URL | Commercial Risk & Required Mitigation |
| :--- | :--- | :--- | :--- |
| **aG-DRG Fallpauschalenkatalog 2027 & Zerlegter Katalog 2027** | `catalog.py` | InEK GmbH (`g-drg.de`, `© InEK GmbH`) | Workbooks are **not** bundled in this repo. In pilot/production deployments, verify InEK download terms or have the client download/supply their own local copy into `--inek-dir`. |
| **InEK DatenBrowser & aG-DRG-Report-Browser 2026** (`RepBrDrg_*_Kosten.csv`) | `datenbrowser.py`, `cost_matrix.py` | InEK GmbH (`datenbrowser.inek.org`, `g-drg.de`, `© InEK GmbH`) | **Action required before commercial launch:** Have legal counsel review InEK's *Nutzungsbedingungen* to confirm whether derived DRG norm-cost tables may be hosted in a multi-tenant SaaS or must remain **Bring-Your-Own-Export** (client downloads from `datenbrowser.inek.org` and passes `--cost-matrix` locally). |
| **G-BA Qualitätsberichte der Krankenhäuser (XML)** | `gba_qb.py` | Gemeinsamer Bundesausschuss (`qb-datenportal.g-ba.de/anb`) | Free of charge (`§ 3 ANB`), but bound by strict contractual rules with **contractual penalties (`§ 9 ANB`)**: **(1)** Execute the official *Auftragsformular* declaring redistribution (`§ 2 ANB`); **(2)** Include mandatory attribution (`§ 136b Abs. 1 S. 1 Nr. 3 SGB V / Qb-R`) and partial-excerpt disclaimer pointing to `www.g-ba.de/qualitaetsberichte` (`§ 4 & § 5 ANB`); **(3)** Flow down `§ 5 ANB` terms to recipients if redistributing. |
| **Post-Feb 28, 2027 InEK Vorhaltevolumen Publication** | `inek_pub.py` | InEK GmbH (statutory publication under § 37 KHG) | Schema and terms to be verified upon actual publication on/after 28.02.2027. Do not assume uniform column layout across Länder until the live file is inspected. |
| **State LG Assignment Tables** (e.g., StMGP Bayern) | `stmgp_by.py` | State Ministries of Health (e.g., StMGP Bayern) | Public administrative notices; verify completeness (appeals, provisional vs. final *Feststellungsbescheide*) before using in board-level decisions. |

---

## 3. Hard Repository Guardrails (Enforced by `tests/test_v024_hygiene.py`)

1. **Zero Real Operator Names on Synthetic Data:** Automated CI tests fail if real hospital group or facility names appear in synthetic demo fixtures, generated synthetic briefs, or the demo HTML template.
2. **Explicit Synthetic Watermark:** Every synthetic demo output (Markdown brief, technical report, JSON payload, HTML brief) displays an unmistakable disclaimer stating that case volumes, financials, and closure plans are synthetic model illustrations.
3. **Zero Patient Data in Repo:** No real § 21 files, real procurement invoices, or un-anonymised data may ever be committed.
