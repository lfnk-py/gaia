"""InEK aG-DRG 2027 catalog import and the per-case effective-weight rules.

Two InEK workbooks are joined on the DRG code (sheet 'Hauptabteilungen' in both):

* Fallpauschalenkatalog 2027: full weight, mean length of stay, LOS thresholds, transfer flags.
* Zerlegter Fallpauschalenkatalog 2027: the same weights split into Vorhalte- and
  rDRG-Bewertungsrelationen, including the per-day deductions and supplements.

The effective weight of a case follows InEK's concept of 28.09.2026: inlier weight plus
deductions for short stays or transfers, or supplements for long stays. Day counting follows
the Fallpauschalenvereinbarung 2027 (FPV 2027 of 24.11.2026):

* long stay (§ 1 Abs. 2): supplement days = LOS + 1 - first day with supplement
* transfer (§ 3 Abs. 1 and 2; in with Aufnahmeanlass 'V', out with Entlassungsgrund 06x):
  deduction days = round_half_up(mean LOS) - LOS, if positive. It replaces the short-stay rule,
  which § 1 Abs. 3 Satz 1 limits to patients who were not transferred.
* Verlegungs-Fallpauschalen get no transfer deduction (§ 1 Abs. 1 Satz 3) but the short-stay
  rule (§ 1 Abs. 1 Satz 3 and Abs. 3 Satz 2), transferred or not.
* short stay (§ 1 Abs. 3): deduction days = first day with deduction + 1 - LOS
* a transfer-in after a stay of at most 24 hours in the other hospital (Aufnahmeanlass 'A')
  carries no transfer deduction; the short-stay rule applies (§ 3 Abs. 2 Satz 2). The mapping
  therefore counts only 'V' as a transfer-in.

Not covered: the exemption for transfers to certified weaning units (§ 3 Abs. 6), and leave
days, which § 1 Abs. 7 excludes from the length of stay.

Supports both Hauptabteilungen (HA) and Belegabteilungen (BA, 634 DRGs in 2027).
"""

from __future__ import annotations

import argparse
import csv
import math
import re
import statistics
from pathlib import Path

DRG_RE = re.compile(r"^[A-Z0-9][0-9]{2}[A-Z]$")

CATALOG_COLUMNS = [
    "drg_code", "mdc", "partition", "label",
    "br_ha", "vorhalte_br", "rdrg_br", "mvwd",
    "ugvd_first_day", "ugvd_br_day", "ugvd_vorhalte_br_day", "ugvd_rdrg_br_day",
    "ogvd_first_day", "ogvd_br_day", "ogvd_vorhalte_br_day", "ogvd_rdrg_br_day",
    "transfer_br_day", "transfer_vorhalte_br_day", "transfer_rdrg_br_day",
    "is_transfer_drg",
]
_INT_COLUMNS = {"ugvd_first_day", "ogvd_first_day"}
_TEXT_COLUMNS = {"drg_code", "mdc", "partition", "label"}

# Rounding tolerance: full weights carry 3 decimals, split weights 4.
SPLIT_TOLERANCE = 0.0011


def _text(value) -> str:
    return "" if value is None else str(value).strip()


def _num(value) -> float | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip().replace(",", ".")
    if text in {"", "-", "–"}:
        return None
    return float(text)


def _int(value) -> int | None:
    number = _num(value)
    return None if number is None else int(round(number))


def _sheet_rows(path: Path, sheet: str) -> list[tuple]:
    from openpyxl import load_workbook

    workbook = load_workbook(str(path), read_only=True, data_only=True)
    try:
        return list(workbook[sheet].iter_rows(values_only=True))
    finally:
        workbook.close()


def _resolve_sheet(path: Path, department: str) -> str:
    """Resolve sheet name for HA (Hauptabteilungen) or BA (Belegabteilungen)."""
    from openpyxl import load_workbook

    dept = department.upper()
    if dept not in {"HA", "BA"}:
        raise ValueError(f"department must be 'HA' or 'BA', got {department!r}")
    target_prefix = "hauptabteilung" if dept == "HA" else "belegabteilung"
    wb = load_workbook(str(path), read_only=True, data_only=True)
    try:
        for name in wb.sheetnames:
            if name.strip().lower().startswith(target_prefix):
                return name
        raise KeyError(f"No {target_prefix}* sheet found in {path.name}; sheets={wb.sheetnames}")
    finally:
        wb.close()


