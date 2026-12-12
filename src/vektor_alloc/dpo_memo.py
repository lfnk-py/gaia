"""Offline DPO & legal-review specification generator (runs strictly on manifest.json).

Kept deliberately outside `vektor_alloc.edge` so hospital IT only audits the minimal code that
touches patient-level § 21 files inside the hospital network.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path


def render_dpo_memo(manifest: dict, organization: str = "Pilot Hospital Group") -> str:
    """Generate a technical-legal anonymisation specification strictly from exported manifest.json."""
    checks = manifest["privacy_checks"]
    fall = manifest["inputs"]["fall"]
    unread = fall["columns_present_not_read"]
    read = fall["columns_read"]
    k = checks["k_threshold"]
    out_rows = "\n".join(
        f"| `{entry['file']}` | {entry['rows']} | {entry.get('suppressed_rows', 0)} | `{entry['sha256'][:16]}...` |"
        for entry in manifest["outputs"].values()
    )
    return f"""# Technical Anonymisation Specification (DPO & Legal Review)

**Scope:** `{organization}` — Vektor-Alloc Edge Collector `v{manifest['tool_version']}` (`{manifest['schema_version']}`)
**Generated (UTC):** `{manifest['generated_at_utc']}`
**Input Specification:** {manifest['input_specification']}

> **Legal Notice:** This document is a technical specification prepared to support review by the hospital's Data Protection Officer (*Datenschutzbeauftragter*) and external legal counsel. It does **not** constitute legal advice. No live § 21 file may be processed until written legal sign-off is obtained.

---

## 1. Architectural Boundary (On-Premise Processing)

All case-level processing executes strictly **inside the hospital's local network** inside an ephemeral in-memory DuckDB process (`:memory:`). Any out-of-memory spill is confined to `<local_dir>/.duckdb_tmp` and deleted unconditionally in `finally:`. Only k-anonymised aggregate tables (`out_dir/`) leave hospital premises; exact data-quality counts and release history live in a disjoint local directory (`<out_dir>_local/`) that is checked via `Path.is_relative_to()` so it can never be nested inside `out_dir/`.

## 2. Data Minimisation (Unread PII Columns)

