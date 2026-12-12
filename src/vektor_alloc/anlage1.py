"""Anlage 1 zu § 135e SGB V (Leistungsgruppen und Qualitätskriterien) as structured data.

parse_html() turns the official table on gesetze-im-internet.de into one record per Leistungsgruppe:
  * site requirements: LGs that must be offered at the same site, as groups ("at least n of ...");
  * cooperation requirements, which a partner hospital may fulfil;
  * the minimum number of specialists (Fachärzte) and whether they must be available at all times;
  * the texts for qualification, equipment and other criteria, plus the selection criteria
    (Auswahlkriterien), kept for audit. Statutes are official works without copyright (§ 5 UrhG).

Only the Mindestvoraussetzungen bind; Auswahlkriterien help the Land choose between hospitals.
The parsed snapshot ships as data/anlage1_135e_sgbv.json. Refresh it when the law changes:

  python -m vektor_alloc.anlage1 --out src/vektor_alloc/data/anlage1_135e_sgbv.json
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import re
import urllib.request
from datetime import date
from html.parser import HTMLParser
from importlib import resources
from pathlib import Path

import pandas as pd

SOURCE_URL = "https://www.gesetze-im-internet.de/sgb_5/anlage_1.html"
SNAPSHOT = "data/anlage1_135e_sgbv.json"
PARSER_VERSION = "2"
ICU_LG_CODE = "LG064"
ICU_TIER_RANK = {"none": 0, "basis": 1, "komplex": 2, "hochkomplex": 3}
NUMBER_WORDS = {"ein": 1, "eine": 1, "einen": 1, "einem": 1, "einer": 1, "eines": 1, "zwei": 2, "zweier": 2,
                "drei": 3, "dreier": 3, "vier": 4, "fünf": 5, "sechs": 6, "sieben": 7, "acht": 8, "neun": 9,
                "zehn": 10}
_COUNT_RE = re.compile(
    r"\b(ein|eine|einen|zwei|drei|vier|fünf|sechs|sieben|acht|neun|zehn|\d+(?:,\d+)?)\s+(?:[\w-]+\s+){0,2}?FA\b",
    re.IGNORECASE)
_HEADER_RE = re.compile(r"mindestens\s+(\w+)\s+der\s+folgenden", re.IGNORECASE)
_OR_RE = re.compile(r"\boder\b", re.IGNORECASE)


class _TableParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.rows: list[list[str]] = []
        self._row: list[str] | None = None
        self._cell: list[str] | None = None

    def handle_starttag(self, tag, attrs):
        if tag == "tr":
            self._row = []
        elif tag in ("td", "th") and self._row is not None:
            self._cell = []
        elif tag == "br" and self._cell is not None:
            self._cell.append(" ")

    def handle_endtag(self, tag):
        if tag in ("td", "th") and self._cell is not None:
            self._row.append("".join(self._cell))
            self._cell = None
        elif tag == "tr" and self._row is not None:
            self.rows.append(self._row)
            self._row = None

    def handle_data(self, data):
        if self._cell is not None:
            self._cell.append(data)


def icu_tier_rank(tier: str | None) -> int:
    """Order LG064 Intensivmedizin tiers: None (0) < Basis (1) < Komplex (2) < Hochkomplex (3)."""
    if tier is None or (isinstance(tier, float) and pd.isna(tier)):
        return 0
    key = str(tier).strip().lower()
    if key not in ICU_TIER_RANK:
        raise ValueError(f"Unknown Intensivmedizin tier {tier!r}; expected one of {sorted(ICU_TIER_RANK)}")
    return ICU_TIER_RANK[key]


def normalise(text: str) -> str:
    for dash in ("‐", "‑", "–", "—", "−"):
        text = text.replace(dash, "-")
    return " ".join(text.replace("\xa0", " ").split())


def _number(word: str) -> int:
    return NUMBER_WORDS.get(word.lower()) or int(word)


def _catalog_names() -> dict[str, str]:
    """Active LG codes and names from the § 21 specification list."""
    text = resources.files("vektor_alloc").joinpath("data/lg_catalog_2026_2027.csv").read_text(encoding="utf-8")
    return {r["service_group_code"]: r["lg_name"] for r in csv.DictReader(io.StringIO(text)) if r["is_active"] == "true"}


def name_index() -> tuple[re.Pattern, dict[str, str]]:
    """Regex that finds 'LG <name>' in normalised text, and the map from normalised name to code."""
    codes_by_name = {normalise(name): code for code, name in _catalog_names().items()}
    body = "|".join(r"\s+".join(re.escape(part) for part in name.split(" "))
                    for name in sorted(codes_by_name, key=len, reverse=True))
    return re.compile(rf"\bLG\s+({body})(?![\w-])"), codes_by_name


def parse_requirements(text: str, pattern: re.Pattern, codes_by_name: dict[str, str]) -> dict:
    """Split a 'verwandte LG' cell into groups: each group needs at least `min` of `any_of`."""
    flat = normalise(text)
    groups: list[dict] = []
    quality: dict[str, str] = {}
    nested = False
    current = None
    position = 0
    matches = 0
    for match in pattern.finditer(flat):
        matches += 1
        between = flat[position:match.start()]
        header = _HEADER_RE.search(between)
        joined = _OR_RE.search(between) is not None
        if header:
            nested = nested or (joined and current is not None)
            current = {"min": _number(header.group(1)), "any_of": []}
            groups.append(current)
        elif not (joined and current is not None):
            current = {"min": 1, "any_of": []}
            groups.append(current)
        code = codes_by_name[" ".join(match.group(1).split())]
        current["any_of"].append(code)
        tier = re.match(r",?\s*Qualitätsanforderung\s+(\w+)", flat[match.end():])
        if tier:
            quality[code] = tier.group(1)
        position = match.end() + (tier.end() if tier else 0)
    mentioned = len(re.findall(r"\bLG\s+[A-ZÄÖÜ]", flat))
    return {"groups": groups, "quality": quality, "nested": nested, "unparsed": mentioned > matches, "text": flat}


def parse_specialists(text: str) -> tuple[int | None, bool]:
    """Minimum number of specialists and whether they must be available at all times.

    Alternatives ('Alternative:' or '... jederzeit oder ...') yield the smallest total. Within one
    alternative the counts before the availability clause add up ('Drei FA ... sowie drei FA ...' = 6).
    """
    flat = normalise(text)
    if not flat:
        return None, False
    totals = []
    for alternative in re.split(r"\bAlternative:|\bjederzeit\s+oder\b", flat):
        head = re.split(r"mindestens Rufbereitschaft|Rufbereitschaft|jederzeit|;", alternative, maxsplit=1)[0]
        counts = [_number(m.group(1).replace(",", ".")) if m.group(1)[0].isalpha() else float(m.group(1).replace(",", "."))
                  for m in _COUNT_RE.finditer(head)]
        if counts:
            totals.append(sum(counts))
    total = min(totals) if totals else None
    return (int(total) if total is not None and float(total).is_integer() else total), "jederzeit" in flat


def parse_html(raw: bytes) -> dict:
    declared = re.search(rb'charset=["\']?([A-Za-z0-9_-]+)', raw[:3000])
    html = raw.decode(declared.group(1).decode() if declared else "iso-8859-1")
    parser = _TableParser()
    parser.feed(html)
    pattern, codes_by_name = name_index()
    names = _catalog_names()
    records: dict[str, dict] = {}
    warnings: list[str] = []
    current = None
    for row in parser.rows:
        if len(row) == 9 and row[0].strip().isdigit():
            number = int(row[0].strip())
            code = f"LG{number:03d}"
            if code not in names:
                if normalise(row[1]).lower() != "nicht belegt":
                    warnings.append(f"row for {code} ({normalise(row[1])}) has no active code in the § 21 list")
                current = None
                continue
            current = records.setdefault(code, {"service_group_code": code, "number": number, "name": names[code],
                                                "name_in_anlage": normalise(row[1])})
            kind, cells = row[2], row[3:]
        elif len(row) == 7 and current is not None:
            kind, cells = row[0], row[1:]
        else:
            continue
        section = "minimum" if normalise(kind).lower().startswith("mindest") else (
            "selection" if normalise(kind).lower().startswith("auswahl") else None)
        if section is None:
            warnings.append(f"{current['service_group_code']}: unknown row type {normalise(kind)!r}")
            continue
        site, cooperation, equipment, qualification, availability, other = cells
        current[section] = {
            "site": parse_requirements(site, pattern, codes_by_name),
            "cooperation": parse_requirements(cooperation, pattern, codes_by_name),
            "equipment_text": normalise(equipment),
            "qualification_text": normalise(qualification),
            "specialists_text": normalise(availability),
            "other_text": normalise(other),
        }
        if section == "minimum":
            minimum, at_all_times = parse_specialists(availability)
            current["min_specialists"] = minimum
            current["specialists_at_all_times"] = at_all_times
            current["delegated_to_gba_directive"] = minimum is None and "G-BA" in normalise(other)
            # Counts after a ';' are expected to be subsets ("davon ..."); anything else may add up.
            for segment in normalise(availability).split(";")[1:]:
                if _COUNT_RE.search(segment) and not segment.strip().lower().startswith("davon"):
                    warnings.append(f"{current['service_group_code']}: specialist counts after ';' are not a "
                                    f"'davon' subset ({segment.strip()[:60]!r}); check min_specialists")

    plain = normalise(re.sub(r"<[^>]+>", " ", html))
    fundstelle = re.search(r"\(Fundstelle:\s*([^)]*)\)", plain)
    for record in records.values():
        for part in ("site", "cooperation"):
            parsed = record.get("minimum", {}).get(part, {})
            if parsed.get("unparsed"):
                warnings.append(f"{record['service_group_code']}: some {part} LGs were not recognised")
    return {
        "source_url": SOURCE_URL,
        "retrieved": date.today().isoformat(),
        "fundstelle": fundstelle.group(1) if fundstelle else None,
        "parser_version": PARSER_VERSION,
        "warnings": warnings,
        "service_groups": sorted(records.values(), key=lambda r: r["number"]),
    }


def fetch(url: str = SOURCE_URL) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": "vektor-alloc statute parser"})
    with urllib.request.urlopen(request, timeout=60) as response:
        return response.read()


def load_snapshot() -> dict:
    return json.loads(resources.files("vektor_alloc").joinpath(SNAPSHOT).read_text(encoding="utf-8"))


def rules_frame(snapshot: dict | None = None) -> pd.DataFrame:
    """One row per LG with the binding minimums, ready to merge into optimiser inputs."""
    snapshot = load_snapshot() if snapshot is None else snapshot
    rows = []
    for record in snapshot["service_groups"]:
        minimum = record.get("minimum", {})
        site = minimum.get("site", {"groups": [], "quality": {}, "nested": False, "unparsed": False})
        rows.append({
            "service_group_code": record["service_group_code"],
            "lg_name": record["name"],
            "min_specialist_fte": record.get("min_specialists"),
            "specialists_at_all_times": record.get("specialists_at_all_times", False),
            "site_requirements": site["groups"],
            "site_quality": site["quality"],
            "required_icu_tier": site["quality"].get(ICU_LG_CODE),
            "site_requirements_enforceable": not (site["nested"] or site["unparsed"]),
            "cooperation_requirements": minimum.get("cooperation", {}).get("groups", []),
            "delegated_to_gba_directive": record.get("delegated_to_gba_directive", False),
        })
    return pd.DataFrame(rows)


def describe_group(group: dict) -> str:
    if len(group["any_of"]) == 1:
        return group["any_of"][0]
    joined = " or ".join(group["any_of"])
    return joined if group["min"] == 1 else f"{group['min']} of {joined}"


def site_requirement_gaps(
    portfolio: pd.DataFrame,
    rules: pd.DataFrame | None = None,
    site_icu_tiers: dict[str, str | None] | None = None,
) -> pd.DataFrame:
    """Site-level requirements of Anlage 1 (including LG064 ICU tier) that a portfolio does not meet."""
    rules = rules_frame() if rules is None else rules
    by_code = rules.set_index("service_group_code")
    rows = []
    for site, codes in portfolio.groupby("site_id")["service_group_code"].agg(set).items():
        site_tier = site_icu_tiers.get(site) if site_icu_tiers is not None else None
        for code in sorted(codes & set(by_code.index)):
            rule = by_code.loc[code]
            for group in rule["site_requirements"]:
                if sum(c in codes for c in group["any_of"]) < group["min"]:
                    rows.append({"site_id": site, "service_group_code": code, "missing_on_site": describe_group(group),
                                 "enforceable": bool(rule["site_requirements_enforceable"])})
            req_tier = rule["required_icu_tier"] if "required_icu_tier" in by_code.columns else None
            if site_icu_tiers is not None and pd.notna(req_tier) and ICU_LG_CODE in codes:
                if icu_tier_rank(site_tier) < icu_tier_rank(req_tier):
                    rows.append({
                        "site_id": site,
                        "service_group_code": code,
                        "missing_on_site": f"{ICU_LG_CODE} tier {req_tier} (site has {site_tier or 'None'})",
                        "enforceable": True,
                    })
    return pd.DataFrame(rows, columns=["site_id", "service_group_code", "missing_on_site", "enforceable"])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="vektor-anlage1", description="Parse Anlage 1 zu § 135e SGB V")
    parser.add_argument("--html", type=Path, help="saved copy of the page (default: download it)")
    parser.add_argument("--out", type=Path, required=True, help="output JSON")
    args = parser.parse_args(argv)
    raw = args.html.read_bytes() if args.html else fetch()
    snapshot = parse_html(raw)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(snapshot, ensure_ascii=False, indent=1), encoding="utf-8")
    groups = snapshot["service_groups"]
    print(f"{len(groups)} Leistungsgruppen parsed (Fundstelle: {snapshot['fundstelle']}) -> {args.out}")
    print(f"without a specialist minimum: {[g['service_group_code'] for g in groups if g.get('min_specialists') is None]}")
    print(f"site rules not enforceable: {[g['service_group_code'] for g in groups if g.get('minimum', {}).get('site', {}).get('nested')]}")
    for warning in snapshot["warnings"]:
        print("warning:", warning)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
