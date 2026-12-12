"""Engine P: price dispersion of identical products across the sites of one group.

For each product bought by at least `min_sites` sites, the benchmark is the 10th percentile of the
sites' average net-net prices per base unit (after unit-of-measure conversion and contract rebates).
By default the percentile takes the nearest lower observed value, so the benchmark is a price a site
of the group actually pays. Recoverable spend for site i and product s:

    leakage_i,s = max(0, p_i,s - p10_s) * Q_i,s

Only ordinary purchase lines enter the prices: lines with a quantity, price or pack size of zero or
below (free samples, consignment, credit notes, bonuses, broken master data) are counted and left out.
Products whose max/min site price ratio exceeds `suspect_ratio` are flagged as likely unit-of-measure
or booking errors and kept out of the total until a person has checked them.

Product codes come from the ERP or a normaliser. This module adds a deterministic first pass: GTINs
(also inside GS1 UDI strings) and PZNs found in the invoice text, but only next to a label such as
GTIN, EAN, UDI, (01) or PZN, so that order or batch numbers that pass a check digit by chance are not
taken for products. An LLM-based normaliser is still to be built.

Antitrust boundary (§ 1 GWB / Art. 101 TFEU):
  Engine P is strictly restricted to intra-group benchmarking within ONE hospital operator group.
  Pooling net purchase prices across independent competing hospital groups exchanges competitively
  sensitive information and is refused if multiple distinct `group_id` values are supplied.
"""

from __future__ import annotations

import re

import numpy as np
import pandas as pd

_GTIN_RE = re.compile(r"(?:\bGTIN|\bEAN|\bUDI(?:-DI)?|\bGS1|\(01\))[\s:#=-]*(\d{8}|\d{12,14})(?!\d)",
                      re.IGNORECASE)
_PZN_RE = re.compile(r"PZN[\s:-]*(\d{8})(?!\d)", re.IGNORECASE)
# Typical contract/volume/clinical-equivalence capture range on the theoretical P10 upper bound.
DEFAULT_CAPTURE_RANGE = (0.40, 0.60)
EXCLUSION_RULES = {
    "no_product_code": lambda df: df["std_product_code"].isna(),
    "quantity_not_positive": lambda df: ~(pd.to_numeric(df["quantity"], errors="coerce") > 0),
    "price_not_positive": lambda df: ~(pd.to_numeric(df["net_unit_price_eur"], errors="coerce") > 0),
    "pack_size_not_positive": lambda df: pd.to_numeric(df["units_per_uom"], errors="coerce").le(0),
    "rebate_out_of_range": lambda df: ~pd.to_numeric(df["contract_rebate_pct"], errors="coerce").fillna(0.0).between(0, 100, inclusive="left"),
}


def gtin_check_digit(body: str) -> int:
    """GS1 mod-10 check digit for a GTIN without its last digit."""
    total = sum(int(d) * (3 if i % 2 == 0 else 1) for i, d in enumerate(reversed(body)))
    return (10 - total % 10) % 10


def gtin_valid(code: str) -> bool:
    return code.isdigit() and len(code) in (8, 12, 13, 14) and gtin_check_digit(code[:-1]) == int(code[-1])


def pzn_valid(code: str) -> bool:
    """PZN-8: digits 1-7 weighted 1..7, sum mod 11 equals digit 8 (a remainder of 10 is never issued)."""
    if not (code.isdigit() and len(code) == 8):
        return False
    remainder = sum(int(d) * w for d, w in zip(code[:7], range(1, 8))) % 11
    return remainder != 10 and remainder == int(code[7])


def extract_product_code(text: str) -> str | None:
    """Return 'GTIN:<code>' or 'PZN:<code>' for the first valid identifier in an invoice text."""
    for match in _PZN_RE.finditer(text or ""):
        if pzn_valid(match.group(1)):
            return f"PZN:{match.group(1)}"
    for match in _GTIN_RE.finditer(text or ""):
        code = match.group(1)
        if gtin_valid(code):
            padded = code.zfill(14)  # canonical form: 13 digits unless a packaging indicator is set
            return f"GTIN:{padded[1:] if padded.startswith('0') else padded}"
    return None


def fill_product_codes(lines: pd.DataFrame) -> pd.DataFrame:
    """Fill missing std_product_code from GTIN/PZN found in raw_sku_desc."""
    df = lines.copy()
    missing = df["std_product_code"].isna()
    df.loc[missing, "std_product_code"] = df.loc[missing, "raw_sku_desc"].map(extract_product_code)
    return df


