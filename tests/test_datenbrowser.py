import openpyxl

from vektor_alloc import datenbrowser


def write_export(path, delivery):
    """A small workbook in the layout of an InEK DatenBrowser export."""
    workbook = openpyxl.Workbook()
    workbook.active.title = "Hinweis"
    workbook.active["A1"] = "Rechercheergebnis InEK DatenBrowser"
    info = workbook.create_sheet("Info")
    for row in (
        ["Diese Datei spiegelt die Daten einer Recherche im InEK Datenbrowser wider"], [], [],
        ["Datenlieferung"], [delivery], [],
        ["Anzahl Fälle", None, None, "Verweildauer", None, None, "PCCL"],
        ["Fallzahl", 1000.0, None, "Kurzlieger", 0.2, None, 0, 0.7],
        [None, None, None, "Normallieger", 0.75, None, 1, 0.1],
        ["Geschlecht", None, None, "Langlieger", 0.05],
        ["männlich", 0.5],
        ["weiblich", 0.5, None, "Mittl. arith. VWD", 5.5],
    ):
        info.append(row)
    drg = workbook.create_sheet("DRG-Verteilung")
    for row in (
        ["DRG", "Bezeichnung", "Fälle", "Prozent", "Mitt.VWD", "Stdabw.VWD"],
        ["F62C", "Herzinsuffizienz und Schock", 600.0, 0.6, 8.1, 5.6],
        ["G67C", "Ösophagitis, Gastroenteritis", 390.0, 0.39, 2.9, 3.1],
        ["---", "Rest (2 Zeilen)", 10.0, 0.01, None, None],
    ):
        drg.append(row)
    workbook.save(path)


def test_read_export(tmp_path):
    path = tmp_path / "Daten_1.xlsx"
    write_export(path, "Datenlieferung DRG 2025 gruppiert nach 2026")
    export = datenbrowser.read_export(path)
    assert export.selection == ["Datenlieferung: Datenlieferung DRG 2025 gruppiert nach 2026"]
    assert (export.cases, export.mean_los) == (1000.0, 5.5)
    assert export.stay_classes == {"Kurzlieger": 0.2, "Normallieger": 0.75, "Langlieger": 0.05}
    assert export.drg["drg_code"].tolist() == ["F62C", "G67C"]  # the 'Rest' row is not a DRG
    assert export.drg.set_index("drg_code").loc["F62C", "sd_los"] == 5.6


def test_full_year_export_is_told_apart_from_in_year_deliveries(tmp_path):
    write_export(tmp_path / "Daten_a.xlsx", "Unterjährige Datenlieferung DRG Januar bis Mai 2026")
    write_export(tmp_path / "Daten_b.xlsx", "Datenlieferung DRG 2025 gruppiert nach 2026")
    openpyxl.Workbook().save(tmp_path / "catalog.xlsx")  # no Info sheet: skipped
    assert datenbrowser.find_full_year_export(tmp_path, 2025).path.name == "Daten_b.xlsx"
    assert datenbrowser.find_full_year_export(tmp_path, 2026) is None


def test_datenbrowser_filters_by_land_and_handles_single_line_header(tmp_path):
    def _write(name, filter_line, delivery="Datenlieferung DRG 2025 gruppiert nach 2026"):
        wb = openpyxl.Workbook()
        wb.active.title = "Hinweis"
        info = wb.create_sheet("Info")
        info.append(["Diese Datei spiegelt die Daten einer Recherche im InEK Datenbrowser wider:"])
        if filter_line:
            info.append([filter_line])
        info.append(["Datenlieferung"])
        info.append([delivery])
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
    assert bw is not None and bw.path.name == "bw_2025.xlsx" and bw.cases == 1823375.0
    assert nat is not None and nat.path.name == "nat_2025.xlsx"
    assert datenbrowser.find_full_year_export(tmp_path, 2025, land="Bayern") is None
