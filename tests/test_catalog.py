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


def test_real_inek_belegabteilung_header_layout_parses_cleanly(tmp_path):
    """Mirror the 2027 InEK Belegabteilungen sheet layout (4 BA inlier variants -> shifted columns)."""
    import openpyxl

    full_xlsx = tmp_path / "Fallpauschalenkatalog 2027.xlsx"
    split_xlsx = tmp_path / "Zerlegter Fallpauschalenkatalog 2027.xlsx"

    wb_f = openpyxl.Workbook()
    ws_ba = wb_f.active
    ws_ba.title = "Belegabteilungen"
    ws_ba.append(["aG-DRG-Version 2027"])
    ws_ba.append([
        "DRG", "Parti-\ntion", "Bezeichnung 6)",
        "Bewertungsrelation bei\nBelegoperateur",
        "Bewertungsrelation bei\nBelegoperateur und\nBeleganästhesist",
        "Bewertungsrelation bei\nBelegoperateur und\nBeleghebamme",
        "Bewertungsrelation bei\nBelegoperateur,\nBeleganästhesist und\nBeleghebamme",
        "Mittlere\nVerweil-\ndauer 1)",
        "Untere Grenz-verweildauer: Erster Tag mit\nAbschlag 2), 5)",
        "Untere Grenz-verweildauer: Bewertungs-\nrelation pro Tag",
        "Obere Grenz-verweildauer: Erster Tag mit\nZuschlag",
        "Obere Grenz-verweildauer: Bewertungs-\nrelation pro Tag",
        "Verlegungs-\nabschlag pro Tag",
        "Ausnahme von\nVerlegung",
    ])
    ws_ba.append(["A13H", "O", "Beatmung BA", 2.529, 2.519, "-", "-", 11.1, 3, 0.300, 22, 0.100, 0.120, ""])
    wb_f.save(full_xlsx)

    wb_s = openpyxl.Workbook()
    ws_sba = wb_s.active
    ws_sba.title = "Belegabteilungen"
    ws_sba.append(["aG-DRG-Version 2027"])
    ws_sba.append([
        "MDC", "DRG", "Parti-\ntion", "Bezeichnung",
        "Vorhalte-bewertungsrelation bei Belegoperateur",
        "rDRG-Bewertungsrelation bei Belegoperateur",
        "Vorhalte-bewertungsrelation bei Belegoperateur und Beleganästhesist",
        "rDRG-Bewertungsrelation bei Belegoperateur und Beleganästhesist",
        "Vorhalte-bewertungsrelation bei Belegoperateur und Beleghebamme",
        "rDRG-Bewertungsrelation bei Belegoperateur und Beleghebamme",
        "Vorhalte-bewertungsrelation bei Belegoperateur, Beleganästhesist und Beleghebamme",
        "rDRG-Bewertungsrelation bei Belegoperateur, Beleganästhesist und Beleghebamme",
        "Untere Grenzverweildauer: Vorhalte-BR pro Tag",
        "Untere Grenzverweildauer: rDRG-BR pro Tag",
        "Obere Grenzverweildauer: Vorhalte-BR pro Tag",
        "Obere Grenzverweildauer: rDRG-BR pro Tag",
        "Verlegungsabschlag: Vorhalte-BR pro Tag",
        "Verlegungsabschlag: rDRG-BR pro Tag",
    ])
    ws_sba.append([
        "Prä-MDC", "A13H", "O", "Beatmung BA",
        0.4596, 2.0694, 0.4541, 2.0649, "-", "-", "-", "-",
        0.0600, 0.2400, 0.0200, 0.0800, 0.0240, 0.0960,
    ])
    wb_s.save(split_xlsx)

    rows, report = build_catalog(full_xlsx, split_xlsx, department="BA")
    assert len(rows) == 1 and not report["split_violations"]
    r = rows[0]
    assert r["mvwd"] == pytest.approx(11.1)
    assert r["ugvd_first_day"] == 3
    assert r["ugvd_vorhalte_br_day"] == pytest.approx(0.0600)
    assert r["ogvd_rdrg_br_day"] == pytest.approx(0.0800)
    assert r["transfer_vorhalte_br_day"] == pytest.approx(0.0240)
