# Privacy & Legal Review Package — Vektor-Alloc Edge Collector (`v0.3.0`)

**Purpose:** Formal technical briefing for review by a hospital *Datenschutzbeauftragter* (DPO)
and external *Medizinrecht / Datenschutzrecht* legal counsel **prior to running the first live
hospital pilot** on real § 21 KHEntgG data.

**Hard Blocker:** No real hospital § 21 file may be processed or exported until written legal
sign-off is obtained on the questions in Section 4.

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
|   * Hard floor: k >= 5 (refuses k < 5)       |     |   - site_quarter.parquet (k >= 5)  |
|   * Spill temp_dir inside local_dir (wiped)  |     |   - site_stay_bucket.parquet       |
|   * local_dir != / not nested in out_dir     |     |   - manifest.json (rounded counts) |
|   * Fixed non-overlapping period check       |     |                                    |
|   * 6 fail-closed PrivacyCheckError gates    |     +------------------------------------+
|                     |                        |
|                     v                        |     (dpo_memo.py runs OUTSIDE edge/
|  <out_dir>_local/local_audit.json            |      strictly on manifest.json alone)
|  + release_history.json (NEVER leaves site)  |
+----------------------------------------------+
```

---

## 2. Exact On-Premise Auditable Footprint (`src/vektor_alloc/edge/`)

The on-premise edge package has been stripped strictly to what executes inside the hospital
network (`render_dpo_memo()` was moved out to `src/vektor_alloc/dpo_memo.py`):

1. **`src/vektor_alloc/edge/collector.py`** — Complete on-premise collector:
   * **Hard `k >= 5` Floor (`MIN_K = 5`):** Both Python API and CLI refuse any `--k` below `5`.
   * **Directory Isolation Guard (`Path.is_relative_to`):** Refuses `local_dir == out_dir`, `local_dir` inside `out_dir`, and `out_dir` inside `local_dir`, preventing `local_audit.json` from ever shipping with `out_dir/`.
   * **Protected DuckDB Spill Directory:** Configures DuckDB `temp_directory` inside `<local_dir>/.duckdb_tmp` (owner-restricted) and unconditionally removes it in `finally:` so out-of-memory spills never drop case-level rows into the working directory.
   * **Non-Overlapping Export-Period Rule:** Tracks exported `(site_id, discharge_month_first, discharge_month_last)` windows in `<local_dir>/release_history.json`. Exporting an overlapping period (e.g., YTD Jan–May followed by YTD Jan–June, which would permit subtraction attacks) raises `PrivacyCheckError` unless the exact same period is re-exported cleanly or non-overlapping full quarters/years are exported.
   * **Column Allow-List & Unread PII:** 25 PII columns (`Versicherten-ID`, `Patientennummer`, `Geburtsjahr`, `Geburtsmonat`, `Geschlecht`, `PLZ`, `Wohnort`, `IK-der-Krankenkasse`, etc.) are never read. `KH-internes-Kennzeichen` is used solely for the in-memory join to `grouping.csv` and verified absent from all outputs.
   * **Six Fail-Closed Assertions (`PrivacyCheckError`):** Allow-listed columns, 9-digit `Standortnummer` sanity guard (`<= 200` sites), primary `k >= 5`, anti-differencing secondary suppression across every additive partition, `stay_bucket` parent-LG suppression lock, DRG-to-LG reconciliation, and zero leaked case keys.
   * **Manifest Count Protection (`protect_count`):** Masks `1..k-1` as `"<k"` and rounds `>= k` counts to multiples of 5 inside `manifest.json`.
2. **`src/vektor_alloc/edge/s21_fall_2026_2027.json`** — Strict column mapping for *Datensatzbeschreibung § 21 KHEntgG (Stand 27.11.2026)*.
3. **`tests/test_collector.py` & `tests/test_edge_hardening.py`** — Automated tests covering every control above.

---

## 3. Threat Model & Residual Risks (Disclosed Explicitly)

| Risk / Vector | Technical Control in `v0.3.0` | Residual Risk / Open Legal Question |
| :--- | :--- | :--- |
| **Legal basis for on-premise anonymisation itself** | Runs exclusively on hospital hardware by hospital IT; no external access. | **Must be confirmed by counsel:** Anonymising raw § 21 health data is itself a processing step requiring a legal basis under **Art. 9 Abs. 2 DSGVO** and the applicable **Landeskrankenhausgesetz** (e.g., LKHG BW, BayKrG). |
| **Pseudonymous fallback (if export is deemed non-anonymous)** | Designed for full anonymisation (Recital 26 DSGVO). | **Must be assessed by counsel:** If a supervisory authority classifies the exported cubes as *pseudonymous* rather than anonymous, **Art. 9 DSGVO** and an **AVV (Art. 28 DSGVO)** reach the backend, and cloud hosting triggers **§ 393 SGB V** (mandatory **BSI C5** attestation). |
| **Differencing across overlapping runs** | Export-period policy (`fixed_non_overlapping`) + `local_dir/release_history.json` overlap rejection. | Policy requires hospital IT to export only **fixed, non-overlapping periods** (full quarters or full calendar years) and preserve `local_dir/release_history.json` across runs. |
| **Attribute homogeneity (`l`-diversity)** | Primary + secondary `k >= 5` suppression on cell counts; `stay_bucket` inherits parent-LG suppression. | **Known residual risk:** `k`-anonymity protects cell *counts*, not attribute homogeneity. If every patient in a published cell shares an attribute (e.g., 100 % `0_nights` stays in a small LG), knowing a patient was treated there reveals that attribute. Option `--no-stay-buckets` disables the stay-bucket export if a DPO requests it. |
| **Continuous-sum outlier dominance** | Not yet implemented for `sum_icu_days`, `sum_ventilation_hours`, `sum_vorhalte_br`. | Confirm with DPO/counsel whether a `(p, q)` or `(n, k)` dominance check or `--k 10` pilot default is required. |
| **Physician re-identification** | `Arztpersonal` / `Arztqualifikation_Leistungsgruppen` are intentionally **not** exported. | Out of scope for v0.3. |
| **Antitrust on procurement benchmarks (Engine P)** | `engine_p.price_dispersion()` enforces strictly single-group inputs (refuses >1 `group_id`). | Pooling purchase prices across independent hospital groups would exchange competitively sensitive data (**§ 1 GWB / Art. 101 TFEU**); requires formal antitrust clearance before any cross-client benchmark is ever built. |

---

## 4. Five Questions for Written Legal & DPO Sign-Off (Pre-Pilot Gate)

1. **Legal Basis for the On-Premise Anonymisation Step:** Under **Art. 9 Abs. 2 DSGVO** and the relevant state hospital act (*Landeskrankenhausgesetz* BW / Bayern), what is the required legal basis and internal authorization for the hospital to run `vektor-edge` locally on its own § 21 extract?
2. **Anonymity vs. Pseudonymity & § 393 SGB V (BSI C5) Fallback:** Under DSGVO Art. 4 Nr. 1 / Recital 26, do the exported `out_dir/` tables (`k >= 5`, secondary suppression, fixed non-overlapping periods, rounded manifest) qualify as **anonymous data**? If not (pseudonymous classification), confirm the exact compliance scope (Art. 9 DSGVO, Art. 28 AVV, and **§ 393 SGB V / BSI C5** for cloud hosting vs. on-premise-only deployment).
3. **Threshold, Dominance & Homogeneity Controls:** Is `k = 5` sufficient, or should pilots default to `--k 10`, disable `site_stay_bucket` (`--no-stay-buckets`), and/or add a `(p, q)` dominance rule on `sum_icu_days` and `sum_ventilation_hours`?
4. **EU MDR Non-Qualification:** Confirm that financial, capacity, and procurement modeling with zero patient-level scoring or clinical decision support falls outside EU MDR (Regulation 2017/745).
5. **Third-Party Data Licensing (InEK & G-BA):** Confirm commercial usage boundaries for InEK Report-Browser / DatenBrowser cost matrices (`cost_matrix.py`) and G-BA *Qualitätsberichte* XML (`§§ 2, 3, 4, 5, 9 ANB`) as listed in `DATA_LICENSES.md`.