def normalise_lines(lines: pd.DataFrame) -> pd.DataFrame:
    df = lines.copy()
    units = df["units_per_uom"].fillna(1.0).astype(float)
    rebate = df["contract_rebate_pct"].astype(float).fillna(0.0) / 100.0
    df["base_qty"] = df["quantity"].astype(float) * units
    df["price_per_base_unit"] = df["net_unit_price_eur"].astype(float) * (1.0 - rebate) / units
    df["spend_eur"] = df["price_per_base_unit"] * df["base_qty"]
    return df


def excluded_lines(lines: pd.DataFrame) -> tuple[pd.DataFrame, dict]:
    """Split off lines that must not enter a price comparison; count them by first reason that applies."""
    remaining = lines
    counts = {}
    for reason, rule in EXCLUSION_RULES.items():
        hit = rule(remaining).fillna(False).astype(bool)
        counts[reason] = int(hit.sum())
        remaining = remaining[~hit]
    counts["pack_size_missing_assumed_1"] = int(pd.to_numeric(remaining["units_per_uom"], errors="coerce").isna().sum())
    return remaining, counts


def price_dispersion(
    lines: pd.DataFrame,
    min_sites: int = 2,
    quantile: float = 0.10,
    suspect_ratio: float = 5.0,
    annualise_months: int | None = None,
    interpolation: str = "lower",
) -> tuple[pd.DataFrame, pd.DataFrame, dict]:
    """Return (site-level table, product-level table, excluded line counts); tables sorted by recoverable spend.

    annualise_months: number of months the invoices cover; scales quantities to 12 months.
    interpolation: how the percentile is taken across site prices. "lower" (default) returns a price
    a site actually pays; "linear" interpolates between two sites' prices.
    """
    if "group_id" in lines.columns:
        groups = [g for g in lines["group_id"].dropna().astype(str).str.strip().unique() if g]
        if len(groups) > 1:
            raise ValueError(
                f"Engine P is restricted to single-group internal benchmarking (§ 1 GWB / Art. 101 TFEU); "
                f"received {len(groups)} distinct group_id values: {sorted(groups)[:5]}"
            )
    valid, excluded = excluded_lines(fill_product_codes(lines))
    df = normalise_lines(valid)
    scale = 12.0 / annualise_months if annualise_months else 1.0

    site = (
        df.groupby(["std_product_code", "site_id"])
        .agg(
            inek_cost_group=("inek_cost_group", "first"),
            base_qty=("base_qty", "sum"),
            spend_eur=("spend_eur", "sum"),
            vendors=("vendor_id_hash", lambda s: ",".join(sorted(set(s)))),
            lines=("tx_id", "count"),
        )
        .reset_index()
    )
    site["avg_price"] = site["spend_eur"] / site["base_qty"]

    product = (
        site.groupby("std_product_code")
        .agg(
            inek_cost_group=("inek_cost_group", "first"),
            n_sites=("site_id", "nunique"),
            p_min=("avg_price", "min"),
            p_max=("avg_price", "max"),
            spend_eur=("spend_eur", "sum"),
        )
        .reset_index()
    )
    bench = site.groupby("std_product_code")["avg_price"].quantile(quantile, interpolation=interpolation).rename("p_bench")
    product = product.merge(bench, on="std_product_code")
    product["dispersion_ratio"] = product["p_max"] / product["p_min"]
    product["uom_suspect"] = product["dispersion_ratio"] > suspect_ratio
    product["eligible"] = (product["n_sites"] >= min_sites) & ~product["uom_suspect"]

    site = site.merge(
        product[["std_product_code", "p_bench", "n_sites", "uom_suspect", "eligible"]], on="std_product_code"
    )
    gap = np.maximum(0.0, site["avg_price"] - site["p_bench"])
    site["leakage_eur"] = np.where(site["eligible"], gap * site["base_qty"] * scale, 0.0)
    site["gap_pct"] = np.where(site["eligible"], gap / site["avg_price"], 0.0)

    product = product.merge(
        site.groupby("std_product_code")["leakage_eur"].sum().rename("leakage_eur"), on="std_product_code"
    )
    site = site.sort_values("leakage_eur", ascending=False, ignore_index=True)
    product = product.sort_values("leakage_eur", ascending=False, ignore_index=True)
    return site, product, excluded


def summary(site: pd.DataFrame, product: pd.DataFrame, excluded: dict | None = None) -> dict:
    eligible = product[product["eligible"]]
    return {
        "lines_excluded": dict(excluded or {}),
        "products": int(len(product)),
        "products_benchmarked": int(len(eligible)),
        "products_single_site": int((product["n_sites"] < 2).sum()),
        "products_flagged_uom": int(product["uom_suspect"].sum()),
        "spend_benchmarked_eur": float(eligible["spend_eur"].sum()),
        "recoverable_eur": float(site["leakage_eur"].sum()),
        "recoverable_pct_of_benchmarked": float(site["leakage_eur"].sum() / eligible["spend_eur"].sum())
        if len(eligible) else 0.0,
    }