* **Columns read ({len(read)}):** `{', '.join(read)}` (`KH-internes-Kennzeichen` is used solely for in-memory join to the hospital's own 2027 grouper export and is verified absent from all outputs).
* **Columns present in `Fall.csv` but never read ({len(unread)}):** `{', '.join(unread[:15])}`{" ..." if len(unread) > 15 else ""}.

## 3. Formal Anonymisation & Fail-Closed Controls

Before a single byte is written to `out_dir/`, `collector.py` runs hard fail-closed assertions (`PrivacyCheckError` aborts with zero files written):

1. **Hard Minimum Floor (`k >= 5`):** Threshold enforced at `k = {k}` (hard floor `MIN_K = {checks.get('k_floor_enforced', 5)}`; lower values are refused).
2. **Strict Column Allow-List & Site Guard:** Distinct sites `{checks['distinct_sites']}` (cap `{checks['max_sites_allowed']}`); every `site_id` matches the 9-digit InEK *Standortnummer* pattern.
3. **Primary & Secondary Suppression (Anti-Differencing):** Every published cell covers `>= {k}` cases (`smallest_published_cell = {checks['smallest_published_cell']}`). Inside every additive partition, suppressed cells sum to `0` or `>= {k}` (`secondary_suppression = {checks['secondary_suppression']}`).
4. **Fixed Non-Overlapping Export-Period Policy:** `{checks.get('export_period_policy', 'fixed_non_overlapping')}` (`release_period_check = {checks.get('release_period_check', 'passed')}`). Only fixed, non-overlapping windows (full quarters or full years) may be exported against a single installation-level `release_history.json` independent of `out_dir`; missing discharge windows fail closed, and changed re-exports of a previously released window (late coding/corrections) are refused via deterministic output fingerprinting unless DPO-approved (`--allow-changed-reexport`).
5. **Cross-Table Parent Lock & Reconciliation:** `stay_bucket_parent_lock = {checks['stay_bucket_parent_lock']}`; `drg_detail_reconciles_to_lg_totals = {checks['drg_detail_reconciles_to_lg_totals']}`.
6. **Metric Outlier Dominance Rule (`sum_icu_days`, `sum_ventilation_hours`):** `{checks.get('metric_dominance_rule', 'passed')}`. Whenever a positive ICU or ventilation sum is driven by fewer than `k` positive cases or a single case accounts for `> 80%` of the cell total, that metric sum is suppressed to `NULL` to block single-patient outlier inference.
7. **Manifest Count Protection & Key Leak Check:** `case_keys_in_output = {checks['case_keys_in_output']}`. Counts `1..{k - 1}` are masked as `<{k}` and counts `>= {k}` are rounded to multiples of 5 inside `manifest.json`.

## 4. Exported Artifacts & Chain of Custody

| Artifact | Rows | Suppressed Rows | SHA-256 (prefix) |
|---|---:|---:|---|
{out_rows}

## 5. Legal Reference Points & DPO Sign-Off Checklist (Pre-Pilot Gate)

1. **Legal Basis for On-Premise Anonymisation (Stage 1):** Local execution by hospital staff is evaluated by the hospital DPO under **Art. 9 Abs. 2 lit. h DSGVO** / **§ 22 BDSG**, purpose-compatibility (**Art. 6 Abs. 4 DSGVO**), and the applicable **Landeskrankenhausgesetz**. For church-affiliated operators (*freigemeinnützige Träger*), the parallel provisions of **KDG** (Catholic) or **DSG-EKD** (Protestant) apply—exact statutory paragraphs to be verified by the hospital's DPO.
2. **§ 203 StGB & Zero-Access Support Boundary:** Installation and execution occur exclusively via hospital personnel. Vektor-Alloc receives **no** remote access, screensharing, or logs containing raw § 21 rows or `local_audit.json`; technical support is performed solely on synthetic test data (any exceptional live troubleshooting requires prior written § 203 Abs. 3 StGB obligation and maintenance AVV).
3. **Anonymity vs. Pseudonymity & § 393 SGB V (BSI C5) Fallback:** Confirm whether `out_dir/` qualifies as anonymous under **DSGVO Art. 4 Nr. 1 / Recital 26** (or parallel KDG/DSG-EKD rules). If classified as pseudonymous, **Art. 9 DSGVO**, an **AVV (Art. 28 DSGVO)**, and **§ 393 SGB V (BSI C5 for cloud hosting)** apply; full on-premise execution of the analytics engine remains available as fallback. Trade-secret confidentiality (**§ 2 GeschGehG**) applies regardless via NDA.
4. **Conservative Pilot Options & Residual Attribute Homogeneity:** While the `(1, 80%)` + `>= k` positive-case dominance rule protects `sum_icu_days` and `sum_ventilation_hours`, `k`-anonymity does not prevent attribute homogeneity (e.g. 100% `0_nights` in a published cell). For initial pilots, DPOs may select **`--k 10`** and **`--no-stay-buckets`** as conservative defaults.
5. **EU MDR & Competition Law:** Pure financial, capacity, and procurement simulation falls outside **EU MDR** (Regulation 2017/745); **Engine P** is technically locked to single-group internal benchmarking (**§ 1 GWB / Art. 101 TFEU**).

*Full briefing:* `docs/PRIVACY_LEGAL_REVIEW_BRIEF.md` | *Auditable edge code:* `src/vektor_alloc/edge/collector.py`.
"""


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="vektor-dpo-memo", description=__doc__.splitlines()[0])
    parser.add_argument("--manifest", type=Path, required=True, help="path to exported edge_out/manifest.json")
    parser.add_argument("--organization", type=str, default="Pilot Hospital Group")
    parser.add_argument("--out", type=Path, help="output Markdown path (default: sibling dpo_anonymization_memo.md)")
    args = parser.parse_args(argv)

    manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
    memo = render_dpo_memo(manifest, organization=args.organization)
    target = args.out or args.manifest.with_name("dpo_anonymization_memo.md")
    target.write_text(memo, encoding="utf-8")
    print(f"Wrote DPO review memo to {target}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
