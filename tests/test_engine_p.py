import pandas as pd
import pytest

from vektor_alloc.engine_p import (
    extract_product_code, gtin_check_digit, gtin_valid, price_dispersion, pzn_valid, summary,
)


def lines(rows):
    frame = pd.DataFrame(rows, columns=[
        "site_id", "std_product_code", "units_per_uom", "quantity", "net_unit_price_eur", "contract_rebate_pct"])
    return frame.assign(
        tx_id=[f"T{i}" for i in range(len(frame))], vendor_id_hash="v1", raw_sku_desc="x",
        inek_cost_group="6a", unit_of_measure="ST", invoice_date=pd.Timestamp("2025-06-01"),
    )


THREE_SITES = [("A", "P1", 1, 100, 10.0, None), ("B", "P1", 1, 200, 12.0, None), ("C", "P1", 1, 50, 15.0, None)]


def test_benchmark_is_a_price_the_group_actually_pays():
    site, product, _ = price_dispersion(lines(THREE_SITES))
    assert product.loc[0, "p_bench"] == pytest.approx(10.0)  # nearest lower site price at the 10th percentile
    leakage = site.set_index("site_id")["leakage_eur"]
    assert leakage["A"] == 0
    assert leakage["B"] == pytest.approx((12.0 - 10.0) * 200)
    assert leakage["C"] == pytest.approx((15.0 - 10.0) * 50)


def test_linear_interpolation_on_request():
    site, product, _ = price_dispersion(lines(THREE_SITES), interpolation="linear")
    bench = 10.0 + 0.2 * (12.0 - 10.0)
    assert product.loc[0, "p_bench"] == pytest.approx(bench)
    assert site.set_index("site_id").loc["B", "leakage_eur"] == pytest.approx((12.0 - bench) * 200)


def test_box_prices_and_rebates_are_normalised():
    df = lines([("A", "P1", 10, 5, 100.0, None), ("B", "P1", 1, 50, 10.0, None), ("C", "P1", 1, 50, 12.5, 20.0)])
    site, _, _ = price_dispersion(df)
    assert site["leakage_eur"].abs().max() == pytest.approx(0.0)


def test_credit_notes_free_samples_and_broken_master_data_stay_out_of_the_prices():
    df = lines(THREE_SITES + [
        ("A", "P1", 1, -20, 10.0, None),     # credit note
        ("B", "P1", 1, 30, 0.0, None),       # free sample or consignment
        ("C", "P1", 0, 10, 15.0, None),      # pack size zero
        ("A", "P1", 1, 10, -500.0, None),    # annual bonus booked as a negative price
        ("B", "P1", 1, 10, 12.0, 120.0),     # rebate above 100 %
    ])
    site, product, excluded = price_dispersion(df)
    assert product.loc[0, "p_bench"] == pytest.approx(10.0) and not product.loc[0, "uom_suspect"]
    assert excluded["quantity_not_positive"] == 1 and excluded["price_not_positive"] == 2
    assert excluded["pack_size_not_positive"] == 1 and excluded["rebate_out_of_range"] == 1
    assert summary(site, product, excluded)["lines_excluded"]["price_not_positive"] == 2


def test_single_site_products_and_unit_errors_stay_out_of_the_total():
    df = lines([("A", "P1", 1, 10, 5.0, None), ("A", "P2", 1, 10, 4.0, None), ("B", "P2", 1, 10, 40.0, None)])
    site, product, excluded = price_dispersion(df)
    indexed = product.set_index("std_product_code")
    assert not indexed.loc["P1", "eligible"] and indexed.loc["P2", "uom_suspect"]
    assert site["leakage_eur"].sum() == 0
    totals = summary(site, product, excluded)
    assert totals["products_single_site"] == 1 and totals["products_flagged_uom"] == 1


def test_identifier_checks_and_extraction():
    assert gtin_check_digit("400638133393") == 1
    assert gtin_valid("4006381333931") and not gtin_valid("4006381333932")
    assert pzn_valid("01234562") and not pzn_valid("01234563")
    assert extract_product_code("Kanüle 0,9 mm GTIN 4006381333931 Box") == "GTIN:4006381333931"
    assert extract_product_code("Hüftschaft UDI (01)04006381333931(17)271231(10)LOT42") == "GTIN:4006381333931"
    assert extract_product_code("Infusionslösung PZN 01234562") == "PZN:01234562"
    assert extract_product_code("Code GTIN 4006381333932 mit falscher Prüfziffer") is None
    # A bare number that happens to pass the check digit (an order or batch number) is not a product.
    assert extract_product_code("Bestellnr. 4006381333931 Charge 7") is None
