"""v0.2.2 tests: relational InEK Report-Browser Kostenmatrix (RepBrDrg_*_Kosten.csv) & real BW DatenBrowser filter."""

from __future__ import annotations

from pathlib import Path

import openpyxl
import pytest

from vektor_alloc import cost_matrix, datenbrowser

INEK_DIR = Path(__file__).resolve().parents[2] / "hospitaldata"


def test_relational_inek_report_browser_csv_parses_kags_and_op_bereich(tmp_path):
    csv_path = tmp_path / "RepBrDrg_HA_26_Kosten.csv"
    csv_path.write_text(
        "\ufeffIO_DRG;IO_BereichNr;IO_KArt1;IO_KArt2;IO_KArt3;IO_KArt4a;IO_KArt4b;IO_KArt5;IO_KArt6a;IO_KArt6b;IO_KArt6c;IO_KArt7;IO_KArt8;IO_Summe\n"
        "801A;1;1530,59;0,00;338,75;280,43;211,35;0,00;245,73;17,34;40,31;822,75;1949,84;5437,09\n"
        "801A;4;438,93;0,00;418,58;16,34;14,26;280,24;178,33;166,57;43,30;204,50;288,34;2049,39\n"
        "801A;11;162,00;6,71;106,96;3,43;0,02;0,00;13,75;1,81;0,29;24,18;73,19;392,34\n",
        encoding="utf-8",
    )
    df = cost_matrix.read_cost_matrix(csv_path)
    assert len(df) == 1
    row = df.iloc[0]
    assert row["drg_code"] == "801A"
    assert row["kag_1"] == pytest.approx(1530.59 + 438.93 + 162.00)
    assert row["kag_5"] == pytest.approx(280.24)
    # OP-Bereich (IO_BereichNr == 4) total euros
    assert row["kst_op_eur"] == pytest.approx(2049.39)
    # Variable material sums 4a + 4b + 5 + 6a + 6b + 6c across all Kostenbereiche
    expected_var = (280.43 + 16.34 + 3.43) + (211.35 + 14.26 + 0.02) + 280.24 + (245.73 + 178.33 + 13.75) + (17.34 + 166.57 + 1.81) + (40.31 + 43.30 + 0.29)
    assert row["var_material_eur"] == pytest.approx(expected_var)
    # Inflation factor scales all euro columns uniformly
    df_inf = cost_matrix.read_cost_matrix(csv_path, inflation_factor=1.06)
    assert df_inf.loc[0, "kst_op_eur"] == pytest.approx(2049.39 * 1.06)


def test_find_report_browser_cost_file_picks_latest(tmp_path):
    sub = tmp_path / "Datenlieferung_Drg_Kosten_2024_gruppiert_nach_2026"
    sub.mkdir()
    (sub / "RepBrDrg_HA_25_Kosten.csv").write_text("IO_DRG;IO_BereichNr\n", encoding="utf-8")
    (sub / "RepBrDrg_HA_26_Kosten.csv").write_text("IO_DRG;IO_BereichNr\n", encoding="utf-8")
    (sub / "RepBrDrg_BA_26_Kosten.csv").write_text("IO_DRG;IO_BereichNr\n", encoding="utf-8")
    assert cost_matrix.find_report_browser_cost_file(tmp_path, "HA").name == "RepBrDrg_HA_26_Kosten.csv"
    assert cost_matrix.find_report_browser_cost_file(tmp_path, "BA").name == "RepBrDrg_BA_26_Kosten.csv"


def test_datenbrowser_handles_real_single_line_bw_filter_header(tmp_path):
    """Mirror the exact Info sheet layout of real InEK DatenBrowser BW exports (Daten_261212143840.xlsx)."""
    def _write(name, filter_line):
        wb = openpyxl.Workbook()
        wb.active.title = "Hinweis"
        info = wb.create_sheet("Info")
        info.append(["Diese Datei spiegelt die Daten einer Recherche im InEK Datenbrowser wider:"])
        info.append([filter_line])
        info.append(["Datenlieferung"])
        info.append(["Datenlieferung DRG 2025 gruppiert nach 2026"])
        info.append(["Anzahl Fälle", "Verweildauer"])
        info.append(["Fallzahl", 1823375.0 if filter_line else 16535896.0])
        drg = wb.create_sheet("DRG-Verteilung")
        drg.append(["DRG", "Bezeichnung", "Fälle", "Prozent", "Mitt.VWD", "Stdabw.VWD"])
        drg.append(["I47C", "Hüft-TEP", 23334.0, 0.0128, 5.8, 2.3])
        wb.save(tmp_path / name)

    _write("nat_2025.xlsx", "")
    _write("bw_2025.xlsx", "Bundesland(Baden-Württemberg); ")

    bw = datenbrowser.find_full_year_export(tmp_path, 2025, land="Baden-Württemberg")
    nat = datenbrowser.find_full_year_export(tmp_path, 2025)
    assert bw is not None and bw.path.name == "bw_2025.xlsx" and bw.cases == pytest.approx(1823375.0)
    assert nat is not None and nat.path.name == "nat_2025.xlsx"


@pytest.mark.skipif(
    cost_matrix.find_report_browser_cost_file(INEK_DIR, "HA") is None,
    reason="Real InEK Report-Browser Kosten CSV not present in ../hospitaldata",
)
def test_real_inek_report_browser_and_bw_export_in_hospitaldata():
    ha_path = cost_matrix.find_report_browser_cost_file(INEK_DIR, "HA")
    df = cost_matrix.read_cost_matrix(ha_path)
    assert len(df) > 1000
    assert (df["norm_ex_pflege_eur"] >= 0).all()
    assert df.set_index("drg_code").loc["801A", "kst_op_eur"] == pytest.approx(2049.39)
    bw = datenbrowser.find_full_year_export(INEK_DIR, 2025, land="Baden-Württemberg")
    if bw is not None:
        assert bw.cases > 1_500_000