def read_full_catalog(path: Path, department: str = "HA") -> dict[str, dict]:
    """Fallpauschalenkatalog 2027, sheet Hauptabteilungen or Belegabteilungen.

    Note: In the Belegabteilungen sheet, column 3 holds the standard BA Bewertungsrelation
    (without Beleghebamme/Beleganästhesist) and remaining LOS/deduction columns follow the
    same trailing layout (mvwd, ugvd_first, ugvd_day, ogvd_first, ogvd_day, transfer_day, flag).
    """
    sheet = _resolve_sheet(path, department)
    entries: dict[str, dict] = {}
    for row in _sheet_rows(path, sheet):
        code = _text(row[0])
        if not DRG_RE.match(code):
            continue  # title, header, numbering and MDC heading rows
        if department.upper() == "HA":
            entries[code] = {
                "partition": _text(row[1]),
                "label": _text(row[2]),
                "br_ha": _num(row[3]),
                "mvwd": _num(row[5]),
                "ugvd_first_day": _int(row[6]),
                "ugvd_br_day": _num(row[7]),
                "ogvd_first_day": _int(row[8]),
                "ogvd_br_day": _num(row[9]),
                "transfer_br_day": _num(row[10]),
                "is_transfer_drg": _text(row[11]).lower() == "x",
            }
        else:
            # Belegabteilungen sheet may carry extra BA columns (Hebamme/Anästhesist) before mvwd.
            # Anchor mvwd..is_transfer_drg from the standard 12-column or 15-column layout cleanly.
            offset = 0 if len(row) <= 12 else (len(row) - 12)
            # Detect whether col 5 looks like mvwd (or shifted right by extra BA weight cols)
            mvwd_idx = 5 if len(row) <= 12 else (5 + offset if _num(row[5 + offset]) is not None else 5)
            # InEK printed BA sheet: cols 0=DRG,1=Part,2=Label,3=BR_BA,4=BR_Heb,5=BR_Anae,6=BR_Both,7=MVWD...
            # Check if col 11 is transfer flag or col 14/15 is transfer flag
            if len(row) >= 15 and _text(row[14]).lower() in {"x", "", "-"} and _num(row[7]) is not None:
                mvwd_idx = 7
            entries[code] = {
                "partition": _text(row[1]),
                "label": _text(row[2]),
                "br_ha": _num(row[3]),
                "mvwd": _num(row[mvwd_idx]) if mvwd_idx < len(row) else None,
                "ugvd_first_day": _int(row[mvwd_idx + 1]) if mvwd_idx + 1 < len(row) else None,
                "ugvd_br_day": _num(row[mvwd_idx + 2]) if mvwd_idx + 2 < len(row) else None,
                "ogvd_first_day": _int(row[mvwd_idx + 3]) if mvwd_idx + 3 < len(row) else None,
                "ogvd_br_day": _num(row[mvwd_idx + 4]) if mvwd_idx + 4 < len(row) else None,
                "transfer_br_day": _num(row[mvwd_idx + 5]) if mvwd_idx + 5 < len(row) else None,
                "is_transfer_drg": (_text(row[mvwd_idx + 6]).lower() == "x") if mvwd_idx + 6 < len(row) else False,
            }
    return entries


def read_split_catalog(path: Path, department: str = "HA") -> dict[str, dict]:
    """Zerlegter Fallpauschalenkatalog 2027, sheet Hauptabteilungen or Belegabteilungen."""
    sheet = _resolve_sheet(path, department)
    entries: dict[str, dict] = {}
    for row in _sheet_rows(path, sheet):
        code = _text(row[1]) if len(row) > 1 else ""
        if not DRG_RE.match(code):
            continue
        entries[code] = {
            "mdc": _text(row[0]),
            "vorhalte_br": _num(row[4]),
            "rdrg_br": _num(row[5]),
            "ugvd_vorhalte_br_day": _num(row[8]) if len(row) > 8 else None,
            "ugvd_rdrg_br_day": _num(row[9]) if len(row) > 9 else None,
            "ogvd_vorhalte_br_day": _num(row[10]) if len(row) > 10 else None,
            "ogvd_rdrg_br_day": _num(row[11]) if len(row) > 11 else None,
            "transfer_vorhalte_br_day": _num(row[12]) if len(row) > 12 else None,
            "transfer_rdrg_br_day": _num(row[13]) if len(row) > 13 else None,
        }
    return entries


def _delta(total: float | None, part_a: float | None, part_b: float | None) -> float | None:
    if total is None and part_a is None and part_b is None:
        return None
    return (part_a or 0.0) + (part_b or 0.0) - (total or 0.0)


