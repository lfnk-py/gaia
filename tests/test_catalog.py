from pathlib import Path

import pytest

from vektor_alloc.catalog import build_catalog, effective_weights, find_inek_workbooks, round_half_up

ENTRY = {
    "vorhalte_br": 1.0, "rdrg_br": 2.0, "mvwd": 5.5,
    "ugvd_first_day": 3, "ugvd_vorhalte_br_day": 0.1, "ugvd_rdrg_br_day": 0.2,
    "ogvd_first_day": 10, "ogvd_vorhalte_br_day": 0.05, "ogvd_rdrg_br_day": 0.1,
    "transfer_vorhalte_br_day": 0.08, "transfer_rdrg_br_day": 0.16, "is_transfer_drg": False,
}


@pytest.mark.parametrize("los, transfer, expected", [
    (1, False, 1.0 - 3 * 0.1),        # short stay: 3 - 1 + 1 = 3 deduction days
    (3, False, 1.0 - 0.1),            # first day with deduction
    (4, False, 1.0),                  # inlier
    (9, False, 1.0),
    (10, False, 1.0 + 0.05),          # first day with supplement
    (12, False, 1.0 + 3 * 0.05),
    (2, True, 1.0 - (6 - 2) * 0.08),  # transfer: round_half_up(5.5) = 6, deduction replaces short stay
    (6, True, 1.0),
    (12, True, 1.0 + 3 * 0.05),       # long-stay supplements still apply after a transfer
])
def test_effective_vorhalte_weight(los, transfer, expected):
    assert effective_weights(ENTRY, los, transfer)[0] == pytest.approx(expected)


def test_rdrg_part_uses_its_own_day_values():
    assert effective_weights(ENTRY, 1, False)[1] == pytest.approx(2.0 - 3 * 0.2)


def test_transfer_drg_gets_the_short_stay_rule_not_the_transfer_deduction():
    # FPV 2027 § 1 Abs. 1 Satz 3 and Abs. 3 Satz 2: no § 3 deduction, but the short-stay rule applies.
    entry = {**ENTRY, "is_transfer_drg": True}
    assert effective_weights(entry, 1, True)[0] == pytest.approx(1.0 - 3 * 0.1)
    assert effective_weights(entry, 4, True)[0] == pytest.approx(1.0)  # below mean LOS, still no deduction


def test_round_half_up():
    assert (round_half_up(2.5), round_half_up(5.4), round_half_up(53.1)) == (3, 5, 53)


INEK_DIR = Path(__file__).resolve().parents[2] / "hospitaldata"


@pytest.mark.skipif(not all(find_inek_workbooks(INEK_DIR)), reason="InEK 2027 workbooks not present")
def test_real_inek_catalog_split_is_exact():
    full, split = find_inek_workbooks(INEK_DIR)
    rows, report = build_catalog(full, split)
    assert report["drgs_joined"] > 1000
    assert not report["split_violations"]
    a01a = next(r for r in rows if r["drg_code"] == "A01A")
    assert (a01a["br_ha"], a01a["vorhalte_br"], a01a["rdrg_br"]) == (25.78, 6.9332, 18.8468)
    assert (a01a["mvwd"], a01a["ugvd_first_day"], a01a["ogvd_first_day"]) == (53.1, 17, 71)
    # A01A is a Verlegungs-Fallpauschale: transferred out on day 1 it loses 17 short-stay days.
    assert a01a["is_transfer_drg"]
    assert effective_weights(a01a, 1, True)[0] == pytest.approx(6.9332 - 17 * 0.2924)
    negative = [
        (row["drg_code"], transfer)
        for row in rows
        for transfer in (False, True)
        if min(effective_weights(row, 1, transfer)) < -1e-9
    ]
    assert not negative, f"weights below zero at a one-day stay: {negative[:5]}"
