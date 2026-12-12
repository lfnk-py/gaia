"""v0.2.4 governance & compliance guardrails: no real hospital names on synthetic data,
verified regulatory citations, G-BA ANB notices, CI workflow, and legal-review docs."""

from __future__ import annotations

from pathlib import Path

from vektor_alloc import bw_market, gba_qb, stmgp_by

PROJECT_ROOT = Path(__file__).resolve().parents[1]

# Real hospital operators / facility names that must NEVER appear in synthetic demo code or HTML.
FORBIDDEN_REAL_BRANDS = (
    "helios",
    "rosmann",
    "münchen klinik",
    "muenchen klinik",
    "bogenhausen",
    "harlaching",
    "neuperlach",
    "schwabing",
    "sana kliniken",
    "asklepios",
    "rhön-klinikum",
    "ameos",
    "charité",
)


def test_no_real_hospital_brands_in_synthetic_code_or_demo_html():
    targets = [
        PROJECT_ROOT / "src" / "vektor_alloc" / "synth.py",
        PROJECT_ROOT / "src" / "vektor_alloc" / "bw_market.py",
        PROJECT_ROOT / "src" / "vektor_alloc" / "stmgp_by.py",
        PROJECT_ROOT / "docs" / "vektor_bw_executive_brief.html",
    ]
    for path in targets:
        if not path.exists():
            continue
        text = path.read_text(encoding="utf-8").lower()
        hits = [b for b in FORBIDDEN_REAL_BRANDS if b in text]
        assert not hits, f"Real hospital/operator brand(s) {hits} found in synthetic artefact {path.name}"


def test_synthetic_demo_clusters_use_99_prefix_and_fictional_names():
    for profile in list(bw_market.BW_DEMO_CLUSTER) + list(stmgp_by.BY_DEMO_CLUSTER):
        assert profile.site_id.startswith("99"), f"Synthetic site {profile.site_id} must use 99-prefix"
        low = f"{profile.name} {profile.city}".lower()
        assert "modell" in low, f"Synthetic site {profile.name!r} should be visibly marked as a model site"


def test_no_unverified_sprinter_state_count_claims_in_src():
    for py_file in (PROJECT_ROOT / "src" / "vektor_alloc").rglob("*.py"):
        text = py_file.read_text(encoding="utf-8").lower()
        assert "13 of 16" not in text, f"Unverified state-count claim in {py_file.name}"


def test_verified_vdek_2026_lbfw_constants():
    assert bw_market.LBFW_BW_2026_VDEK == 4575.05
    assert bw_market.LBFW_BW_2026_TARIF_VDEK == 4588.32
    assert stmgp_by.LBFW_BY_2026_VDEK == 4562.26
    assert stmgp_by.LBFW_BY_2026_TARIF_VDEK == 4575.46


def test_gba_checklist_cites_anb_sections_2_3_4_5_9():
    steps = " ".join(gba_qb.gba_notice_checklist(report_year=2024, redistributes_excerpts=True))
    assert "§ 2" in steps and "§ 3" in steps
    assert "§ 4" in steps and "§ 5" in steps
    assert "§ 9" in steps
    assert "www.g-ba.de/qualitaetsberichte" in steps


def test_ci_workflow_and_governance_docs_exist_and_cover_key_gates():
    ci = PROJECT_ROOT / ".github" / "workflows" / "ci.yml"
    licenses = PROJECT_ROOT / "DATA_LICENSES.md"
    review = PROJECT_ROOT / "docs" / "PRIVACY_LEGAL_REVIEW_BRIEF.md"

    assert ci.exists(), "Missing .github/workflows/ci.yml"
    assert "pytest" in ci.read_text(encoding="utf-8")

    assert licenses.exists(), "Missing DATA_LICENSES.md"
    lic_txt = licenses.read_text(encoding="utf-8")
    assert "vdek" in lic_txt and "Report-Browser" in lic_txt and "§ 9 ANB" in lic_txt

    assert review.exists(), "Missing docs/PRIVACY_LEGAL_REVIEW_BRIEF.md"
    rev_txt = review.read_text(encoding="utf-8")
    assert "§ 393 SGB V" in rev_txt and "EU MDR" in rev_txt and "dominance" in rev_txt.lower()
