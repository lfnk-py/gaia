# Privacy & Legal Review Package — Vektor-Alloc Edge Collector (`v0.2.4`)

**Purpose:** Formal technical briefing for review by a hospital *Datenschutzbeauftragter* (DPO)
and external *Medizinrecht / Datenschutzrecht* legal counsel **prior to running the first live
hospital pilot** on real § 21 KHEntgG data.

**Status:** Code frozen at `v0.2.4` pending written legal sign-off on the four questions in Section 4.

---

## 1. System Boundary & Data Flow

```
  INSIDE HOSPITAL NETWORK (ON-PREMISE)                 OUTSIDE / ANALYTICS LAYER
+----------------------------------------------+     +------------------------------------+
| Raw § 21 Datei Fall (Fall.csv)               |     |                                    |
| + Optional Grouper Export (grouping.csv)     |     |  vektor_alloc Warehouse & Engines  |
|                     |                        |     |  (DuckDB + HiGHS MILP Optimizer)   |
|                     v                        |     |                                    |
|  [vektor-edge] Ephemeral :memory: DuckDB     |     |  Receives ONLY:                    |
|   * Reads 11 allow-listed fields only        |     |   - site_lg_year.parquet (k >= 5)  |
|   * 25 PII columns never read                |---->|   - site_lg_drg_year.parquet       |
|   * Primary + secondary suppression (k >= 5) |     |   - site_quarter.parquet (k >= 5)  |
|   * Stay-bucket parent-LG lock               |     |   - site_stay_bucket.parquet       |
|   * 6 fail-closed PrivacyCheckError gates    |     |   - manifest.json (rounded counts) |
|                     |                        |     |                                    |
|                     v                        |     +------------------------------------+
|  <out_dir>_local/local_audit.json            |
|  (Exact row counts — NEVER leaves hospital)  |
+----------------------------------------------+
```

---

## 2. Exact Source Files to Audit (Small Auditable Footprint)

The entire component that touches patient-level § 21 files consists of **two files** (plus tests):

1. **`src/vektor_alloc/edge/collector.py`** — Complete on-premise collector implementation:
   * `_stage_cases()`: column allow-list enforcement; 25 PII columns (including `Versicherten-ID`, `Patientennummer`, `Geburtsjahr`, `Geburtsmonat`, `Geschlecht`, `PLZ`, `Wohnort`, `IK-der-Krankenkasse`) are never read into DuckDB. `KH-internes-Kennzeichen` is read solely for the in-memory join to `grouping.csv` and discarded before export.
   * `_suppression()`: SQL window logic implementing primary suppression (`n < k`) and secondary suppression (next-smallest cell suppressed whenever primary-suppressed cells sum to `1..k-1`).
   * `_aggregate()`: builds the four aggregate outputs (`site_lg_year`, `site_lg_drg_year`, `site_quarter`, `site_stay_bucket`), rolling small DRGs into `*OTHER*` and propagating parent-LG suppression onto `site_stay_bucket`.
   * `_privacy_checks()`: six fail-closed assertions executed *before* any file is written. Any failure raises `PrivacyCheckError` and writes zero files.
   * `protect_count()`: masks `1..k-1` as `"<k"` and rounds counts `>= k` to multiples of 5 inside `manifest.json` so exact small-cell counts cannot be recovered by differencing metadata fields.
   * `render_dpo_memo()`: auto-generates `dpo_anonymization_memo.md` per run from `manifest.json` alone.
2. **`src/vektor_alloc/edge/s21_fall_2026_2027.json`** — Strict column mapping file based on *Datensatzbeschreibung § 21 KHEntgG (Stand 27.11.2026)*.
3. **`tests/test_collector.py` & `tests/test_sprint2bc.py`** — Automated privacy verification tests (PII leakage, `k >= 5`, anti-differencing secondary suppression, DRG reconciliation, stay-bucket parent lock, manifest rounding, mis-mapped site-column refusal).

---

## 3. Threat Model & Known Open Engineering Questions

