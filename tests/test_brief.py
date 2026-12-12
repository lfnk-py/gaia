"""Tests for vektor_alloc.brief: HTML rendered directly from dashboard JSON (zero drift)."""

from __future__ import annotations

import json
import re
from pathlib import Path

from vektor_alloc import brief

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def test_render_executive_html_embeds_exact_json_payload():
    payload = {
        "schema": "vektor-dashboard-v0.3",
        "is_synthetic_demo": True,
        "disclaimer": brief.SYNTHETIC_DEMO_DISCLAIMER,
        "land_approval_note": "Proposals require Land approval.",
        "cluster_name": "Modellverbund Test",
        "land": "DE-BW",
        "lbfw_eur": 4575.05,
        "headline": {"portfolio_upside_eur": 1234567, "procurement_max_gap_p10_eur": 500000},
        "sites": [],
        "frontier": [],
        "scenarios": [],
        "units": [],
    }
    html = brief.render_executive_html(payload)
    m = re.search(r'<script id="vektor-payload" type="application/json">(.*?)</script>', html, re.DOTALL)
    assert m is not None
    embedded = json.loads(m.group(1).replace(r"<\/", "</"))
    assert embedded == payload


def test_committed_executive_html_uses_v03_embedded_payload_schema():
    html_path = PROJECT_ROOT / "docs" / "vektor_bw_executive_brief.html"
    if not html_path.exists():
        return
    html = html_path.read_text(encoding="utf-8")
    m = re.search(r'<script id="vektor-payload" type="application/json">(.*?)</script>', html, re.DOTALL)
    assert m is not None, "Committed HTML brief must embed its payload via brief.render_executive_html()"
    payload = json.loads(m.group(1).replace(r"<\/", "</"))
    assert payload["schema"] == "vektor-dashboard-v0.3"
    assert payload["is_synthetic_demo"] is True


def test_render_executive_html_escapes_script_and_onerror_in_product_names():
    payload = {
        "schema": "vektor-dashboard-v0.3",
        "is_synthetic_demo": True,
        "cluster_name": "Modell <A&B>",
        "land": "DE-BW",
        "lbfw_eur": 4575.05,
        "headline": {"portfolio_upside_eur": 100000, "procurement_max_gap_p10_eur": 50000},
        "procurement_top": [
            {
                "product": '<script>alert(1)</script><img src=x onerror="alert(2)">',
                "site_id": "990801101",
                "city": "Modell <A>",
                "cost_group": "5",
                "avg_price": 100.0,
                "p10_price": 80.0,
                "leakage_eur": 5000.0,
            }
        ],
        "sites": [],
        "frontier": [],
        "scenarios": [],
        "units": [],
    }
    html = brief.render_executive_html(payload)
    # 1. Embedded JSON must escape closing script tags so </script> cannot break out
    assert "</script><img" not in html
    assert r"<\/script>" in html
    # 2. Client script must define esc() and wrap all dynamic string fields inside innerHTML
    script_body = html.split("<script>\nlet DATA =")[1]
    assert "const esc =" in script_body
    for forbidden_unescaped in (
        "${r.product}", "${r.city}", "${r.cost_group}", "${s.name}", "${s.city}",
        "${s.scenario}", "${u.city}", "${u.lg_name}", "${DATA.cluster_name}", "${l}",
    ):
        assert forbidden_unescaped not in script_body, f"Unescaped {forbidden_unescaped} found in brief.py JS"
