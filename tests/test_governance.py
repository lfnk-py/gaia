"""Repository governance & compliance guardrails (brand hygiene, architecture boundaries,
DuckDB 2.0 safety, version parity, CI hardening, and regulatory citations)."""

from __future__ import annotations

import re
from pathlib import Path

import vektor_alloc
from vektor_alloc import bw_market, federal, stmgp_by

PROJECT_ROOT = Path(__file__).resolve().parents[1]

FORBIDDEN_REAL_BRANDS = (
    "helios", "rosmann", "münchen klinik", "muenchen klinik", "bogenhausen",
    "harlaching", "neuperlach", "schwabing", "sana kliniken", "asklepios",
    "rhön-klinikum", "ameos", "charité",
)


def test_no_real_hospital_brands_in_synthetic_code_or_demo_html():
    targets = [
        PROJECT_ROOT / "src" / "vektor_alloc" / "synth.py",
        PROJECT_ROOT / "src" / "vektor_alloc" / "bw_market.py",
        PROJECT_ROOT / "src" / "vektor_alloc" / "stmgp_by.py",
        PROJECT_ROOT / "src" / "vektor_alloc" / "federal.py",
        PROJECT_ROOT / "src" / "vektor_alloc" / "brief.py",
        PROJECT_ROOT / "docs" / "vektor_bw_executive_brief.html",
    ]
    for path in targets:
        if not path.exists():
            continue
        text = path.read_text(encoding="utf-8").lower()
        hits = [b for b in FORBIDDEN_REAL_BRANDS if b in text]
        assert not hits, f"Real hospital/operator brand(s) {hits} found in {path.name}"


def test_synthetic_clusters_use_99_prefix_and_model_labels():
    for profile in list(bw_market.BW_DEMO_CLUSTER) + list(stmgp_by.BY_DEMO_CLUSTER):
        assert profile.site_id.startswith("99")
        assert "modell" in f"{profile.name} {profile.city}".lower()


def test_version_matches_pyproject_toml():
    pyproject = (PROJECT_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    m = re.search(r'^version\s*=\s*"([^"]+)"', pyproject, re.MULTILINE)
    assert m is not None
    assert vektor_alloc.__version__ == m.group(1)


def test_zero_fetchone_calls_in_src():
    for py_file in (PROJECT_ROOT / "src" / "vektor_alloc").rglob("*.py"):
        text = py_file.read_text(encoding="utf-8")
        assert ".fetchone(" not in text, f"Unsafe DuckDB 2.0 .fetchone() call found in {py_file.name}"


def test_architecture_boundaries_edge_and_federal_decoupling():
    collector_txt = (PROJECT_ROOT / "src" / "vektor_alloc" / "edge" / "collector.py").read_text(encoding="utf-8")
    assert "def render_dpo_memo" not in collector_txt, "render_dpo_memo must live outside edge/"

    by_txt = (PROJECT_ROOT / "src" / "vektor_alloc" / "stmgp_by.py").read_text(encoding="utf-8")
    assert "import bw_market" not in by_txt and "from vektor_alloc import bw_market" not in by_txt


def test_verified_vdek_2026_and_statutory_2027_constants():
    assert bw_market.LBFW_BW_2026_VDEK == 4575.05
    assert bw_market.LBFW_BW_2026_TARIF_VDEK == 4588.32
    assert stmgp_by.LBFW_BY_2026_VDEK == 4562.26
    assert stmgp_by.LBFW_BY_2026_TARIF_VDEK == 4575.46
    assert federal.VERAENDERUNGSWERT_2027_STATUTORY == 0.0342


def test_ci_workflow_is_sha_pinned_and_docs_cover_legal_gates():
    ci = (PROJECT_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert "permissions:" in ci and "contents: read" in ci
    assert "ruff check" in ci and "--cov=vektor_alloc" in ci
    # Every `uses:` action must be pinned to a full 40-char commit SHA
    for action_ref in re.findall(r"uses:\s*([^\s#]+)", ci):
        assert re.search(r"@[0-9a-f]{40}$", action_ref), f"Action not pinned to 40-char SHA: {action_ref}"

    lic = (PROJECT_ROOT / "DATA_LICENSES.md").read_text(encoding="utf-8")
    for token in ("§ 9 Abs. 1b KHEntgG", "§ 17b Abs. 2a KHG", "§ 1 GWB", "§ 9 ANB", "Report-Browser"):
        assert token in lic

    rev = (PROJECT_ROOT / "docs" / "PRIVACY_LEGAL_REVIEW_BRIEF.md").read_text(encoding="utf-8")
    for token in ("Art. 9 Abs. 2 DSGVO", "pseudonymous", "§ 393 SGB V", "fixed_non_overlapping", "EU MDR"):
        assert token in rev


def test_bgbl_2026_228_is_attributed_to_gkv_bstabg_only_and_report_browser_is_opt_in():
    scen = (PROJECT_ROOT / "src" / "vektor_alloc" / "scenarios.py").read_text(encoding="utf-8")
    fed = (PROJECT_ROOT / "src" / "vektor_alloc" / "federal.py").read_text(encoding="utf-8")
    assert "BGBl. 2026 I Nr. 228" in scen and "GKV-BStabG" in scen
    assert "30.04.2027" in scen
    assert "find_report_browser_cost_file" not in fed, "federal.py must not auto-load unreviewed Report-Browser data"
    assert federal.DESTATIS_ORIENTIERUNGSWERT_2026_TOTAL == 0.0355
    assert federal.DESTATIS_ORIENTIERUNGSWERT_2026_EX_PFLEGE == 0.0303


def test_edge_dominance_constant_is_set():
    from vektor_alloc.edge import collector

    assert collector.DOMINANCE_MAX_SHARE == 0.80
    assert collector.MIN_K == 5
