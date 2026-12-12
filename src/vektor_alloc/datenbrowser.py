"""InEK DatenBrowser exports ('Rechercheergebnis InEK DatenBrowser', .xlsx) as tables.

The InEK DatenBrowser publishes the § 21 data hospitals deliver, aggregated: case numbers per DRG
with mean and standard deviation of the length of stay, main and secondary diagnoses, procedures,
and cases by hospital size and ownership. A search can be filtered (by Land, for example); the
selection is printed on the sheet 'Info'.

read_export() returns the selection, the headline figures and the DRG distribution. The demo uses
the national full-year export to give its synthetic hospitals a realistic DRG mix and length of stay.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

import pandas as pd

DRG_RE = re.compile(r"^[A-Z0-9][0-9]{2}[A-Z]$")
STAY_CLASSES = ("Kurzlieger", "Normallieger", "Langlieger")


@dataclass
class DatenBrowserExport:
    path: Path
    selection: list[str]                 # e.g. ['Datenlieferung: Datenlieferung DRG 2025 gruppiert nach 2026']
    cases: float | None                  # Fallzahl
    mean_los: float | None               # mittlere Verweildauer
    stay_classes: dict = field(default_factory=dict)  # share of short, normal and long stays
    drg: pd.DataFrame = field(default_factory=pd.DataFrame)  # drg_code, label, cases, share, mean_los, sd_los

    @property
    def delivery(self) -> str:
        return " ".join(self.selection)


def _rows(workbook, sheet: str) -> list[tuple]:
    if sheet not in workbook.sheetnames:
        raise ValueError(f"sheet {sheet!r} missing; is this an InEK DatenBrowser export?")
    return list(workbook[sheet].iter_rows(values_only=True))


def _info(rows: list[tuple]) -> tuple[list[str], dict]:
    """Selection lines (filter summaries + label: value pairs) above the figures, and the figures.

    Real filtered InEK DatenBrowser exports place a single-line filter summary such as
    'Bundesland(Baden-Württemberg);' right above the two-line 'Datenlieferung' / value pair.
    Treat parenthesised/semicolon filter lines as standalone selection entries so they never
    shift subsequent label/value pairing.
    """
    selection, label = [], None
    for row in rows[1:]:
        first = "" if row[0] is None else str(row[0]).strip()
        if first == "Anzahl Fälle":
            break
        if not first:
            continue
        if label is None and (("(" in first and ")" in first) or first.endswith(";")):
            selection.append(first.rstrip("; ").strip())
        elif label is None:
            label = first
        else:
            selection.append(f"{label}: {first}")
            label = None
    if label is not None:
        selection.append(label)
    figures = {}
    for row in rows:
        for i, cell in enumerate(row[:-1]):
            if isinstance(cell, str) and isinstance(row[i + 1], (int, float)):
                figures[cell.strip()] = float(row[i + 1])
    return selection, figures


def read_export(path: Path) -> DatenBrowserExport:
    from openpyxl import load_workbook

    workbook = load_workbook(str(path), read_only=True, data_only=True)
    try:
        selection, figures = _info(_rows(workbook, "Info"))
        drg_rows = _rows(workbook, "DRG-Verteilung")
    finally:
        workbook.close()
    header = [str(c).strip() if c is not None else "" for c in drg_rows[0]]
    expected = ["DRG", "Bezeichnung", "Fälle", "Prozent", "Mitt.VWD", "Stdabw.VWD"]
    if header[:6] != expected:
        raise ValueError(f"unexpected DRG-Verteilung header {header[:6]}")
    records = [
        {"drg_code": str(r[0]).strip(), "label": r[1], "cases": float(r[2] or 0), "share": float(r[3] or 0),
         "mean_los": None if r[4] is None else float(r[4]), "sd_los": None if r[5] is None else float(r[5])}
        for r in drg_rows[1:] if r[0] is not None and DRG_RE.match(str(r[0]).strip())
    ]
    return DatenBrowserExport(
        path=Path(path),
        selection=selection,
        cases=figures.get("Fallzahl"),
        mean_los=figures.get("Mittl. arith. VWD"),
        stay_classes={name: figures[name] for name in STAY_CLASSES if name in figures},
        drg=pd.DataFrame(records, columns=["drg_code", "label", "cases", "share", "mean_los", "sd_los"]),
    )


def find_full_year_export(folder: Path, year: int, land: str | None = None) -> DatenBrowserExport | None:
    """The export of the regular delivery for a data year ('Datenlieferung DRG <year> ...'), if any.

    When `land` is provided (e.g. 'Baden-Württemberg'), only returns an export filtered to that
    Bundesland. When `land` is None, prefers an unfiltered national export (no Bundesland filter)
    and falls back to the first matching full-year export.
    """
    matches: list[DatenBrowserExport] = []
    for path in sorted(Path(folder).glob("*.xlsx")):
        try:
            export = read_export(path)
        except (ValueError, KeyError):
            continue
        if not any(re.search(rf"\bDatenlieferung DRG {year}\b", s) and "nterjährig" not in s
                   for s in export.selection):
            continue
        if land is not None:
            if any(land.lower() in s.lower() for s in export.selection):
                return export
        else:
            matches.append(export)
    if land is not None or not matches:
        return None
    for export in matches:
        if not any("bundesland" in s.lower() for s in export.selection):
            return export
    return matches[0]