def build_catalog(full_path: Path, split_path: Path, department: str = "HA") -> tuple[list[dict], dict]:
    """Join both workbooks for HA (Hauptabteilungen) or BA (Belegabteilungen)."""
    full = read_full_catalog(full_path, department=department)
    split = read_split_catalog(split_path, department=department)
    rows = []
    worst = {"inlier": 0.0, "ugvd_day": 0.0, "ogvd_day": 0.0, "transfer_day": 0.0}
    violations = []
    for code in sorted(full.keys() & split.keys()):
        row = {"drg_code": code, **full[code], **split[code]}
        if row["vorhalte_br"] is None or row["rdrg_br"] is None or row["br_ha"] is None:
            continue
        checks = {
            "inlier": _delta(row["br_ha"], row["vorhalte_br"], row["rdrg_br"]),
            "ugvd_day": _delta(row["ugvd_br_day"], row["ugvd_vorhalte_br_day"], row["ugvd_rdrg_br_day"]),
            "ogvd_day": _delta(row["ogvd_br_day"], row["ogvd_vorhalte_br_day"], row["ogvd_rdrg_br_day"]),
            "transfer_day": _delta(row["transfer_br_day"], row["transfer_vorhalte_br_day"], row["transfer_rdrg_br_day"]),
        }
        for name, value in checks.items():
            if value is None:
                continue
            worst[name] = max(worst[name], abs(value))
            if abs(value) > SPLIT_TOLERANCE:
                violations.append((code, name, round(value, 4)))
        rows.append(row)

    shares = [r["vorhalte_br"] / r["br_ha"] for r in rows if r["br_ha"]]
    report = {
        "drgs_full": len(full),
        "drgs_split": len(split),
        "drgs_joined": len(rows),
        "only_in_full": sorted(full.keys() - split.keys()),
        "only_in_split": sorted(split.keys() - full.keys()),
        "max_abs_split_delta": {k: round(v, 5) for k, v in worst.items()},
        "split_violations": violations,
        "vorhalte_share_of_weight": {
            "median": round(statistics.median(shares), 4) if shares else None,
            "p10": round(statistics.quantiles(shares, n=10)[0], 4) if len(shares) > 10 else None,
            "p90": round(statistics.quantiles(shares, n=10)[-1], 4) if len(shares) > 10 else None,
        },
    }
    return rows, report


def write_catalog_csv(rows: list[dict], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(CATALOG_COLUMNS)
        for row in rows:
            out = []
            for column in CATALOG_COLUMNS:
                value = row.get(column)
                if value is None:
                    out.append("")
                elif isinstance(value, bool):
                    out.append("true" if value else "false")
                else:
                    out.append(value)
            writer.writerow(out)


def load_catalog_csv(path: Path) -> dict[str, dict]:
    entries: dict[str, dict] = {}
    with path.open(encoding="utf-8", newline="") as handle:
        for raw in csv.DictReader(handle):
            row: dict = {}
            for column in CATALOG_COLUMNS:
                value = raw.get(column, "")
                if column in _TEXT_COLUMNS:
                    row[column] = value
                elif column == "is_transfer_drg":
                    row[column] = value.strip().lower() == "true"
                elif column in _INT_COLUMNS:
                    row[column] = _int(value) if value != "" else None
                else:
                    row[column] = _num(value) if value != "" else None
            entries[row["drg_code"]] = row
    return entries


def round_half_up(value: float) -> int:
    return math.floor(value + 0.5)


def effective_weights(entry: dict, los: int, transfer: bool) -> tuple[float, float]:
    """(effective Vorhalte-BR, effective rDRG-BR) of one case. Reference for the edge SQL."""
    result = []
    for part in ("vorhalte_br", "rdrg_br"):
        weight = entry[part]
        if entry["ogvd_first_day"] is not None and los >= entry["ogvd_first_day"]:
            weight += (los - entry["ogvd_first_day"] + 1) * (entry[f"ogvd_{part}_day"] or 0.0)
        if transfer and not entry["is_transfer_drg"]:  # § 3: transfer deduction instead of short stay
            per_day = entry[f"transfer_{part}_day"]
            if per_day is not None and entry["mvwd"] is not None:
                target = round_half_up(entry["mvwd"])
                if los < target:
                    weight -= (target - los) * per_day
        elif entry["ugvd_first_day"] is not None and los <= entry["ugvd_first_day"]:  # § 1 Abs. 3
            weight -= (entry["ugvd_first_day"] - los + 1) * (entry[f"ugvd_{part}_day"] or 0.0)
        result.append(weight)
    return result[0], result[1]


def find_inek_workbooks(folder: Path) -> tuple[Path | None, Path | None]:
    """Locate the full and the split 2027 catalog in a folder of InEK downloads."""
    full = split = None
    for path in sorted(folder.glob("*.xlsx")):
        name = path.name.lower()
        if "zerlegt" in name and "2027" in name:
            split = path
        elif name.startswith("fallpauschalenkatalog") and "2027" in name:
            full = path
    return full, split


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="vektor-catalog", description=__doc__.splitlines()[0])
    parser.add_argument("--full", type=Path, required=True, help="Fallpauschalenkatalog 2027 (.xlsx)")
    parser.add_argument("--split", type=Path, required=True, help="Zerlegter Fallpauschalenkatalog 2027 (.xlsx)")
    parser.add_argument("--department", choices=["HA", "BA"], default="HA", help="HA (Hauptabteilungen) or BA (Belegabteilungen)")
    parser.add_argument("--out", type=Path, required=True, help="output CSV")
    args = parser.parse_args(argv)

    rows, report = build_catalog(args.full, args.split, department=args.department)
    write_catalog_csv(rows, args.out)
    print(f"{report['drgs_joined']} DRGs written to {args.out}")
    print(f"only in full catalog: {len(report['only_in_full'])}, only in split catalog: {len(report['only_in_split'])}")
    print(f"max |Vorhalte-BR + rDRG-BR - BR|: {report['max_abs_split_delta']}")
    print(f"split violations above {SPLIT_TOLERANCE}: {len(report['split_violations'])}")
    print(f"Vorhalte share of the DRG weight: {report['vorhalte_share_of_weight']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