| Attack Vector | Current Technical Control | Known Limitation / Open Question |
| :--- | :--- | :--- |
| **Direct PII egress** | 25 PII columns unread; strict output column allow-list; `case_key` value scan against all outputs. | Verify whether `Entlassender-Standort` (9-digit site ID) + `service_group_code` constitutes organizational (non-personal) data under DSGVO. |
| **Small-cell singling out** | Primary suppression at `k = 5` (configurable via `--k`, e.g., `--k 10`). | Confirm whether `k = 5` satisfies DSGVO Recital 26 and relevant *Landeskrankenhausgesetze* (e.g., LKHG BW, BayKrG), or whether `--k 10` should be default. |
| **Differencing / subtraction attacks** | Secondary suppression inside every additive partition; `site_stay_bucket` inherits parent-LG suppression; manifest counts rounded to multiples of 5. | Cross-table inference across `site_quarter` vs. `site_lg_year` totals if a site offers only one small LG in a single quarter — evaluate whether quarter cube should be opt-in. |
| **Attribute / outlier dominance** | None yet for continuous sums (`sum_icu_days`, `sum_ventilation_hours`, `sum_vorhalte_br`). | **Open item:** Assess whether a `(n, k)` or `(p, q)` dominance rule is legally required on continuous sums to prevent inferring an extreme single-patient stay (e.g., >500 ventilation hours). |
| **Staff re-identification** | Physician staffing tables (`Arztpersonal` / `Arztqualifikation_Leistungsgruppen`) are intentionally **not** exported. | Confirmed out of scope for v0.2. |

---

## 4. Four Questions for Written Legal / DPO Sign-Off

Please provide written assessment on:

1. **§ 393 SGB V (BSI C5) & DSGVO AVV Boundary:**  
   When the hospital executes `vektor-edge` strictly inside its own network and transfers **only** the `k >= 5` (or `k >= 10`) aggregate tables in `out_dir/` to Vektor-Alloc, do the exported outputs qualify as **anonymised data** under DSGVO Art. 4 Nr. 1 / Recital 26—such that downstream cloud analytics fall outside **§ 393 SGB V (BSI C5)**, outside **Art. 9 DSGVO** (*Gesundheitsdaten*), and outside an **Auftragsverarbeitungsvertrag (Art. 28 DSGVO)**?
2. **Threshold & Dominance Rule Calibration:**  
   Is `k = 5` with secondary suppression legally sufficient under federal DSGVO and state hospital laws (specifically **Baden-Württemberg** and **Bayern**), or should the pilot default be raised to `k = 10` and/or supplemented by a `(p, q)` dominance check on `sum_icu_days` and `sum_ventilation_hours`?
3. **EU MDR (Regulation 2017/745) Non-Qualification:**  
   Confirm that Vektor-Alloc—which computes financial budgets, department-level capacity allocation, and supply-chain price dispersion with zero patient-level scoring, diagnosis, triage, or clinical recommendation—does **not** constitute a medical device (*Medizinprodukt*) under EU MDR Art. 2(1) / MDCG 2019-11.
4. **Third-Party Data Licensing (InEK & G-BA):**  
   Review `DATA_LICENSES.md` and confirm the compliant operating model for **(a)** InEK Report-Browser / DatenBrowser cost tables (Bring-Your-Own-Export vs. hosted norm table) and **(b)** G-BA *Qualitätsberichte* XML under `§§ 2, 4, 5, 9 ANB`.

---

## 5. Pilot Readiness Gate (Go / No-Go Checklist)

- [ ] Written legal / DPO sign-off received on Questions 1–4 above
- [ ] Any required hardening (e.g., `--k 10` default, `(p, q)` dominance rule, or quarter-cube opt-in) implemented and covered by unit tests in `tests/test_collector.py`
- [ ] Hospital DPO inspects local `out_dir/*.csv` + `dpo_anonymization_memo.md` on a dry run before first external transfer
- [ ] Signed Pilot LOI executed with one multi-site hospital group
