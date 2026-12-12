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
